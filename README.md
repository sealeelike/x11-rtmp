# x11-rtmp

[English](README.md) | [简体中文](README.zh-CN.md)

Lightweight Linux X11 RTMP/RTMPS desktop streamer with built-in proxy, VAAPI, and multi-channel audio mixer.

<p align="center">
  <img src="docs/screenshots/overview.png" alt="X11 RTMP overview" width="100%" />
</p>

## Requirements

- Linux with an **X11** desktop session
  - A compositing window manager is needed for the transparent capture border and circular camera overlay
- System Python 3 (`<= 3.12`), GTK 3, FFmpeg, PulseAudio or PipeWire

<details>
<summary>Ubuntu / Debian install command</summary>

```sh
sudo apt install python3 python3-gi python3-gi-cairo gir1.2-gtk-3.0 \
  ffmpeg x11-xserver-utils wmctrl x11-utils pulseaudio-utils \
  libzmq5 libx11-6 fonts-dejavu-mono
```

</details>

## Features

<p align="center">
  <img src="docs/screenshots/video.png" alt="Video tab" width="48%" valign="top" />
  <img src="docs/screenshots/audio.png" alt="Audio tab" width="48%" valign="top" />
</p>
<p align="center">
  <img src="docs/screenshots/connection.png" alt="Connection tab" width="48%" valign="top" />
  <img src="docs/screenshots/logs.png" alt="Logs tab" width="48%" valign="top" />
</p>

### Video

- GPU hardware encoding with automatic CPU fallback
- Mid-stream monitor or window hot-switching
- Capture border (optional)
- One-click BRB (Be Right Back) with custom image (optional)
- Live timestamp overlay (optional)
- Circular camera bubble (optional)

### Audio

- Multi-channel desktop and microphone mixing
- Live volume meters and 0–150% per-channel control
- Auto volume balance (optional)
  - Dynamically levels channel loudness
  - Ducks background audio when speaking
- Auto-mute on BRB (optional)

### Network & Proxy

- RTMP and verified RTMPS (TLS)
- SOCKS5 / HTTP proxy and direct streaming
- Real-flow network health indicator
- Automatic reconnect on disconnect

### Languages

- English
- Simplified Chinese

## Quick Start

1. Install and launch:
   - Ubuntu / Debian: download the `.deb` from [Releases](https://github.com/sealeelike/x11-rtmp/releases) and run `sudo apt install ./x11-rtmp_*.deb`
   - Or run from source after installing dependencies above: `./x11-rtmp` (`./install-launcher.sh` adds a menu entry)
2. Configure connection:
   1. Open **Connection**
   2. Enter the server URL: `rtmp://peertube.example.com:1935/live` or `rtmps://video.example.com/live` (verified TLS, default port 443)
   3. Enter stream key
   4. Select `SOCKS5`, `HTTP`, or `Direct`
3. Select sources:
   1. Open **Video** and pick a screen or window
   2. Open **Audio** and enable desired channels
4. Start streaming:
   1. Click **Start Stream**
   2. Toggle **BRB**, **Timestamp**, **Mute**, **Camera**, or switch sources anytime
5. Camera bubble controls:
   1. Left-drag to move
   2. Scroll to resize
   3. Right-click for menu (mirror, border, size, pause, close)

## Keyboard Navigation

- `Tab` / `Shift+Tab`: move focus across controls
- `Alt+1`–`Alt+4`: switch directly to `Video`, `Audio`, `Connection`, or `Logs`
- Arrow keys / `Space` / `Enter`: switch tabs inside the tab bar, adjust sliders, toggle switches, or open menus
- Audio percentage box: click to type a number (`0–150`), or hover and scroll (`±5%`)

## Configuration

Settings are saved to `~/.config/x11-rtmp/config.json`. For options without UI controls, see [docs/configuration.md](docs/configuration.md).

## Limitations

- X11 only (Wayland is not supported)
- Camera bubble defaults to `/dev/video0`; no in-app camera picker yet (edit `camera_device` in `~/.config/x11-rtmp/config.json`)
- Python 3.13+ is not yet supported

## License

[MIT](LICENSE)
