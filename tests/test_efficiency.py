import io
import queue
import struct
import threading
import unittest
from unittest.mock import Mock, patch

from x11_rtmp import camera_bubble as camera
from x11_rtmp.capture import Capture, feeder_command, select_filter_threads
from x11_rtmp.config import Config
from x11_rtmp.devices import Screen
from x11_rtmp.streamer import inputs


class EfficiencyTest(unittest.TestCase):
    @patch('x11_rtmp.capture.os.cpu_count', return_value=8)
    def test_filter_threads_by_pixel_rate(self, cpu_count):
        desktop, uhd = (1920, 1200), (3840, 2160)
        self.assertEqual(select_filter_threads(Screen(*desktop), desktop, 60), 2)
        self.assertEqual(select_filter_threads(Screen(2560, 1440), desktop, 30), 2)
        self.assertEqual(select_filter_threads(Screen(*uhd), desktop, 30), 4)
        self.assertEqual(select_filter_threads(Screen(*desktop), uhd, 30), 4)
        cpu_count.return_value = None
        self.assertEqual(select_filter_threads(Screen(*uhd), uhd, 60), 2)
        cpu_count.return_value = 1
        self.assertEqual(select_filter_threads(Screen(*desktop), desktop, 60), 1)
        args = feeder_command(Screen(*uhd), desktop, 60, filter_threads=6)
        self.assertEqual(args[args.index('-filter_threads') + 1], '6')

    @patch('x11_rtmp.capture.os.cpu_count', return_value=8)
    def test_native_size_and_encoder_format(self, cpu_count):
        dims = (1920, 1200)
        for encoder, fmt in [('vaapi', 'nv12'), ('x264', 'yuv420p')]:
            args = inputs(Config(), dims, 7, encoder)
            self.assertEqual(args[args.index('-pix_fmt') + 1], fmt)
            args = feeder_command(Screen(*dims), dims, 30, fmt)
            vf = args.index('-vf')
            self.assertEqual(args[vf-2:vf], ['-filter_threads', '2'])
            self.assertEqual(args[vf+1:vf+4], [f'format={fmt}', '-threads:v', '1'])
            args = feeder_command(Screen(640, 480), dims, 30, fmt)
            self.assertRegex(args[args.index('-vf') + 1], f'^scale=.*pad=.*format={fmt}$')

    def test_pump_pins_buffer_and_rejects_partial_frames(self):
        cap = Capture((16, 16), 30, queue.SimpleQueue())
        data = b''.join(bytes([i]) * 384 for i in range(9)) + b'incomplete'
        cap.frame = cap.buffers[0]
        cap.feeder = Mock(stdout=io.BytesIO(data))
        pipe = Mock()
        pipe.__enter__ = Mock()
        pipe.__exit__ = Mock(return_value=False)

        def slow_write(frame):
            self.assertIs(frame, cap.buffers[0])
            before = bytes(frame)
            reader = threading.Thread(target=cap.read, args=(cap.feeder, None, cap.generation), daemon=True)
            reader.start()
            reader.join(1)
            self.assertFalse(reader.is_alive())
            self.assertEqual(frame, before)
            self.assertEqual(cap.frame, bytes([8]) * 384)
            self.assertTrue(any(cap.frame is buf for buf in cap.buffers))
            cap.closed.set()

        pipe.write.side_effect = slow_write
        cap.pump(pipe)
        pipe.write.assert_called_once()

    def test_native_camera_crop(self):
        def enumerate_mode(fd, request, buf):
            index, fmt = struct.unpack_from('I4s', buf)
            if index or fmt == b'NV12':
                raise OSError
            if request == 0xc02c564a:
                size = (640, 480) if fmt == b'YUYV' else (1280, 720)
                struct.pack_into('III', buf, 8, 1, *size)
            else:
                struct.pack_into('III', buf, 16, 1, 1, 30)

        with patch.object(camera.fcntl, 'ioctl', enumerate_mode):
            args = camera.camera_command('/dev/null')
        self.assertIn('yuyv422', args)
        self.assertIn('640x480', args)
        self.assertEqual(args[args.index('-framerate') + 1], '30')
        self.assertEqual(args[args.index('-vf') + 1], r'format=yuv422p,crop=min(iw\,ih):min(iw\,ih)')
        fallback = camera.camera_command('/dev/null')
        self.assertNotIn('-input_format', fallback)
        self.assertIn('scale=480:480', fallback[fallback.index('-vf') + 1])
