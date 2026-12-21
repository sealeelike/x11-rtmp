import audioop
import io
import json
import math
import os
import struct
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from x11_rtmp.audio_mixer import AudioMixer, Channel, SILENCE, volume_gain
from x11_rtmp.capture import ffmpeg_env
from x11_rtmp.config import Config, ROOT
from x11_rtmp.devices import sources
from x11_rtmp.streamer import audio_input, command, select_encoder


def frame(value):
    # 500 Hz zero-mean square wave with the requested RMS and starting polarity.
    return (struct.pack('<h', value) * 96 + struct.pack('<h', -value) * 96) * 10


def bias(left, right):
    return struct.pack('<hh', left, right) * (len(SILENCE) // 4)


class MixerTest(unittest.TestCase):
    def setUp(self):
        self.mixer = AudioMixer()
        self.addCleanup(self.mixer.stop)

    def feed(self, mic, system=None, count=1):
        for _ in range(count):
            for name, value in [('mic', mic), ('pc.monitor', system)]:
                if value is not None:
                    if name not in self.mixer.channels:
                        self.mixer.channels[name] = Channel(name)
                    self.mixer.channels[name].frames.append(frame(value))
            output = self.mixer.mix()
        return output

    @patch('x11_rtmp.audio_mixer.subprocess.Popen')
    def test_no_sources_no_process(self, spawn):
        self.mixer.configure([], {}, True)
        read, write = os.pipe()
        self.addCleanup(os.close, read)
        self.mixer.start(write)
        for _ in range(3):
            self.assertEqual(os.read(read, 3840), bytes(3840))
        spawn.assert_not_called()

    def test_dc_passthrough(self):
        for name, pcm in [('mic', frame(5000)), ('mic', audioop.add(frame(20), bias(-7, 7), 2)),
                          ('pc.monitor', bias(611, 639))]:
            with self.subTest(name=name):
                channel = Channel(name)
                for _ in range(3):
                    channel.frames.append(pcm)
                    output, rms, peak = channel.measure()
                    self.assertIs(output, pcm)
                    self.assertEqual(rms, audioop.rms(pcm, 2))
                    self.assertEqual(peak, audioop.max(pcm, 2))

    def test_dc_silence_and_speech(self):
        # Two biased mics together would exceed the ducking threshold.
        for offsets in [(625, 625), (611, 639), (600, -600)]:
            with self.subTest(offsets=offsets):
                dc = bias(*offsets)
                mic, other = Channel('mic'), Channel('other')
                self.mixer.channels = {'mic': mic, 'other': other}
                self.mixer.duck = 1.
                for pcm in (SILENCE, dc, dc):
                    mic.frames.append(pcm)
                    other.frames.append(pcm)
                    self.assertEqual(self.mixer.mix(), SILENCE)
                    self.assertEqual(mic.level, 0.)
                    self.assertEqual(mic.energy[-1], 0)
                    self.assertEqual(mic.gain, 1.)
                    self.assertEqual(self.mixer.duck, 1.)
                self.assertEqual(mic.measure(), (SILENCE, 0, 0))  # queue underrun
                for amplitude in (20, 4000):
                    clean = frame(amplitude)
                    pcm = audioop.add(clean, dc, 2)
                    mic.frames.append(pcm)
                    self.assertEqual(mic.measure(), (clean, amplitude, amplitude))
                    mic.frames.append(pcm)
                    self.assertEqual(self.mixer.mix(), audioop.mul(clean, 2, mic.gain))
                self.assertEqual(mic.energy[-1], 4000 ** 2)
                self.assertGreater(mic.level, 0.)
                self.assertLess(self.mixer.duck, 1.)

    def test_dc_locks_and_relocks_without_ducking(self):
        mic = self.mixer.channels['mic'] = Channel('mic')
        for offsets in ((626, 626), (8191, 8191), (-16384, 12500)):
            previous = mic.dc
            for i in range(4):
                mic.frames.append(bias(*offsets))
                self.assertEqual(self.mixer.mix(), SILENCE)
                self.assertEqual(self.mixer.duck, 1.)
                self.assertEqual(mic.dc, previous if i < 3 else offsets)
            mic.frames.append(bias(-9000, 10000))
            mic.measure()
            self.assertEqual(mic.dc, offsets)
            mic.frames.append(audioop.add(frame(3000), bias(*offsets), 2))
            self.assertEqual(mic.measure(), (frame(3000), 3000, 3000))

    def test_dc_tracks_drift_not_transients(self):
        mic = Channel('mic')
        transient = bias(20000, -10000)
        mic.frames.append(transient)
        self.assertIs(mic.measure()[0], transient)
        mic.frames.append(bias(600, -600))
        self.assertEqual(mic.measure(), (SILENCE, 0, 0))
        mic.frames.append(transient)
        mic.measure()
        mic.frames.append(bias(600, -600))
        self.assertLess(mic.measure()[1], 8)
        mic.frames.append(bias(700, -500))
        self.assertGreater(mic.measure()[1], 90)
        for _ in range(250):
            mic.frames.append(bias(700, -500))
            _, rms, _ = mic.measure()
        self.assertEqual(rms, 0)

    def test_dc_subtraction_saturates(self):
        mic = Channel('mic')
        dc = bias(600, -600)
        mic.frames.append(dc)
        mic.measure()
        mic.frames.append(struct.pack('<hh', -32760, 32760) + dc[4:])
        output, _, peak = mic.measure()
        self.assertEqual(peak, 32768)
        self.assertEqual(output[:4], struct.pack('<hh', -32768, 32767))

    def test_cubic_volume_gain(self):
        self.assertEqual(volume_gain(-1), 0)
        self.assertEqual(volume_gain(0), 0)
        self.assertEqual(volume_gain(50), .125)
        self.assertEqual(volume_gain(100), 1.)
        self.assertAlmostEqual(volume_gain(150), 3.375)
        self.assertEqual(volume_gain(200), 3.375)
        self.mixer.auto_balance = False
        full = audioop.rms(self.feed(5500), 2)
        self.mixer.volumes['mic'] = 150
        boosted = audioop.rms(self.feed(5500), 2)
        boost_db = 20 * math.log10(boosted / full)
        self.assertGreater(boost_db, 8)
        self.assertAlmostEqual(boost_db, 10.56, delta=.01)

    def test_soft_clip_after_summing(self):
        self.mixer.auto_balance = False
        for sign in (-1, 1):
            for volume, double in ((150, False), (100, True)):
                self.mixer.volumes['mic'] = volume
                previous = 0
                for value in (16000, 20000, 25000, 32767):
                    output = self.feed(sign * value, sign * value if double else 0)
                    sample = audioop.getsample(output, 2, 0)
                    self.assertEqual(output, frame(sample))
                    self.assertLess(abs(sample), 32767)
                    self.assertGreater(sign * sample, previous)
                    self.assertLess(sign * sample, value * (2 if double else 3.375))
                    previous = sign * sample
        # Opposing signals cancel before limiting, even if one alone would clip.
        self.mixer.volumes['mic'] = 150
        self.assertEqual(self.feed(12000, -30000), frame(10500))

    def test_manual_and_level(self):
        self.mixer.auto_balance = False
        self.mixer.volumes = {'mic': 50, 'pc.monitor': 150}
        self.assertEqual(self.feed(4000, 2000), frame(7250))
        channel = self.mixer.channels['mic']
        self.assertAlmostEqual(channel.level, .327, places=3)
        self.feed(0, 0)
        self.assertAlmostEqual(channel.level, .287, places=3)
        self.feed(0, 0, 30)
        self.assertEqual(channel.level, 0)

    def test_post_fader_level_preview_and_live(self):
        self.mixer.auto_balance = False
        channel = self.mixer.channels['mic'] = Channel('mic')
        for preview in (True, False):
            with self.subTest(preview=preview):
                levels = []
                for volume in (50, 100, 150, 0):
                    self.mixer.volumes['mic'] = volume
                    channel.frames.append(frame(5500))
                    if preview:
                        with patch.object(self.mixer.closed, 'is_set', side_effect=[False, True]):
                            self.mixer.pump(None)
                    else:
                        self.mixer.mix()
                    self.assertEqual(channel.raw_level, channel.level)
                    levels.append(channel.level)
                half, full, boosted, muted = levels
                self.assertLess(half, full)
                self.assertLess(full, .72)
                self.assertGreater(boosted, .90)
                self.assertGreater(boosted - full, .19)
                self.assertEqual(muted, 0.)

    def test_meter_uses_balance_and_duck_gain(self):
        self.mixer.volumes['pc.monitor'] = 150
        self.feed(6000, 8000)
        channel = self.mixer.channels['pc.monitor']
        self.assertEqual(channel.energy[-1], 8000 ** 2)
        self.assertLess(channel.gain, 1.)
        self.assertLess(self.mixer.duck, 1.)
        self.assertAlmostEqual(channel.raw_level, 1 + 20 * math.log10(8000 * 3.375 / 32768) / 54)
        self.assertLess(channel.level, channel.raw_level)
        rms = 8000 * 3.375 * channel.gain * self.mixer.duck
        self.assertAlmostEqual(channel.level, 1 + 20 * math.log10(rms / 32768) / 54)

    def test_transient_meter_uses_peak_but_balance_and_duck_use_rms(self):
        mic = self.mixer.channels['mic'] = Channel('mic')
        # A bipolar stereo impulse peaks above the speech threshold, but its RMS is below it.
        peak = 16000
        pulse = struct.pack('<hhhh', peak, peak, -peak, -peak) + SILENCE[8:]
        mic.frames.append(audioop.add(pulse, bias(600, -600), 2))
        self.mixer.mix()
        self.assertEqual(mic.energy[-1], audioop.rms(pulse, 2) ** 2)
        self.assertGreater(mic.gain, 1.)
        self.assertEqual(self.mixer.duck, 1.)
        self.assertAlmostEqual(mic.raw_level, 1 + 20 * math.log10(peak / 32768) / 54)
        self.assertAlmostEqual(mic.level, 1 + 20 * math.log10(peak * mic.gain / 32768) / 54)

    def test_meter_boost_and_decay(self):
        self.mixer.volumes['mic'] = 80
        self.feed(1000, count=100)
        mic = self.mixer.channels['mic']
        raw, final = mic.raw_level, mic.level
        self.assertAlmostEqual(raw, 1 + 20 * math.log10(512 / 32768) / 54)
        self.assertGreater(final, raw)
        self.assertAlmostEqual(final - raw, 20 * math.log10(mic.gain) / 54)
        self.feed(0)
        self.assertAlmostEqual(mic.raw_level, raw - .04)
        self.assertAlmostEqual(mic.level, final - .04)
        self.mixer.auto_balance = False
        self.feed(0)
        self.assertEqual(mic.raw_level, mic.level)

    def test_effective_percent(self):
        self.feed(1000, 2920, 200)
        mic, system = self.mixer.channels.values()
        self.assertEqual((mic.effective_percent, system.effective_percent), (130, 70))
        self.mixer.volumes['mic'] = 0
        self.feed(1000, 2920)
        self.assertEqual(mic.effective_percent, 0)
        self.mixer.auto_balance = False
        self.mixer.volumes['mic'] = 83
        self.feed(1000, 2920)
        self.assertEqual((mic.effective_percent, system.effective_percent), (83, 100))

    def test_configured_balance_thresholds(self):
        cfg = Config(audio_balance_floor_db=-30, audio_duck_threshold_db=-12,
                     audio_target_system_db=-10, audio_target_mic_db=-30)
        self.mixer = AudioMixer(config=cfg)
        self.addCleanup(self.mixer.stop)
        self.feed(1000, 1000)
        mic, system = self.mixer.channels.values()
        self.assertEqual((mic.energy[-1], system.energy[-1]), (0, 0))
        self.feed(4000, 4000, 200)
        self.assertEqual(self.mixer.duck, 1.)
        self.assertAlmostEqual(mic.gain, .35, places=2)
        self.assertAlmostEqual(system.gain, 2.2, places=2)
        self.feed(9000, 4000)
        self.assertLess(self.mixer.duck, 1.)

    def test_balance_releases_smoothly_below_floor(self):
        mic = Channel('mic')
        for gain in (.4, 2.2):
            mic.gain = gain
            above = mic.balance(201, 200, 201 * gain)
            below = mic.balance(199, 200, 201 * gain)
            self.assertEqual(below, mic.gain)
            self.assertLess(abs(below - 1), abs(above - 1))
            self.assertAlmostEqual(below, above, delta=.02)
            self.assertAlmostEqual(mic.balance(201, 200, 201 * gain), below, delta=.02)

    def test_windowed_balance_and_floor(self):
        self.assertEqual(self.feed(100, count=250), frame(100))
        self.assertGreater(audioop.rms(self.feed(900, count=220), 2), 1900)
        self.assertAlmostEqual(audioop.rms(self.feed(100), 2), 218, delta=2)
        self.mixer.volumes['mic'] = 50
        self.assertAlmostEqual(audioop.rms(self.feed(900), 2), 247, delta=3)
        self.mixer.volumes['mic'] = 100
        self.feed(22000, count=210)
        self.assertLess(audioop.rms(self.feed(900), 2), 900)
        self.assertGreater(audioop.rms(self.feed(900, count=420), 2), 940)
        self.assertEqual(len(self.mixer.channels['mic'].energy), 200)

    def test_voice_ducking(self):
        quiet = audioop.rms(self.feed(0, 2920, 60), 2)
        # Mic is near target gain, so subtract its contribution from the mono sum.
        speaking = audioop.rms(self.feed(5193, 2920, 5), 2) - 5193
        self.assertAlmostEqual(speaking / quiet, .35, delta=.04)
        self.assertLess(audioop.rms(self.feed(0, 2920), 2), quiet * .5)
        self.assertGreater(audioop.rms(self.feed(0, 2920, 30), 2), quiet * .95)
        self.mixer.volumes['mic'] = 0
        self.assertGreater(audioop.rms(self.feed(5193, 2920, 10), 2), quiet * .95)

    def test_mute_ramps(self):
        self.mixer.auto_balance = False
        self.mixer.muted = True
        fade = self.feed(10000)
        self.assertEqual((fade[:4], fade[-4:]), (frame(10000)[:4], bytes(4)))
        self.assertEqual(self.feed(10000), SILENCE)
        self.mixer.muted = False
        rising = self.feed(10000)
        self.assertEqual((rising[:4], rising[-4:]), (bytes(4), frame(10000)[-4:]))
        self.assertEqual(self.feed(10000), frame(10000))

    @patch('x11_rtmp.audio_mixer.subprocess.Popen')
    def test_exit_and_channel_cleanup(self, spawn):
        first, second = Mock(stdout=io.BytesIO(SILENCE * 10)), Mock(stdout=io.BytesIO())
        spawn.side_effect = [first, second]
        self.mixer.configure(['mic'], {}, False)
        mic = self.mixer.channels['mic']
        mic.reader.join(1)
        self.assertTrue(mic.failed)
        self.assertEqual(len(mic.frames), 4)
        self.mixer.configure(['mic', 'pc.monitor'], {}, True)
        self.assertIs(self.mixer.channels['mic'], mic)
        self.mixer.configure(['pc.monitor'], {}, True)
        first.terminate.assert_called_once()
        second.terminate.assert_not_called()
        self.mixer.stop()
        second.terminate.assert_called_once()
        second.wait.assert_called()
        self.assertEqual(spawn.call_count, 2)


@unittest.skipUnless(os.getenv('X11_RTMP_TEST_MONITOR'), 'opt-in: real system monitor and VAAPI')
class MixerLiveTest(unittest.TestCase):
    def test_vaapi_audio_pipe(self):
        name = os.environ['X11_RTMP_TEST_MONITOR']
        self.assertTrue(name.endswith('.monitor') and name in sources())
        dims = (320, 240)
        self.assertEqual(select_encoder(Config(), dims), 'vaapi')
        cfg = Config(encoder='vaapi')
        mixer = AudioMixer()
        with tempfile.TemporaryDirectory(dir=ROOT) as directory:
            path = Path(directory) / 'test.flv'
            read, write = os.pipe()
            audio = audio_input(read)
            video = '-re -f lavfi -i color=black:s=320x240:r=30,format=nv12'.split()
            args = command(cfg, dims, video + audio, ['-t', '3', str(path)])
            proc = subprocess.Popen(args, cwd=directory, pass_fds=(read,), stdout=subprocess.DEVNULL,
                                    env=ffmpeg_env())
            os.close(read)
            mixer.start(write)
            children = [proc]
            try:
                for enabled, volume, auto, mute in [(False, 100, True, False), (True, 100, True, False),
                                                    (True, 60, False, True), (True, 80, True, False),
                                                    (False, 80, True, False), (True, 80, True, False)]:
                    mixer.configure([name] if enabled else [], {name: volume}, auto)
                    mixer.muted = mute
                    time.sleep(.35)
                    self.assertIsNone(proc.poll())
                    if enabled:
                        child = mixer.channels[name].proc
                        self.assertIsNone(child.poll())
                        if child not in children:
                            children.append(child)
                self.assertEqual(proc.wait(timeout=6), 0)
            finally:
                mixer.stop()
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
            self.assertEqual(len(children), 3)
            for child in children:
                with self.assertRaises(ChildProcessError):
                    os.waitpid(child.pid, os.WNOHANG)
            probe = json.loads(subprocess.check_output(['/usr/bin/ffprobe', '-v', 'error', '-of', 'json',
                                                         '-show_streams', '-count_frames', str(path)]))
            video, audio = probe['streams']
            self.assertEqual((video['codec_name'], audio['codec_name'], audio['sample_rate'], audio['channels']),
                             ('h264', 'aac', '48000', 2))
            self.assertGreaterEqual(int(video['nb_read_frames']), 89)
            self.assertGreaterEqual(int(audio['nb_read_frames']), 140)
