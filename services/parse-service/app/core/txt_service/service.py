"""TXT 独立解析服务：编码识别 → 控制字符清洗 → 段落切分。"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.core.utils import config

from .models import TxtParseOptions, TxtParseResult

logger = logging.getLogger(__name__)

# 与 md_service.normalizer 保持同一套候选：不允许追加 latin-1，
# 它几乎不会抛 UnicodeDecodeError，会把乱码伪装成"解码成功"。
_DEFAULT_ENCODINGS = (
    "utf-8-sig",
    "utf-8",
    "gb18030",
    "gb2312",
    "gbk",
    "big5",
)

# 剔除会破坏下游解析的 C0 控制字符；保留 tab / LF / CR。
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")

# 一个或多个空行（允许行内只有空白）视为段落边界。
_PARAGRAPH_SPLIT_RE = re.compile(r"\n[ \t]*\n+")


class TxtService:
    """把纯文本解析为统一元素结构，最终切片仍交给通用切片器。"""

    def parse(
        self,
        txt_path: str,
        source_filename: Optional[str] = None,
        options: Optional[TxtParseOptions] = None,
    ) -> List[Dict[str, Any]]:
        """解析 TXT，返回段落级元素。

        本服务只做"解码 + 清洗 + 按空行切段"，**不做长度切分**：
        块长由统一字符切片器（CHUNKING_MAX_CHARACTERS）收口，
        与 Markdown 的口径一致。
        """
        parse_options = options or TxtParseOptions()
        path = Path(txt_path)
        text = self._decode(path, parse_options)
        text = _CONTROL_CHARS_RE.sub("", text)
        paragraphs = self._split_paragraphs(text)
        if not paragraphs:
            raise ValueError(f"TXT 无有效内容: {path}")

        filename = source_filename or parse_options.source_filename or path.name
        items: List[Dict[str, Any]] = []
        for index, paragraph in enumerate(paragraphs):
            items.append({
                "doc_id": None,
                "element_id": f"{index}",
                "parent_id": None,
                "type": "NarrativeText",
                "content_type": "text",
                "text": paragraph,
                "metadata": {
                    "source": str(path),
                    "filename": filename,
                    "paragraph_index": index,
                },
            })

        result = TxtParseResult(
            items=items,
            text_length=len(text),
            paragraph_count=len(paragraphs),
        )
        logger.info(
            "TXT 解析完成: %s, 段落=%s, 字符=%s",
            txt_path,
            result.paragraph_count,
            result.text_length,
        )
        return result.items

    @staticmethod
    def _decode(path: Path, options: TxtParseOptions) -> str:
        """按候选编码依次解码；全部失败时给出明确异常。"""
        data = path.read_bytes()
        if not data:
            raise ValueError(f"文件为空: {path}")

        encodings = tuple(
            options.encoding_candidates
            or getattr(config, "TXT_ENCODING_CANDIDATES", _DEFAULT_ENCODINGS)
            or _DEFAULT_ENCODINGS
        )
        last_error: Optional[Exception] = None
        for encoding in encodings:
            try:
                return data.decode(encoding)
            except UnicodeDecodeError as ex:
                last_error = ex
        raise ValueError(f"无法识别 TXT 编码: {path}") from last_error

    @staticmethod
    def _split_paragraphs(text: str) -> List[str]:
        """按空行切段，丢弃空白段，保留段内换行。"""
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        pieces = _PARAGRAPH_SPLIT_RE.split(normalized)
        return [piece.strip() for piece in pieces if piece.strip()]