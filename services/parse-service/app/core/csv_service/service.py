"""CSV 独立解析服务：编码识别 → 分隔符嗅探 → 表格元素。"""

from __future__ import annotations

import csv
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.core.chunking.table_column_grouper import (
    render_table_html,
    table_text_from_matrix,
)
from app.core.utils import config

from .models import CsvParseOptions, CsvParseResult

logger = logging.getLogger(__name__)

_DEFAULT_ENCODINGS = (
    "utf-8-sig",
    "utf-8",
    "gb18030",
    "gb2312",
    "gbk",
    "big5",
)

# 嗅探用的采样长度与候选分隔符。
_SNIFF_SAMPLE_CHARS = 8192
_CANDIDATE_DELIMITERS = ",;\t|"


class CsvService:
    """把 CSV 解析为统一元素结构，最终切片仍交给通用切片器。"""

    def parse(
        self,
        csv_path: str,
        source_filename: Optional[str] = None,
        options: Optional[CsvParseOptions] = None,
    ) -> List[Dict[str, Any]]:
        """解析 CSV，返回表格元素（或 Markdown 文本元素）。"""
        parse_options = options or CsvParseOptions()
        path = Path(csv_path)
        text = self._decode(path, parse_options)
        delimiter = self._detect_delimiter(text, parse_options)
        rows = self._read_rows(text, delimiter)
        if not rows:
            raise ValueError(f"CSV 无有效内容: {path}")

        has_header = self._resolve_flag(
            parse_options.first_row_as_header,
            "CSV_FIRST_ROW_AS_HEADER",
            True,
        )
        emit_table = self._resolve_flag(
            parse_options.emit_table,
            "CSV_EMIT_TABLE",
            True,
        )

        width = max(len(row) for row in rows)
        matrix = [self._pad_row(row, width) for row in rows]
        data_row_count = len(matrix) - 1 if has_header else len(matrix)

        filename = source_filename or parse_options.source_filename or path.name
        metadata: Dict[str, Any] = {
            "source": str(path),
            "filename": filename,
            "csv_row_count": data_row_count,
            "csv_column_count": width,
            "csv_has_header": has_header,
            "csv_delimiter": delimiter,
        }

        # 表格链路（extract_table_matrix / matrix_header_text / 主服务
        # TableRowSplitter）统一按"首行=表头"处理，因此 HTML 渲染固定把首行
        # 放进 <thead>；csv_has_header 只在 metadata 里记录真实语义。
        head = matrix[0]
        data_rows = matrix[1:]
        if emit_table:
            items = [
                self._table_item(
                    head=head,
                    rows=data_rows,
                    metadata=metadata,
                )
            ]
        else:
            items = [
                self._markdown_text_item(
                    head=head if has_header else [],
                    rows=data_rows if has_header else matrix,
                    metadata=metadata,
                )
            ]

        result = CsvParseResult(
            items=items,
            row_count=data_row_count,
            column_count=width,
            delimiter=delimiter,
            has_header=has_header,
        )
        logger.info(
            "CSV 解析完成: %s, 行=%s, 列=%s, 分隔符=%r, 表格模式=%s",
            csv_path,
            result.row_count,
            result.column_count,
            result.delimiter,
            emit_table,
        )
        return result.items

    @staticmethod
    def _table_item(
        head: List[str],
        rows: List[List[str]],
        metadata: Dict[str, Any],
    ) -> Dict[str, Any]:
        """产出表格元素：text 是 HTML，metadata.table_text 是纯文本。"""
        item_metadata = dict(metadata)
        item_metadata["table_text"] = table_text_from_matrix(head, rows)
        return {
            "doc_id": None,
            "element_id": "0",
            "parent_id": None,
            "type": "Table",
            "content_type": "table",
            "text": render_table_html(head, rows),
            "metadata": item_metadata,
        }

    @staticmethod
    def _markdown_text_item(
        head: List[str],
        rows: List[List[str]],
        metadata: Dict[str, Any],
    ) -> Dict[str, Any]:
        """备选口径：产出 Markdown 管道表文本元素。

        head 为空表示"首行不是表头"，此时不渲染分隔行，
        全部行按数据行输出（与迁移前的文本口径一致）。
        """
        lines: List[str] = []
        if head:
            lines.append("| " + " | ".join(head) + " |")
            lines.append("| " + " | ".join(["---"] * len(head)) + " |")
        lines.extend("| " + " | ".join(row) + " |" for row in rows)
        return {
            "doc_id": None,
            "element_id": "0",
            "parent_id": None,
            "type": "NarrativeText",
            "content_type": "text",
            "text": "\n".join(lines),
            "metadata": dict(metadata),
        }

    @staticmethod
    def _pad_row(row: List[str], width: int) -> List[str]:
        """补齐不等长行，并把单元格内的换行折叠为空格。"""
        cells = [
            str(cell or "").replace("\r", " ").replace("\n", " ").strip()
            for cell in row
        ]
        return cells + [""] * (width - len(cells))

    @staticmethod
    def _decode(path: Path, options: CsvParseOptions) -> str:
        """按候选编码依次解码；全部失败时给出明确异常。"""
        data = path.read_bytes()
        if not data:
            raise ValueError(f"文件为空: {path}")

        encodings = tuple(
            options.encoding_candidates
            or getattr(config, "CSV_ENCODING_CANDIDATES", _DEFAULT_ENCODINGS)
            or _DEFAULT_ENCODINGS
        )
        last_error: Optional[Exception] = None
        for encoding in encodings:
            try:
                return data.decode(encoding)
            except UnicodeDecodeError as ex:
                last_error = ex
        raise ValueError(f"无法识别 CSV 编码: {path}") from last_error

    @staticmethod
    def _detect_delimiter(text: str, options: CsvParseOptions) -> str:
        """优先用显式配置；否则用 csv.Sniffer 嗅探，失败回落逗号。"""
        configured = (
            options.delimiter
            or str(getattr(config, "CSV_DELIMITER", "") or "").strip()
        )
        if configured:
            return configured

        sample = text[:_SNIFF_SAMPLE_CHARS]
        try:
            return csv.Sniffer().sniff(
                sample,
                delimiters=_CANDIDATE_DELIMITERS,
            ).delimiter
        except csv.Error:
            return ","

    @staticmethod
    def _read_rows(text: str, delimiter: str) -> List[List[str]]:
        """按 RFC4180 读取；跳过整行皆空的行。"""
        reader = csv.reader(text.splitlines(), delimiter=delimiter)
        return [
            row for row in reader
            if any(str(cell).strip() for cell in row)
        ]

    @staticmethod
    def _resolve_flag(
        explicit: Optional[bool],
        config_name: str,
        default: bool,
    ) -> bool:
        """显式入参优先，其次 config，最后默认值。"""
        if explicit is not None:
            return bool(explicit)
        return bool(getattr(config, config_name, default))