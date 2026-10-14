"""filter-service 的运行配置：全部来自环境变量，前缀 ``INGEST_FILTER_``。

设计约束：
    * 本模块只依赖 stdlib + pydantic，因此 domain 层可以安全导入它；
    * 配置项默认值 = 源码默认值 + 默认生产链路（``chunk_index_mode="parser_element_id"``、
      table 新链路开启）的实际参数，逐项注明来源行号；
    * **截断默认关闭**（``max_text_length = None``）：截断的权威实现是 chunk-service
      （它掌握 per-collection 的 ``fail_on_truncate`` 差异）。filter-service 提前静默
      截断会掩盖 chunk-service 的硬失败语义，因此改为 opt-in。详见 ``FilterSettings``
      的类 docstring 与 README。
"""

from __future__ import annotations

import os
from functools import lru_cache
from typing import Iterable

from pydantic import BaseModel, Field

from .domain.constants import DEFAULT_MAX_TEXT_LENGTH

ENV_PREFIX = "INGEST_FILTER_"

# 共享契约里 filter 阶段分配的默认端口（ingest_contracts/transport.py:27-32）
DEFAULT_FILTER_PORT = 10002

_TRUTHY = {"1", "true", "yes", "y", "t", "on"}


def _env_raw(name: str) -> str | None:
    value = os.environ.get(f"{ENV_PREFIX}{name}")
    if value is None:
        return None
    value = value.strip()
    return value or None


def _env_str(name: str, default: str) -> str:
    value = _env_raw(name)
    return value if value is not None else default


def _env_int(name: str, default: int) -> int:
    value = _env_raw(name)
    if value is None:
        return default
    try:
        return int(value)
    except ValueError:
        return default


def _env_optional_int(
    name: str,
    default: int | None,
    *,
    legacy_name: str | None = None,
) -> int | None:
    """读一个"可关闭"的整数配置：空串 / ``-`` / ``none`` / ``off`` / ``0`` → ``None``（关闭）。

    同时兼容历史变量名（``legacy_name``）：新名字优先，未设置时回落到旧名字，
    保证已经写了 ``INGEST_FILTER_MAX_TEXT_LENGTH`` 的部署不会报错。
    """
    raw = _env_raw(name)
    if raw is None and legacy_name:
        raw = _env_raw(legacy_name)
    if raw is None:
        return default
    if raw.strip().lower() in {"", "-", "none", "off", "null"}:
        return None
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else None


def _env_bool(name: str, default: bool) -> bool:
    value = _env_raw(name)
    if value is None:
        return default
    return value.strip().lower() in _TRUTHY


def _env_list(name: str, default: Iterable[str]) -> tuple[str, ...]:
    """逗号分隔 → 小写去空元组；显式设为 ``-`` / 空串表示"清空"。"""
    value = os.environ.get(f"{ENV_PREFIX}{name}")
    if value is None:
        return tuple(default)
    value = value.strip()
    if value in {"", "-"}:
        return ()
    return tuple(
        item.strip().lower() for item in value.split(",") if item.strip()
    )


class FilterSettings(BaseModel):
    """过滤服务的全部可调参数。

    **关于截断（重要）**：本服务默认 ``text_max_length = None``，即**不截断**。

    截断的**权威实现是 chunk-service**：只有它知道 per-collection 的
    ``fail_on_truncate`` 差异（单体语义：text/code 静默截断到 1200；
    image / table 旧链路 / ``parser_element_id`` 模式**超限直接拒绝**）。
    filter 阶段跑在 chunk 阶段**之前**，如果在这里静默截断，就会把
    "本该整篇失败"的脏数据悄悄变成"截断后照常入库"——这是必须避免的。

    因此：
      * ``text_max_length = None`` / ``0``（默认）→ filter 完全不截断，
        ``FilterStats.truncated`` 恒为 0；
      * ``text_max_length > 0``（显式开启，如 1200）→ 恢复本服务的截断能力，
        供"独立使用 filter-service / 只要清洗"的场景；
      * ``fail_on_truncate = True`` 且 ``text_max_length`` 未设置时 →
        **只拒绝不截断**，阈值回落到 ``TextTruncator.MAX_TEXT_LENGTH``（1200），
        保持"超限抛错"的原有语义。

    清洗（``TextCleaner``）保持默认开启：它是幂等的，chunk-service 里还会再跑
    一遍，两遍结果相同。
    """

    model_config = {"frozen": True}

    service_name: str = "filter-service"
    version: str = "0.1.0"

    # ---- HTTP ----
    host: str = "0.0.0.0"
    port: int = DEFAULT_FILTER_PORT

    # ---- TextCleaner ----
    # 源类没有按 content_type 跳过清洗的开关，只靠 _is_code_block。
    # 但入库侧 ingest_file.py:860-868 对 "解析侧已切片的 code" 显式**不挂 TextCleaner**
    # （保留缩进），所以这里默认把 code 排除，等价于该分支。
    skip_clean_content_types: tuple[str, ...] = Field(default=("code",))

    # ---- TextTruncator（text_cleaner.py:11-18）----
    # ⚠️ 默认 None = **不截断**（见类 docstring）。环境变量：
    # INGEST_FILTER_TEXT_MAX_LENGTH（旧名 INGEST_FILTER_MAX_TEXT_LENGTH 仍兼容）。
    # 兼容旧行为：显式传 1200 仍然照常工作（后向兼容，不会报错）。
    max_text_length: int | None = Field(default=None)
    # 类默认 False。True 时：有截断上限 → 超限抛错；无截断上限 → 只拒绝不截断
    # （阈值 = TextTruncator.MAX_TEXT_LENGTH = 1200），对齐
    # ingest_file.py:1184-1188 的 fail_on_truncate=True 语义。
    fail_on_truncate: bool = False
    # 额外的"按类型抛错"名单：命中即对该 content_type 抛错（对齐
    # ingest_file.py:1152-1156 对 image 的 fail_on_truncate=True）。
    fail_on_truncate_content_types: tuple[str, ...] = Field(default=())
    # 仅在**显式开启截断**（max_text_length > 0）时生效：
    # 对齐 ingest_file.py:1126-1127，table 新链路完全不截断，所以默认跳过 table。
    skip_truncate_content_types: tuple[str, ...] = Field(default=("table",))

    @property
    def truncation_enabled(self) -> bool:
        """是否开启静默截断（显式配置了 ``text_max_length`` > 0）。"""
        return self.max_text_length is not None and self.max_text_length > 0

    @property
    def truncation_rejection_enabled(self) -> bool:
        """是否需要"超限拒绝"（与是否静默截断无关）。"""
        return bool(self.fail_on_truncate or self.fail_on_truncate_content_types)

    @property
    def effective_truncate_limit(self) -> int:
        """实际使用的上限：显式配置优先，否则回落到 ``TextTruncator.MAX_TEXT_LENGTH``。"""
        if self.truncation_enabled:
            return int(self.max_text_length)  # type: ignore[arg-type]
        return DEFAULT_MAX_TEXT_LENGTH


    # ---- 表格硬校验 ----
    # False → 只产出 Warning_；True → 丢弃该元素并计入 FilterStats.rejected
    reject_on_table_validation_error: bool = False
    # 硬校验 3（一进一出）不成立时抛 RuntimeError，与源实现一致
    strict_table_batch: bool = True

    @classmethod
    def from_env(cls) -> "FilterSettings":
        """从 ``INGEST_FILTER_*`` 环境变量构造；未设置的项沿用类默认值。"""
        defaults = cls()
        return cls(
            service_name=_env_str("SERVICE_NAME", defaults.service_name),
            version=_env_str("VERSION", defaults.version),
            host=_env_str("HOST", defaults.host),
            port=_env_int("PORT", defaults.port),
            skip_clean_content_types=_env_list(
                "SKIP_CLEAN_CONTENT_TYPES",
                defaults.skip_clean_content_types,
            ),
            # 新名 INGEST_FILTER_TEXT_MAX_LENGTH（空/0/- = 不截断）；
            # 旧名 INGEST_FILTER_MAX_TEXT_LENGTH 仍兼容。
            max_text_length=_env_optional_int(
                "TEXT_MAX_LENGTH",
                defaults.max_text_length,
                legacy_name="MAX_TEXT_LENGTH",
            ),
            fail_on_truncate=_env_bool("FAIL_ON_TRUNCATE", defaults.fail_on_truncate),
            fail_on_truncate_content_types=_env_list(
                "FAIL_ON_TRUNCATE_CONTENT_TYPES",
                defaults.fail_on_truncate_content_types,
            ),
            skip_truncate_content_types=_env_list(
                "SKIP_TRUNCATE_CONTENT_TYPES",
                defaults.skip_truncate_content_types,
            ),
            reject_on_table_validation_error=_env_bool(
                "REJECT_ON_TABLE_VALIDATION_ERROR",
                defaults.reject_on_table_validation_error,
            ),
            strict_table_batch=_env_bool(
                "STRICT_TABLE_BATCH", defaults.strict_table_batch
            ),
        )


@lru_cache(maxsize=1)
def get_settings() -> FilterSettings:
    """进程级单例配置（第一次调用时读环境变量）。"""
    return FilterSettings.from_env()


def reset_settings_cache() -> None:
    """供测试/热更新使用。"""
    get_settings.cache_clear()


__all__ = [
    "DEFAULT_FILTER_PORT",
    "ENV_PREFIX",
    "FilterSettings",
    "get_settings",
    "reset_settings_cache",
]
