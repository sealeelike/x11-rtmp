import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from .capture import ffmpeg_env
from .config import CONFIG, ROOT
from .i18n import t

DEFAULT = Path('assets/brb-default.png')
LEGACY_DIRECTORY = Path('assets/brb')
EXTENSIONS = ('.png', '.jpg', '.jpeg', '.webp')


def image_path(name):
    path = Path(name)
    if path.parent == LEGACY_DIRECTORY:
        path = ROOT / path
    if path.is_absolute() and path.suffix.lower() in EXTENSIONS and path.is_file():
        return path
    return ROOT / DEFAULT


def thumbnail(path):
    # Use the same decoder as the stream, including on GTK installs without WebP.
    return subprocess.check_output([
        '/usr/bin/ffmpeg', '-nostdin', '-v', 'error', '-f', 'image2', '-pattern_type', 'none',
        '-i', str(path), '-frames:v', '1', '-vf', 'scale=112:64:force_original_aspect_ratio=decrease',
        '-f', 'image2pipe', '-c:v', 'png', '-'], stderr=subprocess.DEVNULL, timeout=5, env=ffmpeg_env())


def import_image(source):
    source = Path(source)
    if source.suffix.lower() not in EXTENSIONS or not source.is_file():
        raise ValueError(t('unsupported_image'))
    directory = CONFIG.parent / 'brb'
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=directory, suffix=source.suffix, delete=False) as tmp:
        try:
            with source.open('rb') as src:
                shutil.copyfileobj(src, tmp)
            tmp.flush()
            if not thumbnail(tmp.name):
                raise ValueError(t('empty_image'))
            os.replace(tmp.name, directory / source.name)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    return str(directory / source.name)
