import base64
import binascii
import hashlib
import io
import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import requests

from app.core.img_service import image_recognizer
from app.core.img_service import image_uploader
from app.core.img_service import deferred
from app.core.img_service import retry
from app.core.utils import config

from .models import MdImageKind, MdImageRef, MdImageState, MdParseOptions
from .normalizer import extract_images_with_markers

"""Markdown 图片：引用解析、过滤去重、上传与 OCR + VLM 识别。"""

logger = logging.getLogger(__name__)

_DATA_URI_RE = re.compile(
    r"^data:(?P<mime>image/[^;,]+);base64,(?P<payload>.+)$",
    re.IGNORECASE | re.DOTALL,
)
_REMOTE_PREFIXES = ("http://", "https://")
_BLOCKED_SCHEMES = ("file", "ftp", "ftps", "gopher", "smb")


class MdImageError(RuntimeError):
    """Markdown 图片处理失败，当前文档不能生成成功结果。"""


class MdImageProcessor:
    """把 Markdown 图片引用变成可 OCR/VLM 的本地图片，并产出元素。"""

    # ---------- 1. 抽取 ----------

    def extract_refs_from_markdown(
        self,
        text: str,
        *,
        start_index: int = 0,
    ) -> Tuple[str, List[MdImageRef]]:
        """抽取代码围栏外的图片引用，并替换成内部标记。"""

        return extract_images_with_markers(text, start_index=start_index)

    def build_ref_from_element(self, element, base_dir: str, index: int) -> MdImageRef:
        """从 unstructured 的 Image 元素还原一条图片引用。

        版本差异（重要）：
        - 0.18.x 实测：data URI 落在 metadata.image_url；
        - 0.22.x 的 ImageBlock：data URI 拆到 metadata.image_base64 / image_mime_type。
        两者都读，避免把实现绑死在某个 unstructured 版本上。
        """
        metadata = getattr(element, "metadata", None)
        image_url = (getattr(metadata, "image_url", None) or "").strip()
        image_b64 = getattr(metadata, "image_base64", None) or ""
        image_mime = getattr(metadata, "image_mime_type", None)
        alt = (getattr(element, "text", None) or "").strip()

        raw_ref = image_url
        if not raw_ref and image_b64:
            raw_ref = f"data:{image_mime or 'image/png'};base64,{image_b64}"

        return MdImageRef(
            index=index,
            alt=alt,
            raw_ref=raw_ref,
            kind=MdImageKind.UNRESOLVED,
            mime_type=image_mime,
        )

    def resolve(self, ref: MdImageRef, base_dir: str, options: MdParseOptions) -> MdImageRef:
        """把引用解析成图片字节；失败时只写 error，不抛异常。"""
        raw = (ref.raw_ref or "").strip()
        if not raw:
            ref.error = "empty_image_ref"
            return ref

        if raw.lower().startswith("reemoon-asset://"):
            if not deferred.is_defer_mode():
                ref.error = "deferred_asset_requires_defer_mode"
                return ref
            try:
                ref.occurrence_index = int(raw[len("reemoon-asset://"):])
            except (TypeError, ValueError):
                ref.error = "invalid_deferred_asset_ref"
                return ref
            ref.kind = MdImageKind.DEFERRED_ASSET
            return ref

        if raw.lower().startswith("data:"):
            return self._resolve_data_uri(ref)

        if raw.lower().startswith(_REMOTE_PREFIXES):
            allow_remote = (
                config.MD_IMAGE_ALLOW_REMOTE
                if options.allow_remote is None
                else bool(options.allow_remote)
            )
            if not allow_remote:
                ref.error = "remote_image_disabled"
                return ref
            return self._resolve_remote(ref, options)

        scheme = urlparse(raw).scheme.lower()
        if scheme and scheme not in ("", "file"):
            ref.error = f"unsupported_scheme:{scheme}" if scheme not in _BLOCKED_SCHEMES \
                else f"blocked_scheme:{scheme}"
            return ref

        return self._resolve_local_file(ref, base_dir)

    def _resolve_data_uri(self, ref: MdImageRef) -> MdImageRef:
        match = _DATA_URI_RE.match((ref.raw_ref or "").strip())
        if not match:
            ref.error = "invalid_data_uri"
            return ref

        payload = re.sub(r"\s+", "", match.group("payload"))
        try:
            data = base64.b64decode(payload, validate=False)
        except (binascii.Error, ValueError) as ex:
            ref.error = f"base64_decode_failed:{ex}"
            return ref

        if not data:
            ref.error = "empty_image_payload"
            return ref

        ref.kind = MdImageKind.DATA_URI
        ref.payload = data
        ref.mime_type = match.group("mime").lower()
        return ref

    def _resolve_local_file(self, ref: MdImageRef, base_dir: str) -> MdImageRef:
        """相对路径以 md 文件所在目录为基准，与浏览器/编辑器打开 md 的行为一致。"""
        raw = (ref.raw_ref or "").strip()
        if raw.lower().startswith("file:"):
            raw_path = urlparse(raw).path
        else:
            raw_path = raw

        candidate = Path(raw_path)
        if not candidate.is_absolute():
            candidate = Path(base_dir) / candidate

        try:
            candidate = candidate.resolve()
        except OSError as ex:
            ref.error = f"path_resolve_failed:{ex}"
            return ref

        if not candidate.is_file():
            ref.error = "local_file_not_found"
            return ref

        try:
            data = candidate.read_bytes()
        except OSError as ex:
            ref.error = f"local_file_read_failed:{ex}"
            return ref

        if not data:
            ref.error = "empty_image_payload"
            return ref

        ref.kind = MdImageKind.LOCAL_FILE
        ref.payload = data
        ref.path = str(candidate)
        ref.mime_type = ref.mime_type or _guess_mime(candidate.suffix)
        return ref

    def _resolve_remote(self, ref: MdImageRef, options: MdParseOptions) -> MdImageRef:
        """远程图片：限额下载，默认关闭（见 MD_IMAGE_ALLOW_REMOTE）。"""
        max_bytes = int(config.MD_IMAGE_REMOTE_MAX_BYTES)
        timeout = int(config.MD_IMAGE_REMOTE_TIMEOUT)

        try:
            with requests.get(ref.raw_ref, timeout=timeout, stream=True) as resp:
                resp.raise_for_status()
                chunks: List[bytes] = []
                total = 0
                for chunk in resp.iter_content(chunk_size=64 * 1024):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        ref.error = "remote_image_too_large"
                        return ref
                    chunks.append(chunk)
                data = b"".join(chunks)
                content_type = (resp.headers.get("Content-Type") or "").split(";")[0].strip()
        except Exception as ex:
            ref.error = f"remote_fetch_failed:{ex}"
            return ref

        if not data:
            ref.error = "empty_image_payload"
            return ref

        ref.kind = MdImageKind.REMOTE_URL
        ref.payload = data
        ref.mime_type = content_type or _guess_mime(Path(urlparse(ref.raw_ref).path).suffix)
        return ref

    # ---------- 2. 过滤 / 去重 ----------

    def should_recognize(self, ref: MdImageRef, state: MdImageState) -> bool:
        """过滤/去重，返回 False 表示不进入 OCR/VLM。"""
        if not ref.payload:
            return False

        if ref.kind == MdImageKind.REMOTE_URL:
            if state.remote_count >= int(config.MD_IMAGE_REMOTE_MAX_COUNT):
                ref.error = "remote_image_count_exceeded"
                return False
            state.remote_count += 1

        if config.MD_IMAGE_DEDUP_BY_HASH:
            digest = hashlib.sha256(ref.payload).hexdigest()
            if digest in state.seen_hashes:
                ref.error = "duplicated_image"
                return False
            state.seen_hashes.add(digest)

        side, area = _image_size(ref.payload)
        if side and side < int(config.MD_IMAGE_MIN_SIDE_PX):
            ref.error = "image_too_small_side"
            return False
        if area and area < int(config.MD_IMAGE_MIN_AREA_PX):
            ref.error = "image_too_small_area"
            return False

        return True

    # ---------- 3. 上传与识别 ----------

    def recognize(
        self,
        ref: MdImageRef,
        state: MdImageState,
        source_path: str,
        base_dir: str,
        options: MdParseOptions,
    ) -> List[Dict[str, Any]]:
        """解析引用，按配置上传、重试，再返回 OCR/VLM 元素。"""
        ref = self.resolve(ref, base_dir=base_dir, options=options)
        if ref.kind == MdImageKind.DEFERRED_ASSET:
            return [
                deferred.build_deferred_asset_placeholder(
                    occurrence_index=ref.occurrence_index,
                    source_ref=ref.raw_ref,
                    text=ref.alt or "[图片待识别]",
                )
            ]
        if not ref.payload:
            logger.info(
                "md 图片未解析成功: ref=%s, reason=%s",
                ref.raw_ref,
                ref.error,
            )
            return []

        enabled = (
            config.MD_IMAGE_OCR_VLM_ENABLED
            if options.enable_images is None
            else bool(options.enable_images)
        )
        if not enabled:
            ref.error = ref.error or "md_image_disabled"
            return []

        if not self.should_recognize(ref, state):
            logger.info(
                "md 图片被过滤: ref=%s, reason=%s",
                ref.raw_ref,
                ref.error,
            )
            return []

        suffix = _safe_suffix(ref)
        source_ref = ref.raw_ref or ref.path or ""
        upload_enabled = (
            config.MD_IMAGE_UPLOAD_ENABLED
            if options.upload_images is None
            else bool(options.upload_images)
        )
        use_retry = (
            config.MD_IMAGE_RECOGNIZE_WITH_RETRY
            if options.use_retry is None
            else bool(options.use_retry)
        )
        upload_first = bool(config.IMAGE_UPLOAD_BEFORE_RECOGNIZE)
        upload_meta: Dict[str, Any] = {}
        temp_path: Optional[str] = None
        fd, temp_path = tempfile.mkstemp(suffix=suffix)

        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(ref.payload)

            if upload_enabled and upload_first:
                upload_meta = self._upload_ref(ref, temp_path)
                if upload_meta.get("image_upload_status") != "success":
                    ref.error = (
                        "md_image_upload_failed:"
                        + str(upload_meta.get("image_upload_error") or "unknown")
                    )
                    return []

            prompt = options.vlm_prompt or config.MD_IMAGE_VLM_PROMPT or None
            try:
                if use_retry:
                    recognized = image_recognizer.recognize_with_retry(
                        image_path=temp_path,
                        prompt=prompt,
                        source_type="md_image",
                        source_ref=source_ref,
                    )
                else:
                    recognized = image_recognizer.recognize(
                        image_path=temp_path,
                        prompt=prompt,
                    )
            except Exception as ex:
                if upload_meta:
                    self._rollback_or_raise(
                        upload_meta=upload_meta,
                        source_ref=source_ref,
                        recognize_error=ex,
                    )
                raise

            if not recognized:
                if upload_meta:
                    self._rollback_or_raise(
                        upload_meta=upload_meta,
                        source_ref=source_ref,
                        recognize_error=RuntimeError(
                            "md_image_recognize_empty"
                        ),
                    )
                ref.error = ref.error or "md_image_recognize_empty"
                if not use_retry:
                    retry.record_failure(
                        "recognize",
                        RuntimeError("md_image_recognize_empty"),
                        source_type="md_image",
                        source_ref=source_ref,
                    )
                return []

            if upload_enabled and not upload_first:
                upload_meta = self._upload_ref(ref, temp_path)
                if upload_meta.get("image_upload_status") != "success":
                    ref.error = (
                        "md_image_upload_failed:"
                        + str(upload_meta.get("image_upload_error") or "unknown")
                    )
                    return []

            image_index = state.image_index
            state.image_index += 1
            public_upload_meta = image_uploader.public_image_upload_meta(
                upload_meta
            )

            for item in recognized:
                metadata = item.setdefault("metadata", {})
                raw_content_type = str(
                    item.get("content_type") or ""
                ).strip().lower()
                if raw_content_type == "table":
                    metadata["image_table_content_type"] = "table"
                    item["type"] = "Image"
                    item["content_type"] = "image"

                metadata.update({
                    "source": source_path,
                    "filename": Path(source_path).name,
                    "native_parse": True,
                    "parser_engine": "partition_md+ocr+vlm",
                    "md_image_origin": ref.kind,
                    "md_image_index": image_index,
                    "md_image_ref": ref.raw_ref,
                    "md_image_resolved": True,
                    "md_image_mime_type": ref.mime_type,
                    "md_image_bytes": len(ref.payload),
                    "md_image_alt": ref.alt or None,
                    "md_image_error": None,
                    "context_overlay_disabled": True,
                    **public_upload_meta,
                })
                caption = _pick_caption(
                    metadata=metadata,
                    alt=ref.alt,
                    text=item.get("text"),
                )
                if caption:
                    metadata.setdefault("caption", caption)
                item.setdefault("doc_id", None)
                item.setdefault("parent_id", None)

            return recognized
        except MdImageError:
            raise
        except Exception as ex:
            logger.warning(
                "md 图片 OCR/VLM 失败: %s, 错误=%s",
                ref.raw_ref,
                ex,
            )
            ref.error = f"md_image_recognize_failed:{ex}"
            if not use_retry:
                retry.record_failure(
                    "recognize",
                    ex,
                    source_type="md_image",
                    source_ref=source_ref,
                )
            return []
        finally:
            if temp_path and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass

    def _upload_ref(
        self,
        ref: MdImageRef,
        temp_path: str,
    ) -> Dict[str, Any]:
        """上传当前 Markdown 图片，复用统一的图片回传语义。"""
        source_ref = ref.raw_ref or ref.path or ""
        return image_uploader.upload_local_image(
            temp_path,
            source_type="md_image",
            source_ref=source_ref,
            mime_type=ref.mime_type,
            filename=Path(f"md_{ref.index}{_safe_suffix(ref)}").name,
        )

    def _rollback_or_raise(
        self,
        *,
        upload_meta: Dict[str, Any],
        source_ref: str,
        recognize_error: BaseException,
    ) -> None:
        """识别失败后回滚本次新建对象；删除失败则拒绝整单。"""
        if not config.IMAGE_ROLLBACK_ON_RECOGNIZE_FAILURE:
            return
        try:
            image_uploader.rollback_uploaded_image(
                upload_meta,
                document_id=image_uploader.get_upload_document_id(),
                source_type="md_image",
                source_ref=source_ref,
            )
        except image_uploader.ImageDeleteError as rollback_ex:
            raise MdImageError(
                "Markdown 图片识别失败且回滚删除失败: "
                f"source_ref={source_ref}, "
                f"recognize_error={recognize_error}, "
                f"rollback_error={rollback_ex}"
            ) from rollback_ex


def _pick_caption(
    *,
    metadata: Dict[str, Any],
    alt: Optional[str],
    text: Any,
) -> str:
    """按 VLM 描述、原 alt、正文首行依次选择短图注。"""
    caption = str(metadata.get("vlm_description") or "").strip()
    if caption:
        return caption

    caption = str(alt or "").strip()
    if caption:
        return caption

    for line in str(text or "").splitlines():
        value = line.strip()
        if value:
            return value
    return ""


def _image_size(data: bytes):
    """用 Pillow 读宽高；失败返回 (None, None)，此时不做尺寸过滤。"""
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as img:
            width, height = img.size
        return min(width, height), width * height
    except Exception:
        return None, None


def _guess_mime(suffix: str) -> Optional[str]:
    return {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".gif": "image/gif",
        ".webp": "image/webp",
        ".bmp": "image/bmp",
        ".tif": "image/tiff",
        ".tiff": "image/tiff",
    }.get((suffix or "").lower())


def _safe_suffix(ref: MdImageRef) -> str:
    """给临时文件挑一个安全的后缀；取不到就用 mime 推断，兜底 .png。"""
    if ref.path:
        return Path(ref.path).suffix or ".png"
    guessed = _guess_mime(_suffix_from_mime(ref.mime_type))
    if guessed:
        return _suffix_from_mime(ref.mime_type)
    return ".png"


def _suffix_from_mime(mime: Optional[str]) -> str:
    return {
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/jpg": ".jpg",
        "image/gif": ".gif",
        "image/webp": ".webp",
        "image/bmp": ".bmp",
        "image/tiff": ".tif",
    }.get((mime or "").lower(), ".png")


__all__ = ["MdImageError", "MdImageProcessor"]
