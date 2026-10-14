from __future__ import annotations

import logging
import re
from dataclasses import replace
from typing import Any, Dict, Iterable, Iterator, List, Optional

from lxml import html as lxml_html

from unstructured.chunking.basic import chunk_elements
from unstructured.chunking.title import chunk_by_title
from unstructured.documents.elements import Element

from app.core.utils import config

from .adapter import (
    element_to_item,
    is_image_item,
    item_to_element,
    normalize_item,
)
from .models import ChunkOptions
from .table_column_grouper import expand_wide_table_items
from .table_markdown import build_table_markdown_fields
from .table_row_batcher import expand_long_table_items

logger = logging.getLogger(__name__)

# 与入库侧保持同一判定：只匹配真正的 HTML 标签（标签名以字母开头）。
# 不能写成 `<[^>]+>`：会把 "<|设计经验|>" 之类的占位符误判成 HTML，
# 导致解析侧放行、入库侧拒绝的不一致。
HTML_TAG_RE = re.compile(
    r'</?[A-Za-z][A-Za-z0-9:_-]*(?:\s[^<>]*)?/?>'
)

# 只拦解析器生成的表格结构标签。用户正文、MD 代码块和接口文档里的
# <token> / <request> / <div> 等内容不是 HTML 容器，不能当成脏数据。
TABLE_HTML_TAG_RE = re.compile(
    r'</?(?:table|thead|tbody|tfoot|tr|td|th|caption|colgroup|col)'
    r'(?:\s[^<>]*)?/?>',
    re.IGNORECASE,
)


def _is_sheet_marker(item: Dict[str, Any]) -> bool:
    """判断元素是否为合成的 Excel 工作表边界标记。"""

    return bool((item.get('metadata') or {}).get('xlsx_sheet_marker'))


def _is_md_code_item(item: Dict[str, Any]) -> bool:
    """Markdown 围栏代码每次独立切片，避免不同语言代码被合并。"""
    metadata = item.get('metadata') or {}
    return (
        str(item.get('content_type') or '').strip().lower() == 'code'
        and bool(metadata.get('md_code_block'))
    )


def _drop_sheet_markers(
    items: Iterable[Dict[str, Any]],
) -> Iterator[Dict[str, Any]]:
    """丢弃合成的工作表标记，只用于关闭切片、没有边界的分支。"""

    return (item for item in items if not _is_sheet_marker(item))


def chunk_items(
    items: Iterable[Dict[str, Any]],
    options: Optional[ChunkOptions] = None,
) -> List[Dict[str, Any]]:
    """对解析元素执行统一字符切片。"""

    opts = options or ChunkOptions.from_config()
    normalized_items = [normalize_item(item) for item in items]

    if not opts.enabled:
        # 关闭切片时没有工作表边界可用，但合成标记仍不是文档内容。
        return _attach_context(
            _renumber_items(_drop_sheet_markers(normalized_items)),
            opts,
        )

    output: List[Dict[str, Any]] = []
    pending: List[Dict[str, Any]] = []

    for item in normalized_items:
        if _is_sheet_marker(item):
            # 工作表边界：先把上一张表切完，再丢弃标记自身。
            # 标记只是 excel_service 合成的分段锚点，不能进入任何 chunk。
            output.extend(_chunk_pending(pending, opts))
            pending = []
            continue

        if is_image_item(item):
            output.extend(_chunk_pending(pending, opts))
            pending = []
            output.extend(
                _chunk_pending([item], opts, image_only=True)
            )
            continue

        if _is_md_code_item(item):
            output.extend(_chunk_pending(pending, opts))
            pending = []
            output.extend(_chunk_pending([item], opts))
            continue

        expanded = _expand_table_structures([item], opts)
        if expanded and all(
            _is_table_adaptive_item(sub) for sub in expanded
        ):
            # 列分组失败的异常表单独成组，只用它自己放大兜底窗口，
            # 避免把同一 pending 里的普通文本也一起放大。
            output.extend(_chunk_pending(pending, opts))
            pending = []
            output.extend(
                _chunk_pending(
                    expanded,
                    opts,
                    table_adaptive_fallback=True,
                )
            )
            continue

        pending.extend(expanded)

    output.extend(_chunk_pending(pending, opts))
    return _attach_context(_renumber_items(output), opts)


def iter_chunk_items(
    items: Iterable[Dict[str, Any]],
    options: Optional[ChunkOptions] = None,
) -> Iterator[Dict[str, Any]]:
    """长文档流式切片入口：从迭代器读取元素，分批切片后统一附加上下文。

    与 chunk_items 的区别仅在输入方式：元素按图片边界分段消费，
    不再先把全部原始元素复制成列表；段内切片规则、最终顺序和前后文
    生成方式与 chunk_items 完全一致，两张入口产出的 chunk 可对齐。
    """

    opts = options or ChunkOptions.from_config()

    if not opts.enabled:
        normalized = _drop_sheet_markers(
            normalize_item(item) for item in items
        )
        yield from _attach_context(_renumber_items(normalized), opts)
        return

    output: List[Dict[str, Any]] = []
    pending: List[Dict[str, Any]] = []

    for raw_item in items:
        item = normalize_item(raw_item)
        if _is_sheet_marker(item):
            # 与 chunk_items 一致：工作表边界断开 pending，标记不入块。
            output.extend(_chunk_pending(pending, opts))
            pending = []
            continue

        if is_image_item(item):
            # 图片是天然分段边界，与 chunk_items 保持一致
            output.extend(_chunk_pending(pending, opts))
            pending = []
            output.extend(_chunk_pending([item], opts, image_only=True))
            continue

        if _is_md_code_item(item):
            output.extend(_chunk_pending(pending, opts))
            pending = []
            output.extend(_chunk_pending([item], opts))
            continue

        expanded = _expand_table_structures([item], opts)
        if expanded and all(
            _is_table_adaptive_item(sub) for sub in expanded
        ):
            output.extend(_chunk_pending(pending, opts))
            pending = []
            output.extend(
                _chunk_pending(
                    expanded,
                    opts,
                    table_adaptive_fallback=True,
                )
            )
            continue

        pending.extend(expanded)

    output.extend(_chunk_pending(pending, opts))

    # 最终顺序确定后才能生成 prev/next、caption 与 section_path
    yield from _attach_context(_renumber_items(output), opts)


def _chunk_pending(
    items: List[Dict[str, Any]],
    options: ChunkOptions,
    image_only: bool = False,
    table_adaptive_fallback: bool = False,
) -> List[Dict[str, Any]]:
    """把一段连续元素交给官方 chunker；图片只与自身同组。"""

    if not items:
        return []

    if table_adaptive_fallback:
        effective_options = _table_chunk_options(items, options)
    elif image_only:
        # 图片正文是「OCR 正文 + VLM 说明」拼成的一条长文本，续块的
        # 字符级 overlap 会把上块尾部复制进下块，形成重复内容。
        # 图片是独立语义单元，续块之间不需要 overlap；默认 0。
        effective_options = replace(
            options,
            overlap=options.image_chunk_overlap,
        )
    else:
        effective_options = options

    elements: List[Element] = []
    for item in items:
        element = item_to_element(
            item,
            image_as_text=image_only,
        )
        if element is not None:
            elements.append(element)

    if not elements:
        return []

    chunks = _run_chunker(elements, effective_options)
    logger.info(
        '字符切片: 输入 %s 个元素，输出 %s 个 chunk，策略=%s',
        len(elements),
        len(chunks),
        options.strategy,
    )
    result = [element_to_item(chunk, options) for chunk in chunks]
    if image_only:
        for item in result:
            item.setdefault('metadata', {})[
                'chunking_scope'
            ] = 'image_only'
    if table_adaptive_fallback:
        for item in result:
            item.setdefault('metadata', {})[
                'chunking_scope'
            ] = 'table_adaptive_fallback'
    return result


def _expand_table_structures(
    items: List[Dict[str, Any]],
    options: ChunkOptions,
) -> List[Dict[str, Any]]:
    """按「先列分组、再行分批」展开宽表和长表；非表格原样返回。"""

    if not items:
        return items

    if not any(
        str(item.get('content_type') or '') == 'table'
        for item in items
    ):
        return items

    expanded = expand_wide_table_items(items, options)
    expanded = expand_long_table_items(expanded, options)
    return expanded


def _is_table_adaptive_item(item: Dict[str, Any]) -> bool:
    """判断表格列分组是否失败，需要走自适应窗口兜底。"""

    if str(item.get('content_type') or '') != 'table':
        return False
    metadata = item.get('metadata') or {}
    return bool(metadata.get('table_column_group_failed'))


def _table_header_row_measure(item: Dict[str, Any]) -> int:
    """测量官方 chunker 实际看到的表头行长度，不把 HTML 标签算进去。"""

    metadata = item.get('metadata') or {}
    raw_html = str(
        metadata.get('text_as_html') or item.get('text') or ''
    )
    if '<table' not in raw_html.lower():
        return 0

    try:
        root = lxml_html.fromstring(raw_html)
        rows = root.xpath('.//tr[1]')
        if not rows:
            return 0
        cells = rows[0].xpath('./th|./td')
        values = [
            ' '.join(cell.text_content().split())
            for cell in cells
            if cell.text_content().strip()
        ]
        return len(' '.join(values))
    except Exception:
        return 0


def _table_chunk_options(
    items: List[Dict[str, Any]],
    options: ChunkOptions,
) -> ChunkOptions:
    """按表头长度计算列分组失败时的异常表兜底窗口。"""

    if not options.table_adaptive_max_enabled:
        return options

    header_len = max(
        (_table_header_row_measure(item) for item in items),
        default=0,
    )
    if header_len <= 0:
        return options

    required = header_len * 2 + int(options.table_header_min_budget or 0)
    table_max = min(
        int(options.table_max_characters),
        max(int(options.max_characters), required),
    )
    if table_max <= options.max_characters:
        return options

    logger.info(
        '表格列分组失败，启用自适应兜底窗口: header_len=%s, required=%s, table_max=%s, text_max=%s',
        header_len,
        required,
        table_max,
        options.max_characters,
    )
    return replace(
        options,
        max_characters=table_max,
        new_after_n_chars=table_max,
        combine_text_under_n_chars=min(
            options.combine_text_under_n_chars,
            table_max,
        ),
    )


def _run_chunker(
    elements: List[Element],
    options: ChunkOptions,
) -> List[Element]:
    """按配置调用官方 basic 或 by_title chunker。"""

    common_kwargs = {
        'max_characters': options.max_characters,
        'new_after_n_chars': options.new_after_n_chars,
        'overlap': options.overlap,
        'overlap_all': options.overlap_all,
        # 内部必须保留 orig_elements，用于恢复项目自定义元数据。
        'include_orig_elements': True,
        'repeat_table_headers': options.repeat_table_headers,
        'skip_table_chunking': options.skip_table_chunking,
    }

    if options.strategy == 'by_title':
        return chunk_by_title(
            elements,
            combine_text_under_n_chars=(
                options.combine_text_under_n_chars
            ),
            multipage_sections=options.multipage_sections,
            **common_kwargs,
        )

    return chunk_elements(elements, **common_kwargs)


def _renumber_items(
    items: Iterable[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """过滤空元素并重排 element_id。"""

    result: List[Dict[str, Any]] = []
    for item in items:
        if not is_image_item(item) and not _plain_text(item):
            continue

        normalized = dict(item)
        normalized['element_id'] = str(len(result))
        normalized.setdefault('doc_id', None)
        normalized.setdefault('parent_id', None)
        result.append(normalized)

    return result


def mark_pre_chunked_chunks(
    items: List[Dict[str, Any]],
    options: ChunkOptions,
) -> List[Dict[str, Any]]:
    """给解析侧画出的最终 chunk 打标，供主服务跳过二次切片。

    只由 Markdown 切片出口调用。其余格式（PDF / DOCX / Excel / 图片等）
    仍要保留主服务现有的二次切片行为，所以不能在通用切片出口无差别打标。
    """
    total = len(items)
    for index, item in enumerate(items):
        metadata = item.setdefault('metadata', {})
        metadata['pre_chunked'] = True
        metadata['chunking_owner'] = 'unstructured_parser'
        metadata['chunking_strategy'] = options.strategy
        metadata['chunk_count'] = total
        metadata['parser_chunk_index'] = index
    return items


def _attach_context(
    items: List[Dict[str, Any]],
    options: ChunkOptions,
) -> List[Dict[str, Any]]:
    """在最终 chunk 上补充章节、图注、表题和前后文邻居。"""

    if not options.context_enabled or not items:
        return items

    _assign_group_fields(items)

    text_by_id = {
        str(item.get('element_id') or ''): _plain_text(item)
        for item in items
    }

    for index, item in enumerate(items):
        context = _build_item_context(
            items,
            index,
            options,
            text_by_id=text_by_id,
        )
        metadata = item.setdefault('metadata', {})
        if str(item.get('content_type') or '') == 'table':
            header_text = _extract_table_header(item)
            if header_text:
                metadata['table_header_text'] = header_text

            # 每个最终表格 chunk 都根据自身 HTML 生成 Markdown。
            # TableChunk 拆分后，text_as_html 已经包含续块表头，
            # 因此 Markdown 也只描述当前 chunk，不会错误拼接其他分块。
            markdown_fields = build_table_markdown_fields(item)
            if markdown_fields:
                metadata.update(markdown_fields)

        metadata['context'] = context
        item['embedding_text'] = _build_embedding_text(
            item,
            context,
            options,
        )
        if str(item.get('content_type') or '') != 'table':
            if not metadata.get('context_overlay_disabled'):
                item['text'] = _overlay_neighbor_text(
                    _plain_text(item),
                    context.get('prev_text_tail'),
                    context.get('next_text_head'),
                )

        for key in (
            'table_markdown',
            'table_markdown_version',
            'table_markdown_row_count',
            'table_markdown_column_count',
            'table_has_merged_cells',
            'table_merged_cell_count',
        ):
            metadata.pop(key, None)

    _validate_table_headers(items)
    return items


def _assign_group_fields(items: List[Dict[str, Any]]) -> None:
    """给同一图片或同一表格产生的多个 chunk 建立分组关系。"""

    groups: Dict[str, List[Dict[str, Any]]] = {}
    for index, item in enumerate(items):
        group_id = _group_id_for_item(item, index)
        if not group_id:
            continue
        metadata = item.setdefault('metadata', {})
        metadata['chunk_group_id'] = group_id
        groups.setdefault(group_id, []).append(item)

    for group_items in groups.values():
        total = len(group_items)
        for group_index, item in enumerate(group_items, 1):
            metadata = item.setdefault('metadata', {})
            metadata['chunk_group_index'] = group_index
            metadata['chunk_group_count'] = total


def _group_id_for_item(
    item: Dict[str, Any],
    index: int,
) -> str:
    """生成图片或表格分组 ID；普通文本返回空字符串。"""

    metadata = item.get('metadata') or {}
    source_ids = metadata.get('source_element_ids') or []
    source_key = ','.join(str(value) for value in source_ids)

    if str(item.get('content_type') or '') == 'table':
        table_id = str(metadata.get('table_id') or '').strip()
        return f'table:{table_id or source_key or index}'

    if is_image_item(item):
        occurrence_id = str(
            metadata.get('docx_image_occurrence_id')
            or metadata.get('image_occurrence_id')
            or ''
        ).strip()
        if occurrence_id:
            # 同一图片资产可能出现在不同位置，每个位置各自成组。
            return f'image_occurrence:{occurrence_id}'

        asset_id = str(
            metadata.get('docx_image_asset_id')
            or metadata.get('image_asset_id')
            or ''
        ).strip()
        if asset_id and source_key:
            return f'image_asset:{asset_id}:{source_key}'

        return f'image:{source_key or index}'

    return ''


def _build_item_context(
    items: List[Dict[str, Any]],
    index: int,
    options: ChunkOptions,
    text_by_id: Dict[str, str],
) -> Dict[str, Any]:
    """构造单个 chunk 的上下文对象。"""

    item = items[index]
    metadata = item.get('metadata') or {}
    group_id = str(metadata.get('chunk_group_id') or '')
    prev_id = _adjacent_chunk_id(items, index, direction=-1)
    next_id = _adjacent_chunk_id(items, index, direction=1)
    context_prev_id = _nearest_context_chunk_id(
        items,
        index,
        group_id,
        direction=-1,
    )
    context_next_id = _nearest_context_chunk_id(
        items,
        index,
        group_id,
        direction=1,
    )

    prev_text = text_by_id.get(str(context_prev_id or ''), '')
    next_text = text_by_id.get(str(context_next_id or ''), '')
    section_path = _section_path(metadata)

    return {
        'section_path': section_path,
        'chapter_id': metadata.get('chapter_id'),
        'chapter_title': _chapter_title(metadata, section_path),
        'caption': _caption_for_item(items, index, options),
        'page': metadata.get('page'),
        'bbox': metadata.get('bbox'),
        'group_id': group_id,
        'prev_chunk_id': prev_id,
        'next_chunk_id': next_id,
        'context_prev_chunk_id': context_prev_id,
        'context_next_chunk_id': context_next_id,
        'prev_text_tail': _clip_text(
            prev_text,
            options.context_neighbor_chars,
            from_tail=True,
        ),
        'next_text_head': _clip_text(
            next_text,
            options.context_neighbor_chars,
            from_tail=False,
        ),
    }


def _sheet_boundary(metadata: Dict[str, Any]) -> str:
    """取 Excel 工作表边界键；非 Excel 元素返回空串。"""

    return str(metadata.get('xlsx_sheet') or '').strip()


def _same_sheet_boundary(
    left: Dict[str, Any],
    right: Dict[str, Any],
) -> bool:
    """判断两个 chunk 是否同一张工作表；非 Excel 一律视为同界。"""

    left_boundary = _sheet_boundary(left)
    right_boundary = _sheet_boundary(right)
    if not left_boundary or not right_boundary:
        return True
    return left_boundary == right_boundary


def _adjacent_chunk_id(
    items: List[Dict[str, Any]],
    index: int,
    direction: int,
) -> str:
    """取紧邻的最终 chunk ID；跨工作表不连边。"""

    target = index + direction
    if target < 0 or target >= len(items):
        return ''
    if not _same_sheet_boundary(
        items[index].get('metadata') or {},
        items[target].get('metadata') or {},
    ):
        return ''
    return str(items[target].get('element_id') or '')


def _nearest_context_chunk_id(
    items: List[Dict[str, Any]],
    index: int,
    group_id: str,
    direction: int,
) -> str:
    """跳过同一图片或表格的其他 chunk，寻找最近的外部正文。"""

    owner_metadata = items[index].get('metadata') or {}
    target = index + direction
    while 0 <= target < len(items):
        candidate = items[target]
        metadata = candidate.get('metadata') or {}
        if not _same_sheet_boundary(owner_metadata, metadata):
            # 工作表边界：前后文只在本表内取，避免 A 表内容串进 B 表。
            break
        candidate_group = str(metadata.get('chunk_group_id') or '')
        if group_id and candidate_group == group_id:
            target += direction
            continue
        if _is_context_text_item(candidate):
            return str(candidate.get('element_id') or '')
        target += direction
    return ''


def _section_path(metadata: Dict[str, Any]) -> List[str]:
    """提取章节路径。"""

    candidates = [
        metadata.get('chapter_path'),
        (metadata.get('chapter_meta') or {}).get('chapter_path'),
        (metadata.get('chapter_tree') or {}).get('chapter_path'),
    ]
    for candidate in candidates:
        if isinstance(candidate, (list, tuple)):
            path = [str(value) for value in candidate if value]
            if path:
                return path

    # Excel 没有章节体系，用工作表名充当章节路径，
    # 保证不同工作表的内容在检索结果里可区分。
    sheet_name = metadata.get('xlsx_sheet')
    if sheet_name:
        return [str(sheet_name)]

    title = metadata.get('chapter_title') or metadata.get('title')
    return [str(title)] if title else []


def _chapter_title(
    metadata: Dict[str, Any],
    section_path: List[str],
) -> str:
    """提取当前章节标题。"""

    title = metadata.get('chapter_title') or metadata.get('title')
    if title:
        return str(title)
    return section_path[-1] if section_path else ''


def _caption_for_item(
    items: List[Dict[str, Any]],
    index: int,
    options: ChunkOptions,
) -> str:
    """取图注或表题，优先使用显式元数据，其次扫描邻近短文本。"""

    item = items[index]
    metadata = item.get('metadata') or {}

    # 图片被切成多个 chunk 时，图注只保留在首块。
    # 续块继续携带同一段 caption 会在每条 embedding_text 里重复
    # 「图注：...」，放大冗余。只对图片续块生效，不影响表格。
    content_type = str(item.get('content_type') or '').lower()
    is_image_chunk = bool(
        content_type == 'image'
        or str(metadata.get('image_origin') or '').strip()
    )
    if is_image_chunk and metadata.get('is_continuation'):
        return ''

    for key in (
        'figure_caption',
        'table_caption',
        'caption',
    ):
        value = str(metadata.get(key) or '').strip()
        if value:
            return _clip_text(
                value,
                options.context_caption_max_chars,
                from_tail=False,
            )

    current_group = str(metadata.get('chunk_group_id') or '')
    candidates = list(range(index - 1, max(-1, index - 3), -1))
    candidates += list(range(index + 1, min(len(items), index + 3)))
    for candidate_index in candidates:
        candidate = items[candidate_index]
        candidate_metadata = candidate.get('metadata') or {}
        candidate_group = str(
            candidate_metadata.get('chunk_group_id') or ''
        )
        if current_group and candidate_group == current_group:
            continue
        if not _is_context_text_item(candidate):
            continue
        caption = _extract_caption_text(
            _plain_text(candidate),
            options.context_caption_max_chars,
        )
        if caption:
            return caption

    return ''


def _extract_caption_text(text: str, limit: int) -> str:
    """从邻近正文中抽出图注或表题，兼容标题与正文同块。"""

    value = re.sub(r'\s+', ' ', str(text or '')).strip()
    if not value:
        return ''

    pattern = re.compile(
        r'(?:图|表|Figure|Table)\s*'
        r'(?:\d+(?:[.\-—－]\d+)*|[一二三四五六七八九十百]+)'
    )
    match = pattern.search(value)
    if not match:
        return ''

    return _clip_text(
        value[match.start():],
        limit,
        from_tail=False,
    )


def _is_context_text_item(item: Dict[str, Any]) -> bool:
    """判断元素能否作为图片或表格的正文上下文。"""

    content_type = str(item.get('content_type') or '').strip().lower()
    if content_type not in {'text', 'code'}:
        return False
    return not is_image_item(item)


def _html_to_plain(value: Any) -> str:
    """把任意文本转为纯文本。

    embedding_text 同时喂给 dense vector 和 BM25，必须保证不含 HTML 标签。
    图片（尤其是 PPT/扫描图）的 OCR 结果可能是表格 HTML，旧实现只对
    content_type=table 做清洗，导致图片正文与 caption 里的标签一路带到
    embedding_text，在 strict 模式下被硬校验拒绝整份文档。
    """

    text = str(value or '').strip()
    if not text:
        return ''
    if not HTML_TAG_RE.search(text):
        return text
    return _html_to_text(text)


def _force_plain_text(value: Any) -> str:
    """清洗后仍残留标签时兜底剥离，避免 strict 校验直接拒绝整单。"""

    result = _html_to_plain(value)
    if HTML_TAG_RE.search(result):
        logger.warning(
            "embedding_text 清洗后仍残留 HTML 标签，已强制剥离: %s",
            str(result)[:120],
        )
        result = ' '.join(re.sub(r'<[^>]+>', ' ', result).split())
    return result


def _plain_text(item: Dict[str, Any]) -> str:
    """用于上下文和向量化的纯文本；任何来源都不返回 HTML。"""

    metadata = item.get('metadata') or {}
    content_type = str(item.get('content_type') or '').strip().lower()
    raw_text = str(item.get('text') or '').strip()

    if content_type == 'table':
        table_text = str(metadata.get('table_text') or '').strip()
        if table_text and not HTML_TAG_RE.search(table_text):
            # table_text 是入库与官方 chunker 共用的纯文本，优先直接复用。
            return table_text
        # 缺失 table_text 时正文是表格 HTML；即使有 table_text，也要兜底
        # 防它自身带标签，避免解析侧放行、入库侧拒绝。
        source = table_text or raw_text
        return _force_plain_text(source)

    # 图片识别正文可能包含 OCR 还原出的表格 HTML，不能原样进入 embedding。
    return _force_plain_text(raw_text)


def _extract_table_header(item: Dict[str, Any]) -> str:
    """从表格 HTML 中提取表头；没有 th 时使用第一行。"""

    metadata = item.get('metadata') or {}
    raw_html = str(
        metadata.get('text_as_html') or item.get('text') or ''
    )
    if '<table' not in raw_html.lower():
        return ''

    try:
        root = lxml_html.fromstring(raw_html)
        header_cells = root.xpath('.//th')
        if not header_cells:
            first_row = root.xpath('.//tr[1]')
            header_cells = first_row[0].xpath('./th|./td') if first_row else []
        values = [
            ' '.join(cell.text_content().split())
            for cell in header_cells
            if cell.text_content().strip()
        ]
        return ' | '.join(values)
    except Exception:
        return ''


def _normalize_header_match(text: str) -> str:
    """去空白和分隔符，用于判断表头是否出现在切片正文里。"""
    return re.sub(r"[\s|]+", "", str(text or ""))


def _table_chunk_index(item: Dict[str, Any]) -> int:
    """安全读取表格 chunk_index，供续块排序使用。"""

    metadata = item.get("metadata") or {}
    try:
        return int(metadata.get("chunk_index") or 0)
    except (TypeError, ValueError):
        return 0


def _validate_table_headers(items: List[Dict[str, Any]]) -> None:
    """校验每个表格续块是否都带表头。

    同一张表拆分后共享 table_id；chunk_index > 0 的续块必须含表头。
    缺失时记录 warning；开启 CHUNKING_REQUIRE_TABLE_HEADERS 时直接抛错。
    """
    if not config.CHUNKING_TABLE_HEADER_CHECK_ENABLED:
        return

    groups: Dict[str, List[Dict[str, Any]]] = {}
    for item in items:
        if str(item.get("content_type") or "") != "table":
            continue
        metadata = item.get("metadata") or {}
        table_id = str(metadata.get("table_id") or "")
        if not table_id:
            continue
        groups.setdefault(table_id, []).append(item)

    violations: List[str] = []
    for table_id, chunks in groups.items():
        if len(chunks) <= 1:
            continue
        chunks.sort(key=_table_chunk_index)
        header = _normalize_header_match(_extract_table_header(chunks[0]))
        if not header:
            continue
        for item in chunks:
            metadata = item.get("metadata") or {}
            if int(metadata.get("chunk_index") or 0) <= 0:
                continue
            if header not in _normalize_header_match(_plain_text(item)):
                violations.append(
                    f"table_id={table_id}, "
                    f"chunk_index={metadata.get('chunk_index')}"
                )

    if not violations:
        return

    message = (
        "表格切片缺失表头: count=%s, samples=%s"
        % (len(violations), violations[:10])
    )
    # 超长表头、离群表格或官方 chunker 的保护逻辑都可能导致续块缺表头。
    # 这里只记录告警，绝不能再抛错触发整单回退到原始大表；
    # CHUNKING_REQUIRE_TABLE_HEADERS 仅保留兼容，不再参与抛错。
    logger.warning(message)


def _build_embedding_text(
    item: Dict[str, Any],
    context: Dict[str, Any],
    options: ChunkOptions,
) -> str:
    """构造向量化专用文本，正式 text 保持原样。"""

    content_type = str(item.get('content_type') or 'text')
    body = _plain_text(item)

    prefix_parts: List[str] = []
    section_path = context.get('section_path') or []
    # 所有进入 embedding_text 的片段先统一清洗，否则前端/OCR 传来的
    # HTML 会在 strict 校验处直接废掉整份文档；正式 text 不受影响。
    cleaned_section_path = [
        part for part in (
            _force_plain_text(value) for value in section_path
        ) if part
    ]
    if cleaned_section_path:
        prefix_parts.append('章节：' + ' > '.join(cleaned_section_path))

    column_group_name = _force_plain_text(
        (item.get('metadata') or {}).get('column_group_name')
    )
    if column_group_name:
        prefix_parts.append('字段分组：' + column_group_name)

    caption = _force_plain_text(context.get('caption'))
    if caption:
        label = '表题' if content_type == 'table' else '图注'
        prefix_parts.append(f'{label}：{caption}')

    if content_type == 'table':
        header = _extract_table_header(item)
        header = _html_to_plain(header)
        markdown = str(
            (item.get('metadata') or {}).get('table_markdown') or ''
        ).strip()
        table_text = str(
            (item.get('metadata') or {}).get('table_text') or ''
        ).strip()
        header_in_body = bool(
            header
            and table_text
            and _normalize_header_match(header)
            in _normalize_header_match(table_text)
        )
        if header and not header_in_body:
            header_for_text = re.sub(r'\s*\|\s*', ' ', header).strip()
            prefix_parts.append('表头：' + header_for_text)

        if table_text:
            # dense vector 与 BM25 优先使用纯文本表格：
            # 不引入 Markdown 的 |、--- 和空单元格占位符号。
            body_part = '表格内容：' + table_text
        elif markdown:
            # 仅在缺失 table_text 时保留 Markdown 兜底。
            body_part = '表格：\n' + markdown
        else:
            body_part = '表格内容：' + body
    elif is_image_item(item):
        body_part = '图片内容：' + body
    else:
        body_part = body

    if options.context_include_neighbors:
        prev_text = str(context.get('prev_text_tail') or '').strip()
        next_text = str(context.get('next_text_head') or '').strip()
    else:
        prev_text = ''
        next_text = ''

    # 相邻上下文必须保留；先为章节/标题/前后文预留字符，再截正文。
    reserved = sum(len(part) + 1 for part in prefix_parts)
    reserved += len(prev_text) + len(next_text)
    body_limit = max(
        1,
        int(options.context_embedding_max_chars or 1) - reserved,
    )
    preserve_newlines = content_type == 'table'
    body_part = _clip_text(
        body_part,
        body_limit,
        from_tail=False,
        preserve_newlines=preserve_newlines,
    )
    body_part = _overlay_neighbor_text(body_part, prev_text, next_text)

    parts = prefix_parts + [body_part]
    result = _clip_text(
        '\n'.join(parts),
        options.context_embedding_max_chars,
        from_tail=False,
        preserve_newlines=preserve_newlines,
    )
    # dense vector 与 BM25 共用 embedding_text。只拦解析器生成的表格
    # 结构标签；MD 正文、HTML/XML 代码块和 <token> 等占位符必须放行。
    if content_type == 'table' and TABLE_HTML_TAG_RE.search(result):
        raise ValueError(
            'embedding_text 仍包含表格 HTML 标签: ' + result[:120]
        )
    return result


def _overlay_neighbor_text(
    body: str,
    prev_text: Any,
    next_text: Any,
) -> str:
    """把前后邻居直接叠加到正文，不添加“前文/后文”标签。"""
    current = str(body or '').strip()
    prev_value = str(prev_text or '').strip()
    next_value = str(next_text or '').strip()

    parts: List[str] = []
    if prev_value and not current.startswith(prev_value):
        parts.append(prev_value)
    if current:
        parts.append(current)
    if next_value and not current.endswith(next_value):
        parts.append(next_value)
    return '\n'.join(parts)


def _clip_text(
    text: str,
    limit: int,
    from_tail: bool,
    preserve_newlines: bool = False,
) -> str:
    """截取文本；Markdown 表格保留换行，其他文本统一空白。"""

    value = str(text or '').replace('\r\n', '\n').replace('\r', '\n')

    if preserve_newlines:
        value = re.sub(r'[ \t]+', ' ', value)
        value = re.sub(r'\n{3,}', '\n\n', value).strip()
    else:
        value = re.sub(r'\s+', ' ', value).strip()

    limit = max(1, int(limit or 1))
    if len(value) <= limit:
        return value

    if preserve_newlines:
        clipped = value[:limit]
        line_break = clipped.rfind('\n')
        if line_break > 0:
            clipped = clipped[:line_break]
        return clipped.rstrip()

    return value[-limit:] if from_tail else value[:limit]


def _html_to_text(value: str) -> str:
    """把 HTML 表格转成纯文本。"""

    text = str(value or '').strip()
    if not text:
        return ''
    try:
        root = lxml_html.fromstring(text)
        for node in root.xpath('.//script|.//style'):
            node.drop_tree()
        return ' '.join(root.text_content().split())
    except Exception:
        return ' '.join(re.sub(r'<[^>]+>', ' ', text).split())
