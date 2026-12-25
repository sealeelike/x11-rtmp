import os
import queue
import subprocess
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit

from .audio_mixer import AudioMixer
from .brb import image_path
from .capture import Capture, enlarge_pipe, ffmpeg_env
from .config import CONFIG
from .i18n import t
from .proxy_bridge import Bridge
from .telemetry import Telemetry
from .zmq_control import Control


VAAPI = Path('/dev/dri/renderD128')
RESUME_FAILED = object()
SWITCH_FAILED = object()


def video_flags(config, encoder):
    codec = (['-c:v', 'h264_vaapi', '-rc_mode', 'CBR'] if encoder == 'vaapi' else
             ['-c:v', 'libx264', '-preset', 'veryfast', '-tune', 'zerolatency', '-sc_threshold', '0'])
    return [*codec, '-g', str(config.fps * 2), '-bf', '0', '-r', str(config.fps),
            '-b:v', f'{config.bitrate}k', '-maxrate', f'{config.bitrate}k',
            '-bufsize', f'{config.bitrate * 2}k']


def select_encoder(config, dimensions, events=None):
    if config.encoder != 'auto':
        return config.encoder
    if VAAPI.exists():
        width, height = dimensions
        try:
            subprocess.run(['/usr/bin/ffmpeg', '-nostdin', '-v', 'error', '-vaapi_device', str(VAAPI),
                            '-f', 'lavfi', '-i', f'color=s={width}x{height}:r={config.fps}',
                            '-frames:v', '3', '-vf', 'format=nv12,hwupload', *video_flags(config, 'vaapi'),
                            '-f', 'null', '-'], check=True, timeout=3, stderr=subprocess.DEVNULL, env=ffmpeg_env())
            return 'vaapi'
        except subprocess.TimeoutExpired:
            reason = 'VAAPI encoder test timed out'
        except (OSError, subprocess.SubprocessError):
            reason = f'VAAPI encoder test failed ({width}×{height}@{config.fps}fps)'
    else:
        reason = f'VAAPI device not found: {VAAPI}'
    if events is not None:
        events.put(('WARN', f'{reason}. Falling back to CPU (libx264).'))
    return 'x264'


def pixel_format(encoder):
    return 'nv12' if encoder == 'vaapi' else 'yuv420p'


def audio_input(fd):
    return ['-thread_queue_size', '256', '-probesize', '32', '-f', 's16le', '-ar', '48000',
            '-ac', '2', '-i', f'pipe:{fd}']


def inputs(config, dimensions, audio_fd, encoder=None):
    width, height = dimensions
    return ['-f', 'rawvideo', '-pix_fmt', pixel_format(encoder or config.encoder), '-s', f'{width}x{height}',
            '-r', str(config.fps), '-i', 'pipe:0', *audio_input(audio_fd)]


def command(config, dimensions, inputs, output, brb=False, stamp=False, encoder=None):
    encoder = encoder or select_encoder(config, dimensions)
    device = ['-vaapi_device', str(VAAPI)] if encoder == 'vaapi' else []
    upload = ',format=nv12,hwupload' if device else ',format=yuv420p'
    width, height = dimensions
    graph = (
        f'[2:v]scale={width}:{height}:force_original_aspect_ratio=decrease,'
        f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=#111318,format=yuv420p,setsar=1[card];'
        '[0:v]setsar=1,'
        r"zmq=b='ipc\://control'[base];"
        f'[base][card]overlay@brb=enable={int(brb)}:repeatlast=1,'
        'drawtext@stamp=fontfile=/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf:'
        'text=%{localtime}:x=w-tw-20:y=20:box=1:boxcolor=black@0.55:boxborderw=7:'
        f'fontcolor=white:fontsize={max(12, height // 32)}:enable={int(stamp)}{upload}[v]'
    )
    return ['/usr/bin/ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'warning',
            '-nostats', '-progress', 'pipe:1', *device, *inputs,
            '-f', 'image2', '-pattern_type', 'none', '-i', str(image_path(config.brb_image)),
            '-filter_complex', graph, '-map', '[v]', '-map', '1:a',
            *video_flags(config, encoder), '-c:a', 'aac', '-ar', '48000',
            '-ac', '2', '-b:a', '128k', '-f', 'flv', '-flvflags', 'no_duration_filesize', *output]


class Stream:
    def __init__(self, config, screen, **initial):
        config.validate()
        host, port, path = config.target()
        self.config = config
        self.dimensions = screen.output(config.size)
        self.stats = Telemetry()
        self.events = queue.SimpleQueue()
        self.encoder = select_encoder(config, self.dimensions, self.events)
        self.capture = Capture(self.dimensions, config.fps, self.events, pixel_format(self.encoder),
                               filter_threads=config.capture_filter_threads)
        self.requests = queue.SimpleQueue()
        self.closed = threading.Event()
        self.force = threading.Event()
        self.stop_lock = threading.Lock()
        self.stop_thread = None
        CONFIG.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.work = tempfile.TemporaryDirectory(dir=CONFIG.parent)
        self.control = Control(self.work.name)
        self.bridge = self.proc = None
        self.mixer = AudioMixer(initial.pop('mute', config.mute), config=config)
        self.threads = []
        try:
            server = urlsplit(config.server.rstrip('/'))
            self.bridge = Bridge((host, port), config.proxy, config.proxy_endpoint(),
                                 target_bps=config.bitrate * 1000, tls=server.scheme == 'rtmps',
                                 events=self.events)
            # Only the transport is loopback; RTMP connect names the real server.
            output = ['-rtmp_tcurl', server.geturl(), '-rtmp_app', path[1:],
                      f'rtmp://127.0.0.1:{self.bridge.port}{path}/{config.key}']
            if initial.get('brb'):
                self.capture.suspend()
            self.capture.switch(screen)
            audio_r, audio_w = os.pipe()
            try:
                args = command(config, self.dimensions, inputs(config, self.dimensions, audio_r, self.encoder),
                               output, encoder=self.encoder, **initial)
                self.proc = subprocess.Popen(args, cwd=self.work.name, stdin=subprocess.PIPE,
                                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                             pass_fds=(audio_r,), env=ffmpeg_env())
            except Exception:
                os.close(audio_w)
                raise
            finally:
                os.close(audio_r)
            self.mixer.start(audio_w)
            self.mixer.configure(config.audio_sources, config.audio_volumes, config.audio_auto_balance)
            enlarge_pipe(self.proc.stdin)
            for fn, args in [(self.read, (self.proc.stdout,)), (self.read, (self.proc.stderr,)),
                             (self.capture.pump, (self.proc.stdin,)), (self.controls, ())]:
                thread = threading.Thread(target=fn, args=args, daemon=True)
                thread.start()
                self.threads.append(thread)
        except Exception:
            self.close()
            raise

    def read(self, pipe):
        with pipe:
            for raw in pipe:
                line = raw.decode(errors='replace')
                self.stats.parse(line)
                # Never forward raw FFmpeg output: even errors can contain the publish URL.
                if 'Connection refused' in line or 'Broken pipe' in line:
                    self.events.put(t('connection_error'))
                elif 'Cannot open display' in line:
                    self.events.put(t('x11_error'))

    def switch_source(self, screen, label=None):
        self.capture.cancel_resume()
        self.requests.put(([('source', (screen, label))], None))

    def submit(self, batch):
        # Invalidate even a queued resume, not just one already waiting for pixels.
        if ('brb', True) in batch:
            self.capture.cancel_resume()
        self.requests.put((batch, self.capture.resume_token))

    def controls(self):
        while not self.closed.is_set():
            request = self.requests.get()
            if request is None:
                return
            batch, token = request
            try:
                for name, value in batch:
                    if name == 'source':
                        try:
                            self.capture.switch(*value)
                        except OSError:
                            self.events.put(SWITCH_FAILED)
                        break  # Source changes have their own reader events, not control ACKs.
                    if name == 'mute':
                        self.mixer.muted = value
                        continue
                    if name == 'brb' and not value and not self.capture.resume(token):
                        self.events.put(RESUME_FAILED)
                        break  # Keep the overlay and any forced mute in place.
                    self.control.change(name, value)
                    if name == 'brb' and value:
                        self.capture.suspend()
                else:
                    self.events.put(True)
            except OSError:
                self.events.put(False)

    def stop_async(self):
        # A single owner reaps all children, including when close races a drain.
        with self.stop_lock:
            if self.stop_thread is None:
                self.closed.set()
                self.requests.put(None)
                self.capture.cancel_resume()
                self.stop_thread = threading.Thread(target=self._stop, daemon=False)
                self.stop_thread.start()
            return self.stop_thread

    def close_async(self):
        self.force.set()
        return self.stop_async()

    def close(self):
        self.close_async().join()

    def _stop(self):
        self.capture.close()
        self.mixer.stop()
        # Let pipe EOF flush the encoder, then wait for the bridge to drain.
        while not self.force.is_set():
            if self.proc.poll() is not None and (self.proc.returncode or self.bridge.done.is_set()):
                break
            self.force.wait(.05)
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=.4)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        if self.bridge:
            self.bridge.close()
        for thread in self.threads:
            thread.join()
        self.work.cleanup()
