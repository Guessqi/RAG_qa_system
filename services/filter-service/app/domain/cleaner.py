"""文本清洗与截断：``TextCleaner`` / ``TextTruncator`` 的去 llama_index 移植。

**原样移植**，唯一来源（只读参考，未修改）：
    ``D:\\Code\\reemoon-ai-develop\\reemoon-ai-sys\\app\\ai\\ingest\\text_cleaner.py``

移植说明（去 llama_index 的等价改写）：
    1. 源类继承 ``llama_index.core.schema.TransformComponent``（= pydantic BaseModel +
       ``__call__(nodes)`` 批处理协议），字段用 ``llama_index.core.bridge.pydantic.Field``
       声明。本服务的解释器没有 llama_index，因此改写为**纯 python 类 + 构造参数**，
       属性名与默认值完全保留（``max_text_length`` / ``fail_on_truncate`` /
       ``skip_content_types``）。
    2. ``__call__(nodes, **kwargs)`` 的"逐 node 批处理"改成"逐元素处理"：
       ``__call__(text, *, content_type="") -> str``。每个 node 的处理体逐行等价搬运
       （含 ``continue`` 分支的意义：跳过 = 原样返回）。
    3. 源类用 ``log``（app.log）打日志；这里换成 stdlib ``logging``，级别与文案不变。
    4. ``node.get_content()`` == ``node.text``（TextNode 语义），故直接对 text 操作；
       ``node.set_content(x)`` == 写回 ``text``，由调用方（service）完成赋值。
    5. 源文件 99/100 行是**重复的同一条正则**（``\\]\\(\\s+`` 执行两遍，幂等）。
       本移植只保留一次并注明，见 ``_clean_text`` 规则 4。
"""

from __future__ import annotations

import logging
import re
from typing import ClassVar, Iterable, Optional

logger = logging.getLogger("filter-service.cleaner")

__all__ = ["TextCleaner", "TextTruncator", "normalize_content_type"]


def normalize_content_type(value: object) -> str:
    """对齐源实现里 ``str(...).strip().lower()`` 的 content_type 归一化写法。"""
    if value is None:
        return ""
    return str(value).strip().lower()


class TextTruncator:
    """超长文本截断（移植 text_cleaner.py:10-58）。

    源实现用 ``metadata["content_type"] or metadata["parser_content_type"]``
    判断是否跳过；本服务的 ``Element.content_type`` 是强类型字段，由调用方
    显式传入 ``content_type``（service 里优先用 ``Element.content_type``，
    缺失时回落 metadata 的 ``parser_content_type``，与源顺序一致）。
    """

    MAX_TEXT_LENGTH: ClassVar[int] = 1200

    def __init__(
        self,
        *,
        max_text_length: Optional[int] = None,
        fail_on_truncate: bool = False,
        skip_content_types: Optional[Iterable[str]] = None,
    ) -> None:
        # 每个实例可覆盖的截断上限；None = 沿用 MAX_TEXT_LENGTH。
        self.max_text_length = max_text_length
        # True = 超限直接抛错，拒绝静默截断。
        self.fail_on_truncate = fail_on_truncate
        # 命中这些 content_type 的节点跳过截断（例如 table 交给专门的分片器）。
        self.skip_content_types = list(skip_content_types or [])

    @property
    def limit(self) -> int:
        """等价于源实现 ``__call__`` 开头的 limit 计算（text_cleaner.py:21-25）。"""
        return (
            int(self.max_text_length)
            if self.max_text_length is not None
            else self.MAX_TEXT_LENGTH
        )

    def _skip_types(self) -> set[str]:
        """等价于源实现 ``__call__`` 中 skip_types 的构造（text_cleaner.py:26-30）。"""
        return {
            str(item).strip().lower()
            for item in (self.skip_content_types or [])
            if str(item).strip()
        }

    def __call__(self, text: str, *, content_type: str = "") -> str:
        """对单个文本执行截断，返回（可能被截断的）文本。

        与源 ``__call__`` 的逐 node 循环体逐行等价：

        * 命中 ``skip_content_types`` → 原样返回（源：``continue``）；
        * ``len <= limit`` → 原样返回；
        * ``fail_on_truncate`` → 抛 ``ValueError``，文案与源一致；
        * 否则返回 ``text[:limit]``（源：``node.set_content(...)``）。
        """
        limit = self.limit
        skip_types = self._skip_types()

        content_type = normalize_content_type(content_type)
        if content_type in skip_types:
            return text

        original_text = text
        length = len(original_text)
        if length <= limit:
            return text

        if self.fail_on_truncate:
            raise ValueError(
                f"【TextTruncator】节点内容 {length} 字符超过上限 "
                f"{limit}，已拒绝静默截断"
            )

        logger.warning(
            f"【TextTruncator】文本长度 {length} 超过限制 "
            f"{limit}，进行截断"
        )
        return original_text[:limit]


class TextCleaner:
    """Markdown 文本清洗（移植 text_cleaner.py:61-135）。"""

    CODE_BLOCK_PATTERN: ClassVar = re.compile(r'(```[\s\S]*?```|`[^`]+`)')

    def __init__(self, *, skip_content_types: Optional[Iterable[str]] = None) -> None:
        # 源类没有该参数：源 ``__call__`` 只靠 ``_is_code_block`` 决定跳过。
        # 这里额外允许按 content_type 跳过，用于对齐入库侧
        # ``ingest_file.py:860-868``（pre-chunked code 只截断不清洗）的分支差异；
        # 类默认值为空，保持与源类同语义。
        self.skip_content_types = list(skip_content_types or [])

    def __call__(self, text: str, *, content_type: str = "") -> str:
        """对单个文本执行清洗，返回清洗后的文本（等价源 ``__call__`` 循环体）。

        源实现里 content_type 来自 node.metadata；本服务由调用方显式传入。
        """
        original_text = text

        # 检测是否为代码块
        if self._is_code_block(original_text):
            # 代码块不做清理处理，保留原始格式
            logger.info(f"【TextCleaner】跳过代码块，长度={len(original_text)}")
            return original_text

        content_type = normalize_content_type(content_type)
        if content_type in {
            str(item).strip().lower()
            for item in (self.skip_content_types or [])
            if str(item).strip()
        }:
            return original_text

        return self._clean_text(original_text)

    def _clean_text(self, text: str) -> str:
        """清理文本中的冗余内容（逐行移植 text_cleaner.py:79-125）。"""
        # 1. 清理多余的连续空行（保留最多2个空行）
        text = re.sub(r'\n{3,}', '\n\n', text)

        # 2. 清理行首行尾的多余空格
        lines = text.split('\n')
        cleaned_lines = []
        for line in lines:
            # 跳过纯空白行（保留一个换行符）
            if line.strip():
                cleaned_lines.append(line.rstrip())
            else:
                cleaned_lines.append('')
        text = '\n'.join(cleaned_lines)

        # 3. 清理行内多余空格
        text = re.sub(r'[ \u3000]+', ' ', text)

        # 4. 清理 Markdown 链接中的多余空格
        #    ⚠️ 源文件 text_cleaner.py:99-100 把这条正则**写了两遍**；第二遍
        #    对第一遍的输出是幂等的，因此这里只保留一次（行为完全一致）。
        text = re.sub(r'\]\(\s+', '](', text)

        # 5. 清理多余的 Markdown 强调标记（连续的特殊字符）
        text = re.sub(r'(\*{2,})([^*\n]+)(\*{2,})', r'**\2**', text)
        #    注意：这是**语义改写**，不是纯格式清理 —— 源实现把
        #    ``__x__`` 改成了 ``**x**``（下划线强调 → 星号强调），见报告说明。
        text = re.sub(r'_{2,}([^_\n]+)_{2,}', r'**\1**', text)

        # 6. 清理表格单元格多余的空格
        #     HTML 表格（<table>/<tr>/<td>）不走这段，避免误伤标签和含 | 的单元格。
        if '|' in text and '<table' not in text.lower():
            lines = text.split('\n')
            cleaned = []
            for line in lines:
                if '|' in line:
                    cells = line.split('|')
                    cleaned_cells = []
                    for cell in cells:
                        cleaned_cells.append(cell.strip())
                    cleaned.append(' | '.join(cleaned_cells))
                else:
                    cleaned.append(line)
            text = '\n'.join(cleaned)

        # 7. 最终清理首尾空白
        text = text.strip()

        return text

    def _is_code_block(self, text: str) -> bool:
        """检测文本是否为代码块（逐行移植 text_cleaner.py:127-135）。"""
        if not text:
            return False
        stripped = text.strip()
        # 检查 Markdown 代码块标记
        return (stripped.startswith('```') and stripped.endswith('```')) or \
               (stripped.startswith('```') and '```' in stripped[3:-3]) or \
               (len(stripped) < 500 and stripped.startswith('```'))
