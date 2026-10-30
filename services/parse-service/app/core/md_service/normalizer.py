"""Markdown 文本规范化、图片标记与代码围栏扫描。"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Tuple

from app.core.utils import config

from .models import MdImageKind, MdImageRef


MD_IMAGE_MARKER_RE = re.compile(r"MDIMAGEREF(?P<index>\d{8})TOKEN")
_IMAGE_RE = re.compile(
    r"!\[(?P<alt>[^\]]*)\]"
    r"\(\s*(?P<ref><[^>\n]+>|[^)\s]+)"
    r"(?:\s+(?:\"[^\"]*\"|'[^']*'|\([^)]*\)))?\s*\)",
    re.DOTALL,
)
_HTML_IMG_RE = re.compile(
    r"<img\b[^>]*?\bsrc\s*=\s*(?P<quote>[\"'])(?P<src>.*?)(?P=quote)[^>]*>",
    re.IGNORECASE | re.DOTALL,
)
_HTML_ALT_RE = re.compile(
    r"\balt\s*=\s*(?P<quote>[\"'])(?P<alt>.*?)(?P=quote)",
    re.IGNORECASE | re.DOTALL,
)
_HEADING_RE = re.compile(
    r"^(?P<level>#{1,6})\s+(?P<title>.+?)\s*#*\s*$"
)
_FENCE_RE = re.compile(
    r"^[ \t]{0,3}(?P<fence>`{3,}|~{3,})[ \t]*(?P<info>[^\r\n]*)$"
)
# 保留 tab / LF / CR；其余 C0 控制字符会在 HTML 解析阶段造成截断或异常。
_MARKDOWN_CONTROL_CHARS_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f]"
)

_ENCODINGS = (
    "utf-8-sig",
    "utf-8",
    "gb18030",
    "gb2312",
    "gbk",
    "big5",
)


def build_image_marker(index: int) -> str:
    """生成只用于内部解析的图片占位标记。"""

    return f"MDIMAGEREF{index:08d}TOKEN"


def decode_markdown(md_path: str) -> str:
    """按常见 Markdown 编码依次解码，失败时给出明确异常。"""

    data = Path(md_path).read_bytes()
    last_error: Exception | None = None
    encodings = tuple(
        getattr(config, "MD_ENCODING_CANDIDATES", _ENCODINGS)
        or _ENCODINGS
    )
    for encoding in encodings:
        try:
            return data.decode(encoding)
        except UnicodeDecodeError as ex:
            last_error = ex
    raise ValueError(f"无法识别 Markdown 编码: {md_path}") from last_error


def sanitize_markdown_text(text: str) -> str:
    """移除会破坏 HTML 解析的不可见控制字符。

    Markdown 数据字典等文件可能包含 NUL (`\x00`)。partition_md 会先把
    Markdown 转成 HTML，再交给 partition_html / lxml 解析，而 lxml 遇到
    NUL 时会提前停止消费后续 HTML，表现为“文档只解析到一半”。

    这里仅移除 C0 控制字符，保留制表、换行和回车，不改变正常 Markdown 排版。
    """
    return _MARKDOWN_CONTROL_CHARS_RE.sub("", str(text or ""))


def normalize_tables(text: str) -> str:
    """规范化 GFM 表格，同时跳过代码围栏内部内容。"""

    lines = text.splitlines()
    protected_lines = _protected_line_numbers(scan_code_fences(text))
    output: List[str] = []
    index = 0

    while index < len(lines):
        line = lines[index]
        line_number = index + 1
        if line_number in protected_lines:
            output.append(line.rstrip())
            index += 1
            continue

        if "|" not in line:
            output.append(line.rstrip())
            index += 1
            continue

        next_index = index + 1
        next_line = lines[next_index] if next_index < len(lines) else ""
        if next_index + 1 in protected_lines:
            output.append(line.rstrip())
            index += 1
            continue

        if not _is_separator_row(next_line):
            current_cells = _split_table_row(line)
            following_cells = _split_table_row(next_line)
            if (
                len(current_cells) >= 2
                and len(current_cells) == len(following_cells)
                and next_line.strip()
            ):
                output.append(_normalize_table_row(current_cells))
                output.append(
                    "| " + " | ".join(["---"] * len(current_cells)) + " |"
                )
            else:
                output.append(line.rstrip())
            index += 1
            continue

        output.append(_normalize_table_row(_split_table_row(line)))
        output.append(_normalize_table_row(_split_table_row(next_line)))
        index += 2

        while index < len(lines):
            if index + 1 in protected_lines or "|" not in lines[index]:
                break
            output.append(_normalize_table_row(_split_table_row(lines[index])))
            index += 1

    normalized = "\n".join(output)
    if text.endswith("\n"):
        normalized += "\n"
    return normalized


def extract_images_with_markers(
    text: str,
    *,
    start_index: int = 0,
) -> Tuple[str, List[MdImageRef]]:
    """把代码围栏外的 Markdown / HTML 图片替换成内部标记。"""

    refs: List[MdImageRef] = []
    parts: List[str] = []
    protected_lines = _protected_line_numbers(scan_code_fences(text))

    for line_number, line in enumerate(text.splitlines(keepends=True), 1):
        if line_number in protected_lines:
            parts.append(line)
            continue

        matches = []
        for match in _IMAGE_RE.finditer(line):
            raw_ref = (match.group("ref") or "").strip()
            if raw_ref.startswith("<") and raw_ref.endswith(">"):
                raw_ref = raw_ref[1:-1].strip()
            matches.append(
                (
                    match.start(),
                    match.end(),
                    (match.group("alt") or "").strip(),
                    raw_ref,
                )
            )
        for match in _HTML_IMG_RE.finditer(line):
            alt_match = _HTML_ALT_RE.search(match.group(0))
            matches.append(
                (
                    match.start(),
                    match.end(),
                    (alt_match.group("alt") if alt_match else "").strip(),
                    (match.group("src") or "").strip(),
                )
            )

        cursor = 0
        for start, end, alt, raw_ref in sorted(matches, key=lambda item: item[0]):
            if start < cursor:
                continue
            parts.append(line[cursor:start])

            index = start_index + len(refs)
            refs.append(
                MdImageRef(
                    index=index,
                    alt=alt,
                    raw_ref=raw_ref,
                    kind=MdImageKind.UNRESOLVED,
                )
            )
            parts.append(build_image_marker(index))
            cursor = end

        parts.append(line[cursor:])

    return "".join(parts), refs


def scan_heading_lines(text: str) -> List[Dict[str, Any]]:
    """扫描代码围栏外的 ATX 标题，保留标题层级。"""

    headings: List[Dict[str, Any]] = []
    protected_lines = _protected_line_numbers(scan_code_fences(text))

    for line_number, line in enumerate(text.splitlines(), 1):
        if line_number in protected_lines:
            continue

        match = _HEADING_RE.match(line)
        if not match:
            continue

        headings.append(
            {
                "level": len(match.group("level")),
                "title": match.group("title").strip(),
            }
        )
    return headings


def scan_code_fences(md_text: str) -> List[Dict[str, Any]]:
    """扫描行首围栏代码块，返回语言、正文、原文和行号范围。"""

    lines = md_text.splitlines()
    fences: List[Dict[str, Any]] = []
    index = 0

    while index < len(lines):
        opening = _FENCE_RE.match(lines[index])
        if not opening:
            index += 1
            continue

        fence = opening.group("fence")
        info = (opening.group("info") or "").strip()
        start_line = index
        index += 1
        body: List[str] = []
        closing_index: int | None = None

        while index < len(lines):
            closing = _FENCE_RE.match(lines[index])
            if (
                closing
                and closing.group("fence")[0] == fence[0]
                and len(closing.group("fence")) >= len(fence)
                and not (closing.group("info") or "").strip()
            ):
                closing_index = index
                break
            body.append(lines[index])
            index += 1

        end_line = closing_index if closing_index is not None else len(lines) - 1
        raw_lines = lines[start_line:end_line + 1] if lines else []
        fences.append(
            {
                "index": len(fences),
                "fence": fence,
                "language": _fence_language(info),
                "info": info or None,
                "text": "\n".join(body),
                "raw": "\n".join(raw_lines),
                "start_line": start_line + 1,
                "end_line": end_line + 1,
                "closed": closing_index is not None,
            }
        )

        if closing_index is None:
            break
        index = closing_index + 1

    return fences


def _fence_language(info: str) -> str | None:
    """取 info string 的第一个 token 作为语言名。"""

    if not info:
        return None

    token = info.split(maxsplit=1)[0].strip()
    if token.startswith("{") and token.endswith("}"):
        token = token[1:-1].strip()
    return token or None


def _protected_line_numbers(fences: List[Dict[str, Any]]) -> set[int]:
    """把代码围栏的行号展开成集合，便于逐行跳过。"""

    protected: set[int] = set()
    for fence in fences:
        start = int(fence.get("start_line") or 0)
        end = int(fence.get("end_line") or 0)
        if start > 0 and end >= start:
            protected.update(range(start, end + 1))
    return protected


def _split_table_row(line: str) -> List[str]:
    raw = line.strip()
    if raw.startswith("|"):
        raw = raw[1:]
    if raw.endswith("|"):
        raw = raw[:-1]
    return [cell.strip() for cell in raw.split("|")]


def _normalize_table_row(cells: List[str]) -> str:
    return "| " + " | ".join(cells) + " |"


def _is_separator_row(line: str) -> bool:
    cells = _split_table_row(line)
    if len(cells) < 2:
        return False
    for cell in cells:
        if not re.fullmatch(r":?-{3,}:?", cell.strip()):
            return False
    return True


__all__ = [
    "MD_IMAGE_MARKER_RE",
    "build_image_marker",
    "decode_markdown",
    "sanitize_markdown_text",
    "extract_images_with_markers",
    "normalize_tables",
    "scan_code_fences",
    "scan_heading_lines",
]
