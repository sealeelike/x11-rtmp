# Advanced Configuration

Settings are stored in `~/.config/x11-rtmp/config.json`.

The options below are not exposed in the UI and can be edited directly when needed. Restart the app (or restart the stream) after changing them.

- **`camera_device`** (default: `"/dev/video0"`)
  - V4L2 device path used by the circular camera bubble.
  - Set this if you have multiple cameras (for example, `"/dev/video2"`).
- **`capture_filter_threads`** (default: `0`)
  - Number of FFmpeg filter threads used for screen capture color conversion and scaling.
  - `0`: automatic (2 threads for standard resolutions, 4 threads for 4K / high pixel rates, capped by CPU cores).
  - `1`–`16`: fixed thread count override if automatic selection is not ideal on your hardware.
