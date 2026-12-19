import ctypes as ct
import os
import time
import unittest
from unittest.mock import patch

from x11_rtmp import devices
from x11_rtmp.capture_border import CaptureBorder, GLib, Gtk, window_geometry, x11


@unittest.skipUnless(os.getenv('DISPLAY'), 'requires X11')
class CaptureBorderTest(unittest.TestCase):
    def test_monitor_flags_and_exclusion(self):
        with patch.object(CaptureBorder, 'input_shape_combine_region') as shape, \
                patch.object(CaptureBorder, 'set_keep_above') as above:
            border = CaptureBorder()
        self.addCleanup(border.destroy)
        above.assert_called_once_with(True)
        self.assertTrue(shape.call_args.args[0].is_empty())
        self.assertFalse(border.get_decorated())
        self.assertFalse(border.get_accept_focus())
        self.assertTrue(border.get_skip_taskbar_hint())
        self.assertTrue(border.get_skip_pager_hint())
        border.track(devices.Screen(640, 480, 32, 50))
        self.assertEqual(border.frame[:4], (32, 50, 640, 480))
        self.assertIsNone(border.timer)
        xid = border.get_window().get_xid()
        line = f'{xid:#x} 0 {os.getpid()} 32 50 640 480 Border.Border host Capture'
        with patch.object(devices, 'query', return_value=[line]) as query:
            self.assertEqual(devices.windows(), {})
            query.assert_called_once_with('/usr/bin/wmctrl', '-lpGx')

    def test_gtk_frame_extents(self):
        target = Gtk.Window(type=Gtk.WindowType.POPUP)
        self.addCleanup(target.destroy)
        target.move(80, 90)
        target.resize(300, 200)
        target.show()
        xid = target.get_window().get_xid()
        display = ct.c_void_p(hash(target.get_display().get_xdisplay()))
        atom = x11.XInternAtom(display, b'_GTK_FRAME_EXTENTS', False)
        raw = (80, 90, 300, 200)
        self.assertEqual(window_geometry(xid), raw)
        for extents, expected in [((26, 26, 23, 29), (106, 113, 248, 148)),
                                  ((150, 150, 1, 1), raw), ((1, 1, 150, 60), raw),
                                  ((1, 2, 3), raw), ((1, 2, 3, 4, 5), raw)]:
            values = (ct.c_ulong * len(extents))(*extents)
            x11.XChangeProperty(display, ct.c_ulong(xid), ct.c_ulong(atom), 6, 32, 0, values, len(values))
            self.assertEqual(window_geometry(xid), expected)

    def wait_for(self, predicate):
        deadline = time.monotonic() + .1
        while not predicate() and time.monotonic() < deadline:
            GLib.MainContext.default().iteration(False)
        self.assertTrue(predicate())

    def test_frame_parent_move(self):
        border = CaptureBorder()
        self.addCleanup(border.destroy)
        display = ct.c_void_p(hash(border.get_display().get_xdisplay()))
        root = border.get_screen().get_root_window().get_xid()
        parent = ct.c_ulong(x11.XCreateSimpleWindow(display, ct.c_ulong(root), 40, 50, 300, 250, 0, 0, 0))
        self.addCleanup(x11.XDestroyWindow, display, parent)
        child = ct.c_ulong(x11.XCreateSimpleWindow(display, parent, 10, 15, 200, 160, 0, 0, 0))
        x11.XMapWindow(display, parent)
        x11.XMapWindow(display, child)
        border.get_display().sync()
        border.track(devices.Screen(200, 160, xid=child.value))
        self.assertEqual(border.frame[:2], (46, 61))
        x11.XMoveWindow(display, parent, 100, 120)
        border.get_display().flush()
        self.wait_for(lambda: border.get_position() == (106, 131))

    def test_window_tracking_and_teardown(self):
        border = CaptureBorder()
        self.addCleanup(border.destroy)
        target = Gtk.Window(type=Gtk.WindowType.POPUP)
        self.addCleanup(target.destroy)
        target.move(0, 2)
        target.resize(200, 160)
        target.show()
        target.get_display().sync()
        xid = target.get_window().get_xid()
        screen = devices.Screen(200, 160, xid=xid)
        border.track(screen)
        self.assertIsNone(border.timer)
        self.assertIsNotNone(border.watch)
        self.assertEqual(border.frame, (0, 0, 204, 166, (0, 2, 200, 160)))
        start = time.monotonic()
        target.move(100, 80)
        target.resize(250, 180)
        target.get_display().flush()
        self.wait_for(lambda: border.frame[:4] == (96, 76, 258, 188) and border.get_position() == (96, 76))
        self.assertLess(time.monotonic() - start, .1)
        for action, visible in ((target.hide, False), (target.show, True)):
            action()
            target.get_display().flush()
            self.wait_for(lambda: border.get_visible() == visible)

        def check_closed(stop):
            watch = border.watch
            self.assertIsNotNone(border.connection)
            fd = x11.XConnectionNumber(border.connection)
            stop()
            border.get_display().flush()
            self.wait_for(lambda: border.watch is None)
            self.assertIsNone(GLib.MainContext.default().find_source_by_id(watch))
            with self.assertRaises(OSError):
                os.fstat(fd)

        check_closed(lambda: border.track(None))
        border.track(screen)
        check_closed(border.destroy)
        border = CaptureBorder()
        self.addCleanup(border.destroy)
        border.track(screen)
        check_closed(target.destroy)
        self.assertFalse(border.get_visible())
