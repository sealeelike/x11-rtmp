import fcntl
import os
import subprocess
import threading
import time

from .i18n import english


def ffmpeg_env():
    env = os.environ.copy()
    env.pop('FFREPORT', None)
    env['OPENBLAS_NUM_THREADS'] = '1'  # Avoid OpenBLAS worker startup on every source switch.
    return env


def enlarge_pipe(pipe):
    try:
        fcntl.fcntl(pipe, fcntl.F_SETPIPE_SZ, 1024 * 1024)
    except OSError:
        pass  # Unprivileged pipe quotas vary; the default capacity also works.


def feeder_command(screen, dimensions, fps, pixel_format='yuv420p'):
    width, height = dimensions
    filters = f'format={pixel_format}'
    if (screen.width, screen.height) != dimensions:
        filters = (f'scale={width}:{height}:force_original_aspect_ratio=decrease:flags=fast_bilinear,'
                   f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,{filters}')
    return ['/usr/bin/ffmpeg', '-nostdin', '-v', 'error', '-probesize', '32', *screen.inputs(fps),
            '-vf', filters, '-threads:v', '1', '-f', 'rawvideo', 'pipe:1']


class Capture:
    def __init__(self, dimensions, fps, events, pixel_format='yuv420p'):
        self.pixel_format = pixel_format
        self.dimensions, self.fps, self.events = dimensions, fps, events
        pixels = dimensions[0] * dimensions[1]
        self.buffers = [memoryview(bytearray(pixels * 3 // 2)) for _ in range(3)]
        self.frame = self.buffers[0]
        self.frame[:pixels] = b'\x10' * pixels
        self.frame[pixels:] = b'\x80' * (pixels // 2)
        self.lock = threading.Lock()
        self.writing = None
        self.feeder = None
        self.closed = threading.Event()

    def stop_feeder(self):
        proc, self.feeder = self.feeder, None
        if proc:
            proc.kill()
            proc.wait()
            self.reader.join()

    def switch(self, screen, label=None):
        self.stop_feeder()
        if screen is None:
            return
        options = {} if self.pixel_format == 'yuv420p' else {'pixel_format': self.pixel_format}
        args = feeder_command(screen, self.dimensions, self.fps, **options)
        self.feeder = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=ffmpeg_env())
        enlarge_pipe(self.feeder.stdout)
        self.reader = threading.Thread(target=self.read, args=(self.feeder, label), daemon=True)
        self.reader.start()

    def read(self, proc, label):
        size = len(self.frame)
        with proc.stdout:
            while self.feeder is proc:
                # A slow encoder can pin an older frame while the latest is repeated.
                with self.lock:
                    for frame in self.buffers:
                        if frame is not self.frame and frame is not self.writing:
                            break
                if proc.stdout.readinto(frame) != size:
                    break
                with self.lock:
                    self.frame = frame
                if label:
                    self.events.put(('CTRL', f'Source switched → {english(label)}'))
                    label = None
        proc.wait()
        if self.feeder is proc:
            self.events.put(('WARN', 'Capture interrupted. Holding the last frame. Choose another source.'))

    def pump(self, pipe):
        deadline = time.monotonic()
        try:
            with pipe:
                while not self.closed.is_set():
                    with self.lock:
                        self.writing = self.frame
                    try:
                        pipe.write(self.writing)
                    finally:
                        with self.lock:
                            self.writing = None
                    now = time.monotonic()
                    deadline = max(deadline + 1 / self.fps, now)
                    self.closed.wait(deadline - now)
        except BrokenPipeError:
            pass

    def close(self):
        self.closed.set()
        self.stop_feeder()
