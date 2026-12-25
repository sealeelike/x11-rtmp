import json
import os
import socket
import tempfile
from dataclasses import replace
import time
import unittest
from pathlib import Path
from string import Formatter
from unittest.mock import patch

from x11_rtmp import i18n

from x11_rtmp.config import Config, ROOT, load, save
from x11_rtmp.proxy_bridge import Bridge, FlowMeter, FlowSample, receive
from x11_rtmp.telemetry import Health, Telemetry, grade


class LanguageTest(unittest.TestCase):
    def test_detection(self):
        for key in ('LC_ALL', 'LC_MESSAGES', 'LANG', 'LANGUAGE'):
            for locale, expected in [('zh_CN.UTF-8', 'zh'), ('en_US.UTF-8', 'en')]:
                with self.subTest(key=key, locale=locale), patch.dict(os.environ, {key: locale}, clear=True):
                    self.assertEqual(i18n.resolve_language('auto'), expected)
                    for explicit in ('zh', 'en'):
                        self.assertEqual(i18n.resolve_language(explicit), explicit)
        with patch.dict(os.environ, {'LANG': 'zh_TW', 'LC_ALL': 'C'}, clear=True):
            self.assertEqual(i18n.resolve_language(), 'en')

    def test_translation_parity(self):
        def fields(text):
            return sorted((field, spec, conv) for _, field, spec, conv in Formatter().parse(text)
                          if field is not None)

        zh, en = (i18n.TRANSLATIONS[lang] for lang in ('zh', 'en'))
        self.assertEqual(zh.keys(), en.keys())
        for key in zh:
            with self.subTest(key=key):
                self.assertTrue(zh[key] and en[key])
                self.assertEqual(fields(zh[key]), fields(en[key]))


class ConfigTest(unittest.TestCase):
    def test_default_config_migration(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            current = root / 'x11-rtmp/config.json'
            legacy = root / 'peertube-live/config.json'
            with patch('x11_rtmp.config.CONFIG', current), patch('x11_rtmp.config.LEGACY_CONFIG', legacy):
                old = Config(server='rtmp://peertube.example.com:1935/live', fps=24)
                save(old, legacy)
                self.assertEqual(load(), old)
                self.assertFalse(current.exists())
                self.assertEqual(load(current), Config())
                updated = replace(old, fps=60)
                save(updated)
                self.assertEqual(current.stat().st_mode & 0o777, 0o600)
                self.assertEqual(load(), updated)
                self.assertEqual(load(legacy), old)

    def test_language(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'config.json'
            for language in ('zh', 'en', 'auto'):
                save(Config(language=language), path)
                self.assertEqual(load(path).language, language)
            for content in ('{}', '{"language":"fr"}', '{"language":42}', '{"language":null}'):
                path.write_text(content)
                self.assertEqual(load(path).language, 'auto')

    def test_private_round_trip(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as d:
            path = Path(d) / 'private/config.json'
            config = Config(key='dummy-value', brb_image='assets/brb/稍等片刻.png')
            self.assertEqual(load(path), Config())
            save(config, path)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(config, load(path))
            self.assertNotIn(config.key, repr(config))
            path.write_text('{')
            self.assertEqual(load(path), Config())

    def test_window_width_and_tab_heights(self):
        defaults = {'video': 0, 'audio': 0, 'connection': 0, 'logs': 580}
        cfg = Config()
        self.assertEqual(cfg.window_width, 530)
        self.assertEqual(cfg.tab_heights, defaults)
        cfg.window_width = 640
        cfg.tab_heights['logs'] = 760
        self.assertEqual(Config().tab_heights, defaults)
        with tempfile.TemporaryDirectory(dir=ROOT) as d:
            path = Path(d) / 'config.json'
            save(cfg, path)
            self.assertEqual(load(path), cfg)
            for invalid in (None, 'bad', [530, 720], -1, 0, True, 720.5, 2**40):
                heights = {'video': invalid, 'logs': 760, 'other': 700}
                path.write_text(json.dumps({'window_width': invalid, 'tab_heights': heights}))
                self.assertEqual(load(path), replace(cfg, window_width=530))
            path.write_text('{"tab_heights": []}')
            self.assertEqual(load(path), Config())

    def test_legacy_tab_sizes(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'config.json'
            raw = {'active_tab': 'logs', 'tab_sizes': {'video': [590, 800], 'logs': [640, 760],
                                                      'connection': [123], 'audio': [-1, 999]}}
            path.write_text(json.dumps(raw))
            cfg = load(path)
            self.assertEqual(cfg.window_width, 640)
            self.assertEqual(cfg.tab_heights, {'video': 800, 'audio': 0, 'connection': 0, 'logs': 760})
            raw.update(window_width=700, tab_heights={'logs': 820})
            path.write_text(json.dumps(raw))
            self.assertEqual(load(path).window_width, 700)
            self.assertEqual(load(path).tab_heights, cfg.tab_heights | {'logs': 820})
            save(cfg, path)
            self.assertNotIn('tab_sizes', json.loads(path.read_text()))

    def test_control_settings(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'config.json'
            path.write_text('{"fps": 24, "brb_active": true}')
            self.assertEqual(load(path), Config(fps=24))
            self.assertTrue(Config().capture_border)
            cfg = Config(stamp=True, mute=True, camera=True, auto_scroll=False, capture_border=False,
                         camera_size=480, camera_x=101, camera_y=202,
                         camera_mirror=True, camera_border=False, camera_ontop=False)
            save(cfg, path)
            self.assertEqual(load(path), cfg)
            self.assertNotIn('brb_active', json.loads(path.read_text()))
            for size, expected in ((10, 120), (9999, 900), ('bad', 320)):
                path.write_text(json.dumps(dict(camera_size=size, stamp=1)))
                self.assertEqual(load(path), Config(camera_size=expected))

    def test_proxy_endpoints(self):
        self.assertEqual(Config().proxy_endpoint(), ('127.0.0.1', 7891))
        self.assertEqual(Config(proxy='http').proxy_endpoint(), ('127.0.0.1', 7892))
        self.assertIsNone(Config(proxy='direct').proxy_endpoint())
        with tempfile.TemporaryDirectory(dir=ROOT) as d:
            path = Path(d) / 'config.json'
            cfg = Config(socks5_host='socks.test', socks5_port=1100, http_host='http.test', http_port=2200)
            save(cfg, path)
            self.assertEqual(cfg, load(path))
            for mode in ('socks5', 'http', 'direct'):
                path.write_text(json.dumps(dict(proxy=mode, host='legacy.test', port=7890)))
                expected = Config(proxy=mode)
                if mode != 'direct':
                    setattr(expected, mode + '_host', 'legacy.test')
                    setattr(expected, mode + '_port', 7890)
                self.assertEqual(load(path), expected)

    def test_brb_image(self):
        from x11_rtmp import brb, streamer
        self.assertFalse(hasattr(streamer, 'render_card'))
        self.assertNotIn('message', vars(Config()))
        default = ROOT / 'assets/brb-default.png'
        self.assertEqual(brb.image_path('assets/brb/missing.png'), default)
        with tempfile.TemporaryDirectory() as d, patch.object(brb, 'ROOT', Path(d)):
            config = Path(d) / 'user/config.json'
            with patch.object(brb, 'CONFIG', config):
                name = brb.import_image(default)
            expected = config.parent / 'brb/brb-default.png'
            save(Config(brb_image=name), config)
            self.assertEqual(brb.image_path(load(config).brb_image), expected)
            self.assertEqual(expected.read_bytes(), default.read_bytes())
            legacy = Path(d) / 'assets/brb/card.png'
            legacy.parent.mkdir(parents=True)
            expected.rename(legacy)
            self.assertEqual(brb.image_path('assets/brb/card.png'), legacy)
            self.assertEqual(brb.image_path(str(legacy)), legacy)
            self.assertEqual(brb.image_path(name), Path(d) / 'assets/brb-default.png')

    def test_server_ports(self):
        for scheme, port, expected in [('rtmp', '', 1935), ('rtmps', '', 443),
                                       ('RTmPS', ':1936', 1936), ('RTMP', ':443', 443)]:
            with self.subTest(scheme=scheme):
                config = Config(server=f'{scheme}://video.example.com{port}/Live/')
                self.assertEqual(config.target(), ('video.example.com', expected, '/Live'))

    def test_validation(self):
        for url in ('https://host/live', 'rtmps://host:0/live', 'rtmp://host', 'rtmp://bad:70000/app',
                    'rtmp://foo@host/live', 'rtmp://server\r\n/live'):
            with self.assertRaises(ValueError):
                Config(server=url, key='dummy').validate()
        self.assertEqual(Config(server='rtmp://peertube.example.com:1935/live/').target(),
                         ('peertube.example.com', 1935, '/live'))
        with self.assertRaises(ValueError):
            Config().validate()


class TelemetryTest(unittest.TestCase):
    clean = FlowSample(2500000, 1234, 0, 0, 1, 0)

    def test_progress_and_stats(self):
        stats = Telemetry()
        self.assertEqual(stats.health(30, self.clean, None, 0), Health.IDLE)
        for line in ['fps=29.90', 'speed=0.98x', 'drop_frames=0', 'bitrate= 2480.3kbits/s']:
            stats.parse(line)
        self.assertEqual(stats.bitrate, 2480.3)
        start = stats.updated
        self.assertEqual(stats.health(30, self.clean, start, start+2.9), Health.STARTING)
        self.assertEqual(stats.health(30, self.clean, start, start+3), Health.EXCELLENT)
        stats.parse('frame= 245 fps=30 drop=2 speed= 1.0x')
        self.assertEqual(stats.dropped, 2)
        self.assertEqual(stats.health(30, self.clean, start, start+6), Health.OFFLINE)

    def test_grades(self):
        for queue, ratio, stall, expected in [(199, .95, 299, Health.EXCELLENT),
                                               (200, .90, 300, Health.GOOD),
                                               (500, .80, 499, Health.FAIR),
                                               (1000, .79, 1000, Health.POOR)]:
            flow = replace(self.clean, send_queue_ms=queue, send_ratio=ratio, send_stall_ms=stall)
            self.assertEqual(grade(flow, 1, 0), expected)
        self.assertEqual(grade(self.clean, .75, 0), Health.GOOD)
        self.assertEqual(grade(self.clean, 1, 2), Health.GOOD)

    def test_one_second_drop_window_and_hysteresis(self):
        stats = Telemetry(fps=30, speed=1)
        levels = []
        for second in range(3, 13):
            if second == 4:
                stats.parse('drop_frames=2')
            stats.updated = second
            levels.append(stats.health(30, self.clean, 0, second))
            self.assertEqual(sum(n for _, n in stats.drops), 2 if 4 <= second < 7 else 0)
        self.assertEqual(levels, [Health.EXCELLENT] * 3 + [Health.GOOD] * 6 + [Health.EXCELLENT])

    def test_hysteresis_and_caps(self):
        stats = Telemetry(fps=30, speed=1)
        def level(now, **changes):
            return stats.health(30, replace(self.clean, **changes), 0, now)
        self.assertEqual(level(3), Health.EXCELLENT)
        for t in (4, 5.99):
            self.assertEqual(level(t, send_queue_ms=600), Health.EXCELLENT)
        self.assertEqual(level(6, send_queue_ms=600), Health.GOOD)
        for t in (7, 11.99):
            self.assertEqual(level(t), Health.GOOD)
        self.assertEqual(level(12), Health.EXCELLENT)
        self.assertEqual(level(13, send_stall_ms=2000), Health.POOR)
        self.assertEqual(level(14), Health.POOR)
        self.assertEqual(level(19), Health.EXCELLENT)
        self.assertEqual(level(20, send_queue_ms=2000), Health.POOR)
        level(21)
        self.assertEqual(level(26), Health.EXCELLENT)
        self.assertEqual(level(27, send_ratio=.79), Health.EXCELLENT)
        self.assertEqual(level(29, send_ratio=.79), Health.POOR)
        self.assertEqual(stats.health(30, self.clean, 0, 30, error=True), Health.OFFLINE)


class BridgeTest(unittest.TestCase):
    def test_flow_meter(self):
        with patch('x11_rtmp.proxy_bridge.time.monotonic', return_value=0) as clock:
            meter = FlowMeter(8000)
            self.assertIsNone(meter.sample(0).send_ratio)
            meter.record(produced=2000, sent=2000)
            clock.return_value = 1
            self.assertEqual(meter.sample(200), FlowSample(16000, 2000, 200, 100, 1, 1000))
            clock.return_value = 2
            meter.record(produced=1000, sent=250)
            clock.return_value = 4
            self.assertEqual(meter.sample(750), FlowSample(2000/3, 2250, 750, 750, .75, 2000))
            clock.return_value = 5
            self.assertEqual(meter.sample(750).send_ratio, .25)
            clock.return_value = 7
            stalled = meter.sample(750)
            self.assertIsNone(stalled.send_ratio)
            self.assertEqual(stalled.send_stall_ms, 5000)
            meter.record(sent=750)
            self.assertEqual(meter.sample(0).send_stall_ms, 0)
            clock.return_value = 20
            meter.record(produced=10)
            self.assertEqual(meter.sample(10).send_stall_ms, 0)

    def test_upload_counts_kernel_drain_without_more_writes(self):
        with patch('x11_rtmp.proxy_bridge.time.monotonic', return_value=0) as clock:
            meter = FlowMeter(8000)
            meter.record(produced=3000, sent=3000)
            for second in (1, 2, 3):
                clock.return_value = second
                remaining = 3000 - second * 1000
                flow = meter.sample(remaining, unacked=remaining)
                self.assertEqual(flow.total, second * 1000)
                self.assertEqual(flow.recent_bps, 8000)
                self.assertEqual(flow.send_queue_ms, remaining)

    def test_transports(self):
        for mode in ('socks5', 'http', 'direct'):
            with self.subTest(mode=mode), socket.create_server(('127.0.0.1', 0)) as server:
                addr = server.getsockname()
                payload = os.urandom(160000)
                bridge = Bridge(addr if mode == 'direct' else ('mock.test', 1935), mode, addr)
                try:
                    with socket.create_connection(('127.0.0.1', bridge.port), 3) as src, server.accept()[0] as dest:
                        dest.settimeout(3)
                        if mode == 'socks5':
                            self.assertEqual(receive(dest, 3), b'\x05\x01\x00')
                            dest.sendall(b'\x05\x00')
                            self.assertEqual(receive(dest, 16), b'\x05\x01\x00\x03\x09mock.test\x07\x8f')
                            dest.sendall(b'\x05\x00\x00\x01' + bytes(6))
                        if mode == 'http':
                            request = b'CONNECT mock.test:1935 HTTP/1.1\r\nHost: mock.test:1935\r\n\r\n'
                            self.assertEqual(receive(dest, len(request)), request)
                            dest.sendall(b'HTTP/1.1 200 OK\r\n\r\n')
                        src.sendall(payload)
                        dest.sendall(receive(dest, len(payload)))
                        self.assertEqual(receive(src, len(payload)), payload)
                        flow = bridge.sample()
                        self.assertGreater(flow.recent_bps, 0)
                        self.assertEqual(flow.total, len(payload))
                        self.assertEqual(flow.send_ratio, 1)
                        self.assertGreaterEqual(flow.queued_bytes, 0)
                finally:
                    bridge.close()
                self.assertFalse(bridge.thread.is_alive())

    def test_client_eof_drains_pending_and_tcp_queue(self):
        with socket.create_server(('127.0.0.1', 0)) as server:
            server.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            server.settimeout(3)
            bridge = Bridge(server.getsockname())
            self.addCleanup(bridge.close)
            with socket.create_connection(('127.0.0.1', bridge.port), 3) as src, server.accept()[0] as dest:
                dest.settimeout(3)
                src.sendall(b'hello')
                self.assertEqual(receive(dest, 5), b'hello')
                bridge.upstream.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
                payload = os.urandom(200000)
                src.sendall(payload)
                src.shutdown(socket.SHUT_WR)
                self.assertFalse(bridge.done.wait(.2))
                self.assertGreater(len(bridge.pending), 0)
                self.assertEqual(receive(dest, len(payload)), payload)
                self.assertEqual(dest.recv(1), b'')
                self.assertTrue(bridge.done.wait(1))
                self.assertTrue(bridge.drained)
                self.assertFalse(bridge.error)
                flow = bridge.sample()
                self.assertEqual(flow.total, 5 + len(payload))
                self.assertEqual(flow.queued_bytes, 0)

    def test_backpressure(self):
        with socket.create_server(('127.0.0.1', 0)) as server:
            server.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            server.settimeout(2)
            bridge = Bridge(server.getsockname())
            try:
                with socket.create_connection(('127.0.0.1', bridge.port), 2) as source, server.accept()[0]:
                    source.sendall(bytes(900000))
                    source.shutdown(socket.SHUT_WR)
                    self.assertFalse(bridge.done.wait(.25))
                    flow = bridge.sample()
                    self.assertGreater(flow.queued_bytes, 100000)
                    self.assertGreater(flow.send_queue_ms, 0)
                    self.assertGreater(flow.send_stall_ms, 0)
                    start = time.monotonic()
                    bridge.close()
                    self.assertLess(time.monotonic() - start, .5)
                    self.assertFalse(bridge.thread.is_alive())
                    self.assertFalse(bridge.drained)
                    self.assertGreater(bridge.total, flow.total)
                    closed = bridge.sample()
                    self.assertEqual(closed.total, flow.total)
                    self.assertEqual(closed.recent_bps, 0)
                    self.assertEqual(closed.queued_bytes, len(bridge.pending))
            finally:
                bridge.close()


class MixerConfigTest(unittest.TestCase):
    def test_active_tab_and_legacy_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'config.json'
            for name in ('video', 'audio', 'connection', 'logs'):
                save(Config(active_tab=name), path)
                self.assertEqual(load(path).active_tab, name)
            legacy = {'panel_video': True, 'panel_audio': False, 'panel_connection': True,
                      'panel_logs': False, 'panels': {'audio': True}, 'stamp': True}
            for extra in ({}, {'active_tab': 'invalid'}):
                path.write_text(json.dumps(legacy | extra))
                self.assertEqual(load(path), Config(stamp=True))

    def test_capture_filter_threads_config(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'config.json'
            self.assertEqual(Config().capture_filter_threads, 0)
            for value, expected in [(5, 5), (0, 0), (-1, 0), (99, 16), (True, 0), ('2', 0)]:
                path.write_text(json.dumps({'capture_filter_threads': value}))
                self.assertEqual(load(path).capture_filter_threads, expected)

    def test_audio_thresholds(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'config.json'
            for key, low, high in (('audio_balance_floor_db', -80, -20), ('audio_duck_threshold_db', -60, -6),
                                   ('audio_target_system_db', -40, -6), ('audio_target_mic_db', -40, -6)):
                for value, expected in [(-100, low), (0, high), (-30, -30), (-31.5, -31.5),
                                        (True, getattr(Config, key)), (float('nan'), getattr(Config, key))]:
                    path.write_text(json.dumps({key: value}))
                    actual = getattr(load(path), key)
                    self.assertIs(type(actual), float)
                    self.assertEqual(actual, expected)

    def test_audio_config(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'config.json'
            cfg = Config(audio_sources=['mic', 'pc.monitor'], audio_volumes={'mic': 0, 'pc.monitor': 150},
                         audio_auto_balance=False, active_tab='audio')
            save(cfg, path)
            self.assertEqual(load(path), cfg)
            self.assertNotIn('audio', json.loads(path.read_text()))
            path.write_text('{"audio":"mic"}')
            self.assertEqual(load(path), Config(audio_sources=['mic']))
            path.write_text('{"audio":"mic", "audio_sources":[]}')
            self.assertEqual(load(path), Config())


@unittest.skipUnless(os.getenv('DISPLAY'), 'requires X11')
class GtkTest(unittest.TestCase):
    def test_window(self):
        from x11_rtmp import ui
        with patch.object(ui, 'load', ui.Config), patch.object(ui, 'save'):
            window = ui.Window()
            try:
                window.show_all()
                self.assertEqual(window.server.get_text(), '')
                self.assertEqual(window.server.get_placeholder_text(), 'rtmp://peertube.example.com:1935/live')
                self.assertFalse(window.key.get_visibility())
                self.assertTrue(window.monitors)
                self.assertEqual(window.config(), Config(screen=next(iter(window.monitors)),
                                 active_tab='connection'))
                self.assertFalse(window.mute.get_sensitive())
                window.apply_devices(window.monitors, {'mic': 'Microphone'})
                window.channels['mic'].switch.set_active(True)
                window.brb.clicked()
                self.assertFalse(window.mute.get_sensitive())
                window.brb.clicked()
                self.assertTrue(window.mute.get_sensitive())
            finally:
                window.destroy()
            self.assertFalse(any(w.get_visible() for w in ui.Gtk.Window.list_toplevels()))
