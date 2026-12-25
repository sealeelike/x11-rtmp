import subprocess
import threading
import time
from collections import deque
from dataclasses import replace
from math import pi
from pathlib import Path

import cairo
import gi

gi.require_version('Gtk', '3.0')
gi.require_version('Gdk', '3.0')
gi.require_version('GdkPixbuf', '2.0')
from gi.repository import Gdk, GdkPixbuf, GLib, GObject, Gtk, Pango

from . import brb, devices, i18n
from .i18n import english, t, translated
from .audio_mixer import AudioMixer
from .camera_bubble import CamBubble
from .capture_border import CaptureBorder, window_geometry
from .config import (Config, DEFAULT_TAB_HEIGHTS, ENCODERS, FPS, PROXIES, ROOT, SIZES,
                     load, save, valid_dimension)
from .streamer import RESUME_FAILED, SWITCH_FAILED, Stream
from .telemetry import Health

RECONNECT_DELAYS = (3, 5, 10, 10, 10)

CSS = b'''
#live .pill {border-radius: 14px; padding: 4px 11px; font-weight: bold; background: alpha(@theme_fg_color,.1);}
#live .good {background: alpha(@success_color, 0.18); color: @success_color;}
#live .warn {background: alpha(@warning_color, 0.18); color: @warning_color;}
#live .bad {background: alpha(@error_color, 0.18); color: @error_color;}
#live stackswitcher button {padding-left: 5px; padding-right: 5px;}
#live #brb, #live .image-actions button {padding-left: 7px; padding-right: 7px;}
#live .timer {font-family: monospace; font-size: 120%; font-weight: bold;}
#live frame.dashboard > border {border: 1px solid @borders; border-radius: 6px;}
#live list.settings {background-color: transparent;}
#live list.settings > row {padding-left: 0; padding-right: 0;}
#live list.inputs > row {padding: 0;}
#live .audio-scale {padding-left: 0; padding-right: 0;}
#live .ratio {min-height: 0; min-width: 0; padding: 2px 4px; font-feature-settings: "tnum";}
#live .ratio:not(:focus) {background: transparent; border-color: transparent; box-shadow: none;}
#live .ratio:hover:not(:focus) {border-color: @borders; background: alpha(@theme_fg_color, 0.06);}
#live .section-title {font-size: 90%; font-weight: bold;}
#live .metric {font-feature-settings: "tnum";}
#live #start {font-weight: bold; padding: 10px;}
'''


def theme_color(widget, name, opacity=1.0):
    context = widget.get_style_context()
    found, color = context.lookup_color(name)
    if not found:
        color = context.get_color(Gtk.StateFlags.NORMAL)
    color.alpha *= opacity
    return color


class SignalIcon(Gtk.DrawingArea):
    colors = {'good': 'success_color', 'warn': 'warning_color', 'bad': 'error_color'}

    def __init__(self):
        super().__init__(width_request=34, height_request=24, valign=Gtk.Align.CENTER)
        self.level = Health.IDLE

    def do_draw(self, cr):
        color = theme_color(self, self.colors.get(self.level.color, 'theme_fg_color'))
        inactive = theme_color(self, 'theme_fg_color', .32)
        cr.set_line_width(6)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        for i in range(4):
            if i < self.level.bars:
                Gdk.cairo_set_source_rgba(cr, color)
            elif self.level == Health.OFFLINE:
                cr.set_source_rgba(color.red, color.green, color.blue, .65)
            else:
                Gdk.cairo_set_source_rgba(cr, inactive)
            x = 4 + 9 * i
            cr.move_to(x, 21)
            cr.line_to(x, 18 - 5 * i)
            cr.stroke()
        return False


def duration(seconds):
    return f'{seconds//3600:02}:{seconds//60%60:02}:{seconds%60:02}'


def style(widget, *classes):
    for name in classes:
        widget.get_style_context().add_class(name)
    return widget


def pill(widget, label, color=''):
    widget.set_text(label)
    for name in ('good', 'warn', 'bad'):
        widget.get_style_context().remove_class(name)
    if color:
        style(widget, color)


def row(*children):
    box = Gtk.Box(spacing=8)
    for child in children:
        box.pack_start(child, child.get_hexpand(), True, 0)
    return box


def switch_cell(label, switch):
    def click(_, event):
        if event.button == Gdk.BUTTON_PRIMARY and switch.is_sensitive():
            return switch.activate()
        return False

    label.set_mnemonic_widget(switch)
    target = Gtk.EventBox(visible_window=False)
    target.add(label)
    target.connect('button-release-event', click)
    switch.bind_property('sensitive', target, 'sensitive', GObject.BindingFlags.SYNC_CREATE)
    cell = Gtk.Box(spacing=6, halign=Gtk.Align.CENTER)
    cell.add(target)
    cell.add(switch)
    return cell


def no_scroll(widget):
    def skip_default(control, event):
        # Skip the value-changing GTK handler, but leave the event unhandled for parents.
        control.stop_emission_by_name('scroll-event')
        return False

    widget.connect('scroll-event', skip_default)
    return widget


def scrolled(content):
    scroll = Gtk.ScrolledWindow(min_content_height=100, hexpand=True, vexpand=True,
                                shadow_type=Gtk.ShadowType.IN,
                                hscrollbar_policy=Gtk.PolicyType.EXTERNAL,
                                vscrollbar_policy=Gtk.PolicyType.AUTOMATIC)
    scroll.add(content)
    return scroll


def settings_list():
    def separator(item, previous):
        item.set_header(Gtk.Separator() if previous else None)

    items = style(Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, valign=Gtk.Align.START), 'settings')
    items.labels = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
    items.set_header_func(separator)
    return items


class SettingsRow(Gtk.ListBoxRow):
    def __init__(self):
        super().__init__(activatable=False, can_focus=False)

    def do_focus(self, direction):
        # GTK 3's row handler can consume Tab even when the row cannot focus.
        return self.get_child().child_focus(direction)


def setting(items, title, control, info=None):
    labels = Gtk.Box(spacing=4, valign=Gtk.Align.CENTER)
    items.labels.add_widget(labels)
    labels.add(title)
    if info:
        labels.add(style(info, 'dim-label'))
    item = SettingsRow()
    control.set_hexpand(True)
    content = row(labels, control)
    content.set_margin_top(8)
    content.set_margin_bottom(8)
    item.add(content)
    items.add(item)
    return item


def combo(options=(), active=None):
    box = no_scroll(Gtk.ComboBoxText(hexpand=True))
    for key, text in options:
        box.append(str(key), text)
    if not box.set_active_id(str(active)):
        box.set_active(0)
    return box


def spin(value, low, high, step):
    widget = no_scroll(Gtk.SpinButton.new_with_range(low, high, step))
    widget.set_value(value)
    widget.set_numeric(True)
    return widget


class LevelMeter(Gtk.DrawingArea):
    WIDTH = 88
    HEIGHT = 6

    def __init__(self, balance):
        super().__init__(width_request=self.WIDTH, height_request=self.HEIGHT, valign=Gtk.Align.CENTER)
        self.level = self.raw_level = 0.
        self.balance = balance

    def set_balance(self, enabled):
        if self.balance != enabled:
            self.balance = enabled
            self.queue_draw()

    @staticmethod
    def tier(level):
        if level >= .90:
            return 'error_color'
        if level >= .72:
            return 'warning_color'
        return 'success_color' if level else None

    def segments(self):
        final = self.level * self.WIDTH
        raw = self.raw_level * self.WIDTH
        if not self.balance or abs(final - raw) < 1:
            raw = final
        return round(final), round(raw), self.tier(self.level)

    def set_value(self, level, raw_level):
        previous = self.segments()
        self.level = max(0., min(1., level))
        self.raw_level = max(0., min(1., raw_level))
        if self.segments() != previous:
            self.queue_draw()

    def do_draw(self, cr):
        width, height = self.WIDTH, self.HEIGHT
        radius = height / 2
        sensitive = self.is_sensitive()
        cr.save()
        cr.arc(radius, radius, radius, pi / 2, 3 * pi / 2)
        cr.arc(width - radius, radius, radius, -pi / 2, pi / 2)
        cr.close_path()
        cr.clip()
        Gdk.cairo_set_source_rgba(cr, theme_color(self, 'theme_fg_color', .12 if sensitive else .07))
        cr.paint()
        final, raw, tier = self.segments()
        end = max(final, raw)
        if sensitive and end:
            cr.move_to(0, 0)
            cr.arc(end - radius, radius, radius, -pi / 2, pi / 2)
            cr.line_to(0, height)
            cr.clip()
            split = min(final, raw)
            if split:
                Gdk.cairo_set_source_rgba(cr, theme_color(self, tier))
                cr.rectangle(0, 0, split, height)
                cr.fill()
            if split < end:
                tint = theme_color(self, tier, .42) if final > raw else theme_color(self, 'warning_color', .35)
                Gdk.cairo_set_source_rgba(cr, tint)
                cr.rectangle(split, 0, end - split, height)
                cr.fill()
        cr.restore()
        return False


class AudioRow(SettingsRow):
    def __init__(self, name, label, cfg):
        super().__init__()
        monitor = name.endswith('.monitor')
        self.kind = 'system' if monitor else 'mic'
        icon = 'audio-speakers-symbolic' if monitor else 'audio-input-microphone-symbolic'
        self.icon = Gtk.Image.new_from_icon_name(icon, Gtk.IconSize.MENU)
        self.icon.set_tooltip_text(t(self.kind))
        self.title = Gtk.Label(label=label, xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END,
                               tooltip_text=label)
        self.switch = Gtk.Switch(focus_on_click=False, valign=Gtk.Align.CENTER, active=name in cfg.audio_sources)
        self.title.set_mnemonic_widget(self.switch)
        self.meter = LevelMeter(cfg.audio_auto_balance)
        self.meter.set_margin_start(4)
        self.scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 150, 5)
        style(self.scale, 'audio-scale')
        self.scale.set_round_digits(0)
        self.scale.set_draw_value(False)
        self.scale.set_size_request(LevelMeter.WIDTH, -1)
        self.scale.set_value(cfg.audio_volumes.get(name, 100))
        self.ratio = Gtk.Entry(width_chars=4, max_width_chars=4, xalign=1, valign=Gtk.Align.CENTER)
        style(self.ratio, 'ratio')
        # GTK sizes width_chars using average glyphs, narrower than digits and '%'.
        text_width, _ = self.ratio.create_pango_layout('100%').get_pixel_size()
        self.ratio.set_size_request(text_width + 10, -1)  # 4px padding + 1px border per side
        self.format_ratio()
        self.scale.connect('value-changed', self.format_ratio)
        self.ratio.connect_after('focus-in-event', self.select_digits)
        self.ratio.connect('button-press-event', self.select_digits)
        self.ratio.connect('activate', self.commit_ratio)
        self.ratio.connect('focus-out-event', self.commit_ratio)
        self.effective = style(Gtk.Label(width_chars=4, max_width_chars=4, xalign=1, no_show_all=True,
                                         tooltip_text=t('effective_volume')), 'metric')
        self.next_effective = 0.
        self.effective.set_size_request(text_width, -1)
        self.effective.set_visible(cfg.audio_auto_balance)
        self.effective.set_margin_end(5)
        percentages = row(self.ratio, self.effective)
        percentages.set_spacing(1)  # The entry already has a 5px inset on each side.
        content = row(self.icon, self.title, self.meter, self.scale, percentages, self.switch)
        content.set_spacing(10)
        content.set_margin_top(6)
        content.set_margin_bottom(6)
        self.add(content)
        for widget in (self.scale, self.ratio):
            widget.add_events(Gdk.EventMask.SCROLL_MASK | Gdk.EventMask.SMOOTH_SCROLL_MASK)
            widget.connect('scroll-event', self.scroll_ratio)
        self.switch.connect('notify::active', self.sync_controls)
        self.sync_controls()

    def sync_controls(self, *_):
        active = self.switch.get_active()
        for widget in (self.icon, self.title, self.effective):
            context = widget.get_style_context()
            if active:
                context.remove_class('dim-label')
            else:
                context.add_class('dim-label')
        for widget in (self.meter, self.scale, self.ratio):
            widget.set_sensitive(active)

    def format_ratio(self, *_):
        self.ratio.set_text(f'{self.scale.get_value():.0f}%')

    def select_digits(self, entry, event):
        if event.type == Gdk.EventType.BUTTON_PRESS:
            if event.button != Gdk.BUTTON_PRIMARY:
                return False
            entry.grab_focus()
        entry.select_region(0, len(entry.get_text().removesuffix('%')))
        return True

    def commit_ratio(self, entry, *_):
        text = entry.get_text().strip().removesuffix('%').strip()
        if text.removeprefix('-').isdecimal():
            try:
                self.scale.set_value(max(0, min(150, int(text))))
            except ValueError:  # Pasted text exceeds Python's integer digit limit.
                pass
        self.format_ratio()
        return False

    def scroll_ratio(self, widget, event):
        if not widget.is_sensitive():
            return True
        direction = event.direction
        if direction == Gdk.ScrollDirection.SMOOTH:
            delta = event.delta_y
        else:
            delta = {Gdk.ScrollDirection.UP: -1, Gdk.ScrollDirection.DOWN: 1}.get(direction, 0)
        if delta:
            self.scale.set_value(self.scale.get_value() + (5 if delta < 0 else -5))
            self.format_ratio()
        return True


class Window(Gtk.Window):
    def __init__(self):
        super().__init__(name='live')
        self.set_icon_from_file(str(ROOT / 'assets/x11-rtmp.svg'))
        self.cfg = load()
        i18n.set_language(self.cfg.language)
        self.text_bindings = []
        self.build_header()
        self.state_key = 'standby'
        self.health_details = self.notice_message = ''
        self.window_width = self.cfg.window_width
        self.tab_heights = DEFAULT_TAB_HEIGHTS | self.cfg.tab_heights
        self.current_tab = self.cfg.active_tab if self.cfg.key else 'connection'
        self.resize_idle = None
        self.resizing_tab = False
        self.resize_from = None
        self.set_default_size(self.window_width, self.tab_heights[self.current_tab])
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(self.get_screen(), provider,
                                                 Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.stream = None
        self.user_stopped = True
        self.retry_timer = None
        self.retries = 0
        self.border = CaptureBorder()
        self.pending = deque()
        self.started = None
        self.base = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin=12)
        self.add(self.base)
        self.state = style(Gtk.Label(label=t(self.state_key)), 'pill')
        self.clock = style(Gtk.Label(label='00:00:00', hexpand=True), 'timer')
        self.signal = SignalIcon()
        self.health = style(Gtk.Label(label=self.signal.level.label), 'pill')
        self.inspector = row(self.signal, self.health)
        self.inspector.set_tooltip_text(self.signal.level.label)
        self.base.add(row(self.state, self.clock, self.label('network'), self.inspector))
        self.start = style(Gtk.Button(label=t('start'), name='start', hexpand=True, focus_on_click=False),
                           'suggested-action')
        self.start.connect('clicked', self.start_stop)
        self.brb_active = False
        self.brb = Gtk.Button(name='brb', hexpand=True, focus_on_click=False)
        self.update_brb_button()
        self.brb.connect('clicked', self.toggle_brb)
        actions = Gtk.Grid(column_homogeneous=True, column_spacing=8)
        actions.attach(self.start, 0, 0, 3, 1)
        actions.attach(self.brb, 3, 0, 1, 1)
        self.base.add(actions)
        self.bubble = None
        self.switches = Gtk.Box(homogeneous=True, spacing=8)
        labels = [self.label(key, valign=Gtk.Align.CENTER) for key in ('stamp', 'mute', 'camera')]
        self.mute_label = labels[1]
        controls = [Gtk.Switch(valign=Gtk.Align.CENTER, focus_on_click=False) for _ in labels]
        self.stamp, self.mute, self.camera = controls
        for label, switch in zip(labels, controls):
            self.switches.add(switch_cell(label, switch))
        self.base.add(self.switches)
        self.stamp.set_active(self.cfg.stamp)
        self.mute.set_active(self.cfg.mute)
        for switch in (self.stamp, self.mute):
            switch.connect('notify::active', self.toggle)
        self.camera.set_active(self.cfg.camera)
        self.camera_handler = self.camera.connect('notify::active', self.toggle_camera)
        self.screen = combo()
        self.screen.get_cells()[0].props.ellipsize = Pango.EllipsizeMode.END
        self.screen_handler = self.screen.connect('changed', self.source_changed)
        self.scanning = self.destroyed = False
        self.monitors, self.sources = {}, {}
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5, margin=8)
        self.values = []
        for titles in (('source', 'channels'), ('rate', 'total'),
                       ('queue', 'progress', 'stall', 'dropped'), ('video', 'fps', 'encoder')):
            if self.values:
                card.add(Gtk.Separator())
            metrics = Gtk.Box(homogeneous=True, spacing=10)
            for title in titles:
                cell = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
                cell.add(style(self.label(title, xalign=0), 'dim-label'))
                value = style(Gtk.Label(label='—', xalign=0), 'metric')
                cell.add(value)
                self.values.append(value)
                metrics.add(cell)
            card.add(metrics)
        self.source_summary, self.audio_summary, *self.values = self.values
        self.source_summary.set_ellipsize(Pango.EllipsizeMode.END)
        self.screen.bind_property('tooltip-text', self.source_summary, 'tooltip-text')
        frame = style(Gtk.Frame(), 'dashboard')
        frame.add(card)
        self.base.add(frame)
        self.notice = Gtk.Label(xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR,
                                max_width_chars=48, no_show_all=True)
        self.base.add(self.notice)
        self.build_settings()
        self.build_mixer()
        self.build_logs()
        self.stack = Gtk.Stack(hexpand=True, vexpand=True, vhomogeneous=False, hhomogeneous=True)
        self.switcher = Gtk.StackSwitcher(stack=self.stack, homogeneous=True, hexpand=True)
        self.base.pack_start(self.switcher, False, True, 0)
        self.base.pack_start(self.stack, True, True, 0)
        for name in ('video', 'audio', 'connection', 'logs'):
            page = getattr(self, name)
            self.stack.add_titled(page, name, t(name))
            page.show_all()
        for button in self.switcher.get_children():
            button.set_focus_on_click(False)
        self.stack.set_visible_child_name(self.current_tab)
        self.connect('key-press-event', self.tab_shortcut)
        self.stack.connect('notify::visible-child', self.on_tab_changed)
        self.connect('size-allocate', self.remember_tab_size)
        self.stack.connect('notify::visible-child', self.sync_audio)
        self.stack.connect('notify::visible-child', self.scroll_log)
        self.sync_audio()
        self.apply_devices(devices.screens() | devices.windows(), devices.sources())
        self.scan_timer = GLib.timeout_add_seconds(2, self.scan)
        self.connect('destroy', self.shutdown)
        self.poll = None
        if self.cfg.camera:
            self.toggle_camera(self.camera, None)

    def tab_shortcut(self, _, event):
        modifiers = event.state & Gtk.accelerator_get_default_mod_mask()
        if modifiers == Gdk.ModifierType.MOD1_MASK and Gdk.KEY_1 <= event.keyval <= Gdk.KEY_4:
            self.stack.set_visible_child(self.stack.get_children()[event.keyval - Gdk.KEY_1])
            return True
        if not modifiers and event.keyval in (Gdk.KEY_Left, Gdk.KEY_Right):
            buttons = self.switcher.get_children()
            focus = self.get_focus()
            if focus in buttons:
                step = 1 if event.keyval == Gdk.KEY_Right else -1
                target = buttons[(buttons.index(focus) + step) % len(buttons)]
                target.grab_focus()
                target.set_active(True)
                return True
        return False

    def bind_text(self, setter, key):
        self.text_bindings.append((setter, key))
        setter(t(key))

    def label(self, key, **kwargs):
        label = Gtk.Label(**kwargs)
        self.bind_text(label.set_text, key)
        return label

    def build_header(self):
        self.header = Gtk.HeaderBar(show_close_button=True)
        self.set_titlebar(self.header)
        self.bind_text(self.set_title, 'title')
        self.bind_text(self.header.set_title, 'title')
        self.menu_button = Gtk.MenuButton(focus_on_click=False)
        self.menu_button.add(Gtk.Image.new_from_icon_name('open-menu-symbolic', Gtk.IconSize.BUTTON))
        self.bind_text(self.menu_button.set_tooltip_text, 'menu')
        self.header.pack_end(self.menu_button)
        popover = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, margin=12, spacing=6)
        box.add(style(self.label('language', xalign=0), 'section-title'))
        self.language_buttons = {}
        button = None
        for language in i18n.LANGUAGES:
            button = Gtk.RadioButton.new_from_widget(button)
            self.bind_text(button.set_label, language)
            self.language_buttons[language] = button
            box.add(button)
        self.language_buttons[self.cfg.language].set_active(True)
        for language, button in self.language_buttons.items():
            button.connect('toggled', self.language_changed, language)
        box.show_all()
        popover.add(box)
        self.menu_button.set_popover(popover)
        self.header.show_all()

    def language_changed(self, button, language):
        if button.get_active() and language != self.cfg.language:
            self.cfg.language = language
            self.apply_language()
            self.save_settings()
            name = 'Chinese' if language == 'zh' else english(t(language))
            self.log(f'Language switched → {name}', 'CTRL')

    def apply_language(self):
        self.resizing_tab = True
        self.language_buttons[self.cfg.language].set_active(True)
        self.render_language(self.cfg.language)
        if not self.resize_idle:
            self.resize_idle = GLib.idle_add(self.restore_tab_size)

    def render_language(self, language):
        i18n.set_language(language)
        for setter, key in self.text_bindings:
            setter(t(key))
        for page in self.stack.get_children():
            name = self.stack.child_get_property(page, 'name')
            self.stack.child_set_property(page, 'title', str(t(name)))
        self.state.set_text(t(self.state_key))
        self.health.set_text(self.signal.level.label)
        self.inspector.set_tooltip_text(translated(self.health_details) or self.signal.level.label)
        self.update_start_label()
        self.update_brb_button()
        self.update_filename()
        self.copy_log.set_label(t('copied' if self.copy_timer else 'copy'))
        # Change only display cells: no selection changes, capture switches or mixer reconfiguration.
        for box, labels in self.combo_labels.items():
            for item in box.get_model():
                if item[1] in labels:
                    item[0] = t(labels[item[1]])
        for item in self.screen.get_model():
            item[0] = self.monitors[item[1]].label(item[1])
        self.update_source_summary()
        for channel in self.channels.values():
            channel.icon.set_tooltip_text(t(channel.kind))
            channel.effective.set_tooltip_text(t('effective_volume'))
        self.update_audio_summary(self.selected_audio())
        if self.notice.get_visible():
            self.notice.set_text(self.redact(translated(self.notice_message)))
        if self.bubble:
            self.bubble.apply_language()

    def remember_tab_size(self, *_):
        if self.resizing_tab or not self.get_mapped():
            return
        size = self.get_size()
        if size == self.resize_from or not all(map(valid_dimension, size)):
            return
        self.resize_from = None
        self.window_width, height = size
        # A language's minimum height is not a user resize preference.
        minimum = self.base.get_preferred_height_for_width(self.window_width).minimum_height
        if height != max(minimum, self.tab_heights[self.current_tab]):
            self.tab_heights[self.current_tab] = height if height > minimum or self.current_tab == 'logs' else 0

    def on_tab_changed(self, stack, _):
        self.current_tab = stack.get_visible_child_name()
        if not self.get_mapped():
            self.set_default_size(self.window_width, self.tab_heights[self.current_tab])
        elif not self.resize_idle:
            # Measure after Gtk.Stack invalidates the previous page's requisition.
            self.resizing_tab = True
            self.resize_idle = GLib.idle_add(self.restore_tab_size)

    def restore_tab_size(self):
        self.resize_idle = None
        # Gtk.Window.get_size() excludes the client-side titlebar and shadows.
        width = max(self.window_width, self.base.get_preferred_width().minimum_width)
        minimum = self.base.get_preferred_height_for_width(width).minimum_height
        height = max(self.tab_heights[self.current_tab], minimum)
        # GTK may allocate the new page at the old size before the WM responds.
        self.resize_from = self.get_size()
        if self.resize_from != (width, height):
            self.resize(width, height)
        else:
            self.resize_from = None
        self.resizing_tab = False
        return GLib.SOURCE_REMOVE

    def build_mixer(self):
        self.auto_balance = Gtk.Switch(active=self.cfg.audio_auto_balance, valign=Gtk.Align.CENTER,
                                       halign=Gtk.Align.END, focus_on_click=False)
        self.auto = Gtk.Switch(active=self.cfg.auto_mute, halign=Gtk.Align.END, focus_on_click=False)
        self.auto.connect('notify::active', self.auto_changed)
        self.audio = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.START)
        self.inputs = style(settings_list(), 'inputs')
        self.mix_options = settings_list()
        for title, items in (('inputs', self.inputs), ('options', self.mix_options)):
            header = self.label(title, xalign=0, margin_top=12, margin_bottom=4)
            self.audio.add(style(header, 'dim-label', 'section-title'))
            self.audio.add(items)
        icon = Gtk.Image.new_from_icon_name('dialog-information-symbolic', Gtk.IconSize.MENU)
        self.bind_text(icon.set_tooltip_text, 'balance_tip')
        setting(self.mix_options, self.label('balance', xalign=0), self.auto_balance, icon)
        setting(self.mix_options, self.label('auto_mute', xalign=0), self.auto)
        self.channels = {}
        self.volume_timers = {}
        self.audio_preview = self.meter_timer = None
        self.auto_balance.connect('notify::active', self.balance_changed)

    def selected_audio(self):
        return [name for name in self.cfg.audio_sources if name in self.channels]

    def refresh_audio(self, sources):
        for name in self.channels.keys() - sources.keys():
            if name in self.cfg.audio_sources:
                self.disconnect_audio(name)
            self.channels.pop(name).destroy()
        self.sources = sources
        for name, label in sources.items():
            if name in self.channels:
                title = self.channels[name].title
                if label != title.get_text():
                    title.set_text(label)
                    title.set_tooltip_text(label)
                continue
            channel = AudioRow(name, label, self.cfg)
            self.channels[name] = channel
            channel.switch.connect('notify::active', self.channel_changed, name)
            channel.scale.get_adjustment().connect('value-changed', self.volume_changed, name)
            self.inputs.add(channel)
            channel.show_all()
        self.sync_audio()

    def channel_changed(self, switch, _, name):
        if switch.get_active():
            self.cfg.audio_sources.append(name)
            kind = english(t(self.channels[name].kind))
            self.log(f'Audio channel enabled → {self.sources[name]} ({kind})', 'CTRL')
        else:
            self.cfg.audio_sources.remove(name)
            self.log(f'Audio channel disabled → {self.sources[name]}', 'CTRL')
        self.sync_audio()

    def disconnect_audio(self, name):
        switch = self.channels[name].switch
        self.cfg.audio_sources.remove(name)
        switch.handler_block_by_func(self.channel_changed)
        switch.set_active(False)
        switch.handler_unblock_by_func(self.channel_changed)
        self.log(f'Audio channel disconnected: {self.sources[name]}', 'WARN')

    def volume_changed(self, adjustment, name):
        value = round(adjustment.get_value())
        self.cfg.audio_volumes[name] = value
        mixer = self.stream.mixer if self.stream else self.audio_preview
        if mixer:
            mixer.volumes[name] = value
            # Read the new gain on the first meter poll after the mixer processes it.
            self.channels[name].next_effective = 0.
        if name in self.volume_timers:
            GLib.source_remove(self.volume_timers[name])
        message = f'Volume changed → {self.redact(self.sources[name])}: {value}%'

        def settled():
            del self.volume_timers[name]
            self.log(message, 'CTRL')
            return GLib.SOURCE_REMOVE

        self.volume_timers[name] = GLib.timeout_add(400, settled)

    def balance_changed(self, switch, _):
        self.cfg.audio_auto_balance = switch.get_active()
        self.log('Volume balancing enabled' if switch.get_active() else 'Volume balancing disabled', 'CTRL')
        self.sync_audio()

    def stop_preview(self):
        if self.audio_preview:
            self.audio_preview.stop()
            self.audio_preview = None

    def update_audio_summary(self, names):
        summary = t('selected', len(names)) if names else t('none')
        if names and self.cfg.audio_auto_balance:
            summary = t('balanced', summary)
        self.audio_summary.set_text(summary)
        self.mute_label.set_tooltip_text(None if names else t('silent'))

    def sync_audio(self, *_):
        names = self.selected_audio()
        auto = self.cfg.audio_auto_balance
        self.update_audio_summary(names)
        self.sync_mute()
        stopping = self.state_key == 'stopping'
        visible = bool(names) and self.stack.get_visible_child() is self.audio and not (self.destroyed or stopping)
        if visible and not self.stream and not self.retries:
            if not self.audio_preview:
                self.audio_preview = AudioMixer(config=self.cfg)
                self.audio_preview.start()
        else:
            self.stop_preview()
        mixer = self.stream.mixer if self.stream else self.audio_preview
        if mixer and not stopping:
            mixer.configure(names, self.cfg.audio_volumes, auto)
        if visible and not self.meter_timer:
            self.meter_timer = GLib.timeout_add(60, self.update_meters)
        elif not visible and self.meter_timer:
            GLib.source_remove(self.meter_timer)
            self.meter_timer = None
        for name, channel in self.channels.items():
            channel.meter.set_balance(auto)
            channel.effective.set_visible(auto)
            channel.next_effective = 0.
            if name not in names:
                channel.meter.set_value(0, 0)
            if not auto or name not in names:
                channel.effective.set_text('—' if auto else '')

    def check_audio(self, mixer):
        failed = [name for name, channel in mixer.channels.items() if channel.failed]
        for name in failed:
            self.disconnect_audio(name)
        if failed:
            self.sync_audio()

    def update_meters(self):
        mixer = self.stream.mixer if self.stream else self.audio_preview
        if mixer:
            if self.audio_preview:
                self.check_audio(mixer)
            now = time.monotonic()
            for name, channel in mixer.channels.items():
                row = self.channels[name]
                if not row.switch.get_active():
                    continue
                row.meter.set_value(channel.level, channel.raw_level)
                if row.meter.balance and now >= row.next_effective:
                    row.next_effective = now + 1.
                    text = f'{channel.effective_percent}%'
                    if text != row.effective.get_text():
                        row.effective.set_text(text)
        return True

    def build_logs(self):
        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, hexpand=True, vexpand=True)
        self.clear_log = Gtk.Button(focus_on_click=False)
        self.bind_text(self.clear_log.set_label, 'clear')
        self.auto_scroll = Gtk.CheckButton(active=self.cfg.auto_scroll, focus_on_click=False)
        self.bind_text(self.auto_scroll.set_label, 'scroll')
        self.copy_log = Gtk.Button(label=t('copy'), focus_on_click=False)
        self.copy_log.connect('clicked', self.copy_logs)
        self.copy_timer = None
        panel.pack_start(row(self.clear_log, self.copy_log, self.auto_scroll), False, True, 0)
        self.logview = Gtk.TextView(editable=False, cursor_visible=False, accepts_tab=False,
                                    wrap_mode=Gtk.WrapMode.WORD_CHAR,
                                    monospace=True, pixels_above_lines=2, pixels_below_lines=2,
                                    left_margin=8, right_margin=8, hexpand=True, vexpand=True)
        buf = self.logview.get_buffer()
        buf.create_tag('time', family='monospace', scale=.92)
        buf.create_tag('message', scale=1.0)
        for level in ('INFO', 'OK', 'CTRL', 'WARN', 'ERR'):
            buf.create_tag(level, weight=Pango.Weight.BOLD, scale=.92)
        self.logview.connect('style-updated', self.log_colors)
        self.log_colors(self.logview)
        self.clear_log.connect('clicked', lambda *_: buf.set_text(''))
        self.log_scroll = scrolled(self.logview)
        self.log_scroll.get_vadjustment().connect('changed', self.scroll_log)
        panel.pack_start(self.log_scroll, True, True, 0)
        self.logs = panel
        self.auto_scroll.connect('toggled', self.scroll_log)

    def copy_logs(self, button):
        buf = self.logview.get_buffer()
        text = buf.get_text(*buf.get_bounds(), False)
        clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        clipboard.set_text(self.redact(text), -1)
        clipboard.store()
        button.set_label(t('copied'))
        if self.copy_timer:
            GLib.source_remove(self.copy_timer)
        self.copy_timer = GLib.timeout_add(1500, self.reset_copy_label)

    def reset_copy_label(self):
        self.copy_timer = None
        self.copy_log.set_label(t('copy'))
        return GLib.SOURCE_REMOVE

    def log_colors(self, view):
        tags = view.get_buffer().get_tag_table()
        tags.lookup('time').props.foreground_rgba = theme_color(view, 'theme_fg_color', .65)
        for name, color in (('INFO', 'theme_fg_color'), ('message', 'theme_fg_color'),
                            ('OK', 'success_color'), ('CTRL', 'theme_selected_bg_color'),
                            ('WARN', 'warning_color'), ('ERR', 'error_color')):
            tags.lookup(name).props.foreground_rgba = theme_color(view, color)

    def scroll_log(self, *_):
        if self.auto_scroll.get_active() and self.stack.get_visible_child() is self.logs:
            adj = self.log_scroll.get_vadjustment()
            adj.set_value(max(adj.get_lower(), adj.get_upper() - adj.get_page_size()))

    def build_settings(self):
        cfg = self.cfg
        self.server = Gtk.Entry(text=cfg.server, hexpand=True,
                                placeholder_text='rtmp://peertube.example.com:1935/live')
        self.server.set_tooltip_text('rtmp:// (1935) · rtmps:// (443)')
        self.key = Gtk.Entry(text=cfg.key, visibility=False, hexpand=True)
        self.bind_text(self.key.set_placeholder_text, 'key')
        self.key.set_icon_from_icon_name(Gtk.EntryIconPosition.SECONDARY, 'view-reveal-symbolic')
        self.key.connect('icon-release', lambda e, *_: e.set_visibility(not e.get_visibility()))
        self.proxy = combo(zip(PROXIES, ('SOCKS5', 'HTTP', t('direct'))), cfg.proxy)
        self.host = Gtk.Entry(width_chars=13, hexpand=True)
        self.bind_text(self.host.set_tooltip_text, 'host')
        self.port = spin(cfg.socks5_port, 1, 65535, 1)
        self.bind_text(self.port.set_tooltip_text, 'port')
        self.proxy_changed(self.proxy, initial=True)
        self.proxy.connect('changed', self.proxy_changed)
        encoders = dict(zip(ENCODERS, ('auto_encoder', 'gpu', 'cpu')))
        self.encoder = combo(((v, t(key)) for v, key in encoders.items()), cfg.encoder)
        self.size = combo(((v, t('native') if v == SIZES[0] else v) for v in SIZES), cfg.size)
        self.combo_labels = {self.proxy: {'direct': 'direct'}, self.encoder: encoders,
                             self.size: {SIZES[0]: 'native'}}
        self.fps = combo(((v, f'{v} fps') for v in FPS), cfg.fps)
        self.bitrate = spin(cfg.bitrate, 1500, 6000, 100)
        self.preview = Gtk.Image()
        self.filename = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.MIDDLE, hexpand=True)
        choose = Gtk.Button(valign=Gtk.Align.CENTER, focus_on_click=False)
        self.bind_text(choose.set_label, 'choose')
        choose.connect('clicked', self.choose_brb)
        reset = Gtk.Button(valign=Gtk.Align.CENTER, focus_on_click=False)
        self.bind_text(reset.set_label, 'reset')
        reset.connect('clicked', self.reset_brb)
        self.show_brb(cfg.brb_image)
        for box, title in ((self.encoder, 'encoder'), (self.size, 'resolution'), (self.fps, 'fps')):
            box.connect('changed', self.setting_changed, title)
        self.bitrate.connect('value-changed', self.bitrate_changed)

        connection = settings_list()
        setting(connection, self.label('server', xalign=0), self.server)
        setting(connection, self.label('key', xalign=0), self.key)
        setting(connection, self.label('proxy', xalign=0), self.proxy)
        setting(connection, self.label('endpoint', xalign=0), row(self.host, self.port))
        self.connection = connection

        video = settings_list()
        setting(video, self.label('source', xalign=0), self.screen)
        self.start_only = (
            self.connection,
            setting(video, self.label('encoder', xalign=0), self.encoder),
            setting(video, self.label('resolution_fps', xalign=0), row(self.size, self.fps)),
            setting(video, self.label('bitrate', xalign=0), row(self.bitrate, Gtk.Label(label='kbps  ·  AAC 128k'))),
            setting(video, self.label('image', xalign=0),
                    style(row(self.preview, self.filename, choose, reset), 'image-actions')),
        )
        self.capture_border = Gtk.Switch(active=cfg.capture_border, halign=Gtk.Align.END, focus_on_click=False)
        setting(video, self.label('capture_border', xalign=0), self.capture_border)
        self.capture_border.connect('notify::active', self.capture_border_changed)
        self.video = video

    def capture_border_changed(self, switch, _):
        enabled = self.cfg.capture_border = switch.get_active()
        if self.stream:
            self.border.track(self.monitors.get(self.screen.get_active_id()) if enabled else None)
        self.log('Capture border enabled' if enabled else 'Capture border disabled', 'CTRL')
        self.save_settings()

    def setting_changed(self, box, title):
        key = self.combo_labels.get(box, {}).get(box.get_active_id())
        value = english(t(key)) if key else box.get_active_text()
        self.log(f'{english(t(title))} changed → {value}', 'CTRL')

    def bitrate_changed(self, spin):
        self.log(f'Bitrate changed → {spin.get_value_as_int()}k', 'CTRL')

    def auto_changed(self, switch, _):
        muted = self.sync_mute()
        message = 'Mute on BRB enabled' if switch.get_active() else 'Mute on BRB disabled'
        if self.stream and self.brb_active and not self.mute.get_active():
            self.send([('mute', muted)], message)
        else:
            self.log(message, 'CTRL')

    def update_filename(self):
        self.filename.set_text(t('default_image') if self.brb_image == str(brb.DEFAULT)
                               else Path(self.brb_image).name)

    def show_brb(self, name):
        path = brb.image_path(name)
        self.brb_image = str(brb.DEFAULT) if path == ROOT / brb.DEFAULT else str(path)
        self.update_filename()
        try:
            loader = GdkPixbuf.PixbufLoader.new_with_type('png')
            loader.write(brb.thumbnail(path))
            loader.close()
            self.preview.set_from_pixbuf(loader.get_pixbuf())
        except (GLib.Error, OSError, subprocess.SubprocessError):
            self.preview.set_from_icon_name('image-missing', Gtk.IconSize.DIALOG)

    def reset_brb(self, *_):
        self.show_brb(str(brb.DEFAULT))
        self.log('Default BRB image restored', 'CTRL')

    def choose_brb(self, *_):
        dialog = Gtk.FileChooserDialog(title=t('choose_image'), transient_for=self,
                                       action=Gtk.FileChooserAction.OPEN, modal=True)
        dialog.add_buttons(t('cancel'), Gtk.ResponseType.CANCEL, t('select'), Gtk.ResponseType.OK)
        images = Gtk.FileFilter()
        images.set_name('PNG / JPEG / WebP')
        for ext in brb.EXTENSIONS:
            images.add_pattern('*' + ext)
            images.add_pattern('*' + ext.upper())
        dialog.add_filter(images)
        try:
            if dialog.run() == Gtk.ResponseType.OK:
                filename = dialog.get_filename()
                self.show_brb(brb.import_image(filename))
                self.log(f'BRB image imported: {Path(filename).name}', 'CTRL')
        except (OSError, ValueError, subprocess.SubprocessError):
            self.log(t('import_error'), 'ERR')
        finally:
            dialog.destroy()

    def reset_camera_switch(self):
        with self.camera.handler_block(self.camera_handler):
            self.camera.set_active(False)

    def toggle_camera(self, switch, event):
        if not switch.get_active():
            if self.bubble:
                self.bubble.destroy()
            return
        try:
            cfg = self.cfg
            self.bubble = CamBubble(cfg.camera_device, size=cfg.camera_size, x=cfg.camera_x,
                                    y=cfg.camera_y, mirror=cfg.camera_mirror,
                                    border=cfg.camera_border, ontop=cfg.camera_ontop)
        except OSError:
            self.log(t('camera_error'), 'ERR')
            self.reset_camera_switch()
            return
        self.bubble.connect('destroy', self.camera_closed)
        self.bubble.show_all()
        if event:
            self.log(f'Camera bubble opened ({self.cfg.camera_device})', 'CTRL')

    def remember_camera(self):
        cfg = self.cfg
        (cfg.camera_size, cfg.camera_x, cfg.camera_y, cfg.camera_mirror,
         cfg.camera_border, cfg.camera_ontop) = self.bubble.state()

    def camera_closed(self, bubble):
        self.remember_camera()
        self.bubble = None
        self.reset_camera_switch()
        if bubble.failed:
            self.log(t('camera_lost'), 'ERR')
        else:
            self.log('Camera bubble closed', 'CTRL')

    def store_endpoint(self):
        self.port.update()
        if self.cfg.proxy == 'socks5':
            self.cfg.socks5_host = self.host.get_text().strip()
            self.cfg.socks5_port = self.port.get_value_as_int()
        elif self.cfg.proxy == 'http':
            self.cfg.http_host = self.host.get_text().strip()
            self.cfg.http_port = self.port.get_value_as_int()

    def proxy_changed(self, combo, initial=False):
        if not initial:
            self.store_endpoint()
        self.cfg.proxy = combo.get_active_id()
        endpoint = self.cfg.proxy_endpoint()
        if endpoint:
            self.host.set_text(endpoint[0])
            self.port.set_value(endpoint[1])
        for w in (self.host, self.port):
            w.set_sensitive(endpoint is not None)
        if not initial:
            mode = f'{self.cfg.proxy.upper()} ({endpoint[0]}:{endpoint[1]})' if endpoint else 'Direct'
            self.log(f'Proxy mode changed → {mode}', 'CTRL')

    def scan(self):
        def collect():
            GLib.idle_add(self.apply_devices, devices.screens() | devices.windows(), devices.sources())
        if not self.scanning:
            self.scanning = True
            threading.Thread(target=collect, daemon=True).start()
        return True

    def apply_devices(self, monitors, sources):
        self.scanning = False
        if self.destroyed or self.state_key == 'stopping':
            return
        if sources != self.sources:
            self.refresh_audio(sources)
        if monitors == self.monitors:
            return
        selected = self.screen.get_active_id()
        idle = not self.stream and not self.retries
        if not selected and idle:
            selected = self.cfg.screen
        old, new = self.monitors.get(selected), monitors.get(selected)
        labels = {key: screen.label(key) for key, screen in monitors.items()}
        if labels != {key: screen.label(key) for key, screen in self.monitors.items()}:
            with self.screen.handler_block(self.screen_handler):
                self.screen.remove_all()
                for key, label in labels.items():
                    self.screen.append(key, label)
                if selected in labels:
                    self.screen.set_active_id(selected)
                elif idle:
                    self.screen.set_active(0)
            self.update_source_summary()
        self.monitors = monitors
        if self.stream and old and (not new or old.inputs(1) != new.inputs(1)):
            self.switch_video(new)
            if not new:
                reason = 'Captured window closed or hidden' if old.xid else 'Captured display disconnected'
                action = 'BRB remains active' if self.brb_active else 'Holding the last frame'
                self.log(f'{reason}. {action}. Choose another source.', 'WARN')
            elif old.xid and not self.brb_active:
                self.log(f'Window resized. Restarting capture → {english(new.label(selected))}', 'WARN')

    def switch_video(self, screen):
        self.notice.hide()
        label = screen.label(self.screen.get_active_id()) if screen else None
        self.stream.switch_source(screen, label)
        if self.cfg.capture_border:
            self.border.track(screen)

    def update_source_summary(self):
        text = self.screen.get_active_text() or ''
        self.screen.set_tooltip_text(text)
        self.source_summary.set_text(text)

    def source_changed(self, box):
        self.update_source_summary()
        if self.stream:
            self.switch_video(self.monitors.get(box.get_active_id()))
        elif box.get_active_id() in self.monitors:
            key = box.get_active_id()
            self.log(f'Source selected → {english(self.monitors[key].label(key))}', 'CTRL')

    def config(self):
        self.remember_tab_size()
        self.store_endpoint()
        if self.bubble:
            self.remember_camera()
        return replace(self.cfg, server=self.server.get_text().strip(), key=self.key.get_text().strip(),
                      active_tab=self.current_tab, window_width=self.window_width,
                      tab_heights=self.tab_heights.copy(),
                      screen=self.screen.get_active_id() or '*',
                      audio_sources=self.selected_audio(), audio_volumes=self.cfg.audio_volumes.copy(),
                      size=self.size.get_active_id(),
                      fps=int(self.fps.get_active_id()), bitrate=self.bitrate.get_value_as_int(),
                      encoder=self.encoder.get_active_id(), brb_image=self.brb_image,
                      stamp=self.stamp.get_active(), mute=self.mute.get_active(),
                      camera=bool(self.bubble), auto_scroll=self.auto_scroll.get_active(),
                      auto_mute=self.auto.get_active())

    def redact(self, text):
        # Source labels, window titles and filenames can also contain the key.
        keys = {self.cfg.key, self.key.get_text().strip()}
        if self.stream:
            keys.add(self.stream.config.key)
        for key in sorted(filter(None, keys), key=len, reverse=True):
            text = text.replace(key, '***')
        return text

    def log(self, message, level='INFO'):
        text = ' '.join(self.redact(english(message)).splitlines())
        buf = self.logview.get_buffer()
        buf.insert_with_tags_by_name(buf.get_end_iter(), time.strftime('%H:%M:%S  '), 'time')
        buf.insert_with_tags_by_name(buf.get_end_iter(), f'{level:<4}  ', level)
        buf.insert_with_tags_by_name(buf.get_end_iter(), text + '\n', 'message')
        if buf.get_line_count() > 200:
            buf.delete(buf.get_start_iter(), buf.get_iter_at_line(1))
            self.scroll_log()
        if level == 'ERR':
            message = translated(message)
            notice = ' '.join(self.redact(message).splitlines())
            self.notice_message = message if message == notice else notice
            self.notice.set_text(notice)
            self.notice.show()

    def sync_mute(self):
        silent = not self.selected_audio()
        forced = self.brb_active and self.auto.get_active()
        self.mute.set_sensitive(not silent and not forced and self.stamp.get_sensitive())
        # Keep the manual switch state intact during forced mute; never emit notify::active.
        return forced or self.mute.get_active()

    def update_brb_button(self):
        self.brb.set_label(t('resume' if self.brb_active else 'brb'))
        self.brb.set_tooltip_text(t('resume_tip' if self.brb_active else 'brb_tip'))

    def set_brb(self, active):
        self.brb_active = active
        self.update_brb_button()
        if active:
            style(self.brb, 'warn')
        else:
            self.brb.get_style_context().remove_class('warn')

    def toggle_brb(self, button):
        self.set_brb(not self.brb_active)
        muted = self.sync_mute()
        batch = [('brb', self.brb_active)]
        message = 'BRB enabled' if self.brb_active else 'BRB disabled'
        if self.auto.get_active() and not self.mute.get_active():
            batch.insert(0 if self.brb_active else 1, ('mute', muted))
            if self.stream and self.selected_audio():
                message += ' (automatically muted)' if self.brb_active else ' (audio restored)'
        self.send(batch, message)

    def toggle(self, switch, _):
        muted = self.sync_mute()
        active = switch.get_active()
        if switch is self.mute:
            batch = [('mute', muted)]
            message = 'Audio muted' if active else 'Audio unmuted'
        else:
            batch = [('stamp', active)]
            message = 'Timestamp enabled' if active else 'Timestamp disabled'
        self.send(batch, message)

    def send(self, batch, message):
        if not self.stream:
            self.log(message, 'CTRL')
            return
        self.pending.append((message, ('brb', False) in batch))
        self.stream_controls(False)
        self.stream.submit(batch)

    def stream_controls(self, enabled):
        resuming = any(resume for _, resume in self.pending)
        self.stamp.set_sensitive(enabled)
        self.brb.set_sensitive(enabled or (resuming and not self.brb_active and self.state_key != 'stopping'))
        self.auto.set_sensitive(not resuming)
        self.sync_mute()

    def start_stop(self, *_):
        if self.state_key == 'stopping':
            self.log('Force stopping stream…', 'WARN')
            self.stream.close_async()
            self.start.set_sensitive(False)
        elif self.state_key == 'live' and self.stream.proc.poll() is None:
            self.user_stopped = True
            self.show_state('stopping', 'warn')
            self.stream_controls(False)
            self.video.set_sensitive(False)
            self.audio.set_sensitive(False)
            self.border.track(None)
            self.sync_audio()
            self.log('Stopping stream, draining queued data…')
            self.stream.stop_async()
        elif self.stream or self.retry_timer:
            self.stop()
            self.save_settings()
        else:
            self.begin_stream()

    def begin_stream(self):
        cfg = self.config()
        screen = self.monitors.get(self.screen.get_active_id())
        try:
            if not screen or (self.retries and screen.xid and not window_geometry(screen.xid)):
                raise ValueError(t('invalid_source'))
            cfg.validate()
        except ValueError as exc:
            reason = exc.args[0] if exc.args else str(exc)
            if self.retries:
                self.stop(t('cannot_retry', reason))
            else:
                self.log(reason, 'ERR')
            return
        self.key.set_visibility(False)
        self.notice.hide()
        host, port, app = cfg.target()
        endpoint = cfg.proxy_endpoint()
        proxy = f'{cfg.proxy.upper()} {endpoint[0]}:{endpoint[1]}' if endpoint else t('direct')
        action = f'Reconnecting (attempt {self.retries})' if self.retries else 'Connecting'
        self.log(f'{action} to streaming server → {host}:{port}{app} ({english(proxy)})')
        try:
            if not self.retries:
                save(cfg)
            self.stop_preview()
            self.stream = Stream(cfg, screen, brb=self.brb_active, stamp=cfg.stamp, mute=self.sync_mute())
        except (OSError, ValueError):
            if self.retries:
                self.schedule_reconnect('Stream failed to start')
            else:
                self.show_health(Health.OFFLINE)
                self.sync_audio()
                self.log(t('startup_error'), 'ERR')
            return
        self.user_stopped = False
        if self.cfg.capture_border:
            self.border.track(screen)
        self.poll = GLib.timeout_add(1000, self.tick)
        for setting in self.start_only:
            setting.set_sensitive(False)
        self.stream_controls(False)
        self.start.get_style_context().remove_class('suggested-action')
        style(self.start, 'destructive-action')
        if not self.retries:
            self.show_state('connecting', 'warn')
            self.show_health(Health.STARTING)
        for value in self.values:
            value.set_text('—')
        self.clock.set_text('00:00:00')
        self.connecting = time.monotonic()
        self.initial_source = screen

    def update_start_label(self):
        self.start.set_label(t({'standby': 'start', 'stopping': 'force_stop'}.get(self.state_key, 'stop')))

    def show_state(self, key, color=''):
        self.state_key = key
        self.update_start_label()
        pill(self.state, t(key), color)

    def schedule_reconnect(self, reason):
        if self.user_stopped or self.destroyed:
            return
        if self.retries == len(RECONNECT_DELAYS):
            self.stop(t('exhausted', self.retries))
            return
        self.close_stream()
        self.stream_controls(False)
        self.show_state('retrying', 'warn')
        self.show_health(Health.OFFLINE)
        delay = RECONNECT_DELAYS[self.retries]
        self.retries += 1
        self.log(f'Disconnected ({reason}). Retrying in {delay} s (attempt {self.retries})…', 'WARN')
        self.retry_timer = GLib.timeout_add_seconds(delay, self.reconnect)

    def reconnect(self):
        self.retry_timer = None
        if not self.user_stopped and not self.destroyed:
            self.begin_stream()
        return GLib.SOURCE_REMOVE

    def close_stream(self):
        self.border.track(None)
        if self.poll:
            GLib.source_remove(self.poll)
            self.poll = None
        if self.stream and (self.state_key != 'stopping' or self.stream.stop_thread.is_alive()):
            self.stream.close_async()
        self.stream = self.started = None
        if any(resume for _, resume in self.pending):
            self.set_brb(True)  # Never reconnect uncovered after an unconfirmed resume.
        self.pending.clear()

    def stop(self, error=''):
        self.user_stopped = not error
        if self.retry_timer:
            GLib.source_remove(self.retry_timer)
            self.retry_timer = None
            if not error:
                self.log('Reconnection cancelled', 'CTRL')
        self.retries = 0
        elapsed = int(time.monotonic() - self.started) if self.started else 0
        stream = self.stream
        self.close_stream()
        self.show_state('standby')
        self.sync_audio()
        self.show_health(Health.OFFLINE if error else Health.IDLE)
        if error:
            self.log(error, 'ERR')
        if stream:
            total = stream.bridge.total
            self.log(f'Stream stopped · Duration {duration(elapsed)} · Sent {total/1e6:.1f} MB')
        self.stream_controls(True)
        for setting in (*self.start_only, self.start, self.video, self.audio):
            setting.set_sensitive(True)
        self.start.get_style_context().remove_class('destructive-action')
        style(self.start, 'suggested-action')

    def show_health(self, level, details=''):
        previous = self.signal.level
        self.health_details = details
        self.inspector.set_tooltip_text(details or level.label)
        if previous == level:
            return
        if details and previous not in (Health.STARTING, Health.IDLE):
            worse = level.bars < previous.bars
            change = 'degraded' if worse else 'recovered'
            self.log(f'Network {change}: {english(level.label)} · {english(details)}', 'WARN' if worse else 'OK')
        self.signal.level = level
        self.signal.queue_draw()
        pill(self.health, level.label, level.color)

    def tick(self):
        s = self.stream
        if not s:
            return True
        if self.state_key == 'stopping':
            finished = not s.stop_thread.is_alive()
            self.update_dashboard(s)
            if finished:
                self.stop()
                self.save_settings()
                return GLib.SOURCE_REMOVE
            return True
        self.check_audio(s.mixer)
        while not s.events.empty():
            event = s.events.get_nowait()
            if event is False:
                self.stop(t('unconfirmed'))
                return True
            if event is SWITCH_FAILED:
                self.border.track(None)
                self.log(t('switch_error'), 'ERR')
            elif event is RESUME_FAILED:
                self.pending.popleft()
                if not self.brb_active:
                    self.set_brb(True)
                    self.log('Could not resume capture. BRB remains active. Check the source and retry.', 'ERR')
            elif event is True:
                message, _ = self.pending.popleft()
                self.log(message, 'CTRL')
            elif isinstance(event, tuple):
                level, message = event
                self.log(message, level)
            else:
                self.log(event, 'ERR')
        now = time.monotonic()
        if s.proc.poll() is not None:
            self.schedule_reconnect('FFmpeg exited')
        elif s.bridge.done.is_set():
            self.schedule_reconnect('RTMP disconnected')
        elif not self.started and now-self.connecting > 25:
            self.schedule_reconnect('Connection timed out')
        if not self.stream:
            return GLib.SOURCE_REMOVE
        self.update_dashboard(s)
        return True

    def update_dashboard(self, s):
        now = time.monotonic()
        flow = s.bridge.sample()
        stats = s.stats
        encoder = t('gpu' if s.encoder == 'vaapi' else 'cpu')
        ratio = '—' if flow.send_ratio is None else f'{flow.send_ratio:.0%}'
        delay = f'{flow.send_queue_ms:.0f} ms'
        stall = f'{flow.send_stall_ms:.0f} ms'
        width, height = s.dimensions
        if not self.started and stats.updated and stats.speed > 0:
            self.started = now
            self.show_state('live', 'good')
            message = 'Reconnected. Stream resumed' if self.retries else 'Stream started'
            self.retries = 0
            names = [self.sources[name] for name in self.selected_audio()]
            balance = 'On' if self.cfg.audio_auto_balance else 'Off'
            source = english(self.initial_source.label(s.config.screen))
            self.log(f'{message} · {english(encoder)} · {width}×{height}@{s.config.fps}fps · {s.config.bitrate}k · '
                     f'Source: {source} · Audio channels: {len(names)} {", ".join(names)} · Balance: {balance}', 'OK')
        if self.started and self.state_key != 'stopping':
            self.stream_controls(not self.pending)
            elapsed = int(now - self.started)
            self.clock.set_text(duration(elapsed))
            level = stats.health(s.config.fps, flow, self.started, now)
            details = t('details', delay, ratio, stall, stats.dropped, stats.fps, s.config.fps, stats.speed)
            if level == Health.OFFLINE:
                details = t('stalled', details)
            self.show_health(level, details)
        for label, text in zip(self.values, (
                f'{flow.recent_bps/1e6:.2f} Mbps', f'{flow.total/1e6:.1f} MB',
                delay, ratio, stall, str(stats.dropped),
                f'{width}×{height}', f'{stats.fps:.1f} / {s.config.fps} fps', encoder)):
            if label.get_text() != text:
                label.set_text(text)

    def save_settings(self):
        try:
            save(self.config())
        except OSError:
            pass

    def shutdown(self, *_):
        self.destroyed = True
        self.stop()
        self.save_settings()
        if self.resize_idle:
            GLib.source_remove(self.resize_idle)
        self.border.destroy()
        if self.bubble:
            self.bubble.destroy()
        if self.copy_timer:
            GLib.source_remove(self.copy_timer)
        for timer in self.volume_timers.values():
            GLib.source_remove(timer)
        GLib.source_remove(self.scan_timer)
        if Gtk.main_level():
            Gtk.main_quit()
