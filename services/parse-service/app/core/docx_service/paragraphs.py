

import re
from typing import List, Optional, Tuple

from docx.oxml.ns import qn

# 编号前缀规则表：(正则, 固定层级)
# 固定层级为 0 表示"多级阿拉伯数字"，层级由数字段数决定
_NUMBERING_RULES: List[Tuple[str, int]] = [
    (r"^(\d+(?:[.．]\d+)+)", 0),
    (r"^(第\s*[0-9一二三四五六七八九十百]+\s*[章节条款])", 1),
    (r"^(\d+)\s*[、.．]", 1),
    (r"^([一二三四五六七八九十]+)\s*[、.．]", 1),
    (r"^[（(]\s*(\d+)\s*[）)]", 2),
    (r"^[（(]\s*([一二三四五六七八九十]+)\s*[）)]", 2),
    (r"^([\u2460-\u2473])", 3),
]

# 标题样式：Heading 1 / 标题 1；Title / 标题
_HEADING_STYLE_RE = re.compile(r"^(?:heading|标题)\s*(\d+)?", re.IGNORECASE)


class DocxParagraphTools:
    """段落级文本处理工具。"""
    """DOCX 段落文本处理：清理、类型判断、标题层级与编号前缀。"""

    def clean_text(self, value: str) -> str:
        """规范化 Word 文本，同时保留段落边界。"""
        text = (value or "").replace("\xa0", " ")
        text = re.sub(r"[ \t\r\f\v]+", " ", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()

    def paragraph_type(self, paragraph) -> str:
        """把常见 Word 段落样式映射为解析元素类型。"""
        # 先按大纲级别/标题样式判断，避免只认样式名时漏掉中文模板
        if self.heading_level(paragraph):
            return "Title"

        style = str(
            getattr(getattr(paragraph, "style", None), "name", "") or ""
        ).lower()

        if "list" in style or "列表" in style:
            return "ListItem"
        return "NarrativeText"

    def heading_level(self, paragraph) -> Optional[int]:
        """一级规则：返回标题层级，正文返回 None。

        判定顺序：
            1. w:pPr/w:outlineLvl（Word 大纲级别，0 基，转成 1 基）
            2. 段落样式名（Heading N / 标题 N / Title / 标题）
        """
        outline = self._outline_level(paragraph)
        if outline:
            return outline

        try:
            style = str(getattr(paragraph.style, "name", "") or "").strip()
        except Exception:
            # 样式表缺失时 python-docx 会抛异常，按正文处理
            return None

        if not style:
            return None
        if style.lower() == "title" or style == "标题":
            return 1

        match = _HEADING_STYLE_RE.match(style)
        if match:
            return int(match.group(1)) if match.group(1) else 1
        return None

    def numbering_prefix(self, text: str) -> Tuple[Optional[str], Optional[int]]:
        """二级规则：解析段首编号，返回 (编号文本, 层级)。

        未命中任何编号规则时返回 (None, None)。
        """
        value = (text or "").lstrip()

        for pattern, fixed_depth in _NUMBERING_RULES:
            match = re.match(pattern, value)
            if not match:
                continue

            prefix = match.group(0).strip()
            # 多级阿拉伯数字：层级等于数字段数，3.2.1 -> 3
            depth = len(re.findall(r"\d+", prefix)) if fixed_depth == 0 else fixed_depth
            return prefix, depth

        return None, None

    @staticmethod
    def _outline_level(paragraph) -> Optional[int]:
        """读取 w:pPr/w:outlineLvl，返回 1 基层级。"""
        try:
            nodes = paragraph._p.xpath("./w:pPr/w:outlineLvl")
        except Exception:
            return None

        if not nodes:
            return None

        try:
            return int(nodes[0].get(qn("w:val"))) + 1
        except (TypeError, ValueError):
            return None