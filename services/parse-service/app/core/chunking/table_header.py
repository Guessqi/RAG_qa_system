"""表格 HTML 表头语义修复工具。"""

from __future__ import annotations

import re

_TABLE_OPEN_RE = re.compile(r"<table\b[^>]*>", re.I)
_ROW_RE = re.compile(r"<tr\b[^>]*>.*?</tr>", re.S | re.I)


def ensure_table_header_html(html: str) -> str:
    """把表格首行包装成 <thead>，让官方 chunker 能识别并重复表头。

    partition_xlsx / partition_md 产出的 text_as_html 经常已经被归一化：
    <thead> 被拆掉、<th> 被改成 <td>，导致 repeat_table_headers 失效。
    这里按“首行即表头”的业务约定重新补回表头语义。
    """
    value = str(html or "")
    if not value or "<table" not in value.lower():
        return value
    if "<thead" in value.lower():
        return value

    table_match = _TABLE_OPEN_RE.search(value)
    row_match = _ROW_RE.search(value)
    if not table_match or not row_match:
        return value
    if row_match.start() < table_match.end():
        return value

    header_row = row_match.group(0)
    header_row = re.sub(r"<td\b", "<th", header_row, flags=re.I)
    header_row = re.sub(r"</td\s*>", "</th>", header_row, flags=re.I)
    thead = f"<thead>{header_row}</thead>"
    return value[: row_match.start()] + thead + value[row_match.end():]
