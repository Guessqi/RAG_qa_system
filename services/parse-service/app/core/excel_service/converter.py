

from app.core.utils.libreoffice import (
    NormalizedExcel,
    find_libreoffice,
    needs_conversion,
    normalize_excel_path,
)

"""兼容入口：真实实现已迁移到 app.core.utils.libreoffice。"""

find_soffice = find_libreoffice

__all__ = [
    "NormalizedExcel",
    "find_soffice",
    "needs_conversion",
    "normalize_excel_path",
]