"""One bounded capture queue per selected input, one 20 ms PCM clock."""
import audioop
import math
import os
import select
import struct
import subprocess
import threading
import time
from array import array
from collections import deque

from .config import Config

TICK = .020
SILENCE = bytes(3840)  # 960 stereo s16le samples at 48 kHz
METER_RANGE_DB = 54
KNEE = int(.85 * 32767)
HEADROOM = 32767 - KNEE


def amplitude(db):
    return 32768 * 10 ** (db / 20)


def volume_gain(percent: float) -> float:
    return 0.0 if percent <= 0 else (min(150.0, percent) / 100.0) ** 3


def meter_level(peak, gain, previous):
    if not gain:
        return 0.
    db = 20 * math.log10(max(1, peak * gain) / 32768)
    return min(1., max(0., 1 + db / METER_RANGE_DB, previous - .04))


def soft_clip(sample):
    excess = abs(sample) - KNEE
    if excess <= 0:
        return math.floor(sample)
    # Unity slope at the knee, approaching full scale without exceeding it.
    magnitude = KNEE + HEADROOM * excess / (HEADROOM + excess)
    return int(math.copysign(magnitude, sample))


def mix_pcm(tracks):
    # Bound every partial sum before using audioop's saturating operations.
    if sum(audioop.max(frame, 2) * gain for frame, gain in tracks) <= KNEE:
        output = SILENCE
        for frame, gain in tracks:
            scaled = frame if gain == 1 else audioop.mul(frame, 2, gain)
            output = scaled if output is SILENCE else audioop.add(output, scaled, 2)
        return output

    samples = [0.] * (len(SILENCE) // 2)
    for frame, gain in tracks:
        for i, value in enumerate(memoryview(frame).cast('h')):
            samples[i] += value * gain
    return array('h', map(soft_clip, samples)).tobytes()


class Channel:
    def __init__(self, name):
        self.name = name
        self.system = name.endswith('.monitor')
        self.frames = deque(maxlen=4)
        self.energy = deque(maxlen=200)
        self.dc = None
        self.dc_candidates = deque(maxlen=4)
        self.effective_percent = 100
        self.offsets = (0, 0)
        self.offset_frame = SILENCE
        self.gain = 1.
        self.raw_level = self.level = 0.
        self.failed = False
        self.proc = None

    def start(self):
        try:
            self.proc = subprocess.Popen(['/usr/bin/parec', '--raw', '--format=s16le', '--rate=48000',
                                          '--channels=2', '--latency-msec=40', '-d', self.name],
                                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError:
            self.failed = True
            return
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()

    def read(self):
        with self.proc.stdout as pipe:
            while len(frame := pipe.read(len(SILENCE))) == len(SILENCE):
                self.frames.append(frame)
        self.proc.wait()
        self.failed = True

    def stop(self):
        if self.proc:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=.4)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
            self.reader.join()

    def remove_dc(self, frame):
        left = audioop.avg(audioop.tomono(frame, 2, 1, 0), 2)
        right = audioop.avg(audioop.tomono(frame, 2, 0, 1), 2)
        candidates = self.dc_candidates

        def agrees(pair):
            return pair is not None and max(abs(left - pair[0]), abs(right - pair[1])) <= 512

        if agrees(self.dc):
            candidates.clear()
            prev_left, prev_right = self.dc
            self.dc = (prev_left + (left - prev_left) * (TICK / .8),
                       prev_right + (right - prev_right) * (TICK / .8))
            estimate = self.dc
        else:
            if candidates and not agrees(candidates[0]):
                candidates.clear()
            candidates.append((left, right))
            # Cancel provisional bias without committing a transient to the EMA.
            # Above half scale require corroboration even for provisional correction.
            if len(candidates) == 1 and max(abs(left), abs(right)) > 16384:
                estimate = self.dc or (0, 0)
            elif len(candidates) == candidates.maxlen:
                estimate = self.dc = tuple(sum(side) / len(candidates) for side in zip(*candidates))
                candidates.clear()
            else:
                estimate = candidates[0]
        offsets = round(estimate[0]), round(estimate[1])
        if max(map(abs, offsets)) < 8:
            return frame
        if offsets != self.offsets:
            # Saturate the inverse of -32768 too, which doesn't fit in s16.
            pair = struct.pack('<hh', min(32767, -offsets[0]), min(32767, -offsets[1]))
            self.offset_frame = pair * (len(SILENCE) // 4)
            self.offsets = offsets
        return audioop.add(frame, self.offset_frame, 2)

    def measure(self):
        frame = self.frames.popleft() if self.frames else SILENCE
        if not self.system:
            if frame == SILENCE:
                self.dc_candidates.clear()
            else:
                frame = self.remove_dc(frame)
        if frame is SILENCE:
            return SILENCE, 0, 0
        rms = audioop.rms(frame, 2)
        peak = audioop.max(frame, 2)
        return frame, rms, peak

    def balance(self, rms, floor, target):
        self.energy.append(rms ** 2 if rms >= floor else 0)
        if rms < floor:
            self.gain += (1. - self.gain) * .015
            return self.gain
        active = len(self.energy) - self.energy.count(0)
        loudness = math.sqrt(sum(self.energy) / active)
        gain = max(.35, min(2.2, target / loudness))
        self.gain += (gain - self.gain) * (.15 if gain < self.gain else .035)
        return self.gain


class AudioMixer:
    def __init__(self, muted=False, *, config: Config | None = None):
        cfg = config or Config()
        self.floor = amplitude(cfg.audio_balance_floor_db)
        self.speech = amplitude(cfg.audio_duck_threshold_db)
        self.system_target = amplitude(cfg.audio_target_system_db)
        self.mic_target = amplitude(cfg.audio_target_mic_db)
        self.channels = {}
        self.volumes = {}
        self.auto_balance = True
        self.duck = 1.
        self.muted = self.was_muted = muted
        self.closed = threading.Event()
        self.thread = None

    def configure(self, sources, volumes, auto_balance):
        # Only the UI changes membership. Publish a new mapping in one step so
        # neither process startup nor teardown blocks the PCM clock.
        old = self.channels
        channels = {}
        for name in sources:
            if name in old:
                channels[name] = old[name]
            else:
                channel = Channel(name)
                channel.start()
                channels[name] = channel
        self.volumes = volumes.copy()
        self.auto_balance = auto_balance
        self.channels = channels
        for name in old.keys() - channels.keys():
            old[name].stop()

    def mix(self, preview=False):
        tracks = []
        speech = 0
        auto = self.auto_balance
        for channel in self.channels.values():
            frame, rms, peak = channel.measure()
            percent = self.volumes.get(channel.name, 100)
            multiplier = 1.
            if auto:
                target = self.system_target if channel.system else self.mic_target
                multiplier = channel.balance(rms, self.floor, target)
                if not channel.system and percent:
                    speech += rms ** 2
            elif channel.energy:
                channel.energy.clear()
                channel.gain = 1.
            tracks.append((channel, frame, peak, percent, multiplier))
        if not auto:
            self.duck = 1.
        elif speech > self.speech ** 2:
            self.duck += (.35 - self.duck) * .55
        else:
            self.duck += (1 - self.duck) * .095
        muted = self.muted
        render = not preview and not (muted and self.was_muted)
        audible = []
        for channel, frame, peak, percent, multiplier in tracks:
            if channel.system:
                multiplier *= self.duck
            channel.effective_percent = round(percent * multiplier ** (1 / 3))
            user_gain = volume_gain(percent)
            gain = user_gain * multiplier
            channel.raw_level = meter_level(peak, user_gain, channel.raw_level)
            channel.level = meter_level(peak, gain, channel.level) if auto else channel.raw_level
            if render and gain and frame is not SILENCE:
                audible.append((frame, gain))
        output = mix_pcm(audible) if audible else SILENCE
        if render and muted != self.was_muted:
            self.was_muted = muted
            # Apply a sample-accurate ramp only on switch edges.
            samples = array('h', output)
            last = len(samples) // 2 - 1
            for i in range(0, len(samples), 2):
                factor = (last - i // 2 if muted else i // 2) / last
                samples[i] = int(samples[i] * factor)
                samples[i + 1] = int(samples[i + 1] * factor)
            return samples.tobytes()
        return output

    def start(self, fd=None):
        self.thread = threading.Thread(target=self.pump, args=(fd,), daemon=True)
        self.thread.start()

    def pump(self, fd):
        deadline = time.monotonic()
        if fd is not None:
            writable = select.poll()
            writable.register(fd, select.POLLOUT)
        try:
            while not self.closed.is_set():
                if fd is None:
                    self.mix(preview=True)
                else:
                    # A frame fits Linux PIPE_BUF. Wait interruptibly if FFmpeg stalls.
                    if not writable.poll(100):
                        continue
                    os.write(fd, self.mix())
                now = time.monotonic()
                deadline = max(deadline + TICK, now)
                self.closed.wait(deadline - now)
        except BrokenPipeError:
            pass
        finally:
            if fd is not None:
                os.close(fd)

    def stop(self):
        self.closed.set()
        if self.thread:
            self.thread.join()
        for channel in self.channels.values():
            channel.stop()
        self.channels.clear()
