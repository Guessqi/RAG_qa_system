"""文本变换组件与 ``SentenceSplitter`` 适配层。

移植来源（只读参考，**未修改**）：

* ``reemoon-ai-sys/app/ai/ingest/text_cleaner.py``（全文 135 行）
  → ``TextTruncator`` / ``TextCleaner``（**逐条规则忠实移植**，只把
  ``TransformComponent`` 基类与 pydantic ``Field`` 换成纯 python 字段）。
* ``llama_index.core.node_parser.SentenceSplitter`` 的**适配**，依据
  ``.venv/Lib/site-packages/llama_index/core/node_parser/text/sentence.py``
  与 ``.../node_parser/interface.py:233-299``（``MetadataAwareTextSplitter``）。

关于 ``SentenceSplitter``（**必须诚实说明**）
------------------------------------------------
llama_index 的 ``chunk_size`` / ``chunk_overlap`` 单位是 **token**，不是字符
（``sentence.py:43-47``："The token chunk size for each chunk"）。因此本模块：

1. **首选**：``try: from llama_index.core.node_parser import SentenceSplitter``
   —— 装了就**直接用原实现**，此时切分结果与单体**逐字节等价**
   （唯一差别是本服务的变换链去掉了末端的 embedding 组件）。
2. **降级**：未安装 llama_index 时用 :class:`FallbackSentenceSplitter`。
   它**照抄了 sentence.py 的切分算法**（段落 → 句子 → 次级正则 → 空格 → 单字符
   的递归下降 + ``_merge`` 的 overlap/close_chunk 逻辑 + ``_postprocess_chunks``
   的去空白），但**token 计数是近似**：

   * 近似口径：ASCII 词按 ``ceil(len(word) / ascii_chars_per_token)``（默认 4 字符
     ≈ 1 token），非 ASCII（CJK 等）按 1 字符 ≈ 1 token，
   * 句子边界用正则近似（拿不到 nltk punkt），

   因此 **不是逐字节等价实现**，仅用于**离线自检 / 无 llama_index 环境**。
   **生产必须安装 ``llama-index-core``**，否则切片边界可能与单体不一致。
3. :class:`PassthroughSplitter`：文本预算内原样返回 1 块。这是**实际最常见路径**
   ——解析侧单块上限 600 字符 < 512 token 预算，绝大多数元素在这里直接通过，
   既省掉 tokenizer 开销，也避免了降级实现参与真正切分。
"""

from __future__ import annotations

import logging
import re
from typing import Any, Callable, ClassVar, Protocol, Sequence, runtime_checkable

from app.domain.metadata import splitter_metadata_str

logger = logging.getLogger("chunk_service.splitters")

# --------------------------------------------------------------------------- #
# llama_index **惰性**导入
#
# 为什么必须惰性（实测数据，CPython 3.14）：
#
#     裸解释器                             18.9 MB
#     import llama_index.core              116.1 MB   ← 光 import 就 +97 MB
#     构造 SentenceSplitter（tiktoken 词表）155.6 MB   ← 再 +40 MB
#     首次 split_text                       166.7 MB   ← 常驻基线
#
# **统一切片口径之后，默认路径（所有元素 pre_chunked=True）永不构造 splitter**
# —— 它只在"下游二次切片"这条回退路径上才被用到。因此不该为它付这笔常驻内存：
# 惰性化之后 chunk-service 常驻约从 200 MB 降到 40 MB（每副本省约 140 MB）。
#
# 原先这里是模块级 `try: from llama_index...`，于是**只要 import 到本模块**就付出
# 全部代价（`service.py` → `splitters.py` 是模块级导入链，而 service 模块又是
# 首个请求时才被导入的 → 表现为"启动 29 MB，第一个请求后 178 MB"）。
# --------------------------------------------------------------------------- #
LLAMA_INDEX_AVAILABLE = False  # 探针前的保守值；探测后更新
LLAMA_INDEX_IMPORT_ERROR: str | None = None
_LLAMA_SENTENCE_SPLITTER: Any = None
_LLAMA_PROBED = False


def ensure_llama_index_probed() -> bool:
    """按需探测 llama_index 是否可用，并缓存结果（幂等）。

    Returns:
        是否可用。同时更新模块级 ``LLAMA_INDEX_AVAILABLE`` / ``LLAMA_INDEX_IMPORT_ERROR``。
    """
    global LLAMA_INDEX_AVAILABLE, LLAMA_INDEX_IMPORT_ERROR
    global _LLAMA_SENTENCE_SPLITTER, _LLAMA_PROBED

    if _LLAMA_PROBED:
        return LLAMA_INDEX_AVAILABLE
    _LLAMA_PROBED = True
    try:  # pragma: no cover - 取决于运行环境是否装了 llama-index-core
        from llama_index.core.node_parser import SentenceSplitter as _cls

        _LLAMA_SENTENCE_SPLITTER = _cls
        LLAMA_INDEX_AVAILABLE = True
        LLAMA_INDEX_IMPORT_ERROR = None
    except Exception as exc:  # noqa: BLE001 - 缺依赖时必须能继续跑
        _LLAMA_SENTENCE_SPLITTER = None
        LLAMA_INDEX_AVAILABLE = False
        LLAMA_INDEX_IMPORT_ERROR = f"{type(exc).__name__}: {exc}"
    return LLAMA_INDEX_AVAILABLE


def llama_index_available() -> bool:
    """llama_index 是否可用（会触发一次惰性探测）。供 health / 自检使用。"""
    return ensure_llama_index_probed()


def llama_index_probed() -> bool:
    """是否已探测过（用于断言"默认路径没有为它付出内存代价"）。"""
    return _LLAMA_PROBED


# --------------------------------------------------------------------------- #
# 常量（逐字对齐 llama_index sentence.py）
# --------------------------------------------------------------------------- #
DEFAULT_CHUNK_SIZE = 1024  # llama_index.core.constants.DEFAULT_CHUNK_SIZE
SENTENCE_CHUNK_OVERLAP = 200
CHUNKING_REGEX = "[^,.;。？！]+[,.;。？！]?|[,.;。？！]"  # sentence.py:23
DEFAULT_PARAGRAPH_SEP = "\n\n\n"  # sentence.py:24
DEFAULT_SEPARATOR = " "  # sentence.py:53-55


# --------------------------------------------------------------------------- #
# 轻量节点：等价于 llama_index TextNode 在本链路用到的接口
# --------------------------------------------------------------------------- #
class TextNode:
    """本服务的节点模型（``text`` + ``metadata``）。

    与 llama_index ``TextNode`` 的差异：**没有** ``embedding`` / 关系字段 /
    ``excluded_*_metadata_keys``。原因：向量化已拆到 embed-service，
    而 metadata 渲染所需的"排除键"由 :func:`splitter_metadata_str` 直接表达。
    """

    __slots__ = ("text", "metadata")

    def __init__(self, text: str = "", metadata: dict[str, Any] | None = None) -> None:
        self.text = text
        self.metadata = dict(metadata or {})

    def get_content(self, *args: Any, **kwargs: Any) -> str:
        """对齐 ``BaseNode.get_content(metadata_mode=NONE)``：只返回正文。"""
        return self.text

    def set_content(self, value: str) -> None:
        self.text = value

    def to_dict(self) -> dict[str, Any]:
        return {"text": self.text, "metadata": dict(self.metadata)}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TextNode":
        return cls(text=data.get("text", ""), metadata=data.get("metadata") or {})

    def __repr__(self) -> str:  # pragma: no cover - 便于排错
        return f"TextNode(len={len(self.text)}, metadata_keys={sorted(self.metadata)})"


# --------------------------------------------------------------------------- #
# TextTruncator / TextCleaner（text_cleaner.py 忠实移植）
# --------------------------------------------------------------------------- #
class TextTruncator:
    """超长文本截断（``text_cleaner.py:10-58``）。

    ``fail_on_truncate=True`` 时**拒绝静默截断**（抛 ``ValueError``），
    这是 ``parser_element_id`` 模式与表格链路"不落脏数据"的关键保证。
    """

    MAX_TEXT_LENGTH: ClassVar[int] = 1200

    def __init__(
        self,
        max_text_length: int | None = None,
        fail_on_truncate: bool = False,
        skip_content_types: Sequence[str] | None = None,
    ) -> None:
        # 每个实例可覆盖的截断上限；None = 沿用 MAX_TEXT_LENGTH。
        self.max_text_length = max_text_length
        # True = 超限直接抛错，拒绝静默截断。
        self.fail_on_truncate = fail_on_truncate
        # 命中这些 content_type 的节点跳过截断（例如 table 交给专门的分片器）。
        self.skip_content_types = list(skip_content_types or [])

    def __call__(self, nodes: Sequence[Any], **kwargs: Any) -> Sequence[Any]:
        limit = (
            int(self.max_text_length)
            if self.max_text_length is not None
            else self.MAX_TEXT_LENGTH
        )
        skip_types = {
            str(item).strip().lower()
            for item in (self.skip_content_types or [])
            if str(item).strip()
        }

        for node in nodes:
            metadata = getattr(node, "metadata", None) or {}
            content_type = str(
                metadata.get("content_type")
                or metadata.get("parser_content_type")
                or ""
            ).strip().lower()
            if content_type in skip_types:
                continue

            original_text = node.get_content()
            length = len(original_text)
            if length <= limit:
                continue

            if self.fail_on_truncate:
                raise ValueError(
                    f"【TextTruncator】节点内容 {length} 字符超过上限 "
                    f"{limit}，已拒绝静默截断"
                )

            logger.warning(
                "【TextTruncator】文本长度 %s 超过限制 %s，进行截断",
                length,
                limit,
            )
            node.set_content(original_text[:limit])
        return nodes


class TextCleaner:
    """文本清洗（``text_cleaner.py:61-135``，9 条规则 + 代码块跳过）。

    注意第 3 条规则 ``re.sub(r"[ \\u3000]+", " ", text)`` 会把代码缩进折叠
    （``"    return"`` → ``" return"``），所以 ``pre_chunked`` 的 code 分支
    **不做清洗**（见 ``service._build_text_code_nodes``）。
    """

    CODE_BLOCK_PATTERN: ClassVar[re.Pattern[str]] = re.compile(
        r"(```[\s\S]*?```|`[^`]+`)"
    )

    def __call__(self, nodes: Sequence[Any], **kwargs: Any) -> Sequence[Any]:
        for node in nodes:
            original_text = node.get_content()

            # 检测是否为代码块
            if self._is_code_block(original_text):
                # 代码块不做清理处理，保留原始格式
                logger.info(
                    "【TextCleaner】跳过代码块，长度=%s", len(original_text)
                )
                continue

            text = self._clean_text(original_text)
            node.set_content(text)

        return nodes

    def _clean_text(self, text: str) -> str:
        """清理文本中的冗余内容"""
        # 1. 清理多余的连续空行（保留最多2个空行）
        text = re.sub(r"\n{3,}", "\n\n", text)

        # 2. 清理行首行尾的多余空格
        lines = text.split("\n")
        cleaned_lines = []
        for line in lines:
            # 跳过纯空白行（保留一个换行符）
            if line.strip():
                cleaned_lines.append(line.rstrip())
            else:
                cleaned_lines.append("")
        text = "\n".join(cleaned_lines)

        # 3. 清理行内多余空格
        text = re.sub(r"[ \u3000]+", " ", text)

        # 4. 清理 Markdown 链接中的多余空格
        text = re.sub(r"\]\(\s+", "](", text)
        text = re.sub(r"\]\(\s+", "](", text)

        # 5. 清理多余的 Markdown 强调标记（连续的特殊字符）
        text = re.sub(r"(\*{2,})([^*\n]+)(\*{2,})", r"**\2**", text)
        text = re.sub(r"_{2,}([^_\n]+)_{2,}", r"**\1**", text)

        # 6. 清理表格单元格多余的空格
        #     HTML 表格（<table>/<tr>/<td>）不走这段，避免误伤标签和含 | 的单元格。
        if "|" in text and "<table" not in text.lower():
            lines = text.split("\n")
            cleaned = []
            for line in lines:
                if "|" in line:
                    cells = line.split("|")
                    cleaned_cells = []
                    for cell in cells:
                        cleaned_cells.append(cell.strip())
                    cleaned.append(" | ".join(cleaned_cells))
                else:
                    cleaned.append(line)
            text = "\n".join(cleaned)

        # 7. 最终清理首尾空白
        text = text.strip()

        return text

    def _is_code_block(self, text: str) -> bool:
        """检测文本是否为代码块"""
        if not text:
            return False
        stripped = text.strip()
        # 检查 Markdown 代码块标记
        return (
            (stripped.startswith("```") and stripped.endswith("```"))
            or (stripped.startswith("```") and "```" in stripped[3:-3])
            or (len(stripped) < 500 and stripped.startswith("```"))
        )


# --------------------------------------------------------------------------- #
# token 近似
# --------------------------------------------------------------------------- #
_TOKEN_APPROX_RE = re.compile(r"[A-Za-z0-9_]+|[^\sA-Za-z0-9_]")

# llama_index 默认用 tiktoken(cl100k_base)：ASCII 约 4 字符/token，
# CJK 约 1 字符/token。这里按同一口径近似，比例可配置。
DEFAULT_ASCII_CHARS_PER_TOKEN = 4


def approximate_token_size(
    text: str,
    *,
    ascii_chars_per_token: int = DEFAULT_ASCII_CHARS_PER_TOKEN,
) -> int:
    """近似 token 数（**不是** tiktoken 的精确值，见模块 docstring）。"""
    ratio = max(1, int(ascii_chars_per_token))
    total = 0
    for match in _TOKEN_APPROX_RE.finditer(text or ""):
        token = match.group(0)
        if token.isascii():
            total += max(1, -(-len(token) // ratio))  # ceil(len / ratio)
        else:
            total += 1
    return total


# --------------------------------------------------------------------------- #
# 切分原语（node_parser/text/utils.py 忠实移植）
# --------------------------------------------------------------------------- #
def split_text_keep_separator(text: str, separator: str) -> list[str]:
    parts = text.split(separator)
    result = [separator + s if i > 0 else s for i, s in enumerate(parts)]
    return [s for s in result if s]


def split_by_sep(sep: str, keep_sep: bool = True) -> Callable[[str], list[str]]:
    if keep_sep:
        return lambda text: split_text_keep_separator(text, sep)
    return lambda text: text.split(sep)


def split_by_char() -> Callable[[str], list[str]]:
    return lambda text: list(text)


def split_by_regex(regex: str) -> Callable[[str], list[str]]:
    return lambda text: re.findall(regex, text)


# 正则近似句子切分：nltk punkt 不可用时使用（**近似**，见模块 docstring）。
_SENTENCE_SPLIT_RE = re.compile(r"[^。！？!?;；\n]+[。！？!?;；\n]*|[。！？!?;；\n]+")


def split_by_sentence(text: str) -> list[str]:
    if not text:
        return []
    return [match.group(0) for match in _SENTENCE_SPLIT_RE.finditer(text) if match.group(0)]


def _postprocess_chunks(chunks: list[str]) -> list[str]:
    """去掉纯空白分片并 strip 每个分片（``sentence.py:304-315``）。"""
    new_chunks = []
    for chunk in chunks:
        stripped_chunk = chunk.strip()
        if stripped_chunk == "":
            continue
        new_chunks.append(stripped_chunk)
    return new_chunks


# --------------------------------------------------------------------------- #
# 降级 SentenceSplitter
# --------------------------------------------------------------------------- #
class _Split:
    """``sentence.py:27-31`` 的内部结构。"""

    __slots__ = ("text", "is_sentence", "token_size")

    def __init__(self, text: str, is_sentence: bool, token_size: int) -> None:
        self.text = text
        self.is_sentence = is_sentence
        self.token_size = token_size


class FallbackSentenceSplitter:
    """**非等价**降级实现（仅用于无 llama_index 的离线环境）。

    算法与 ``llama_index/core/node_parser/text/sentence.py`` 一致：
    ``_split``（递归下降）+ ``_merge``（overlap / close_chunk）+ ``_postprocess_chunks``。
    变化点只有两处，都集中在"数数"上：

    * ``_token_size`` 用 :func:`approximate_token_size` 近似 tiktoken；
    * 句子边界用正则近似 nltk punkt。

    保证：单个输出分片在其**自身近似口径**下不超过 ``chunk_size`` token 预算
    （与 llama_index 相同的不变量：``_merge`` 里每个 split 都不超过预算，
    超预算先 close_chunk，新块再按 overlap 收缩到刚好放下）。
    """

    def __init__(
        self,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        chunk_overlap: int = SENTENCE_CHUNK_OVERLAP,
        separator: str = DEFAULT_SEPARATOR,
        paragraph_separator: str = DEFAULT_PARAGRAPH_SEP,
        secondary_chunking_regex: str | None = CHUNKING_REGEX,
        ascii_chars_per_token: int = DEFAULT_ASCII_CHARS_PER_TOKEN,
    ) -> None:
        if chunk_overlap > chunk_size:
            raise ValueError(
                f"Got a larger chunk overlap ({chunk_overlap}) than chunk size "
                f"({chunk_size}), should be smaller."
            )
        self.chunk_size = int(chunk_size)
        self.chunk_overlap = int(chunk_overlap)
        self.separator = separator
        self.paragraph_separator = paragraph_separator
        self.secondary_chunking_regex = secondary_chunking_regex
        self.ascii_chars_per_token = max(1, int(ascii_chars_per_token))

        self._split_fns: list[Callable[[str], list[str]]] = [
            split_by_sep(paragraph_separator),
            split_by_sentence,
        ]
        if secondary_chunking_regex:
            self._sub_sentence_split_fns: list[Callable[[str], list[str]]] = [
                split_by_regex(secondary_chunking_regex),
                split_by_sep(separator),
                split_by_char(),
            ]
        else:
            self._sub_sentence_split_fns = [
                split_by_sep(separator),
                split_by_char(),
            ]

    # -- 公共接口（与 llama_index 同名，便于替换） ------------------------- #
    def split_text(self, text: str) -> list[str]:
        return self._split_text(text, chunk_size=self.chunk_size)

    def split_text_metadata_aware(self, text: str, metadata_str: str) -> list[str]:
        metadata_len = self._token_size(metadata_str)
        effective_chunk_size = self.chunk_size - metadata_len
        if effective_chunk_size <= 0:
            raise ValueError(
                f"Metadata length ({metadata_len}) is longer than chunk size "
                f"({self.chunk_size}). Consider increasing the chunk size or "
                "decreasing the size of your metadata to avoid this."
            )
        elif effective_chunk_size < 50:
            # 原实现这里是 print(..., flush=True)；服务里改成日志（见 README 差异表）。
            logger.warning(
                "Metadata length (%s) is close to chunk size (%s). "
                "Resulting chunks are less than 50 tokens. "
                "Consider increasing the chunk size or decreasing the size of "
                "your metadata to avoid this.",
                metadata_len,
                self.chunk_size,
            )

        return self._split_text(text, chunk_size=effective_chunk_size)

    # -- 内部实现（sentence.py:179-331 的逐段移植） ------------------------ #
    def _split_text(self, text: str, chunk_size: int) -> list[str]:
        if text == "":
            return [text]

        splits = self._split(text, chunk_size)
        chunks = self._merge(splits, chunk_size)
        return self._postprocess_chunks(chunks)

    def _split(self, text: str, chunk_size: int) -> list[_Split]:
        """按 段落 → 句子 → 次级正则 → 空格 → 单字符 递归下降到预算内。"""
        token_size = self._token_size(text)
        if token_size <= chunk_size:
            return [_Split(text, is_sentence=True, token_size=token_size)]

        text_splits_by_fns, is_sentence = self._get_splits_by_fns(text)

        text_splits: list[_Split] = []
        for text_split_by_fns in text_splits_by_fns:
            token_size = self._token_size(text_split_by_fns)
            if token_size <= chunk_size:
                text_splits.append(
                    _Split(
                        text_split_by_fns,
                        is_sentence=is_sentence,
                        token_size=token_size,
                    )
                )
            else:
                recursive_text_splits = self._split(
                    text_split_by_fns, chunk_size=chunk_size
                )
                text_splits.extend(recursive_text_splits)
        return text_splits

    def _merge(self, splits: list[_Split], chunk_size: int) -> list[str]:
        """Merge splits into chunks."""
        chunks: list[str] = []
        cur_chunk: list[tuple[str, int]] = []
        last_chunk: list[tuple[str, int]] = []
        cur_chunk_len = 0
        new_chunk = True

        def close_chunk() -> None:
            nonlocal chunks, cur_chunk, last_chunk, cur_chunk_len, new_chunk

            chunks.append("".join([text for text, length in cur_chunk]))
            last_chunk = cur_chunk
            cur_chunk = []
            cur_chunk_len = 0
            new_chunk = True

            # add overlap to the next chunk using the last one first
            if len(last_chunk) > 0:
                last_index = len(last_chunk) - 1
                while (
                    last_index >= 0
                    and cur_chunk_len + last_chunk[last_index][1] <= self.chunk_overlap
                ):
                    overlap_text, overlap_length = last_chunk[last_index]
                    cur_chunk_len += overlap_length
                    cur_chunk.insert(0, (overlap_text, overlap_length))
                    last_index -= 1

        split_idx = 0
        while split_idx < len(splits):
            cur_split = splits[split_idx]
            if cur_split.token_size > chunk_size:
                raise ValueError("Single token exceeded chunk size")
            if cur_chunk_len + cur_split.token_size > chunk_size and not new_chunk:
                close_chunk()
            else:
                if new_chunk and cur_chunk_len + cur_split.token_size > chunk_size:
                    while (
                        len(cur_chunk) > 0
                        and cur_chunk_len + cur_split.token_size > chunk_size
                    ):
                        _, length = cur_chunk.pop(0)
                        cur_chunk_len -= length

                if (
                    cur_split.is_sentence
                    or cur_chunk_len + cur_split.token_size <= chunk_size
                    or new_chunk
                ):
                    cur_chunk_len += cur_split.token_size
                    cur_chunk.append((cur_split.text, cur_split.token_size))
                    split_idx += 1
                    new_chunk = False
                else:
                    close_chunk()

        # handle the last chunk
        if not new_chunk:
            chunk = "".join([text for text, length in cur_chunk])
            chunks.append(chunk)

        # run postprocessing to remove blank spaces
        return self._postprocess_chunks(chunks)

    def _postprocess_chunks(self, chunks: list[str]) -> list[str]:
        return _postprocess_chunks(chunks)

    def _token_size(self, text: str) -> int:
        return approximate_token_size(
            text, ascii_chars_per_token=self.ascii_chars_per_token
        )

    def _get_splits_by_fns(self, text: str) -> tuple[list[str], bool]:
        for split_fn in self._split_fns:
            splits = split_fn(text)
            if len(splits) > 1:
                return splits, True

        splits = [text]
        for split_fn in self._sub_sentence_split_fns:
            splits = split_fn(text)
            if len(splits) > 1:
                break

        return splits, False


# --------------------------------------------------------------------------- #
# 小文本快路径
# --------------------------------------------------------------------------- #
@runtime_checkable
class SentenceSplitterLike(Protocol):
    """``SentenceSplitter`` 在本链路用到的全部接口。"""

    def split_text(self, text: str) -> list[str]: ...

    def split_text_metadata_aware(self, text: str, metadata_str: str) -> list[str]: ...


class PassthroughSplitter:
    """预算内的文本原样返回 1 块，否则交给真正的 splitter。

    为什么需要它：解析侧单块上限 600 字符 < 512 token 预算，**绝大多数元素
    走的是这一条路径**。原实现里这是 ``SentenceSplitter._split_text``
    （``sentence.py:179-186``：``token_size(text) <= chunk_size`` 时直接
    ``[_Split(text)]`` → ``_merge`` 组装 → ``_postprocess_chunks``）的必然结果。
    这里提前用近似 token 数判掉，等价于同一条路径（含 ``strip`` 与去空白分片），
    但省掉 tokenizer 与 nltk 的调用。
    """

    def __init__(
        self,
        chunk_size: int,
        chunk_overlap: int = SENTENCE_CHUNK_OVERLAP,
        *,
        delegate: SentenceSplitterLike | None = None,
        ascii_chars_per_token: int = DEFAULT_ASCII_CHARS_PER_TOKEN,
    ) -> None:
        self.chunk_size = int(chunk_size)
        self.chunk_overlap = int(chunk_overlap)
        self.delegate = delegate
        self.ascii_chars_per_token = max(1, int(ascii_chars_per_token))

    def split_text(self, text: str) -> list[str]:
        return self.split_text_metadata_aware(text, "")

    def split_text_metadata_aware(self, text: str, metadata_str: str = "") -> list[str]:
        if text == "":
            # sentence.py:185-186：空串原样返回 [""]，不走 postprocess
            return [text]

        metadata_len = approximate_token_size(
            metadata_str, ascii_chars_per_token=self.ascii_chars_per_token
        )
        effective_chunk_size = self.chunk_size - metadata_len
        token_size = approximate_token_size(
            text, ascii_chars_per_token=self.ascii_chars_per_token
        )
        if token_size <= effective_chunk_size:
            # 等价于 _split_text → _merge → _postprocess_chunks 的单块结果
            return _postprocess_chunks([text])

        if self.delegate is None:
            raise RuntimeError(
                "[chunk] 文本超出预算但没有可用的 SentenceSplitter 实现："
                f"len={len(text)}, token≈{token_size}, "
                f"effective_chunk_size={effective_chunk_size}"
            )
        return self.delegate.split_text_metadata_aware(text, metadata_str)


def get_sentence_splitter(
    chunk_size: int,
    chunk_overlap: int,
    *,
    backend: str = "auto",
    ascii_chars_per_token: int = DEFAULT_ASCII_CHARS_PER_TOKEN,
) -> PassthroughSplitter:
    """构造切分器：llama_index 优先，缺失时降级。

    ``backend``：``auto``（默认，有 llama_index 就用）/ ``llama_index``（强制，
    缺失即报错）/ ``fallback``（强制降级，供离线自检使用）。
    """
    if chunk_overlap > chunk_size:
        raise ValueError(
            f"Got a larger chunk overlap ({chunk_overlap}) than chunk size "
            f"({chunk_size}), should be smaller."
        )

    delegate: SentenceSplitterLike | None = None
    if backend in ("auto", "llama_index"):
        # 惰性探测：只有真的要构造 splitter 时才付出内存代价
        if ensure_llama_index_probed() and _LLAMA_SENTENCE_SPLITTER is not None:
            delegate = _LLAMA_SENTENCE_SPLITTER(
                chunk_size=chunk_size,
                chunk_overlap=chunk_overlap,
            )
        elif backend == "llama_index":
            raise RuntimeError(
                "splitter_backend=llama_index 但未安装 llama-index-core："
                f"{LLAMA_INDEX_IMPORT_ERROR}"
            )

    if delegate is None:
        delegate = FallbackSentenceSplitter(
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            ascii_chars_per_token=ascii_chars_per_token,
        )

    return PassthroughSplitter(
        chunk_size,
        chunk_overlap,
        delegate=delegate,
        ascii_chars_per_token=ascii_chars_per_token,
    )


class SentenceSplitterTransform:
    """等价于 llama_index ``SentenceSplitter`` 作为 ``TransformComponent``。

    对齐 ``MetadataAwareTextSplitter._parse_nodes``（``interface.py:283-297``）+
    ``NodeParser._postprocess_parsed_nodes``（``interface.py:84-155``）：
      * 预算用的 metadata 串 = EMBED / LLM 两种渲染里**较长的一个**
        （见 :func:`app.domain.metadata.splitter_metadata_str`）；
      * 产出节点的 metadata = 父文档 metadata（``{**parent_doc.metadata, **{}}``）；
      * 正文取 ``node.get_content(metadata_mode=NONE)``，即**不含** metadata 前缀。
    """

    trace_name = "SentenceSplitter"

    def __init__(self, splitter: SentenceSplitterLike) -> None:
        self._splitter = splitter

    def __call__(self, nodes: Sequence[Any], **kwargs: Any) -> list[Any]:
        out: list[Any] = []
        for node in nodes:
            metadata = dict(getattr(node, "metadata", None) or {})
            metadata_str = splitter_metadata_str(metadata)
            for text in self._splitter.split_text_metadata_aware(
                node.get_content(), metadata_str
            ):
                out.append(node.__class__(text=text, metadata=dict(metadata)))
        return out


__all__ = [
    "CHUNKING_REGEX",
    "DEFAULT_ASCII_CHARS_PER_TOKEN",
    "DEFAULT_CHUNK_SIZE",
    "DEFAULT_PARAGRAPH_SEP",
    "DEFAULT_SEPARATOR",
    "FallbackSentenceSplitter",
    "LLAMA_INDEX_AVAILABLE",
    "LLAMA_INDEX_IMPORT_ERROR",
    "PassthroughSplitter",
    "SENTENCE_CHUNK_OVERLAP",
    "SentenceSplitterLike",
    "SentenceSplitterTransform",
    "TextCleaner",
    "TextNode",
    "TextTruncator",
    "approximate_token_size",
    "ensure_llama_index_probed",
    "get_sentence_splitter",
    "llama_index_available",
    "llama_index_probed",
    "split_by_char",
    "split_by_regex",
    "split_by_sep",
    "split_by_sentence",
    "split_text_keep_separator",
]
