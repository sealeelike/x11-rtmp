# x11-rtmp

[English](README.md) | [简体中文](README.zh-CN.md)

轻量 Linux X11 桌面 RTMP/RTMPS 推流器，内置代理转发、VAAPI 硬编与多通道音频混音。

<p align="center">
  <img src="docs/screenshots/overview.png" alt="X11 RTMP 总览" width="100%" />
</p>

## 环境要求

- 运行在 **X11** 桌面会话下的 Linux
  - 透明捕获边框和圆形摄像头悬浮窗需要桌面合成器支持
- 系统自带 Python 3（`<= 3.12`）、GTK 3、FFmpeg、PulseAudio 或 PipeWire

<details>
<summary>Ubuntu / Debian 依赖安装命令</summary>

```sh
sudo apt install python3 python3-gi python3-gi-cairo gir1.2-gtk-3.0 \
  ffmpeg x11-xserver-utils wmctrl x11-utils pulseaudio-utils \
  libzmq5 libx11-6 fonts-dejavu-mono
```

</details>

## 功能特性

<p align="center">
  <img src="docs/screenshots/video.png" alt="画面页" width="48%" valign="top" />
  <img src="docs/screenshots/audio.png" alt="音频页" width="48%" valign="top" />
</p>
<p align="center">
  <img src="docs/screenshots/connection.png" alt="连接页" width="48%" valign="top" />
  <img src="docs/screenshots/logs.png" alt="日志页" width="48%" valign="top" />
</p>

### 画面

- GPU 硬件编码（不支持时自动回退 CPU）
- 直播中热切换屏幕或窗口
- 捕获边框（可选）
- 一键暂离（BRB），支持自定义图片（可选）
- 实时时间戳叠加（可选）
- 圆形摄像头悬浮窗（可选）

### 音频

- 多通道桌面声与麦克风混音
- 实时音量指示与 0–150% 独立调节
- 自动音量平衡（可选）
  - 动态平衡各通道音量
  - 说话时自动压低背景音
- 暂离（BRB）自动静音（可选）

### 网络与代理

- 支持 RTMP 与加密 RTMPS（TLS 证书校验）
- SOCKS5 / HTTP 代理与直连推流
- 真实流健康状态指示
- 断流自动重连

### 多语言

- 中文
- English

## 快速上手

1. 安装并启动：
   - Ubuntu / Debian：从 [Releases](https://github.com/sealeelike/x11-rtmp/releases) 下载 `.deb`，运行 `sudo apt install ./x11-rtmp_*.deb`
   - 或安装上方依赖后从源码运行：`./x11-rtmp`（可选运行 `./install-launcher.sh` 添加应用菜单）
2. 配置推流连接：
   1. 打开 **连接** 页
   2. 填入服务器地址，例如 `rtmp://peertube.example.com:1935/live` 或 `rtmps://video.example.com/live`（验证 TLS 证书，默认端口 443）
   3. 填入推流密钥
   4. 选择代理模式（`SOCKS5` / `HTTP` / `直连`）
3. 选择音视频来源：
   1. 打开 **画面** 页，选择屏幕或窗口
   2. 打开 **音频** 页，开启需要的声音通道
4. 开始直播：
   1. 点击 **开始直播**
   2. 开播后可随时切换暂离（BRB）、时间戳、静音、摄像头，或热切画面与音频
5. 摄像头悬浮窗操作：
   1. 左键拖动位置
   2. 滚轮调整大小
   3. 右键打开菜单（镜像、边框、尺寸、暂停、关闭）

## 键盘操作

- `Tab` / `Shift+Tab`：在控件之间前后切换焦点
- `Alt+1`–`Alt+4`：直接切换 `画面`、`音频`、`连接`、`日志`
- 方向键 / `Space` / `Enter`：在标签栏内切页、调节滑块、切换开关或打开下拉菜单
- 音量百分比框：点击直接输入数值（`0–150`），或鼠标悬停滚轮微调（`±5%`）

## 进阶配置

配置保存在 `~/.config/x11-rtmp/config.json`，未放入界面的选项见 [docs/configuration.md](docs/configuration.md)。

## 已知限制

- 仅支持 X11 会话，暂不支持 Wayland
- 摄像头悬浮窗默认使用 `/dev/video0`，暂未提供界面内切换（可修改 `~/.config/x11-rtmp/config.json` 中的 `camera_device`）
- 暂不支持 Python 3.13 及以上版本

## 协议

[MIT](LICENSE)
