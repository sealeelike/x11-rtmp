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


def select_filter_threads(screen, dimensions, fps, configured=0):
    if type(configured) is int and configured > 0:
        return min(16, configured)
    pixels = max(screen.width * screen.height, dimensions[0] * dimensions[1])
    return min(os.cpu_count() or 2, 4 if pixels * fps > 150_000_000 else 2)


def feeder_command(screen, dimensions, fps, pixel_format='yuv420p', filter_threads=0):
    threads = select_filter_threads(screen, dimensions, fps, filter_threads)
    width, height = dimensions
    filters = f'format={pixel_format}'
    if (screen.width, screen.height) != dimensions:
        filters = (f'scale={width}:{height}:force_original_aspect_ratio=decrease:flags=fast_bilinear,'
                   f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,{filters}')
    return ['/usr/bin/ffmpeg', '-nostdin', '-v', 'error', '-probesize', '32', *screen.inputs(fps),
            '-filter_threads', str(threads), '-vf', filters, '-threads:v', '1', '-f', 'rawvideo', 'pipe:1']


class Capture:
    def __init__(self, dimensions, fps, events, pixel_format='yuv420p', filter_threads=0):
        self.filter_threads = filter_threads
        self.pixel_format = pixel_format
        self.dimensions, self.fps, self.events = dimensions, fps, events
        pixels = dimensions[0] * dimensions[1]
        self.buffers = [memoryview(bytearray(pixels * 3 // 2)) for _ in range(3)]
        self.dark = b'\x10' * pixels + b'\x80' * (pixels // 2)
        self.frame = self.dark
        self.lock = threading.Lock()
        self.changed = threading.Condition(self.lock)
        self.lifecycle = threading.Lock()
        self.generation = self.resume_token = 0
        self.suspended = False
        self.desired = (None, None)
        self.writing = None
        self.feeder = None
        self.closed = threading.Event()

    def _stop(self):
        with self.lock:
            self.generation += 1
            proc, self.feeder = self.feeder, None
            if self.suspended:
                self.frame = self.dark
        if proc:
            proc.kill()
            proc.wait()
            self.reader.join()

    def switch(self, screen, label=None):
        with self.lifecycle:
            if not self.suspended:
                self._stop()
            self.desired = screen, label
            if not self.suspended and screen is not None and not self.closed.is_set():
                self._start()

    def suspend(self):
        with self.lifecycle:
            self.suspended = True
            self._stop()

    def cancel_resume(self):
        with self.changed:
            self.resume_token += 1
            self.changed.notify_all()

    def resume(self, token, timeout=1.8):
        with self.lifecycle:
            def cancelled():
                return self.closed.is_set() or token != self.resume_token

            if cancelled() or self.desired[0] is None:
                return False
            if not self.suspended:
                return True
            try:
                self._start()
            except OSError:
                return False
            with self.changed:
                self.changed.wait_for(lambda: self.frame is not self.dark or self.ended or cancelled(), timeout)
                if self.frame is not self.dark and not cancelled():
                    self.suspended = False
                    return True
            self._stop()
            return False

    def _start(self):
        screen, label = self.desired
        self.ended = False
        args = feeder_command(screen, self.dimensions, self.fps, self.pixel_format, self.filter_threads)
        self.feeder = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=ffmpeg_env())
        enlarge_pipe(self.feeder.stdout)
        self.reader = threading.Thread(target=self.read, args=(self.feeder, label, self.generation), daemon=True)
        self.reader.start()

    def read(self, proc, label, generation):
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
                with self.changed:
                    if generation != self.generation:
                        return
                    if self.frame is self.dark:
                        self.changed.notify_all()
                    self.frame = frame
                    if label:
                        self.events.put(('CTRL', f'Source switched → {english(label)}'))
                        self.desired = self.desired[0], None
                        label = None
        proc.wait()
        with self.changed:
            if generation == self.generation:
                self.ended = True
                self.changed.notify_all()
                if not self.suspended or self.frame is not self.dark:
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
        self.cancel_resume()
        with self.lifecycle:
            self._stop()
