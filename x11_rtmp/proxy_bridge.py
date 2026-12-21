"""One loopback connection, with bounded buffers in both directions."""
import fcntl
import ipaddress
import select
import socket
import struct
import termios
import threading
import time
from collections import deque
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
    def __init__(self, target, mode='direct', proxy=None, target_bps=2500000):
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
                remote.shutdown(socket.SHUT_RDWR)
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
                    self.forward(client, remote)
        except (OSError, ValueError):
            self.error = not self.done.is_set()
        finally:
            self.done.set()

    def forward(self, client, remote):
        buffers = {remote: self.pending, client: bytearray()}
        peer = {remote: client, client: remote}
        client.setblocking(False)
        remote.setblocking(False)
        eof = set()
        while not self.done.is_set():
            if client in eof and not self.pending:
                # FIN follows the last write. Keep the socket observable until
                # the peer acknowledges the tail or Stream cancels the drain.
                remote.shutdown(socket.SHUT_WR)
                while out_queue(remote):
                    if self.done.wait(.05):
                        return
                    try:
                        if not remote.recv(65536):
                            self.drained = not out_queue(remote)
                            return
                    except BlockingIOError:
                        continue
                self.drained = True
                return
            if remote in eof and client not in eof and not buffers[client]:
                return
            reads = [peer[s] for s, buf in buffers.items() if len(buf) < 262144 and peer[s] not in eof]
            writes = [s for s, buf in buffers.items() if buf]
            readable, writable, _ = select.select(reads, writes, [], .15)
            for s in readable:
                try:
                    chunk = s.recv(65536)
                except BlockingIOError:
                    continue
                if not chunk:
                    eof.add(s)
                elif s is client:
                    with self.lock:
                        self.pending.extend(chunk)
                        self.flow.record(produced=len(chunk))
                elif client not in eof:
                    buffers[client].extend(chunk)
            for s in writable:
                if s is client and client in eof:
                    buffers[client].clear()
                    continue
                try:
                    with self.lock:
                        n = s.send(buffers[s])
                        del buffers[s][:n]
                        if s is remote and n:
                            self.flow.record(sent=n)
                except BlockingIOError:
                    continue
