"""Excel 图片：浮动图片、WPS 单元格图片、Office 365 IMAGE 函数。"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import posixpath
import re
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlparse
from xml.etree import ElementTree as ET

import requests
from openpyxl import load_workbook

from app.core.img_service import image_recognizer, image_uploader
from app.core.img_service.image_uploader import ImageDeleteError
from app.core.utils import config

from .models import (
    XlsxImageKind,
    XlsxImageRef,
    XlsxImageState,
    XlsxParseOptions,
)

logger = logging.getLogger(__name__)

# 与 WeKnora docreader/parser/excel_parser.py:28-42 保持一致。
def _image_ref_sort_key(ref: XlsxImageRef) -> tuple:
    """按工作表、行列、收集顺序稳定排序图片引用。"""

    return (
        ref.sheet_index,
        ref.row if ref.row is not None else 10**9,
        ref.col if ref.col is not None else 10**9,
        ref.order,
    )


_IMAGE_FUNC_RE = re.compile(
    r"^=?(_xlfn\.)?(DISPIMG|IMAGE)\(",
    re.IGNORECASE,
)
_DISPIMG_ID_RE = re.compile(
    r"DISPIMG\s*\(\s*[\"']([^\"']+)[\"']",
    re.IGNORECASE,
)
_IMAGE_URL_RE = re.compile(
    r"(?:_xlfn\.)?IMAGE\s*\(\s*[\"']([^\"']+)[\"']",
    re.IGNORECASE,
)

_MIME_BY_EXT = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".emf": "image/emf",
    ".wmf": "image/wmf",
}


def is_image_function(value: Any) -> bool:
    """判断单元格文本是否为内嵌图片函数串，不把普通正文误判为图片。"""
    if not isinstance(value, str):
        return False
    return _IMAGE_FUNC_RE.match(value.strip()) is not None


class XlsxImageProcessor:
    """Excel 图片收集、过滤、远程解析、OCR + VLM 编排。"""

    # ---------- 1. 收集 ----------

    def collect(
        self,
        excel_path: str,
        options: Optional[XlsxParseOptions] = None,
    ) -> List[XlsxImageRef]:
        """按工作表、行、列顺序收集 workbook 内的图片引用。"""
        options = options or XlsxParseOptions()
        path = Path(excel_path)
        if path.suffix.lower() != ".xlsx":
            logger.info(
                "xls 暂不提取图片（需要先转换为 xlsx）: %s",
                excel_path,
            )
            return []

        refs: List[XlsxImageRef] = []
        wps_media = self._load_wps_cell_images(path)
        workbook = None

        try:
            # data_only=False 很关键：
            # DISPIMG/IMAGE 在很多文件中正是以公式字符串存在。
            workbook = load_workbook(
                filename=str(path),
                data_only=False,
                read_only=False,
                keep_links=False,
            )

            for sheet_index, worksheet in enumerate(
                workbook.worksheets,
                start=1,
            ):
                refs.extend(self._collect_floating_images(
                    worksheet=worksheet,
                    sheet_index=sheet_index,
                ))
                refs.extend(self._collect_cell_images(
                    worksheet=worksheet,
                    sheet_index=sheet_index,
                    wps_media=wps_media,
                ))

        except Exception as ex:
            logger.warning(
                "Excel 图片收集失败，不影响文本解析: %s, error=%s",
                excel_path,
                ex,
            )
        finally:
            if workbook is not None:
                try:
                    workbook.close()
                except Exception:
                    pass

        refs.sort(
            key=_image_ref_sort_key,
        )
        return refs

    def _collect_floating_images(
        self,
        worksheet,
        sheet_index: int,
    ) -> List[XlsxImageRef]:
        """枚举 openpyxl 能看到的浮动图片/图片框。"""
        refs: List[XlsxImageRef] = []
        images = list(getattr(worksheet, "_images", []) or [])

        for image_order, image in enumerate(images):
            row, col = self._anchor_cell(image)
            payload = self._image_bytes(image)
            mime_type = self._mime_for_image(image, payload)
            ref = XlsxImageRef(
                sheet=worksheet.title,
                sheet_index=sheet_index,
                row=row,
                col=col,
                order=image_order,
                kind=XlsxImageKind.FLOATING,
                payload=payload,
                mime_type=mime_type,
                error=None if payload else "floating_image_bytes_empty",
            )
            refs.append(ref)

        return refs

    def _collect_cell_images(
        self,
        worksheet,
        sheet_index: int,
        wps_media: Dict[str, bytes],
    ) -> List[XlsxImageRef]:
        """扫描 DISPIMG / IMAGE 公式，并挂到对应单元格。"""
        refs: List[XlsxImageRef] = []

        for row in worksheet.iter_rows():
            for cell in row:
                value = cell.value
                if not is_image_function(value):
                    continue

                text = str(value).strip()
                dispimg_match = _DISPIMG_ID_RE.search(text)
                if dispimg_match:
                    image_id = dispimg_match.group(1)
                    payload = wps_media.get(image_id, b"")
                    refs.append(XlsxImageRef(
                        sheet=worksheet.title,
                        sheet_index=sheet_index,
                        row=int(cell.row),
                        col=int(cell.column),
                        order=0,
                        kind=XlsxImageKind.WPS_CELL,
                        payload=payload,
                        mime_type=(
                            (_detect_mime(payload) or "image/png")
                            if payload
                            else None
                        ),
                        image_id=image_id,
                        error=None if payload else "wps_image_id_not_found",
                    ))
                    continue

                image_match = _IMAGE_URL_RE.search(text)
                if image_match:
                    refs.append(XlsxImageRef(
                        sheet=worksheet.title,
                        sheet_index=sheet_index,
                        row=int(cell.row),
                        col=int(cell.column),
                        order=0,
                        kind=XlsxImageKind.REMOTE_URL,
                        raw_ref=image_match.group(1),
                        error="remote_image_not_loaded",
                    ))
                    continue

                refs.append(XlsxImageRef(
                    sheet=worksheet.title,
                    sheet_index=sheet_index,
                    row=int(cell.row),
                    col=int(cell.column),
                    order=0,
                    kind=XlsxImageKind.UNKNOWN,
                    raw_ref=text,
                    error="unsupported_image_function",
                ))

        return refs

    # ---------- 2. 过滤 / 去重 / 远程解析 ----------

    def should_recognize(
        self,
        ref: XlsxImageRef,
        state: XlsxImageState,
        options: Optional[XlsxParseOptions] = None,
    ) -> bool:
        """决定一张图片是否进入 OCR + VLM。"""
        options = options or XlsxParseOptions()

        enabled = (
            config.XLSX_IMAGE_OCR_VLM_ENABLED
            if options.enable_images is None
            else bool(options.enable_images)
        )
        if not enabled:
            ref.error = ref.error or "xlsx_image_disabled"
            return False

        if state.collected_count >= int(config.XLSX_IMAGE_MAX_COUNT):
            ref.error = "xlsx_image_count_exceeded"
            return False
        state.collected_count += 1

        if ref.kind == XlsxImageKind.REMOTE_URL and not ref.payload:
            allow_remote = (
                config.XLSX_IMAGE_ALLOW_REMOTE
                if options.allow_remote is None
                else bool(options.allow_remote)
            )
            if not allow_remote:
                ref.error = "remote_image_disabled"
                return False
            if state.remote_count >= int(config.XLSX_IMAGE_REMOTE_MAX_COUNT):
                ref.error = "remote_image_count_exceeded"
                return False
            state.remote_count += 1
            self._resolve_remote(ref)

        if not ref.payload:
            return False

        digest = hashlib.sha256(ref.payload).hexdigest()
        if config.XLSX_IMAGE_DEDUP_BY_HASH:
            if digest in state.seen_hashes:
                ref.error = "duplicated_image"
                return False
            state.seen_hashes.add(digest)

        side, area = _image_size(ref.payload)
        if side and side < int(config.XLSX_IMAGE_MIN_SIDE_PX):
            ref.error = "image_too_small_side"
            return False
        if area and area < int(config.XLSX_IMAGE_MIN_AREA_PX):
            ref.error = "image_too_small_area"
            return False

        return True

    def _source_ref(
        self,
        ref: XlsxImageRef,
    ) -> str:
        return f"{ref.sheet}!{_cell_name(ref)}"

    def _upload_ref(
        self,
        ref: XlsxImageRef,
        *,
        suffix: str,
        image_index: int,
    ) -> Dict[str, Any]:
        """上传 Excel 图片本体；失败策略沿用上传器现有语义。"""
        return image_uploader.upload_image(
            data=ref.payload,
            mime_type=ref.mime_type,
            filename=Path(f"xlsx_{image_index}{suffix}").name,
            source_type="xlsx_image",
            source_ref=self._source_ref(ref),
        )

    def _rollback_ref_or_raise(
        self,
        upload_meta: Dict[str, Any],
        ref: XlsxImageRef,
        recognize_error: BaseException,
    ) -> None:
        """回滚本次新建对象；删除失败时合并报错，避免异常被吞掉。"""
        if not config.IMAGE_ROLLBACK_ON_RECOGNIZE_FAILURE:
            return
        try:
            image_uploader.rollback_uploaded_image(
                upload_meta,
                document_id=image_uploader.get_upload_document_id(),
                source_type="xlsx_image",
                source_ref=self._source_ref(ref),
            )
        except ImageDeleteError as rollback_ex:
            raise RuntimeError(
                "Excel 图片识别失败且回滚删除失败: "
                f"sheet={ref.sheet}, cell={_cell_name(ref)}, "
                f"recognize_error={recognize_error}, "
                f"rollback_error={rollback_ex}"
            ) from rollback_ex


    def _resolve_remote(self, ref: XlsxImageRef) -> None:
        """远程图片默认关闭；开启后按大小、数量和超时限额下载。"""
        raw_ref = str(ref.raw_ref or "").strip()
        parsed = urlparse(raw_ref)
        if parsed.scheme.lower() not in ("http", "https"):
            ref.error = f"unsupported_remote_scheme:{parsed.scheme}"
            return

        max_bytes = int(config.XLSX_IMAGE_REMOTE_MAX_BYTES)
        timeout = int(config.XLSX_IMAGE_REMOTE_TIMEOUT)

        try:
            with requests.get(
                raw_ref,
                timeout=timeout,
                stream=True,
            ) as response:
                response.raise_for_status()
                chunks: List[bytes] = []
                total = 0
                for chunk in response.iter_content(chunk_size=64 * 1024):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        ref.error = "remote_image_too_large"
                        return
                    chunks.append(chunk)
                payload = b"".join(chunks)
                content_type = (
                    response.headers.get("Content-Type") or ""
                ).split(";")[0].strip()
        except Exception as ex:
            ref.error = f"remote_fetch_failed:{ex}"
            return

        if not payload:
            ref.error = "empty_remote_image"
            return

        header_mime = (
            content_type
            if content_type.lower().startswith("image/")
            else None
        )
        ref.payload = payload
        ref.mime_type = (
            content_type
            or header_mime
            or _guess_mime(Path(parsed.path).suffix)
            or "image/png"
        )
        ref.error = None

    # ---------- 3. OCR + VLM ----------

    def recognize(
        self,
        ref: XlsxImageRef,
        state: XlsxImageState,
        options: Optional[XlsxParseOptions] = None,
        source_path: str = "",
    ) -> List[Dict[str, Any]]:
        """把图片引用交给 img_service，并补齐 Excel 定位元数据。"""
        options = options or XlsxParseOptions()

        if not self.should_recognize(ref, state, options):
            logger.info(
                "Excel 图片跳过: sheet=%s cell=%s reason=%s",
                ref.sheet,
                _cell_name(ref),
                ref.error,
            )
            return []

        suffix = _safe_suffix(ref)
        upload_first = bool(config.IMAGE_UPLOAD_BEFORE_RECOGNIZE)
        image_index = state.image_index
        upload_meta: Dict[str, Any] = {}
        temp_path: Optional[str] = None

        try:
            if upload_first:
                upload_meta = self._upload_ref(
                    ref,
                    suffix=suffix,
                    image_index=image_index,
                )

            fd, temp_path = tempfile.mkstemp(suffix=suffix)
            with os.fdopen(fd, "wb") as handle:
                handle.write(ref.payload)

            prompt = (
                options.vlm_prompt
                or config.XLSX_IMAGE_VLM_PROMPT
                or None
            )
            if upload_first:
                recognized = image_recognizer.recognize_with_retry(
                    image_path=temp_path,
                    prompt=prompt,
                    source_type="xlsx_image",
                    source_ref=self._source_ref(ref),
                )
            else:
                recognized = image_recognizer.recognize(
                    image_path=temp_path,
                    prompt=prompt,
                )
                if not recognized:
                    ref.error = (
                        ref.error or "xlsx_image_recognize_empty"
                    )
                    return []
                upload_meta = self._upload_ref(
                    ref,
                    suffix=suffix,
                    image_index=image_index,
                )

            # 只有识别成功才推进序号，避免失败时留下空洞。
            state.image_index += 1
            public_upload_meta = image_uploader.public_image_upload_meta(
                upload_meta
            )

            for item in recognized:
                metadata = item.setdefault("metadata", {})

                # 表格类图片恢复 Image 语义，否则 chunking 会把它和正文混切。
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
                    "parser_engine": "partition_xlsx+ocr+vlm",
                    "xlsx_image_origin": ref.kind,
                    "xlsx_image_index": image_index,
                    "xlsx_sheet": ref.sheet,
                    "xlsx_sheet_index": ref.sheet_index,
                    "xlsx_row": ref.row,
                    "xlsx_col": ref.col,
                    "xlsx_image_id": ref.image_id,
                    "xlsx_image_bytes": len(ref.payload),
                    "xlsx_image_mime_type": ref.mime_type,
                    "xlsx_image_resolved": True,
                    "xlsx_image_error": None,
                    **public_upload_meta,
                })

                # 与 md_service 保持一致：ai-sys 优先读 metadata.caption。
                caption = str(
                    metadata.get("vlm_description") or ""
                ).strip()
                if not caption:
                    caption = next(
                        (
                            line.strip()
                            for line in str(item.get("text") or "").splitlines()
                            if line.strip()
                        ),
                        "",
                    )
                if caption:
                    metadata.setdefault("caption", caption)

                item.setdefault("doc_id", None)
                item.setdefault("parent_id", None)

            return recognized

        except Exception as ex:
            ref.error = f"xlsx_image_recognize_failed:{ex}"
            logger.warning(
                "Excel 图片 OCR/VLM 失败: sheet=%s cell=%s error=%s",
                ref.sheet,
                _cell_name(ref),
                ex,
            )
            if upload_first:
                self._rollback_ref_or_raise(upload_meta, ref, ex)
            raise

        finally:
            if temp_path and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass

    # ---------- 4. openpyxl 工具 ----------

    @staticmethod
    def _anchor_cell(image) -> Tuple[Optional[int], Optional[int]]:
        """取浮动图片左上角单元格；openpyxl 行列为 0 基，输出 1 基。"""
        anchor = getattr(image, "anchor", None)
        point = getattr(anchor, "_from", None)
        if point is None:
            return None, None
        try:
            return int(point.row) + 1, int(point.col) + 1
        except Exception:
            return None, None

    @staticmethod
    def _image_bytes(image) -> bytes:
        """兼容 openpyxl Image 的文件 ref、BytesIO 和内部 _data。"""
        ref = getattr(image, "ref", None)

        if isinstance(ref, (bytes, bytearray)):
            return bytes(ref)
        if isinstance(ref, io.BytesIO):
            return ref.getvalue()
        if isinstance(ref, (str, os.PathLike)):
            try:
                path = Path(ref)
                if path.is_file():
                    return path.read_bytes()
            except OSError:
                pass

        data = getattr(image, "_data", None)
        if callable(data):
            try:
                payload = data()
                if isinstance(payload, (bytes, bytearray)):
                    return bytes(payload)
            except Exception:
                pass

        return b""

    @staticmethod
    def _mime_for_image(image, payload: bytes) -> Optional[str]:
        fmt = str(getattr(image, "format", "") or "").lower()
        if fmt:
            normalized = "jpg" if fmt == "jpeg" else fmt
            guessed = _guess_mime(f".{normalized}")
            if guessed:
                return guessed
        detected = _detect_mime(payload)
        return detected or None

    # ---------- 5. WPS cellimages ----------

    @staticmethod
    def _load_wps_cell_images(excel_path: Path) -> Dict[str, bytes]:
        """解析 WPS DISPIMG ID -> 图片字节。"""
        result: Dict[str, bytes] = {}
        try:
            with zipfile.ZipFile(excel_path, "r") as archive:
                names = {
                    name.replace("\\", "/")
                    for name in archive.namelist()
                }
                if "xl/cellimages.xml" not in names:
                    return result
                rels_name = "xl/_rels/cellimages.xml.rels"
                if rels_name not in names:
                    logger.info("cellimages.xml 缺少 rels: %s", excel_path)
                    return result

                rid_to_target = _read_relationship_targets(
                    archive.read(rels_name)
                )
                root = ET.fromstring(
                    archive.read("xl/cellimages.xml")
                )

                for picture in _iter_by_local_name(root, "pic"):
                    image_id = ""
                    relationship_id = ""

                    for node in picture.iter():
                        local = _local_name(node.tag)
                        if local == "cNvPr" and not image_id:
                            image_id = str(node.attrib.get("name") or "")
                        if local == "blip" and not relationship_id:
                            for key, value in node.attrib.items():
                                if key.endswith("}embed"):
                                    relationship_id = value
                                    break

                    if not image_id or not relationship_id:
                        continue

                    target = rid_to_target.get(relationship_id)
                    media_name = _resolve_media_part(target, names)
                    if not media_name:
                        continue

                    data = archive.read(media_name)
                    if data:
                        result[image_id] = data

        except Exception as ex:
            logger.warning(
                "解析 WPS cellimages 失败: %s, error=%s",
                excel_path,
                ex,
            )

        return result


def _read_relationship_targets(xml_bytes: bytes) -> Dict[str, str]:
    """读取 Relationship Id -> Target，属性顺序无关。"""
    result: Dict[str, str] = {}
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return result

    for node in _iter_by_local_name(root, "Relationship"):
        relation_id = str(node.attrib.get("Id") or "")
        target = str(node.attrib.get("Target") or "")
        if relation_id and target:
            result[relation_id] = target
    return result


def _iter_by_local_name(root: ET.Element, local_name: str) -> Iterable[ET.Element]:
    """按 local name 遍历，忽略命名空间 URI 的版本差异。"""
    for node in root.iter():
        if _local_name(node.tag) == local_name:
            yield node


def _local_name(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[-1]
    return tag


def _resolve_media_part(
    target: str,
    names: set,
) -> Optional[str]:
    """把 WPS rels Target 解析成 ZIP 中的 media part。"""
    if not target:
        return None

    normalized_target = target.replace("\\", "/")
    if normalized_target.startswith("/"):
        candidates = [normalized_target.lstrip("/")]
    else:
        candidates = [
            posixpath.normpath(
                str(PurePosixPath("xl") / normalized_target)
            ),
            posixpath.normpath(
                str(
                    PurePosixPath("xl")
                    / normalized_target.replace("../", "")
                )
            ),
        ]

    for candidate in candidates:
        if candidate in names:
            return candidate
    return None


def _cell_name(ref: XlsxImageRef) -> str:
    if ref.row is None or ref.col is None:
        return "-"
    try:
        from openpyxl.utils import get_column_letter
        return f"{get_column_letter(ref.col)}{ref.row}"
    except Exception:
        return f"r={ref.row},c={ref.col}"


def _safe_suffix(ref: XlsxImageRef) -> str:
    ext = _extension_for_mime(ref.mime_type)
    if ext:
        return ext
    if ref.raw_ref:
        suffix = Path(urlparse(ref.raw_ref).path).suffix.lower()
        if suffix in _MIME_BY_EXT:
            return suffix
    return ".png"


def _extension_for_mime(mime_type: Optional[str]) -> Optional[str]:
    normalized = str(mime_type or "").split(";")[0].strip().lower()
    reverse = {
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/gif": ".gif",
        "image/webp": ".webp",
        "image/bmp": ".bmp",
        "image/tiff": ".tiff",
        "image/emf": ".emf",
        "image/wmf": ".wmf",
    }
    return reverse.get(normalized)


def _guess_mime(suffix: str) -> Optional[str]:
    return _MIME_BY_EXT.get(str(suffix or "").lower())


def _detect_mime(payload: bytes) -> Optional[str]:
    if payload.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if payload.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if payload.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if payload.startswith(b"BM"):
        return "image/bmp"
    if payload.startswith((b"II*\x00", b"MM\x00*")):
        return "image/tiff"
    if payload.startswith(b"RIFF") and payload[8:12] == b"WEBP":
        return "image/webp"
    return None


def _image_size(payload: bytes) -> Tuple[Optional[int], Optional[int]]:
    """用 Pillow 获取最小边长和像素面积；失败时不参与尺寸过滤。"""
    try:
        from PIL import Image

        with Image.open(io.BytesIO(payload)) as image:
            width, height = image.size
        return min(width, height), width * height
    except Exception:
        return None, None
