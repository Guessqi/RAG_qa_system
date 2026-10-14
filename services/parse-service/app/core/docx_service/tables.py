import html
from typing import List

from app.core.utils import config


class DocxTableBuilder:
    """DOCX 表格处理工具。"""
    """DOCX 表格处理：正文容器判定与 HTML 输出。"""

    def is_container_table(self, table) -> bool:
        """判断单列表格是否实际是页面/正文容器。"""
        try:
            columns = len(table.columns)
        except Exception:
            return False

        # 列数超过上限的一律按真表格处理
        if columns > config.DOCX_NATIVE_CONTAINER_TABLE_MAX_COLUMNS:
            return False

        seen_cells = set()
        paragraph_count = 0
        char_count = 0
        nested_table_count = 0

        for row in table.rows:
            for cell in row.cells:
                marker = id(getattr(cell, "_tc", cell))
                if marker in seen_cells:
                    continue
                seen_cells.add(marker)

                paragraph_count += len(cell.paragraphs)
                nested_table_count += len(cell.tables)
                char_count += sum(
                    len(DocxTableBuilder._plain(getattr(p, "text", "")))
                    for p in cell.paragraphs
                )

        # 满足任一条件即视为正文容器：含嵌套表格、段落足够多、文字足够多
        return (
            nested_table_count > 0
            or paragraph_count >= config.DOCX_NATIVE_CONTAINER_TABLE_MIN_PARAGRAPHS
            or char_count >= config.DOCX_NATIVE_CONTAINER_TABLE_MIN_CHARS
        )

    def to_html(self, table) -> str:
        """把 python-docx 表格转换为最小 HTML 表格。"""
        rows: List[str] = []    

        for row in table.rows:
            cells: List[str] = []
            seen_tc = set() 

            for cell in row.cells:
                tc = getattr(cell, "_tc", None) 

                # 同一个 w:tc 会被 row.cells 按网格列重复返回，只输出一次
                marker = id(tc)
                if marker in seen_tc:
                    continue
                seen_tc.add(marker) 

                text = DocxTableBuilder._normalize(getattr(cell, "text", ""))
                escaped = html.escape(text).replace("\n", "<br/>")  

                # 横向合并：w:gridSpan 决定 colspan
                span = int(getattr(tc, "grid_span", 1) or 1)
                if span > 1:
                    cells.append(f'<td colspan="{span}">{escaped}</td>')
                else:
                    cells.append(f"<td>{escaped}</td>") 

            rows.append("<tr>" + "".join(cells) + "</tr>")  

        return "<table>" + "".join(rows) + "</table>"

    @staticmethod
    def _plain(value: str) -> str:
        """去掉空白，用于字符数统计。"""
        return "".join((value or "").split())

    @staticmethod
    def _normalize(value: str) -> str:
        """单元格文本规范化。"""
        return (value or "").replace("\xa0", " ").strip()