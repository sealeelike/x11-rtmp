import array
import os
import signal
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

from unittest.mock import Mock, patch

from x11_rtmp.audio_mixer import AudioMixer, Channel
from x11_rtmp.config import Config, ROOT
from x11_rtmp.proxy_bridge import Bridge
from x11_rtmp.devices import Screen
from x11_rtmp.streamer import Stream, audio_input, command, select_encoder
from x11_rtmp.telemetry import Telemetry
from x11_rtmp.zmq_control import Control, request


def decode(flv, flags):
    return subprocess.check_output(['/usr/bin/ffmpeg', '-v', 'error', '-i', 'pipe:0',
                                    *flags.split(), 'pipe:1'], input=flv, timeout=5)


class LiveTest(unittest.TestCase):
    def test_timeout(self):
        start = time.monotonic()
        with self.assertRaises(OSError):
            request('ipc://@x11-rtmp-missing', 'noop', 80)
        self.assertLess(time.monotonic() - start, 1)

    def test_force_stop_stalled_encoder(self):
        cfg = Config(server='rtmp://localhost/live', key='test', encoder='x264')
        sleeper = ['/usr/bin/python3', '-c', 'import time; time.sleep(30)']
        for expected in (signal.SIGTERM, signal.SIGKILL):
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as directory, \
                    patch('x11_rtmp.streamer.CONFIG', Path(directory) / 'config.json'), \
                    patch('x11_rtmp.streamer.command', return_value=sleeper):
                stream = Stream(cfg, Screen(320, 240), brb=True)
                try:
                    if expected == signal.SIGKILL:
                        stream.proc.send_signal(signal.SIGSTOP)
                    worker = stream.stop_async()
                    self.assertTrue(stream.mixer.closed.wait(1))
                    with patch('time.monotonic', return_value=time.monotonic() + 60):
                        worker.join(.2)
                        self.assertTrue(worker.is_alive())
                        self.assertIsNone(stream.proc.poll())
                    self.assertIs(stream.close_async(), worker)
                    worker.join(2)
                    self.assertFalse(worker.is_alive())
                    self.assertEqual(stream.proc.returncode, -expected)
                    self.assertFalse(stream.bridge.thread.is_alive())
                    self.assertFalse(any(thread.is_alive() for thread in stream.threads))
                    self.assertFalse(Path(stream.work.name).exists())
                    with self.assertRaises(ChildProcessError):
                        os.waitpid(stream.proc.pid, os.WNOHANG)
                finally:
                    stream.close()

    def test_static_brb_pipe_eof(self):
        # Use the production pumps and graph, substituting plain TCP for RTMP.
        def tcp_output(cfg, dimensions, inputs, output, **options):
            url = output[-1].replace('rtmp:', 'tcp:').split('/live')[0]
            return command(cfg, dimensions, inputs, [url], **options)

        with socket.create_server(('127.0.0.1', 0)) as server, tempfile.TemporaryDirectory() as directory:
            cfg = Config(server=f'rtmp://127.0.0.1:{server.getsockname()[1]}/live', key='test',
                         encoder='x264', proxy='direct')
            with patch('x11_rtmp.streamer.CONFIG', Path(directory) / 'config.json'), \
                    patch('x11_rtmp.streamer.command', tcp_output):
                stream = Stream(cfg, Screen(320, 240), brb=True)
            try:
                server.settimeout(4)
                with server.accept()[0] as remote:
                    remote.settimeout(4)
                    data = bytearray(remote.recv(65536))
                    time.sleep(.4)
                    worker = stream.stop_async()
                    while chunk := remote.recv(65536):
                        data.extend(chunk)
                    worker.join(4)
                    self.assertFalse(worker.is_alive())
                    self.assertTrue(stream.bridge.drained)
                    self.assertEqual(stream.proc.returncode, 0)
                    self.assertFalse(stream.bridge.thread.is_alive() or stream.mixer.thread.is_alive())
                    self.assertFalse(Path(stream.work.name).exists())
                    self.assertEqual(stream.bridge.total, len(data))
                    frames = decode(data, '-an -pix_fmt gray -f rawvideo')
                    self.assertGreater(len(frames), 320 * 240 * 5)
            finally:
                stream.close()

    def test_live(self):
        self.run_stream(Config())

    def test_vaapi_brb(self):
        if select_encoder(Config(), (320, 240)) != 'vaapi':
            self.skipTest('VAAPI unavailable')
        for ext, size in [('png', '80x200'), ('jpg', '400x100')]:
            with self.subTest(ext=ext), tempfile.TemporaryDirectory(dir=ROOT) as d:
                path = Path(d) / 'assets/brb' / f'test.{ext}'
                path.parent.mkdir(parents=True)
                subprocess.run(['/usr/bin/ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                                f'color=white:s={size}', '-frames:v', '1', str(path)], check=True)
                with patch('x11_rtmp.brb.ROOT', Path(d)):
                    self.run_stream(Config(encoder='vaapi', brb_image=str(path.relative_to(d))), ext)

    def run_stream(self, config, ext=None):
        data = bytearray()
        stats = Telemetry()
        keys = set()

        def capture():
            with server.accept()[0] as sock:
                while chunk := sock.recv(65536):
                    data.extend(chunk)

        def parse():
            for line in proc.stdout:
                stats.parse(line)
                keys.add(line.partition('=')[0])

        with tempfile.TemporaryDirectory(dir=ROOT) as directory, socket.create_server(('127.0.0.1', 0)) as server:
            control = Control(directory)
            bridge = Bridge(server.getsockname())
            reader = threading.Thread(target=capture, daemon=True)
            reader.start()
            source = 'color=black:s=320x240:r=30'
            if config.encoder == 'vaapi':
                source += ',format=nv12'
            mixer = AudioMixer()
            tone = array.array('h', [4000] * 48 + [-4000] * 48).tobytes() * 20
            channel = Channel('test')
            channel.measure = Mock(return_value=(tone, 4000, 4000))
            mixer.channels[channel.name] = channel
            read, write = os.pipe()
            args = command(config, (320, 240), f'-re -f lavfi -i {source}'.split() + audio_input(read),
                           [f'tcp://127.0.0.1:{bridge.port}'])
            proc = subprocess.Popen(args, cwd=directory, stdout=subprocess.PIPE, text=True,
                                    pass_fds=(read,), stderr=subprocess.DEVNULL,
                                    env={k:v for k,v in os.environ.items() if k != 'FFREPORT'})
            os.close(read)
            mixer.start(write)
            parser = threading.Thread(target=parse)
            parser.start()
            samples = []
            try:
                for name, enabled in [(None, False), ('brb', True), ('brb', False), ('stamp', True),
                                      ('stamp', False), ('mute', True), ('mute', False)]:
                    if name == 'mute':
                        mixer.muted = enabled
                    elif name:
                        control.change(name, enabled)
                    time.sleep(1)
                    self.assertIsNone(proc.poll())
                    flow = bridge.sample()
                    self.assertGreater(flow.recent_bps, 0)
                    self.assertGreaterEqual(flow.queued_bytes, 0)
                    self.assertGreater(flow.total, 0)
                    samples.append(bytes(data))
                    if ext and len(samples) == 3:
                        break
                self.assertGreater(stats.fps, 20)
                self.assertGreater(stats.bitrate, 0)
                self.assertIn('drop_frames', keys)
                self.assertEqual(stats.dropped, 0)
            finally:
                mixer.stop()
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                parser.join()
                proc.stdout.close()
                reader.join(timeout=2)
                bridge.close()
            self.assertFalse(reader.is_alive() or bridge.thread.is_alive())
            with self.assertRaises(ChildProcessError):
                os.waitpid(proc.pid, os.WNOHANG)
        # Compare decoded pixels and PCM, not just ZMQ success replies.
        for index, sample in enumerate(samples[:5]):
            frame = decode(sample, '-an -pix_fmt gray -f rawvideo')[-320*240:]
            self.assertEqual(len(frame), 320*240)
            body, top = frame[320*60:], frame[:320*60]
            self.assertEqual(max(body) > 160, index == 1)
            if ext and index == 1:
                self.assertGreater(frame[120*320+160], 200)
                self.assertEqual(frame[120*320+10] > 160, ext == 'jpg')
                self.assertEqual(frame[10*320+160] > 160, ext == 'png')
            else:
                self.assertEqual(max(top) > 160, index == 3)
        if ext:
            return
        for index in (4, 5, 6):
            pcm = array.array('h', decode(samples[index], '-vn -ac 1 -f s16le')[-12000:])
            self.assertEqual(max(pcm) > 500, index != 5)
