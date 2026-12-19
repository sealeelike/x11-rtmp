import json
import os
import re
import subprocess
from collections import Counter
from dataclasses import dataclass

from .i18n import t


@dataclass(frozen=True)
class Screen:
    width: int
    height: int
    x: int = 0
    y: int = 0
    xid: int = 0
    title: str = ''
    app: str = ''

    def output(self, size):
        if 'x' in size:
            return tuple(map(int, size.split('x')))
        return self.width & ~1, self.height & ~1

    def label(self, name):
        size = f'{self.width}×{self.height}'
        if self.xid:
            return t('window', self.title, self.app, size)
        hint = t('builtin') if name.startswith(('eDP', 'LVDS')) else ''
        return t('display', t('desktop') if name == '*' else name, hint, size)

    def inputs(self, fps):
        display = os.environ.get('DISPLAY', ':0')
        args = ['-f', 'x11grab', '-framerate', str(fps), '-video_size', f'{self.width}x{self.height}']
        if self.xid:
            return args + ['-window_id', str(self.xid), '-i', display]
        return args + ['-i', f'{display}+{self.x},{self.y}']


def query(*args):
    try:
        return subprocess.check_output(args, text=True, errors='replace', timeout=2,
                                       stderr=subprocess.DEVNULL).splitlines()
    except (OSError, subprocess.SubprocessError):
        return []


def screens():
    result = {}
    desktop = None
    for line in query('/usr/bin/xrandr', '--current'):
        size = re.search(r'current (\d+) x (\d+)', line)
        monitor = re.match(r'(\S+) connected (?:primary )?(\d+)x(\d+)\+(\d+)\+(\d+)', line)
        if size:
            desktop = Screen(*map(int, size.groups()))
        elif monitor:
            result[monitor[1]] = Screen(*map(int, monitor.groups()[1:]))
    if desktop and len(result) > 1:
        return {'*': desktop, **result}
    return result


def windows():
    result = {}
    for line in query('/usr/bin/wmctrl', '-lpGx'):
        fields = line.split(None, 9)
        if len(fields) != 10:
            continue
        xid, _, pid, _, _, w, h, app, _, title = fields
        if not re.fullmatch('0x[0-9a-fA-F]+', xid) or not w.isdigit() or not h.isdigit():
            continue
        if pid == str(os.getpid()) or app.lower() == 'x11-rtmp.x11-rtmp' or min(int(w), int(h)) < 2:
            continue
        props = ' '.join(query('/usr/bin/xprop', '-id', xid, '_NET_WM_WINDOW_TYPE', '_NET_WM_STATE', 'WM_STATE'))
        if any(flag in props for flag in ('_TYPE_DOCK', '_TYPE_DESKTOP', '_STATE_HIDDEN', 'Iconic', 'Withdrawn')):
            continue
        if 'Normal' not in props:
            continue
        result[xid] = Screen(int(w), int(h), xid=int(xid, 16), title=title, app=app.split('.')[-1])
    return result


def pulse_list(kind):
    try:
        return json.loads('\n'.join(query('/usr/bin/pactl', '-f', 'json', 'list', kind)))
    except ValueError:
        return []


def sources():
    descriptions = {s['name']: s.get('description') for s in pulse_list('sources')}
    counts = Counter(descriptions.values())
    result = {}
    for name, description in descriptions.items():
        label = description or name
        if description and counts[description] > 1:
            label += f' ({name})'
        result[name] = label
    return result
