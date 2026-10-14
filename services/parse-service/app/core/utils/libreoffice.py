

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from app.core.utils import config

"""LibreOffice 通用转换工具。

本模块是唯一负责查找 LibreOffice、启动转换进程、重试和清理临时目录的位置。
Word 和 Excel 服务只传入源文件路径，并使用返回的临时转换结果。
"""


logger = logging.getLogger(__name__)

_WORD_SUFFIXES = {".doc", ".docx"}
_DOC_TO_DOCX_SUFFIXES = {".doc"}
_EXCEL_SUFFIXES = {".xls", ".xlsb", ".xlsm", ".ods", ".et", ".xlsx"}
_CONVERTIBLE_EXCEL_SUFFIXES = {".xls", ".xlsb", ".ods", ".et"}
_PRESENTATION_SUFFIXES = {".ppt", ".pptx"}
_PPT_TO_PPTX_SUFFIXES = {".ppt"}

_XLS_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_ZIP_MAGIC = b"PK\x03\x04"

_TEMP_DIR_PREFIX = "libreoffice_convert_"
_SAFE_TEMP_DIR_PREFIXES = (
    _TEMP_DIR_PREFIX,
    "office_to_",
    "excel_normalize_",
)

_SUPPORTED_TARGETS = {
    "pdf": _WORD_SUFFIXES,
    "docx": _DOC_TO_DOCX_SUFFIXES,
    "xlsx": _EXCEL_SUFFIXES,
    "pptx": _PPT_TO_PPTX_SUFFIXES,
}


@dataclass(frozen=True)
class NormalizedExcel:
    """可传给 partition_xlsx 的归一化结果。"""

    path: str
    original_path: str
    converted: bool = False


@dataclass(frozen=True)
class NormalizedPresentation:
    """可传给 PptxParser 的演示文稿归一化结果。"""

    path: str
    original_path: str
    converted: bool = False


def _read_magic(path: Path) -> bytes:
    with path.open("rb") as handle:
        return handle.read(8)


def needs_excel_conversion(excel_path: str) -> bool:
    """判断 Excel 文件是否需要先转换成 .xlsx。"""

    path = Path(excel_path)
    magic = _read_magic(path)

    if magic.startswith(_ZIP_MAGIC):
        return path.suffix.lower() != ".xlsx"

    if magic.startswith(_XLS_MAGIC):
        return True

    return path.suffix.lower() in _CONVERTIBLE_EXCEL_SUFFIXES


# 兼容旧 Excel 转换器名称。
needs_conversion = needs_excel_conversion


def find_libreoffice(configured_path: Optional[str] = None) -> str:
    """按配置、PATH、常见安装目录的顺序查找 LibreOffice。"""

    candidates = []

    configured = (
        configured_path
        if configured_path is not None
        else config.LIBREOFFICE_PATH
    )
    configured = str(configured or "").strip()
    if configured:
        candidates.append(Path(configured))

    path_command = shutil.which("soffice")
    if path_command:
        candidates.append(Path(path_command))

    if os.name == "nt":
        program_files = Path(
            os.environ.get("ProgramFiles", r"C:\Program Files")
        )
        program_files_x86 = Path(
            os.environ.get(
                "ProgramFiles(x86)",
                r"C:\Program Files (x86)",
            )
        )
        candidates.extend(
            [
                program_files
                / "LibreOffice"
                / "program"
                / "soffice.exe",
                program_files_x86
                / "LibreOffice"
                / "program"
                / "soffice.exe",
            ]
        )
    else:
        candidates.extend(
            [
                Path("/usr/bin/soffice"),
                Path("/usr/local/bin/soffice"),
                Path("/usr/lib/libreoffice/program/soffice"),
                Path("/opt/libreoffice/program/soffice"),
                Path("/opt/libreoffice25.2/program/soffice"),
                Path("/Applications/LibreOffice.app/Contents/MacOS/soffice"),
            ]
        )

    for candidate in candidates:
        try:
            if candidate.is_file():
                return str(candidate.resolve())
        except OSError:
            logger.warning(
                "检查 LibreOffice 候选路径失败: %s",
                candidate,
                exc_info=True,
            )

    command = shutil.which("libreoffice")
    if command:
        return str(Path(command).resolve())

    raise RuntimeError(
        "未找到 LibreOffice。请安装 LibreOffice，"
        "或通过 LIBREOFFICE_PATH 指定 soffice 可执行文件。"
    )


# 兼容旧 Excel 转换器名称。
find_soffice = find_libreoffice


class LibreOfficeConverter:
    """通过独立 LibreOffice profile 转换 Office 文档。"""

    def __init__(
        self,
        soffice_path: Optional[str] = None,
        timeout: Optional[int] = None,
        max_attempts: Optional[int] = None,
        retry_delay_seconds: Optional[float] = None,
    ) -> None:
        self._configured_soffice_path = (
            soffice_path
            if soffice_path is not None
            else config.LIBREOFFICE_PATH
        )
        self._timeout = (
            timeout
            if timeout is not None
            else config.LIBREOFFICE_TIMEOUT
        )
        self._max_attempts = (
            max_attempts
            if max_attempts is not None
            else config.LIBREOFFICE_MAX_ATTEMPTS
        )
        self._retry_delay_seconds = (
            retry_delay_seconds
            if retry_delay_seconds is not None
            else config.LIBREOFFICE_RETRY_DELAY_SECONDS
        )

    def convert_to_pdf(self, source_path: str) -> str:
        """把 .doc/.docx 转成 PDF。"""

        return self.convert(source_path, "pdf")

    def convert_doc_to_docx(self, source_path: str) -> str:
        """把 .doc 转成 .docx。"""

        return self.convert(source_path, "docx")

    def convert_to_xlsx(self, source_path: str) -> str:
        """把旧版 Excel 格式转成 .xlsx。"""

        return self.convert(source_path, "xlsx")

    def convert_to_pptx(self, source_path: str) -> str:
        """把 .ppt 转成 .pptx。"""

        return self.convert(source_path, "pptx")

    def convert(self, source_path: str, target_format: str) -> str:
        """执行转换并返回 output/source.<target>。

        调用方使用完成后必须把返回值传给 cleanup()。
        """

        source = Path(source_path).resolve()
        target = str(target_format or "").strip().lower()

        if not source.is_file():
            raise RuntimeError(f"Office 源文件不存在: {source}")

        allowed_suffixes = _SUPPORTED_TARGETS.get(target)
        if allowed_suffixes is None:
            raise RuntimeError(
                f"不支持的 LibreOffice 目标格式: {target}"
            )

        suffix = source.suffix.lower()
        if suffix not in allowed_suffixes:
            raise RuntimeError(
                f"LibreOffice 目标格式 {target} 不支持源文件类型: {suffix}"
            )

        soffice = find_libreoffice(self._configured_soffice_path)
        temp_dir: Optional[Path] = None

        try:
            temp_dir = Path(tempfile.mkdtemp(prefix=_TEMP_DIR_PREFIX))
            input_path = temp_dir / f"source{suffix}"
            output_dir = temp_dir / "output"
            output_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, input_path)

            max_attempts = max(1, int(self._max_attempts))
            timeout = max(1, int(self._timeout))
            retry_delay = max(0.0, float(self._retry_delay_seconds))
            last_error = "LibreOffice 未生成转换结果"

            for attempt in range(1, max_attempts + 1):
                output_path = output_dir / f"source.{target}"
                output_path.unlink(missing_ok=True)

                profile_dir = temp_dir / f"libreoffice-profile-{attempt}"
                profile_dir.mkdir(parents=True, exist_ok=True)

                command = [
                    soffice,
                    f"-env:UserInstallation={profile_dir.resolve().as_uri()}",
                    "--headless",
                    "--nologo",
                    "--nodefault",
                    "--nofirststartwizard",
                    "--norestore",
                    "--convert-to",
                    target,
                    "--outdir",
                    str(output_dir),
                    str(input_path),
                ]

                try:
                    result = subprocess.run(
                        command,
                        capture_output=True,
                        timeout=timeout,
                        check=False,
                    )
                except subprocess.TimeoutExpired:
                    last_error = (
                        f"LibreOffice 转换 {target} 超时，"
                        f"超过 {timeout} 秒"
                    )
                    logger.warning(
                        "%s（第 %s/%s 次）",
                        last_error,
                        attempt,
                        max_attempts,
                    )
                    if attempt < max_attempts:
                        time.sleep(retry_delay * attempt)
                    continue
                except OSError as exc:
                    raise RuntimeError(
                        f"无法启动 LibreOffice: {soffice}"
                    ) from exc

                if (
                    result.returncode == 0
                    and output_path.is_file()
                    and output_path.stat().st_size > 0
                ):
                    logger.info(
                        "LibreOffice 转换成功: target=%s, source=%s, output=%s",
                        target,
                        source,
                        output_path,
                    )
                    return str(output_path.resolve())

                detail = (
                    self._decode_output(result.stderr)
                    or self._decode_output(result.stdout)
                    or "LibreOffice 未返回错误详情"
                )
                if result.returncode != 0:
                    last_error = (
                        f"LibreOffice 转换 {target} 失败，"
                        f"返回码 {result.returncode}: {detail}"
                    )
                elif not output_path.is_file():
                    last_error = (
                        f"LibreOffice 未生成 source.{target}: {detail}"
                    )
                else:
                    last_error = (
                        f"LibreOffice 生成了空 source.{target}"
                    )

                logger.warning(
                    "%s（第 %s/%s 次）",
                    last_error,
                    attempt,
                    max_attempts,
                )
                if attempt < max_attempts:
                    time.sleep(retry_delay * attempt)

            raise RuntimeError(last_error)

        except Exception:
            self._remove_conversion_dir(temp_dir)
            raise

    def cleanup(self, converted_path: Optional[str]) -> None:
        """只清理本模块创建的临时转换目录。"""

        if not converted_path:
            return

        try:
            converted = Path(converted_path)

            if converted.parent.name != "output":
                logger.warning(
                    "拒绝清理非预期转换产物: %s",
                    converted_path,
                )
                return

            if converted.name != f"source{converted.suffix.lower()}":
                logger.warning(
                    "拒绝清理非 source.* 转换产物: %s",
                    converted_path,
                )
                return

            temp_dir = converted.parent.parent
            if not temp_dir.name.startswith(_SAFE_TEMP_DIR_PREFIXES):
                logger.warning(
                    "拒绝清理非预期转换目录: %s",
                    temp_dir,
                )
                return

            shutil.rmtree(temp_dir, ignore_errors=True)

        except Exception:
            logger.warning(
                "清理转换产物失败: %s",
                converted_path,
                exc_info=True,
            )

    @staticmethod
    def _decode_output(value: object) -> str:
        if value is None:
            return ""
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="replace").strip()
        return str(value).strip()

    @staticmethod
    def _remove_conversion_dir(temp_dir: Optional[Path]) -> None:
        if temp_dir is None:
            return

        try:
            shutil.rmtree(temp_dir, ignore_errors=True)
        except Exception:
            logger.warning(
                "清理 Office 转换目录失败: %s",
                temp_dir,
                exc_info=True,
            )


@contextmanager
def normalize_excel_path(excel_path: str) -> Iterator[NormalizedExcel]:
    """返回可交给 partition_xlsx 的路径，并在退出时清理临时文件。"""

    source_path = Path(excel_path)
    if not needs_excel_conversion(excel_path):
        yield NormalizedExcel(
            path=str(source_path),
            original_path=str(source_path),
            converted=False,
        )
        return

    converter = LibreOfficeConverter()
    converted_path: Optional[str] = None

    try:
        converted_path = converter.convert_to_xlsx(str(source_path))
    except Exception as exc:
        raise ValueError(
            "Legacy Excel conversion failed. Install LibreOffice or "
            f"convert the file to .xlsx first: {excel_path}"
        ) from exc

    try:
        yield NormalizedExcel(
            path=converted_path,
            original_path=str(source_path),
            converted=True,
        )
    finally:
        converter.cleanup(converted_path)


def needs_presentation_conversion(presentation_path: str) -> bool:
    """判断演示文稿是否需要先转换为 .pptx。"""

    path = Path(presentation_path)
    magic = _read_magic(path)
    suffix = path.suffix.lower()

    if suffix == ".pptx" and magic.startswith(_ZIP_MAGIC):
        return False
    return suffix in _PPT_TO_PPTX_SUFFIXES


@contextmanager
def normalize_ppt_path(
    presentation_path: str,
) -> Iterator[NormalizedPresentation]:
    """返回可交给 python-pptx 的路径，并在退出时清理临时文件。"""

    source_path = Path(presentation_path)
    if not needs_presentation_conversion(presentation_path):
        yield NormalizedPresentation(
            path=str(source_path),
            original_path=str(source_path),
            converted=False,
        )
        return

    converter = LibreOfficeConverter()
    converted_path: Optional[str] = None

    try:
        converted_path = converter.convert_to_pptx(str(source_path))
    except Exception as exc:
        raise ValueError(
            "Legacy Presentation conversion failed. Install LibreOffice "
            "Impress or convert the file to .pptx first: "
            f"{presentation_path}"
        ) from exc

    try:
        yield NormalizedPresentation(
            path=converted_path,
            original_path=str(source_path),
            converted=True,
        )
    finally:
        converter.cleanup(converted_path)
