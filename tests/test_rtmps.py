import os
import queue
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from x11_rtmp.config import Config
from x11_rtmp.devices import Screen
from x11_rtmp.proxy_bridge import Bridge, out_queue, receive
from x11_rtmp.streamer import Stream


class TLSBridgeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = cls.enterClassContext(tempfile.TemporaryDirectory())
        cls.cert = Path(directory) / 'cert.pem'
        key = Path(directory) / 'key.pem'
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                        '-subj', '/CN=mock.test', '-addext', 'subjectAltName=DNS:mock.test,IP:127.0.0.1',
                        '-keyout', str(key), '-out', str(cls.cert)], check=True, stderr=subprocess.PIPE)
        cls.server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        cls.server.load_cert_chain(cls.cert, key)

    def setUp(self):
        self.context = ssl.create_default_context(cafile=self.cert)
        self.events = queue.SimpleQueue()

    def connect(self, mode='direct', host='mock.test'):
        listener = self.enterContext(socket.create_server(('127.0.0.1', 0)))
        listener.settimeout(3)
        addr = listener.getsockname()
        target = addr if mode == 'direct' else (host, 443)
        self.bridge = Bridge(target, mode, addr, tls=True, ssl_context=self.context, events=self.events)
        self.addCleanup(self.bridge.close)
        self.src = self.enterContext(socket.create_connection(('127.0.0.1', self.bridge.port), 3))
        sock = self.enterContext(listener.accept()[0])
        sock.settimeout(5)
        if mode == 'http':
            request = f'CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n\r\n'.encode()
            self.assertEqual(receive(sock, len(request)), request)
            sock.sendall(b'HTTP/1.1 200 OK\r\n\r\n')
        if mode == 'socks5':
            self.assertEqual(receive(sock, 3), b'\x05\x01\x00')
            sock.sendall(b'\x05\x00')
            self.assertEqual(receive(sock, 16), b'\x05\x01\x00\x03\x09mock.test\x01\xbb')
            sock.sendall(b'\x05\x00\x00\x01' + bytes(6))
        return sock

    def handshake(self, mode='direct'):
        return self.enterContext(self.server.wrap_socket(self.connect(mode), server_side=True,
                                                         suppress_ragged_eofs=False))

    def test_transports(self):
        for mode in ('direct', 'http', 'socks5'):
            with self.subTest(mode=mode):
                dest = self.handshake(mode)
                payload = os.urandom(160000)
                self.src.sendall(payload)
                dest.sendall(receive(dest, len(payload)))
                self.assertEqual(receive(self.src, len(payload)), payload)
                self.assertIsInstance(self.bridge.upstream, ssl.SSLSocket)
                self.assertGreaterEqual(out_queue(self.bridge.upstream), 0)
                self.src.shutdown(socket.SHUT_WR)
                self.assertEqual(dest.recv(1), b'')  # close_notify, not a ragged EOF
                self.assertTrue(self.bridge.done.wait(2))
                self.assertTrue(self.bridge.drained)
                self.assertFalse(self.bridge.error)
                self.assertEqual(self.bridge.sample().total, len(payload))

    def test_drain_with_unread_server_records(self):
        class ClosingSocket(ssl.SSLSocket):
            def unwrap(self):
                # Queue responses after the last forward read, before SSL_shutdown.
                dest.sendall(b'ack ' * 40000)
                return super().unwrap()

        self.context.sslsocket_class = ClosingSocket
        dest = self.handshake()
        self.src.sendall(b'hello')
        dest.sendall(receive(dest, 5))
        self.assertEqual(receive(self.src, 5), b'hello')
        payload = os.urandom(64000)
        self.src.sendall(payload)
        self.src.shutdown(socket.SHUT_WR)
        self.assertTrue(self.bridge.done.wait(2))
        self.assertFalse(self.bridge.error)
        self.assertTrue(self.bridge.drained)
        self.assertTrue(self.events.empty())
        self.assertEqual(receive(dest, len(payload)), payload)
        self.assertEqual(dest.recv(1), b'')

    def test_cross_direction_retries_and_pending(self):
        waiting = threading.Event()

        class RetrySocket(ssl.SSLSocket):
            first_send = first_recv = True
            buffered_reads = 0

            def send(self, data):
                if self.first_send:
                    self.first_send = False
                    waiting.set()
                    raise ssl.SSLWantReadError
                return super().send(data)

            def recv(self, size):
                if self.first_recv:
                    self.first_recv = False
                    raise ssl.SSLWantWriteError
                return super().recv(127)

            def pending(self):
                count = super().pending()
                if count:
                    self.buffered_reads += 1
                return count

        self.context.sslsocket_class = RetrySocket
        dest = self.handshake()
        self.src.sendall(b'hello')
        self.assertTrue(waiting.wait(2))
        payload = os.urandom(16000)
        dest.sendall(payload)
        self.assertEqual(receive(dest, 5), b'hello')
        self.assertEqual(receive(self.src, len(payload)), payload)
        self.assertGreater(self.bridge.upstream.buffered_reads, 0)

    def stall(self):
        class StalledSocket(ssl.SSLSocket):
            retry = None
            stalled = False

            def send(self, data):
                if self.retry is not None and data is not self.retry:
                    raise AssertionError('SSL_write buffer changed during retry')
                try:
                    n = super().send(data)
                except ssl.SSLWantWriteError:
                    self.stalled = True
                    self.retry = data
                    raise
                self.retry = None
                return n

        self.context.sslsocket_class = StalledSocket
        dest = self.handshake()
        self.bridge.upstream.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        dest.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
        payload = os.urandom(1200000)
        self.src.sendall(payload)
        self.src.shutdown(socket.SHUT_WR)
        self.assertFalse(self.bridge.done.wait(.2))
        self.assertGreater(self.bridge.sample().queued_bytes, 0)
        self.assertTrue(self.bridge.upstream.stalled)
        return dest, payload

    def test_backpressure_and_drain(self):
        dest, payload = self.stall()
        self.assertEqual(receive(dest, len(payload)), payload)
        self.assertEqual(dest.recv(1), b'')
        self.assertTrue(self.bridge.done.wait(2))
        self.assertTrue(self.bridge.drained)
        flow = self.bridge.sample()
        self.assertEqual(flow.total, len(payload))
        self.assertEqual(flow.queued_bytes, 0)
        self.assertEqual(flow.send_ratio, 1)

    def check_abort(self):
        start = time.monotonic()
        self.bridge.close()
        self.assertLess(time.monotonic() - start, .5)
        self.assertFalse(self.bridge.thread.is_alive())
        self.assertFalse(self.bridge.drained or self.bridge.error)
        self.assertEqual(self.bridge.upstream.fileno(), -1)
        self.assertTrue(self.events.empty())

    def test_abort_stalled_write(self):
        self.stall()
        self.check_abort()

    def test_abort_handshake(self):
        sock = self.connect()
        self.assertTrue(sock.recv(1024))  # ClientHello
        self.check_abort()

    def test_reject_untrusted_certificate_and_wrong_host(self):
        for mode in ('http', 'direct'):
            with self.subTest(mode=mode):
                if mode == 'direct':
                    self.context = None
                sock = self.connect(mode, 'wrong.test')
                with self.assertRaises(ssl.SSLError):
                    self.server.wrap_socket(sock, server_side=True)
                self.assertTrue(self.bridge.done.wait(2))
                self.assertTrue(self.bridge.error)
                level, message = self.events.get_nowait()
                self.assertEqual(level, 'ERR')
                self.assertIn('TLS certificate verification failed', message)
                self.assertEqual(self.bridge.total, 0)

    def test_peer_reset_after_handshake(self):
        class ResetSocket(ssl.SSLSocket):
            def send(self, data):
                raise ConnectionResetError

        self.context.sslsocket_class = ResetSocket
        self.handshake()
        self.src.sendall(b'hello')
        self.assertTrue(self.bridge.done.wait(2))
        self.assertTrue(self.bridge.error)
        self.assertTrue(self.events.empty())

    def test_plaintext_server(self):
        sock = self.connect()
        sock.sendall(b'HTTP/1.1 400 Bad Request\r\n\r\n')
        self.assertTrue(self.bridge.done.wait(2))
        self.assertTrue(self.bridge.error)
        self.assertIn('RTMPS server and port', self.events.get_nowait()[1])


class StreamURLTest(unittest.TestCase):
    def test_loopback_transport_and_upstream_connect_fields(self):
        for scheme in ('rtmp', 'RTmPS'):
            with self.subTest(scheme=scheme), tempfile.TemporaryDirectory() as directory, \
                    patch('x11_rtmp.streamer.CONFIG', Path(directory) / 'config.json'), \
                    patch('x11_rtmp.streamer.command', side_effect=OSError) as command, \
                    patch('x11_rtmp.streamer.Bridge') as bridge:
                config = Config(server=f'{scheme}://video.example.com:1936/Live/app/', key='test', encoder='x264')
                bridge.return_value.port = 12345
                with self.assertRaises(OSError):
                    Stream(config, Screen(320, 240), brb=True)
                self.assertEqual(bridge.call_args.kwargs['tls'], scheme == 'RTmPS')
                self.assertEqual(command.call_args.args[3], [
                    '-rtmp_tcurl', f'{scheme.lower()}://video.example.com:1936/Live/app',
                    '-rtmp_app', 'Live/app', 'rtmp://127.0.0.1:12345/Live/app/test'])
