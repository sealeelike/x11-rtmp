"""One loopback connection, with bounded buffers in both directions."""
import fcntl
import ipaddress
import select
import socket
import ssl
import struct
import termios
import threading
import time
from collections import deque
from contextlib import ExitStack
from dataclasses import dataclass


def receive(sock, n):
    data = bytearray()
    while len(data) < n:
        chunk = sock.recv(n - len(data))
        if not chunk:
            raise ConnectionError
        data.extend(chunk)
    return bytes(data)


def tunnel(sock, mode, host, port):
    name = host.encode('idna')
    if not name or len(name) > 255 or any(b <= 32 or b == 127 for b in name):
        raise ValueError
    if mode == 'socks5':
        sock.sendall(b'\x05\x01\x00')
        if receive(sock, 2) != b'\x05\x00':
            raise ConnectionError
        sock.sendall(b'\x05\x01\x00\x03' + bytes([len(name)]) + name + struct.pack('!H', port))
        reply = receive(sock, 4)
        if reply[:3] != b'\x05\x00\x00':
            raise ConnectionError
        size = receive(sock, 1)[0] if reply[3] == 3 else {1: 4, 4: 16}.get(reply[3])
        if not size:
            raise ConnectionError
        receive(sock, size + 2)
    elif mode == 'http':
        if ':' in host:
            name = f'[{ipaddress.IPv6Address(host)}]'.encode()
        address = name + b':' + str(port).encode()
        sock.sendall(b'CONNECT ' + address + b' HTTP/1.1\r\nHost: ' + address + b'\r\n\r\n')
        header = bytearray()
        while not header.endswith(b'\r\n\r\n'):
            if len(header) >= 16384:
                raise ConnectionError
            header.extend(receive(sock, 1))
        if header.split()[1:2] != [b'200']:
            raise ConnectionError
    elif mode != 'direct':
        raise ValueError


def out_queue(sock):
    return struct.unpack('I', fcntl.ioctl(sock, termios.TIOCOUTQ, bytes(4)))[0]


@dataclass(frozen=True)
class FlowSample:
    recent_bps: float
    total: int
    queued_bytes: int
    send_queue_ms: float
    send_ratio: float | None
    send_stall_ms: float


class FlowMeter:
    def __init__(self, target_bps):
        self.target_bps = target_bps
        self.events = deque()
        self.produced = self.sent = self.total = self.previous = 0
        self.last_sample = time.monotonic()
        self.progress = None

    def expire(self, now):
        while self.events and self.events[0][0] <= now - 5:
            _, produced, sent = self.events.popleft()
            self.produced -= produced
            self.sent -= sent

    def record(self, produced=0, sent=0):
        now = time.monotonic()
        self.expire(now)
        self.events.append((now, produced, sent))
        self.produced += produced
        self.sent += sent
        self.total += sent
        if sent or self.progress is None:
            self.progress = now

    def sample(self, queued, unacked=0):
        now = time.monotonic()
        self.expire(now)
        # send() only hands bytes to TCP. Count them as uploaded as the
        # kernel queue drains, even after the encoder has stopped writing.
        uploaded = self.previous if unacked is None else max(self.previous, self.total - unacked)
        bps = (uploaded - self.previous) * 8 / max(.001, now - self.last_sample)
        if uploaded > self.previous and self.previous and unacked:
            self.progress = now
        self.previous, self.last_sample = uploaded, now
        if not queued:
            self.progress = None
        stall = (now - self.progress) * 1000 if self.progress is not None else 0
        ratio = min(1., self.sent / self.produced) if self.produced else None
        return FlowSample(bps, uploaded, queued, queued * 8000 / max(bps, self.target_bps), ratio, stall)


class Bridge:
    def __init__(self, target, mode='direct', proxy=None, target_bps=2500000, *,
                 tls=False, ssl_context=None, events=None):
        self.tls, self.ssl_context, self.events = tls, ssl_context, events
        self.target, self.mode, self.proxy = target, mode, proxy
        self.listener = socket.create_server(('127.0.0.1', 0))
        self.listener.settimeout(.2)
        self.port = self.listener.getsockname()[1]
        self.done = threading.Event()
        self.error = False
        self.upstream = None
        self.drained = False
        self.pending = bytearray()
        self.flow = FlowMeter(target_bps)
        self.lock = threading.Lock()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    @property
    def total(self):
        return self.flow.total

    def sample(self):
        with self.lock:
            unacked = 0
            if self.upstream is not None and not self.drained:
                try:
                    unacked = out_queue(self.upstream)
                except (OSError, ValueError):
                    # Losing the socket doesn't confirm delivery of the TCP queue.
                    unacked = None
            return self.flow.sample(len(self.pending) + (unacked or 0), unacked)

    def close(self):
        self.done.set()
        remote = self.upstream
        if remote is not None and self.thread.is_alive():
            try:
                # Wake blocking handshake I/O without clearing SSLSocket's
                # SSL object underneath the forwarding thread.
                socket.socket.shutdown(remote, socket.SHUT_RDWR)
            except OSError:
                pass
        self.thread.join(timeout=3)

    def run(self):
        try:
            with self.listener:
                while not self.done.is_set():
                    try:
                        client, _ = self.listener.accept()
                        break
                    except TimeoutError:
                        continue
                else:
                    return
            with client:
                address = self.target if self.mode == 'direct' else self.proxy
                with socket.create_connection(address, timeout=2) as remote:
                    self.upstream = remote
                    if self.done.is_set():
                        return
                    remote.settimeout(8)
                    tunnel(remote, self.mode, *self.target)
                    if self.tls:
                        self.forward_tls(client, remote)
                    else:
                        self.forward(client, remote)
        except (OSError, ValueError):
            self.error = not self.done.is_set()
        finally:
            self.done.set()

    def forward_tls(self, client, remote):
        with ExitStack() as stack:
            try:
                context = self.ssl_context or ssl.create_default_context()
                secure = stack.enter_context(context.wrap_socket(
                    remote, server_hostname=self.target[0], do_handshake_on_connect=False))
                # wrap_socket detaches remote. Publish its replacement before
                # blocking so close() can interrupt the handshake.
                self.upstream = secure
                if self.done.is_set():
                    return
                secure.settimeout(10)
                secure.do_handshake()
            except (OSError, ValueError) as exc:
                if not self.done.is_set() and self.events is not None:
                    if isinstance(exc, ssl.SSLCertVerificationError):
                        message = 'TLS certificate verification failed. Check the hostname and certificate chain.'
                    else:
                        message = 'TLS connection failed. Check the RTMPS server and port.'
                    self.events.put(('ERR', message))
                raise
            self.forward(client, secure)

    def send_close_notify(self, remote):
        while not self.done.is_set():
            try:
                remote.unwrap()
                return
            except ssl.SSLWantWriteError:
                select.select([], [remote], [], .15)
            except ssl.SSLWantReadError:
                return
            except ssl.SSLError as exc:
                # unwrap also attempts the receive half of SSL_shutdown. If
                # it finds application data, our alert is already on the wire
                # and OpenSSL can no longer read the remaining records.
                if exc.reason != 'APPLICATION_DATA_AFTER_CLOSE_NOTIFY':
                    raise
                return

    def drain(self, remote):
        if self.tls:
            self.send_close_notify(remote)
        # FIN follows the last write. Discard peer traffic at the TCP layer
        # while waiting for the tail ACK, not for a reciprocal close_notify.
        socket.socket.shutdown(remote, socket.SHUT_WR)
        while not self.done.is_set():
            # Bound each pass to the current backlog so a chatty peer cannot
            # keep us from checking the transmit queue.
            available = struct.unpack('I', fcntl.ioctl(remote, termios.FIONREAD, bytes(4)))[0]
            while available and not self.done.is_set():
                chunk = socket.socket.recv(remote, min(available, 65536))
                if not chunk:
                    break
                available -= len(chunk)
            if not out_queue(remote):
                self.drained = not self.done.is_set()
                return
            self.done.wait(.05)

    def forward(self, client, remote):
        buffers = {remote: self.pending, client: bytearray()}
        client.setblocking(False)
        remote.setblocking(False)
        eof = set()
        recv_needs_write = send_needs_read = False
        retry = None
        while not self.done.is_set():
            if client in eof and not self.pending:
                self.drain(remote)
                return
            if remote in eof and client not in eof and not buffers[client]:
                return
            reads, writes = [], []
            if client not in eof and len(self.pending) < 262144:
                reads.append(client)
            if buffers[client]:
                writes.append(client)
            # Prioritize an SSL retry. A send may need readability and a
            # recv may need writability; swap the readiness back after select.
            if retry is not None:
                (reads if send_needs_read else writes).append(remote)
            elif recv_needs_write:
                writes.append(remote)
            else:
                if remote not in eof and len(buffers[client]) < 262144:
                    reads.append(remote)
                if self.pending:
                    writes.append(remote)
            buffered = self.tls and remote in reads and not send_needs_read and remote.pending() > 0
            readable, writable, _ = select.select(reads, writes, [], 0 if buffered else .15)
            if send_needs_read and remote in readable:
                readable.remove(remote)
                writable.append(remote)
            elif recv_needs_write and remote in writable:
                writable.remove(remote)
                readable.append(remote)
            elif buffered and remote not in readable:
                readable.append(remote)
            for s in readable:
                try:
                    chunk = s.recv(65536)
                except ssl.SSLWantWriteError:
                    recv_needs_write = True
                    continue
                except ssl.SSLWantReadError:
                    recv_needs_write = False
                    continue
                except BlockingIOError:
                    continue
                if s is remote:
                    recv_needs_write = False
                if not chunk:
                    eof.add(s)
                elif s is client:
                    with self.lock:
                        self.pending.extend(chunk)
                        self.flow.record(produced=len(chunk))
                elif client not in eof:
                    buffers[client].extend(chunk)
            for s in writable:
                if s is remote and recv_needs_write:
                    continue
                if s is client and client in eof:
                    buffers[client].clear()
                    continue
                try:
                    with self.lock:
                        # SSL_write retries require identical bytes and length,
                        # even if more client data arrived in the meantime.
                        data = buffers[s]
                        if self.tls and s is remote:
                            data = retry or bytes(data)
                        n = s.send(data)
                        del buffers[s][:n]
                        if s is remote and n:
                            retry = None
                            send_needs_read = False
                            self.flow.record(sent=n)
                except (ssl.SSLWantReadError, ssl.SSLWantWriteError) as exc:
                    retry = data
                    send_needs_read = isinstance(exc, ssl.SSLWantReadError)
                except BlockingIOError:
                    continue
