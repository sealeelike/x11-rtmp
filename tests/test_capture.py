import io
import os
import queue
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from x11_rtmp import devices, i18n
from x11_rtmp.capture import Capture, feeder_command
from x11_rtmp.config import Config
from x11_rtmp.streamer import RESUME_FAILED, Stream, command, inputs, select_encoder


def setUpModule():
    i18n.set_language('zh')
    unittest.addModuleCleanup(i18n.set_language, 'auto')


class DevicesTest(unittest.TestCase):
    def test_randr(self):
        lines = ['Screen 0: minimum 8 x 8, current 4480 x 1600, maximum 16384 x 16384',
                 'eDP-1 connected primary 2560x1600+0+0', 'DP-1 disconnected']
        with patch.object(devices, 'query', return_value=lines):
            self.assertEqual(list(devices.screens()), ['eDP-1'])
            lines.append('HDMI-A-1 connected 1920x1080+2560+0')
            displays = devices.screens()
            self.assertEqual(displays['*'].width, 4480)
            self.assertEqual(displays['eDP-1'].label('eDP-1'), 'eDP-1 (内置屏幕 · 2560×1600)')
            self.assertEqual(displays['HDMI-A-1'].label('HDMI-A-1'), 'HDMI-A-1 (1920×1080)')

    def test_windows(self):
        def query(tool, *args):
            if tool.endswith('wmctrl'):
                return [f'0x{i} 0 {pid} 0 0 601 405 browser.Firefox host My tab'
                        for i, pid in enumerate([0, 0, 0, 0, os.getpid(), 0])]
            return ['Normal ' + ['_TYPE_DOCK', '_TYPE_DESKTOP', '_STATE_HIDDEN', 'Iconic', '', ''][int(args[1], 16)]]
        with patch.object(devices, 'query', query):
            windows = devices.windows()
        self.assertEqual(list(windows), ['0x5'])
        self.assertEqual(windows['0x5'].label('0x5'), '窗口: My tab (Firefox · 601×405)')
        args = feeder_command(windows['0x5'], (640, 480), 30)
        self.assertEqual(args[args.index('-window_id') + 1], '5')

    def test_pulse(self):
        with patch.object(devices, 'query', return_value=[
                '[{"name":"alsa_input.mic","description":"USB"},{"name":"output.monitor"}]']):
            self.assertEqual(devices.sources(), {'alsa_input.mic': 'USB',
                                                 'output.monitor': 'output.monitor'})
        with patch.object(devices, 'pulse_list', return_value=[
                {'name': name, 'description': 'USB'} for name in ('mic1', 'mic2')]):
            self.assertEqual(devices.sources(), {'mic1': 'USB (mic1)', 'mic2': 'USB (mic2)'})


class BrbTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch('x11_rtmp.streamer.CONFIG', Path(directory) / 'config.json'))
        self.enterContext(patch('x11_rtmp.streamer.Bridge'))
        mixer = self.enterContext(patch('x11_rtmp.streamer.AudioMixer')).return_value
        mixer.start.side_effect = os.close
        mixer.muted = True
        self.enterContext(patch('x11_rtmp.streamer.command', return_value=[
            '/usr/bin/python3', '-c', 'import sys; sys.stdin.buffer.read()']))
        self.feeder = self.enterContext(patch('x11_rtmp.capture.feeder_command', return_value=[
            '/usr/bin/python3', '-c', 'import time; time.sleep(10)']))
        cfg = Config(server='rtmp://localhost/live', key='test', encoder='x264', capture_filter_threads=3)
        self.stream = Stream(cfg, devices.Screen(16, 16), brb=True, mute=True)
        self.addCleanup(lambda: self.stream.close() if not self.stream.closed.is_set() else None)
        self.stream.control = Mock()
        self.cap = self.stream.capture
        self.started = queue.SimpleQueue()
        read = self.cap.read

        def record(proc, *args):
            self.started.put(proc)
            read(proc, *args)
        self.cap.read = record

    def test_force_stop_while_waiting_for_bridge(self):
        stream = self.stream
        stream.bridge.done.is_set.return_value = False
        worker = stream.stop_async()
        self.assertEqual(stream.proc.wait(timeout=1), 0)
        self.assertTrue(worker.is_alive())
        stream.bridge.close.assert_not_called()
        stream.close_async()
        worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertFalse(stream.timed_out)
        stream.bridge.close.assert_called_once_with()

    def test_switch_and_ack_order(self):
        s, cap = self.stream, self.cap
        self.feeder.assert_not_called()
        s.switch_source(None)
        s.submit([('brb', False), ('mute', False)])
        self.assertIs(s.events.get(timeout=1), RESUME_FAILED)
        self.assertTrue(s.mixer.muted)
        s.control.change.assert_not_called()
        self.feeder.assert_not_called()
        new = devices.Screen(32, 32)
        s.switch_source(new, 'new')
        s.submit([('stamp', True)])
        self.assertIs(s.events.get(timeout=1), True)
        self.feeder.assert_not_called()
        observed = []
        s.control.change.side_effect = lambda name, value: observed.append(
            (value, s.mixer.muted, cap.frame[0], cap.feeder.poll()))
        self.feeder.return_value = ['/usr/bin/python3', '-c',
            'import os,time; os.write(1,b"a"*383); time.sleep(.15); os.write(1,b"b"); time.sleep(10)']
        s.submit([('brb', False), ('mute', False)])
        proc = self.started.get(timeout=1)
        self.feeder.assert_called_once_with(new, (16, 16), 30, 'yuv420p', 3)
        self.assertEqual(s.events.get(timeout=2), ('CTRL', 'Source switched → new'))
        self.assertIs(s.events.get(timeout=1), True)
        self.assertEqual(cap.frame, b'a'*383 + b'b')
        self.assertFalse(s.mixer.muted)
        s.submit([('mute', True), ('brb', True)])
        self.assertIs(s.events.get(timeout=1), True)
        self.assertEqual(observed, [(False, True, 97, None), (True, True, 97, None)])
        self.assertIsNotNone(proc.returncode)
        self.assertIsNone(cap.feeder)
        self.assertEqual(cap.frame, b'\x10'*256 + b'\x80'*128)

    def test_cancel_resume_on_brb_and_close(self):
        s = self.stream
        s.submit([('brb', False), ('mute', False)])
        first = self.started.get(timeout=1)
        s.submit([('brb', True)])
        self.assertIs(s.events.get(timeout=1), RESUME_FAILED)
        self.assertIs(s.events.get(timeout=1), True)
        self.assertIsNotNone(first.returncode)
        self.assertTrue(s.mixer.muted)
        s.submit([('brb', False)])
        second = self.started.get(timeout=1)
        closer = threading.Thread(target=s.close)
        closer.start()
        closer.join(1)
        self.assertFalse(closer.is_alive())
        self.assertIsNotNone(second.returncode)
        s.control.change.assert_called_once_with('brb', True)

    def test_timeout_and_early_exit(self):
        cap = self.cap
        self.assertFalse(cap.resume(cap.resume_token, timeout=.1))
        self.assertIsNotNone(self.started.get(timeout=1).returncode)
        self.feeder.return_value = ['/usr/bin/printf', 'partial']
        self.stream.submit([('brb', False)])
        self.assertIs(self.stream.events.get(timeout=1), RESUME_FAILED)
        self.assertTrue(cap.suspended)
        self.assertIs(cap.frame, cap.dark)
        self.assertIsNone(cap.feeder)
        self.stream.control.change.assert_not_called()


class EncoderTest(unittest.TestCase):
    def test_probe(self):
        cfg, dims = Config(), (1280, 720)
        with patch.object(Path, 'exists', return_value=False):
            events = queue.SimpleQueue()
            self.assertEqual(select_encoder(cfg, dims, events), 'x264')
            level, message = events.get_nowait()
            self.assertEqual(level, 'WARN')
            self.assertIn('VAAPI device not found', message)
            self.assertIn('libx264', message)
        with patch.object(Path, 'exists', return_value=True), patch.object(subprocess, 'run') as run:
            self.assertEqual(select_encoder(cfg, dims), 'vaapi')
            run.side_effect = subprocess.TimeoutExpired('ffmpeg', 3)
            args = command(cfg, dims, inputs(cfg, dims, 7), ['pipe:1'])
            self.assertIn('libx264', args)
            self.assertNotIn('-vaapi_device', args)

    def test_gpu_graph(self):
        cfg, dims = Config(encoder='vaapi'), (1280, 720)
        args = command(cfg, dims, inputs(cfg, dims, 7), ['pipe:1'])
        self.assertIn('h264_vaapi', args)
        self.assertIn('pipe:7', args)
        self.assertIn('s16le', args)
        self.assertEqual(args[args.index('-g')+1], '60')
        graph = args[args.index('-filter_complex')+1]
        self.assertRegex(graph, 'zmq.*overlay@brb.*drawtext@stamp.*format=nv12,hwupload')
        self.assertIn('1:a', args)

    def test_late_publication_after_suspend(self):
        cap = Capture((16, 16), 30, queue.SimpleQueue())
        self.addCleanup(cap.close)
        entered, killed = threading.Event(), threading.Event()

        class LateFrame(io.BytesIO):
            def readinto(self, frame):
                entered.set()
                killed.wait(1)
                return super().readinto(frame)

        proc = Mock(stdout=LateFrame(b'x'*384))
        proc.kill.side_effect = killed.set
        with patch('x11_rtmp.capture.subprocess.Popen', return_value=proc):
            cap.switch(devices.Screen(16, 16), 'old')
            self.assertTrue(entered.wait(1))
            cap.suspend()
        self.assertIs(cap.frame, cap.dark)
        self.assertFalse(cap.reader.is_alive())
        self.assertTrue(cap.events.empty())

    def test_pump_during_swap(self):
        capture = Capture((16, 16), 30, queue.SimpleQueue())
        frames = []

        class Pipe:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def write(self, frame):
                frames.append((time.monotonic(), frame[0]))

        def feeder(screen, dims, fps, pixel_format, filter_threads):
            return ['/usr/bin/python3', '-c',
                    f'import time,os;time.sleep(.12);os.write(1,bytes([{screen}])*384);time.sleep(3)']

        thread = threading.Thread(target=capture.pump, args=(Pipe(),))
        with patch('x11_rtmp.capture.feeder_command', feeder):
            thread.start()
            try:
                capture.switch(1)
                time.sleep(.32)
                start = len(frames)
                capture.switch(2, '外接屏幕')
                time.sleep(.32)
                capture.switch(None)
                time.sleep(.1)
            finally:
                capture.close()
                thread.join(1)
        self.assertFalse(thread.is_alive())
        self.assertEqual(capture.events.get_nowait(), ('CTRL', 'Source switched → 外接屏幕'))
        self.assertTrue(capture.events.empty())
        self.assertEqual([v for _, v in frames[start:start+3]], [1]*3)
        self.assertEqual(frames[-1][1], 2)
        self.assertTrue(19 <= len(frames) <= 28)
        self.assertLess(max(b[0]-a[0] for a, b in zip(frames, frames[1:])), .105)
