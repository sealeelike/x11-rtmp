import os
import queue
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cairo

from x11_rtmp.proxy_bridge import FlowSample
from x11_rtmp.telemetry import Health, Telemetry
from x11_rtmp.streamer import Stream

from x11_rtmp import camera_bubble, ui


def settle():
    loop = ui.GLib.MainLoop()
    ui.GLib.timeout_add(350, loop.quit)
    loop.run()


@unittest.skipUnless(os.getenv('DISPLAY'), 'requires X11')
class WindowTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(ui.i18n.set_language, 'auto')
        for mock in (patch.object(ui, 'load', lambda: ui.Config(language='zh', server='rtmp://peertube.example.com:1935/live')), patch.object(ui, 'save'),
                     patch.object(ui.Window, 'scan', return_value=True)):
            mock.start()
            self.addCleanup(mock.stop)
        self.window = ui.Window()
        self.addCleanup(self.window.destroy)
        self.assertEqual(self.window.stack.get_visible_child_name(), 'connection')
        self.window.stack.set_visible_child_name('video')
        self.window.show_all()

    @patch('x11_rtmp.ui.AudioMixer')
    def test_tab_traversal_and_click_focus(self, mixer):
        w = self.window
        mixer.return_value.channels = {}
        w.refresh_audio({'mic': 'USB'})
        mic = w.channels['mic']
        mic.switch.set_active(True)
        choose, reset = w.preview.get_parent().get_children()[-2:]
        header = [w.start, w.brb, w.stamp, w.mute, w.camera, *w.switcher.get_children()]
        pages = [(w.video, [w.screen, w.encoder, w.size, w.fps, w.bitrate, choose, reset, w.capture_border]),
                 (w.audio, [mic.scale, mic.ratio, mic.switch, w.auto_balance, w.auto]),
                 (w.connection, [w.server, w.key, w.proxy, w.host, w.port]),
                 (w.logs, [w.clear_log, w.copy_log, w.auto_scroll, w.logview])]
        w.get_window().focus(ui.Gdk.CURRENT_TIME)  # Xvfb has no window manager.
        for page, controls in pages:
            w.stack.set_visible_child(page)
            settle()
            path = header + controls
            for widget in path + [w.menu_button]:
                if isinstance(widget, (ui.Gtk.Button, ui.Gtk.Switch)):
                    self.assertFalse(widget.get_focus_on_click())
                elif isinstance(widget, ui.Gtk.Entry):  # Includes spin buttons.
                    self.assertTrue(widget.get_focus_on_click())
            for direction, expected in ((ui.Gtk.DirectionType.TAB_FORWARD, path),
                                        (ui.Gtk.DirectionType.TAB_BACKWARD, path[::-1])):
                w.set_focus(None)
                # From no focus, GTK visits the content before the titlebar in both directions.
                for widget in expected + [w.menu_button] + expected[:1]:
                    self.assertTrue(w.child_focus(direction))
                    focus = w.get_focus()
                    self.assertNotIsInstance(focus, ui.Gtk.ListBoxRow)
                    # GTK focuses the internal toggle of a combo box.
                    self.assertIs(focus.get_ancestor(ui.Gtk.ComboBox) or focus, widget)

    def test_tab_shortcuts(self):
        w = self.window
        self.assertFalse(w.logview.get_accepts_tab())
        w.get_window().focus(ui.Gdk.CURRENT_TIME)
        settle()

        def press(key, modifiers=0):
            event = ui.Gdk.Event.new(ui.Gdk.EventType.KEY_PRESS)
            event.window = w.get_window()
            event.keyval = key
            event.state = modifiers
            self.assertTrue(w.emit('key-press-event', event))

        for index, (name, focus) in enumerate(zip(('video', 'audio', 'connection', 'logs'),
                                                  (w.bitrate, w.auto_balance, w.server, w.logview))):
            press(ui.Gdk.KEY_1 + index, ui.Gdk.ModifierType.MOD1_MASK)
            self.assertEqual(w.stack.get_visible_child_name(), name)
            focus.grab_focus()
        press(ui.Gdk.KEY_1, ui.Gdk.ModifierType.MOD1_MASK)
        self.assertIs(w.stack.get_visible_child(), w.video)
        buttons = w.switcher.get_children()
        buttons[0].grab_focus()
        press(ui.Gdk.KEY_Right)
        self.assertIs(w.stack.get_visible_child(), w.audio)
        self.assertIs(w.get_focus(), buttons[1])
        press(ui.Gdk.KEY_Left)
        self.assertIs(w.stack.get_visible_child(), w.video)
        self.assertIs(w.get_focus(), buttons[0])

    def test_language_menu(self):
        w = self.window
        self.assertIsInstance(w.get_titlebar(), ui.Gtk.HeaderBar)
        self.assertTrue(w.header.get_show_close_button())
        self.assertIsInstance(w.menu_button, ui.Gtk.MenuButton)
        self.assertIsInstance(w.menu_button.get_popover(), ui.Gtk.Popover)
        self.assertFalse(w.menu_button.get_focus_on_click())
        self.assertEqual(w.menu_button.get_child().get_icon_name()[0], 'open-menu-symbolic')
        self.assertEqual([b.get_label() for b in w.language_buttons.values()], ['跟随系统', '中文', 'English'])
        w.proxy.set_active_id('direct')
        w.fps.set_active_id('24')
        w.apply_devices({'*': ui.devices.Screen(1920, 1080)}, {'mic': 'USB'})
        controls = (w.proxy, w.encoder, w.size, w.fps, w.screen)
        ids = [c.get_active_id() for c in controls]
        w.clear_log.clicked()
        w.start_stop()
        self.assertIn('推流密钥', w.notice.get_text())
        settle()
        widths = []
        w.connect('size-allocate', lambda *_: widths.append(w.get_size().width))
        with patch.dict(os.environ, {'LC_ALL': 'en_US.UTF-8'}):
            for language in ('en', 'zh', 'auto'):
                w.language_buttons[language].set_active(True)
                settle()
                zh = language == 'zh'
                title = 'X11 RTMP'
                self.assertEqual(w.header.get_title(), title)
                self.assertEqual(w.get_title(), title)
                self.assertEqual(w.cfg.language, language)
                self.assertEqual(ui.save.call_args.args[0].language, language)
                self.assertEqual(w.start.get_label(), '开始直播' if zh else 'Start Stream')
                self.assertEqual(w.brb.get_label(), '暂离 (BRB)' if zh else 'BRB')
                self.assertEqual(w.mute_label.get_text(), '静音' if zh else 'Mute')
                self.assertEqual(w.filename.get_text(), '默认图片' if zh else 'Default image')
                self.assertEqual(w.copy_log.get_label(), '复制日志' if zh else 'Copy')
                self.assertIn('推流密钥' if zh else 'stream key', w.notice.get_text())
                self.assertEqual([w.stack.child_get_property(p, 'title') for p in w.stack.get_children()],
                                 ['画面', '音频', '连接', '日志'] if zh else ['Video', 'Audio', 'Connection', 'Logs'])
                self.assertEqual([h.get_text() for h in w.audio.get_children()[::2]],
                                 ['输入通道', '混音选项'] if zh else ['Input Channels', 'Mixer Options'])
                self.assertEqual([c.get_active_id() for c in controls], ids)
                self.assertEqual(w.size.get_active_text(), '原分辨率' if zh else 'Original')
                self.assertEqual(w.proxy.get_active_text(), '直连' if zh else 'Direct')
                self.assertIn('自动' if zh else 'Automatic', w.encoder.get_active_text())
                self.assertIn('整个桌面' if zh else 'Entire Desktop', w.source_summary.get_text())
                self.assertEqual(w.get_size().width, 530)
                self.assertEqual(w.language_buttons['auto'].get_label(), '跟随系统' if zh else 'Follow System')
                self.assertEqual(w.channels['mic'].icon.get_tooltip_text(), '麦克风' if zh else 'Microphone')
                labels = w.mix_options.get_children()[0].get_child().get_children()[0]
                balance, info = labels.get_children()
                self.assertEqual(balance.get_text(), '平衡音量' if zh else 'Balance Volume')
                self.assertIn('自动平衡' if zh else 'Balance channel volumes', info.get_tooltip_text())
                self.assertFalse(w.filename.get_layout().is_ellipsized())
        self.assertEqual(set(widths), {530})
        self.assertEqual(self.log_text().count('CTRL'), 3)
        self.assertIn('CTRL  Language switched → Chinese', self.log_text())
        self.assertIn('CTRL  Language switched → Follow System', self.log_text())

    def test_language_geometry_every_tab(self):
        self.check_language_geometry(self.window)

    def test_language_geometry_scaled_fonts(self):
        settings = ui.Gtk.Settings.get_default()
        for prop, value in (('gtk-font-name', 'Ubuntu Sans 11'), ('gtk-xft-dpi', 120 * 1024)):
            self.addCleanup(settings.set_property, prop, settings.get_property(prop))
            settings.set_property(prop, value)
        with patch.object(ui, 'load', return_value=ui.Config(language='en')):
            window = ui.Window()
        self.addCleanup(window.destroy)
        window.show_all()
        self.check_language_geometry(window)

    def check_language_geometry(self, w):
        w.refresh_audio({str(i): 'USB' for i in range(4)})
        settle()
        frame = w.source_summary.get_ancestor(ui.Gtk.Frame)
        first, *_, last = frame.get_child().get_children()
        widths = set()
        handler = w.connect('size-allocate', lambda *_: widths.add(w.get_size().width))
        for page in w.stack.get_children():
            w.stack.set_visible_child(page)
            settle()
            for language in ('zh', 'en', 'zh'):
                with self.subTest(tab=w.current_tab, language=language):
                    w.language_buttons[language].set_active(True)
                    settle()
                    if page is w.audio:
                        w.auto_balance.set_active(language == 'zh')
                        settle()
                    self.assertLessEqual(w.get_preferred_width().minimum_width, 530)
                    self.assertEqual(w.get_size().width, 530)
                    self.assertEqual(w.window_width, 530)
                    self.assertEqual(w.tab_heights, ui.DEFAULT_TAB_HEIGHTS)
                    top = first.translate_coordinates(frame, 0, 0)[1]
                    bottom = last.translate_coordinates(frame, 0, last.get_allocated_height())[1]
                    self.assertAlmostEqual(top, frame.get_allocated_height() - bottom, delta=2)
                    if page is not w.logs:
                        self.assertEqual(w.get_size().height, w.base.get_preferred_height().natural_height)
                        row = page.get_children()[-1]
                        if page is w.video:
                            labels, switch = row.get_child().get_children()
                            self.assertIs(switch, w.capture_border)
                            self.assertFalse(row.get_can_focus())
                            title = '捕获边框' if language == 'zh' else 'Capture Border'
                            self.assertEqual(labels.get_children()[0].get_text(), title)
                            self.assertEqual(w.base.get_margin_top(), w.base.get_margin_bottom())
                        end = row.translate_coordinates(w.base, 0, row.get_allocated_height())[1]
                        self.assertEqual(w.get_size().height - w.base.get_margin_top() - end, 12)
        w.disconnect(handler)
        self.assertEqual(widths, {530})

    def test_live_language_switch(self):
        w = self.window
        stream = self.start_fake()
        w.brb.clicked()
        stream.requests.get_nowait()
        stream.mixer.reset_mock()
        w.clear_log.clicked()
        for language in ('en', 'zh'):
            w.language_buttons[language].set_active(True)
            settle()
            zh = language == 'zh'
            self.assertIs(w.stream, stream)
            self.assertTrue(stream.requests.empty())
            stream.switch_source.assert_not_called()
            stream.mixer.configure.assert_not_called()
            stream.close_async.assert_not_called()
            self.assertEqual(w.state.get_text(), '直播中' if zh else 'Live')
            self.assertTrue(w.state.get_style_context().has_class('good'))
            self.assertFalse(w.state.get_style_context().has_class('bad'))
            self.assertEqual(w.start.get_label(), '停止直播' if zh else 'Stop Stream')
            self.assertEqual(w.brb.get_label(), '恢复画面' if zh else 'Resume')
            self.assertFalse(w.brb.get_sensitive())
            self.assertEqual(w.health.get_text(), w.signal.level.label)
            self.assertIn('积压' if zh else 'Queue', w.inspector.get_tooltip_text())
            self.assertEqual(w.audio_summary.get_text(), '已选 1 路 · 自动平衡' if zh else '1 selected · Balanced')
            self.assertEqual(w.get_size().width, 530)
            headings = []
            for value in (w.source_summary, w.audio_summary, *w.values):
                heading = value.get_parent().get_children()[0]
                headings.append(heading.get_text())
                for label in (heading, value):
                    self.assertLessEqual(label.get_layout().get_pixel_size()[0], label.get_allocated_width())
            self.assertEqual(headings, ['画面来源', '音频通道', '实时速率', '总计流量', '发送积压', '发送进度',
                                        '发送停滞', '丢帧', '画面', '帧率', '编码器'] if zh else
                             ['Source', 'Audio Channels', 'Upload Rate', 'Total Sent', 'Send Queue',
                              'Progress', 'Send Stall', 'Dropped', 'Video', 'Frame Rate', 'Encoder'])
        self.assertEqual(self.log_text().count('CTRL'), 2)

    def test_proxy_switch(self):
        w = self.window
        for mode, host, port in [('socks5', 'socks.test', 9001), ('http', 'http.test', 9002)]:
            w.proxy.set_active_id(mode)
            self.assertEqual((w.host.get_text(), w.port.get_value_as_int()), ui.Config(proxy=mode).proxy_endpoint())
            w.host.set_text(host)
            w.port.set_text(str(port))
        w.proxy.set_active_id('direct')
        self.assertFalse(w.host.get_sensitive())
        self.assertFalse(w.port.get_sensitive())
        self.assertIsNone(w.config().proxy_endpoint())
        for mode, host, port in [('socks5', 'socks.test', 9001), ('http', 'http.test', 9002)]:
            w.proxy.set_active_id(mode)
            self.assertTrue(w.host.get_sensitive() and w.port.get_sensitive())
            self.assertEqual((w.host.get_text(), w.port.get_value_as_int()), (host, port))
            self.assertEqual(w.config().proxy_endpoint(), (host, port))

    def test_signal_icon(self):
        w = self.window
        for level in Health:
            w.show_health(level)
            self.assertEqual(w.health.get_text(), level.label)
            surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 34, 24)
            w.signal.do_draw(cairo.Context(surface))
            surface.flush()
            alpha = [surface.get_data()[20*surface.get_stride() + x*4 + 3] for x in (4, 13, 22, 31)]
            self.assertEqual(sum(a == 255 for a in alpha), level.bars)
            self.assertTrue(all(alpha))

    def test_source_combo(self):
        w = self.window
        w.key.set_text('secret-key')
        title = 'secret-key ' + 'X' * 1000
        screens = {'a': ui.devices.Screen(1920, 1080), 'b': ui.devices.Screen(640, 480, xid=1, title=title)}
        sources = {'mic': title}
        w.apply_devices(screens, sources)
        self.assertEqual(self.log_text(), '')
        self.assertFalse(hasattr(ui, 'SourceButton'))
        self.assertIs(type(w.screen), ui.Gtk.ComboBoxText)
        self.assertTrue(w.screen.get_hexpand())
        renderer, = w.screen.get_cells()
        self.assertIsInstance(renderer, ui.Gtk.CellRendererText)
        self.assertEqual(renderer.props.ellipsize, ui.Pango.EllipsizeMode.END)
        w.screen.set_active_id('b')
        settle()
        text = screens['b'].label('b')
        self.assertEqual(w.screen.get_active_text(), text)
        self.assertEqual(w.screen.get_tooltip_text(), text)
        self.assertEqual(w.source_summary.get_text(), text)
        self.assertEqual(w.source_summary.get_tooltip_text(), text)
        self.assertTrue(w.source_summary.get_layout().is_ellipsized())
        self.assertEqual(w.get_size().width, 530)
        deleted = Mock()
        w.screen.get_model().connect('row-deleted', deleted)
        w.apply_devices(dict(screens), sources)
        w.apply_devices({**screens, 'a': ui.devices.Screen(1920, 1080, x=5)}, sources)
        deleted.assert_not_called()
        w.channels['mic'].switch.set_active(True)
        before = self.log_text()
        self.assertNotIn('secret-key', before)
        w.apply_devices({**screens, 'c': screens['a']}, {**sources, 'usb': 'USB'})
        self.assertIn('CTRL  Source selected → Window: ***', before)
        self.assertIn('CTRL  Audio channel enabled → ***', before)
        self.assertEqual((w.screen.get_active_id(), w.selected_audio()), ('b', ['mic']))
        self.assertEqual(self.log_text(), before)

    def test_idle_controls_and_settings(self):
        w = self.window
        w.apply_devices(w.monitors, {'mic': '麦克风'})
        w.channels['mic'].switch.set_active(True)
        for active in (True, False):
            w.stamp.set_active(active)
            w.mute.set_active(active)
            w.brb.clicked()
            w.auto.set_active(not active)
        w.proxy.set_active_id('direct')
        w.proxy.set_active_id('socks5')
        w.size.set_active_id('1280x720')
        w.fps.set_active_id('24')
        w.bitrate.set_value(3000)
        w.encoder.set_active_id('vaapi')
        self.assertEqual([line[10:] for line in self.log_text().splitlines()], ['CTRL  ' + msg for msg in (
            'Audio channel enabled → 麦克风 (Microphone)', 'Timestamp enabled', 'Audio muted', 'BRB enabled',
            'Mute on BRB disabled', 'Timestamp disabled', 'Audio unmuted', 'BRB disabled', 'Mute on BRB enabled',
            'Proxy mode changed → Direct', 'Proxy mode changed → SOCKS5 (127.0.0.1:7891)',
            'Resolution changed → 1280x720', 'Frame Rate changed → 24 fps', 'Bitrate changed → 3000k',
            'Encoder changed → GPU (VAAPI)')])

    def test_four_channel_audio_natural_height_and_tab_sizes(self):
        w = self.window
        w.refresh_audio({str(i): 'USB' for i in range(4)})
        w.stack.set_visible_child(w.audio)
        settle()
        self.assertEqual(w.get_size(), (530, w.base.get_preferred_height().natural_height))
        self.assertEqual(w.stack.get_allocated_height(), w.audio.get_allocated_height())
        for page in (w.video, w.connection):
            w.stack.set_visible_child(page)
            settle()
            self.assertEqual(w.get_size(), (530, w.base.get_preferred_height().natural_height))

    def test_shared_width_and_logs_height_round_trip(self):
        w = self.window
        w.stack.set_visible_child(w.logs)
        settle()
        w.resize(640, 760)
        settle()
        self.assertEqual(w.get_size(), (640, 760))
        self.assertEqual(w.window_width, 640)
        self.assertEqual(w.tab_heights['logs'], 760)
        w.stack.set_visible_child(w.video)
        settle()
        self.assertEqual(w.get_size(), (640, w.base.get_preferred_height().natural_height))
        w.stack.set_visible_child(w.logs)
        settle()
        self.assertEqual(w.get_size(), (640, 760))

    def test_restore_active_tab(self):
        w = self.window
        w.key.set_text('test-key')
        w.resize(590, 800)
        settle()
        w.stack.set_visible_child_name('logs')
        settle()
        w.resize(640, 760)
        settle()
        with patch.object(ui, 'save') as save:
            w.destroy()
        cfg = save.call_args.args[0]
        self.assertEqual(cfg.active_tab, 'logs')
        with patch.object(ui, 'load', return_value=cfg):
            restored = ui.Window()
        self.addCleanup(restored.destroy)
        self.assertEqual(restored.get_default_size(), (640, 760))
        restored.show_all()
        settle()
        self.assertEqual(restored.get_size(), (640, 760))
        self.assertEqual(restored.stack.get_visible_child_name(), cfg.active_tab)
        self.assertEqual(restored.logview.get_buffer().get_char_count(), 0)
        restored.stack.set_visible_child(restored.video)
        settle()
        self.assertEqual(restored.get_size(), (640, 800))
        restored.language_buttons['en'].set_active(True)
        settle()
        self.assertEqual(restored.get_size(), (640, 800))
        self.assertEqual(restored.tab_heights['video'], 800)

    def test_stack_geometry(self):
        w = self.window

        def walk(widget):
            yield widget
            if isinstance(widget, ui.Gtk.Container):
                for child in widget.get_children():
                    yield from walk(child)

        def horizontal_bounds(widget):
            return widget.translate_coordinates(w, 0, 0)[0], widget.get_allocated_width()

        w.refresh_audio({'mic': 'USB', 'pc.monitor': 'Stereo'})
        self.assertFalse(any(isinstance(widget, ui.Gtk.Expander) for widget in walk(w)))
        self.assertIsInstance(w.switcher, ui.Gtk.StackSwitcher)
        self.assertIs(w.switcher.get_stack(), w.stack)
        self.assertTrue(all(not b.get_focus_on_click() for b in w.switcher.get_children()))
        self.assertTrue(all(b.get_can_focus() for b in w.switcher.get_children()))
        self.assertTrue(w.switcher.get_homogeneous() and w.switcher.get_hexpand())
        self.assertTrue(w.stack.get_hhomogeneous())
        self.assertFalse(w.stack.get_vhomogeneous())
        pages = w.stack.get_children()
        self.assertEqual([(w.stack.child_get_property(p, 'name'), w.stack.child_get_property(p, 'title'))
                          for p in pages], [('video', '画面'), ('audio', '音频'),
                                            ('connection', '连接'), ('logs', '日志')])
        settle()
        self.assertEqual(w.get_size().height, w.base.get_preferred_height().natural_height)
        self.assertEqual(w.stack.get_allocated_height(), w.video.get_preferred_height().natural_height)
        for page in pages:
            w.stack.set_visible_child(page)
            settle()
            self.assertEqual(w.get_size().width, 530)
            scrolls = [c for c in walk(page) if isinstance(c, ui.Gtk.ScrolledWindow)]
            if page is w.logs:
                self.assertEqual(scrolls, [w.log_scroll])
                self.assertIs(w.log_scroll.get_child(), w.logview)
                self.assertEqual(w.log_scroll.get_shadow_type(), ui.Gtk.ShadowType.IN)
                for widget in (w.clear_log.get_parent(), w.log_scroll):
                    self.assertEqual(horizontal_bounds(widget), horizontal_bounds(w.switcher))
                continue
            self.assertEqual(scrolls, [])
            self.assertEqual(page.get_allocated_height(), page.get_preferred_height().natural_height)
            for group in ([w.inputs, w.mix_options] if page is w.audio else [page]):
                self.assertIsInstance(group, ui.Gtk.ListBox)
                self.assertEqual(group.get_selection_mode(), ui.Gtk.SelectionMode.NONE)
                for index, item in enumerate(group.get_children()):
                    self.assertEqual(horizontal_bounds(item.get_child()), horizontal_bounds(w.switcher))
                    if index:
                        self.assertIsInstance(item.get_header(), ui.Gtk.Separator)
                    else:
                        self.assertIsNone(item.get_header())
        for channel in w.channels.values():
            self.assertFalse(any(isinstance(c, (ui.Gtk.SpinButton, ui.Gtk.LevelBar)) for c in walk(channel)))

    def test_scroll_wheel_does_not_edit_settings(self):
        w = self.window
        w.apply_devices({'a': ui.devices.Screen(800, 600), 'b': ui.devices.Screen(640, 480)}, {'mic': 'USB'})
        for page, widgets in ((w.video, (w.screen, w.bitrate, w.size, w.encoder, w.fps)),
                              (w.connection, (w.port, w.proxy))):
            w.stack.set_visible_child(page)
            settle()
            for widget in widgets:
                read = widget.get_active_id if isinstance(widget, ui.Gtk.ComboBoxText) else widget.get_value
                before = read()
                event = ui.Gdk.Event.new(ui.Gdk.EventType.SCROLL)
                event.scroll.direction = ui.Gdk.ScrollDirection.DOWN
                event.scroll.window = widget.get_window()
                self.assertFalse(widget.emit('scroll-event', event))
                self.assertEqual(read(), before)

    def test_audio_settings_below_channels(self):
        w = self.window
        w.apply_devices(w.monitors, {'mic': 'USB'})
        w.stack.set_visible_child(w.audio)
        inputs, channels, options, settings = w.audio.get_children()
        self.assertEqual((inputs.get_text(), options.get_text()), ('输入通道', '混音选项'))
        for header in (inputs, options):
            self.assertEqual(header.get_margin_top(), 12)
            self.assertEqual(header.get_xalign(), 0)
            self.assertTrue(header.get_style_context().has_class('dim-label'))
        balance, mute = settings.get_children()
        self.assertEqual(channels.get_children(), [w.channels['mic']])
        self.assertTrue(w.auto.is_ancestor(w.audio) and w.auto.is_sensitive())
        self.assertIsNone(balance.get_header())
        self.assertIsInstance(mute.get_header(), ui.Gtk.Separator)
        self.assertFalse(w.auto.is_ancestor(w.video))
        for item, title, switch in ((balance, '平衡音量', w.auto_balance), (mute, 'BRB 自动静音', w.auto)):
            labels, control = item.get_child().get_children()
            self.assertIs(control, switch)
            self.assertEqual(labels.get_orientation(), ui.Gtk.Orientation.HORIZONTAL)
            self.assertEqual([c.get_text() for c in labels if isinstance(c, ui.Gtk.Label)], [title])
        _, info = balance.get_child().get_children()[0].get_children()
        self.assertIsInstance(info, ui.Gtk.Image)
        self.assertEqual(info.get_icon_name()[0], 'dialog-information-symbolic')
        self.assertTrue(info.get_style_context().has_class('dim-label'))
        self.assertFalse(info.get_can_focus())
        self.assertEqual(info.get_tooltip_text(), '自动平衡各通道音量，说话时自动压低背景系统音')
        w.apply_devices(w.monitors, {'other': 'New'})
        self.assertEqual(channels.get_children(), [w.channels['other']])
        self.assertEqual(settings.get_children(), [balance, mute])

    def test_disabled_audio_alignment_and_fixed_widths(self):
        w = self.window

        def left(widget):
            return widget.translate_coordinates(w, 0, 0)[0]

        def right(widget):
            return left(widget) + widget.get_allocated_width()

        w.cfg.audio_volumes = {'mic': 73, 'pc.monitor': 107}
        w.refresh_audio({'mic': 'USB', 'pc.monitor': 'Stereo'})
        with patch('x11_rtmp.audio_mixer.subprocess.Popen') as spawn:
            w.stack.set_visible_child(w.audio)
            self.assertEqual(w.channels['mic'].ratio.get_text(), '73%')
            self.assertEqual(w.channels['pc.monitor'].scale.get_value(), 107)
            for width in (530, 800):
                w.resize(width, w.get_size().height)
                settle()
                self.assertEqual(w.get_size().width, width)
                for group in w.audio.get_children():
                    self.assertEqual((left(group), right(group)), (left(w.switcher), right(w.switcher)))
                for channel in w.channels.values():
                    line = channel.get_child()
                    self.assertEqual(line.get_orientation(), ui.Gtk.Orientation.HORIZONTAL)
                    self.assertEqual((line.get_spacing(), line.get_margin_top(), line.get_margin_bottom()), (10, 6, 6))
                    self.assertEqual(channel.meter.get_margin_start(), 4)
                    self.assertEqual(channel.ratio.get_alignment(), 1)
                    self.assertEqual(channel.ratio.get_valign(), ui.Gtk.Align.CENTER)
                    self.assertEqual(channel.ratio.get_width_chars(), 4)
                    self.assertEqual(channel.ratio.get_max_width_chars(), 4)
                    text_width, _ = channel.ratio.get_layout().get_pixel_size()
                    self.assertGreaterEqual(channel.ratio.get_text_area().width, text_width)
                    percentages = channel.ratio.get_parent()
                    self.assertEqual(percentages.get_children(), [channel.ratio, channel.effective])
                    self.assertEqual(line.get_children(), [channel.icon, channel.title, channel.meter,
                                                            channel.scale, percentages, channel.switch])
                    self.assertEqual(ui.LevelMeter.WIDTH, 88)
                    self.assertEqual(channel.meter.get_allocated_width(), channel.scale.get_allocated_width())
                    self.assertEqual(channel.meter.get_allocated_height(), 6)
                    self.assertEqual(channel.scale.get_allocated_width(), 88)
                    self.assertEqual(left(channel.icon), left(w.switcher))
                    self.assertEqual(right(channel.switch), right(w.switcher))
                    self.assertEqual(right(channel.switch), right(w.auto_balance))
                    self.assertEqual(right(channel.switch), right(w.auto))
                    self.assertTrue(channel.switch.is_sensitive())
                    for control in (channel.meter, channel.scale, channel.ratio):
                        self.assertTrue(control.get_mapped())
                        self.assertFalse(control.is_sensitive())
                    self.assertEqual(channel.meter.level, 0)
            spawn.assert_not_called()
        self.assertIsNone(w.audio_preview)
        self.assertIsNone(w.meter_timer)
        self.assertEqual(w.config().audio_volumes, {'mic': 73, 'pc.monitor': 107})

    @patch('x11_rtmp.ui.AudioMixer')
    def test_audio_tab(self, mixer):
        w = self.window
        sources = {'mic': 'USB', 'pc.monitor': 'Stereo', 'other': 'X' * 400}
        w.apply_devices(w.monitors, sources)
        w.stack.set_visible_child(w.audio)
        mixer.return_value.channels = {}
        mixer.return_value.volumes = {}
        self.assertEqual(w.audio_summary.get_text(), '未选通道')
        settle()
        self.assertEqual(w.get_size().width, 530)
        self.assertIsInstance(w.auto_balance, ui.Gtk.Switch)
        self.assertTrue(w.auto_balance.get_active())
        self.assertEqual(self.log_text(), '')
        mixer.assert_not_called()
        channel = w.channels['mic']
        self.assertIsInstance(channel.switch, ui.Gtk.Switch)
        self.assertIsInstance(channel.meter, ui.LevelMeter)
        self.assertIsInstance(channel.scale, ui.Gtk.Scale)
        for name, icon, tip in (('mic', 'audio-input-microphone-symbolic', '麦克风'),
                                ('pc.monitor', 'audio-speakers-symbolic', '系统音')):
            image = w.channels[name].icon
            self.assertEqual(image.get_icon_name()[0], icon)
            self.assertEqual(image.get_tooltip_text(), tip)
        channel.switch.set_active(True)
        for name, item in w.channels.items():
            self.assertIs(type(item.ratio), ui.Gtk.Entry)
            self.assertEqual(item.ratio.get_text(), '100%')
            volume = item.scale.get_adjustment()
            self.assertEqual((volume.get_lower(), volume.get_upper(), volume.get_step_increment()), (0, 150, 5))
            self.assertEqual(item.title.get_tooltip_text(), sources[name])
            for widget in (item.icon, item.title):
                self.assertEqual(widget.get_style_context().has_class('dim-label'), not item.switch.get_active())
            for widget in (item.meter, item.scale, item.ratio):
                self.assertEqual(widget.is_sensitive(), item.switch.get_active())
                self.assertTrue(widget.get_visible() and widget.get_mapped())
        mixer.return_value.configure.assert_called_with(['mic'], {}, True)
        w.channels['pc.monitor'].switch.set_active(True)
        self.assertEqual(w.audio_summary.get_text(), '已选 2 路 · 自动平衡')
        w.apply_devices(w.monitors, {**sources, 'new': 'New'})
        self.assertIs(channel, w.channels['mic'])
        channel.scale.set_value(90)
        self.assertEqual(channel.ratio.get_text(), '90%')
        click = ui.Gdk.Event.new(ui.Gdk.EventType.BUTTON_PRESS)
        click.button.button = ui.Gdk.BUTTON_PRIMARY
        channel.ratio.emit('button-press-event', click)
        self.assertEqual(channel.ratio.get_selection_bounds(), (0, 2))
        channel.ratio.set_text('75')
        channel.ratio.emit('activate')
        self.assertEqual(channel.scale.get_value(), 75)
        self.assertEqual(w.config().audio_volumes['mic'], 75)
        self.assertEqual(mixer.return_value.volumes['mic'], 75)
        for text in ('', 'abc', '75%%'):
            channel.ratio.set_text(text)
            channel.ratio.emit('activate')
            self.assertEqual(channel.ratio.get_text(), '75%')
        channel.ratio.set_text('83%')
        channel.ratio.emit('focus-out-event', ui.Gdk.Event.new(ui.Gdk.EventType.FOCUS_CHANGE))
        self.assertEqual(channel.scale.get_value(), 83)
        self.assertEqual(w.config().audio_volumes['mic'], 83)
        self.assertEqual(mixer.return_value.volumes['mic'], 83)
        self.assertNotIn('Volume changed', self.log_text())
        settle()
        settle()
        w.auto_balance.set_active(False)
        w.auto_balance.set_active(True)
        channel.switch.set_active(False)
        self.assertEqual([line[10:] for line in self.log_text().splitlines()], [
            'CTRL  Audio channel enabled → USB (Microphone)', 'CTRL  Audio channel enabled → Stereo (System Audio)',
            'CTRL  Volume changed → USB: 83%', 'CTRL  Volume balancing disabled', 'CTRL  Volume balancing enabled',
            'CTRL  Audio channel disabled → USB'])
        self.assertFalse(channel.meter.is_sensitive())
        self.assertEqual(channel.meter.level, 0)
        self.assertTrue(all(c.get_visible() for c in (channel.meter, channel.scale, channel.ratio)))
        w.stack.set_visible_child(w.logs)
        mixer.return_value.stop.assert_called_once()
        self.assertIsNone(w.meter_timer)

    @patch('x11_rtmp.ui.AudioMixer')
    def test_balance_indicators(self, mixer):
        w = self.window
        mic = SimpleNamespace(level=.6, raw_level=.8, failed=False, effective_percent=70)
        mixer.return_value.channels = {'mic': mic}
        w.refresh_audio({'mic': 'USB', 'pc.monitor': 'Stereo' * 80})
        w.stack.set_visible_child(w.audio)
        w.channels['mic'].switch.set_active(True)
        mixer.assert_called_once_with(config=w.cfg)
        positions = set()
        for enabled, percent in ((True, 70), (False, 100), (True, 130)):
            w.auto_balance.set_active(enabled)
            mic.effective_percent = percent
            settle()
            self.assertEqual(w.get_size().width, 530)
            for name, channel in w.channels.items():
                label = channel.effective
                self.assertEqual(label.get_mapped(), enabled)
                self.assertEqual(channel.meter.balance, enabled)
                self.assertFalse(label.get_can_focus())
                expected = f'{percent}%' if name == 'mic' else '—'
                self.assertEqual(label.get_text(), expected if enabled else '')
                self.assertEqual(label.get_style_context().has_class('dim-label'), name != 'mic')
                last = label if enabled else channel.ratio
                gap = last.translate_coordinates(channel.switch, last.get_allocated_width(), 0)[0]
                self.assertEqual(-gap, 15 if enabled else 10)
                if enabled:
                    self.assertEqual(label.translate_coordinates(channel.ratio, 0, 0)[0],
                                     channel.ratio.get_allocated_width() + 1)
                    positions.add((channel.scale.translate_coordinates(w, 0, 0)[0], label.get_allocated_width()))
                    self.assertLessEqual(label.get_layout().get_pixel_size()[0], label.get_allocated_width())
        self.assertEqual(len(positions), 1)
        w.channels['pc.monitor'].switch.set_active(True)
        w.channels['mic'].switch.set_active(False)
        w.update_meters()
        self.assertEqual(w.channels['mic'].effective.get_text(), '—')

    @patch('x11_rtmp.ui.AudioMixer')
    def test_effective_refresh(self, mixer):
        w = self.window
        mic = SimpleNamespace(level=.6, raw_level=.8, failed=False, effective_percent=70)
        mixer.return_value.channels = {'mic': mic}
        w.refresh_audio({'mic': 'USB'})
        w.stack.set_visible_child(w.audio)
        row = w.channels['mic']

        def poll(now, percent, expected):
            mic.effective_percent = percent
            with patch.object(ui.time, 'monotonic', return_value=now):
                w.update_meters()
            self.assertEqual(row.effective.get_text(), expected)
            self.assertEqual((row.meter.level, row.meter.raw_level), (mic.level, mic.raw_level))

        row.switch.set_active(True)
        poll(10, 70, '70%')
        mic.level, mic.raw_level = .9, .7
        poll(10.06, 120, '70%')
        poll(10.96, 125, '70%')
        poll(11.02, 130, '130%')
        row.scale.set_value(50)
        poll(11.08, 65, '65%')
        w.auto_balance.set_active(False)
        self.assertEqual(row.effective.get_text(), '')
        w.auto_balance.set_active(True)
        poll(11.14, 51, '51%')
        row.switch.set_active(False)
        self.assertEqual(row.effective.get_text(), '—')
        self.assertEqual((row.meter.level, row.meter.raw_level), (0, 0))
        row.switch.set_active(True)
        poll(11.2, 50, '50%')

    def test_level_meter_colors(self):
        meter = ui.LevelMeter(False)
        cr = cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 88, 6))
        for level, expected in [(0, None), (.719, 'success_color'), (.72, 'warning_color'),
                                (.899, 'warning_color'), (.90, 'error_color')]:
            with self.subTest(level=level), patch.object(ui, 'theme_color', wraps=ui.theme_color) as color:
                meter.set_value(level, .5)
                meter.do_draw(cr)
                colors = [call.args[1] for call in color.call_args_list]
                self.assertEqual(colors, ['theme_fg_color', expected] if expected else ['theme_fg_color'])

    def test_level_meter_trough_and_segments(self):
        meter = ui.LevelMeter(True)
        for attr in ('trigger', 'floor', 'target'):
            self.assertFalse(hasattr(meter, attr))

        def draw(final, raw):
            meter.set_value(final, raw)
            surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 88, 6)
            meter.do_draw(cairo.Context(surface))
            return list(surface.get_data().cast('I'))

        silent = draw(0, 0)
        self.assertLess(silent[0] >> 24, silent[3] >> 24)
        for y in range(6):
            self.assertEqual(set(silent[y * 88 + 3:y * 88 + 85]), {silent[3]})
        boost, duck = draw(.7, .4), draw(.4, .7)
        for pixels in (boost, duck):
            self.assertGreater(pixels[20] >> 24, pixels[48] >> 24)
            self.assertGreater(pixels[48] >> 24, pixels[70] >> 24)
            self.assertEqual(pixels[70], silent[70])
        self.assertNotEqual(boost[48], duck[48])
        self.assertEqual(draw(.4, .41), draw(.4, .4))
        meter.set_balance(False)
        self.assertEqual(draw(.4, .7), draw(.4, .4))
        self.assertEqual(draw(0, .7), silent)
        meter.set_sensitive(False)
        self.assertEqual(draw(.7, .4), draw(0, 0))
        self.assertLess(draw(0, 0)[3] >> 24, silent[3] >> 24)

    def test_level_meter_redraw(self):
        meter = ui.LevelMeter(True)
        with patch.object(meter, 'queue_draw') as redraw:
            meter.set_value(0, 0)
            redraw.assert_not_called()
            meter.set_value(1, 1)
            meter.set_value(.999, 1)
            redraw.assert_called_once()
            self.assertEqual(meter.level, .999)
            meter.set_value(.999, .6)
            self.assertEqual(redraw.call_count, 2)

    @patch('x11_rtmp.ui.AudioMixer')
    def test_ratio_scroll(self, mixer):
        w = self.window
        w.refresh_audio({'mic': 'USB'})
        w.stack.set_visible_child(w.audio)
        channel = w.channels['mic']
        mixer.return_value.channels = {}
        mixer.return_value.volumes = {}
        channel.switch.set_active(True)
        settle()
        event = ui.Gdk.Event.new(ui.Gdk.EventType.SCROLL)
        event.scroll.window = channel.ratio.get_window()
        direction = ui.Gdk.ScrollDirection
        for start, step, expected in ((100, direction.UP, 105), (105, direction.DOWN, 100),
                                      (149, direction.UP, 150), (2, direction.DOWN, 0),
                                      (70, direction.SMOOTH, 75)):
            channel.scale.set_value(start)
            event.scroll.direction = step
            event.scroll.delta_y = -.5
            self.assertTrue(channel.ratio.emit('scroll-event', event))
            self.assertEqual(channel.ratio.get_text(), f'{expected}%')
            self.assertEqual(channel.scale.get_value(), expected)
            self.assertEqual(w.config().audio_volumes['mic'], expected)
            self.assertEqual(mixer.return_value.volumes['mic'], expected)
        settle()
        settle()
        self.assertEqual(self.log_text().count('Volume changed'), 1)
        self.assertIn('CTRL  Volume changed → USB: 75%', self.log_text())

    def test_brb_action_row(self):
        w = self.window
        settle()
        actions = w.start.get_parent()
        self.assertTrue(actions.get_column_homogeneous())
        self.assertEqual([actions.get_child_at(i, 0) for i in range(4)], [w.start] * 3 + [w.brb])
        self.assertGreater(w.start.get_allocated_width(), w.brb.get_allocated_width())
        self.assertIs(type(w.brb), ui.Gtk.Button)
        self.assertTrue(w.brb.get_can_focus())
        self.assertTrue(w.brb.get_tooltip_text())
        self.assertEqual(w.brb.get_label(), '暂离 (BRB)')

        def allocations():
            return [(a.x, a.width) for a in (w.start.get_allocation(), w.brb.get_allocation())]

        before = allocations()
        w.brb.clicked()
        settle()
        self.assertEqual(allocations(), before)
        self.assertEqual(w.brb.get_label(), '恢复画面')
        self.assertTrue(w.brb.get_style_context().has_class('warn'))
        self.start_fake()
        self.assertTrue(self.stream_options['brb'])
        self.assertTrue(self.stream_options['mute'])
        self.assertFalse(w.mute.get_sensitive())
        w.stop()
        w.brb.set_label('BRB')
        settle()
        self.assertEqual(allocations(), before)

    def test_switch_row(self):
        w = self.window
        settle()
        self.assertLessEqual(w.get_size().width, 530)
        self.assertTrue(w.switches.get_homogeneous())
        cells = w.switches.get_children()
        self.assertEqual(len(cells), 3)
        self.assertEqual(w.switches.get_orientation(), ui.Gtk.Orientation.HORIZONTAL)
        self.assertFalse(w.mute.get_sensitive())
        right = 0
        _, top = w.stamp.translate_coordinates(w, 0, 0)
        for cell, expected, text in zip(cells, (w.stamp, w.mute, w.camera),
                                        ('时间戳', '静音', '摄像头')):
            target, switch = cell.get_children()
            label = target.get_child()
            self.assertEqual(label.get_text(), text)
            self.assertIs(switch, expected)
            self.assertIsInstance(switch, ui.Gtk.Switch)
            self.assertEqual(switch.translate_coordinates(w, 0, 0)[1], top)
            for widget in (label, switch):
                self.assertEqual(widget.get_valign(), ui.Gtk.Align.CENTER)
                x, _ = widget.translate_coordinates(w, 0, 0)
                self.assertGreater(x, right)
                self.assertGreaterEqual(widget.get_allocated_width(), widget.get_preferred_width()[1])
                right = x + widget.get_allocated_width()
        self.assertLess(right, w.get_size().width)
        event = ui.Gdk.Event.new(ui.Gdk.EventType.BUTTON_RELEASE)
        event.button.button = ui.Gdk.BUTTON_PRIMARY
        cells[0].get_children()[0].emit('button-release-event', event)
        settle()
        self.assertTrue(w.stamp.get_active())

    def test_dashboard(self):
        w = self.window
        self.start_fake()
        settle()
        self.assertLessEqual(w.get_size().width, 530)
        card = w.values[0].get_parent().get_parent().get_parent()
        self.assertEqual(card.get_orientation(), ui.Gtk.Orientation.VERTICAL)
        rows = [('画面来源', '音频通道'), ('实时速率', '总计流量'),
                ('发送积压', '发送进度', '发送停滞', '丢帧'), ('画面', '帧率', '编码器')]
        children = card.get_children()
        self.assertEqual(len(children), 7)
        for divider in children[1::2]:
            self.assertIsInstance(divider, ui.Gtk.Separator)
            self.assertEqual(divider.get_orientation(), ui.Gtk.Orientation.HORIZONTAL)
        values = []
        for row, titles in zip(children[::2], rows):
            self.assertEqual(row.get_orientation(), ui.Gtk.Orientation.HORIZONTAL)
            self.assertTrue(row.get_homogeneous())
            self.assertEqual(len(row.get_children()), len(titles))
            for cell, title in zip(row.get_children(), titles):
                self.assertEqual(cell.get_orientation(), ui.Gtk.Orientation.VERTICAL)
                heading, value = cell.get_children()
                self.assertEqual(heading.get_text(), title)
                values.append(value)
                for label in (heading, value):
                    self.assertEqual(label.get_layout().get_line_count(), 1)
                    self.assertLessEqual(label.get_layout().get_pixel_size()[0], label.get_allocated_width())
        self.assertEqual(values, [w.source_summary, w.audio_summary, *w.values])
        self.assertEqual(w.source_summary.get_text(), w.screen.get_active_text())
        self.assertEqual(w.audio_summary.get_text(), '已选 1 路 · 自动平衡')
        w.stop()

    def test_english_logs_in_both_languages(self):
        w = self.window
        for language in ('zh', 'en'):
            with self.subTest(language=language):
                w.language_buttons[language].set_active(True)
                w.clear_log.clicked()
                w.key.set_text('secret-key')
                w.apply_devices({'*': ui.devices.Screen(800, 600),
                                 'win': ui.devices.Screen(640, 480, xid=12, title='secret-key', app='Editor')}, {})
                w.screen.set_active_id('win')
                w.screen.set_active_id('*')
                w.log(ui.t('cannot_retry', ui.t('invalid_key')), 'ERR')
                text = self.log_text()
                self.assertIn('Source selected → Window: *** (Editor', text)
                self.assertIn('Source selected → Entire Desktop', text)
                self.assertIn('ERR   Cannot reconnect: Enter a valid stream key.', text)
                self.assertNotIn('secret-key', text)
                self.assertNotRegex(text, r'[\u4e00-\u9fff]')
                self.assertIn('推流密钥' if language == 'zh' else 'stream key', w.notice.get_text())

    def test_logs(self):
        w = self.window
        w.stack.set_visible_child(w.logs)
        settle()
        for widget in (w.logs, w.log_scroll, w.logview):
            self.assertTrue(widget.get_hexpand() and widget.get_vexpand())
        w.log('X' * 1024)
        before = w.log_scroll.get_allocation()
        width, height = w.get_size()
        w.resize(width + 100, height + 100)
        settle()
        after = w.log_scroll.get_allocation()
        self.assertGreater(after.height, before.height)
        self.assertGreater(after.width, before.width)
        self.assertTrue(w.auto_scroll.get_active())
        for i in range(120):
            w.log(str(i))
        settle()
        adj = w.log_scroll.get_vadjustment()
        self.assertAlmostEqual(adj.get_value(), adj.get_upper() - adj.get_page_size(), delta=2)
        w.auto_scroll.set_active(False)
        adj.set_value(50)
        w.log('keep position')
        settle()
        self.assertEqual(adj.get_value(), 50)
        w.clear_log.clicked()
        self.assertEqual(w.logview.get_buffer().get_char_count(), 0)

    def test_logs_viewport_after_tab_switch(self):
        w = self.window
        adj = w.log_scroll.get_vadjustment()
        for i in range(60):
            w.log(f'{i} ' + 'wrapped message ' * 10)
        for tab in ('connection', 'video', 'audio'):
            with self.subTest(tab=tab):
                w.stack.set_visible_child_name(tab)
                settle()
                height = w.get_size().height
                w.tab_heights['logs'] = height + 150
                w.stack.set_visible_child(w.logs)
                settle()
                self.assertGreater(w.get_size().height, height)
                self.assertAlmostEqual(adj.get_page_size(), w.logview.get_visible_rect().height, delta=2)
                adj.set_value(adj.get_upper())
                rect = w.logview.get_visible_rect()
                y, line_height = w.logview.get_line_yrange(w.logview.get_buffer().get_end_iter())
                self.assertAlmostEqual(rect.y + rect.height, y + line_height, delta=2)

    def test_logs_auto_scroll_pruning(self):
        w = self.window
        w.stack.set_visible_child(w.logs)
        settle()
        adj = w.log_scroll.get_vadjustment()
        buf = w.logview.get_buffer()
        for i in range(210):
            w.log(str(i))
        settle()
        self.assertEqual(buf.get_line_count(), 200)
        self.assertAlmostEqual(adj.get_value(), adj.get_upper() - adj.get_page_size(), delta=2)
        w.log('wrapped message ' * 20)
        settle()
        self.assertAlmostEqual(adj.get_value(), adj.get_upper() - adj.get_page_size(), delta=2)
        w.auto_scroll.set_active(False)
        adj.set_value(200)
        _, removed_height = w.logview.get_line_yrange(buf.get_start_iter())
        w.log('keep position while pruning')
        settle()
        self.assertAlmostEqual(adj.get_value(), 200 - removed_height, delta=2)
        w.auto_scroll.set_active(True)
        settle()
        self.assertAlmostEqual(adj.get_value(), adj.get_upper() - adj.get_page_size(), delta=2)
        w.clear_log.clicked()
        w.log('short')
        settle()
        self.assertEqual(adj.get_value(), adj.get_lower())

    def log_text(self):
        buf = self.window.logview.get_buffer()
        return buf.get_text(*buf.get_bounds(), False)

    def test_log_tags(self):
        w = self.window
        view = w.logview
        buf = view.get_buffer()
        self.assertTrue(view.get_monospace())
        self.assertEqual(view.get_wrap_mode(), ui.Gtk.WrapMode.WORD_CHAR)
        self.assertEqual((view.get_pixels_above_lines(), view.get_pixels_below_lines(),
                          view.get_left_margin(), view.get_right_margin()), (2, 2, 8, 8))
        for line, level in enumerate(('INFO', 'OK', 'CTRL', 'WARN', 'ERR')):
            w.log('消息', level)
            for offset, name in ((0, 'time'), (10, level), (16, 'message')):
                tag = buf.get_tag_table().lookup(name)
                self.assertTrue(buf.get_iter_at_line_offset(line, offset).has_tag(tag))
                self.assertTrue(tag.props.foreground_set)
                self.assertFalse(tag.props.size_set)
                self.assertAlmostEqual(tag.props.scale, 1.0 if name == 'message' else .92)
        context = view.get_style_context()
        for name, semantic in (('OK', 'success_color'), ('CTRL', 'theme_selected_bg_color'),
                               ('WARN', 'warning_color'), ('ERR', 'error_color'), ('INFO', 'theme_fg_color')):
            found, color = context.lookup_color(semantic)
            expected = color if found else context.get_color(ui.Gtk.StateFlags.NORMAL)
            self.assertTrue(buf.get_tag_table().lookup(name).props.foreground_rgba.equal(expected))
        self.assertTrue(ui.theme_color(view, 'missing_color').equal(context.get_color(ui.Gtk.StateFlags.NORMAL)))
        self.assertRegex(self.log_text(), r'^\d\d:\d\d:\d\d  INFO  消息')
        self.assertNotIn('已应用' + '直播控制', self.log_text())

    def test_copy_logs_in_memory(self):
        w = self.window
        w.key.set_text('secret-key')
        self.assertEqual(w.copy_log.get_label(), '复制日志')
        with patch('builtins.open') as opened, patch('io.open') as io_open, \
                patch.object(ui.Gtk.Clipboard, 'get') as get:
            w.log('窗口: secret-key', 'CTRL')
            w.log('网络状态恢复: 良好', 'OK')
            text = self.log_text()
            self.assertNotIn('secret-key', text)
            buf = w.logview.get_buffer()
            buf.select_range(buf.get_start_iter(), buf.get_iter_at_line(1))
            w.copy_log.clicked()
            get.assert_called_once_with(ui.Gdk.SELECTION_CLIPBOARD)
            get.return_value.set_text.assert_called_once_with(text, -1)
            get.return_value.store.assert_called_once_with()
            self.assertEqual(self.log_text(), text)
            self.assertEqual(w.copy_log.get_label(), '已复制')
            opened.assert_not_called()
            io_open.assert_not_called()
        self.assertTrue(w.logview.get_can_focus())
        self.assertFalse(w.logview.get_editable())
        self.assertTrue(buf.get_has_selection())
        loop = ui.GLib.MainLoop()
        ui.GLib.timeout_add(1600, loop.quit)
        loop.run()
        self.assertEqual(w.copy_log.get_label(), '复制日志')

    def start_fake(self):
        w = self.window
        screens = {'eDP': ui.devices.Screen(1920, 1200),
                   'win': ui.devices.Screen(640, 480, xid=12, title='secret-key', app='Editor')}
        w.apply_devices(screens, {'mic': '麦克风', 'usb': 'USB 输入'})
        w.screen.set_active_id('eDP')
        w.channels['mic'].switch.set_active(True)
        w.key.set_text('secret-key')
        s = Mock(config=w.config(), events=queue.SimpleQueue(), requests=queue.SimpleQueue(),
                 dimensions=(1920, 1200), encoder='vaapi')
        s.mixer.channels = {}
        s.mixer.volumes = {}
        s.proc.poll.return_value = None
        s.bridge.done.is_set.return_value = False
        s.bridge.sample.return_value = FlowSample(2480000, 19200000, 420000, 1344, .75, 500)
        s.bridge.total = 84300000
        s.stats = Telemetry(speed=1, fps=30, dropped=2, updated=ui.time.monotonic())
        s.submit.side_effect = lambda batch: Stream.submit(s, batch)
        s.closed.is_set.return_value = False
        with patch.object(ui, 'Stream', return_value=s) as create:
            w.start_stop()
            self.stream_options = create.call_args.kwargs
        w.tick()
        return s

    def fire_retry(self):
        w = self.window
        self.assertTrue(ui.GLib.source_remove(w.retry_timer))
        self.assertEqual(w.reconnect(), ui.GLib.SOURCE_REMOVE)

    def test_live_capture_border(self):
        w = self.window
        self.assertTrue(w.capture_border.is_sensitive() and w.capture_border.get_active())
        w.capture_border.set_active(False)
        self.assertFalse(ui.save.call_args.args[0].capture_border)
        with patch.object(w.border, 'track', wraps=w.border.track) as track:
            stream = self.start_fake()
            self.assertTrue(w.capture_border.is_sensitive())
            w.screen.set_active_id('win')
            stream.switch_source.assert_called_once_with(w.monitors['win'], w.screen.get_active_text())
            track.assert_not_called()
            self.assertFalse(w.border.get_visible())
            with patch('x11_rtmp.capture_border.window_geometry', return_value=(80, 90, 640, 480)):
                w.capture_border.set_active(True)
                track.assert_called_once_with(w.monitors['win'])
                self.assertTrue(w.border.get_visible())
            w.capture_border.set_active(False)
            track.assert_called_with(None)
            self.assertFalse(w.border.get_visible())
            self.assertIsNone(w.border.timer)
            self.assertIsNone(w.border.watch)
        self.assertIn('CTRL  Capture border enabled', self.log_text())
        self.assertEqual(self.log_text().count('CTRL  Capture border disabled'), 2)
        w.stop()

    def test_live_video_settings(self):
        w = self.window
        with patch.object(ui, 'save') as save:
            stream = self.start_fake()
        self.assertEqual(save.call_args.args[0].active_tab, 'video')
        self.assertTrue(w.screen.is_ancestor(w.video))
        self.assertTrue(w.screen.is_sensitive() and w.auto.is_sensitive())
        locked = (w.connection, w.encoder, w.size, w.fps, w.bitrate, w.preview)
        self.assertFalse(any(c.is_sensitive() for c in locked))
        w.screen.set_active_id('win')
        stream.switch_source.assert_called_once_with(w.monitors['win'], w.screen.get_active_text())
        w.brb.clicked()
        self.assertEqual(stream.requests.get_nowait()[0], [('mute', True), ('brb', True)])
        w.auto.set_active(False)
        self.assertEqual(stream.requests.get_nowait()[0], [('mute', False)])
        w.stop()
        self.assertTrue(all(c.is_sensitive() for c in locked))

    def test_reconnect_backoff_and_limit(self):
        w = self.window
        s = self.start_fake()
        s.proc.poll.return_value = 1
        with patch.object(ui.GLib, 'timeout_add_seconds', wraps=ui.GLib.timeout_add_seconds) as timer, \
                patch.object(ui, 'Stream', return_value=s) as create:
            for attempt, delay in enumerate((3, 5, 10, 10, 10), 1):
                w.tick()
                timer.assert_called_with(delay, w.reconnect)
                self.assertEqual(w.state.get_text(), '重连中')
                self.assertTrue(w.state.get_style_context().has_class('warn'))
                self.assertEqual(w.signal.level, Health.OFFLINE)
                self.assertFalse(w.connection.is_sensitive() or w.encoder.is_sensitive() or w.border.get_visible())
                self.assertTrue(w.audio.is_sensitive() and w.screen.is_sensitive())
                self.assertIn(f'WARN  Disconnected (FFmpeg exited). Retrying in {delay} s (attempt {attempt})…',
                              self.log_text())
                self.fire_retry()
                self.assertEqual(w.state.get_text(), '重连中')
            w.tick()
            self.assertEqual(timer.call_count, 5)
            self.assertEqual(create.call_count, 5)
        self.assertIn('ERR   Stream stopped after 5 failed reconnection attempts.', self.log_text())
        self.assertEqual(w.state.get_text(), '待机')
        self.assertTrue(w.connection.get_sensitive() and w.video.get_sensitive() and w.screen.get_sensitive())
        self.assertFalse(w.stream or w.retry_timer or w.poll or w.border.get_visible())

    def test_reconnect_restores_live_controls(self):
        w = self.window
        s = self.start_fake()
        w.screen.set_active_id('win')
        w.channels['usb'].switch.set_active(True)
        w.stamp.set_active(True)
        w.mute.set_active(True)
        w.brb.clicked()
        s.bridge.done.is_set.return_value = True
        w.tick()
        with patch.object(ui, 'window_geometry', return_value=(0, 0, 640, 480)), \
                patch('x11_rtmp.capture_border.window_geometry', return_value=(0, 0, 640, 480)), \
                patch.object(ui, 'Stream', return_value=s) as create:
            self.fire_retry()
        cfg, screen = create.call_args.args
        self.assertEqual((cfg.screen, cfg.audio_sources, screen), ('win', ['mic', 'usb'], w.monitors['win']))
        self.assertEqual(create.call_args.kwargs, dict(brb=True, stamp=True, mute=True))
        self.assertTrue(w.border.get_visible())
        s.bridge.done.is_set.return_value = False
        w.tick()
        self.assertEqual(w.retries, 0)
        self.assertEqual(w.state.get_text(), '直播中')
        self.assertTrue(w.brb_active and w.stamp.get_active() and w.mute.get_active())
        self.assertIn('INFO  Reconnecting (attempt 1) to streaming server → peertube.example.com:1935/live (SOCKS5 127.0.0.1:7891)',
                      self.log_text())
        self.assertIn('OK    Reconnected. Stream resumed · GPU (VAAPI) · 1920×1200@30fps · 2500k · Source: Window: ***',
                      self.log_text())
        self.assertIn('Audio channels: 2 麦克风, USB 输入 · Balance: On', self.log_text())
        self.assertNotIn('secret-key', self.log_text())
        s.proc.poll.return_value = 1
        w.tick()
        self.assertIn('Retrying in 3 s (attempt 1)…', self.log_text().splitlines()[-1])

    def test_cancel_reconnect(self):
        w = self.window
        s = self.start_fake()
        s.bridge.done.is_set.return_value = True
        w.tick()
        timer = w.retry_timer
        self.assertTrue(w.start.get_sensitive())
        self.assertEqual(w.start.get_label(), '停止直播')
        with patch.object(ui, 'Stream') as create:
            w.start.clicked()
            self.assertIsNone(ui.GLib.MainContext.default().find_source_by_id(timer))
            w.reconnect()
            create.assert_not_called()
        self.assertIn('CTRL  Reconnection cancelled', self.log_text())
        self.assertEqual(w.state.get_text(), '待机')
        self.assertTrue(w.connection.get_sensitive() and w.video.get_sensitive())

    def test_stop_drains_with_live_telemetry(self):
        w = self.window
        s = self.start_fake()
        w.start.clicked()
        s.stop_async.assert_called_once_with()
        self.assertEqual((w.state.get_text(), w.start.get_label()), ('正在停止', '强制停止'))
        self.assertTrue(w.start.is_sensitive())
        self.assertFalse(any(control.is_sensitive() for control in (w.brb, w.screen, w.audio, w.stamp, w.mute)))
        w.language_buttons['en'].set_active(True)
        self.assertEqual((w.state.get_text(), w.start.get_label()), ('Stopping', 'Force Stop'))
        s.proc.poll.return_value = 0
        s.bridge.sample.return_value = FlowSample(1000000, 23000000, 10000, 32, 1, 0)
        self.assertTrue(w.tick())
        self.assertEqual([v.get_text() for v in w.values[:3]], ['1.00 Mbps', '23.0 MB', '32 ms'])
        self.assertFalse(w.retry_timer or w.border.get_visible())
        s.bridge.sample.return_value = FlowSample(80000, 23010000, 0, 0, 1, 0)
        s.stop_thread.is_alive.return_value = False
        self.assertFalse(w.tick())
        self.assertEqual((w.state.get_text(), w.start.get_label()), ('Standby', 'Start Stream'))
        self.assertEqual(w.values[2].get_text(), '0 ms')
        self.assertTrue(all(control.is_sensitive() for control in (w.start, w.brb, w.screen, w.audio)))
        s.close_async.assert_not_called()
        self.assertFalse(w.poll or w.stream)

    def test_force_stop_during_drain(self):
        w = self.window
        s = self.start_fake()
        w.start.clicked()
        with patch.object(ui.time, 'monotonic', return_value=ui.time.monotonic() + 60):
            self.assertTrue(w.tick())
        s.close_async.assert_not_called()
        w.start.clicked()
        s.close_async.assert_called_once_with()
        s.stop_thread.is_alive.return_value = False
        w.tick()
        self.assertTrue(w.start.is_sensitive())
        self.assertEqual(w.state_key, 'standby')
        self.assertIn('Force stopping stream', self.log_text())

    def test_destroy_during_drain(self):
        w = self.window
        s = self.start_fake()
        w.start.clicked()
        w.destroy()
        s.close_async.assert_called_once_with()
        self.assertFalse(w.stream or w.poll or w.retry_timer)

    def test_manual_stop_never_reconnects(self):
        w = self.window
        s = self.start_fake()
        s.proc.poll.return_value = 1
        with patch.object(ui.GLib, 'timeout_add_seconds') as timer:
            w.start.clicked()
            w.tick()
            timer.assert_not_called()
        s.close_async.assert_called_once_with()
        self.assertFalse(w.border.get_visible())
        self.assertNotIn('Retrying', self.log_text())

    def test_reconnect_invalid_source_or_config(self):
        w = self.window
        for error in ('The window is closed', 'Enter a valid stream key.'):
            s = self.start_fake()
            w.screen.set_active_id('win')
            s.proc.poll.return_value = 1
            w.tick()
            if error.startswith('The window'):
                w.apply_devices({'eDP': w.monitors['eDP']}, w.sources)
            else:
                w.key.set_text('')
            with patch.object(ui, 'Stream') as create, patch.object(ui, 'window_geometry', return_value=True):
                self.fire_retry()
                create.assert_not_called()
            self.assertIn(f'ERR   Cannot reconnect: {error}', self.log_text())
            self.assertEqual(w.state.get_text(), '待机')
            self.assertIsNone(w.retry_timer)

    def test_dashboard_interval_and_border_switch(self):
        w = self.window
        self.assertFalse(w.border.get_visible())
        with patch.object(ui.GLib, 'timeout_add', wraps=ui.GLib.timeout_add) as timer:
            self.start_fake()
            timer.assert_any_call(1000, w.tick)
        with patch.object(ui.time, 'monotonic', return_value=w.started + 1):
            w.tick()
        self.assertEqual(w.clock.get_text(), '00:00:01')
        self.assertTrue(w.border.get_visible())
        with patch('x11_rtmp.capture_border.window_geometry', return_value=(80, 90, 640, 480)) as geo:
            w.screen.set_active_id('win')
            geo.assert_called_once_with(12)
            self.assertEqual(w.border.frame[:4], (76, 86, 648, 488))
            w.screen.set_active_id('eDP')
            self.assertIsNone(w.border.timer)
            self.assertEqual(w.border.frame[:2], (0, 0))
            w.screen.set_active_id('win')
        w.stop()
        self.assertFalse(w.border.get_visible())
        self.assertIsNone(w.border.timer)

    def test_lifecycle_and_health(self):
        w = self.window
        s = self.start_fake()
        self.assertEqual([v.get_text() for v in w.values], [
            '2.48 Mbps', '19.2 MB', '1344 ms', '75%', '500 ms', '2',
            '1920×1200', '30.0 / 30 fps', 'GPU (VAAPI)'])
        self.assertIn('发送进度 75%', w.inspector.get_tooltip_text())
        self.assertEqual(w.signal.level, Health.STARTING)
        congested = s.bridge.sample.return_value
        for offset in (3, 4, 6, 7, 8, 13, 14):
            s.stats.updated = w.started + offset
            s.bridge.sample.return_value = (congested if 4 <= offset <= 7 else
                                            FlowSample(2480000, 19200000, 0, 0, 1, 0))
            with patch.object(ui.time, 'monotonic', return_value=s.stats.updated):
                w.tick()
        self.assertEqual(w.signal.level, Health.EXCELLENT)
        self.assertEqual([v.get_text() for v in w.values[2:6]], ['0 ms', '100%', '0 ms', '2'])
        w.log('Connection failed: secret-key', 'ERR')
        self.assertNotIn(s.config.key, w.notice.get_text())
        with patch.object(ui.time, 'monotonic', return_value=w.started + 312):
            w.stop()
        text = self.log_text()
        self.assertIn('Connecting to streaming server → peertube.example.com:1935/live (SOCKS5 127.0.0.1:7891)', text)
        self.assertIn('Stream started · GPU (VAAPI) · 1920×1200@30fps · 2500k · Source: eDP', text)
        self.assertEqual(text.count('WARN  Network degraded: Poor · Queue 1344 ms'), 1)
        self.assertEqual(text.count('Network recovered: Excellent'), 1)
        self.assertIn('Stream stopped · Duration 00:05:12 · Sent 84.3 MB', text)
        self.assertNotIn(s.config.key, text)

    def test_cancel_pending_resume(self):
        w = self.window
        w.brb.clicked()
        s = self.start_fake()
        s.capture.resume.return_value = False
        w.brb.clicked()
        self.assertTrue(w.brb.get_sensitive())
        self.assertFalse(w.auto.get_sensitive() or w.mute.get_sensitive())
        w.brb.clicked()
        s.requests.put(None)
        Stream.controls(s)
        w.tick()
        self.assertFalse(w.pending)
        self.assertTrue(w.brb_active and s.mixer.muted)
        self.assertNotIn('Could not resume', self.log_text())
        self.assertNotIn('audio restored', self.log_text())

    def test_failed_resume_keeps_card_and_mute(self):
        w = self.window
        s = self.start_fake()
        s.capture.resume.return_value = False
        for _ in range(2):
            w.brb.clicked()
            s.requests.put(None)
            Stream.controls(s)
            w.tick()
        s.control.change.assert_called_once_with('brb', True)
        self.assertIs(w.stream, s)
        self.assertTrue(w.brb_active and w.brb.get_sensitive() and s.mixer.muted)
        self.assertFalse(w.pending or w.mute.get_sensitive())
        self.assertIn('BRB remains active', self.log_text())
        self.assertNotIn('audio restored', self.log_text())

    def test_confirmed_controls(self):
        w = self.window
        s = self.start_fake()

        def confirm():
            s.requests.put(None)
            Stream.controls(s)
            w.tick()

        for active, label, message in (
                (True, '恢复画面', 'BRB enabled (automatically muted)'),
                (False, '暂离 (BRB)', 'BRB disabled (audio restored)')):
            s.control.change.reset_mock()
            w.brb.clicked()
            self.assertEqual(w.brb.get_label(), label)
            self.assertEqual(w.brb.get_style_context().has_class('warn'), active)
            self.assertEqual(w.brb.get_sensitive(), not active)  # Resume can be cancelled.
            self.assertFalse(w.mute.get_sensitive())
            self.assertNotIn(message, self.log_text())
            confirm()
            s.control.change.assert_called_once_with('brb', active)
            self.assertEqual(s.mixer.muted, active)
            self.assertTrue(self.log_text().endswith('CTRL  ' + message + '\n'))
            self.assertTrue(w.brb.get_sensitive())
            self.assertEqual(w.mute.get_sensitive(), not active)
        for button, on, off in ((w.stamp, 'Timestamp enabled', 'Timestamp disabled'),
                                (w.mute, 'Audio muted', 'Audio unmuted')):
            for enabled, message in ((True, on), (False, off)):
                button.set_active(enabled)
                self.assertNotIn(message, self.log_text())
                confirm()
                self.assertEqual(self.log_text().count('CTRL  ' + message), 1)
                self.assertFalse(w.pending)
        w.auto.set_active(False)
        self.assertIn('CTRL  Mute on BRB disabled', self.log_text())
        for enabled, message in ((True, 'BRB enabled'), (False, 'BRB disabled')):
            s.control.change.reset_mock()
            w.brb.clicked()
            confirm()
            s.control.change.assert_called_once_with('brb', enabled)
            self.assertTrue(self.log_text().endswith('CTRL  ' + message + '\n'))
        w.channels['usb'].switch.set_active(True)
        s.mixer.configure.assert_called_with(['mic', 'usb'], {}, True)
        w.channels['mic'].switch.set_active(False)
        s.mixer.configure.assert_called_with(['usb'], {}, True)
        self.assertFalse(w.pending)
        w.screen.set_active_id('win')
        screen, label = s.switch_source.call_args.args
        self.assertEqual(label, screen.label('win'))
        s.events.put(('CTRL', f'Source switched → {ui.english(label)}'))
        w.tick()
        w.apply_devices({'eDP': w.monitors['eDP']}, w.sources)
        self.assertIn('Source switched → Window: *** (Editor', self.log_text())
        self.assertIn('WARN  Captured window closed', self.log_text())
        self.assertNotIn(s.config.key, self.log_text())
        self.assertNotIn('已应用' + '直播控制', self.log_text())

    def test_audio_child_exit(self):
        w = self.window
        s = self.start_fake()
        s.mixer.channels = {'mic': SimpleNamespace(failed=True)}
        w.tick()
        self.assertFalse(w.channels['mic'].switch.get_active())
        self.assertIn('WARN  Audio channel disconnected: 麦克风', self.log_text())
        s.mixer.configure.assert_called_with([], {}, True)
        self.assertIs(w.stream, s)

    def test_audio_disconnect(self):
        w = self.window
        s = self.start_fake()
        self.assertEqual(w.mute_label.get_text(), '静音')
        w.apply_devices(w.monitors, {})
        s.mixer.configure.assert_called_with([], {}, True)
        self.assertTrue(s.requests.empty())
        w.tick()
        self.assertFalse(w.mute.get_sensitive())
        self.assertEqual(w.audio_summary.get_text(), '未选通道')
        self.assertEqual(w.mute_label.get_text(), '静音')
        self.assertFalse(w.pending)
        self.assertEqual(self.log_text().count('WARN  Audio channel disconnected: 麦克风'), 1)
        self.assertNotIn('Audio muted', self.log_text())

    def test_brb_image_logs(self):
        w = self.window
        with patch.object(ui.Gtk, 'FileChooserDialog') as dialog, patch.object(ui.brb, 'import_image',
                return_value=str(ui.brb.DEFAULT)):
            dialog.return_value.run.return_value = ui.Gtk.ResponseType.OK
            dialog.return_value.get_filename.return_value = '/private/card.png'
            w.choose_brb()
        w.reset_brb()
        self.assertIn('BRB image imported: card.png', self.log_text())
        self.assertIn('Default BRB image restored', self.log_text())
        self.assertNotIn('/private/', self.log_text())

    def test_restore_and_shutdown(self):
        cfg = ui.Config(stamp=True, mute=True, auto_scroll=False, camera=True,
                        camera_size=280, camera_x=20, camera_y=40)
        bubble = ui.Gtk.Window()
        bubble.failed = False
        bubble.state = Mock(return_value=(480, 70, 90, True, False, False))
        with patch.object(ui, 'load', return_value=cfg), \
                patch.object(ui, 'CamBubble', return_value=bubble) as create:
            w = ui.Window()
        self.addCleanup(w.destroy)
        create.assert_called_once_with(cfg.camera_device, size=280, x=20, y=40,
                                       mirror=False, border=True, ontop=True)
        self.assertTrue(w.stamp.get_active() and w.mute.get_active() and w.camera.get_active())
        self.assertFalse(w.mute.get_sensitive())
        self.assertFalse(w.auto_scroll.get_active())
        self.assertEqual(w.logview.get_buffer().get_char_count(), 0)
        self.assertFalse(w.brb_active)
        w.brb.clicked()
        snapshots = []
        with patch.object(ui, 'save', lambda cfg: snapshots.append((cfg, w.bubble))):
            w.destroy()
        (saved, open_bubble), = snapshots
        self.assertIs(open_bubble, bubble)
        self.assertTrue(saved.camera and saved.stamp and saved.mute)
        self.assertFalse(saved.auto_scroll)
        self.assertEqual((saved.camera_size, saved.camera_x, saved.camera_y, saved.camera_mirror,
                          saved.camera_border, saved.camera_ontop), bubble.state.return_value)
        self.assertIsNone(w.bubble)

    def test_camera_error(self):
        w = self.window
        w.cfg.camera_device = '/dev/null/missing'
        w.camera.set_active(True)
        self.assertFalse(w.camera.get_active())
        w.cfg.camera_device = '/dev/null'
        w.camera.set_active(True)
        settle()
        self.assertFalse(w.camera.get_active())
        self.assertIsNone(w.bubble)
        self.assertIn('占用', w.notice.get_text())
        self.assertEqual(self.log_text().count('Could not start the camera'), 1)
        self.assertEqual(self.log_text().count('Camera unavailable'), 1)
        self.assertNotIn('Camera bubble closed', self.log_text())

    def test_camera_close(self):
        w = self.window
        w.cfg.camera_device = '/dev/null'
        popen = subprocess.Popen

        def synthetic(args, **kwargs):
            return popen(['/usr/bin/ffmpeg', '-v', 'error', '-re', '-f', 'lavfi', '-i',
                          'color=s=480x480:r=30', '-pix_fmt', 'bgra', '-f', 'rawvideo', '-'], **kwargs)

        w.cfg.camera_x = w.cfg.camera_y = 60000
        for close in ('key', 'toggle', 'window'):
            w.clear_log.clicked()
            with patch.object(subprocess, 'Popen', synthetic):
                w.camera.set_active(True)
            bubble = w.bubble
            settle()
            self.assertIsNotNone(bubble.surface)
            if close == 'key':
                menu = bubble._menu()
                pause = menu.get_children()[0]
                self.assertEqual(pause.get_label(), '暂停')
                w.language_buttons['en'].set_active(True)
                self.assertEqual(pause.get_label(), 'Pause')
                w.language_buttons['zh'].set_active(True)
                self.assertEqual(pause.get_label(), '暂停')
                menu.destroy()
                geo = bubble.get_display().get_monitor_at_point(60000, 60000).get_geometry()
                self.assertEqual(bubble.state()[1:3], (geo.x + geo.width - 320, geo.y + geo.height - 320))
                bubble.move(30, 50)
                bubble._set_size(280)
                bubble._set_mirror(True)
                bubble._set_border(False)
                bubble._set_ontop(False)
                settle()
                bubble.on_key(bubble, SimpleNamespace(keyval=camera_bubble.Gdk.KEY_Escape))
                cfg = w.config()
                self.assertFalse(cfg.camera)
                self.assertEqual((cfg.camera_size, cfg.camera_x, cfg.camera_y, cfg.camera_mirror,
                                  cfg.camera_border, cfg.camera_ontop), (280, 30, 50, True, False, False))
            elif close == 'toggle':
                self.assertEqual(bubble.state(), (280, 30, 50, True, False, False))
                w.camera.set_active(False)
            else:
                w.destroy()
            self.assertFalse(w.camera.get_active())
            if close != 'window':
                self.assertEqual(self.log_text().count('Camera bubble opened (/dev/null)'), 1)
                self.assertEqual(self.log_text().count('Camera bubble closed'), 1)
            self.assertFalse(bubble.reader.is_alive())
            with self.assertRaises(ChildProcessError):
                os.waitpid(bubble.proc.pid, os.WNOHANG)
