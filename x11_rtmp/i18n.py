"""Application messages. Keep translations together so both locales share the same keys."""
import os

LANGUAGES = ('auto', 'zh', 'en')


def resolve_language(language='auto'):
    if language in ('zh', 'en'):
        return language
    for name in ('LC_ALL', 'LC_MESSAGES', 'LANG', 'LANGUAGE'):
        locale = os.getenv(name)
        if locale:
            return 'zh' if locale.lower().startswith('zh') else 'en'
    return 'en'


_MESSAGES = {
    'title': ('X11 RTMP', 'X11 RTMP'),
    'menu': ('主菜单', 'Main Menu'),
    'language': ('语言', 'Language'),
    'auto': ('跟随系统', 'Follow System'),
    'zh': ('中文', '中文'), 'en': ('English', 'English'),
    # Dashboard and controls
    'standby': ('待机', 'Standby'), 'connecting': ('连接中', 'Connecting'),
    'retrying': ('重连中', 'Reconnecting'), 'live': ('直播中', 'Live'),
    'network': ('网络状态', 'Network'), 'idle': ('未推流', 'Idle'),
    'starting': ('初始化', 'Starting'), 'offline': ('断开', 'Offline'),
    'poor': ('较差', 'Poor'), 'fair': ('一般', 'Fair'),
    'good': ('良好', 'Good'), 'excellent': ('优秀', 'Excellent'),
    'stopping': ('正在停止', 'Stopping'), 'force_stop': ('强制停止', 'Force Stop'),
    'start': ('开始直播', 'Start Stream'), 'stop': ('停止直播', 'Stop Stream'),
    'brb': ('暂离 (BRB)', 'BRB'), 'resume': ('恢复画面', 'Resume'),
    'brb_tip': ('用 BRB 图片替换直播画面', 'Show the BRB image instead of live video'),
    'resume_tip': ('关闭 BRB，恢复直播画面', 'Hide the BRB image and resume live video'),
    'stamp': ('时间戳', 'Timestamp'), 'mute': ('静音', 'Mute'), 'camera': ('摄像头', 'Camera'),
    'silent': ('未选音频通道', 'No audio channels selected'),
    'source': ('画面来源', 'Source'), 'channels': ('音频通道', 'Audio Channels'),
    'rate': ('实时速率', 'Upload Rate'), 'total': ('总计流量', 'Total Sent'),
    'queue': ('发送积压', 'Send Queue'), 'progress': ('发送进度', 'Progress'),
    'stall': ('发送停滞', 'Send Stall'), 'dropped': ('丢帧', 'Dropped'),
    'fps': ('帧率', 'Frame Rate'), 'encoder': ('编码器', 'Encoder'),
    'video': ('画面', 'Video'), 'audio': ('音频', 'Audio'),
    'connection': ('连接', 'Connection'), 'logs': ('日志', 'Logs'),
    'selected': ('已选 {0} 路', '{0} selected'), 'none': ('未选通道', 'None selected'),
    'balanced': ('{0} · 自动平衡', '{0} · Balanced'),
    'window': ('窗口: {0} ({1} · {2})', 'Window: {0} ({1} · {2})'),
    'display': ('{0} ({1}{2})', '{0} ({1}{2})'),
    'builtin': ('内置屏幕 · ', 'Built-in display · '), 'desktop': ('整个桌面', 'Entire Desktop'),
    # Settings and image chooser
    'resolution': ('分辨率', 'Resolution'), 'resolution_fps': ('分辨率与帧率', 'Resolution & FPS'),
    'native': ('原分辨率', 'Original'), 'bitrate': ('视频码率', 'Video Bitrate'),
    'auto_encoder': ('自动 (优先 GPU)', 'Automatic (GPU preferred)'),
    'gpu': ('GPU (VAAPI)', 'GPU (VAAPI)'), 'cpu': ('CPU (x264)', 'CPU (x264)'),
    'image': ('BRB 图片', 'BRB Image'), 'choose': ('选择…', 'Choose…'),
    'reset': ('恢复默认', 'Reset'), 'default_image': ('默认图片', 'Default image'),
    'choose_image': ('选择 BRB 图片', 'Choose BRB Image'),
    'cancel': ('取消', 'Cancel'), 'select': ('选择', 'Select'),
    'inputs': ('输入通道', 'Input Channels'), 'options': ('混音选项', 'Mixer Options'),
    'system': ('系统音', 'System Audio'), 'mic': ('麦克风', 'Microphone'),
    'balance': ('平衡音量', 'Balance Volume'), 'auto_mute': ('BRB 自动静音', 'Mute on BRB'),
    'effective_volume': ('平衡后的实际音量', 'Effective volume after balancing'),
    'balance_tip': ('自动平衡各通道音量，说话时自动压低背景系统音',
                    'Balance channel volumes automatically and lower system audio while you speak'),
    'server': ('服务器地址', 'Server URL'), 'key': ('推流密钥', 'Stream Key'),
    'proxy': ('代理模式', 'Proxy Mode'), 'endpoint': ('代理地址与端口', 'Proxy Host & Port'),
    'host': ('代理地址', 'Proxy Host'), 'port': ('代理端口', 'Proxy Port'), 'direct': ('直连', 'Direct'),
    'clear': ('清空日志', 'Clear'), 'copy': ('复制日志', 'Copy'), 'copied': ('已复制', 'Copied'),
    'scroll': ('自动滚动', 'Auto-scroll'),
    # Camera bubble
    'bubble': ('摄像头气泡', 'Camera Bubble'),
    'pause': ('暂停', 'Pause'), 'unpause': ('继续', 'Resume'), 'mirror': ('镜像', 'Mirror'),
    'capture_border': ('捕获边框', 'Capture Border'),
    'border': ('边框', 'Border'), 'ontop': ('置顶', 'Always on Top'),
    'bubble_size': ('尺寸 {0}', 'Size {0}'), 'close': ('关闭', 'Close'),
    # Error notices
    'import_error': ('无法导入 BRB 图片，请检查图片格式和目录权限',
                     'Could not import the BRB image. Check the format and folder permissions.'),
    'camera_error': ('无法启动摄像头，请检查设备、权限和 FFmpeg',
                     'Could not start the camera. Check the device, permissions and FFmpeg.'),
    'camera_lost': ('摄像头不可用，可能已被占用或断开', 'Camera unavailable. It may be in use or disconnected.'),
    # Capture and validation
    'switch_error': ('无法切换画面，保留最后一帧', 'Could not switch sources. Holding the last frame.'),
    'invalid_source': ('捕获窗口已关闭或隐藏，或显示器已断开，请重新选择画面来源',
                       'The window is closed or hidden, or the display is disconnected. Choose another source.'),
    'unsupported_image': ('不支持的图片格式', 'Unsupported image'),
    'empty_image': ('图片为空', 'Empty image'),
    'zmq_error': ('ZMQ 请求失败或超时', 'ZMQ request failed or timed out'),
    'control_error': ('FFmpeg 未接受控制命令', 'FFmpeg rejected the control command'),
    'invalid_url': ('请填写包含应用路径的 rtmp:// 或 rtmps:// 地址',
                    'Enter an rtmp:// or rtmps:// URL including the application path.'),
    'invalid_key': ('请填写有效的推流密钥', 'Enter a valid stream key.'),
    'invalid_proxy': ('请检查代理设置', 'Check the proxy settings.'),
    'invalid_video': ('请检查视频设置', 'Check the video settings.'),
    'connection_error': ('连接失败或已断开', 'Connection failed or was lost'),
    'x11_error': ('无法打开 X11 显示器', 'Could not open the X11 display'),
    # Streaming and telemetry
    'cannot_retry': ('无法重连：{0}', 'Cannot reconnect: {0}'),
    'startup_error': ('无法启动，请检查配置、目录权限与 FFmpeg',
                      'Could not start streaming. Check settings, folder permissions and FFmpeg.'),
    'exhausted': ('连续重连失败 {0} 次，已停止推流', 'Stream stopped after {0} failed reconnection attempts.'),
    'unconfirmed': ('控制命令未确认，为保护隐私已停止推流', 'Control command not confirmed. Stream stopped for privacy.'),
    'details': ('积压 {0} · 发送进度 {1} · 停滞 {2} · 丢帧 {3} · {4:.1f}/{5} fps · {6:.2f}x',
                'Queue {0} · Progress {1} · Stall {2} · Dropped {3} · {4:.1f}/{5} fps · {6:.2f}x'),
    'stalled': ('FFmpeg 进度超时 · {0}', 'FFmpeg progress timed out · {0}'),
}

TRANSLATIONS = {lang: {key: pair[index] for key, pair in _MESSAGES.items()}
                for index, lang in enumerate(('zh', 'en'))}
_language = resolve_language()


def set_language(language):
    global _language
    _language = resolve_language(language)


class Message(str):
    """Keep formatting arguments for visible notices and events awaiting delivery."""
    def __new__(cls, key, *args):
        text = TRANSLATIONS[_language][key].format(*args)
        message = super().__new__(cls, text)
        message.key, message.args = key, args
        return message


def english(text):
    """Render shared UI messages and their nested arguments for the log."""
    if isinstance(text, Message):
        return TRANSLATIONS['en'][text.key].format(*(english(arg) for arg in text.args))
    return text


def translated(text):
    if isinstance(text, Message):
        return Message(text.key, *(translated(arg) for arg in text.args))
    return text


t = Message
