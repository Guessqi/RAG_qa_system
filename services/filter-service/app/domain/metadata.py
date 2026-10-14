"""切片元数据构造：``ingest_file.py`` 相关函数的原样移植。

**原样移植**，唯一来源（只读参考，未修改）：
    ``D:\\Code\\reemoon-ai-develop\\reemoon-ai-sys\\app\\ai\\ingest\\ingest_file.py``

逐函数对应关系：

===========================================  ==========================
本模块                                        源文件
===========================================  ==========================
``sanitize_light_value``                      ``_sanitize_light_value``      (453-479)
``normalize_light_metadata_value``            ``_normalize_light_metadata_value`` (482-496)
``compact_source_element_ids``                ``_compact_source_element_ids`` (497-519)
``compact_context``                           ``_compact_context``           (520-536)
``is_truthy_metadata_flag``                   ``_is_truthy_metadata_flag``   (547-553)
``strip_html_tags``                           ``_strip_html_tags``           (556-558)
``excluded_metadata_keys``                    ``_excluded_metadata_keys``    (747-753)
``build_embedding_metadata``                  ``_build_embedding_metadata``  (722-744)
``build_chunk_metadata``                      ``build_chunk_metadata``       (756-787)
===========================================  ==========================

契约适配（唯一必要的差异，逐条标注在函数内）：

* 源 ``build_chunk_metadata(elem: ParsedElement)`` 读 ``elem.element_type``（一个
  普通属性）。本服务读 ``Element.element_type()``（``elements.py:64-66``），它用
  ``CONTENT_TYPE_TO_ELEMENT_TYPE`` 做同一套映射（table→table / image→image /
  code→code / 其余→text），取值等价。
* 源从 ``metadata["element_id"]`` / ``metadata["parent_id"]`` 取这两个 ID；共享契约里
  它们是 ``Element`` 的**顶层字段**（``elements.py:53,61``）。因此这里保留源逻辑
  （metadata 里没有就回落到顶层字段），只在 metadata 缺失时才多出一个"非 None"的
  结果 —— 详见 README「行为差异清单」。
* 私有函数名在本模块公开为无下划线版本，并同时保留 ``_`` 前缀别名，便于与源文件
  逐行对照。
"""

from __future__ import annotations

from typing import Any, Dict, List

from ingest_contracts import Element

from .constants import (
    DEFAULT_METADATA_TEXT_LIMIT,
    EMBED_METADATA_WHITELIST,
    HTML_TAG_RE,
    LIGHT_CONTEXT_FIELDS,
    LIGHT_METADATA_FIELDS,
    MAX_LIGHT_SEQUENCE_ITEMS,
    MAX_SOURCE_ELEMENT_IDS,
    METADATA_TEXT_LIMITS,
    SOURCE_ELEMENT_ID_HEAD_TAIL,
)

__all__ = [
    "build_chunk_metadata",
    "build_embedding_metadata",
    "compact_context",
    "compact_source_element_ids",
    "excluded_metadata_keys",
    "is_truthy_metadata_flag",
    "normalize_light_metadata_value",
    "sanitize_light_value",
    "strip_html_tags",
]

# 源文件私有别名的同名保留
_HTML_TAG_RE = HTML_TAG_RE


def sanitize_light_value(value: Any, *, depth: int = 0) -> Any:
    """把解析器值收敛成 JSON 可序列化的轻量值。（ingest_file.py:453-479）"""
    if value is None:
        return None
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float, bool)):
        return value
    if depth >= 4:
        return str(value)
    if isinstance(value, dict):
        sanitized: Dict[str, Any] = {}
        for key, item in value.items():
            child = sanitize_light_value(item, depth=depth + 1)
            if child not in (None, "", [], {}):
                sanitized[str(key)] = child
        return sanitized
    if isinstance(value, (list, tuple, set)):
        items: List[Any] = []
        for item in value:
            child = sanitize_light_value(item, depth=depth + 1)
            if child not in (None, "", [], {}):
                items.append(child)
            if len(items) >= MAX_LIGHT_SEQUENCE_ITEMS:
                break
        return items
    return str(value)


def normalize_light_metadata_value(key: str, value: Any) -> Any:
    """清洗轻量值，并对文本字段做长度上限。（ingest_file.py:482-494）

    超限时**尾部直接补 "..."**（不是省略号替换尾部字符），因此结果长度可能为
    ``limit + 3``；自检里 ``ocr_text`` 截到 600、``vlm_description``/``caption``
    截到 200 均按此规则断言。
    """
    sanitized = sanitize_light_value(value)
    if sanitized in (None, "", [], {}):
        return None
    if isinstance(sanitized, str):
        limit = METADATA_TEXT_LIMITS.get(
            key,
            DEFAULT_METADATA_TEXT_LIMIT,
        )
        if len(sanitized) > limit:
            sanitized = sanitized[:limit] + "..."
    return sanitized


def compact_source_element_ids(meta: Dict[str, Any]) -> Dict[str, Any]:
    """来源元素 ID 只保留有限长度，超长时保留首尾片段。（ingest_file.py:497-517）"""
    source_ids = meta.get("source_element_ids")
    if not isinstance(source_ids, (list, tuple)):
        return {}

    ids = [str(value) for value in source_ids if value is not None]
    if not ids:
        return {}

    result: Dict[str, Any] = {"source_element_count": len(ids)}
    if len(ids) <= MAX_SOURCE_ELEMENT_IDS:
        result["source_element_ids"] = ids
    else:
        result["source_element_ids_head"] = ids[
            :SOURCE_ELEMENT_ID_HEAD_TAIL
        ]
        result["source_element_ids_tail"] = ids[
            -SOURCE_ELEMENT_ID_HEAD_TAIL:
        ]
    return result


def compact_context(meta: Dict[str, Any]) -> Dict[str, Any]:
    """只保留 context 的结构和 ID，不保留前后文文本。（ingest_file.py:520-534）"""
    context = meta.get("context")
    if not isinstance(context, dict):
        return {}

    compact: Dict[str, Any] = {}
    for key in LIGHT_CONTEXT_FIELDS:
        value = normalize_light_metadata_value(
            key,
            context.get(key),
        )
        if value is not None:
            compact[key] = value
    return compact


def is_truthy_metadata_flag(value: Any) -> bool:
    """兼容 bool / 1 / "true" / "yes" 等 JSON 序列化差异。（ingest_file.py:547-553）

    注意：源文件里该函数**没有任何调用点**（见 README「不一致/坑」一节），
    本移植保留它纯为逐项对照；过滤链路不使用它。
    """
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "y", "t"}


def strip_html_tags(value: str) -> str:
    """Fallback dense input for tables: strip tags when table_text is absent.

    （ingest_file.py:556-558；源文件里同样没有调用点，保留为对照。）
    """
    return _HTML_TAG_RE.sub(" ", str(value or "")).strip()


def excluded_metadata_keys(
    metadata: Dict[str, Any],
    allowed_keys: tuple[str, ...],
) -> List[str]:
    """返回需要从 LlamaIndex embed/LLM 渲染中排除的 metadata key。（747-753）"""
    allowed = set(allowed_keys)
    return sorted(key for key in metadata if key not in allowed)


def build_embedding_metadata(metadata: Dict[str, Any]) -> str:
    """从完整 metadata 中抽取少量语义字段，供 dense embedding 使用。（722-744）

    不修改原始 metadata，也不删除溯源字段。

    规则（与源实现逐行一致）：
      * 只遍历 ``EMBED_METADATA_WHITELIST`` 的 6 个键；
      * 优先取 ``metadata["context"][key]``，为空时回落 ``metadata[key]``；
      * list/tuple 值用 ``" > "`` 连接；
      * 行格式 ``f"{key}: {value}"``，用 ``"\\n"`` 连接，无值则整行省略。
    """
    raw_context = metadata.get("context")
    context = raw_context if isinstance(raw_context, dict) else {}
    parts: List[str] = []

    for key in EMBED_METADATA_WHITELIST:
        value = context.get(key)
        if value in (None, "", [], {}):
            value = metadata.get(key)

        if value in (None, "", [], {}):
            continue

        if isinstance(value, (list, tuple)):
            value = " > ".join(str(item) for item in value)

        parts.append(f"{key}: {value}")

    return "\n".join(parts)


def build_chunk_metadata(elem: Element) -> Dict[str, Any]:
    """构造轻量、可定位、可安全序列化的切片元数据。（ingest_file.py:756-787）

    源签名是 ``build_chunk_metadata(elem: ParsedElement)``；本服务入参是共享契约的
    ``Element``。``element_type`` 走 ``Element.element_type()``（同一套映射）。
    """
    meta = elem.metadata if isinstance(elem.metadata, dict) else {}

    # 源：``str(meta.get("element_id", "")) if meta.get("element_id") is not None else None``
    # 契约适配：metadata 缺失时回落到 Element 顶层字段（elements.py:53 / 61）。
    element_id = meta.get("element_id")
    if element_id is None:
        element_id = elem.element_id
    parent_id = meta.get("parent_id")
    if parent_id is None:
        parent_id = elem.parent_id

    result: Dict[str, Any] = {
        "element_type": elem.element_type(),
        "original_type": str(meta.get("original_type", "")),
        "element_id": (
            str(element_id)
            if element_id is not None
            else None
        ),
        "parent_id": (
            str(parent_id)
            if parent_id is not None
            else None
        ),
        "source": str(meta.get("source", "")),
    }

    for key in LIGHT_METADATA_FIELDS:
        value = normalize_light_metadata_value(key, meta.get(key))
        if value is not None:
            result[key] = value

    result.update(compact_source_element_ids(meta))

    compact = compact_context(meta)
    if compact:
        result["context"] = compact

    return result


# --------------------------------------------------------------------------- #
# 源文件私有别名的同名保留（供 tests/selfcheck.py 做 AST 差分对照）
# --------------------------------------------------------------------------- #
_sanitize_light_value = sanitize_light_value
_normalize_light_metadata_value = normalize_light_metadata_value
_compact_source_element_ids = compact_source_element_ids
_compact_context = compact_context
_is_truthy_metadata_flag = is_truthy_metadata_flag
_strip_html_tags = strip_html_tags
_excluded_metadata_keys = excluded_metadata_keys
_build_embedding_metadata = build_embedding_metadata
