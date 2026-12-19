import ctypes as ct
import math

import cairo
import gi

gi.require_version('Gtk', '3.0')
gi.require_version('GdkX11', '3.0')
from gi.repository import GdkX11, GLib, Gtk


class XWindowAttributes(ct.Structure):
    _fields_ = [
        ('x', ct.c_int), ('y', ct.c_int), ('width', ct.c_int), ('height', ct.c_int),
        ('border_width', ct.c_int), ('depth', ct.c_int), ('visual', ct.c_void_p),
        ('root', ct.c_ulong), ('window_class', ct.c_int), ('bit_gravity', ct.c_int),
        ('win_gravity', ct.c_int), ('backing_store', ct.c_int), ('backing_planes', ct.c_ulong),
        ('backing_pixel', ct.c_ulong), ('save_under', ct.c_int), ('colormap', ct.c_ulong),
        ('map_installed', ct.c_int), ('map_state', ct.c_int), ('all_event_masks', ct.c_long),
        ('your_event_mask', ct.c_long), ('do_not_propagate_mask', ct.c_long),
        ('override_redirect', ct.c_int), ('screen', ct.c_void_p),
    ]


x11 = ct.CDLL('libX11.so.6')
x11.XInternAtom.restype = ct.c_ulong
x11.XOpenDisplay.restype = ct.c_void_p
x11.XSetErrorHandler.restype = ct.c_void_p
XA_CARDINAL = 6
STRUCTURE_NOTIFY_MASK = 1 << 17
DESTROY_NOTIFY, REPARENT_NOTIFY = 17, 21
XErrorHandler = ct.CFUNCTYPE(ct.c_int, ct.c_void_p, ct.c_void_p)


class XAnyEvent(ct.Structure):
    _fields_ = [('type', ct.c_int), ('serial', ct.c_ulong), ('send_event', ct.c_int),
                ('display', ct.c_void_p), ('window', ct.c_ulong)]


class XEvent(ct.Union):
    _fields_ = [('any', XAnyEvent), ('pad', ct.c_long * 24)]


def frame_extents(connection, xid, width, height):
    atom = x11.XInternAtom(connection, b'_GTK_FRAME_EXTENTS', True)
    if atom:
        kind, count, remaining = ct.c_ulong(), ct.c_ulong(), ct.c_ulong()
        bits = ct.c_int()
        # Xlib expands format-32 properties to native longs, even on LP64.
        values = ct.POINTER(ct.c_ulong)()
        status = x11.XGetWindowProperty(connection, ct.c_ulong(xid), ct.c_ulong(atom),
                                        0, 4, False, XA_CARDINAL, ct.byref(kind), ct.byref(bits),
                                        ct.byref(count), ct.byref(remaining), ct.byref(values))
        try:
            if (not status and kind.value == XA_CARDINAL and bits.value == 32
                    and count.value == 4 and not remaining.value and values):
                left, right, top, bottom = values[:4]
                if left + right < width and top + bottom < height:
                    return left, right, top, bottom
        finally:
            if values:
                x11.XFree(values)
    return 0, 0, 0, 0


def window_geometry(xid):
    display = GdkX11.X11Display.get_default()
    # PyGObject exposes the native Display pointer as the opaque wrapper's hash.
    connection = ct.c_void_p(hash(display.get_xdisplay()))
    attrs = XWindowAttributes()
    x, y, child = ct.c_int(), ct.c_int(), ct.c_ulong()
    display.error_trap_push()  # A foreign window can disappear between requests.
    try:
        if not x11.XGetWindowAttributes(connection, ct.c_ulong(xid), ct.byref(attrs)):
            return None
        if attrs.map_state == 2 and x11.XTranslateCoordinates(
                connection, ct.c_ulong(xid), ct.c_ulong(attrs.root), 0, 0,
                ct.byref(x), ct.byref(y), ct.byref(child)):
            left, right, top, bottom = frame_extents(connection, xid, attrs.width, attrs.height)
            return (x.value + left, y.value + top,
                    attrs.width - left - right, attrs.height - top - bottom)
    finally:
        display.error_trap_pop_ignored()


def watch_window(xid):
    connection = ct.c_void_p(x11.XOpenDisplay(None))
    if not connection:
        return None
    failed = False

    # GDK's error trap only covers its own display. Limit this process-wide
    # handler to setup and forward errors from any other connection.
    @XErrorHandler
    def trap(display, error):
        nonlocal failed
        if display != connection.value:
            return XErrorHandler(previous)(display, error)
        failed = True
        return 0

    previous = x11.XSetErrorHandler(trap)
    try:
        root, parent = ct.c_ulong(), ct.c_ulong()
        children, count = ct.c_void_p(), ct.c_uint()
        x11.XSelectInput(connection, ct.c_ulong(xid), STRUCTURE_NOTIFY_MASK)
        if x11.XQueryTree(connection, ct.c_ulong(xid), ct.byref(root), ct.byref(parent),
                          ct.byref(children), ct.byref(count)):
            if children:
                x11.XFree(children)
            if parent.value and parent.value != root.value:
                x11.XSelectInput(connection, parent, STRUCTURE_NOTIFY_MASK)
        x11.XSync(connection, False)
    finally:
        x11.XSetErrorHandler(ct.c_void_p(previous))
    if failed:
        x11.XCloseDisplay(connection)
        return None
    return connection


class CaptureBorder(Gtk.Window):
    def __init__(self):
        super().__init__(type=Gtk.WindowType.POPUP)
        self.set_decorated(False)
        self.set_app_paintable(True)
        self.set_visual(self.get_screen().get_rgba_visual())
        self.set_keep_above(True)
        self.set_accept_focus(False)
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        self.input_shape_combine_region(cairo.Region())
        self.connection = self.watch = self.timer = self.frame = None
        self.connect('destroy', lambda *_: self.track(None))

    def track(self, screen):
        if self.timer:
            GLib.source_remove(self.timer)
            self.timer = None
        if self.watch:
            GLib.source_remove(self.watch)
            self.watch = None
            x11.XCloseDisplay(self.connection)
            self.connection = None
        if not screen:
            self.hide()
        elif screen.xid:
            self.connection = watch_window(screen.xid)
            if self.connection:
                fd = x11.XConnectionNumber(self.connection)
                self.watch = GLib.io_add_watch(fd, GLib.PRIORITY_DEFAULT, GLib.IO_IN,
                                               self.on_structure, screen)
                # XSync may already have buffered events without leaving the fd readable.
                self.on_structure(fd, GLib.IO_IN, screen)
            else:
                self.follow(screen.xid)
                self.timer = GLib.timeout_add(500, self.follow, screen.xid)
        else:
            self.place(screen.x, screen.y, screen.width, screen.height, False)

    def on_structure(self, fd, condition, screen):
        event = XEvent()
        reparented = False
        while x11.XPending(self.connection):
            x11.XNextEvent(self.connection, ct.byref(event))
            if event.any.type == DESTROY_NOTIFY and event.any.window == screen.xid:
                self.track(None)
                return GLib.SOURCE_REMOVE
            if event.any.type == REPARENT_NOTIFY:
                reparented = True
        if reparented:
            self.track(screen)
            return GLib.SOURCE_REMOVE
        return self.follow(screen.xid)

    def follow(self, xid):
        geometry = window_geometry(xid)
        if geometry:
            self.place(*geometry, True)
        else:
            self.hide()
        return True

    def place(self, x, y, width, height, outside):
        root = self.get_screen().get_root_window()
        scale = root.get_scale_factor()
        left, top = x // scale, y // scale
        right, bottom = math.ceil((x + width) / scale), math.ceil((y + height) / scale)
        pad = 4 if outside else 0
        x, y = max(0, left - pad), max(0, top - pad)
        w = min(root.get_width(), right + pad) - x
        h = min(root.get_height(), bottom + pad) - y
        # Clip the outer edge only: a window flush with the screen must never be painted over.
        inset = 4 - pad
        hole = (left - x + inset, top - y + inset,
                right - left - 2 * inset, bottom - top - 2 * inset)
        frame = (x, y, w, h, hole)
        if not self.frame or frame[2:] != self.frame[2:]:
            if min(w, h) <= 0:
                self.hide()
                return
            ring = cairo.Region(cairo.RectangleInt(0, 0, w, h))
            if min(hole[2:]) > 0:
                ring.subtract(cairo.Region(cairo.RectangleInt(*hole)))
            if ring.is_empty():
                self.hide()
                return
            self.shape_combine_region(ring)
            self.resize(w, h)
            self.queue_draw()
        if self.frame != frame:
            self.frame = frame
            self.move(x, y)
        if not self.get_visible():
            self.show()

    def do_draw(self, cr):
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgb(.13, .90, .42)
        cr.paint()
        cr.set_source_rgba(0, .25, .1, .7)
        cr.rectangle(*self.frame[-1])
        cr.set_line_width(2)
        cr.stroke()
        return True
