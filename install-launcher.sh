#!/bin/sh
set -eu
root=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
dest="$HOME/.local/share/applications"
mkdir -p "$dest"
cat > "$dest/x11-rtmp.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=X11 RTMP
Comment=Lightweight Linux X11 RTMP desktop streamer
StartupWMClass=x11-rtmp
Exec="$root/x11-rtmp"
Icon=$root/assets/x11-rtmp.svg
Terminal=false
Categories=AudioVideo;Video;
EOF
legacy=$(cd "$root" && /usr/bin/python3 -B -c 'from x11_rtmp.config import LEGACY_CONFIG; print(LEGACY_CONFIG.parent.name)')
rm -f -- "$dest/$legacy.desktop"
