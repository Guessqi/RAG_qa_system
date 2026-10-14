"""xlsx 兼容修复：把非规范的 sqref 归一化后再交给 openpyxl。

部分第三方工具（WPS / ET / 第三方导出、手工拼装的 xlsx）会把数据验证或
条件格式的 sqref 写成逗号分隔，例如 ``A1:A5,B1:B5``。OOXML 的 ST_Sqref
要求空格分隔（``A1:A5 B1:B5``），openpyxl 读取时会直接抛
``TypeError: expected <class 'openpyxl.worksheet.cell_range.MultiCellRange'>``，
导致整份工作簿解析失败。

本模块只做一件事：把 worksheet XML 里 sqref 属性的非法分隔符换成空格，
合并多余空白。不解析、不过滤、不丢弃任何区域 token，单元格值、表格结构、
图片、工作表数量都不受影响。
"""

from __future__ import annotations

import logging
import os
import re
import tempfile
import zipfile
from typing import Dict, List, Optional, Tuple

from openpyxl.utils.cell import get_column_letter, range_boundaries

logger = logging.getLogger(__name__)

_WORKSHEET_PREFIX = 'xl/worksheets/'
_SQREF_ATTR_RE = re.compile(
    r"(\b(?:[A-Za-z_][\w.-]*:)?sqref\s*=\s*)"
    r"([\"'])([^\"']*)(\2)"
)
_SQREF_SPLIT_RE = re.compile(r'[\s,;，；]+')
_MULTICELLRANGE_MARKER = 'MultiCellRange'
_MAX_ROW = 1048576
_MAX_COLUMN = 16384


def is_multicellrange_error(ex: BaseException) -> bool:
    """判断是不是 openpyxl 解析 sqref 失败抛出的 TypeError。"""

    return (
        isinstance(ex, TypeError)
        and _MULTICELLRANGE_MARKER in str(ex)
    )


def normalize_sqref(value: str) -> Optional[str]:
    """把 sqref 的分隔符和反向区域规范成合法形式；无需修改时返回 None。"""

    raw = str(value or '')
    normalized = ' '.join(
        _canonicalize_range_token(token) or token
        for token in _SQREF_SPLIT_RE.split(raw)
        if token
    )
    return None if normalized == raw else normalized


def _canonicalize_range_token(token: str) -> Optional[str]:
    """把反向区域按坐标顺序重写；本身合规时返回 None。

    例：``A2:A1`` -> ``A1:A2``，``B2:A1`` -> ``A1:B2``，
    整列 ``A:B`` -> ``A1:B1048576``，整行 ``2:1`` -> ``A1:XFD2``。
    只调整边界顺序/展开到工作表最大边界，不改变区域覆盖的单元格集合。
    """

    prefix = ''
    range_part = token
    if '!' in token:
        sheet_name, range_part = token.rsplit('!', 1)
        prefix = f'{sheet_name}!'

    try:
        min_col, min_row, max_col, max_row = range_boundaries(
            range_part,
        )
    except Exception:
        return None

    reversed_cols = (
        min_col is not None
        and max_col is not None
        and min_col > max_col
    )
    reversed_rows = (
        min_row is not None
        and max_row is not None
        and min_row > max_row
    )
    whole_columns = min_row is None and min_col is not None
    whole_rows = min_col is None and min_row is not None
    if (
        not reversed_cols
        and not reversed_rows
        and not whole_columns
        and not whole_rows
    ):
        return None

    if reversed_cols:
        min_col, max_col = max_col, min_col
    if reversed_rows:
        min_row, max_row = max_row, min_row

    if min_col is None and min_row is None:
        return None
    if whole_columns or min_row is None:
        min_row = 1
        max_row = _MAX_ROW
    if whole_rows or min_col is None:
        min_col = 1
        max_col = _MAX_COLUMN

    if min_col == max_col and min_row == max_row:
        canonical = f'{get_column_letter(min_col)}{min_row}'
    else:
        canonical = (
            f'{get_column_letter(min_col)}{min_row}:'
            f'{get_column_letter(max_col)}{max_row}'
        )
    return f'{prefix}{canonical}'


def _decode_xml(data: bytes) -> Optional[Tuple[str, str]]:
    """按常见 OOXML 编码解码；无法解码时返回 None。"""

    for encoding in ('utf-8-sig', 'utf-8'):
        try:
            return data.decode(encoding), encoding
        except UnicodeDecodeError:
            pass

    if data.startswith((b'\xff\xfe', b'\xfe\xff')):
        try:
            return data.decode('utf-16'), 'utf-16'
        except UnicodeDecodeError:
            pass

    return None


def _is_worksheet_xml(name: str) -> bool:
    """兼容 ZIP 条目名使用反斜杠或前导斜杠的非标准写法。"""

    normalized = name.replace('\\', '/').lstrip('/').lower()
    return (
        normalized.startswith(_WORKSHEET_PREFIX)
        and normalized.endswith('.xml')
    )


def _rewrite_worksheet_sqref(
    text: str,
    sheet_name: str,
) -> Tuple[str, List[Tuple[str, str, str]]]:
    """重写单个 worksheet XML 的 sqref，返回新文本与改动明细。"""

    fixes: List[Tuple[str, str, str]] = []

    def _replace(match: 're.Match[str]') -> str:
        raw = match.group(3)
        normalized = normalize_sqref(raw)
        if normalized is None:
            return match.group(0)
        fixes.append((sheet_name, raw, normalized))
        return f'{match.group(1)}{match.group(2)}{normalized}{match.group(2)}'

    return _SQREF_ATTR_RE.sub(_replace, text), fixes


def repair_workbook_sqref(path: str) -> Optional[str]:
    """修复非法 sqref，返回新文件路径；无需修复时返回 None。"""

    fixes: List[Tuple[str, str, str]] = []
    items: List[zipfile.ZipInfo] = []
    payload: Dict[str, bytes] = {}

    with zipfile.ZipFile(path) as source:
        items = source.infolist()
        for item in items:
            data = source.read(item.filename)
            if _is_worksheet_xml(item.filename):
                decoded = _decode_xml(data)
                if decoded is None:
                    payload[item.filename] = data
                    continue
                text, encoding = decoded
                updated, applied = _rewrite_worksheet_sqref(
                    text,
                    item.filename,
                )
                if applied:
                    fixes.extend(applied)
                    data = updated.encode(encoding)
            payload[item.filename] = data

    if not fixes:
        return None

    handle, target = tempfile.mkstemp(
        suffix='.xlsx',
        prefix='sqref_repaired_',
    )
    os.close(handle)
    try:
        with zipfile.ZipFile(
            target,
            'w',
            zipfile.ZIP_DEFLATED,
        ) as output:
            for item in items:
                output.writestr(item, payload[item.filename])
    except Exception:
        try:
            os.remove(target)
        except OSError:
            pass
        raise

    logger.warning(
        '检测到非规范 sqref，已按 OOXML 规范重写后重试解析: file=%s, fixes=%s',
        path,
        fixes[:5],
    )
    return target
