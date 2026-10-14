from __future__ import annotations

import io
import logging
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

from PIL import Image

logger = logging.getLogger(__name__)

_RASTER_EXT = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"}
_VECTOR_EXT = {".wmf", ".emf", ".svg"}


def rasterize_media_bytes(
    name: str,
    data: bytes,
    *,
    allow_vector: bool = True,
) -> Optional[bytes]:
    """把图片字节转为 PNG；矢量图交给 ImageMagick。"""
    suffix = Path(name).suffix.lower()

    if suffix in _RASTER_EXT:
        try:
            with Image.open(io.BytesIO(data)) as image:
                if image.mode not in ("RGB", "L"):
                    image = image.convert("RGB")
                output = io.BytesIO()
                image.save(output, format="PNG")
                return output.getvalue()
        except Exception as exc:
            logger.warning("Pillow 栅格化失败: %s, error=%s", name, exc)

    if not allow_vector and suffix in _VECTOR_EXT:
        return None

    if suffix in _VECTOR_EXT or suffix in _RASTER_EXT:
        return _rasterize_with_imagemagick(data, suffix or ".bin")

    return _rasterize_with_imagemagick(data, suffix or ".bin")


def _rasterize_with_imagemagick(data: bytes, suffix: str) -> Optional[bytes]:
    convert = _find_convert()
    if not convert:
        return None

    with tempfile.TemporaryDirectory() as temp_dir:
        src = Path(temp_dir) / f"input{suffix}"
        dst = Path(temp_dir) / "output.png"
        src.write_bytes(data)

        try:
            result = subprocess.run(
                [convert, str(src), str(dst)],
                capture_output=True,
                timeout=60,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning("ImageMagick 执行失败: %s", exc)
            return None

        if result.returncode != 0 or not dst.is_file():
            logger.warning(
                "ImageMagick 返回失败: code=%s, stderr=%s",
                result.returncode,
                result.stderr.decode("utf-8", errors="ignore"),
            )
            return None

        return dst.read_bytes()


def _find_convert() -> Optional[str]:
    for candidate in ("/usr/bin/convert", "/usr/local/bin/convert"):
        if os.path.isfile(candidate):
            return candidate
    return None
