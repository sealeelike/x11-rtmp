import re
import time
from collections import deque
from dataclasses import dataclass, field
from enum import Enum

from .i18n import t
from .proxy_bridge import FlowSample


class Health(Enum):
    IDLE = (0, 'idle', '')
    STARTING = (0, 'starting', '')
    OFFLINE = (0, 'offline', 'bad')
    POOR = (1, 'poor', 'bad')
    FAIR = (2, 'fair', 'warn')
    GOOD = (3, 'good', 'good')
    EXCELLENT = (4, 'excellent', 'good')

    def __init__(self, bars, key, color):
        self.bars, self.key, self.color = bars, key, color

    @property
    def label(self):
        return t(self.key)


def delay_score(ms, clean):
    return 100 if ms < clean else 70 if ms < 500 else 35 if ms < 1000 else 0


def ratio_score(ratio):
    return 100 if ratio >= .95 else 70 if ratio >= .90 else 35 if ratio >= .80 else 0


def grade(flow: FlowSample, encoding_ratio, drops):
    queue = delay_score(flow.send_queue_ms, 200)
    stall = delay_score(flow.send_stall_ms, 300)
    progress = ratio_score(flow.send_ratio) if flow.send_ratio is not None else 100
    encoder = min(ratio_score(encoding_ratio), 0 if drops > 5 else 35 if drops else 100)
    score = .30 * queue + .25 * progress + .25 * stall + .20 * encoder
    if score >= 90:
        return Health.EXCELLENT
    if score >= 75:
        return Health.GOOD
    if score >= 50:
        return Health.FAIR
    return Health.POOR


@dataclass
class Telemetry:
    fps: float = 0
    speed: float = 0
    bitrate: float = 0
    dropped: int = 0
    previous: int = 0
    updated: float = 0
    drops: deque = field(default_factory=deque)
    level: Health = Health.IDLE
    changing_since: float | None = None
    improving: bool = False
    low_since: float | None = None

    def parse(self, line):
        for field, value in re.findall(r'\b(fps|speed|bitrate|drop_frames|drop)=\s*([0-9]+(?:\.[0-9]+)?)', line):
            if field.startswith('drop'):
                self.dropped = max(self.dropped, int(float(value)))
            else:
                setattr(self, field, float(value))
                if field == 'speed':
                    self.updated = time.monotonic()

    def health(self, target, flow: FlowSample, started, now, error=False) -> Health:
        if self.dropped > self.previous:
            self.drops.append((now, self.dropped - self.previous))
            self.previous = self.dropped
        while self.drops and self.drops[0][0] <= now - 3:
            self.drops.popleft()
        if flow.send_ratio is None or flow.send_ratio >= .8:
            self.low_since = None
        elif self.low_since is None:
            self.low_since = now

        if error:
            self.level = Health.OFFLINE
        elif started is None:
            self.level = Health.IDLE
        elif now - started < 3:
            self.level = Health.STARTING
        elif (max(flow.send_stall_ms, flow.send_queue_ms) >= 2000 or
              (self.low_since is not None and now - self.low_since >= 2)):
            self.level = Health.POOR
        elif self.updated and now - self.updated > 5:
            self.level = Health.OFFLINE
        else:
            candidate = grade(flow, min(self.speed, self.fps / target), sum(n for _, n in self.drops))
            if self.level not in (Health.IDLE, Health.STARTING, candidate):
                improving = candidate.bars > self.level.bars
                if self.changing_since is None or improving != self.improving:
                    self.improving, self.changing_since = improving, now
                if now - self.changing_since < (5 if improving else 2):
                    return self.level
            self.level = candidate
        self.changing_since = None
        return self.level
