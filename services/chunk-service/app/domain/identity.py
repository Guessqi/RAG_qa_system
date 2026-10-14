"""切片身份推导：保证 MySQL ``document_chunks.id`` 与 Milvus ``chunk_id`` 同源。

**逐字符忠实移植**（只读参考，未做任何修改）：
    ``reemoon-ai-sys/app/ai/ingest/chunk_identity.py``（全文 51 行）

本模块产出：
  * ``content_hash``    = ``SHA-1(text).hexdigest()``                     （原 :17-19）
  * ``make_chunk_id``   = ``SHA-256(f"{document_id}|{element_type}|{content_hash}|{occurrence}").hexdigest()[:32]``
                                                                          （原 :22-25）
  * ``milvus_pk``       = ``SHA-256(chunk_id).digest()[:8]`` → 大端**有符号** int64
    → ``% (INT64_MAX + 1)``                                               （原 :28-32）
  * ``INT64_MAX``       = ``2 ** 63 - 1``                                 （原 :5）
  * ``assign_chunk_ids``：``occurrence`` 按 ``(element_type, content_hash)`` 分组计数，
    首次为 0，与切片遍历顺序无关                                  （原 :35-51）

模块用途（原文照录）：
  本模块被两条路径共用：HTTP 同步入库（``app/api/reemoon_ai/file/ingest_api.py``）
  与 MQ 消费端入库（``app/ai/ingest/consumer_ingest.py``）。
  设计目标：同一份文档无论被处理多少次，同一切片推导出的 chunk_id 恒定不变，
  从而在 MySQL 主键与 Milvus 主键上同时获得幂等性。

唯一的文本差异：把 ``List[dict]`` 注解换成 ``Sequence[Mapping[str, Any]]``，
并补充了 docstring。**没有任何计算逻辑改动**。``tests/selfcheck.py`` 会把它与原文件
（若存在）逐值比对，并另有一组硬编码期望值防止常量漂移。

``chunk_id`` 是跨服务幂等的基础，改动前必须先跑 selfcheck。
"""

from __future__ import annotations

import hashlib
from typing import Any, Mapping, Sequence

INT64_MAX = 2 ** 63 - 1


def content_hash(content: str) -> str:
    """切片内容的 hash，用于 occurrence 分组与对账。"""
    return hashlib.sha1(content.encode("utf-8")).hexdigest()


def make_chunk_id(
    document_id: str,
    element_type: str,
    content: str,
    occurrence: int,
) -> str:
    """确定性推导切片主键，32 位十六进制。"""
    raw = f"{document_id}|{element_type}|{content_hash(content)}|{occurrence}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def milvus_pk(chunk_id: str) -> int:
    """由 chunk_id 推导 Milvus 主键，保证 id 与 chunk_id 一一绑定。"""
    digest = hashlib.sha256(chunk_id.encode("utf-8")).digest()
    value = int.from_bytes(digest[:8], byteorder="big", signed=True)
    return value % (INT64_MAX + 1)


def assign_chunk_ids(
    document_id: str,
    slices: Sequence[Mapping[str, Any]],
) -> list[str]:
    """为一批最终切片分配 chunk_id，返回与 slices 等长的列表。

    slices 元素形如 ``{"element_type": "text", "content": "..."}``，
    顺序为切片在文档内的自然顺序。
    occurrence 按 ``(element_type, content_hash)`` 分组计数，与切片遍历顺序无关。
    """
    seen: dict[tuple[Any, str], int] = {}
    chunk_ids: list[str] = []
    for item in slices:
        key = (item["element_type"], content_hash(item["content"]))
        occurrence = seen.get(key, 0)
        seen[key] = occurrence + 1
        chunk_ids.append(
            make_chunk_id(
                document_id,
                item["element_type"],
                item["content"],
                occurrence,
            )
        )
    return chunk_ids


__all__ = [
    "INT64_MAX",
    "assign_chunk_ids",
    "content_hash",
    "make_chunk_id",
    "milvus_pk",
]
