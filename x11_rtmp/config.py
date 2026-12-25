import json
import math
import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from .i18n import LANGUAGES, TRANSLATIONS, t

ROOT = Path(__file__).resolve().parents[1]
CONFIG = Path.home() / '.config/x11-rtmp/config.json'
LEGACY_CONFIG = Path.home() / '.config/peertube-live/config.json'
# Preserve the original on-disk ID, independent of the displayed language.
SIZES = (TRANSLATIONS['zh']['native'], '1920x1080', '1280x720', '854x480')
FPS = (24, 30, 60)
ENCODERS = ('auto', 'vaapi', 'x264')
PROXIES = ('socks5', 'http', 'direct')
DEFAULT_TAB_HEIGHTS = {'video': 0, 'audio': 0, 'connection': 0, 'logs': 580}


def valid_dimension(value):
    return type(value) is int and 100 <= value <= 32767


@dataclass
class Config:
    server: str = ''
    key: str = field(default='', repr=False)
    proxy: str = 'socks5'
    socks5_host: str = '127.0.0.1'
    socks5_port: int = 7891
    http_host: str = '127.0.0.1'
    http_port: int = 7892
    screen: str = '*'
    audio_sources: list[str] = field(default_factory=list)
    audio_volumes: dict[str, int] = field(default_factory=dict)
    active_tab: str = 'video'
    window_width: int = 530
    tab_heights: dict[str, int] = field(default_factory=DEFAULT_TAB_HEIGHTS.copy)
    audio_auto_balance: bool = True
    audio_balance_floor_db: float = -45.0
    audio_duck_threshold_db: float = -32.0
    audio_target_system_db: float = -21.0
    audio_target_mic_db: float = -16.0
    size: str = SIZES[0]
    fps: int = 30
    capture_filter_threads: int = 0
    bitrate: int = 2500
    encoder: str = 'auto'
    brb_image: str = 'assets/brb-default.png'
    camera_device: str = '/dev/video0'
    auto_mute: bool = True
    stamp: bool = False
    mute: bool = False
    camera: bool = False
    auto_scroll: bool = True
    camera_size: int = 320
    camera_x: int = -1
    camera_y: int = -1
    camera_mirror: bool = False
    capture_border: bool = True
    camera_border: bool = True
    camera_ontop: bool = True
    language: str = 'auto'

    def proxy_endpoint(self) -> tuple[str, int] | None:
        if self.proxy == 'socks5':
            return self.socks5_host, self.socks5_port
        if self.proxy == 'http':
            return self.http_host, self.http_port
        return None

    def target(self):
        try:
            url = urlsplit(self.server.rstrip('/'))
            if (url.scheme not in ('rtmp', 'rtmps') or not url.hostname or url.username is not None
                    or not url.path or url.query or url.fragment or url.port == 0
                    or any(ord(c) <= 32 for c in self.server)):
                raise ValueError
            return url.hostname, url.port or (443 if url.scheme == 'rtmps' else 1935), url.path
        except ValueError:
            raise ValueError(t('invalid_url')) from None

    def validate(self):
        self.target()
        if not self.key or any(ord(c) <= 32 for c in self.key):
            raise ValueError(t('invalid_key'))
        endpoint = self.proxy_endpoint()
        if self.proxy not in PROXIES or (endpoint and
                (not endpoint[0] or not 1 <= endpoint[1] <= 65535)):
            raise ValueError(t('invalid_proxy'))
        if (self.size not in SIZES or self.fps not in FPS or self.encoder not in ENCODERS
                or not 1500 <= self.bitrate <= 6000):
            raise ValueError(t('invalid_video'))


def load(path=None):
    if path is None:
        path = CONFIG if CONFIG.exists() else LEGACY_CONFIG
    try:
        raw = json.loads(path.read_text())
        defaults = asdict(Config())
        mode = raw.get('proxy', Config.proxy)
        if mode in ('socks5', 'http') and not any(
                k in raw for k in ('socks5_host', 'socks5_port', 'http_host', 'http_port')):
            for key in ('host', 'port'):
                if key in raw:
                    raw[f'{mode}_{key}'] = raw[key]
        if 'audio_sources' not in raw and isinstance(raw.get('audio'), str):
            raw['audio_sources'] = [raw['audio']]
        cfg = Config(**{k: v for k, v in raw.items() if k in defaults
                        and type(v) is type(defaults[k])})
        cfg.audio_sources = list(dict.fromkeys(s for s in cfg.audio_sources if isinstance(s, str) and s and '\0' not in s))
        cfg.audio_volumes = {s: max(0, min(150, v)) for s, v in cfg.audio_volumes.items() if type(v) is int}
        for key, low, high in (('audio_balance_floor_db', -80, -20), ('audio_duck_threshold_db', -60, -6),
                               ('audio_target_system_db', -40, -6), ('audio_target_mic_db', -40, -6)):
            value = raw.get(key)
            if type(value) not in (int, float) or (type(value) is float and not math.isfinite(value)):
                value = defaults[key]
            setattr(cfg, key, float(max(low, min(high, value))))
        if cfg.language not in LANGUAGES:
            cfg.language = Config.language
        if cfg.active_tab not in DEFAULT_TAB_HEIGHTS:
            cfg.active_tab = Config.active_tab
        legacy_sizes = raw.get('tab_sizes')
        heights = DEFAULT_TAB_HEIGHTS.copy()
        if isinstance(legacy_sizes, dict):
            for tab in heights:
                size = legacy_sizes.get(tab)
                if isinstance(size, list) and len(size) == 2 and all(map(valid_dimension, size)):
                    heights[tab] = size[1]
                    if tab == cfg.active_tab and not valid_dimension(raw.get('window_width')):
                        cfg.window_width = size[0]
        if not valid_dimension(cfg.window_width):
            cfg.window_width = Config.window_width
        if isinstance(raw.get('tab_heights'), dict):
            heights.update({tab: h for tab, h in cfg.tab_heights.items() if tab in heights and valid_dimension(h)})
        cfg.tab_heights = heights
        cfg.capture_filter_threads = max(0, min(16, cfg.capture_filter_threads))
        cfg.camera_size = max(120, min(900, cfg.camera_size))
        cfg.camera_x = max(-1, min(65535, cfg.camera_x))
        cfg.camera_y = max(-1, min(65535, cfg.camera_y))
        return cfg
    except (OSError, ValueError, AttributeError):
        return Config()


def save(config, path=None):
    if path is None:
        path = CONFIG
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.chmod(0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode='w') as f:
        try:
            os.fchmod(f.fileno(), 0o600)
            json.dump(asdict(config), f, ensure_ascii=False, indent=2)
            f.flush()
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)
