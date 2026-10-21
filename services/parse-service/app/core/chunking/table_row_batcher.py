from __future__ import annotations

import hashlib
import logging
from typing import Any, Dict, List, Sequence, Set

from .models import ChunkOptions
from .table_column_grouper import (
    extract_table_matrix,
    matrix_header_text,
    render_table_html,
    table_text_from_matrix,
)

logger = logging.getLogger(__name__)


def expand_long_table_items(
    items: List[Dict[str, Any]],
    options: ChunkOptions,
) -> List[Dict[str, Any]]:
    """把长表按行窗口展开为多个保留表头的 Table item。

    只处理「列数不多、行数很多」的长表。宽表应先经过
    `expand_wide_table_items()` 投影成多个子表，再逐个判断是否需要行分批。
    行分批只是内存与单次处理量的粗切，最终 600 字符粒度仍由官方
    chunker 决定，因此不会改变检索侧的分片口径。
    """

    if not options.table_long_row_batch_enabled:
        return items

    result: List[Dict[str, Any]] = []
    for item in items:
        if _is_already_batched(item) or not _is_long_table(item, options):
            result.append(item)
            continue

        try:
            batched = _split_table_rows(item, options)
        except Exception as error:
            _mark_batch_failure(item, error)
            logger.warning(
                '长表行分批失败，保留原始表格: table=%s error=%s',
                _table_debug_id(item),
                error,
                exc_info=True,
            )
            result.append(item)
            continue

        if not batched:
            result.append(item)
            continue

        logger.info(
            '长表行分批: table=%s items=%s',
            _table_debug_id(item),
            len(batched),
        )
        result.extend(batched)

    return result


def _is_already_batched(item: Dict[str, Any]) -> bool:
    metadata = item.get('metadata') or {}
    return bool(
        metadata.get('table_row_batch_optimized')
        or metadata.get('table_row_batch_failed')
    )


def _mark_batch_failure(item: Dict[str, Any], error: Any) -> None:
    metadata = item.setdefault('metadata', {})
    metadata['table_row_batch_failed'] = True
    metadata['table_row_batch_failure_reason'] = str(error)[:500]


def _is_long_table(
    item: Dict[str, Any],
    options: ChunkOptions,
) -> bool:
    if str(item.get('content_type') or '').lower() != 'table':
        return False

    matrix = extract_table_matrix(_raw_table_html(item))
    if len(matrix) < 2:
        return False

    data_rows = len(matrix) - 1
    return data_rows >= max(2, int(options.table_long_min_rows or 2))


def _split_table_rows(
    item: Dict[str, Any],
    options: ChunkOptions,
) -> List[Dict[str, Any]]:
    raw_html = _raw_table_html(item)
    matrix = extract_table_matrix(raw_html)
    if len(matrix) < 2:
        return []

    header = matrix[0]
    data_rows = matrix[1:]
    key_indices = _key_column_indices(header)
    batch_size = max(1, int(options.table_long_row_batch_size or 1))

    row_groups = _build_row_batches(data_rows, batch_size)
    has_oversized = _has_oversized_row(header, data_rows, options)
    if len(row_groups) <= 1 and not has_oversized:
        # 只有一批且没有超长行，没必要展开，交给官方 chunker 即可。
        return []

    parent_table_id = _parent_table_id(item)
    batch_count = len(row_groups)
    result: List[Dict[str, Any]] = []
    row_cursor = 1
    for batch_index, group in enumerate(row_groups, 1):
        batch_start = row_cursor
        row_cursor += len(group)

        segments = _segment_batch(
            header,
            group,
            key_indices,
            batch_start,
            options,
        )
        for segment in segments:
            result.append(
                _build_row_item(
                    item=item,
                    parent_table_id=parent_table_id,
                    header=segment['header'],
                    rows=segment['rows'],
                    batch_id=f'{parent_table_id}:batch:{batch_index}',
                    batch_index=batch_index,
                    batch_count=batch_count,
                    row_start=segment['row_start'],
                    row_end=segment['row_end'],
                    row_index=segment['row_index'],
                    fragment_index=segment['fragment_index'],
                    fragment_count=segment['fragment_count'],
                    cell_start=segment['cell_start'],
                    cell_end=segment['cell_end'],
                    oversized=segment['oversized'],
                )
            )

    return result


def _build_row_batches(
    data_rows: Sequence[Sequence[str]],
    batch_size: int,
) -> List[List[Sequence[str]]]:
    return [
        list(data_rows[start : start + batch_size])
        for start in range(0, len(data_rows), batch_size)
    ]


def _segment_batch(
    header: Sequence[str],
    rows: Sequence[Sequence[str]],
    key_indices: Sequence[int],
    batch_start: int,
    options: ChunkOptions,
) -> List[Dict[str, Any]]:
    """把一个行批次切成若干「保留表头」的 item 片段。

    正常行会合并成一个片段；单个超长行单独按单元格/文本继续拆。
    """

    limit = _oversized_limit(options)
    split_oversized = bool(options.table_long_row_split_oversized)
    header_chars = len(matrix_header_text(header))
    header_cell_count = len(header)

    segments: List[Dict[str, Any]] = []
    pending_rows: List[Sequence[str]] = []
    pending_start = batch_start
    pending_end = batch_start - 1

    for offset, row in enumerate(rows):
        row_index = batch_start + offset
        if split_oversized and (
            header_chars + _values_text_length(row) > limit
        ):
            _append_pending_segment(
                segments,
                header,
                pending_rows,
                pending_start,
                pending_end,
                header_cell_count,
            )
            pending_rows = []
            fragments = _split_oversized_row(
                header,
                row,
                key_indices,
                row_index,
                limit,
            )
            fragment_count = len(fragments)
            for fragment_index, fragment in enumerate(fragments, 1):
                segments.append(
                    {
                        'header': fragment['header'],
                        'rows': [fragment['row']],
                        'row_start': row_index,
                        'row_end': row_index,
                        'row_index': row_index,
                        'fragment_index': fragment_index,
                        'fragment_count': fragment_count,
                        'cell_start': fragment['cell_start'],
                        'cell_end': fragment['cell_end'],
                        'oversized': True,
                    }
                )
            continue

        if not pending_rows:
            pending_start = row_index
        pending_rows.append(row)
        pending_end = row_index

    _append_pending_segment(
        segments,
        header,
        pending_rows,
        pending_start,
        pending_end,
        header_cell_count,
    )
    return segments


def _append_pending_segment(
    segments: List[Dict[str, Any]],
    header: Sequence[str],
    rows: Sequence[Sequence[str]],
    row_start: int,
    row_end: int,
    header_cell_count: int,
) -> None:
    """把连续正常行写成保留表头的片段。"""

    if not rows:
        return
    segments.append(
        {
            'header': list(header),
            'rows': list(rows),
            'row_start': row_start,
            'row_end': row_end,
            'row_index': row_start,
            'fragment_index': 1,
            'fragment_count': 1,
            'cell_start': 1,
            'cell_end': header_cell_count,
            'oversized': False,
        }
    )


def _split_oversized_row(
    header: Sequence[str],
    row: Sequence[str],
    key_indices: Sequence[int],
    row_index: int,
    limit: int,
) -> List[Dict[str, Any]]:
    """单个超长行按单元格继续拆；单个超长单元格再按文本继续拆。"""

    cell_count = max(len(row), len(header))
    key_offsets = [
        index - 1
        for index in key_indices
        if 1 <= index <= cell_count
    ]
    key_offset_set: Set[int] = set(key_offsets)
    key_header = [_cell(header, index) for index in key_offsets]
    key_values = [_cell(row, index) for index in key_offsets]

    fragments: List[Dict[str, Any]] = []
    current_header: List[str] = []
    current_values: List[str] = []
    current_start = 0
    current_end = 0

    for offset in range(cell_count):
        if offset in key_offset_set:
            continue
        cell_header = _cell(header, offset)
        cell_value = _cell(row, offset)
        for piece in _split_cell_text(cell_value, limit):
            candidate_header = (
                list(key_header) + current_header + [cell_header]
            )
            candidate_values = (
                list(key_values) + current_values + [piece]
            )
            candidate_len = (
                len(matrix_header_text(candidate_header))
                + _values_text_length(candidate_values)
            )
            if current_header and candidate_len > limit:
                _append_oversized_fragment(
                    fragments,
                    key_header,
                    key_values,
                    current_header,
                    current_values,
                    row_index,
                    current_start,
                    current_end,
                )
                current_header = []
                current_values = []
            if not current_header:
                current_start = offset + 1
            current_header.append(cell_header)
            current_values.append(piece)
            current_end = offset + 1

    _append_oversized_fragment(
        fragments,
        key_header,
        key_values,
        current_header,
        current_values,
        row_index,
        current_start,
        current_end,
    )
    if not fragments:
        # 整行只有主键列，无法按单元格继续拆，整行保留。
        fragments.append(
            {
                'header': list(header),
                'row': list(row),
                'row_index': row_index,
                'cell_start': 1,
                'cell_end': cell_count,
            }
        )
    return fragments


def _append_oversized_fragment(
    fragments: List[Dict[str, Any]],
    key_header: Sequence[str],
    key_values: Sequence[str],
    current_header: Sequence[str],
    current_values: Sequence[str],
    row_index: int,
    cell_start: int,
    cell_end: int,
) -> None:
    """追加一个超长行片段，并重复主键列。"""

    if not current_header and not current_values:
        return
    fragments.append(
        {
            'header': list(key_header) + list(current_header),
            'row': list(key_values) + list(current_values),
            'row_index': row_index,
            'cell_start': cell_start,
            'cell_end': cell_end,
        }
    )


def _split_cell_text(value: str, limit: int) -> List[str]:
    text = str(value or '')
    if len(text) <= limit:
        return [text]
    return [
        text[start : start + limit]
        for start in range(0, len(text), limit)
    ]


def _build_row_item(
    *,
    item: Dict[str, Any],
    parent_table_id: str,
    header: Sequence[str],
    rows: Sequence[Sequence[str]],
    batch_id: str,
    batch_index: int,
    batch_count: int,
    row_start: int,
    row_end: int,
    row_index: int,
    fragment_index: int,
    fragment_count: int,
    cell_start: int,
    cell_end: int,
    oversized: bool,
) -> Dict[str, Any]:
    html_text = render_table_html(header, rows)
    table_text = table_text_from_matrix(header, rows)
    header_text = matrix_header_text(header)

    metadata = dict(item.get('metadata') or {})
    metadata.update(
        {
            'parent_table_id': parent_table_id,
            'row_batch_id': batch_id,
            'row_batch_index': batch_index,
            'row_batch_count': batch_count,
            'row_start': row_start,
            'row_end': row_end,
            'row_index': row_index,
            'row_fragment_index': fragment_index,
            'row_fragment_count': fragment_count,
            'table_cell_index_start': cell_start,
            'table_cell_index_end': cell_end,
            'is_oversized_row_split': oversized,
            'table_long_optimized': True,
            'table_row_batch_optimized': True,
            'table_text': table_text,
            'text_as_html': html_text,
            'table_header_text': header_text,
        }
    )
    # 官方 chunker 会给每个行批次生成随机 UUID 作为 table_id，每次运行都会变化。
    # 这里显式给出「父表 + 行批次」的确定性 id：每个批次仍然各自成组，同时保证
    # 重复解析同一份文档时 id 稳定。
    metadata['table_id'] = f'{parent_table_id}:row{batch_index}.{fragment_index}'
    metadata.pop('chunk_index', None)
    metadata.pop('num_carried_over_header_rows', None)

    result = dict(item)
    original_element_id = str(item.get('element_id') or '')
    suffix = f'row{batch_index}.{fragment_index}'
    result['element_id'] = (
        f'{original_element_id}:{suffix}'
        if original_element_id
        else f'table:{parent_table_id}:{suffix}'
    )
    result['type'] = 'Table'
    result['content_type'] = 'table'
    result['text'] = html_text
    result['metadata'] = metadata
    return result


def _has_oversized_row(
    header: Sequence[str],
    data_rows: Sequence[Sequence[str]],
    options: ChunkOptions,
) -> bool:
    if not options.table_long_row_split_oversized:
        return False
    limit = _oversized_limit(options)
    header_chars = len(matrix_header_text(header))
    return any(
        header_chars + _values_text_length(row) > limit
        for row in data_rows
    )


def _oversized_limit(options: ChunkOptions) -> int:
    # 解析侧单行兜底上限：优先使用异常表兜底窗口，至少为普通窗口。
    return max(
        int(options.table_max_characters or 0),
        int(options.max_characters or 0),
        1,
    )


def _key_column_indices(header: Sequence[str]) -> List[int]:
    """长表行分批时重复的主键列：优先第一列。"""

    return [1] if header else []


def _values_text_length(values: Sequence[str]) -> int:
    return sum(len(str(value or '')) for value in values)


def _cell(values: Sequence[str], offset: int) -> str:
    if offset < 0 or offset >= len(values):
        return ''
    return str(values[offset] or '').strip()


def _raw_table_html(item: Dict[str, Any]) -> str:
    metadata = item.get('metadata') or {}
    return str(
        metadata.get('text_as_html')
        or item.get('text')
        or ''
    )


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
