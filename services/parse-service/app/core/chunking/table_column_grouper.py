from __future__ import annotations

import hashlib
import html
import logging
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Iterable, List, Sequence, Set

import yaml
from lxml import html as lxml_html

from app.core.utils import config

from .models import ChunkOptions

logger = logging.getLogger(__name__)

_DEFAULT_CONFIG_PATH = (
    Path(__file__).resolve().parents[3]
    / 'config'
    / 'table_column_groups.yaml'
)
_SOURCE_KIND_ALIASES = {
    'xls': 'xlsx',
    'xlsm': 'xlsx',
    'xlsx': 'xlsx',
    'pdf': 'pdf',
    'docx': 'docx',
    'doc': 'docx',
    'png': 'image',
    'jpg': 'image',
    'jpeg': 'image',
    'webp': 'image',
    'tif': 'image',
    'tiff': 'image',
}


def expand_wide_table_items(
    items: List[Dict[str, Any]],
    options: ChunkOptions,
) -> List[Dict[str, Any]]:
    """把命中的宽表展开为多个列分组投影子表。

    只对「宽表且未被分组过」的 item 生效；未命中或已分组时原样返回。
    分组异常或无法生成任何分组时，会给该 item 写入
    `table_column_group_failed` 标记，供上层走自适应窗口兜底，
    而不是静默退回整张原始大表。
    """

    if not options.table_column_group_enabled:
        return items

    loaded = _load_config()

    result: List[Dict[str, Any]] = []
    for item in items:
        if _is_already_grouped(item):
            result.append(item)
            continue

        if not _should_group_table(item, options, loaded):
            result.append(item)
            continue

        try:
            grouped = _split_table_columns(item, options, loaded)
        except Exception as error:
            _mark_group_failure(item, error)
            logger.warning(
                '表格列分组失败，保留原始表格: table=%s error=%s',
                _table_debug_id(item),
                error,
                exc_info=True,
            )
            result.append(item)
            continue

        if not grouped:
            _mark_group_failure(item, 'no_group_generated')
            result.append(item)
            continue

        logger.info(
            '表格列分组: table=%s groups=%s',
            _table_debug_id(item),
            len(grouped),
        )
        result.extend(grouped)

    return result


def extract_table_matrix(
    raw_html: str,
) -> List[List[str]]:
    """把表格 HTML 展开为矩形文本网格。"""

    value = str(raw_html or '').strip()
    if '<table' not in value.lower():
        return []

    try:
        root = lxml_html.fromstring(value)
    except Exception:
        return []

    for node in root.xpath('.//script|.//style'):
        node.drop_tree()

    rows = root.xpath('.//tr')
    if not rows:
        return []

    occupied: Dict[tuple[int, int], str] = {}
    max_row = 0
    max_column = 0

    for row_index, row in enumerate(rows):
        column_index = 0
        cells = row.xpath('./th|./td')
        if not cells:
            continue

        for cell in cells:
            while (row_index, column_index) in occupied:
                column_index += 1

            text = ' '.join(cell.text_content().split())
            colspan = _positive_int(cell.get('colspan'))
            rowspan = _positive_int(cell.get('rowspan'))

            for target_row in range(
                row_index,
                row_index + rowspan,
            ):
                for target_column in range(
                    column_index,
                    column_index + colspan,
                ):
                    occupied[(target_row, target_column)] = text

            column_index += colspan
            max_column = max(max_column, column_index)
            max_row = max(max_row, row_index + rowspan)

    if max_row <= 0 or max_column <= 0:
        return []

    return [
        [
            occupied.get((row_index, column_index), '')
            for column_index in range(max_column)
        ]
        for row_index in range(max_row)
    ]


def render_table_html(
    header: Sequence[str],
    rows: Sequence[Sequence[str]],
) -> str:
    """把矩形文本网格渲染成投影表格 HTML。"""

    header_html = _render_html_row(header, 'th')
    body_html = ''.join(
        _render_html_row(row, 'td')
        for row in rows
    )
    return (
        '<table><thead>'
        f'{header_html}'
        '</thead><tbody>'
        f'{body_html}'
        '</tbody></table>'
    )


def _render_html_row(
    values: Sequence[str],
    tag: str,
) -> str:
    """把一行单元格渲染为指定标签的 HTML。"""

    cells = ''.join(
        f'<{tag}>{html.escape(str(value or ""))}</{tag}>'
        for value in values
    )
    return f'<tr>{cells}</tr>'


def table_text_from_matrix(
    header: Sequence[str],
    rows: Sequence[Sequence[str]],
) -> str:
    """生成与投影 HTML 对应的纯文本。"""

    values = [str(value or '').strip() for value in header]
    for row in rows:
        values.extend(str(value or '').strip() for value in row)
    return ' '.join(value for value in values if value).strip()


def matrix_header_text(header: Sequence[str]) -> str:
    return ' | '.join(str(value or '').strip() for value in header)


def _load_config() -> Dict[str, Any]:
    path = Path(
        config.CHUNKING_TABLE_COLUMN_GROUP_CONFIG_PATH
        or str(_DEFAULT_CONFIG_PATH)
    )
    if not path.exists():
        logger.info('表格列分组配置不存在，使用内建默认规则: %s', path)
        return {}
    return _load_config_cached(str(path))


@lru_cache(maxsize=4)
def _load_config_cached(path: str) -> Dict[str, Any]:
    try:
        with open(path, 'r', encoding='utf-8') as file:
            loaded = yaml.safe_load(file) or {}
    except Exception as error:
        logger.warning('表格列分组配置读取失败: %s error=%s', path, error)
        return {}

    if not isinstance(loaded, dict):
        logger.warning('表格列分组配置格式错误，顶层必须是对象: %s', path)
        return {}
    return loaded


def _is_already_grouped(item: Dict[str, Any]) -> bool:
    metadata = item.get('metadata') or {}
    return bool(
        metadata.get('table_column_group_optimized')
        or metadata.get('table_column_group_failed')
    )


def _mark_group_failure(item: Dict[str, Any], error: Any) -> None:
    metadata = item.setdefault('metadata', {})
    metadata['table_column_group_failed'] = True
    metadata['table_column_group_failure_reason'] = str(error)[:500]


def _should_group_table(
    item: Dict[str, Any],
    options: ChunkOptions,
    loaded: Dict[str, Any],
) -> bool:
    if str(item.get('content_type') or '').lower() != 'table':
        return False

    metadata = item.get('metadata') or {}
    source_kind = _source_kind(metadata)
    if options.table_column_group_excel_only and source_kind != 'xlsx':
        return False

    defaults = loaded.get('defaults') or {}
    if not bool(defaults.get('enabled', True)):
        return False

    allowed_sources = {
        str(value).strip().lower()
        for value in (defaults.get('allowed_sources') or [])
        if str(value).strip()
    }
    if allowed_sources and source_kind and source_kind not in allowed_sources:
        return False

    raw_html = _raw_table_html(item)
    matrix = extract_table_matrix(raw_html)
    if not matrix:
        return False

    max_columns = max((len(row) for row in matrix), default=0)
    header_text = matrix_header_text(matrix[0] if matrix else [])
    min_columns = int(
        defaults.get('min_columns', options.table_column_group_min_columns)
        or options.table_column_group_min_columns
    )
    max_header_chars = int(
        defaults.get(
            'max_group_header_chars',
            options.table_column_group_max_header_chars,
        )
        or options.table_column_group_max_header_chars
    )
    return (
        max_columns >= min_columns
        or len(header_text) > max_header_chars
    )


def _split_table_columns(
    item: Dict[str, Any],
    options: ChunkOptions,
    loaded: Dict[str, Any],
) -> List[Dict[str, Any]]:
    metadata = item.get('metadata') or {}
    matrix = extract_table_matrix(_raw_table_html(item))
    if len(matrix) < 1:
        return []

    max_columns = max((len(row) for row in matrix), default=0)
    if max_columns <= 0:
        return []

    padded = _pad_matrix(matrix, max_columns)
    header = padded[0]
    data_rows = padded[1:]
    defaults = loaded.get('defaults') or {}
    key_indices = _key_column_indices(header, defaults, options)
    max_header_chars = int(
        defaults.get(
            'max_group_header_chars',
            options.table_column_group_max_header_chars,
        )
        or options.table_column_group_max_header_chars
    )

    explicit_groups = _explicit_groups(loaded, metadata)
    if explicit_groups:
        groups = _groups_from_explicit_config(
            explicit_groups,
            header,
            key_indices,
            defaults,
        )
    else:
        groups = _groups_from_defaults(
            defaults,
            header,
            key_indices,
        )

    groups = _ensure_groups(
        groups,
        header,
        key_indices,
        max_header_chars,
        bool(defaults.get('auto_group', True)),
    )
    if not groups:
        return []

    parent_table_id = _parent_table_id(item)
    drop_empty_columns = bool(
        defaults.get(
            'drop_empty_columns',
            options.table_column_group_drop_empty_columns,
        )
    )
    drop_empty_rows = bool(
        defaults.get(
            'drop_empty_rows',
            options.table_column_group_drop_empty_rows,
        )
    )

    result: List[Dict[str, Any]] = []
    group_count = len(groups)
    for group_index, group in enumerate(groups, 1):
        columns = _dedupe_ints(
            list(group.get('key_columns') or key_indices)
            + list(group.get('columns') or [])
        )
        columns = [
            column
            for column in columns
            if 1 <= column <= max_columns
        ]
        if not columns:
            continue

        keep_empty_rows = bool(group.get('keep_empty_rows', False))
        projected = _project_columns(
            header,
            data_rows,
            columns,
            key_indices=key_indices,
            drop_empty_columns=drop_empty_columns,
            drop_empty_rows=drop_empty_rows and not keep_empty_rows,
        )
        if projected is None:
            continue

        (
            projected_header,
            projected_rows,
            projected_columns,
            dropped_empty_columns,
            dropped_empty_rows,
        ) = projected
        projected_html = render_table_html(
            projected_header,
            projected_rows,
        )
        projected_text = table_text_from_matrix(
            projected_header,
            projected_rows,
        )
        if not projected_text:
            continue

        header_text = matrix_header_text(projected_header)
        logger.info(
            '表格列分组投影: group=%s, columns=%s, header_chars=%s, rows=%s',
            group.get('id'),
            len(projected_columns),
            len(header_text),
            len(projected_rows),
        )
        if dropped_empty_rows:
            logger.info(
                '表格列分组跳过空行: group=%s, skipped=%s',
                group.get('id'),
                dropped_empty_rows,
            )

        result.append(
            _build_group_item(
                item=item,
                html_text=projected_html,
                table_text=projected_text,
                header_text=header_text,
                parent_table_id=parent_table_id,
                group=group,
                group_index=group_index,
                group_count=group_count,
                columns=projected_columns,
                key_columns=key_indices,
                dropped_empty_columns=dropped_empty_columns,
                dropped_empty_rows=dropped_empty_rows,
            )
        )

    return result


def _build_group_item(
    *,
    item: Dict[str, Any],
    html_text: str,
    table_text: str,
    header_text: str,
    parent_table_id: str,
    group: Dict[str, Any],
    group_index: int,
    group_count: int,
    columns: Sequence[int],
    key_columns: Sequence[int],
    dropped_empty_columns: int,
    dropped_empty_rows: int,
) -> Dict[str, Any]:
    metadata = dict(item.get('metadata') or {})
    group_id = str(group.get('id') or f'group_{group_index}')
    group_name = str(group.get('name') or group_id)
    metadata.update(
        {
            'parent_table_id': parent_table_id,
            'column_group_id': group_id,
            'column_group_name': group_name,
            'column_group_index': group_index,
            'column_group_count': group_count,
            'column_group_source_columns': list(columns),
            'column_group_key_columns': list(key_columns),
            'column_group_header_text': header_text,
            'column_group_header_chars': len(header_text),
            'column_group_empty_columns_dropped': dropped_empty_columns,
            'column_group_empty_rows_dropped': dropped_empty_rows,
            'table_column_group_optimized': True,
            # 投影子表自带纯文本，避免上层再从 HTML 反推。
            'table_text': table_text,
            'text_as_html': html_text,
        }
    )
    # 官方 chunker 会给每个投影子表生成随机 UUID 作为 table_id，每次运行都会
    # 变化。这里显式给出「父表 + 分组」的确定性 id：每个投影子表仍然各自成组
    # （表头校验按新 table_id 聚合），同时保证重复解析同一份文档时 id 稳定。
    metadata['table_id'] = f'{parent_table_id}:{group_id}'
    metadata.pop('chunk_index', None)
    metadata.pop('num_carried_over_header_rows', None)

    result = dict(item)
    original_element_id = str(item.get('element_id') or '')
    result['element_id'] = (
        f'{original_element_id}:{group_id}'
        if original_element_id
        else f'table:{parent_table_id}:{group_id}'
    )
    result['type'] = 'Table'
    result['content_type'] = 'table'
    result['text'] = html_text
    result['metadata'] = metadata
    return result


def _groups_from_explicit_config(
    groups: Sequence[Dict[str, Any]],
    header: Sequence[str],
    key_indices: Sequence[int],
    defaults: Dict[str, Any],
) -> List[Dict[str, Any]]:
    result: List[Dict[str, Any]] = []
    assigned: Set[int] = set()
    for group in groups:
        columns = _int_list(group.get('columns'))
        if not columns:
            continue
        columns = [
            column
            for column in columns
            if 1 <= column <= len(header)
        ]
        if not columns:
            continue
        assigned.update(columns)
        result.append(
            {
                **group,
                'columns': columns,
                'key_columns': list(key_indices),
            }
        )

    # 显式配置未覆盖的列不能丢：auto_group 打开时追加到「其他字段」。
    if bool(defaults.get('auto_group', True)):
        unmatched = [
            index
            for index in range(1, len(header) + 1)
            if index not in assigned and index not in key_indices
        ]
        if unmatched:
            result.append(
                {
                    'id': 'other',
                    'name': '其他字段',
                    'columns': unmatched,
                    'key_columns': list(key_indices),
                }
            )
    return result


def _groups_from_defaults(
    defaults: Dict[str, Any],
    header: Sequence[str],
    key_indices: Sequence[int],
) -> List[Dict[str, Any]]:
    result: List[Dict[str, Any]] = []
    assigned: Set[int] = set()
    for group in defaults.get('groups') or []:
        if not isinstance(group, dict):
            continue
        columns = _matched_columns(group, header)
        if not columns:
            continue
        assigned.update(columns)
        result.append(
            {
                **group,
                'columns': columns,
                'key_columns': list(key_indices),
            }
        )

    unmatched = [
        index
        for index in range(1, len(header) + 1)
        if index not in assigned and index not in key_indices
    ]
    if unmatched:
        result.append(
            {
                'id': 'other',
                'name': '其他字段',
                'columns': unmatched,
                'key_columns': list(key_indices),
            }
        )
    return result


def _ensure_groups(
    groups: List[Dict[str, Any]],
    header: Sequence[str],
    key_indices: Sequence[int],
    max_header_chars: int,
    auto_group: bool,
) -> List[Dict[str, Any]]:
    """校验分组覆盖度并做超长表头二次拆分。"""

    normalized = [
        group
        for group in groups
        if group.get('columns')
    ]
    non_key = [
        index
        for index in range(1, len(header) + 1)
        if index not in key_indices
    ]

    if not normalized:
        if not auto_group:
            return []
        return _auto_groups(header, key_indices, max_header_chars)

    if len(normalized) == 1:
        only = set(normalized[0].get('columns') or [])
        if auto_group and only >= set(non_key):
            # 只生成了一个覆盖全部列的组，等于没分组，改为按表头长度自动分组。
            return _auto_groups(header, key_indices, max_header_chars)

    return _finalize_groups(
        normalized,
        header,
        key_indices,
        max_header_chars,
    )


def _finalize_groups(
    groups: Sequence[Dict[str, Any]],
    header: Sequence[str],
    key_indices: Sequence[int],
    max_header_chars: int,
) -> List[Dict[str, Any]]:
    """把每个分组的列按表头长度拆成不超过上限的列块。"""

    result: List[Dict[str, Any]] = []
    for group in groups:
        columns = [
            column
            for column in _dedupe_ints(list(group.get('columns') or []))
            if 1 <= column <= len(header)
        ]
        group_columns = [
            column
            for column in columns
            if column not in key_indices
        ]
        if not group_columns:
            continue

        blocks = _split_group_columns(
            group_columns,
            header,
            key_indices,
            max_header_chars,
        )
        if len(blocks) <= 1:
            result.append(
                {
                    **group,
                    'columns': columns,
                    'key_columns': list(key_indices),
                }
            )
            continue

        base_id = str(group.get('id') or 'group')
        base_name = str(group.get('name') or base_id)
        for block_index, block in enumerate(blocks, 1):
            result.append(
                {
                    **group,
                    'id': f'{base_id}_{block_index}',
                    'name': f'{base_name} {block_index}',
                    'columns': block,
                    'key_columns': list(key_indices),
                }
            )
    return result


def _split_group_columns(
    columns: Sequence[int],
    header: Sequence[str],
    key_indices: Sequence[int],
    max_header_chars: int,
) -> List[List[int]]:
    """贪心累计列，保证每个列块的「主键列 + 分组表头」不超过上限。

    单个列的投影表头就已超限时，该列单独成块（无法再拆）。
    """

    blocks: List[List[int]] = []
    current: List[int] = []
    for column in columns:
        candidate = current + [column]
        projected = _dedupe_ints(list(key_indices) + candidate)
        text = matrix_header_text(
            [str(header[index - 1] or '') for index in projected]
        )
        if current and len(text) > max_header_chars:
            blocks.append(current)
            current = [column]
        else:
            current = candidate
    if current:
        blocks.append(current)
    return blocks


def _auto_groups(
    header: Sequence[str],
    key_indices: Sequence[int],
    max_header_chars: int,
) -> List[Dict[str, Any]]:
    non_key = [
        index
        for index in range(1, len(header) + 1)
        if index not in key_indices
    ]
    if not non_key:
        return []

    blocks = _split_group_columns(
        non_key,
        header,
        key_indices,
        max_header_chars,
    )
    return [
        {
            'id': f'auto_{block_index}',
            'name': f'自动分组 {block_index}',
            'columns': block,
            'key_columns': list(key_indices),
        }
        for block_index, block in enumerate(blocks, 1)
    ]


def _matched_columns(
    group: Dict[str, Any],
    header: Sequence[str],
) -> List[int]:
    prefixes = [
        str(value).strip()
        for value in (group.get('prefixes') or [])
        if str(value).strip()
    ]
    contains = [
        str(value).strip()
        for value in (
            group.get('contains')
            or group.get('keywords')
            or group.get('header_contains')
            or []
        )
        if str(value).strip()
    ]
    excludes = [
        str(value).strip()
        for value in (group.get('exclude_contains') or [])
        if str(value).strip()
    ]

    result: List[int] = []
    for index, value in enumerate(header, 1):
        text = str(value or '').strip()
        if not text:
            continue
        if excludes and any(term in text for term in excludes):
            continue
        if prefixes and any(text.startswith(term) for term in prefixes):
            result.append(index)
            continue
        if contains and any(term in text for term in contains):
            result.append(index)
    return result


def _project_columns(
    header: Sequence[str],
    rows: Sequence[Sequence[str]],
    columns: Sequence[int],
    *,
    key_indices: Sequence[int],
    drop_empty_columns: bool,
    drop_empty_rows: bool,
):
    selected = _dedupe_ints(columns)
    if drop_empty_columns:
        selected = [
            column
            for column in selected
            if column in key_indices
            or any(
                _cell(row, column)
                for row in rows
            )
        ]
    if not selected:
        return None

    projected_rows = [
        [_cell(row, column) for column in selected]
        for row in rows
    ]
    dropped_empty_rows = 0
    if drop_empty_rows:
        kept_rows = []
        for row in projected_rows:
            if any(value.strip() for value in row):
                kept_rows.append(row)
            else:
                dropped_empty_rows += 1
        projected_rows = kept_rows

    if not projected_rows and not any(
        str(header[column - 1] or '').strip()
        for column in selected
    ):
        return None

    dropped_empty_columns = len(columns) - len(selected)
    projected_header = [
        str(header[column - 1] or f'列{column}').strip()
        for column in selected
    ]
    return (
        projected_header,
        projected_rows,
        selected,
        dropped_empty_columns,
        dropped_empty_rows,
    )


def _key_column_indices(
    header: Sequence[str],
    defaults: Dict[str, Any],
    options: ChunkOptions,
) -> List[int]:
    configured = (
        defaults.get('key_columns')
        or list(options.table_column_group_key_columns)
    )
    normalized = {
        _normalize_header(value)
        for value in configured
        if str(value).strip()
    }
    result = [
        index
        for index, value in enumerate(header, 1)
        if _normalize_header(value) in normalized
    ]
    if result:
        return result

    fallbacks = defaults.get('key_columns_fallback') or []
    if 'first_column' in fallbacks or not fallbacks:
        return [1] if header else []
    return []


def _explicit_groups(
    loaded: Dict[str, Any],
    metadata: Dict[str, Any],
) -> List[Dict[str, Any]]:
    workbook_name = str(
        metadata.get('filename')
        or Path(str(metadata.get('source') or '')).name
        or ''
    )
    sheet_name = str(metadata.get('xlsx_sheet') or '')
    workbooks = loaded.get('workbooks') or {}
    workbook = workbooks.get(workbook_name) or {}
    if not isinstance(workbook, dict):
        return []
    sheet = workbook.get(sheet_name) or {}
    if not isinstance(sheet, dict):
        return []
    groups = sheet.get('groups') or []
    return [
        group
        for group in groups
        if isinstance(group, dict)
    ]


def _raw_table_html(item: Dict[str, Any]) -> str:
    metadata = item.get('metadata') or {}
    return str(
        metadata.get('text_as_html')
        or item.get('text')
        or ''
    )


def _source_kind(metadata: Dict[str, Any]) -> str:
    raw = str(
        metadata.get('filetype')
        or metadata.get('source_type')
        or metadata.get('filename')
        or metadata.get('source')
        or ''
    ).strip().lower()
    suffix = Path(raw).suffix.lstrip('.')
    value = suffix or raw.lstrip('.')
    return _SOURCE_KIND_ALIASES.get(value, value)


def _table_debug_id(item: Dict[str, Any]) -> str:
    metadata = item.get('metadata') or {}
    return str(
        metadata.get('table_id')
        or metadata.get('parent_table_id')
        or metadata.get('source')
        or 'unknown'
    )


def _parent_table_id(item: Dict[str, Any]) -> str:
    metadata = item.get('metadata') or {}
    existing = metadata.get('table_id') or metadata.get('parent_table_id')
    if existing:
        return str(existing)
    digest = hashlib.sha1(
        _raw_table_html(item).encode('utf-8', errors='ignore')
    ).hexdigest()[:16]
    return f'table:{digest}'


def _pad_matrix(
    matrix: Sequence[Sequence[str]],
    width: int,
) -> List[List[str]]:
    return [
        list(row[:width]) + [''] * max(0, width - len(row))
        for row in matrix
    ]


def _cell(row: Sequence[str], column: int) -> str:
    index = column - 1
    if index < 0 or index >= len(row):
        return ''
    return str(row[index] or '').strip()


def _normalize_header(value: Any) -> str:
    return re.sub(r'\s+', '', str(value or '')).lower()


def _positive_int(value: Any) -> int:
    try:
        return max(1, int(value or 1))
    except (TypeError, ValueError):
        return 1


def _int_list(value: Any) -> List[int]:
    if not isinstance(value, Iterable) or isinstance(value, (str, bytes)):
        return []
    result: List[int] = []
    for item in value:
        try:
            result.append(int(item))
        except (TypeError, ValueError):
            continue
    return _dedupe_ints(result)


def _dedupe_ints(values: Sequence[int]) -> List[int]:
    seen: Set[int] = set()
    result: List[int] = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result
