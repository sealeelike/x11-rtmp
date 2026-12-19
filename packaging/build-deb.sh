#!/bin/sh
set -eu
umask 022
cd "$(dirname "$0")/.."

version=${1:-$(git describe --tags --abbrev=0 2>/dev/null | sed 's/^v//')}
version=${version:-0.1.0}
dpkg --validate-version "$version"

stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
chmod 755 "$stage"
app=$stage/usr/lib/x11-rtmp
share=$stage/usr/share
mkdir -p "$stage/DEBIAN" "$stage/usr/bin" "$app/x11_rtmp" "$app/assets" \
    "$share/applications" "$share/icons/hicolor/scalable/apps" "$share/doc/x11-rtmp" dist
install -m 644 x11_rtmp/*.py "$app/x11_rtmp/"
install -m 644 assets/brb-default.png assets/x11-rtmp.svg "$app/assets/"
install -m 644 assets/x11-rtmp.svg "$share/icons/hicolor/scalable/apps/"
install -m 644 LICENSE "$share/doc/x11-rtmp/copyright"

cat > "$stage/usr/bin/x11-rtmp" <<'EOF'
#!/usr/bin/python3
import sys

sys.path.insert(0, '/usr/lib/x11-rtmp')
from x11_rtmp.app import main

main()
EOF
chmod 755 "$stage/usr/bin/x11-rtmp"

cat > "$share/applications/x11-rtmp.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=X11 RTMP
Comment=Lightweight Linux X11 RTMP desktop streamer
StartupWMClass=x11-rtmp
Exec=/usr/bin/x11-rtmp
Icon=x11-rtmp
Terminal=false
Categories=AudioVideo;Video;
EOF

cat > "$stage/DEBIAN/control" <<EOF
Package: x11-rtmp
Version: $version
Section: video
Priority: optional
Architecture: all
Maintainer: sealeelike <190851609+sealeelike@users.noreply.github.com>
Homepage: https://github.com/sealeelike/x11-rtmp
Depends: python3 (>= 3.10), python3 (<< 3.13), python3-gi, python3-gi-cairo,
 gir1.2-gtk-3.0, ffmpeg, x11-xserver-utils, wmctrl, x11-utils,
 pulseaudio-utils, libzmq5, libx11-6, fonts-dejavu-mono
Description: Lightweight X11 desktop streamer for RTMP
 Capture an X11 desktop or window and stream it with audio using GTK and FFmpeg.
EOF

dpkg-deb --build --root-owner-group "$stage" "dist/x11-rtmp_${version}_all.deb"
