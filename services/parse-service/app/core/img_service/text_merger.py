"""OCR 结构化文本二次合并与碎片去重。

本模块只处理已经标准化的 OCR elements，不发送 OCR 请求，不读取 PDF，
也不关心页面渲染。公开入口：

1. merge_structured_text_blocks()
2. deduplicate_ocr_fragments()

PDF 专属的跨页续句合并与章节树合并仍放在
``app.core.pdf_service.pdf_text_merger``。
"""

import html
import logging
import re
from typing import Any, Dict, List, Optional

from app.core.utils import config


logger = logging.getLogger(__name__)

_RUNNING_HEAD_FOOT_RE = re.compile(
    r"(REEMOON|绿萌科技股份有限公司|文件编号|版本\s*[:：]|"
    r"页码\s*[:：]|生效日期|受控文件|CONTROL\s*LED\s*DOCUMENT)",
    re.I,
)

# 可以参与二次合并的 PP-StructureV3 正文标签。
_STRUCTURED_TEXT_MERGE_LABELS = {
    'text',
    'content',
    'abstract',
}

# 句尾终止标点：上一块如果已经结束，不允许继续吞并下一块。
STRUCTURED_TEXT_TERMINAL_RE = re.compile(
    r'[。；！？：.!?;]\s*$'
)

# 新条款、新编号、新列表项开头。
STRUCTURED_TEXT_CLAUSE_RE = re.compile(
    r'^\s*('
    r'\d+(\.\d+)*'
    r'|[a-hA-H][.、]'
    r'|[（(]\d+[)）]'
    r'|第[一二三四五六七八九十百]+[条章节]'
    r')'
)

# 去重匹配时抹掉的字符：空白和中英文标点。
_MATCH_DROP_RE = re.compile(
    r"[\s\u3000"
    r"!-/:-@\[-`{-~"
    r"，。、；：？！“”‘’（）【】《》〈〉—…·～]+"
)


def _is_running_head_foot_text(text: str) -> bool:
    """判断文本是否属于页眉、页脚或受控文件声明。"""
    return bool(_RUNNING_HEAD_FOOT_RE.search(str(text or '')))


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


def _normalize_for_dedup(text: str) -> str:
    """去标签、空白和标点，用于判断文本是否为同一内容的碎片。"""
    plain = re.sub(r'<[^>]+>', '', html.unescape(str(text or '')))

    if not config.OCR_MATCH_IGNORE_PUNCT:
        return re.sub(r'\s+', '', plain)

    return _MATCH_DROP_RE.sub('', plain)


def join_text(prev_text: str, curr_text: str) -> str:
    """拼接两个正文片段。

    中文直接拼接；英文和数字之间补一个空格，避免单词粘连。
    """
    left = str(prev_text or '').rstrip()
    right = str(curr_text or '').lstrip()

    if not left:
        return right
    if not right:
        return left

    if (
        re.search(r'[A-Za-z0-9]$', left)
        and re.match(r'^[A-Za-z0-9]', right)
    ):
        return f'{left} {right}'

    return f'{left}{right}'


def _merge_bbox(
    prev_bbox: List[float],
    curr_bbox: List[float],
) -> List[float]:
    """返回两个 bbox 合并后的外接框。"""
    return [
        min(float(prev_bbox[0]), float(curr_bbox[0])),
        min(float(prev_bbox[1]), float(curr_bbox[1])),
        max(float(prev_bbox[2]), float(curr_bbox[2])),
        max(float(prev_bbox[3]), float(curr_bbox[3])),
    ]


def _is_structured_text_item(item: Dict[str, Any]) -> bool:
    """判断元素是否属于允许做同页二次合并的普通正文。"""
    if item.get('content_type') != 'text':
        return False

    text = str(item.get('text') or '').strip()
    if _is_running_head_foot_text(text):
        return False

    meta = item.get('metadata') or {}
    label = str(meta.get('block_label') or '').strip().lower()
    return label in _STRUCTURED_TEXT_MERGE_LABELS


def _can_merge_structured_text(
    prev: Dict[str, Any],
    curr: Dict[str, Any],
) -> bool:
    """判断两个结构化文本块是否为同一条被拆开的正文。"""
    if not config.PDF_STRUCTURED_BLOCK_MERGE_ENABLED:
        return False

    if not _is_structured_text_item(prev):
        return False
    if not _is_structured_text_item(curr):
        return False

    prev_meta = prev.get('metadata') or {}
    curr_meta = curr.get('metadata') or {}

    prev_page = prev_meta.get('page_index')
    curr_page = curr_meta.get('page_index')
    if (
        prev_page is not None
        and curr_page is not None
        and prev_page != curr_page
    ):
        return False

    prev_bbox = _coerce_bbox(prev_meta.get('bbox'))
    curr_bbox = _coerce_bbox(curr_meta.get('bbox'))
    if not prev_bbox or not curr_bbox:
        return False

    prev_text = str(prev.get('text') or '').strip()
    curr_text = str(curr.get('text') or '').strip()
    if not prev_text or not curr_text:
        return False

    # 上一块已经结束，下一块应保持独立。
    if STRUCTURED_TEXT_TERMINAL_RE.search(prev_text):
        return False

    # 下一块是新编号、新条款或新列表项，必须独立。
    if STRUCTURED_TEXT_CLAUSE_RE.match(curr_text):
        return False

    prev_height = max(
        1.0,
        float(prev_bbox[3]) - float(prev_bbox[1]),
    )
    curr_height = max(
        1.0,
        float(curr_bbox[3]) - float(curr_bbox[1]),
    )
    base_height = max(prev_height, curr_height)

    vertical_gap = float(curr_bbox[1]) - float(prev_bbox[3])
    if vertical_gap < -(base_height * 2.0):
        return False
    if vertical_gap > base_height * config.PDF_MERGE_GAP_RATIO:
        return False

    indent_gap = abs(float(curr_bbox[0]) - float(prev_bbox[0]))
    if indent_gap > base_height * config.PDF_MERGE_INDENT_RATIO:
        return False

    merged_len = len(prev_text) + len(curr_text)
    if merged_len > config.PDF_MERGE_PAGE_MAX_CHARS:
        return False

    return True


def merge_structured_text_blocks(
    items: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """合并 parsing_res_list 中被拆开的连续正文块。

    只合并正文，不合并标题、编号条款、表格和图片。
    """
    if not config.PDF_STRUCTURED_BLOCK_MERGE_ENABLED or len(items) <= 1:
        return items

    out: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None

    for item in items:
        if not _is_structured_text_item(item):
            _flush_structured_current(current, out)
            current = None
            out.append(item)
            continue

        text = str(item.get('text') or '').strip()
        if not text:
            _flush_structured_current(current, out)
            current = None
            continue

        meta = item.get('metadata') or {}
        candidate: Dict[str, Any] = {
            'text': text,
            'content_type': 'text',
            'metadata': dict(meta),
        }

        if current is not None and _can_merge_structured_text(current, candidate):
            current['text'] = join_text(
                str(current.get('text') or ''),
                text,
            )

            current_meta = current.setdefault('metadata', {})
            prev_bbox = _coerce_bbox(current_meta.get('bbox'))
            curr_bbox = _coerce_bbox(meta.get('bbox'))

            if prev_bbox and curr_bbox:
                current_meta['bbox'] = _merge_bbox(prev_bbox, curr_bbox)

            current_meta['structured_merge_count'] = (
                int(current_meta.get('structured_merge_count') or 1) + 1
            )

            source_ids = list(
                current_meta.get('structured_source_block_ids') or []
            )
            if current_meta.get('block_id') is not None:
                source_ids.append(current_meta.get('block_id'))
            if meta.get('block_id') is not None:
                source_ids.append(meta.get('block_id'))
            current_meta['structured_source_block_ids'] = list(
                dict.fromkeys(source_ids)
            )

            source_orders = list(
                current_meta.get('structured_source_block_orders') or []
            )
            if current_meta.get('block_order') is not None:
                source_orders.append(current_meta.get('block_order'))
            if meta.get('block_order') is not None:
                source_orders.append(meta.get('block_order'))
            current_meta['structured_source_block_orders'] = list(
                dict.fromkeys(source_orders)
            )

            continue

        _flush_structured_current(current, out)
        current = candidate

    _flush_structured_current(current, out)
    return out


def _flush_structured_current(
    current: Optional[Dict[str, Any]],
    out: List[Dict[str, Any]],
) -> None:
    """把当前合并块写入输出列表，不修改 current。"""

    if current is not None:
        out.append(current)


def _center_in(
    line_bbox: List[float],
    block_bbox: List[float],
) -> bool:
    """判断 OCR 行框中心点是否落在结构化块 bbox 内。"""
    center_x = (line_bbox[0] + line_bbox[2]) / 2.0
    center_y = (line_bbox[1] + line_bbox[3]) / 2.0

    return (
        block_bbox[0] <= center_x <= block_bbox[2]
        and block_bbox[1] <= center_y <= block_bbox[3]
    )


def _structured_dedup_region_match(
    line_bbox: List[float],
    block_bbox: List[float],
    max_gap_ratio: float,
) -> bool:
    """判断 OCR 行框是否与结构化块处于同一正文区域。"""
    if _center_in(line_bbox, block_bbox):
        return True

    line_height = max(
        1.0,
        float(line_bbox[3]) - float(line_bbox[1]),
    )
    block_height = max(
        1.0,
        float(block_bbox[3]) - float(block_bbox[1]),
    )
    base_height = max(line_height, block_height)

    horizontal_overlap = min(
        float(line_bbox[2]),
        float(block_bbox[2]),
    ) - max(
        float(line_bbox[0]),
        float(block_bbox[0]),
    )
    if horizontal_overlap <= 0:
        return False

    if float(line_bbox[1]) >= float(block_bbox[3]):
        vertical_gap = float(line_bbox[1]) - float(block_bbox[3])
    elif float(block_bbox[1]) >= float(line_bbox[3]):
        vertical_gap = float(block_bbox[1]) - float(line_bbox[3])
    else:
        vertical_gap = 0.0

    return vertical_gap <= base_height * max_gap_ratio


def _probe_matches_structured_text(
    probe: str,
    block_text: str,
) -> bool:
    """判断短 OCR 文本是否只是结构化文本的编号、标题或前缀。"""
    if not probe or not block_text:
        return False

    if probe == block_text:
        return True

    # 单字符误匹配风险太高，不参与包含判断。
    if len(probe) < 2 or len(probe) > 12:
        return False

    return block_text.startswith(probe) or probe in block_text


def deduplicate_ocr_fragments(
    items: List[Dict[str, Any]],
    structured_items: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """删除 overall OCR 补出的短编号、短标题和近距离重复碎片。"""
    if not config.PDF_STRUCTURED_DEDUP_SHORT_OCR:
        return items

    if not structured_items:
        return items

    kept: List[Dict[str, Any]] = []

    for item in items:
        line_bbox = _coerce_bbox(
            (item.get('metadata') or {}).get('bbox')
        )
        text = str(item.get('text') or '').strip()
        if not line_bbox or not text:
            kept.append(item)
            continue

        raw_parts = [
            part.strip()
            for part in re.split(r'[/／|\n]+', text)
            if part.strip()
        ]
        probes = [
            _normalize_for_dedup(part)
            for part in raw_parts
        ]
        probes = [probe for probe in probes if probe]
        if not probes:
            kept.append(item)
            continue

        matched = 0
        for probe in probes:
            found = False

            for structured in structured_items:
                structured_meta = structured.get('metadata') or {}
                block_bbox = _coerce_bbox(structured_meta.get('bbox'))
                if not block_bbox:
                    continue

                if not _structured_dedup_region_match(
                    line_bbox,
                    block_bbox,
                    config.PDF_STRUCTURED_DEDUP_MAX_GAP_RATIO,
                ):
                    continue

                block_text = _normalize_for_dedup(
                    structured.get('text') or ''
                )
                if _probe_matches_structured_text(probe, block_text):
                    found = True
                    break

            if found:
                matched += 1

        if matched == len(probes):
            continue

        kept.append(item)

    return kept


__all__ = [
    'merge_structured_text_blocks',
    'deduplicate_ocr_fragments',
    'join_text',
    'STRUCTURED_TEXT_TERMINAL_RE',
    'STRUCTURED_TEXT_CLAUSE_RE',
]
