"""Storage 配置。"""

import os

from app.core.utils.env import _get_bool, _get_float, _get_int

__all__ = [
    "IMAGE_STORAGE_ENABLED",
    "IMAGE_STORAGE_API_URL",
    "IMAGE_STORAGE_AUTH_ENABLED",
    "INTERNAL_IMAGE_UPLOAD_TOKEN",
    "IMAGE_STORAGE_TIMEOUT",
    "IMAGE_STORAGE_MAX_BYTES",
    "IMAGE_STORAGE_MAX_ATTEMPTS",
    "IMAGE_STORAGE_RETRY_DELAY_SECONDS",
    "IMAGE_STORAGE_RETRY_BACKOFF",
    "IMAGE_UPLOAD_BEFORE_RECOGNIZE",
    "IMAGE_RECOGNIZE_MAX_ATTEMPTS",
    "IMAGE_RECOGNIZE_RETRY_DELAY_SECONDS",
    "IMAGE_RECOGNIZE_RETRY_BACKOFF",
    "IMAGE_STORAGE_DELETE_API_URL",
    "IMAGE_STORAGE_DELETE_MAX_ATTEMPTS",
    "IMAGE_STORAGE_DELETE_RETRY_DELAY_SECONDS",
    "IMAGE_STORAGE_DELETE_RETRY_BACKOFF",
    "IMAGE_ROLLBACK_ON_RECOGNIZE_FAILURE",
]

# ============ 图片存储（回传到 reemoon-ai-sys 的 MinIO）============
# 默认开启。启用时需提供 IMAGE_STORAGE_API_URL；
# 鉴权开启时还需提供 INTERNAL_IMAGE_UPLOAD_TOKEN。
IMAGE_STORAGE_ENABLED: bool = _get_bool('IMAGE_STORAGE_ENABLED', True)


# 不在代码里默认指向 127.0.0.1，避免解析器部署到独立容器或独立机器后，
# 请求被错误地发到解析器自身。
IMAGE_STORAGE_API_URL: str = os.getenv(
    'IMAGE_STORAGE_API_URL',
    'http://127.0.0.1:9999/v1/internal/images/upload',
).strip()


# 是否启用内部图片上传令牌鉴权。
# 必须与 reemoon-ai-sys 的 INTERNAL_IMAGE_UPLOAD_AUTH_ENABLED 保持一致。
IMAGE_STORAGE_AUTH_ENABLED: bool = _get_bool(
    'INTERNAL_IMAGE_UPLOAD_AUTH_ENABLED',
    True,
)


# 必须与 reemoon-ai-sys 的 INTERNAL_IMAGE_UPLOAD_TOKEN 相同。
INTERNAL_IMAGE_UPLOAD_TOKEN: str = os.getenv(
    'INTERNAL_IMAGE_UPLOAD_TOKEN',
    'fd1e0e2e3fedd2298a5d82090ab9e9d14b6439e8217412063512f292d495a118',
).strip()


# 请求超时，单位秒。
IMAGE_STORAGE_TIMEOUT: int = _get_int('IMAGE_STORAGE_TIMEOUT', 30)


# 本地预检查大小，避免把超大图片发到主服务。
IMAGE_STORAGE_MAX_BYTES: int = _get_int(
    'IMAGE_STORAGE_MAX_BYTES',
    20 * 1024 * 1024,
)


# 单张图片回传主服务的最大尝试次数（含首次）。
IMAGE_STORAGE_MAX_ATTEMPTS: int = _get_int('IMAGE_STORAGE_MAX_ATTEMPTS', 3)


# 首次重试前等待秒数。
IMAGE_STORAGE_RETRY_DELAY_SECONDS: float = _get_float('IMAGE_STORAGE_RETRY_DELAY_SECONDS', 1.0)


# 退避倍数：第 n 次等待 = delay * backoff^(n-1)。
IMAGE_STORAGE_RETRY_BACKOFF: float = _get_float('IMAGE_STORAGE_RETRY_BACKOFF', 2.0)


# 图片处理顺序：True = 先上传 MinIO 再跑 OCR/VLM；
# False = 保留旧的先识别后上传流程，用于一键回退。
IMAGE_UPLOAD_BEFORE_RECOGNIZE: bool = _get_bool(
    'IMAGE_UPLOAD_BEFORE_RECOGNIZE',
    True,
)


# 识别阶段外层重试：一次完整 OCR+VLM 算一次尝试，空结果也计入失败。
IMAGE_RECOGNIZE_MAX_ATTEMPTS: int = _get_int(
    'IMAGE_RECOGNIZE_MAX_ATTEMPTS',
    3,
)


IMAGE_RECOGNIZE_RETRY_DELAY_SECONDS: float = _get_float(
    'IMAGE_RECOGNIZE_RETRY_DELAY_SECONDS',
    1.0,
)


IMAGE_RECOGNIZE_RETRY_BACKOFF: float = _get_float(
    'IMAGE_RECOGNIZE_RETRY_BACKOFF',
    2.0,
)


# 主服务内部回滚删除接口。
IMAGE_STORAGE_DELETE_API_URL: str = os.getenv(
    'IMAGE_STORAGE_DELETE_API_URL',
    'http://127.0.0.1:9999/v1/internal/images/delete',
).strip()


# 回滚删除最大尝试次数（含首次）。
IMAGE_STORAGE_DELETE_MAX_ATTEMPTS: int = _get_int(
    'IMAGE_STORAGE_DELETE_MAX_ATTEMPTS',
    3,
)


IMAGE_STORAGE_DELETE_RETRY_DELAY_SECONDS: float = _get_float(
    'IMAGE_STORAGE_DELETE_RETRY_DELAY_SECONDS',
    1.0,
)


IMAGE_STORAGE_DELETE_RETRY_BACKOFF: float = _get_float(
    'IMAGE_STORAGE_DELETE_RETRY_BACKOFF',
    2.0,
)


# 是否在识别最终失败后回滚删除本次新上传的图片。
IMAGE_ROLLBACK_ON_RECOGNIZE_FAILURE: bool = _get_bool(
    'IMAGE_ROLLBACK_ON_RECOGNIZE_FAILURE',
    True,
)

