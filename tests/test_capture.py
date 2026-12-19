import os
import queue
import subprocess
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from x11_rtmp import devices, i18n
from x11_rtmp.capture import Capture, feeder_command
from x11_rtmp.config import Config
from x11_rtmp.streamer import command, inputs, select_encoder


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

        def feeder(screen, dims, fps):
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
