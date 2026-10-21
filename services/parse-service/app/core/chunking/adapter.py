from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from lxml import html as lxml_html
from unstructured.documents.elements import (
    CodeSnippet,
    Element,
    ElementMetadata,
    NarrativeText,
    Table,
    Title,
)

from .models import ChunkOptions


TEXT_CONTENT_TYPE = 'text'
TABLE_CONTENT_TYPE = 'table'
IMAGE_CONTENT_TYPE = 'image'
CODE_CONTENT_TYPE = 'code'

_TYPE_TO_CONTENT_TYPE = {
    'Table': TABLE_CONTENT_TYPE,
    'Image': IMAGE_CONTENT_TYPE,
    'Code': CODE_CONTENT_TYPE,
    'CodeSnippet': CODE_CONTENT_TYPE,
}

_CONTENT_TYPE_TO_TYPE = {
    TABLE_CONTENT_TYPE: 'Table',
    IMAGE_CONTENT_TYPE: 'Image',
    CODE_CONTENT_TYPE: 'CodeSnippet',
}

# 这些来源的元素本身就是一次图片识别结果，必须单独成组切片。
# 图片文本不能与前后正文混合，但可以按自身长度拆成多个图片 chunk。
# 整页 OCR 不在这里，原因是整页 OCR 产出的是正文行，仍需要进入普通字符 chunker。
_IMAGE_CONTENT_ORIGINS = {
    'ocr',
    'vlm',
    'ocr+vlm',
    'docx_media',
    'pdf_figure',
    'pdf_page_vlm',
    'pdf_page_merge',
}


def is_image_item(item: Dict[str, Any]) -> bool:
    """判断元素是否为需要单独成组切片的图片识别结果。"""

    content_type = str(item.get('content_type') or '').strip().lower()
    if content_type == IMAGE_CONTENT_TYPE:
        return True

    # 图片识别出的表格仍应交给官方表格切片，不能整块绕过。
    if content_type == TABLE_CONTENT_TYPE:
        return False

    metadata = item.get('metadata') or {}
    origin = str(metadata.get('image_origin') or '').strip().lower()
    return origin in _IMAGE_CONTENT_ORIGINS


def normalize_item(item: Dict[str, Any]) -> Dict[str, Any]:
    """统一元素字段，确保 content_type 和 metadata 存在。"""

    normalized = dict(item)
    metadata = dict(normalized.get('metadata') or {})
    normalized['metadata'] = metadata

    content_type = str(
        normalized.get('content_type') or ''
    ).strip().lower()
    if not content_type:
        content_type = _TYPE_TO_CONTENT_TYPE.get(
            str(normalized.get('type') or ''),
            TEXT_CONTENT_TYPE,
        )

    normalized['content_type'] = content_type
    if not normalized.get('type'):
        normalized['type'] = _CONTENT_TYPE_TO_TYPE.get(
            content_type,
            'CompositeElement',
        )

    normalized.setdefault('doc_id', None)
    normalized.setdefault('parent_id', None)
    return normalized


def item_to_element(
    item: Dict[str, Any],
    image_as_text: bool = False,
) -> Optional[Element]:
    """把项目元素转换为 unstructured 官方 Element。

    image_as_text=True 用于图片单独进入 chunker；图片仍然保留
    content_type=image，但从官方视角作为一个文本元素参与自己的切片。
    """

    normalized = normalize_item(item)
    content_type = normalized['content_type']
    if content_type == IMAGE_CONTENT_TYPE and not image_as_text:
        return None

    metadata = normalized.get('metadata') or {}
    raw_text = str(normalized.get('text') or '')
    if content_type == TABLE_CONTENT_TYPE:
        table_text = str(
            metadata.get('table_text')
            or normalized.get('table_text')
            or ''
        ).strip()
        if not table_text:
            table_text = _html_to_text(raw_text)
        if not table_text:
            return None

        element_metadata = _build_element_metadata(
            normalized,
            text_as_html=raw_text if _looks_like_html(raw_text) else None,
        )
        element_metadata.table_text = table_text
        return Table(text=table_text, metadata=element_metadata)

    if not raw_text.strip():
        return None

    element_metadata = _build_element_metadata(normalized)
    if content_type == CODE_CONTENT_TYPE:
        return CodeSnippet(text=raw_text, metadata=element_metadata)

    if _is_title_item(normalized):
        return Title(text=raw_text, metadata=element_metadata)

    return NarrativeText(text=raw_text, metadata=element_metadata)


def element_to_item(
    element: Element,
    options: ChunkOptions,
) -> Dict[str, Any]:
    """把官方 chunk 转回项目统一字典结构。"""

    source_rows = _collect_source_metadata(element)
    metadata = _merge_source_metadata(source_rows)
    content_type = _element_to_content_type(element, source_rows)

    metadata['chunking_strategy'] = options.strategy
    metadata['source_element_ids'] = _collect_source_ids(source_rows)

    is_continuation = getattr(
        element.metadata,
        'is_continuation',
        None,
    )
    if is_continuation:
        metadata['is_continuation'] = True

    text = str(element.text or '')
    if content_type == TABLE_CONTENT_TYPE:
        text_as_html = getattr(
            element.metadata,
            'text_as_html',
            None,
        )
        metadata['table_text'] = text
        if text_as_html:
            metadata['text_as_html'] = text_as_html
            text = str(text_as_html)

        # 官方 TableChunk 会给每张表生成一个随机 UUID 写进 table_id
        # （unstructured/chunking/base.py 的 _make_table_chunks），它只在本次
        # 切片内串联同一张表的续块，每次运行都会变化，不能当作表身份。
        # 这里保留解析器给出的稳定 table_id（如 md-table-3），官方 id 另存
        # 一份，兼顾稳定身份与按官方 id 回溯原始表的能力。
        official_table_id = str(
            getattr(element.metadata, 'table_id', None) or ''
        ).strip()
        if official_table_id:
            metadata['table_chunk_group_id'] = official_table_id

        table_id = str(metadata.get('table_id') or '').strip()
        if not table_id:
            # structured_table.id 由 page/table_index 或表格内容指纹生成，
            # 稳定且唯一，优先于官方随机 UUID 作为表身份。
            structured_table = metadata.get('structured_table') or {}
            table_id = str(structured_table.get('id') or '').strip()
        if not table_id:
            table_id = official_table_id
        if table_id:
            metadata['table_id'] = table_id

        chunk_index = getattr(element.metadata, 'chunk_index', None)
        if chunk_index is not None:
            metadata['chunk_index'] = int(chunk_index)

        carried_headers = getattr(
            element.metadata,
            'num_carried_over_header_rows',
            None,
        )
        if carried_headers is not None:
            metadata['num_carried_over_header_rows'] = int(
                carried_headers
            )

    return {
        'doc_id': None,
        'element_id': None,
        'parent_id': None,
        'type': _element_to_item_type(element, content_type),
        'content_type': content_type,
        'text': text,
        'metadata': metadata,
    }


def _build_element_metadata(
    item: Dict[str, Any],
    text_as_html: Optional[str] = None,
) -> ElementMetadata:
    """构造官方 ElementMetadata，并暂存项目自定义元数据。"""

    metadata = item.get('metadata') or {}
    element_metadata = ElementMetadata(
        page_number=metadata.get('page'),
        filename=metadata.get('filename'),
        filetype=metadata.get('filetype'),
        text_as_html=text_as_html,
    )

    element_id = item.get('element_id')
    element_metadata.parser_element_id = (
        str(element_id) if element_id is not None else None
    )
    element_metadata.parser_content_type = item.get('content_type')
    element_metadata.parser_item_type = item.get('type')
    element_metadata.parser_metadata = dict(metadata)
    return element_metadata


def _is_title_item(item: Dict[str, Any]) -> bool:
    """判断元素是否应转换为官方 Title。"""

    if str(item.get('type') or '') == 'Title':
        return True

    metadata = item.get('metadata') or {}
    block_label = str(metadata.get('block_label') or '').lower()
    if block_label in {
        'paragraph_title',
        'title',
        'heading',
    }:
        return True

    return str(metadata.get('docx_merge_role') or '') == 'title'


def _element_to_content_type(
    element: Element,
    source_rows: List[Tuple[str, Dict[str, Any], str, str]],
) -> str:
    """根据官方 chunk 和 orig_elements 恢复项目 content_type。"""

    if isinstance(element, Table):
        return TABLE_CONTENT_TYPE
    if isinstance(element, CodeSnippet):
        return CODE_CONTENT_TYPE

    source_types = [
        str(source_type or '').strip().lower()
        for _, _, source_type, _ in source_rows
        if source_type
    ]
    source_image_origins = [
        str(source_metadata.get('image_origin') or '').strip().lower()
        for _, source_metadata, source_type, _ in source_rows
        if source_type != TABLE_CONTENT_TYPE
    ]
    if TABLE_CONTENT_TYPE in source_types:
        return TABLE_CONTENT_TYPE
    if IMAGE_CONTENT_TYPE in source_types:
        return IMAGE_CONTENT_TYPE
    if any(
        origin in _IMAGE_CONTENT_ORIGINS
        for origin in source_image_origins
    ):
        return IMAGE_CONTENT_TYPE
    if CODE_CONTENT_TYPE in source_types:
        return CODE_CONTENT_TYPE

    source_type = str(
        getattr(element.metadata, 'parser_content_type', '') or ''
    ).strip().lower()
    if source_type in {
        TEXT_CONTENT_TYPE,
        TABLE_CONTENT_TYPE,
        IMAGE_CONTENT_TYPE,
        CODE_CONTENT_TYPE,
    }:
        return source_type

    return TEXT_CONTENT_TYPE


def _element_to_item_type(
    element: Element,
    content_type: str,
) -> str:
    """恢复图片输出类型，普通文本和表格保留官方 chunk 类型。"""

    if content_type == IMAGE_CONTENT_TYPE:
        return _CONTENT_TYPE_TO_TYPE[IMAGE_CONTENT_TYPE]
    if content_type == CODE_CONTENT_TYPE:
        return _CONTENT_TYPE_TO_TYPE[CODE_CONTENT_TYPE]
    return type(element).__name__ or 'CompositeElement'


def _collect_source_metadata(
    element: Element,
) -> List[Tuple[str, Dict[str, Any], str, str]]:
    """从官方 orig_elements 中取回项目原始元素、类型和元数据。"""

    result: List[Tuple[str, Dict[str, Any], str, str]] = []
    original_elements = getattr(
        element.metadata,
        'orig_elements',
        None,
    ) or []

    for original in original_elements:
        metadata = getattr(
            original.metadata,
            'parser_metadata',
            None,
        )
        if not isinstance(metadata, dict):
            continue

        source_id = getattr(
            original.metadata,
            'parser_element_id',
            None,
        )
        content_type = str(
            getattr(original.metadata, 'parser_content_type', '') or ''
        ).strip().lower()
        item_type = str(
            getattr(original.metadata, 'parser_item_type', '') or ''
        ).strip()
        result.append(
            (
                str(source_id) if source_id is not None else '',
                dict(metadata),
                content_type,
                item_type,
            )
        )

    return result


def _collect_source_ids(
    source_rows: List[Tuple[str, Dict[str, Any], str, str]],
) -> List[str]:
    """收集 chunk 来源 element_id，去重并保持原顺序。"""

    ids: List[str] = []
    for source_id, _, _, _ in source_rows:
        if source_id and source_id not in ids:
            ids.append(source_id)
    return ids


def _merge_source_metadata(
    source_rows: List[Tuple[str, Dict[str, Any], str, str]],
) -> Dict[str, Any]:
    """合并 chunk 内各来源元素的元数据。"""

    if not source_rows:
        return {}

    metadata = dict(source_rows[0][1])
    pages: List[int] = []
    chapter_ids: List[str] = []
    boxes: List[List[float]] = []

    for _, source_metadata, _, _ in source_rows:
        page = source_metadata.get('page')
        if page is not None and page not in pages:
            pages.append(page)

        chapter_id = source_metadata.get('chapter_id')
        if chapter_id is not None:
            chapter_id_text = str(chapter_id)
            if chapter_id_text not in chapter_ids:
                chapter_ids.append(chapter_id_text)

        box = _coerce_bbox(source_metadata.get('bbox'))
        if box:
            boxes.append(box)

    if pages:
        metadata['source_pages'] = pages
        metadata['page'] = pages[0]

    if len(chapter_ids) == 1:
        metadata['chapter_id'] = chapter_ids[0]
    elif len(chapter_ids) > 1:
        metadata['chapter_ids'] = chapter_ids
        metadata.pop('chapter_id', None)

    merged_box = _merge_bbox(boxes)
    if merged_box:
        metadata['bbox'] = merged_box

    metadata['chunk_source_count'] = len(source_rows)
    return metadata


def _coerce_bbox(value: Any) -> Optional[List[float]]:
    """把 bbox 转为四个浮点数。"""

    if not isinstance(value, (list, tuple)) or len(value) < 4:
        return None

    try:
        return [float(value[index]) for index in range(4)]
    except (TypeError, ValueError):
        return None


def _merge_bbox(
    boxes: List[List[float]],
) -> Optional[List[float]]:
    """合并多个 bbox。"""

    if not boxes:
        return None

    return [
        min(box[0] for box in boxes),
        min(box[1] for box in boxes),
        max(box[2] for box in boxes),
        max(box[3] for box in boxes),
    ]


def _looks_like_html(text: str) -> bool:
    """判断文本是否包含表格 HTML。"""

    return '<table' in str(text or '').lower()


def _html_to_text(html_text: str) -> str:
    """把表格 HTML 转成用于切片计数的纯文本。"""

    value = str(html_text or '').strip()
    if not value:
        return ''

    try:
        root = lxml_html.fromstring(value)
        for node in root.xpath('.//script|.//style'):
            node.drop_tree()
        return ' '.join(root.text_content().split())
    except Exception:
        plain = re.sub(r'<[^>]+>', ' ', value)
        return ' '.join(plain.split())
