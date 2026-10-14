"""环境变量读取原语。

解析服务没有引入配置框架，统一使用环境变量 + 默认值，避免增加依赖。
"""

import os


def _get_bool(key: str, default: bool) -> bool:
    """读取布尔型环境变量；未设置时回退默认值。"""
    val = os.getenv(key)
    if val is None:
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}


def _get_int(key: str, default: int) -> int:
    """读取整型环境变量；未设置或非法时回退默认值。"""
    try:
        return int(os.getenv(key, str(default)))
    except (TypeError, ValueError):
        return default


def _get_float(key: str, default: float) -> float:
    """读取浮点型环境变量；未设置或非法时回退默认值。"""
    try:
        return float(os.getenv(key, str(default)))
    except (TypeError, ValueError):
        return default