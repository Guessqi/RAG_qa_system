"""storage-service 运行配置：**全部走环境变量**，不读任何配置文件。

命名与兼容
----------
主名统一 ``STORAGE_*``；下面这几个沿用解析服务（以及原主服务）既有的名字作为
**兼容别名**，别名只在主名未设置（或为空白）时生效 —— 所以"只设一边"也能跑通：

===============================  ==========================================
主名                              兼容别名（沿用既有名字）
===============================  ==========================================
``STORAGE_AUTH_ENABLED``          ``INTERNAL_IMAGE_UPLOAD_AUTH_ENABLED``
``STORAGE_INTERNAL_TOKEN``        ``INTERNAL_IMAGE_UPLOAD_TOKEN``
``STORAGE_MAX_UPLOAD_BYTES``      ``IMAGE_STORAGE_MAX_BYTES``
``STORAGE_BACKEND_TIMEOUT_S``     ``IMAGE_STORAGE_TIMEOUT``
===============================  ==========================================

对齐来源（只读参考，语义以它为准）：
``services/parse-service/app/core/utils/config/storage_config.py``。

为什么是这个写法
----------------
控制台（console-service）的「开关」页用正则扫描源码里的
``_env_str/_env_bool/_env_int/_env_float`` 调用抽取变量名、类型、默认值，说明取紧邻
注释。所以这里保持"dataclass 字段 + ``from_env`` 里**一行一个**
``_env_*(source, "全名", *别名, default=...)``"的写法，不把变量名藏进字典或循环里。

pydantic 是**可选**的：装了就用它再过一遍形状，没装照样跑（保护性导入）。
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import StorageConfigError

# --------------------------------------------------------------------------- #
# 常量
# --------------------------------------------------------------------------- #
PROJECT_ROOT = Path(__file__).resolve().parent.parent
"""本服务根目录（``services/storage-service``）；本地后端默认落盘目录的基准。"""

SERVICE_NAME = "ingest-storage-service"
VERSION = "0.1.0"

DEFAULT_PORT = 10020
DEFAULT_UPLOAD_PATH = "/v1/internal/images/upload"
DEFAULT_DELETE_PATH = "/v1/internal/images/delete"
DEFAULT_DOWNLOAD_PATH = "/v1/internal/objects/download"
DEFAULT_KEY_TEMPLATE = "images/{document_id}/{sha256}{suffix}"
"""``purpose`` 缺省（或 ``image``）时的键模板 —— **解析器的老路径，逐字节不变**。"""

DEFAULT_DOCUMENT_KEY_TEMPLATE = "documents/{document_id}/{sha256}{suffix}"
"""``purpose=document`` 时的键模板 —— 控制台上传的普通文档走这条路。"""

PURPOSE_IMAGE = "image"
PURPOSE_DOCUMENT = "document"
ALLOWED_PURPOSES = (PURPOSE_IMAGE, PURPOSE_DOCUMENT)
"""上传请求体里 ``purpose`` 的取值域；**不传**等价于 ``image``（老行为）。"""

ALLOWED_BACKENDS = ("local", "minio", "oss")

DEFAULT_INTERNAL_TOKEN = "fd1e0e2e3fedd2298a5d82090ab9e9d14b6439e8217412063512f292d495a118"
"""与解析服务 ``storage_config.py`` 里 ``INTERNAL_IMAGE_UPLOAD_TOKEN`` 的**硬编码默认值**一致。

⚠️ 这只是为了让"两边都不配 token"的开箱场景能跑通（解析服务零改动，它的默认值就是
这个）。**生产必须**改成环境变量注入并轮换，且两边必须是同一个值：

    # 本服务
    STORAGE_INTERNAL_TOKEN=<新随机值>
    # 解析服务（零改动，读它自己的名字）
    INTERNAL_IMAGE_UPLOAD_TOKEN=<同一个值>
"""

DEFAULT_MAX_UPLOAD_BYTES = 20 * 1024 * 1024
"""单次上传体积上限；默认对齐解析服务侧 ``IMAGE_STORAGE_MAX_BYTES`` 的 20 MB。"""

DEFAULT_BACKEND_TIMEOUT_S = 30.0
"""单次后端操作超时；默认对齐 ``IMAGE_STORAGE_TIMEOUT`` 的 30 秒。"""

DEFAULT_MINIO_BUCKET = "images"
DEFAULT_OSS_BUCKET = ""
DEFAULT_MINIO_REGION = "us-east-1"

_TRUTHY = frozenset({"1", "true", "yes", "y", "t", "on"})
_FALSY = frozenset({"0", "false", "no", "n", "f", "off"})

# 模板里允许的占位符（见 keys.py）。未知占位符在配置校验期就报错，不留到运行期。
TEMPLATE_PLACEHOLDERS = (
    "document_id",
    "sha256",
    "sha256_2",
    "sha256_8",
    "suffix",
    "ext",
    "filename",
    "stem",
    "source_type",
    "yyyy",
    "mm",
    "dd",
)


# --------------------------------------------------------------------------- #
# 环境变量读取原语（形态刻意保持"一行一个调用"，便于控制台正则抽取）
# --------------------------------------------------------------------------- #
def _env_str(env: Mapping[str, str], *names: str, default: str) -> str:
    """第一个**非空白**的名字胜出；全部未设置时返回 ``default``。

    空字符串按"未设置"处理：这样 ``INTERNAL_IMAGE_UPLOAD_TOKEN=``（很多 .env 里
    留空）不会把 token 变成空串，而是回落到默认值/别名。
    """
    for name in names:
        raw = env.get(name)
        if raw is not None and str(raw).strip() != "":
            return str(raw).strip()
    return default


def _env_raw(env: Mapping[str, str], *names: str) -> str | None:
    for name in names:
        raw = env.get(name)
        if raw is not None and str(raw).strip() != "":
            return str(raw).strip()
    return None


def _env_bool(env: Mapping[str, str], *names: str, default: bool) -> bool:
    raw = _env_raw(env, *names)
    if raw is None:
        return default
    text = raw.lower()
    if text in _TRUTHY:
        return True
    if text in _FALSY:
        return False
    return default


def _env_int(env: Mapping[str, str], *names: str, default: int) -> int:
    raw = _env_raw(env, *names)
    if raw is None:
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def _env_float(env: Mapping[str, str], *names: str, default: float) -> float:
    raw = _env_raw(env, *names)
    if raw is None:
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def _bad_bool(env: Mapping[str, str], *names: str) -> str | None:
    """返回第一个"看着像布尔但不是布尔"的原始值，用于给出可读的配置告警。"""
    raw = _env_raw(env, *names)
    if raw is None:
        return None
    text = raw.lower()
    if text in _TRUTHY or text in _FALSY:
        return None
    return raw


def _bad_number(env: Mapping[str, str], *names: str, integer: bool) -> str | None:
    raw = _env_raw(env, *names)
    if raw is None:
        return None
    try:
        int(raw) if integer else float(raw)
        return None
    except (TypeError, ValueError):
        return raw


def _raw_env_warnings(env: Mapping[str, str]) -> tuple[str, ...]:
    """收集"配了但解析不了、被静默按默认值处理"的环境变量（可读文案）。"""
    warnings: list[str] = []
    for bool_names in (
        ("STORAGE_AUTH_ENABLED", "INTERNAL_IMAGE_UPLOAD_AUTH_ENABLED"),
        ("STORAGE_DEDUP",),
        ("STORAGE_MINIO_SECURE",),
        ("STORAGE_MINIO_PATH_STYLE",),
        ("STORAGE_OSS_SECURE",),
        ("STORAGE_OSS_S3_COMPATIBLE",),
        ("STORAGE_OSS_PATH_STYLE",),
    ):
        bad = _bad_bool(env, *bool_names)
        if bad is not None:
            warnings.append(
                f"{bool_names[0]}={bad!r} 不是合法布尔值（true/false/1/0/yes/no），已按默认值处理"
            )
    for number_names, integer in (
        (("STORAGE_PORT",), True),
        (("STORAGE_MAX_UPLOAD_BYTES", "IMAGE_STORAGE_MAX_BYTES"), True),
        (("STORAGE_BACKEND_TIMEOUT_S", "IMAGE_STORAGE_TIMEOUT"), False),
    ):
        bad = _bad_number(env, *number_names, integer=integer)
        if bad is not None:
            warnings.append(
                f"{number_names[0]}={bad!r} 不是合法"
                f"{'整数' if integer else '数字'}，已按默认值处理"
            )
    return tuple(warnings)


def resolve_purpose(value: str | None) -> str | None:
    """归一化上传请求体的 ``purpose``：返回 ``"image"`` / ``"document"``，未知取值返回 ``None``。

    * ``None`` / 空串 → ``"image"``（**不传 = 老行为**，解析器那条路一个字都不变）；
    * 大小写不敏感（``DOCUMENT`` 也认），首尾空白忽略；
    * 其它取值 → ``None``，由 ``StorageService.upload`` 映射成 ``400 invalid_purpose``。

    注意：``None``（字段缺失）与 ``""``（字段存在但为空）在这个函数里等价 —— 这正是
    "不传 purpose 时行为与现在逐字节等价"的实现方式。
    """
    text = str(value or "").strip().lower()
    if not text:
        return PURPOSE_IMAGE
    return text if text in ALLOWED_PURPOSES else None


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Settings:
    """storage-service 的全部可调参数（构造后只读）。

    字段说明刻意写成**紧邻的 ``#`` 注释**（而不是字段下方的字符串字面量）：控制台的
    「开关」页就是从这类注释里抽说明文字的，写成 docstring 它读不到。
    """

    # 存储后端：local | minio | oss。
    backend: str = "local"

    # 监听地址。
    host: str = "0.0.0.0"

    # 监听端口，默认 10020。
    port: int = DEFAULT_PORT

    # 上传路由（解析器侧 IMAGE_STORAGE_API_URL 的 path 部分）。
    upload_path: str = DEFAULT_UPLOAD_PATH

    # 回滚删除路由（解析器侧 IMAGE_STORAGE_DELETE_API_URL 的 path 部分）。
    delete_path: str = DEFAULT_DELETE_PATH

    # 下载路由：按对象键把原始字节流式读回（控制台/运维用；分片流式，不整块进内存）。
    download_path: str = DEFAULT_DOWNLOAD_PATH

    # 是否校验 X-Internal-Token；必须与解析服务同名开关一致。
    auth_enabled: bool = True

    # 内部令牌；不匹配即 401（见 errors.py 与 API.md 的失败面约定）。
    internal_token: str = DEFAULT_INTERNAL_TOKEN

    # 同键同内容时是否复用已有对象（决定 object_created / object_existed）。
    dedup: bool = True

    # 对象键模板，可用占位符见 TEMPLATE_PLACEHOLDERS。
    key_template: str = DEFAULT_KEY_TEMPLATE

    # purpose=document（控制台上传的普通文档）用的对象键模板；不传 purpose 时不受影响。
    document_key_template: str = DEFAULT_DOCUMENT_KEY_TEMPLATE

    # 单次上传体积上限（字节）；超过即 413。
    max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES

    # 单次后端操作超时（秒）。
    backend_timeout_s: float = DEFAULT_BACKEND_TIMEOUT_S

    # 本地后端落盘根目录。
    local_root: str = str(PROJECT_ROOT / ".storage")

    # 本地后端生成可访问 URL 用的前缀；留空则响应里的 url 为空串。
    local_url_prefix: str = ""

    # MinIO/S3 端点，可带 scheme，例如 127.0.0.1:9000 或 https://s3.example.com。
    minio_endpoint: str = ""

    # S3 Access Key。
    minio_access_key: str = ""

    # S3 Secret Key。
    minio_secret_key: str = ""

    # S3 桶名（响应里的逻辑桶名就是它）。
    minio_bucket: str = DEFAULT_MINIO_BUCKET

    # 是否用 https（端点自带 scheme 时以端点为准）。
    minio_secure: bool = False

    # SigV4 签名区域（MinIO 默认 us-east-1）。
    minio_region: str = DEFAULT_MINIO_REGION

    # True=path-style（/bucket/key）；False=virtual-host（bucket.host/key）。
    minio_path_style: bool = True

    # 对象键前缀，会拼在 key_template 结果之前。
    minio_prefix: str = ""

    # OSS 端点，例如 oss-cn-hangzhou.aliyuncs.com（bucket 走子域）。
    oss_endpoint: str = ""

    # OSS AccessKeyId。
    oss_access_key_id: str = ""

    # OSS AccessKeySecret。
    oss_access_key_secret: str = ""

    # OSS 桶名。
    oss_bucket: str = DEFAULT_OSS_BUCKET

    # 对象键前缀。
    oss_prefix: str = ""

    # 是否用 https（OSS 默认 https）。
    oss_secure: bool = True

    # True=该端点兼容 S3（复用 minio 的 SigV4 实现）；False=用 OSS 原生签名。
    oss_s3_compatible: bool = False

    # 仅 S3 兼容模式用：SigV4 签名区域（OSS 原生签名没有区域概念）。
    oss_region: str = DEFAULT_MINIO_REGION

    # 仅 S3 兼容模式用：True=path-style；False=virtual-host。
    oss_path_style: bool = True

    # 读环境变量时收集到的原始文本告警（例如 STORAGE_PORT=abc 被按默认值处理）；
    # 由 from_env 填充、由 problems() 一并报告 —— 这类输入会被静默按默认值处理，
    # 必须让运维看得见，否则"配了但不生效"最难查。
    env_warnings: tuple[str, ...] = ()

    # ------------------------------------------------------------------ #
    # 派生
    # ------------------------------------------------------------------ #
    @property
    def local_root_path(self) -> Path:
        """本地落盘根目录的绝对 Path（相对路径按服务根目录解析）。"""
        root = Path(self.local_root).expanduser()
        if not root.is_absolute():
            root = PROJECT_ROOT / root
        return root

    def url_for_key(self, key: str) -> str:
        """本地后端按 ``STORAGE_LOCAL_URL_PREFIX`` 生成 URL；未配置时返回空串。"""
        prefix = self.local_url_prefix.strip().rstrip("/")
        if not prefix:
            return ""
        return f"{prefix}/{key.lstrip('/')}"

    def template_for_purpose(self, purpose: str = "") -> str:
        """按上传意图选对象键模板。

        * 空 / ``image`` → ``STORAGE_KEY_TEMPLATE``（``images/...``）——**解析器那条路，
          行为与现在逐字节等价**；
        * ``document`` → ``STORAGE_DOCUMENT_KEY_TEMPLATE``（``documents/...``）。

        未知取值不该走到这里（``StorageService.upload`` 会先报 400），此处保守回落到
        ``STORAGE_KEY_TEMPLATE``，绝不让"没见过的 purpose"生成一个预期之外的前缀。
        """
        return self.document_key_template if purpose == PURPOSE_DOCUMENT else self.key_template

    # ------------------------------------------------------------------ #
    # 校验
    # ------------------------------------------------------------------ #
    def backend_problems(self) -> list[str]:
        """当前所选后端的必填项检查；返回**可读**的问题清单（空 = 没问题）。"""
        problems: list[str] = []
        backend = (self.backend or "").strip().lower()

        if backend == "local":
            if not str(self.local_root).strip():
                problems.append("STORAGE_LOCAL_ROOT 为空；本地后端需要一个落盘根目录")
        elif backend == "minio":
            missing: list[str] = []
            if not self.minio_endpoint.strip():
                missing.append("STORAGE_MINIO_ENDPOINT")
            if not self.minio_access_key.strip():
                missing.append("STORAGE_MINIO_ACCESS_KEY")
            if not self.minio_secret_key.strip():
                missing.append("STORAGE_MINIO_SECRET_KEY")
            if not self.minio_bucket.strip():
                missing.append("STORAGE_MINIO_BUCKET")
            if missing:
                problems.append(
                    "STORAGE_BACKEND=minio 缺少必填配置：" + "、".join(missing)
                )
        elif backend == "oss":
            if self.oss_s3_compatible:
                missing = []
                if not self.oss_endpoint.strip():
                    missing.append("STORAGE_OSS_ENDPOINT")
                if not self.oss_access_key_id.strip():
                    missing.append("STORAGE_OSS_ACCESS_KEY_ID")
                if not self.oss_access_key_secret.strip():
                    missing.append("STORAGE_OSS_ACCESS_KEY_SECRET")
                if not self.oss_bucket.strip():
                    missing.append("STORAGE_OSS_BUCKET")
                if missing:
                    problems.append(
                        "STORAGE_BACKEND=oss 且 STORAGE_OSS_S3_COMPATIBLE=true 时缺少必填配置："
                        + "、".join(missing)
                    )
            else:
                missing = []
                if not self.oss_endpoint.strip():
                    missing.append("STORAGE_OSS_ENDPOINT")
                if not self.oss_access_key_id.strip():
                    missing.append("STORAGE_OSS_ACCESS_KEY_ID")
                if not self.oss_access_key_secret.strip():
                    missing.append("STORAGE_OSS_ACCESS_KEY_SECRET")
                if not self.oss_bucket.strip():
                    missing.append("STORAGE_OSS_BUCKET")
                if missing:
                    problems.append(
                        "STORAGE_BACKEND=oss 缺少必填配置：" + "、".join(missing)
                    )
        return problems

    def problems(self, env: Mapping[str, str] | None = None) -> list[str]:
        """全量配置校验；返回可读问题清单（空 = 可以启动）。

        包含 ``from_env`` 收集到的**原始文本告警**（``env_warnings``）：那些"看着像
        布尔/数字但解析不了"的输入会被静默按默认值处理，必须让运维看得见。
        传 ``env`` 只会再多检查一遍当前进程环境里的原始值（一般不需要 —— 建
        ``Settings`` 时已经收过一次）。
        """
        problems: list[str] = list(self.env_warnings)
        backend = (self.backend or "").strip().lower()
        if backend not in ALLOWED_BACKENDS:
            problems.append(
                f"STORAGE_BACKEND={self.backend!r} 不是受支持的后端；"
                f"可选：{', '.join(ALLOWED_BACKENDS)}"
            )
        if not (1 <= int(self.port) <= 65535):
            problems.append(f"STORAGE_PORT={self.port} 超出 1-65535")
        if int(self.max_upload_bytes) <= 0:
            problems.append(
                f"STORAGE_MAX_UPLOAD_BYTES={self.max_upload_bytes} 必须为正数（0 会让所有上传被拒）"
            )
        if float(self.backend_timeout_s) <= 0:
            problems.append(f"STORAGE_BACKEND_TIMEOUT_S={self.backend_timeout_s} 必须为正数")
        if not self.upload_path.startswith("/"):
            problems.append(f"STORAGE_UPLOAD_PATH={self.upload_path!r} 必须以 / 开头")
        if not self.delete_path.startswith("/"):
            problems.append(f"STORAGE_DELETE_PATH={self.delete_path!r} 必须以 / 开头")
        if not self.download_path.startswith("/"):
            problems.append(f"STORAGE_DOWNLOAD_PATH={self.download_path!r} 必须以 / 开头")
        problems.extend(_template_problems(self.key_template))
        problems.extend(
            _template_problems(
                self.document_key_template, name="STORAGE_DOCUMENT_KEY_TEMPLATE"
            )
        )
        if self.auth_enabled and not self.internal_token.strip():
            problems.append(
                "STORAGE_AUTH_ENABLED=true 但 STORAGE_INTERNAL_TOKEN 为空；"
                "请设置令牌，或设 STORAGE_AUTH_ENABLED=false（不推荐）"
            )
        problems.extend(self.backend_problems())

        if env is not None:
            for warning in _raw_env_warnings(env):
                if warning not in problems:
                    problems.append(warning)
        return problems

    def require_backend(self) -> None:
        """后端不可用时抛 ``StorageConfigError``（消息面向运维，点名环境变量）。"""
        backend = (self.backend or "").strip().lower()
        if backend not in ALLOWED_BACKENDS:
            raise StorageConfigError(
                f"STORAGE_BACKEND={self.backend!r} 不是受支持的后端；"
                f"可选：{', '.join(ALLOWED_BACKENDS)}"
            )
        problems = self.backend_problems()
        if problems:
            raise StorageConfigError(
                "；".join(problems) + "。请设置对应环境变量后重启（或改用 STORAGE_BACKEND=local）"
            )

    # ------------------------------------------------------------------ #
    # 描述
    # ------------------------------------------------------------------ #
    def as_payload(self) -> dict[str, Any]:
        """原始取值（含密钥），仅供本地校验/落盘，**不要**直接进 HTTP 响应。"""
        return {
            "backend": self.backend,
            "host": self.host,
            "port": int(self.port),
            "upload_path": self.upload_path,
            "delete_path": self.delete_path,
            "download_path": self.download_path,
            "auth_enabled": bool(self.auth_enabled),
            "dedup": bool(self.dedup),
            "key_template": self.key_template,
            "document_key_template": self.document_key_template,
            "max_upload_bytes": int(self.max_upload_bytes),
            "backend_timeout_s": float(self.backend_timeout_s),
            "local_root": str(self.local_root),
            "local_url_prefix": self.local_url_prefix,
            "minio_endpoint": self.minio_endpoint,
            "minio_access_key": self.minio_access_key,
            "minio_secret_key": self.minio_secret_key,
            "minio_bucket": self.minio_bucket,
            "minio_secure": bool(self.minio_secure),
            "minio_region": self.minio_region,
            "minio_path_style": bool(self.minio_path_style),
            "minio_prefix": self.minio_prefix,
            "oss_endpoint": self.oss_endpoint,
            "oss_access_key_id": self.oss_access_key_id,
            "oss_access_key_secret": self.oss_access_key_secret,
            "oss_bucket": self.oss_bucket,
            "oss_prefix": self.oss_prefix,
            "oss_secure": bool(self.oss_secure),
            "oss_s3_compatible": bool(self.oss_s3_compatible),
            "oss_region": self.oss_region,
            "oss_path_style": bool(self.oss_path_style),
        }

    def describe(self) -> dict[str, Any]:
        """给 ``/health`` 用的描述：密钥**只露出是否已配置**，绝不回显。"""
        return {
            "backend": self.backend,
            "host": self.host,
            "port": int(self.port),
            "upload_path": self.upload_path,
            "delete_path": self.delete_path,
            "download_path": self.download_path,
            "auth_enabled": bool(self.auth_enabled),
            "token_configured": bool(self.internal_token.strip()),
            "dedup": bool(self.dedup),
            "key_template": self.key_template,
            "document_key_template": self.document_key_template,
            "max_upload_bytes": int(self.max_upload_bytes),
            "backend_timeout_s": float(self.backend_timeout_s),
            "config_warnings": list(self.env_warnings),
            "local_root": str(self.local_root_path),
            "local_url_prefix": self.local_url_prefix,
            "minio": {
                "endpoint": self.minio_endpoint,
                "bucket": self.minio_bucket,
                "secure": bool(self.minio_secure),
                "region": self.minio_region,
                "path_style": bool(self.minio_path_style),
                "prefix": self.minio_prefix,
                "access_key_configured": bool(self.minio_access_key.strip()),
                "secret_key_configured": bool(self.minio_secret_key.strip()),
            },
            "oss": {
                "endpoint": self.oss_endpoint,
                "bucket": self.oss_bucket,
                "prefix": self.oss_prefix,
                "secure": bool(self.oss_secure),
                "s3_compatible": bool(self.oss_s3_compatible),
                "region": self.oss_region,
                "path_style": bool(self.oss_path_style),
                "access_key_id_configured": bool(self.oss_access_key_id.strip()),
                "access_key_secret_configured": bool(self.oss_access_key_secret.strip()),
            },
        }

    # ------------------------------------------------------------------ #
    # 环境变量
    # ------------------------------------------------------------------ #
    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        """从环境变量构造配置（默认读 ``os.environ``）。

        环境变量一览（``alias`` 见模块 docstring）::

            STORAGE_BACKEND          local | minio | oss      默认 local
            STORAGE_HOST             默认 0.0.0.0
            STORAGE_PORT             默认 10020
            STORAGE_UPLOAD_PATH      默认 /v1/internal/images/upload
            STORAGE_DELETE_PATH      默认 /v1/internal/images/delete
            STORAGE_DOWNLOAD_PATH    默认 /v1/internal/objects/download
            STORAGE_AUTH_ENABLED     默认 true（别名 INTERNAL_IMAGE_UPLOAD_AUTH_ENABLED）
            STORAGE_INTERNAL_TOKEN   默认同解析服务的硬编码默认值（别名 INTERNAL_IMAGE_UPLOAD_TOKEN）
            STORAGE_DEDUP            默认 true
            STORAGE_KEY_TEMPLATE     默认 images/{document_id}/{sha256}{suffix}
            STORAGE_DOCUMENT_KEY_TEMPLATE
                                     默认 documents/{document_id}/{sha256}{suffix}（purpose=document）
            STORAGE_MAX_UPLOAD_BYTES 默认 20MB（别名 IMAGE_STORAGE_MAX_BYTES）
            STORAGE_BACKEND_TIMEOUT_S 默认 30（别名 IMAGE_STORAGE_TIMEOUT）
            STORAGE_LOCAL_ROOT       默认 <服务根>/.storage
            STORAGE_LOCAL_URL_PREFIX 默认空
            STORAGE_MINIO_ENDPOINT / _ACCESS_KEY / _SECRET_KEY / _BUCKET / _SECURE / _REGION / _PATH_STYLE / _PREFIX
            STORAGE_OSS_ENDPOINT / _ACCESS_KEY_ID / _ACCESS_KEY_SECRET / _BUCKET / _PREFIX / _SECURE / _S3_COMPATIBLE
        """
        source: Mapping[str, str] = os.environ if env is None else env
        return cls(
            backend=_env_str(source, "STORAGE_BACKEND", default="local").lower(),
            host=_env_str(source, "STORAGE_HOST", default="0.0.0.0"),
            port=_env_int(source, "STORAGE_PORT", default=DEFAULT_PORT),
            upload_path=_env_str(
                source, "STORAGE_UPLOAD_PATH", default=DEFAULT_UPLOAD_PATH
            ),
            delete_path=_env_str(
                source, "STORAGE_DELETE_PATH", default=DEFAULT_DELETE_PATH
            ),
            download_path=_env_str(
                source, "STORAGE_DOWNLOAD_PATH", default=DEFAULT_DOWNLOAD_PATH
            ),
            auth_enabled=_env_bool(
                source,
                "STORAGE_AUTH_ENABLED",
                "INTERNAL_IMAGE_UPLOAD_AUTH_ENABLED",
                default=True,
            ),
            internal_token=_env_str(
                source,
                "STORAGE_INTERNAL_TOKEN",
                "INTERNAL_IMAGE_UPLOAD_TOKEN",
                default=DEFAULT_INTERNAL_TOKEN,
            ),
            dedup=_env_bool(source, "STORAGE_DEDUP", default=True),
            key_template=_env_str(
                source, "STORAGE_KEY_TEMPLATE", default=DEFAULT_KEY_TEMPLATE
            ),
            document_key_template=_env_str(
                source,
                "STORAGE_DOCUMENT_KEY_TEMPLATE",
                default=DEFAULT_DOCUMENT_KEY_TEMPLATE,
            ),
            max_upload_bytes=_env_int(
                source,
                "STORAGE_MAX_UPLOAD_BYTES",
                "IMAGE_STORAGE_MAX_BYTES",
                default=DEFAULT_MAX_UPLOAD_BYTES,
            ),
            backend_timeout_s=_env_float(
                source,
                "STORAGE_BACKEND_TIMEOUT_S",
                "IMAGE_STORAGE_TIMEOUT",
                default=DEFAULT_BACKEND_TIMEOUT_S,
            ),
            local_root=_env_str(
                source, "STORAGE_LOCAL_ROOT", default=str(PROJECT_ROOT / ".storage")
            ),
            local_url_prefix=_env_str(
                source, "STORAGE_LOCAL_URL_PREFIX", default=""
            ),
            minio_endpoint=_env_str(source, "STORAGE_MINIO_ENDPOINT", default=""),
            minio_access_key=_env_str(source, "STORAGE_MINIO_ACCESS_KEY", default=""),
            minio_secret_key=_env_str(source, "STORAGE_MINIO_SECRET_KEY", default=""),
            minio_bucket=_env_str(
                source, "STORAGE_MINIO_BUCKET", default=DEFAULT_MINIO_BUCKET
            ),
            minio_secure=_env_bool(source, "STORAGE_MINIO_SECURE", default=False),
            minio_region=_env_str(
                source, "STORAGE_MINIO_REGION", default=DEFAULT_MINIO_REGION
            ),
            minio_path_style=_env_bool(
                source, "STORAGE_MINIO_PATH_STYLE", default=True
            ),
            minio_prefix=_env_str(source, "STORAGE_MINIO_PREFIX", default=""),
            oss_endpoint=_env_str(source, "STORAGE_OSS_ENDPOINT", default=""),
            oss_access_key_id=_env_str(
                source, "STORAGE_OSS_ACCESS_KEY_ID", default=""
            ),
            oss_access_key_secret=_env_str(
                source, "STORAGE_OSS_ACCESS_KEY_SECRET", default=""
            ),
            oss_bucket=_env_str(
                source, "STORAGE_OSS_BUCKET", default=DEFAULT_OSS_BUCKET
            ),
            oss_prefix=_env_str(source, "STORAGE_OSS_PREFIX", default=""),
            oss_secure=_env_bool(source, "STORAGE_OSS_SECURE", default=True),
            oss_s3_compatible=_env_bool(
                source, "STORAGE_OSS_S3_COMPATIBLE", default=False
            ),
            oss_region=_env_str(
                source, "STORAGE_OSS_REGION", default=DEFAULT_MINIO_REGION
            ),
            oss_path_style=_env_bool(
                source, "STORAGE_OSS_PATH_STYLE", default=True
            ),
            env_warnings=_raw_env_warnings(source),
        )


def _template_problems(template: str, *, name: str = "STORAGE_KEY_TEMPLATE") -> list[str]:
    """静态检查键模板：未知占位符 / 绝对路径 / 穿越片段。

    ``name`` 用来在报错里点名**是哪一个**模板（``STORAGE_KEY_TEMPLATE`` 或
    ``STORAGE_DOCUMENT_KEY_TEMPLATE``）—— 两个模板的规则完全一样，只是变量名不同。
    """
    problems: list[str] = []
    text = str(template or "")
    if not text.strip():
        return [f"{name} 为空；必须能生成对象键"]
    for placeholder in re.findall(r"\{([^{}]*)\}", text):
        if placeholder not in TEMPLATE_PLACEHOLDERS:
            problems.append(
                f"{name} 含未知占位符 {{{placeholder}}}；"
                f"可用：{', '.join(TEMPLATE_PLACEHOLDERS)}"
            )
    if text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        problems.append(
            f"{name}={text!r} 是绝对路径；对象键必须是相对键（切后端时形态才一致）"
        )
    if ".." in text.replace("{", "").replace("}", ""):
        problems.append(f"{name}={text!r} 含 '..'，拒绝生成可能穿越的键")
    return problems


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """读环境变量并构造 ``Settings``（不做校验，校验见 ``check_config``）。"""
    return Settings.from_env(env)


def check_config(settings: Settings, env: Mapping[str, str] | None = None) -> list[str]:
    """启动前自检：返回可读问题清单（空 = 可以启动）。"""
    return settings.problems(env)


# --------------------------------------------------------------------------- #
# 可选：pydantic 形状校验（没装也能跑）
# --------------------------------------------------------------------------- #
def pydantic_available() -> bool:
    """本机是否装了 pydantic（可选依赖，不影响主流程）。"""
    try:
        import pydantic  # noqa: F401
    except Exception:  # noqa: BLE001 - 任何导入失败都当成"没装"
        return False
    return True


def validate_payload(payload: Mapping[str, Any]) -> list[str]:
    """手写校验 +（若装了 pydantic）额外形状校验，返回可读问题清单。"""
    problems: list[str] = []
    if payload.get("backend") not in ALLOWED_BACKENDS:
        problems.append(f"backend={payload.get('backend')!r} 不是受支持的后端")
    for key, expected, is_int in (
        ("port", int, True),
        ("max_upload_bytes", int, True),
        ("auth_enabled", bool, False),
        ("dedup", bool, False),
    ):
        value = payload.get(key)
        type_ok = isinstance(value, expected) and not (is_int and isinstance(value, bool))
        if not type_ok:
            problems.append(f"{key}={value!r} 类型不是 {expected.__name__}")
    if pydantic_available():
        try:
            from pydantic import BaseModel, ConfigDict

            class _SettingsShape(BaseModel):
                model_config = ConfigDict(extra="forbid", frozen=True)

                backend: str
                host: str
                port: int
                upload_path: str
                delete_path: str
                download_path: str
                auth_enabled: bool
                dedup: bool
                key_template: str
                document_key_template: str
                max_upload_bytes: int
                backend_timeout_s: float
                local_root: str
                local_url_prefix: str
                minio_endpoint: str
                minio_access_key: str
                minio_secret_key: str
                minio_bucket: str
                minio_secure: bool
                minio_region: str
                minio_path_style: bool
                minio_prefix: str
                oss_endpoint: str
                oss_access_key_id: str
                oss_access_key_secret: str
                oss_bucket: str
                oss_prefix: str
                oss_secure: bool
                oss_s3_compatible: bool
                oss_region: str
                oss_path_style: bool

            _SettingsShape(**dict(payload))
        except Exception as ex:  # noqa: BLE001 - pydantic 的校验失败也要变成可读问题
            problems.append(f"pydantic 形状校验未通过：{type(ex).__name__}: {ex}")
    return problems


__all__ = [
    "ALLOWED_BACKENDS",
    "ALLOWED_PURPOSES",
    "DEFAULT_BACKEND_TIMEOUT_S",
    "DEFAULT_DELETE_PATH",
    "DEFAULT_DOCUMENT_KEY_TEMPLATE",
    "DEFAULT_DOWNLOAD_PATH",
    "DEFAULT_INTERNAL_TOKEN",
    "DEFAULT_KEY_TEMPLATE",
    "DEFAULT_MAX_UPLOAD_BYTES",
    "DEFAULT_PORT",
    "DEFAULT_UPLOAD_PATH",
    "PROJECT_ROOT",
    "PURPOSE_DOCUMENT",
    "PURPOSE_IMAGE",
    "SERVICE_NAME",
    "Settings",
    "TEMPLATE_PLACEHOLDERS",
    "VERSION",
    "check_config",
    "load_settings",
    "pydantic_available",
    "resolve_purpose",
    "validate_payload",
]
