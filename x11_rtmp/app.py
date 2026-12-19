import signal

from .ui import Gdk, GLib, Gtk, Window


def main():
    app_id = 'x11-rtmp'
    GLib.set_prgname(app_id)
    Gdk.set_program_class(app_id)
    GLib.set_application_name('X11 RTMP')
    window = Window()
    for sig in (signal.SIGINT, signal.SIGTERM):
        GLib.unix_signal_add(GLib.PRIORITY_HIGH, sig, window.destroy)
    window.show_all()
    Gtk.main()
