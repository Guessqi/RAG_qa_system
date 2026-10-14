"""DOCX 章节路径跟踪。"""

from typing import Any, Dict, List


class DocxSectionTracker:
    """维护当前章节栈，为正文和图片提供同一份 section_path。"""

    def __init__(self) -> None:
        self._stack: List[tuple[int, str]] = []

    def update_from_text_unit(self, unit: Dict[str, Any]) -> None:
        """根据标题单元更新章节栈。"""
        if unit.get("role") != "title":
            return

        level = int(
            unit.get("heading_level")
            or unit.get("depth")
            or len(self._stack) + 1
        )
        while self._stack and self._stack[-1][0] >= level:
            self._stack.pop()

        title = str(unit.get("text") or "").strip()
        if title:
            self._stack.append((level, title))

    def current_path(self) -> List[str]:
        """返回当前章节路径。"""
        return [text for _, text in self._stack if text]

    def current_title(self) -> str:
        """返回最末级章节标题。"""
        path = self.current_path()
        return path[-1] if path else ""
