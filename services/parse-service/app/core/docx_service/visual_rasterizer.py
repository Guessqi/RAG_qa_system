"""DOCX 内嵌 EMF/WMF 局部栅格化。

只处理单张图片 blob，不把整份 DOCX 转 PDF。
"""

from __future__ import annotations

import io
import logging
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional, Sequence, Tuple

from PIL import Image

from app.core.utils import config

from .exceptions import DocxVisualRasterError

logger = logging.getLogger(__name__)

VECTOR_SUFFIXES = {".emf", ".wmf"}
VECTOR_MIME_TYPES = {
    "image/x-emf",
    "image/emf",
    "image/x-wmf",
    "image/wmf",
    "application/x-emf",
    "application/x-wmf",
}


@dataclass(frozen=True)
class PreparedDocxImage:
    """上传与识别共同使用的最终图片资产。"""

    data: bytes
    mime_type: str
    filename: str
    suffix: str
    source_suffix: str
    converted: bool
    width: int = 0
    height: int = 0
    converter: str = ""


@dataclass(frozen=True)
class _RasterizedPng:
    data: bytes
    width: int
    height: int
    converter: str


def _is_emf_blob(blob: bytes) -> bool:
    return (
        len(blob) >= 44
        and blob[:4] == b"\x01\x00\x00\x00"
        and blob[40:44] == b" EMF"
    )


def _is_wmf_blob(blob: bytes) -> bool:
    return len(blob) >= 4 and blob[:4] == b"\xd7\xcd\xc6\x9a"


def _raster_format(blob: bytes) -> Optional[Tuple[str, str]]:
    """返回真实位图 MIME 与后缀；不是已知位图时返回 None。"""
    if blob.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", ".png"
    if blob.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", ".jpg"
    if blob.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif", ".gif"
    if blob.startswith(b"BM"):
        return "image/bmp", ".bmp"
    if blob.startswith((b"II*\x00", b"MM\x00*")):
        return "image/tiff", ".tif"
    if len(blob) >= 12 and blob.startswith(b"RIFF") and blob[8:12] == b"WEBP":
        return "image/webp", ".webp"
    return None


def is_docx_vector_image(ref: Dict[str, Any]) -> bool:
    """判断 ref 是否是 EMF/WMF，文件头优先于错误后缀。"""
    part_name = str(ref.get("part_name") or "")
    content_type = str(ref.get("content_type") or "").strip().lower()
    blob = ref.get("blob") or b""
    suffix = Path(part_name).suffix.lower()

    # 错误扩展名/MIME 不应把真实位图送去 ImageMagick/LibreOffice。
    if _raster_format(blob) is not None:
        return False

    return (
        _is_emf_blob(blob)
        or _is_wmf_blob(blob)
        or suffix in VECTOR_SUFFIXES
        or content_type in VECTOR_MIME_TYPES
    )


def _vector_suffix(
    blob: bytes,
    fallback: str,
    *,
    content_type: str = "",
) -> str:
    if _is_emf_blob(blob):
        return ".emf"
    if _is_wmf_blob(blob):
        return ".wmf"
    if content_type in {"image/x-wmf", "image/wmf", "application/x-wmf"}:
        return ".wmf"
    return fallback if fallback in VECTOR_SUFFIXES else ".emf"


def prepare_docx_image(ref: Dict[str, Any]) -> PreparedDocxImage:
    """准备普通位图或局部栅格化后的矢量图片。"""
    blob = ref.get("blob") or b""
    if not blob:
        raise DocxVisualRasterError(
            f"DOCX 图片内容为空: part={ref.get('part_name')}"
        )

    part_name = str(ref.get("part_name") or "docx_image.bin")
    suffix = Path(part_name).suffix.lower() or ".bin"

    raster_format = _raster_format(blob)
    is_vector_ref = (
        suffix in VECTOR_SUFFIXES
        or str(ref.get("content_type") or "").strip().lower() in VECTOR_MIME_TYPES
    )
    if not is_docx_vector_image(ref):
        effective_mime, effective_suffix = (raster_format or (None, None))
        if effective_mime and is_vector_ref:
            # 关系声明错误，但文件头是真实位图，按实际格式交给上传/OCR。
            mime_type = effective_mime
            suffix = effective_suffix
            filename = f"{Path(part_name).stem}{suffix}"
        else:
            mime_type = str(ref.get("content_type") or "")
            filename = Path(part_name).name
        return PreparedDocxImage(
            data=blob,
            mime_type=mime_type,
            filename=filename,
            suffix=suffix,
            source_suffix=Path(part_name).suffix.lower() or ".bin",
            converted=False,
        )

    if not config.DOCX_VECTOR_RASTER_ENABLED:
        raise DocxVisualRasterError(
            "DOCX 矢量图片栅格化已关闭，禁止把 EMF/WMF 原样送 OCR: "
            f"part={part_name}"
        )

    source_suffix = _vector_suffix(
        blob,
        suffix,
        content_type=str(ref.get("content_type") or "").strip().lower(),
    )
    rasterized = _rasterize_vector(blob, source_suffix)
    return PreparedDocxImage(
        data=rasterized.data,
        mime_type="image/png",
        filename=f"{Path(part_name).stem or 'docx_image'}.png",
        suffix=".png",
        source_suffix=source_suffix,
        converted=True,
        width=rasterized.width,
        height=rasterized.height,
        converter=rasterized.converter,
    )


def _rasterize_vector(blob: bytes, source_suffix: str) -> _RasterizedPng:
    backend = str(config.DOCX_VECTOR_RASTER_BACKEND or "auto").strip().lower()
    errors = []

    if backend in {"auto", "imagemagick"}:
        try:
            raw = _convert_with_imagemagick(blob, source_suffix)
            return _normalize_png(
                raw,
                converter="imagemagick",
                source_suffix=source_suffix,
            )
        except Exception as ex:
            errors.append(f"imagemagick={ex}")
            if backend == "imagemagick":
                raise DocxVisualRasterError("; ".join(errors)) from ex

    if backend in {"auto", "libreoffice"}:
        try:
            raw = _convert_with_libreoffice(blob, source_suffix)
            return _normalize_png(
                raw,
                converter="libreoffice-draw",
                source_suffix=source_suffix,
            )
        except Exception as ex:
            errors.append(f"libreoffice={ex}")
            if backend == "libreoffice":
                raise DocxVisualRasterError("; ".join(errors)) from ex

    if backend not in {"auto", "imagemagick", "libreoffice"}:
        errors.append(f"unsupported_backend={backend}")

    raise DocxVisualRasterError(
        "DOCX 矢量图片局部栅格化失败: "
        f"source={source_suffix}, " + "; ".join(errors)
    )


def _find_imagemagick() -> Optional[Sequence[str]]:
    magick = shutil.which("magick")
    if magick:
        return [magick]

    if os.name != "nt":
        for candidate in ("/usr/bin/convert", "/usr/local/bin/convert"):
            if os.path.isfile(candidate):
                return [candidate]
    return None


def _convert_with_imagemagick(blob: bytes, source_suffix: str) -> bytes:
    command_prefix = _find_imagemagick()
    if not command_prefix:
        raise DocxVisualRasterError("未找到 ImageMagick convert/magick")

    with tempfile.TemporaryDirectory(prefix="docx_vector_im_") as temp_dir:
        root = Path(temp_dir)
        source = root / f"input{source_suffix}"
        output = root / "output.png"
        source.write_bytes(blob)

        command = [
            *command_prefix,
            "-background", "white",
            "-alpha", "remove",
            "-alpha", "off",
            str(source),
            str(output),
        ]
        _run_converter(
            command,
            timeout=int(config.DOCX_VECTOR_RASTER_TIMEOUT),
        )
        if not output.is_file() or output.stat().st_size <= 0:
            raise DocxVisualRasterError("ImageMagick 未生成有效 PNG")
        return output.read_bytes()


def _find_libreoffice() -> str:
    from app.core.utils.libreoffice import find_libreoffice

    return find_libreoffice()


def _convert_with_libreoffice(blob: bytes, source_suffix: str) -> bytes:
    soffice = _find_libreoffice()
    timeout = max(1, int(config.DOCX_VECTOR_RASTER_TIMEOUT))
    errors = []

    with tempfile.TemporaryDirectory(prefix="docx_vector_lo_") as temp_dir:
        root = Path(temp_dir)
        source = root / f"input{source_suffix}"
        source.write_bytes(blob)

        for target in ("png:draw_png_Export", "png"):
            attempt_dir = root / f"attempt_{len(errors) + 1}"
            output_dir = attempt_dir / "output"
            profile_dir = attempt_dir / "profile"
            output_dir.mkdir(parents=True, exist_ok=True)
            profile_dir.mkdir(parents=True, exist_ok=True)

            command = [
                soffice,
                f"-env:UserInstallation={profile_dir.resolve().as_uri()}",
                "--headless",
                "--nologo",
                "--nodefault",
                "--nofirststartwizard",
                "--norestore",
                "--convert-to", target,
                "--outdir", str(output_dir),
                str(source),
            ]
            try:
                _run_converter(command, timeout=timeout)
                outputs = sorted(output_dir.glob("*.png"))
                if outputs and outputs[0].stat().st_size > 0:
                    return outputs[0].read_bytes()
                errors.append(f"{target}=未生成 PNG")
            except Exception as ex:
                errors.append(f"{target}={ex}")

    raise DocxVisualRasterError("; ".join(errors))


def _run_converter(command: Sequence[str], *, timeout: int) -> None:
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            timeout=max(1, int(timeout)),
            check=False,
        )
    except subprocess.TimeoutExpired as ex:
        raise DocxVisualRasterError(f"转换超时: {timeout}s") from ex
    except OSError as ex:
        raise DocxVisualRasterError(f"无法启动转换器: {command[0]}") from ex

    if result.returncode != 0:
        detail = _decode_output(result.stderr) or _decode_output(result.stdout)
        raise DocxVisualRasterError(
            f"转换器返回码 {result.returncode}: {detail or '无错误详情'}"
        )


def _decode_output(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace").strip()[:1000]
    return str(value).strip()[:1000]


def _normalize_png(
    raw: bytes,
    *,
    converter: str,
    source_suffix: str,
) -> _RasterizedPng:
    if not raw:
        raise DocxVisualRasterError("转换器返回空 PNG")

    try:
        with Image.open(io.BytesIO(raw)) as image:
            image.load()
            width, height = int(image.width), int(image.height)
            if width <= 0 or height <= 0:
                raise DocxVisualRasterError("PNG 尺寸非法")

            max_side = max(1, int(config.DOCX_VECTOR_RASTER_MAX_SIDE))
            long_side = max(width, height)
            if long_side > max_side:
                ratio = max_side / float(long_side)
                new_size = (
                    max(1, int(width * ratio)),
                    max(1, int(height * ratio)),
                )
                image = image.resize(new_size, Image.Resampling.LANCZOS)
                width, height = new_size

            rgb = _flatten_to_rgb(image)
            output = io.BytesIO()
            rgb.save(output, format="PNG")
    except DocxVisualRasterError:
        raise
    except Exception as ex:
        raise DocxVisualRasterError(f"PNG 校验失败: {ex}") from ex

    logger.info(
        "DOCX 矢量图片栅格化完成: source=%s, converter=%s, size=%sx%s",
        source_suffix,
        converter,
        width,
        height,
    )
    return _RasterizedPng(
        data=output.getvalue(),
        width=width,
        height=height,
        converter=converter,
    )


def _flatten_to_rgb(image: Image.Image) -> Image.Image:
    if image.mode in {"RGBA", "LA"} or "transparency" in image.info:
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return image.convert("RGB")


__all__ = [
    "PreparedDocxImage",
    "is_docx_vector_image",
    "prepare_docx_image",
]

