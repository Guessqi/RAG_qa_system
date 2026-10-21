"""配置包内部辅助函数（不对外导出）。"""

import os

from app.core.utils.env import _get_int


def _get_list(name: str, default: list[str]) -> list[str]:
    """读取逗号分隔的字符串列表；未设置时返回默认列表副本。"""

    raw = os.getenv(name, '').strip()
    if not raw:
        return list(default)
    return [part.strip() for part in raw.split(',') if part.strip()]


def _forbidden_limit(name: str) -> int:
    value = _get_int(name, 0)
    if value > 0:
        raise RuntimeError(
            f"{name}={value} 已被废弃。图片是必需内容，不允许设置数量上限。"
        )
    return 0
