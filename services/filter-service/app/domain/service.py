"""过滤阶段的编排入口：``run_filter()``。

**原样移植**的编排语义，来源（只读参考，未修改）：
    ``D:\\Code\\reemoon-ai-develop\\reemoon-ai-sys\\app\\ai\\ingest\\ingest_file.py``

与源实现的分步对应：

========================================================  ==========================================
本函数步骤                                                 源实现
========================================================  ==========================================
``str(element.text).strip()`` 后为空则丢弃                  ``_normalize_elements`` (690-719)
table 元素三条硬校验                                        ``_build_table_nodes`` (921-968)
按 content_type 决定是否 TextCleaner                        ``_build_text_code_nodes`` (843-894)
                                                            / 1133-1208 的 transformations 分支
TextTruncator（上限 / fail_on_truncate / skip）              text_cleaner.py:20-58
    ⚠️ **默认不执行**（opt-in）：截断的权威实现是 chunk-service，
    它才知道 per-collection 的 fail_on_truncate 差异；filter 提前静默截断会
    掩盖 chunk 阶段的硬失败。详见 ``FilterSettings`` docstring。
embedding 前缀写入 metadata[EMBEDDING_METADATA_KEY]         ingest_file.py:1400-1402
元素顺序与 element_id 不变，只允许删除                        ``_renumber_items`` 契约（elements.py:43-49）
========================================================  ==========================================

**顺序不变式**：本函数只做"原地顺序遍历 + 过滤（删除）+ 单元素原地改写"，
不重排、不新建元素、不改 ``element_id``/``parent_id``/``content_type``，
因此下游 ``chunk_index``（来自 ``element_id``）与解析侧保持一致。
"""

from __future__ import annotations

import logging
from typing import Any

from ingest_contracts import Element, FilterRequest, FilterResult, FilterStats, Warning_

from .cleaner import TextCleaner, TextTruncator, normalize_content_type
from .constants import EMBEDDING_METADATA_KEY
from .metadata import build_embedding_metadata
from .validation import (
    TableValidationIssue,
    validate_one_to_one,
    validate_table_element,
)

logger = logging.getLogger("filter-service.service")

__all__ = ["run_filter"]

# 源实现用 ``metadata["content_type"]`` / ``metadata["parser_content_type"]`` 判定
# 跳过的类型（text_cleaner.py:32-38）；共享契约里 content_type 是 Element 的顶层
# 强类型字段，故优先用它，缺失时才回落 metadata（顺序与源一致）。
_CONTENT_TYPE_FALLBACK_KEYS = ("content_type", "parser_content_type")


def _resolve_content_type(element: Element) -> str:
    """归一化 content_type：``Element.content_type`` → ``metadata[parser_content_type]``。"""
    content_type = normalize_content_type(element.content_type)
    if content_type:
        return content_type
    metadata = element.metadata if isinstance(element.metadata, dict) else {}
    for key in _CONTENT_TYPE_FALLBACK_KEYS:
        content_type = normalize_content_type(metadata.get(key))
        if content_type:
            return content_type
    return ""


def _build_embedding_prefix(element: Element, element_type: str) -> str:
    """构造 dense embedding 前缀。

    源实现（ingest_file.py:1390-1402）先组 ``doc_metadata = {**elem.metadata,
    file_name, document_id, element_type, kb_code, level, disabled, is_deleted}``
    再调 ``_build_embedding_metadata``。这 7 个补充键里**只有 ``element_type``
    落在 EMBED_METADATA_WHITELIST 内**，其余 6 个对输出字符串没有任何影响，
    因此这里只补 ``element_type``，避免把入库侧字段塞进元素 metadata。
    """
    metadata: dict[str, Any] = (
        dict(element.metadata) if isinstance(element.metadata, dict) else {}
    )
    metadata["element_type"] = element_type
    return build_embedding_metadata(metadata)


def _truncation_warning(
    element: Element,
    original_length: int,
    limit: int,
) -> Warning_:
    return Warning_(
        stage="filter",
        message=(
            f"【TextTruncator】element_id={element.element_id} 文本长度 "
            f"{original_length} 超过限制 {limit}，已截断"
        ),
        detail={
            "element_id": element.element_id,
            "content_type": element.content_type,
            "original_length": original_length,
            "limit": limit,
        },
    )


def run_filter(
    request: FilterRequest,
    *,
    # 类型名用字符串注解（本模块 `from __future__ import annotations`），
    # 真正的 FilterSettings 在函数内局部导入，见下方。
    settings: "FilterSettings | None" = None,
) -> FilterResult:
    """执行过滤：清洗 / 截断 / 表格硬校验 / 元数据补全。

    :param request: 共享契约的 ``FilterRequest``（元素顺序即解析侧顺序）
    :param settings: 缺省用环境变量配置（``app.settings.get_settings()``）。
        默认 ``text_max_length=None`` = **不截断**（截断权威在 chunk-service）
    :returns: ``FilterResult``（``elements`` 顺序与 ``element_id`` 与输入一致）
    :raises ValueError: ``fail_on_truncate`` 命中（拒绝静默截断；默认配置下不会触发）
    :raises RuntimeError: ``strict_table_batch`` 命中（一进一出不成立）
    """
    if settings is None:
        # 局部导入：避免 domain → app 的模块级依赖在只读/精简环境下被提前触发
        from ..settings import get_settings

        settings = get_settings()

    stats = FilterStats(input_elements=len(request.elements))
    warnings: list[Warning_] = []
    elements: list[Element] = []

    cleaner = TextCleaner(skip_content_types=settings.skip_clean_content_types)

    # --- 截断（默认关闭！）---
    # 截断的**权威实现是 chunk-service**：只有它知道 per-collection 的
    # fail_on_truncate 差异（单体语义：text/code 静默截断；image / table 旧链路 /
    # parser_element_id 模式超限直接拒绝）。filter 阶段若提前静默截断，会让
    # chunk-service 的 fail_on_truncate=True 永远不触发，把"本该整篇失败"的脏数据
    # 变成"截断后照常入库"。因此：
    #   * truncation_enabled（显式配了 >0 的上限）→ 保留静默截断能力；
    #   * 未开启截断但配了 fail_on_truncate → **只拒绝、不截断**，
    #     阈值回落到 TextTruncator.MAX_TEXT_LENGTH（1200），保持原"超限抛错"语义；
    #   * 两者都没配 → 完全不调用 TextTruncator，stats.truncated 恒为 0。
    silent_truncator = None
    if settings.truncation_enabled:
        silent_truncator = TextTruncator(
            max_text_length=settings.max_text_length,
            fail_on_truncate=False,
            skip_content_types=settings.skip_truncate_content_types,
        )

    fail_types = {
        str(item).strip().lower()
        for item in (settings.fail_on_truncate_content_types or ())
        if str(item).strip()
    }
    strict_truncator = None
    if settings.truncation_rejection_enabled:
        strict_truncator = TextTruncator(
            # 无显式上限时传 None → 采用类默认 MAX_TEXT_LENGTH = 1200
            max_text_length=(
                settings.max_text_length if settings.truncation_enabled else None
            ),
            fail_on_truncate=True,
            skip_content_types=settings.skip_truncate_content_types,
        )

    for index, element in enumerate(request.elements):
        content_type = _resolve_content_type(element)
        element_type = element.element_type()

        # --- 归一化：对齐 _normalize_elements (ingest_file.py:710-712) ---
        # 源实现先 str(content).strip()，空内容元素在此处统一丢弃。
        text = str(element.text or "").strip()
        if not text:
            stats.dropped_empty += 1
            logger.info(
                f"【filter】丢弃空内容元素: element_id={element.element_id}, "
                f"content_type={content_type or element_type}"
            )
            continue

        # --- 表格硬校验（ingest_file.py:921-952 前置）---
        if element_type == "table":
            issue: TableValidationIssue | None = validate_table_element(
                element,
                text=text,
                index=index,
                document_id=request.document_id,
            )
            if issue is not None:
                warnings.append(issue.to_warning())
                logger.warning(f"【filter】{issue.message}")
                if settings.reject_on_table_validation_error:
                    stats.rejected += 1
                    continue

        # --- 清洗：对齐 TextCleaner（text_cleaner.py:64-77）---
        # 源 __call__ 自身会对代码块跳过清洗；这里再按 content_type 跳过，
        # 用于还原 ingest_file.py:860-868（pre-chunked code 保留缩进）。
        working_text = cleaner(text, content_type=content_type or element_type)
        if working_text != text:
            stats.cleaned += 1

        # --- 截断：对齐 TextTruncator（text_cleaner.py:20-58），但**默认不执行** ---
        effective_truncator = None
        if strict_truncator is not None and (
            settings.fail_on_truncate or (content_type or element_type) in fail_types
        ):
            # 需要"超限拒绝"的元素
            effective_truncator = strict_truncator
        elif silent_truncator is not None:
            # 显式开启了静默截断（opt-in）
            effective_truncator = silent_truncator

        truncated_text = working_text
        if effective_truncator is not None:
            truncated_text = effective_truncator(
                working_text,
                content_type=content_type or element_type,
            )
        if truncated_text != working_text:
            stats.truncated += 1
            warnings.append(
                _truncation_warning(
                    element,
                    len(working_text),
                    effective_truncator.limit,
                )
            )

        # --- 生成输出元素：只改 text 与（可选）metadata[embedding_metadata] ---
        new_element = element.model_copy(deep=True)
        new_element.text = truncated_text

        if request.embed_metadata:
            embedding_metadata = _build_embedding_prefix(element, element_type)
            if embedding_metadata:
                if not isinstance(new_element.metadata, dict):
                    new_element.metadata = {}
                new_element.metadata[EMBEDDING_METADATA_KEY] = embedding_metadata

        elements.append(new_element)

    stats.output_elements = len(elements)

    # --- 硬校验 3：一进一出（ingest_file.py:963-968）---
    # 空内容丢弃与表格拒绝都是"预期内的删除"，计入后再比对才是流程级校验。
    accounted = len(elements) + stats.dropped_empty + stats.rejected
    issue = validate_one_to_one(
        len(request.elements),
        accounted,
        element_type="filter",
    )
    if issue is not None:
        if settings.strict_table_batch:
            raise RuntimeError(issue.message)
        warnings.append(issue.to_warning())

    if not elements:
        logger.warning("[filter] 有效元素为空，输出空元素序列")

    status = "partial" if stats.rejected else "success"
    logger.info(
        f"[filter] document_id={request.document_id} 完成: "
        f"input={stats.input_elements}, output={stats.output_elements}, "
        f"dropped_empty={stats.dropped_empty}, cleaned={stats.cleaned}, "
        f"truncated={stats.truncated}, rejected={stats.rejected}"
    )

    return FilterResult(
        status=status,
        document_id=request.document_id,
        elements=elements,
        stats=stats,
        warnings=warnings,
    )
