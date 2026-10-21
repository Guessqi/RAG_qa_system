"""DOCX 原生解析、图片识别与结果校验的统一入口。"""

import logging
from typing import Any, Dict, Optional

from app.core.utils import config

from .images import DocxImageProcessor
from .models import (
    DocxParseOptions,
    DocxParseOutcome,
    FallbackReason,
    ImageState,
)
from .exceptions import (
    DocxEmbeddedObjectError,
    DocxEmbeddedObjectUnsupportedError,
    DocxImageError,
    DocxNativeError,
    DocxVisualUnsupportedError,
)
from .native_parser import DocxNativeParser
from .validators import DocxResultValidator

logger = logging.getLogger(__name__)


class DocxService:
    """DOCX 原生解析、图片识别和结果校验的统一入口。

    依赖全部可注入，便于单元测试替换为假实现。
    """

    def __init__(
        self,
        native_parser=None,
        image_processor=None,
        validator=None,
    ):
        """初始化服务包内部依赖。"""
        self._native_parser = native_parser or DocxNativeParser()
        self._image_processor = image_processor or DocxImageProcessor()
        self._validator = validator or DocxResultValidator()

    def parse(
        self,
        docx_path: str,
        options: Optional[DocxParseOptions] = None,
    ) -> DocxParseOutcome:
        """解析 DOCX，返回元素与是否需要 PDF 兜底。"""
        options = options or DocxParseOptions()

        enable_native = (
            config.DOCX_NATIVE_PARSE_ENABLED
            if options.enable_native is None
            else bool(options.enable_native)
        )
        if not enable_native:
            return DocxParseOutcome(
                items=[],
                needs_pdf_fallback=True,
                fallback_reason=FallbackReason.DISABLED,
            )

        image_state = ImageState()

        try:
            items = self._native_parser.parse(
                docx_path,
                image_processor=self._image_processor,
                image_state=image_state,
                options=options,
            )
        except DocxImageError:
            # 图片 OCR/VLM/上传失败禁止转 PDF，直接失败。
            raise
        except DocxEmbeddedObjectUnsupportedError as ex:
            # 内嵌对象类型不支持；FAIL_FAST=false 时允许 PDF 兜底。
            if config.DOCX_EMBEDDED_FAIL_FAST:
                raise
            return DocxParseOutcome(
                items=[],
                needs_pdf_fallback=True,
                fallback_reason=(
                    f"{FallbackReason.EMBEDDED_UNSUPPORTED}: {ex}"
                ),
            )
        except DocxEmbeddedObjectError as ex:
            # 内嵌对象解析/预览图/上传失败；FAIL_FAST=false 时允许 PDF 兜底。
            if config.DOCX_EMBEDDED_FAIL_FAST:
                raise
            return DocxParseOutcome(
                items=[],
                needs_pdf_fallback=True,
                fallback_reason=(
                    f"{FallbackReason.EMBEDDED_FAILED}: {ex}"
                ),
            )
        except DocxVisualUnsupportedError as ex:
            # 原生解析器无法提取图形，属于结构能力不足，允许 PDF 兜底。
            return DocxParseOutcome(
                items=[],
                needs_pdf_fallback=True,
                fallback_reason=f"{FallbackReason.VISUAL_UNSUPPORTED}: {ex}",
            )
        except DocxNativeError as ex:
            return DocxParseOutcome(
                items=[],
                needs_pdf_fallback=True,
                fallback_reason=f"{FallbackReason.EXCEPTION}: {ex}",
            )
        except Exception as ex:
            return DocxParseOutcome(
                items=[],
                needs_pdf_fallback=True,
                fallback_reason=f"{FallbackReason.EXCEPTION}: {ex}",
            )

        reason = self._validator.validate(
            items,
            image_state=image_state,
            min_text_chars=options.min_text_chars,
        )
        if reason:
            logger.warning(
                "DOCX 原生解析结果不可用，转 PDF 兜底: %s, 原因=%s",
                docx_path,
                reason,
            )
            return DocxParseOutcome(
                items=items,
                needs_pdf_fallback=True,
                fallback_reason=reason,
            )

        logger.info(
            "DOCX 服务包解析完成: %s, 元素数=%s, 图片出现位置=%s, "
            "图片资产=%s, 长文档=%s",
            docx_path,
            len(items),
            image_state.image_index,
            image_state.image_asset_count,
            getattr(self._native_parser, "last_long_doc_mode", False),
        )
        return DocxParseOutcome(
            items=items,
            needs_pdf_fallback=False,
            stats={
                "element_count": len(items),
                "image_count": image_state.image_index,
                "image_asset_count": image_state.image_asset_count,
                "unresolved_visual_count": image_state.unresolved_visual_count,
                "long_doc_mode": getattr(
                    self._native_parser, "last_long_doc_mode", False
                ),
            },
        )
