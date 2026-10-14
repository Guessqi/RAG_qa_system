from __future__ import annotations

import re

from typing import Any, Dict, List, Tuple

from lxml import html as lxml_html


TABLE_MARKDOWN_VERSION = 1


def build_table_markdown_fields(
    item: Dict[str, Any],
) -> Dict[str, Any]:
    """从表格 HTML 构造 Markdown 表格及结构元数据。"""

    metadata = item.get('metadata') or {}
    raw_html = str(
        metadata.get('text_as_html')
        or item.get('text')
        or '' 
    )
    if '<table' not in raw_html.lower():
        return {}

    try:
        root = lxml_html.fromstring(raw_html)
    except Exception:
        return {}

    for node in root.xpath('.//script|.//style'):
        node.drop_tree()

    rows = root.xpath('.//tr')
    if not rows:
        return {}

    occupied: Dict[Tuple[int, int], str] = {}
    max_rows = 0
    max_columns = 0
    merged_cell_count = 0

    for row_index, row in enumerate(rows):
        column_index = 0
        cells = row.xpath('./th|./td')
        if not cells:
            continue

        for cell in cells:
            # 跳过被上一行 rowspan 占用的网格位置。
            while (row_index, column_index) in occupied:
                column_index += 1

            cell_text = _cell_text(cell)
            colspan = _span_value(cell.get('colspan'))
            rowspan = _span_value(cell.get('rowspan'))

            if colspan > 1 or rowspan > 1:
                merged_cell_count += 1

            # 合并单元格展开为矩形网格，重复值保证行列位置不丢。
            for target_row in range(
                row_index,
                row_index + rowspan,
            ):
                for target_column in range(
                    column_index,
                    column_index + colspan,
                ):
                    occupied[(target_row, target_column)] = cell_text

            column_index += colspan
            max_columns = max(max_columns, column_index)
            max_rows = max(max_rows, row_index + rowspan)

    if not occupied or max_rows <= 0 or max_columns <= 0:
        return {}

    grid = [
        [
            occupied.get((row_index, column_index), '')
            for column_index in range(max_columns)
        ]
        for row_index in range(max_rows)
    ]

    header, body_rows = _split_header_and_body(
        rows[0],
        grid,
    )
    markdown = _render_markdown_table(
        header,
        body_rows,
    )
    if not markdown:
        return {}

    return {
        'table_markdown': markdown,
        'table_markdown_version': TABLE_MARKDOWN_VERSION,
        'table_markdown_row_count': max_rows,
        'table_markdown_column_count': max_columns,
        'table_has_merged_cells': merged_cell_count > 0,
        'table_merged_cell_count': merged_cell_count,
    }


def _cell_text(cell: Any) -> str:
    """提取单元格文本并统一空白。"""

    return ' '.join(cell.text_content().split())


def _span_value(value: Any) -> int:
    """读取 colspan/rowspan，非法值按 1 处理。"""

    try:
        return max(1, int(value or 1))
    except (TypeError, ValueError):
        return 1


def _split_header_and_body(
    first_row: Any,
    grid: List[List[str]],
) -> Tuple[List[str], List[List[str]]]:
    """选择 Markdown 表头，并返回表头及正文行。"""

    width = len(grid[0]) if grid else 0
    if width <= 0:
        return [], []

    first_cells = first_row.xpath('./th|./td')
    has_explicit_header = any(
        str(cell.tag).lower() == 'th'
        for cell in first_cells
    )

    first_values = [
        str(value).strip()
        for value in grid[0]
        if str(value).strip()
    ]
    first_row_is_title = (
        not has_explicit_header
        and width > 1
        and first_values
        and len(set(first_values)) == 1
    )

    if first_row_is_title:
        header = [f'列{index}' for index in range(1, width + 1)]
        body_rows = grid
    else:
        header = [
            str(value).strip() or f'列{index}'
            for index, value in enumerate(grid[0], 1)
        ]
        body_rows = grid[1:]

    return header, body_rows


def _render_markdown_table(
    header: List[str],
    body_rows: List[List[str]],
) -> str:
    """把矩形网格渲染成 GFM Markdown 表格。"""

    width = len(header)
    if width <= 0:
        return ''

    lines = [
        _markdown_row(header),
        _markdown_row(['---'] * width),
    ]

    for row in body_rows:
        normalized = list(row[:width])
        if len(normalized) < width:
            normalized.extend([''] * (width - len(normalized)))
        lines.append(_markdown_row(normalized))

    return '\n'.join(lines)


def _markdown_row(values: List[str]) -> str:
    """渲染一行 Markdown 表格。"""

    cells = [_markdown_cell(value) for value in values]
    return '| ' + ' | '.join(cells) + ' |'


def _markdown_cell(value: Any) -> str:
    """转义 Markdown 单元格，避免破坏表格列边界。"""

    text = str(value or '').strip()
    if not text:
        return ' '
    text = text.replace('\\', '\\\\')
    text = text.replace('|', '\\|')
    # Markdown 单元格不能放裸换行；用空格表达同一单元格内的换行语义，
    # 避免引入 <br> 标签（embedding_text 不允许任何 HTML 标签）。
    text = re.sub(r'\s*\r?\n\s*', ' ', text)
    return text
