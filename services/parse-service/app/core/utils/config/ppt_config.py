"""Ppt 配置。"""

import os

from app.core.utils.env import _get_bool, _get_float, _get_int

__all__ = [
    "PPT_PARSER_ENABLED",
    "PPT_INCLUDE_NOTES",
    "PPT_IMAGE_OCR_VLM_ENABLED",
    "PPT_IMAGE_UPLOAD_ENABLED",
    "PPT_IMAGE_MAX_PER_SLIDE",
    "PPT_RASTERIZE_VECTOR_ENABLED",
    "PPT_MEDIA_AV_ENABLED",
    "PPT_MEDIA_AV_UPLOAD_ENABLED",
    "PPT_MEDIA_AV_TRANSCRIBE_ENABLED",
    "PPT_MEDIA_AV_MAX_PER_SLIDE",
    "PPT_MEDIA_AV_MAX_BYTES",
    "PPT_MEDIA_AV_ASR_API_URL",
    "PPT_MEDIA_AV_ASR_API_KEY",
    "PPT_MEDIA_AV_ASR_MODEL",
    "PPT_MEDIA_AV_ASR_LANGUAGE",
    "PPT_MEDIA_AV_ASR_RESPONSE_FORMAT",
    "PPT_MEDIA_AV_ASR_TIMEOUT",
    "PPT_MEDIA_AV_ASR_MAX_ATTEMPTS",
    "PPT_MEDIA_AV_ASR_RETRY_DELAY_SECONDS",
    "PPT_MEDIA_AV_FFMPEG_PATH",
    "PPT_MEDIA_AV_FFMPEG_TIMEOUT",
    "PPT_MEDIA_AV_REUSE_TRANSCRIPT_BY_HASH",
    "PPT_MEDIA_AV_STORAGE_API_URL",
    "PPT_MEDIA_AV_STORAGE_DELETE_API_URL",
    "PPT_MEDIA_AV_STORAGE_TIMEOUT",
    "PPT_MEDIA_AV_STORAGE_MAX_ATTEMPTS",
    "PPT_MEDIA_AV_STORAGE_RETRY_DELAY_SECONDS",
]

# ============ PPT / PPTX 解析 ============
# PPT 解析总开关。
PPT_PARSER_ENABLED: bool = _get_bool(
    "PPT_PARSER_ENABLED",
    True,
)


# 是否解析演讲者备注（slide.notes_slide）。
# 备注通常是内部草稿/口播稿，默认 False 不入知识库；
# 开启后产出 ppt_item_kind="notes"，shape_order 记为 10**9（排在整页元素之后）。
PPT_INCLUDE_NOTES: bool = _get_bool(
    "PPT_INCLUDE_NOTES",
    True,
)


# 幻灯片内嵌图片是否跑 OCR + VLM。
# 关闭后 _recognize_image_refs() 直接返回空列表 —— 图片既不识别也不留占位元素。
PPT_IMAGE_OCR_VLM_ENABLED: bool = _get_bool(
    "PPT_IMAGE_OCR_VLM_ENABLED",
    True,
)


# 是否把图片本体上传到主服务 MinIO（复用 /v1/internal/images/upload）。
PPT_IMAGE_UPLOAD_ENABLED: bool = _get_bool(
    "PPT_IMAGE_UPLOAD_ENABLED",
    True,
)


# 每张幻灯片最多处理多少张图片（按 slide 内 shape 顺序取前 N 张）。
# 0 = 不限。
PPT_IMAGE_MAX_PER_SLIDE: int = _get_int(
    "PPT_IMAGE_MAX_PER_SLIDE",
    0,
)


# 是否允许矢量图（.wmf/.emf/.svg）栅格化后参与识别。
# True 时经 _rasterize_with_imagemagick() 调 ImageMagick 的 convert 转 PNG；
# False 时这类图片直接跳过（记 warning），只处理 PNG/JPG 等位图。
# ⚠️ 依赖容器内 /usr/bin/convert 存在（见 Dockerfile 的 imagemagick），缺失时是静默跳过而不是报错，排障时容易误判为图。
PPT_RASTERIZE_VECTOR_ENABLED: bool = _get_bool(
    "PPT_RASTERIZE_VECTOR_ENABLED",
    True,
)


# ============ PPT 内嵌音频 / 视频 ============
# 总开关。
PPT_MEDIA_AV_ENABLED: bool = _get_bool(
    "PPT_MEDIA_AV_ENABLED",
    False,
)


# 是否上传原始音频/视频（走 PPT_MEDIA_AV_STORAGE_API_URL）。
# 关闭时只做转写、不保留媒体对象，metadata 记 media_upload_status="disabled"。
# 上传失败时若 object_created=true 会自动回滚删除，避免留下孤儿对象。
PPT_MEDIA_AV_UPLOAD_ENABLED: bool = _get_bool(
    "PPT_MEDIA_AV_UPLOAD_ENABLED",
    True,
)


# 是否调用 ASR 转写。
# 关闭时在上传之后产出 media_parse_status="transcription_disabled" 占位，
# 不再请求 ASR 服务。
PPT_MEDIA_AV_TRANSCRIBE_ENABLED: bool = _get_bool(
    "PPT_MEDIA_AV_TRANSCRIBE_ENABLED",
    True,
)


# 每张幻灯片最多抽取多少个媒体（音频+视频合计）。
# 0 = 不限。超出的媒体保留为 media_parse_status="limit_exceeded" 占位。
PPT_MEDIA_AV_MAX_PER_SLIDE: int = _get_int(
    "PPT_MEDIA_AV_MAX_PER_SLIDE",
    2,
)


# 单个媒体文件字节上限。两处生效：
#   1) 抽取阶段超出即放弃（error=media_limit_exceeded:*）；
#   2) 上传前再校验一次（media_too_large），防止绕过第一道。
PPT_MEDIA_AV_MAX_BYTES: int = _get_int(
    "PPT_MEDIA_AV_MAX_BYTES",
    100 * 1024 * 1024,
)


# ---------- ASR（语音转文字）----------
# 调用由 PPT_MEDIA_AV_TRANSCRIBE_ENABLED 控制，与总开关共同生效。
PPT_MEDIA_AV_ASR_API_URL: str = os.getenv(
    "PPT_MEDIA_AV_ASR_API_URL",
    "",
).strip()


# ASR 鉴权。非空时作为 Bearer Token 发送；端点不需要鉴权时留空。
PPT_MEDIA_AV_ASR_API_KEY: str = os.getenv(
    "PPT_MEDIA_AV_ASR_API_KEY",
    "",
).strip()


# 转写模型名。默认 whisper-1（OpenAI 兼容端点通用名）。
PPT_MEDIA_AV_ASR_MODEL: str = os.getenv(
    "PPT_MEDIA_AV_ASR_MODEL",
    "whisper-1",
).strip()


# 转写语种提示（ISO-639-1，如 zh / en）。留空则交给模型自动判定。
PPT_MEDIA_AV_ASR_LANGUAGE: str = os.getenv(
    "PPT_MEDIA_AV_ASR_LANGUAGE",
    "zh",
).strip()


# ASR 响应格式。verbose_json 才能拿到 segments / duration（用于
# asr_segments / asr_duration_ms 落 metadata 与后续按时间定位）。
PPT_MEDIA_AV_ASR_RESPONSE_FORMAT: str = os.getenv(
    "PPT_MEDIA_AV_ASR_RESPONSE_FORMAT",
    "verbose_json",
).strip()


# 单次 ASR 请求超时（秒）。一段几分钟的会议录音转写常需数十秒，给足余量。
PPT_MEDIA_AV_ASR_TIMEOUT: int = _get_int(
    "PPT_MEDIA_AV_ASR_TIMEOUT",
    600,
)


# ASR 最大尝试次数（含首次）。失败按下面 delay 线性退避重试。
PPT_MEDIA_AV_ASR_MAX_ATTEMPTS: int = _get_int(
    "PPT_MEDIA_AV_ASR_MAX_ATTEMPTS",
    2,
)


# ASR 重试前等待秒数（第 n 次等待 = delay * n）。
PPT_MEDIA_AV_ASR_RETRY_DELAY_SECONDS: float = _get_float(
    "PPT_MEDIA_AV_ASR_RETRY_DELAY_SECONDS",
    1.0,
)


# ffmpeg 可执行文件路径。仅当媒体是视频时需要：
# 先抽成 16kHz 单声道 PCM wav 再送 ASR；纯音频文件不经过 ffmpeg。
PPT_MEDIA_AV_FFMPEG_PATH: str = os.getenv(
    "PPT_MEDIA_AV_FFMPEG_PATH",
    "ffmpeg",
).strip()


# ffmpeg 抽音轨超时（秒）。
PPT_MEDIA_AV_FFMPEG_TIMEOUT: int = _get_int(
    "PPT_MEDIA_AV_FFMPEG_TIMEOUT",
    600,
)


# 同一份音频是否复用转写结果（进程内缓存，不落盘）。
# 缓存键 = media_ref | sha256(音频) | asr_model | asr_language，
# 因此同一段音频在多个 slide 重复引用时只请求一次 ASR。
PPT_MEDIA_AV_REUSE_TRANSCRIPT_BY_HASH: bool = _get_bool(
    "PPT_MEDIA_AV_REUSE_TRANSCRIPT_BY_HASH",
    True,
)


# ---------- 音视频存储（回传到 reemoon-ai-sys）----------
# 复用图片接口的同一套鉴权：INTERNAL_IMAGE_UPLOAD_TOKEN
# + IMAGE_STORAGE_AUTH_ENABLED，走 X-Internal-Token 头。
PPT_MEDIA_AV_STORAGE_API_URL: str = os.getenv(
    "PPT_MEDIA_AV_STORAGE_API_URL",
    "http://127.0.0.1:9999/v1/internal/media/upload",
).strip()


# 媒体回滚删除接口（上传成功但后续转写失败时调用）。
PPT_MEDIA_AV_STORAGE_DELETE_API_URL: str = os.getenv(
    "PPT_MEDIA_AV_STORAGE_DELETE_API_URL",
    "http://127.0.0.1:9999/v1/internal/media/delete",
).strip()


# 媒体上传/删除请求超时（秒）。音视频体积大，比图片的 30 秒放宽。
PPT_MEDIA_AV_STORAGE_TIMEOUT: int = _get_int(
    "PPT_MEDIA_AV_STORAGE_TIMEOUT",
    120,
)


# 媒体上传最大尝试次数（含首次）；仅连接错误 / 超时 / 5xx / 429 会重试。
PPT_MEDIA_AV_STORAGE_MAX_ATTEMPTS: int = _get_int(
    "PPT_MEDIA_AV_STORAGE_MAX_ATTEMPTS",
    3,
)


# 媒体上传重试前等待秒数（第 n 次等待 = delay * backoff^(n-1)，backoff 固定 2）。
PPT_MEDIA_AV_STORAGE_RETRY_DELAY_SECONDS: float = _get_float(
    "PPT_MEDIA_AV_STORAGE_RETRY_DELAY_SECONDS",
    1.0,
)

