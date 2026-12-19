"""Embedded circular camera window, adapted from cam-bubble."""

from pathlib import Path
import fcntl
import math
import struct
import subprocess
import threading

import cairo
import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

from .capture import ffmpeg_env
from .i18n import t

CAPTURE = 480  # internal camera frame size (square); the window scales it


def camera_mode(device):
    # Linux V4L2 discrete frame sizes and intervals; never set the live device's format.
    modes = []
    try:
        with open(device, 'rb', buffering=0) as camera:
            for fourcc, name in ((b'YUYV', 'yuyv422'), (b'NV12', 'nv12'), (b'MJPG', 'mjpeg')):
                for index in range(128):
                    size = bytearray(44)
                    struct.pack_into('I4s', size, 0, index, fourcc)
                    try:
                        fcntl.ioctl(camera, 0xc02c564a, size)  # VIDIOC_ENUM_FRAMESIZES
                    except OSError:
                        break
                    kind, w, h = struct.unpack_from('III', size, 8)
                    if kind != 1 or min(w, h) < CAPTURE:
                        continue
                    for i in range(64):
                        interval = bytearray(52)
                        struct.pack_into('I4sII', interval, 0, i, fourcc, w, h)
                        try:
                            fcntl.ioctl(camera, 0xc034564b, interval)  # VIDIOC_ENUM_FRAMEINTERVALS
                        except OSError:
                            break
                        kind, num, den = struct.unpack_from('III', interval, 16)
                        if kind == 1 and num and den / num in (24, 30):
                            modes.append((w * h, name == 'mjpeg', den // num, name, w, h))
    except OSError:
        return None
    if modes:
        _, _, fps, name, w, h = min(modes)
        return name, w, h, fps


def camera_command(device):
    mode = camera_mode(device)
    options = []
    if mode:
        name, w, h, fps = mode
        options = ['-input_format', name, '-video_size', f'{w}x{h}', '-framerate', str(fps)]
    filters = [] if mode else ['fps=30']
    # Planar 4:2:2 lets FFmpeg crop before the expensive BGRA conversion.
    if mode and name == 'yuyv422':
        filters.append('format=yuv422p')
    filters.append(r'crop=min(iw\,ih):min(iw\,ih)')
    if not mode or min(w, h) != CAPTURE:
        filters.append(f'scale={CAPTURE}:{CAPTURE}:flags=fast_bilinear')
    return ['/usr/bin/ffmpeg', '-nostdin', '-loglevel', 'error', '-filter_threads', '1',
            '-f', 'v4l2', *options, '-threads', '1', '-i', device, '-vf', ','.join(filters),
            '-pix_fmt', 'bgra', '-threads:v', '1', '-f', 'rawvideo', '-']


class CamBubble(Gtk.Window):
    def __init__(self, device='/dev/video0', size=320, ontop=True, *, x=-1, y=-1,
                 mirror=False, border=True):
        if not Path(device).is_char_device():
            raise FileNotFoundError(device)
        super().__init__(type=Gtk.WindowType.TOPLEVEL)
        self.failed = False
        self.set_decorated(False)
        self.set_resizable(True)
        self.set_keep_above(ontop)
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        self.set_app_paintable(True)
        self.set_title(t('bubble'))
        self.set_default_size(size, size)
        self.resize(size, size)

        screen = self.get_screen()
        visual = screen.get_rgba_visual()
        if visual is not None:
            self.set_visual(visual)
        self.connect('size-allocate', self._shape)

        self.connect("draw", self.on_draw)
        self.connect("button-press-event", self.on_press)
        self.connect("motion-notify-event", self.on_motion)
        self.connect("scroll-event", self.on_scroll)
        self.connect("key-press-event", self.on_key)
        self.add_events(Gdk.EventMask.BUTTON_PRESS_MASK
                        | Gdk.EventMask.BUTTON_MOTION_MASK
                        | Gdk.EventMask.SMOOTH_SCROLL_MASK
                        | Gdk.EventMask.SCROLL_MASK
                        | Gdk.EventMask.KEY_PRESS_MASK)

        # camera pipeline -> raw BGRA frames on stdout
        cmd = camera_command(device)
        try:
            self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                         env=ffmpeg_env())
        except OSError:
            self.destroy()
            raise
        self.frame_bytes = CAPTURE * CAPTURE * 4
        self.lock = threading.Lock()
        self.buffers = [bytearray(self.frame_bytes) for _ in range(3)]
        self.pending = self._buf = self.surface = None
        self.timer = None
        self.stopped = False
        self._drag = None
        self.menu_labels = []
        self.paused = False
        self.mirror = mirror
        self.border = border
        self.ontop = ontop
        self.reader = threading.Thread(target=self._reader, daemon=True)
        self.reader.start()
        self.connect('destroy', self._stop)

        display = self.get_display()
        if x >= 0 and y >= 0:
            geo = display.get_monitor_at_point(x, y).get_geometry()
        else:
            geo = display.get_monitor(0).get_geometry()
            x, y = geo.x + geo.width - size - 40, geo.y + geo.height - size - 80
        self.x = max(geo.x, min(x, geo.x + geo.width - size))
        self.y = max(geo.y, min(y, geo.y + geo.height - size))
        self.size = size
        self.connect('configure-event', self._configure)
        self.move(self.x, self.y)

    def _configure(self, widget, event):
        # GTK may have unrealized the window by the time destroy handlers run.
        self.size, self.x, self.y = event.width, event.x, event.y

    def state(self):
        return self.size, self.x, self.y, self.mirror, self.border, self.ontop

    # ---------- camera ----------
    def _reader(self):
        with self.lock:
            buf = self.buffers.pop()
        while self.proc.stdout.readinto(buf) == self.frame_bytes:
            with self.lock:
                if self.stopped or self.paused:
                    continue  # Drain stdout so FFmpeg can finish a pending write on exit.
                if self.pending is not None:
                    self.buffers.append(self.pending)
                self.pending = buf
                buf = self.buffers.pop()
                if self.timer is None:
                    self.timer = GLib.idle_add(self._tick)
        with self.lock:
            if not self.stopped:
                self.failed = True
                if self.timer is None:
                    self.timer = GLib.idle_add(self._tick)

    def _stop(self, *_):
        with self.lock:
            self.stopped = True
            if self.timer is not None:
                GLib.source_remove(self.timer)
        if self.proc.poll() is None:
            self.proc.terminate()
        try:
            self.proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.reader.join()
        self.proc.stdout.close()

    def _tick(self):
        with self.lock:
            self.timer = None
            if not self.failed:
                if self.paused or self.pending is None:
                    return False
                if self._buf is not None:
                    self.buffers.append(self._buf)
                self._buf, self.pending = self.pending, None
                self.surface = cairo.ImageSurface.create_for_data(
                    self._buf, cairo.FORMAT_ARGB32, CAPTURE, CAPTURE, CAPTURE * 4)
                self.queue_draw()
                return False
        self.destroy()
        return False

    # ---------- drawing ----------
    def on_draw(self, widget, cr):
        cx, cy, r, path = self.circle

        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)

        cr.save()
        cr.append_path(path)
        cr.clip()
        if self.surface is not None:
            cr.translate(cx - r, cy - r)
            cr.scale((2 * r) / CAPTURE, (2 * r) / CAPTURE)
            if self.mirror:
                cr.translate(CAPTURE, 0)
                cr.scale(-1, 1)
            cr.set_source_surface(self.surface, 0, 0)
            cr.paint()
        else:
            cr.set_source_rgb(0.12, 0.12, 0.14)
            cr.paint()
        cr.restore()

        if self.border:
            cr.append_path(path)
            cr.set_line_width(3)
            cr.set_source_rgba(1, 1, 1, 0.85)
            cr.stroke()
        return False

    def _shape(self, widget, allocation):
        w, h = allocation.width, allocation.height
        r = min(w, h) / 2.0 - 3
        surf = cairo.ImageSurface(cairo.FORMAT_A1, w, h)
        c = cairo.Context(surf)
        c.arc(w / 2.0, h / 2.0, r, 0, 2 * math.pi)
        self.circle = (w / 2.0, h / 2.0, r, c.copy_path())
        c.fill()
        region = Gdk.cairo_region_create_from_surface(surf)
        self.input_shape_combine_region(region)

    # ---------- mouse ----------
    def on_press(self, widget, event):
        if event.button == 1:
            x, y = self.get_position()
            self._drag = (event.x_root - x, event.y_root - y)
        elif event.button == 3:
            self._menu().popup_at_pointer(event)
        return True

    def on_motion(self, widget, event):
        if self._drag:
            self.move(int(event.x_root - self._drag[0]),
                      int(event.y_root - self._drag[1]))
        return True

    def on_scroll(self, widget, event):
        if event.direction == Gdk.ScrollDirection.SMOOTH:
            dy = event.delta_y
        elif event.direction == Gdk.ScrollDirection.UP:
            dy = -1.0
        elif event.direction == Gdk.ScrollDirection.DOWN:
            dy = 1.0
        else:
            return True
        w, h = self.get_size()
        n = max(120, min(900, int(w - dy * 40)))
        if n != w:
            self._set_size(n)
        return True

    def apply_language(self):
        self.set_title(t('bubble'))
        for item, key, args in self.menu_labels:
            item.set_label(t(key, *args))

    def _menu(self):
        m = Gtk.Menu()
        self.menu_labels = []

        def check(key, value, cb):
            it = Gtk.CheckMenuItem()
            self.menu_labels.append((it, key, ()))
            it.set_active(value)
            it.connect("toggled", lambda w: cb(w.get_active()))
            m.append(it)

        def act(key, cb, *args):
            it = Gtk.MenuItem()
            self.menu_labels.append((it, key, args))
            it.connect("activate", lambda _w: cb())
            m.append(it)

        act('unpause' if self.paused else 'pause', self._toggle_pause)
        check('mirror', self.mirror, self._set_mirror)
        check('border', self.border, self._set_border)
        check('ontop', self.ontop, self._set_ontop)
        m.append(Gtk.SeparatorMenuItem())
        for n in (200, 280, 360, 480):
            act('bubble_size', lambda n=n: self._set_size(n), n)
        m.append(Gtk.SeparatorMenuItem())
        act('close', self.destroy)
        self.apply_language()
        m.show_all()
        return m

    def _toggle_pause(self):
        self.paused = not self.paused

    def _set_mirror(self, v):
        self.mirror = v
        self.queue_draw()

    def _set_border(self, v):
        self.border = v
        self.queue_draw()

    def _set_ontop(self, v):
        self.ontop = v
        self.set_keep_above(v)

    def _set_size(self, n):
        self.resize(n, n)

    def on_key(self, widget, event):
        if event.keyval in (Gdk.KEY_Escape, Gdk.KEY_q):
            self.destroy()
        return True
