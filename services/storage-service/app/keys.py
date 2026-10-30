"""对象键（object key）的渲染与安全校验 —— 这是"切后端时形态一致"的关键。

约定
----
* 对象键**永远是相对的、正斜杠分隔的**，例如 ``images/<document_id>/<sha256>.png``；
  绝不写绝对路径。这样数据库里的 ``image_minio_path`` 在 local / minio / oss
  三种后端下形态一致。
* 本地后端会把键拼到 ``STORAGE_LOCAL_ROOT`` 之后，所以**必须**挡住 ``../`` 之类的
  穿越输入 —— 本模块是唯一入口：``render_key()`` 出来的键再过 ``key_to_path()``。

安全边界
--------
1. ``document_id`` / ``filename`` / ``source_type`` 是"单段"输入：先拒绝穿越片段
   （任何 ``.``/``..`` 段、绝对路径、盘符），再把不安全的字符清洗成 ``_``。
2. 模板渲染后的**完整键**再过一遍 ``normalize_key()``：拒绝绝对路径、``..``、反斜杠。
3. 落盘前 ``key_to_path()`` 做最终包含性校验（``Path.resolve()`` 必须在 root 下），
   作为纵深防御 —— 即使前两步被绕过也不会写到 root 外面。
"""

from __future__ import annotations

import hashlib
import posixpath
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping

from .errors import StorageKeyError
from .settings import TEMPLATE_PLACEHOLDERS

__all__ = [
    "MIME_TO_EXT",
    "key_to_path",
    "normalize_key",
    "render_key",
    "safe_segment",
    "safe_suffix",
]

# 与解析服务 ``image_uploader.py:33-41`` 的 ``_MIME_TO_EXT`` 逐项一致：
# 文件名没后缀时，按 MIME 推后缀 —— 保证同一次上传在新旧实现下得到同一个后缀。
MIME_TO_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "image/tiff": ".tif",
    "image/tif": ".tif",
    "image/svg+xml": ".svg",
    "application/pdf": ".pdf",
    "video/mp4": ".mp4",
    "audio/mpeg": ".mp3",
}

_SEGMENT_KEEP = re.compile(r"[^A-Za-z0-9._-]+")
_SUFFIX_RE = re.compile(r"^\.[a-z0-9]{1,10}$")
_KEY_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")

MAX_SEGMENT_LEN = 128


def _reject_traversal(raw: str, *, field: str) -> str:
    """把输入里的路径分隔符统一成 ``/``，并拒绝穿越/绝对路径；返回归一化文本。"""
    text = str(raw or "").strip()
    if not text:
        raise StorageKeyError(f"{field} 为空，拒绝生成对象键")
    if "\x00" in text:
        raise StorageKeyError(f"{field} 含 NUL 字节，拒绝生成对象键")
    normalized = text.replace("\\", "/")
    if normalized.startswith("/") or _DRIVE_RE.match(normalized):
        raise StorageKeyError(f"{field}={text!r} 是绝对路径，拒绝生成对象键")
    for part in normalized.split("/"):
        if part in (".", ".."):
            raise StorageKeyError(
                f"{field}={text!r} 含路径穿越片段 {part!r}，拒绝生成对象键"
            )
    return normalized


def safe_segment(
    raw: str,
    *,
    field: str = "document_id",
    max_len: int = MAX_SEGMENT_LEN,
    allow_empty: bool = False,
) -> str:
    """把一段用户输入清洗成一个**安全的对象键片段**。

    * 空输入：``allow_empty`` 为真时返回空串，否则抛 ``StorageKeyError``；
    * 含 ``..`` / 绝对路径：抛 ``StorageKeyError``（**拒绝**，不静默清洗）；
    * 其它特殊字符（``/``、空格、中文、控制字符……）：清洗成 ``_``；
    * 过长：截断并追加内容哈希前 8 位，避免截断后撞名。
    """
    text = str(raw or "").strip()
    if not text:
        if allow_empty:
            return ""
        raise StorageKeyError(f"{field} 为空，拒绝生成对象键")

    normalized = _reject_traversal(text, field=field)
    # 走到这里已经确认没有穿越片段；单段输入里的 '/' 是普通字符，清洗掉。
    cleaned = _SEGMENT_KEEP.sub("_", normalized)
    cleaned = cleaned.strip("._-")
    cleaned = re.sub(r"_{2,}", "_", cleaned)
    if not cleaned:
        digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:8]
        cleaned = f"seg_{digest}"
    if len(cleaned) > max_len:
        digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:8]
        cleaned = f"{cleaned[: max_len - 9]}_{digest}"
    return cleaned


def safe_suffix(filename: str, mime_type: str | None = None) -> str:
    """推后缀：优先文件名后缀，其次 MIME 映射，最后 ``.bin``。

    与解析服务 ``image_uploader.py::_safe_suffix`` 同规则 —— 客户端与服务端对
    同一次上传会算出同一个后缀（两侧都不改也能对上契约）。
    """
    suffix = Path(str(filename or "")).suffix.lower()
    if suffix:
        return suffix if _SUFFIX_RE.match(suffix) else ".bin"
    mapped = MIME_TO_EXT.get(str(mime_type or "").strip().lower(), "")
    return mapped or ".bin"


def normalize_key(key: str, *, field: str = "object_name") -> str:
    """校验并归一化一个**完整对象键**：相对、正斜杠、无穿越、无空段。"""
    text = str(key or "").strip()
    if not text:
        raise StorageKeyError(f"{field} 为空，拒绝生成对象键")
    normalized = _reject_traversal(text, field=field)
    segments = [part for part in normalized.split("/") if part]
    if not segments:
        raise StorageKeyError(f"{field}={key!r} 归一化后为空，拒绝生成对象键")
    for part in segments:
        if not _KEY_SEGMENT_RE.match(part):
            raise StorageKeyError(
                f"{field}={key!r} 含非法字符（只允许字母/数字/._- 与正斜杠）"
            )
    cleaned = posixpath.join(*segments)
    cleaned = posixpath.normpath(cleaned)
    if cleaned.startswith("..") or cleaned.startswith("/"):
        raise StorageKeyError(f"{field}={key!r} 归一化后逃出了根目录，拒绝")
    return cleaned


def render_key(
    template: str,
    *,
    document_id: str,
    sha256: str,
    suffix: str = "",
    filename: str = "",
    source_type: str = "",
    now: datetime | None = None,
) -> str:
    """按 ``STORAGE_KEY_TEMPLATE`` 渲染对象键。

    可用占位符：``{document_id}`` ``{sha256}`` ``{sha256_2}`` ``{sha256_8}``
    ``{suffix}`` ``{ext}`` ``{filename}`` ``{stem}`` ``{source_type}``
    ``{yyyy}`` ``{mm}`` ``{dd}``。

    未知占位符 → 可读报错（不是 ``KeyError``）；渲染结果再过 ``normalize_key()``。
    """
    digest = str(sha256 or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise StorageKeyError(
            f"sha256={sha256!r} 不是 64 位十六进制摘要，拒绝生成对象键"
        )

    doc_segment = safe_segment(document_id, field="document_id")
    file_segment = safe_segment(filename, field="filename", allow_empty=True)
    stem = safe_segment(Path(file_segment).stem, field="filename", allow_empty=True)
    src_segment = safe_segment(source_type, field="source_type", allow_empty=True)

    resolved_suffix = str(suffix or "")
    if resolved_suffix and not _SUFFIX_RE.match(resolved_suffix.lower()):
        resolved_suffix = ".bin"
    stamp = now or datetime.now(timezone.utc)

    values: Mapping[str, str] = {
        "document_id": doc_segment,
        "sha256": digest,
        "sha256_2": digest[:2],
        "sha256_8": digest[:8],
        "suffix": resolved_suffix,
        "ext": resolved_suffix.lstrip("."),
        "filename": file_segment,
        "stem": stem,
        "source_type": src_segment,
        "yyyy": f"{stamp.year:04d}",
        "mm": f"{stamp.month:02d}",
        "dd": f"{stamp.day:02d}",
    }

    unknown = [
        name
        for name in re.findall(r"\{([^{}]*)\}", str(template or ""))
        if name not in TEMPLATE_PLACEHOLDERS
    ]
    if unknown:
        raise StorageKeyError(
            f"STORAGE_KEY_TEMPLATE 含未知占位符 {unknown}；"
            f"可用：{', '.join(TEMPLATE_PLACEHOLDERS)}"
        )
    try:
        rendered = str(template).format(**values)
    except (IndexError, KeyError, ValueError) as ex:  # format 的花式用法一律拒绝
        raise StorageKeyError(
            f"STORAGE_KEY_TEMPLATE 渲染失败：{type(ex).__name__}: {ex}"
        ) from ex
    return normalize_key(rendered, field="object_key")


def key_to_path(root: Path, key: str) -> Path:
    """把对象键映射成落盘路径，并做**最终**包含性校验。

    ``root`` 会先 resolve；``candidate`` 必须落在 root 之下，否则抛
    ``StorageKeyError``（纵深防御：即使前面漏了，也不会写/删到 root 外面）。
    """
    normalized = normalize_key(key)
    base = Path(root).expanduser().resolve()
    candidate = (base / Path(*normalized.split("/"))).resolve()
    if candidate != base and base not in candidate.parents:
        raise StorageKeyError(
            f"object_name={key!r} 解析到 {candidate}，落在存储根目录 {base} 之外，拒绝"
        )
    return candidate
