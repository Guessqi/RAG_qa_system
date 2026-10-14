
import re
import logging
from typing import Any, Dict, List, Optional, Tuple

from app.core.utils import config
from app.core.img_service.text_merger import (
    STRUCTURED_TEXT_CLAUSE_RE as _STRUCTURED_TEXT_CLAUSE_RE,
    STRUCTURED_TEXT_TERMINAL_RE as _STRUCTURED_TEXT_TERMINAL_RE,
    join_text as _join_text,
)




logger = logging.getLogger(__name__)

_NUMBER_RE = re.compile(
    r"^\s*(\d+(?:\.\d+)*)(?=[\s.、。．)）]|[\u4e00-\u9fffA-Za-z])"
)
_TERMINAL_RE = re.compile(r"[。；;！？!?]\s*$")
_CHAPTER_WORD_HEADING_RE = re.compile(
    r"^(?:CHAPTER|PART|SECTION|APPENDIX)\s+[A-Z0-9IVXLCM]+(?:\b|$)",
    re.I,
)
_CJK_CHAPTER_HEADING_RE = re.compile(
    r"^第\s*[一二三四五六七八九十百千万零〇两0-9]+\s*[章节篇部]"
)

# 跨页阶段允许参与续句合并的来源。
_CROSS_PAGE_MERGE_ORIGINS = {
    'overall_ocr_res',
    'pdf_page_render',
}


_RUNNING_HEAD_FOOT_RE = re.compile(
    r'(REEMOON|绿萌科技股份有限公司|文件编号\s*[:：]|版本\s*[:：]|'
    r'页码\s*[:：]|生效日期|受控文件|CONTROL\s*LED\s*DOCUMENT|'
    r'此文件为绿萌公司所有|此文件之有效版本)',
    re.I,
)

_IMAGE_PASSTHROUGH_ORIGINS = {
    'ocr',
    'vlm',
    'ocr+vlm',
    'pdf_figure',
    'pdf_page_vlm',
    'pdf_page_merge',
}

"""PDF 结构化文本二次合并。

本模块只处理已经标准化的 elements，不发送 OCR 请求，不读取 PDF，
也不关心页面渲染。公开入口：

1. merge_cross_page_continuations()
2. merge_chapter_tree()

OCR 结构化块合并与碎片去重见 app.core.img_service.text_merger。
"""

def _coerce_bbox(value: Any) -> Optional[List[float]]:
    """把 bbox 归一到 [x0, y0, x1, y1]；非法返回 None。"""
    if not isinstance(value, (list, tuple)) or len(value) < 4:
        return None

    try:
        box = [float(item) for item in value[:4]]
    except (TypeError, ValueError):
        return None

    if box[2] < box[0] or box[3] < box[1]:
        return None

    return box


def _is_cross_page_merge_item(item: Dict[str, Any]) -> bool:
    """判断元素是否属于可参与跨页续句合并的正文。"""
    if item.get('content_type') != 'text':
        return False

    meta = item.get('metadata') or {}
    if meta.get('image_origin') not in _CROSS_PAGE_MERGE_ORIGINS:
        return False

    label = str(meta.get('block_label') or '').strip().lower()
    if label in {
        'paragraph_title',
        'doc_title',
        'table',
        'image',
        'figure',
    }:
        return False

    return True


def _find_previous_cross_page_item(
    items: List[Dict[str, Any]],
    curr_page: int,
) -> Optional[Dict[str, Any]]:
    """查找上一页最后一个可参与跨页续句合并的正文。"""
    for item in reversed(items):
        meta = item.get('metadata') or {}

        if meta.get('image_origin') == 'pdf_page_vlm':
            continue

        try:
            page = int(meta.get('page'))
        except (TypeError, ValueError):
            continue

        # 跳过当前页自己的页眉、页脚和正文。
        if page == curr_page:
            continue

        # 只允许当前页与前一个相邻页合并。
        if page != curr_page - 1:
            return None

        if _is_cross_page_merge_item(item):
            return item

        return None

    return None


def _can_merge_cross_page_text(
    prev: Dict[str, Any],
    curr: Dict[str, Any],
) -> bool:
    """判断上一页末尾和下一页开头是否属于同一条续句。"""
    if not config.PDF_MERGE_CROSS_PAGE_ENABLED:
        return False
    if not _is_cross_page_merge_item(prev):
        return False
    if not _is_cross_page_merge_item(curr):
        return False

    prev_meta = prev.get('metadata') or {}
    curr_meta = curr.get('metadata') or {}

    try:
        prev_page = int(prev_meta.get('page'))
        curr_page = int(curr_meta.get('page'))
    except (TypeError, ValueError):
        return False

    if curr_page != prev_page + 1:
        return False

    prev_bbox = _coerce_bbox(prev_meta.get('bbox'))
    curr_bbox = _coerce_bbox(curr_meta.get('bbox'))
    if not prev_bbox or not curr_bbox:
        return False

    prev_size = prev_meta.get('ocr_page_size') or []
    curr_size = curr_meta.get('ocr_page_size') or []
    if len(prev_size) < 2 or len(curr_size) < 2:
        return False

    try:
        prev_height = float(prev_size[1])
        curr_height = float(curr_size[1])
    except (TypeError, ValueError):
        return False

    if prev_height <= 0 or curr_height <= 0:
        return False

    if (
        float(prev_bbox[3])
        < prev_height * config.PDF_MERGE_CROSS_PAGE_PREV_BOTTOM_RATIO
    ):
        return False

    if (
        float(curr_bbox[1])
        > curr_height * config.PDF_MERGE_CROSS_PAGE_NEXT_TOP_RATIO
    ):
        return False

    prev_text = str(prev.get('text') or '').strip()
    curr_text = str(curr.get('text') or '').strip()
    if not prev_text or not curr_text:
        return False

    if _STRUCTURED_TEXT_TERMINAL_RE.search(prev_text):
        return False
    if _STRUCTURED_TEXT_CLAUSE_RE.match(curr_text):
        return False

    if (
        len(prev_text) + len(curr_text)
        > config.PDF_MERGE_PAGE_MAX_CHARS
    ):
        return False

    return True


def merge_cross_page_continuations(
    items: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """合并相邻页之间被切断的正文续句。"""
    if not config.PDF_MERGE_CROSS_PAGE_ENABLED or len(items) <= 1:
        return items

    out: List[Dict[str, Any]] = []

    for item in items:
        if not _is_cross_page_merge_item(item):
            out.append(item)
            continue

        curr_meta = item.get('metadata') or {}
        try:
            curr_page = int(curr_meta.get('page'))
        except (TypeError, ValueError):
            out.append(item)
            continue

        prev = _find_previous_cross_page_item(out, curr_page)
        if prev is None or not _can_merge_cross_page_text(prev, item):
            out.append(item)
            continue

        prev_text = str(prev.get('text') or '').rstrip()
        curr_text = str(item.get('text') or '').lstrip()
        prev['text'] = _join_text(prev_text, curr_text)

        prev_meta = prev.setdefault('metadata', {})
        curr_meta = item.get('metadata') or {}

        source_pages = list(prev_meta.get('source_pages') or [])
        if prev_meta.get('page') is not None:
            source_pages.append(int(prev_meta.get('page')))
        if curr_meta.get('page') is not None:
            source_pages.append(int(curr_meta.get('page')))

        prev_meta['cross_page_merged'] = True
        prev_meta['cross_page_merge_count'] = (
            int(prev_meta.get('cross_page_merge_count') or 1) + 1
        )
        prev_meta['source_pages'] = list(dict.fromkeys(source_pages))

    return out

# ============ 章节树构造 ==================



def _text(item: Dict[str, Any]) -> str:
    """读取元素文本。"""
    return str(item.get("text") or "").strip()


def _meta(item: Dict[str, Any]) -> Dict[str, Any]:
    """读取并确保 metadata 存在。"""
    return item.setdefault("metadata", {})


def _coerce_bbox(value: Any) -> Optional[List[float]]:
    """把 bbox 规范化为四个浮点数。"""
    if not isinstance(value, (list, tuple)) or len(value) < 4:
        return None

    try:
        box = [float(part) for part in value[:4]]
    except (TypeError, ValueError):
        return None

    if box[2] < box[0] or box[3] < box[1]:
        return None

    return box


def _page_of(item: Dict[str, Any]) -> Optional[int]:
    """读取元素页码。"""
    meta = item.get("metadata") or {}
    value = meta.get("page")
    if value is None:
        value = meta.get("page_index")

    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _element_key(item: Dict[str, Any]) -> str:
    """生成稳定的来源元素标识。"""
    element_id = item.get("element_id")
    if element_id is not None:
        return str(element_id)

    meta = item.get("metadata") or {}
    for key in ("block_id", "block_order"):
        value = meta.get(key)
        if value is not None:
            return f"{key}:{value}"

    return f"page:{_page_of(item)}:{_text(item)[:24]}"


def _is_running_head_foot(text: str) -> bool:
    """判断文本是否属于页眉、页脚或受控文件声明。"""
    return bool(_RUNNING_HEAD_FOOT_RE.search(str(text or "")))


def _parse_number_path(text: str) -> Optional[Tuple[int, ...]]:
    """解析 3、3.1、3.1.1 这类编号。"""
    match = _NUMBER_RE.match(str(text or ""))
    if not match:
        return None

    try:
        return tuple(int(part) for part in match.group(1).split("."))
    except ValueError:
        return None


def _is_chapter_heading(item: Dict[str, Any]) -> bool:
    """判断元素是否应作为章节标题。"""
    text = _text(item)
    if not text or _is_running_head_foot(text):
        return False

    meta = item.get("metadata") or {}
    label = str(meta.get("block_label") or "").strip().lower()

    if label in {"paragraph_title", "doc_title"}:
        return True

    if label != "text":
        return False

    if _TERMINAL_RE.search(text):
        return False

    if len(text) > int(config.PDF_CHAPTER_HEADING_MAX_CHARS):
        return False

    if _CHAPTER_WORD_HEADING_RE.match(text):
        return True

    if _CJK_CHAPTER_HEADING_RE.match(text):
        return True

    return _parse_number_path(text) is not None


def _create_chapter_id(
    number_path: Optional[Tuple[int, ...]],
    used_ids: set,
    base_override: Optional[str] = None,
) -> str:
    """创建唯一章节编号。"""
    if base_override:
        base = str(base_override).strip() or "unnumbered"
    elif number_path:
        base = ".".join(str(part) for part in number_path)
    else:
        base = "unnumbered"

    chapter_id = base
    suffix = 2
    while chapter_id in used_ids:
        chapter_id = f"{base}#{suffix}"
        suffix += 1

    used_ids.add(chapter_id)
    return chapter_id


def _append_source(node: Dict[str, Any], item: Dict[str, Any]) -> None:
    """把来源元素登记到章节节点。"""
    key = _element_key(item)
    if key and key not in node["source_element_ids"]:
        node["source_element_ids"].append(key)

    page = _page_of(item)
    if page is not None and page not in node["source_pages"]:
        node["source_pages"].append(page)

    node["source_items"].append(item)


def _new_chapter_node(
    item: Dict[str, Any],
    number_path: Optional[Tuple[int, ...]],
    parent: Optional[Dict[str, Any]],
    used_ids: set,
) -> Dict[str, Any]:
    """创建章节节点。"""
    title = _text(item)
    chapter_id = _create_chapter_id(number_path, used_ids)
    chapter_number = (
        ".".join(str(part) for part in number_path)
        if number_path else ""
    )
    parent_path = list(parent["chapter_path"]) if parent else []
    chapter_path = parent_path + [title] if title else parent_path

    node: Dict[str, Any] = {
        "chapter_id": chapter_id,
        "chapter_number": chapter_number,
        "title": title,
        "level": len(number_path) if number_path else 1,
        "number_path": list(number_path or ()),
        "parent_chapter_id": parent["chapter_id"] if parent else None,
        "root_id": parent["root_id"] if parent else chapter_id,
        "chapter_path": chapter_path,
        "parts": [],
        "source_element_ids": [],
        "source_pages": [],
        "source_items": [],
    }
    _append_source(node, item)
    return node


def _new_orphan_node(used_ids: set) -> Dict[str, Any]:
    """创建没有父章节的正文兜底节点。"""
    chapter_id = _create_chapter_id(
        None,
        used_ids,
        base_override=getattr(
            config,
            'PDF_CHAPTER_AUTO_ID_PREFIX',
            'auto',
        ),
    )
    return {
        "chapter_id": chapter_id,
        "chapter_number": "",
        "title": "",
        "level": 0,
        "number_path": [],
        "parent_chapter_id": None,
        "root_id": chapter_id,
        "chapter_path": [],
        "parts": [],
        "source_element_ids": [],
        "source_pages": [],
        "source_items": [],
    }


def _is_auto_orphan_node(node: Dict[str, Any]) -> bool:
    """判断是否是无标题的自动兜底章节。"""
    if not node:
        return False
    if node.get("title"):
        return False
    if node.get("number_path"):
        return False
    return True


def _auto_orphan_should_split(
    node: Dict[str, Any],
    next_item: Dict[str, Any],
) -> bool:
    """判断自动兜底章节是否需要在下一个元素前封口。"""
    if not _is_auto_orphan_node(node):
        return False

    max_items = max(
        1,
        int(
            getattr(
                config,
                'PDF_CHAPTER_AUTO_CHAPTER_MAX_ITEMS',
                200,
            )
            or 200
        ),
    )
    if len(node.get("source_items") or []) >= max_items:
        return True

    max_pages = max(
        1,
        int(
            getattr(
                config,
                'PDF_CHAPTER_AUTO_CHAPTER_MAX_PAGES',
                20,
            )
            or 20
        ),
    )
    pages = [
        page
        for page in (node.get("source_pages") or [])
        if page is not None
    ]
    next_page = _page_of(next_item)
    if next_page is not None:
        pages.append(next_page)

    if len(pages) >= 2:
        return (max(pages) - min(pages) + 1) >= max_pages

    return False


def _find_body_target(
    stack: List[Dict[str, Any]],
    body_path: Optional[Tuple[int, ...]],
) -> Optional[Dict[str, Any]]:
    """为带编号正文寻找最近的章节祖先。"""
    if body_path:
        for node in reversed(stack):
            node_path = tuple(node.get("number_path") or ())
            if not node_path or len(node_path) > len(body_path):
                continue
            if tuple(body_path[:len(node_path)]) == node_path:
                return node

    return stack[-1] if stack else None


def _attach_body_item(node: Dict[str, Any], item: Dict[str, Any]) -> None:
    """把正文挂到章节节点。"""
    node["parts"].append({"kind": "body", "item": item})
    _append_source(node, item)

def _attach_passthrough_item(
    node: Dict[str, Any],
    item: Dict[str, Any],
) -> None:
    """把图片元素挂到章节树的原始位置，但不并入正文字符串。"""
    node["parts"].append({
        "kind": "passthrough",
        "item": item,
    })


def _append_render_text(
    segments: List[Dict[str, Any]],
    text: str,
) -> None:
    """追加文本片段，并合并相邻文本。"""
    value = str(text or '').strip()
    if not value:
        return

    if segments and segments[-1].get('kind') == 'text':
        segments[-1]['text'] = (
            f"{segments[-1]['text']}\n{value}"
        ).strip()
        return

    segments.append({
        'kind': 'text',
        'text': value,
    })


def _render_node_segments(
    node: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """按原始顺序渲染章节文本和图片 passthrough 元素。"""
    render_format = str(
        config.PDF_CHAPTER_RENDER_FORMAT or 'plain'
    ).lower()
    segments: List[Dict[str, Any]] = []

    if node.get('title'):
        if render_format == 'markdown':
            level = min(
                max(int(node.get('level') or 1), 1),
                6,
            )
            title = f"{'#' * level} {node['title']}"
        else:
            title = str(node['title'])

        _append_render_text(segments, title)

    for part in node.get('parts') or []:
        kind = part.get('kind')

        if kind == 'body':
            _append_render_text(
                segments,
                _text(part.get('item') or {}),
            )
            continue

        if kind == 'child':
            for child_segment in _render_node_segments(part['node']):
                if child_segment.get('kind') == 'text':
                    _append_render_text(
                        segments,
                        child_segment.get('text') or '',
                    )
                else:
                    segments.append(child_segment)
            continue

        if kind == 'passthrough':
            segments.append({
                'kind': 'item',
                'item': part['item'],
            })

    return segments


def _render_node(
    node: Dict[str, Any],
    depth: int = 0,
) -> str:
    """兼容旧调用，只返回章节树中的文本片段。"""
    return '\n'.join(
        str(segment.get('text') or '').strip()
        for segment in _render_node_segments(node)
        if segment.get('kind') == 'text'
        and str(segment.get('text') or '').strip()
    )


def _collect_source_items(node: Dict[str, Any]) -> List[Dict[str, Any]]:
    """收集节点及其子节点的来源元素。"""
    result = list(node.get("source_items") or [])
    for part in node.get("parts") or []:
        if part.get("kind") == "child":
            result.extend(_collect_source_items(part["node"]))
    return result


def _collect_source_ids(node: Dict[str, Any]) -> List[str]:
    """收集节点及其子节点的来源标识。"""
    ids: List[str] = []
    for item in _collect_source_items(node):
        key = _element_key(item)
        if key and key not in ids:
            ids.append(key)
    return ids


def _collect_source_pages(node: Dict[str, Any]) -> List[int]:
    """收集节点及其子节点涉及的页码。"""
    pages: List[int] = []
    for item in _collect_source_items(node):
        page = _page_of(item)
        if page is not None and page not in pages:
            pages.append(page)
    return pages


def _merge_bbox_from_items(items: List[Dict[str, Any]]) -> Optional[List[float]]:
    """合并来源元素的 bbox。"""
    boxes: List[List[float]] = []
    for item in items:
        box = _coerce_bbox((item.get("metadata") or {}).get("bbox"))
        if box:
            boxes.append(box)

    if not boxes:
        return None

    return [
        min(box[0] for box in boxes),
        min(box[1] for box in boxes),
        max(box[2] for box in boxes),
        max(box[3] for box in boxes),
    ]


def _to_tree_metadata(node: Dict[str, Any]) -> Dict[str, Any]:
    """把内部节点转换为可序列化的章节树。"""
    children: List[Dict[str, Any]] = []
    for part in node.get("parts") or []:
        if part.get("kind") == "child":
            children.append(_to_tree_metadata(part["node"]))

    return {
        "chapter_id": node["chapter_id"],
        "chapter_number": node["chapter_number"],
        "title": node["title"],
        "level": node["level"],
        "chapter_path": list(node["chapter_path"]),
        "parent_chapter_id": node["parent_chapter_id"],
        "source_element_ids": _collect_source_ids(node),
        "source_pages": _collect_source_pages(node),
        "children": children,
    }


def _find_cut(window: str, marks: Tuple[str, ...]) -> int:
    """在窗口内查找最靠后的切分位置。"""
    best = -1
    for mark in marks:
        position = window.rfind(mark)
        if position < 0:
            continue
        cut = position + len(mark)
        if cut > best:
            best = cut
    return best


def _split_long_text(text: str, max_chars: int) -> List[str]:
    """按段落、句号、分号优先切分超长章节。"""
    text = str(text or "").strip()
    if not text:
        return []

    max_chars = max(1, int(max_chars))
    # max_pieces = max(1, int(max_pieces))
    if len(text) <= max_chars :
        return [text]

    pieces: List[str] = []
    remaining = text

    while remaining :
        window = remaining[:max_chars]
        cut = _find_cut(window, ("\n\n", "\n"))
        if cut <= 0:
            cut = _find_cut(window, ("。", "！", "？", "；", "!", "?", ";"))
        if cut <= 0:
            cut = max_chars

        piece = remaining[:cut].strip()
        if piece:
            pieces.append(piece)
        remaining = remaining[cut:].strip()

    if remaining:
        pieces.append(remaining)

    return pieces


def _chapter_text_pieces(text: str) -> List[str]:
    """按当前统一切片配置返回章节文本片段。"""
    value = str(text or '').strip()
    if not value:
        return []

    if bool(getattr(config, 'CHUNKING_ENABLED', False)):
        return [value]

    max_chars = max(
        1,
        int(config.PDF_MERGE_PAGE_MAX_CHARS or 1100),
    )
    return _split_long_text(value, max_chars)


def _make_chapter_output(
    node: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """输出章节文本和独立图片元素，保持原始阅读顺序。"""
    segments = _render_node_segments(node)
    if not segments:
        return []

    source_items = _collect_source_items(node)
    source_ids = _collect_source_ids(node)
    source_pages = _collect_source_pages(node)

    first_item = source_items[0] if source_items else {}
    first_meta = first_item.get("metadata") or {}
    bbox = _merge_bbox_from_items(source_items)
    compact_metadata = bool(config.PDF_CHAPTER_COMPACT_METADATA)

    common_metadata = _build_chapter_common_metadata(
        node,
        source_ids,
        source_pages,
        bbox,
        first_meta,
    )

    text_piece_count = sum(
        len(_chapter_text_pieces(segment.get('text') or ''))
        for segment in segments
        if segment.get('kind') == 'text'
    )

    output: List[Dict[str, Any]] = []
    chapter_part = 0
    chapter_tree_written = False

    for segment in segments:
        if segment.get('kind') == 'item':
            image_item = dict(segment.get('item') or {})
            image_meta = dict(image_item.get('metadata') or {})

            # 保留原 image_origin，并补充所属章节信息。
            image_meta['chapter_id'] = node['chapter_id']
            image_meta['chapter_path'] = list(node['chapter_path'])
            image_meta['chapter_passthrough'] = True

            image_item['metadata'] = image_meta
            output.append(image_item)
            continue

        for text in _chapter_text_pieces(segment.get('text') or ''):
            chapter_part += 1
            metadata: Dict[str, Any] = {
                'block_label': 'text',
                'merge_origin': 'pdf_chapter_tree',
                'image_origin': 'pdf_chapter_tree',
                'chapter_id': node['chapter_id'],
                'chapter_part': chapter_part,
                'chapter_part_count': text_piece_count,
            }

            if compact_metadata:
                metadata['chapter_meta_ref'] = (
                    f"chapter:{node['chapter_id']}"
                )
                if chapter_part == 1:
                    metadata['chapter_meta'] = common_metadata
            else:
                metadata.update(common_metadata)

            if text_piece_count > 1:
                metadata['chapter_split_reason'] = (
                    'paragraph_sentence_semicolon'
                )

            if (
                not chapter_tree_written
                and config.PDF_CHAPTER_STORE_TREE
            ):
                metadata['chapter_tree'] = _to_tree_metadata(node)
                chapter_tree_written = True

            output.append({
                'text': text,
                'content_type': 'text',
                'metadata': metadata,
            })

    return output


def _is_strict_prefix(
    prefix: Tuple[int, ...],
    path: Tuple[int, ...],
) -> bool:
    """判断 prefix 是否是 path 的严格前缀。"""
    if not prefix:
        return False

    return len(prefix) < len(path) and path[:len(prefix)] == prefix

def _chapter_context(node: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """返回元素的章节上下文。"""
    if not node:
        return {}
    return {
        "chapter_id": node.get("chapter_id"),
        "chapter_number": node.get("chapter_number", ""),
        "chapter_title": node.get("title", ""),
        "chapter_level": node.get("level", 0),
        "chapter_path": list(node.get("chapter_path") or []),
        "parent_chapter_id": node.get("parent_chapter_id"),
    }


def _to_compact_outline(node: Dict[str, Any]) -> Dict[str, Any]:
    """生成只含结构信息的文档大纲。"""
    children: List[Dict[str, Any]] = []
    for part in node.get("parts") or []:
        if part.get("kind") == "child":
            children.append(_to_compact_outline(part["node"]))

    return {
        "chapter_id": node["chapter_id"],
        "chapter_number": node["chapter_number"],
        "chapter_title": node["title"],
        "chapter_level": node["level"],
        "chapter_path": list(node["chapter_path"]),
        "parent_chapter_id": node["parent_chapter_id"],
        "children": children,
    }

def _build_chapter_nodes(
    items: List[Dict[str, Any]],
) -> Tuple[
    List[Dict[str, Any]],
    Dict[int, str],
    Dict[int, Dict[str, Any]],
]:
    """构建内部章节节点并记录每个元素的所属章节。"""
    roots: List[Dict[str, Any]] = []
    stack: List[Dict[str, Any]] = []
    used_ids: set = set()
    root_of_item: Dict[int, str] = {}
    context_by_item: Dict[int, Dict[str, Any]] = {}
    current: Optional[Dict[str, Any]] = None

    for item in items:
        is_image_passthrough = _is_image_passthrough_item(item)

        if (
            item.get("content_type") != "text"
            or is_image_passthrough
        ):
            if is_image_passthrough:
                target = stack[-1] if stack else None
                if target is None:
                    target = _new_orphan_node(used_ids)
                    roots.append(target)
                    stack = [target]

                _attach_passthrough_item(target, item)
                root_of_item[id(item)] = target["root_id"]
                current = target
                context_by_item[id(item)] = _chapter_context(current)
            else:
                context_by_item[id(item)] = _chapter_context(current)

            continue

        text = _text(item)
        if not text:
            continue

        if _is_chapter_heading(item):
            path = _parse_number_path(text)
            title_mode = str(config.PDF_MERGE_TITLE_MODE or "numbered_root").lower()

            if path is None or title_mode == "independent":
                stack = []
                node = _new_chapter_node(item, None, None, used_ids)
                roots.append(node)
                stack.append(node)
                current = node
                root_of_item[id(item)] = node["root_id"]
                context_by_item[id(item)] = _chapter_context(node)
                continue

            while stack and not _is_strict_prefix(
                tuple(stack[-1]["number_path"]),
                path,
            ):
                stack.pop()

            parent = stack[-1] if stack else None
            node = _new_chapter_node(item, path, parent, used_ids)

            if parent:
                parent["parts"].append({"kind": "child", "node": node})
            else:
                roots.append(node)

            stack.append(node)
            current = node
            root_of_item[id(item)] = node["root_id"]
            context_by_item[id(item)] = _chapter_context(node)
            continue

        body_path = _parse_number_path(text)
        target = _find_body_target(stack, body_path)

        if target is None or _auto_orphan_should_split(target, item):
            target = _new_orphan_node(used_ids)
            roots.append(target)
            stack = [target]

        _attach_body_item(target, item)
        current = stack[-1] if stack else target
        root_of_item[id(item)] = target["root_id"]
        context_by_item[id(item)] = _chapter_context(current or target)

    return roots, root_of_item, context_by_item

def annotate_chapter_tree(
    items: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """只给原始元素标注章节信息，不合并整章文本。"""
    if not config.PDF_CHAPTER_TREE_ENABLED:
        return items

    roots, _, context_by_item = _build_chapter_nodes(items)

    outline: List[Dict[str, Any]] = []
    if bool(getattr(config, 'PDF_CHAPTER_STORE_TREE', True)):
        outline = [_to_compact_outline(root) for root in roots]

    outline_written = False

    for item in items:
        context = context_by_item.get(id(item)) or {}
        meta = _meta(item)

        if context:
            meta.update(context)
            meta['chapter_annotated'] = True

        if outline and not outline_written:
            meta['document_outline'] = outline
            meta['document_outline_ref'] = 'document'
            outline_written = True

    logger.info(
        "章节标注: 输入 %s 个元素，识别 %s 个根章节，大纲 %s",
        len(items),
        len(roots),
        bool(outline),
    )

    return items


def merge_chapter_tree(
    items: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """把 PDF OCR 元素合并成章节树，并输出兼容的顶层元素。"""
    if not config.PDF_CHAPTER_TREE_ENABLED:
        return items

    mode = str(config.PDF_CHAPTER_TREE_MODE or "merge").lower()
    if mode not in {"merge", "shadow", "annotate"}:
        return items

    if mode == "annotate":
        return annotate_chapter_tree(items)

    roots, root_of_item, context_by_item = _build_chapter_nodes(items)
    root_by_id = {node["root_id"]: node for node in roots}

    input_text_count = sum(
        1 for item in items if item.get("content_type") == "text"
    )
    logger.info(
        "章节树合并: 输入 %s 个文本元素，识别 %s 个根章节，模式 %s",
        input_text_count,
        len(roots),
        mode,
    )

    if mode == "shadow":
        return items

    if not roots:
        return items

    output: List[Dict[str, Any]] = []
    emitted_roots: set = set()

    for item in items:
        item_key = id(item)

        if item_key in root_of_item:
            root_id = root_of_item[item_key]
            if root_id in emitted_roots:
                continue

            node = root_by_id.get(root_id)
            if node is not None:
                output.extend(_make_chapter_output(node))
                emitted_roots.add(root_id)
                continue

        if item.get("content_type") != "text":
            context = context_by_item.get(item_key) or {}
            meta = _meta(item)
            if context.get("chapter_id") is not None:
                meta["chapter_id"] = context.get("chapter_id")
            if context.get("chapter_path"):
                meta["chapter_path"] = list(context.get("chapter_path") or [])

        output.append(item)

    logger.info(
        "章节树合并: 输出 %s 个元素，根章节 %s 个",
        len(output),
        len(emitted_roots),
    )
    return output

def _build_chapter_common_metadata(
    node: Dict[str, Any],
    source_ids: List[str],
    source_pages: List[int],
    bbox: Optional[List[float]],
    first_meta: Dict[str, Any],
) -> Dict[str, Any]:
    """构造只保存一次的章节级公共元数据。"""
    ocr_page_size = first_meta.get("ocr_page_size")
    if isinstance(ocr_page_size, (list, tuple)):
        ocr_page_size = list(ocr_page_size)

    return {
        "chapter_id": node["chapter_id"],
        "chapter_number": node["chapter_number"],
        "chapter_title": node["title"],
        "chapter_level": node["level"],
        "chapter_path": list(node["chapter_path"]),
        "parent_chapter_id": node["parent_chapter_id"],
        "source_element_ids": list(source_ids),
        "source_pages": list(source_pages),
        "chapter_merge_count": len(source_ids) or 1,
        "page": first_meta.get("page"),
        "page_index": first_meta.get("page_index"),
        "bbox": list(bbox) if bbox else None,
        "bbox_space": first_meta.get("bbox_space"),
        "ocr_page_size": ocr_page_size,
    }

def _is_image_passthrough_item(item: Dict[str, Any]) -> bool:
    """判断元素是否必须在章节树中保持独立。"""
    if not getattr(
        config,
        'PDF_CHAPTER_TREE_PRESERVE_IMAGE_ITEMS',
        True,
    ):
        return False

    content_type = str(
        item.get('content_type') or ''
    ).strip().lower()
    if content_type == 'image':
        return True

    if content_type == 'table':
        return False

    metadata = item.get('metadata') or {}
    origin = str(
        metadata.get('image_origin') or ''
    ).strip().lower()
    return origin in _IMAGE_PASSTHROUGH_ORIGINS
