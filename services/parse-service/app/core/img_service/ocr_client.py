import io
import logging
import os
import re
import html
from typing import Any, Dict, List, Optional

import requests

from app.core.heartbeat import begin_external_wait, end_external_wait
from app.core.img_service import retry
from app.core.img_service.image_call_gate import serialize_image_call
from app.core.utils import config
from app.core.img_service import text_merger
from functools import partial
from PIL import Image


logger = logging.getLogger(__name__)

# block_label -> content_type 映射（与解析服务输出结构对齐）
def _decorated_line_sort_key(pair: tuple) -> tuple:
    """按阅读顺序排序 (bbox, item) 对。"""

    bbox = pair[0]
    return (
        bbox[1] if bbox else float('inf'),
        bbox[0] if bbox else 0.0,
    )


def _ocr_region_score_key(region: Dict[str, Any]) -> float:
    """按版面置信度排序 OCR 区域。"""

    return float(region.get('score') or 0.0)


BLOCK_LABEL_TO_CONTENT_TYPE: Dict[str, str] = {
    'table': 'table',
    'code': 'code',
    'image': 'image',
    'figure': 'image',
    'chart': 'image',
    'seal': 'image',
    'formula': 'text',
    'doc_title': 'text',
    'paragraph_title': 'text',
    'text': 'text',
    'abstract': 'text',
    'content': 'text',
}

# 默认丢弃的噪声块（页眉页脚、页码、脚注等）
DEFAULT_IGNORE_LABELS = {
    'number', 'footnote', 'header', 'header_image',
    'footer', 'footer_image', 'aside_text',
}

# 匹配时被抹掉的字符：空白 + 中英文标点
_MATCH_DROP_RE = re.compile(
    r"[\s\u3000"
    r"!-/:-@\[-`{-~"
    r"，。、；：？！“”‘’（）【】《》〈〉—…·～]+"
)

# 「这句话有没有实际内容」的判据：至少有一个汉字、字母或数字
_MEANINGFUL_RE = re.compile(r'[0-9A-Za-z\u4e00-\u9fff]')

# 版头 / 版脚单元格的特征词：命中即认为这格装的是版心外面的字
_RUNNING_HEAD_FOOT_RE = re.compile(
    r'(REEMOON|绿萌科技股份有限公司|文件编号|版本\s*[:：]|页码\s*[:：]|生效日期|'
    r'受控文件|CONTROL\s*LED\s*DOCUMENT|此文件为绿萌公司所有|此文件之有效版本)',
    re.I,
)
_PAGE_NO_RE = re.compile(r'^\d+\s*/\s*\d+$')
# 句尾终止标点：有它说明这句话说完了，下一行不该并进来
_TERMINAL_RE = re.compile(r'[。；！？：]\s*$')
# 新条款的开头：命中说明这是新的一条，不该并到上一行
_CLAUSE_START_RE = re.compile(
    r'^\s*(\d+(\.\d+)*|[a-h]\.|[（(]\d+[)）]|第[一二三四五六七八九十]+[条章])'
)

"""OCR 服务客户端。

对接 PP-StructureV3（默认 http://10.1.85.122:8001/ocr_structure）：
- 请求：multipart/form-data，文件字段名必须是 file
- 响应：优先 parsing_res_list（结构化块），降级 rec_texts（整体 OCR）

严格模式下 OCR 失败会抛 OcrResponseError，不返回部分结果。
"""


def _read_image_bytes(image_path: str) -> bytes:
    """读取图片，超过最长边限制时等比缩放。Pillow 不可用时直接用原图。"""
    with open(image_path, 'rb') as f:
        raw = f.read()

    if config.OCR_MAX_SIDE <= 0:
        return raw

    try:
        

        img = Image.open(io.BytesIO(raw))
        long_side = max(img.size)
        if long_side <= config.OCR_MAX_SIDE:
            return raw

        ratio = config.OCR_MAX_SIDE / float(long_side)
        new_size = (max(1, int(img.size[0] * ratio)), max(1, int(img.size[1] * ratio)))
        resized = img.convert('RGB').resize(new_size)

        buf = io.BytesIO()
        resized.save(buf, format='PNG')
        logger.info("图片已缩放: %s -> %s", img.size, new_size)
        return buf.getvalue()
    except Exception as ex:
        logger.info("图片缩放跳过（使用原图）: %s", ex)
        return raw


def _map_content_type(block_label: str) -> str:
    """block_label 映射为 content_type，未知类型按正文处理"""
    return BLOCK_LABEL_TO_CONTENT_TYPE.get((block_label or '').lower(), 'text')

def _normalize_for_match(text: str) -> str:
    """去掉 HTML 标签与所有空白，用于判断某行文本是否已被结构化块收纳。
    """
    if not text:
        return ''
    no_tag = re.sub(r'<[^>]+>', '', text)
    return re.sub(r'\s+', '', no_tag)


def _normalize_loose(text: str) -> str:
    """在 _normalize_for_match 的基础上再去掉标点，用于容忍标点差异的重复判定。

    只用于「判断这一行是不是已经在别处出现过」，不用于生成输出文本，
    所以不会把标点差异带进结果。用 OCR_MATCH_IGNORE_PUNCT=false 可退回严格匹配。
    """
    if not text:
        return ''
    if not config.OCR_MATCH_IGNORE_PUNCT:
        return _normalize_for_match(text)
    without_tags = re.sub(r'<[^>]+>', '', text)
    return _MATCH_DROP_RE.sub('', html.unescape(without_tags))


def _has_meaningful_char(text: str) -> bool:
    """是否含至少一个汉字/字母/数字（纯标点返回 False）。"""
    return bool(_MEANINGFUL_RE.search(text or ''))


def _parse_structured_blocks(result: Dict[str, Any], ignore_labels: set) -> List[Dict[str, Any]]:
    """解析 parsing_res_list（完整结构化形态）"""
    items: List[Dict[str, Any]] = []
    blocks = result.get('parsing_res_list') or []
    width = int(result.get('width') or 0)
    height = int(result.get('height') or 0)
    frame_mode = str(config.OCR_TABLE_LAYOUT_FRAME_MODE or '').strip().lower()
    table_seq = 0

    for order, block in enumerate(blocks):
        label = (block.get('block_label') or '').lower()
        content = (block.get('block_content') or '').strip()

        if not content or label in ignore_labels:
            continue

        content_type = _map_content_type(label)
        metadata: Dict[str, Any] = {
            'block_label': label,
            'block_id': block.get('block_id'),
            # block_order 实测可能为 null，用列表顺序兜底
            'block_order': block.get('block_order') if block.get('block_order') is not None else order,
            'bbox': block.get('block_bbox'),
            'page_index': result.get('page_index'),
        }

        if content_type == 'table':
            # 页内表格序号：ocr_client 路径原来没写，导致同一页多张表都叫 tbl_7_0
            metadata['table_index'] = table_seq
            table_seq += 1

            # 整页被识别成表格时，它是版面框而不是表格：标记出来，
            # 由 recognize_page 决定按行还原（见 _expand_layout_frames）
            metrics = _table_layout_metrics(
                content, _coerce_bbox(block.get('block_bbox')), width, height,
            )
            metadata['layout_metrics'] = metrics
            if frame_mode != 'off' and _is_layout_frame(metrics):
                metadata['layout_frame'] = True
                logger.info(
                    "版面框判定命中: page_index=%s, colspan合计/行数=%.2f, 面积比=%.2f, mode=%s",
                    result.get('page_index'), metrics['colspan_ratio'],
                    metrics['area_ratio'], frame_mode,
                )

        items.append({
            'text': content,
            'content_type': content_type,
            'metadata': metadata,
        })

    return items

def _coerce_bbox(value: Any) -> Optional[List[float]]:
    """把服务端 bbox 归一到 [x0, y0, x1, y1]；非法返回 None。"""
    if not isinstance(value, (list, tuple)) or len(value) < 4:
        return None
    try:
        box = [float(v) for v in value[:4]]
    except (TypeError, ValueError):
        return None
    if box[2] < box[0] or box[3] < box[1]:
        return None
    return box


def _center_in(bbox: Optional[List[float]], box: Optional[List[float]]) -> bool:
    """bbox 的中心点是否落在 box 内。

    行框与块框的边界经常不齐、尺寸差异也大，用中心点比用 IoU 稳
    （IoU 会把整行文字判成"不在表格里"）。
    """
    if not bbox or not box:
        return False
    cx = (bbox[0] + bbox[2]) / 2.0
    cy = (bbox[1] + bbox[3]) / 2.0
    return box[0] <= cx <= box[2] and box[1] <= cy <= box[3]


def _line_bbox(item: Dict[str, Any]) -> Optional[List[float]]:
    """元素的 bbox；非法或缺失返回 None。"""
    return _coerce_bbox((item.get('metadata') or {}).get('bbox'))


def _table_regions(result: Dict[str, Any]) -> List[Dict[str, Any]]:
    """parsing_res_list 里 table 块的 bbox 与标点无关文本。

    用途：识别"整页 OCR 又把表格里的字识别了一遍"的行 —— 必须
    bbox 落在表格内 + 文本能在该表格 HTML 里找到，两条同时成立才算重复。
    """
    regions: List[Dict[str, Any]] = []
    for block in result.get('parsing_res_list') or []:
        if str(block.get('block_label') or '').lower() != 'table':
            continue
        bbox = _coerce_bbox(block.get('block_bbox'))
        if not bbox:
            continue
        regions.append({
            'bbox': bbox,
            'loose': _normalize_loose(block.get('block_content') or ''),
        })
    return regions

def _table_layout_metrics(
    content: str,
    bbox: Optional[List[float]],
    width: int,
    height: int,
) -> Dict[str, float]:
    """表格块的"版面框"特征：每行的合并单元格密度 + 占页面面积。"""
    rows = len(re.findall(r'<tr[\s>]', content or '', re.I))
    cells = len(re.findall(r'<t[dh][\s>]', content or '', re.I))
    colspans = sum(
        int(value) for value in re.findall(r'colspan\s*=\s*"?(\d+)', content or '', re.I)
    )
    area_ratio = 0.0
    if bbox and width > 0 and height > 0:
        area_ratio = max(0.0, (bbox[2] - bbox[0]) * (bbox[3] - bbox[1])) / float(width * height)
    return {
        'row_count': rows,
        'colspan_sum': colspans,
        'cell_count': cells,
        'colspan_ratio': (colspans / rows) if rows else 0.0,
        'cells_per_row': (cells / rows) if rows else 0.0,
        'area_ratio': area_ratio,
    }


def _is_layout_frame(metrics: Dict[str, float]) -> bool:
    """两个判据同时成立才算版面框（缺一个都可能误伤真表格）。"""
    return (
        metrics.get('colspan_ratio', 0.0) >= config.OCR_TABLE_LAYOUT_COLSPAN_RATIO
        and metrics.get('area_ratio', 0.0) >= config.OCR_TABLE_LAYOUT_AREA_RATIO
        and metrics.get('cells_per_row', 0.0) <= config.OCR_TABLE_LAYOUT_MAX_CELLS_PER_ROW
    )

def _interpolate_line_bbox(
    frame_bbox: Optional[List[float]],
    index: int,
    total: int,
) -> Optional[List[float]]:
    """把版面框的整框高度按行号等分，插值出一条"够用"的行 bbox。

    只服务于两件事，都不要求精确：
      1. 页眉 / 页脚判定 —— _drop_header_footer 只看顶边与底边
      2. 阅读顺序排序 —— _reading_order_key 只看 y 再看 x

    原来的实现把整框原样下发给每一行，于是 82 行共享 4 个整页框：
      「bbox[1] >= 页高 * 0.90」永远不成立，跨页重复的页脚一条都删不掉。
    """
    if not frame_bbox or total <= 0:
        return frame_bbox
    try:
        x0, y0, x1, y1 = (float(value) for value in frame_bbox[:4])
    except (TypeError, ValueError):
        return frame_bbox

    step = (y1 - y0) / float(total)
    top = y0 + step * index
    return [x0, round(top, 1), x1, round(top + step, 1)]


def _html_to_plain_rows(content: str) -> List[List[str]]:
    """把表格 HTML 拉平成「一行 = 若干格子」：外层每个 <tr> 一项，内层保留每个格子。

    原来这里直接把格子 join 成一整行。问题是版面框的第一/第二行往往是
    「页眉格子 + 正文格子」挤在同一个 <tr> 里，join 之后页眉被焊进正文，
    下游再没有任何办法拆开 —— 见 v2 第 3 页的
    '1.目的 保密管理制度 生效日期：203721 CONTROL LED DOCUMENT'。
    """
    rows: List[List[str]] = []
    for row in re.findall(r'<tr[^>]*>(.*?)</tr>', content or '', re.S | re.I):
        cells = [
            html.unescape(re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', '', cell)).strip())
            for cell in re.findall(r'<t[dh][^>]*>(.*?)</t[dh]>', row, re.S | re.I)
        ]
        cells = [cell for cell in cells if cell]
        if cells:
            rows.append(cells)
    return rows


def _html_to_plain_lines(content: str) -> List[str]:
    """兼容旧调用点：每行的格子 join 成一个字符串。"""
    return [' '.join(cells) for cells in _html_to_plain_rows(content)]

def _is_running_head_foot(text: str) -> bool:
    """这一格 / 这一行是不是版头版脚（页码、文件编号、受控文件那几个）。"""
    probe = re.sub(r'\s+', '', text or '')
    if not probe:
        return False
    if _PAGE_NO_RE.fullmatch(probe):
        return True
    return bool(_RUNNING_HEAD_FOOT_RE.search(probe))


def _frame_line_text(cells: List[str]) -> str:
    """一行里的格子：丢掉版头版脚格，剩下的拼成正文。"""
    kept = [cell for cell in cells if not _is_running_head_foot(cell)]
    return ' '.join(kept).strip()


def _join_frame_lines(lines: List[str]) -> List[str]:
    """把「上一行没说完」的行并成一段，恢复被 <tr> 切开的整句。

    判据（同时成立才并）：
      - 上一行末尾没有终止标点（。；！？：）
      - 本行不是新条款的开头（1.2 / a. / （3） / 第X条）
      - 上一行与本行都不是版头版脚 —— 版头版脚要留成独立元素，
        交给 _drop_header_footer 按坐标删，焊进正文就删不掉了
    """
    out: List[str] = []
    for line in lines:
        text = (line or '').strip()
        if not text:
            continue
        if (
            out
            and not _TERMINAL_RE.search(out[-1])
            and not _CLAUSE_START_RE.match(text)
            and not _is_running_head_foot(out[-1])
            and not _is_running_head_foot(text)
        ):
            out[-1] = out[-1] + text
        else:
            out.append(text)
    return out


def _expand_layout_frames(frames: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """兼容旧调用点：把合并单元还原成普通正文元素。"""
    out: List[Dict[str, Any]] = []
    for frame in frames:
        for unit in expand_layout_frame_for_merge(frame):
            out.append({
                'text': unit.get('text') or '',
                'content_type': 'text',
                'metadata': dict(unit.get('metadata') or {}),
            })
    return out

def expand_layout_frame_for_merge(
    frame: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """把版面框 rows 转成供二次合并器处理的文本单元。"""
    mode = str(config.OCR_TABLE_LAYOUT_FRAME_MODE or '').strip().lower()
    if mode == 'off':
        return []

    meta = frame.get('metadata') or {}
    min_chars = int(config.OCR_TABLE_LAYOUT_MIN_LINE_CHARS)
    rows = _html_to_plain_rows(frame.get('text') or '')
    lines = [
        _frame_line_text(cells)
        for cells in rows
    ]
    lines = [
        line for line in lines
        if len(_normalize_loose(line)) >= min_chars
        and _has_meaningful_char(line)
    ]

    if not lines:
        return []

    if mode == 'keep':
        lines = ['\n'.join(lines)]
    elif config.OCR_TABLE_LAYOUT_JOIN_LINES:
        lines = _join_frame_lines(lines)


    total = len(lines)
    units: List[Dict[str, Any]] = []
    for line_index, line in enumerate(lines):
        line_bbox = meta.get('bbox')
        bbox_mode = str(
            config.OCR_TABLE_LAYOUT_LINE_BBOX_MODE or ''
        ).strip().lower()
        if bbox_mode != 'frame':
            line_bbox = _interpolate_line_bbox(
                meta.get('bbox'),
                line_index,
                max(1, total),
            )

        metadata = dict(meta)
        metadata.update({
            'block_label': 'text',
            'block_order': (meta.get('block_order') or 0) * 1000 + line_index,
            'bbox': line_bbox,
            'layout_frame_bbox': meta.get('bbox'),
            'layout_frame_line': line_index,
            'layout_frame_from_table': True,
            'image_origin': 'pdf_page_render',
        })

        units.append({
            'kind': 'text',
            'type': 'NarrativeText',
            'text': line,
            'metadata': metadata,
            'page': meta.get('page') or meta.get('page_index'),
            'bbox': line_bbox,
            'block_id': meta.get('block_id'),
            'heading_level': None,
        })

    return units


def _table_boxes(result: Dict[str, Any]) -> List[List[float]]:
    """parsing_res_list 里所有 table 块的 bbox，用于限制行合并范围。"""
    boxes: List[List[float]] = []
    for block in result.get('parsing_res_list') or []:
        if str(block.get('block_label') or '').lower() != 'table':
            continue
        bbox = block.get('block_bbox')
        if not isinstance(bbox, (list, tuple)) or len(bbox) < 4:
            continue
        try:
            boxes.append([float(value) for value in bbox[:4]])
        except (TypeError, ValueError):
            continue
    return boxes


def _owning_table(bbox: Optional[List[float]], table_boxes: List[List[float]]) -> int:
    """行落在哪个表格块内；不在任何表格内返回 -1（按中心点判定）。"""
    if not bbox:
        return -1
    cx = (bbox[0] + bbox[2]) / 2.0
    cy = (bbox[1] + bbox[3]) / 2.0
    for index, box in enumerate(table_boxes):
        if box[0] <= cx <= box[2] and box[1] <= cy <= box[3]:
            return index
    return -1


def _merge_line_items(
    items: List[Dict[str, Any]],
    result: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """把整页 OCR 的逐行元素合并成段落级元素，避免每行各占一个元素。

    判据（paragraph 模式）：按阅读顺序，行距 <= 行高 * OCR_LINE_MERGE_GAP_RATIO
    且左边界偏差 <= 行高 * OCR_LINE_MERGE_INDENT_RATIO 才并入同一段。
    不跨表格块边界合并，否则相邻单元格的文字会被拼成一句没有意义的话。
    """
    mode = str(config.OCR_LINE_MERGE_MODE or '').strip().lower()
    if mode not in ('paragraph', 'page') or len(items) <= 1:
        return items

    table_boxes = _table_boxes(result)

    decorated = sorted(
        [(_line_bbox(item), item) for item in items],
        key=_decorated_line_sort_key,
    )

    groups: List[List[Any]] = []

    if mode == 'page':
        groups = [decorated]
    else:
        current: List[Any] = []
        prev_bbox: Optional[List[float]] = None
        prev_table = -1

        for bbox, item in decorated:
            table_index = _owning_table(bbox, table_boxes)

            if not current:
                current = [(bbox, item)]
                prev_bbox, prev_table = bbox, table_index
                continue

            height = max(
                1.0,
                (prev_bbox[3] - prev_bbox[1]) if prev_bbox else 1.0,
                (bbox[3] - bbox[1]) if bbox else 1.0,
            )
            gap = (bbox[1] - prev_bbox[3]) if (bbox and prev_bbox) else None
            indent = abs(bbox[0] - prev_bbox[0]) if (bbox and prev_bbox) else None

            mergeable = (
                bbox is not None
                and prev_bbox is not None
                and table_index == prev_table
                and gap <= height * config.OCR_LINE_MERGE_GAP_RATIO
                and indent <= height * config.OCR_LINE_MERGE_INDENT_RATIO
            )

            if mergeable:
                current.append((bbox, item))
            else:
                groups.append(current)
                current = [(bbox, item)]

            prev_bbox, prev_table = bbox, table_index

        if current:
            groups.append(current)

    merged: List[Dict[str, Any]] = []

    for group in groups:
        if not group:
            continue

        if len(group) == 1:
            merged.append(group[0][1])
            continue

        boxes = [bbox for bbox, _ in group if bbox]
        scores = [
            (item.get('metadata') or {}).get('score') for _, item in group
        ]
        scores = [float(score) for score in scores if isinstance(score, (int, float))]
        first_meta = group[0][1].get('metadata') or {}

        merged.append({
            'text': '\n'.join(
                str(item.get('text') or '') for _, item in group
            ),
            'content_type': 'text',
            'metadata': {
                'block_label': 'text',
                'block_order': first_meta.get('block_order'),
                'bbox': [
                    min(box[0] for box in boxes),
                    min(box[1] for box in boxes),
                    max(box[2] for box in boxes),
                    max(box[3] for box in boxes),
                ] if boxes else None,
                'score': min(scores) if scores else None,
                # 'page_index': first_meta.get('page_index'),
                'image_origin': 'overall_ocr_res',
                # 合并来源，便于排查这条由哪几行拼成
                'merged_line_count': len(group),
                'line_bboxes': [
                    [round(value, 1) for value in bbox]
                    for bbox, _ in group if bbox
                ],
            },
        })

    return merged

def _parse_overall_ocr(
    result: Dict[str, Any],
    known_text: str = '',
    min_match_chars: int = 0,
) -> List[Dict[str, Any]]:
    """解析 overall_ocr_res / 顶层 rec_texts。

    Args:
        result: OCR 服务返回的 result
        known_text: 已由 parsing_res_list 收纳的文本（原文，内部再做标点无关归一化）
        min_match_chars: 参与去重判定所需的最小字符数；0 表示取 config 默认值

    这里做三件过滤，都只作用在"整页 OCR 的逐行结果"上：
    1. 置信度低于 OCR_MIN_SCORE 的行丢弃；
    2. 纯标点行丢弃；落在表格 bbox 内的单字符行丢弃；
    3. 已出现在结构化块（表格 HTML）里的行丢弃 —— 长行用标点无关子串匹配，
       短行额外要求"中心点落在该表格 bbox 内"。
    """
    ocr = result.get('overall_ocr_res') or result
    texts = ocr.get('rec_texts') or []
    scores = ocr.get('rec_scores') or []
    boxes = ocr.get('rec_boxes') or []

    if min_match_chars <= 0:
        min_match_chars = config.OCR_MIN_MATCH_CHARS

    table_regions = (
        _table_regions(result) if config.OCR_DROP_LINES_IN_TABLE_BBOX else []
    )
    table_min_match = max(1, int(config.OCR_TABLE_LINE_MIN_MATCH_CHARS))
    # 图片区域里的文字会被 pdf_figures 按 bbox 复用，落在其中的行不能剔
    skip_labels = {
        part.strip().lower()
        for part in str(config.PDF_FIGURE_SKIP_LABELS or '').split(',')
        if part.strip()
    }
    figure_boxes = [
        region.get('bbox')
        for region in _parse_figure_regions(result)
        if str(region.get('label') or '').strip().lower() not in skip_labels
    ]
    known_loose = _normalize_loose(known_text)

    items: List[Dict[str, Any]] = []
    dropped = {'score': 0, 'punct': 0, 'single': 0, 'in_table': 0}

    for idx, text in enumerate(texts):
        content = (text or '').strip()
        if not content:
            continue

        score = scores[idx] if idx < len(scores) else None
        line_box = _coerce_bbox(boxes[idx] if idx < len(boxes) else None)
        probe = _normalize_loose(content)

        # ① 置信度下限
        if (
            config.OCR_MIN_SCORE > 0
            and isinstance(score, (int, float))
            and float(score) < config.OCR_MIN_SCORE
        ):
            dropped['score'] += 1
            continue

        # ② 纯标点行（/, -, ·…）：对检索没有任何价值
        if config.OCR_DROP_PUNCT_ONLY and not _has_meaningful_char(content):
            dropped['punct'] += 1
            continue

        in_figure = bool(line_box) and any(
            _center_in(line_box, box) for box in figure_boxes
        )

        # ③ 表格里的单字符行：表格 HTML 已经承载了这些格子
        if (
            config.OCR_DROP_SINGLE_CHAR_IN_TABLE
            and len(probe) == 1
            and not in_figure
            and any(_center_in(line_box, region['bbox']) for region in table_regions)
        ):
            dropped['single'] += 1
            continue

        # ④ 长行：标点无关的子串匹配（原来只比严格子串，标点差异会漏）
        if known_loose and len(probe) >= min_match_chars and probe in known_loose:
            continue

        # ⑤ 表格内的短行：位置（中心点在表格 bbox 内）+ 内容（是该表格 HTML 的子串）
        if (
            table_regions
            and not in_figure
            and len(probe) >= table_min_match
            and any(
                _center_in(line_box, region['bbox']) and probe in region['loose']
                for region in table_regions
            )
        ):
            dropped['in_table'] += 1
            continue

        items.append({
            'text': content,
            'content_type': 'text',
            'metadata': {
                'block_label': 'text',
                'block_order': idx,
                'bbox': boxes[idx] if idx < len(boxes) else None,
                'score': score,
                # 'page_index': result.get('page_index'),
                # 标记来源，便于后续排查"这条是表格块里的还是整页 OCR 补的"
                'image_origin': 'overall_ocr_res',
            },
        })

    if any(dropped.values()):
        logger.info(
            "整页 OCR 过滤: 低置信 %s 条, 纯标点 %s 条, 表内单字符 %s 条, "
            "表内重复 %s 条（原始 %s 行）",
            dropped['score'], dropped['punct'], dropped['single'],
            dropped['in_table'], len(texts),
        )

    return _merge_line_items(items, result)



def recognize(image_path: str) -> List[Dict[str, Any]]:
    """对单张图片做 OCR，返回 [{text, content_type, metadata}]。

    Args:
        image_path: 本地图片路径

    Returns:
        元素列表；任何失败都返回空列表

    实现说明：逻辑全部搬到 recognize_page（见 4.3），这里只取 items。
    保留本函数是为了不改动既有调用方
    （image_recognizer.py:168、unstructured_parser.py:324）。
    """
    return recognize_page(image_path)['items']

def recognize_page(image_path: str) -> Dict[str, Any]:
    """整页 OCR + 版面框。给 PDF 路径用。

    与 recognize 的唯一区别：除了文字元素，还把 layout_det_res.boxes
    里的图片区域和坐标系尺寸带出来。

    Returns:
        {
          'success': bool,            # OCR 服务是否正常返回（不表示识别到内容）
          'items': [...],             # 与 recognize 完全一致的文字元素
          'figure_regions': [...],    # [{'label','bbox','score'}]，已按 score 降序
          'width': int,               # 服务实际处理的那张图的宽（坐标系基准）
          'height': int,
        }

    任何失败都返回 success=False 与空内容，不抛异常。
    """
    if not config.OCR_ENABLED:
        if config.STRICT_MEDIA_REQUIRED:
            raise OcrResponseError("OCR 未启用，但当前文档要求 OCR")
        return {
            'success': True,
            'items': [],
            'figure_regions': [],
            'width': 0,
            'height': 0,
            'skipped': True,
            'skip_reason': 'ocr_disabled',
        }
    
    if not image_path or not os.path.exists(image_path):
        raise OcrResponseError(f"OCR 图片不存在: {image_path}")
    
    result = _request_ocr(image_path)
    if not result:
        raise OcrResponseError(f"OCR 返回空结果: {image_path}")

    ignore_labels = set(result.get('model_settings', {}).get('markdown_ignore_labels') or [])
    ignore_labels = ignore_labels | DEFAULT_IGNORE_LABELS
    
    items = _parse_structured_blocks(result, ignore_labels)

    # 摘出版面框。普通结构化文本块和版面框走不同的合并策略。
    frames = [
        item
        for item in items
        if (item.get('metadata') or {}).get('layout_frame')
    ]
    if frames:
        items = [
            item
            for item in items
            if not (item.get('metadata') or {}).get('layout_frame')
        ]

    # 新增：合并 parsing_res_list 中被拆开的普通正文块。
    items = text_merger.merge_structured_text_blocks(items)

    # 仍然使用原始 parsing_res_list 构建整页已知文本。
    known_text = _normalize_for_match(
        ''.join(
            (block.get('block_content') or '')
            for block in (result.get('parsing_res_list') or [])
        )
    )

    extra_items = _parse_overall_ocr(
        result,
        known_text=known_text,
    )

    # 新增：删除与结构化正文重复的短 OCR 碎片。
    if extra_items:
        extra_items = text_merger.deduplicate_ocr_fragments(
            extra_items,
            structured_items=items,
        )

    if extra_items:
        logger.info(
            "整体 OCR 补齐 %s 个元素（结构化块 %s 个）",
            len(extra_items),
            len(items),
        )
        items.extend(extra_items)
    elif not items and not frames:
        logger.warning("parsing_res_list 与 overall_ocr_res 均为空，本页无可用内容")

    # 版面框单独展开。
    # OCR_TABLE_LAYOUT_FRAME_MODE=merge 时，
    # expand_layout_frame_for_merge() 会按句/条款生成段落级 text。
    if frames:
        expanded = _expand_layout_frames(frames)
        logger.info(
            "版面框还原为正文: %s 个框 -> %s 个正文元素",
            len(frames),
            len(expanded),
        )
        items = items + expanded

    regions = _parse_figure_regions(result)
    logger.info(
        "OCR 完成: %s 个元素, %s 个图片区域, 坐标系 %sx%s, 文件: %s",
        len(items), len(regions), result.get('width'), result.get('height'),
        os.path.basename(image_path),
    )

    return {
        'success': True,
        'items': items,
        'figure_regions': regions,
        'width': int(result.get('width') or 0),
        'height': int(result.get('height') or 0),
    }


class OcrResponseError(RuntimeError):
    """OCR 服务返回了非 200 / 非 JSON / success=False 的响应。

    这类错误可能是服务端瞬时异常（例如返回 HTML 的 500 页），
    允许重试；鉴权、参数类 4xx 由 is_retryable_http 判定为不可重试。
    """


def _request_ocr(image_path: str) -> Dict[str, Any]:
    """发一次 OCR 请求，返回 result 段；失败抛 OcrResponseError。"""

    try:
        file_size = os.path.getsize(image_path)
        file_raw_limit = int(config.OCR_RAW_FILE_MAX_BYTES)
        if file_size > 0 and file_size > file_raw_limit:
            raise OcrResponseError(
                f"OCR 图片超过字节上限，拒绝继续: "
                f"file={image_path}, size={file_size}, "
                f"limit={config.OCR_RAW_FILE_MAX_BYTES}"
            )

        file_bytes = _read_image_bytes(image_path)
        file_bytes_limit = int(config.OCR_MAX_IMAGE_BYTES)
        file_bytes_size = len(file_bytes)
        if file_bytes_size > 0 and file_bytes_size > file_bytes_limit:
             raise OcrResponseError(
                f"OCR 图片超过字节上限（缩放后），拒绝继续: "
                f"file={image_path}, size={file_size}, "
                f"limit={file_bytes_limit}"
            )

        filename = os.path.basename(image_path)

        # 注意：字段名必须是 file，换成 image 会收到 400 {"error":"no file"}
        files = {'file': (filename, file_bytes, 'application/octet-stream')}

        logger.info("调用 OCR: %s, 文件: %s, 大小: %s",
                    config.OCR_API_URL, filename, len(file_bytes))

        result = retry.call_with_retry(
            partial(_post_ocr_request, files),
            stage="ocr",
            max_attempts=config.OCR_MAX_ATTEMPTS,
            delay_seconds=config.OCR_RETRY_DELAY_SECONDS,
            backoff=config.OCR_RETRY_BACKOFF,
            should_retry=_should_retry_ocr,
            source_ref=image_path,
        )
        return result
    except requests.exceptions.ConnectionError as ex:
        logger.error("无法连接 OCR 服务（已重试）: %s", config.OCR_API_URL)
        raise OcrResponseError(f"无法连接 OCR 服务: {config.OCR_API_URL}") from ex
    except requests.exceptions.Timeout as ex:
        logger.error("OCR 请求超时（已重试，%ss）: %s", config.OCR_TIMEOUT, image_path)
        raise OcrResponseError(f"OCR 请求超时: {config.OCR_TIMEOUT}s") from ex
    except Exception as ex:
        logger.error("OCR 调用异常（已重试）: %s", ex)
        if isinstance(ex, OcrResponseError):
            raise
        raise OcrResponseError(f"OCR 调用异常: {ex}") from ex

@serialize_image_call("ocr")
def _post_ocr_request(files: Dict[str, Any]) -> Dict[str, Any]:
    """单次 OCR HTTP 请求。重试由 retry.call_with_retry 负责。"""
    begin_external_wait(
        "ocr_http",
        min(
            float(config.HEARTBEAT_LEASE_MAX_SECONDS),
            float(config.OCR_TIMEOUT + 10),
        ),
        reason="ocr_structure",
    )
    try:
        if config.OCR_PROVIDER != 'pp_structure':
            raise OcrResponseError('OCR 服务协议不受支持')
        headers = {}
        if config.OCR_API_KEY:
            if config.OCR_API_KEY_HEADER not in {'Authorization', 'X-API-Key', 'api-key'}:
                raise OcrResponseError('OCR 鉴权请求头不受支持')
            headers[config.OCR_API_KEY_HEADER] = (
                'Bearer ' + config.OCR_API_KEY if config.OCR_API_KEY_HEADER == 'Authorization' else config.OCR_API_KEY
            )
        response = requests.post(
            config.OCR_API_URL,
            files=files,
            headers=headers,
            allow_redirects=False,
            timeout=config.OCR_TIMEOUT,
        )
        if response.status_code != 200:
            logger.error(
                "OCR 返回非 200: %s",
                response.status_code,
            )
            if 300 <= response.status_code < 400:
                raise OcrResponseError('OCR 地址发生重定向，请填写最终接口地址')
            response.raise_for_status()

        try:
            payload = response.json()
        except ValueError as ex:
            logger.error("OCR 返回非 JSON")
            raise OcrResponseError(
                "OCR 返回非 JSON，请核对结构化 OCR 接口地址"
            ) from ex

        if not isinstance(payload, dict) or not payload.get('success'):
            logger.error("OCR 处理失败")
            raise OcrResponseError(
                "OCR 处理失败，请核对服务协议、鉴权和请求参数"
            )

        result = payload.get('result') or {}
        if not isinstance(result, dict):
            raise OcrResponseError('OCR 结构化结果必须是对象')
    except Exception as ex:
        end_external_wait("ocr_http", success=False, error=str(ex))
        raise
    end_external_wait("ocr_http", success=True)
    return result

def _should_retry_ocr(ex: BaseException) -> bool:
    """服务端异常响应允许重试；HTTP 4xx 交由统一判定。"""
    if isinstance(ex, OcrResponseError):
        return True
    return retry.is_retryable_http(ex)

def _parse_figure_regions(result: Dict[str, Any]) -> List[Dict[str, Any]]:
    """从 layout_det_res.boxes 提取图片区域。
    坐标系：与 result.width / result.height 同一个像素空间
    （实测页面级表格框为 0,0,577,807，而 width=577, height=807，
      说明框的坐标就是"发给服务的那张图"的像素坐标）。
    """
    layout = result.get('layout_det_res') or {}
    boxes = layout.get('boxes') or []
    if not boxes:
        logger.info("响应里没有 layout_det_res.boxes，跳过图片区域识别")
        return []

    labels = {
        part.strip().lower()
        for part in str(config.PDF_FIGURE_LABELS or '').split(',')
        if part.strip()
    }

    regions: List[Dict[str, Any]] = []
    for box in boxes:
        label = str(box.get('label') or '').strip().lower()
        if label not in labels:
            continue

        # 字段名是 coordinate；为兼容个别版本，同时兜一下 bbox
        coord = box.get('coordinate') or box.get('bbox')
        if not coord or len(coord) != 4:
            logger.warning("版面框坐标异常，跳过: label=%s, coord=%s", label, coord)
            continue

        try:
            bbox = [float(v) for v in coord]
        except (TypeError, ValueError):
            continue

        score = float(box.get('score') or 0.0)
        if score < config.PDF_FIGURE_MIN_SCORE:
            continue

        regions.append({'label': label, 'bbox': bbox, 'score': score})

    # 高置信度优先，便于调用方按 PDF_FIGURE_MAX_PER_PAGE 截断
    regions.sort(key=_ocr_region_score_key, reverse=True)
    return regions


# 公开别名：供 pdf_figures.py 复用。
# 原名 _normalize_for_match 保持不变，避免改动 image_recognizer.py:63,67 的既有调用。
normalize_for_match = _normalize_for_match

__all__ = ['recognize', 'recognize_page', 'normalize_for_match']
