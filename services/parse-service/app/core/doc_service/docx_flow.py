import logging
from typing import Any, Dict, List

from app.core.docx_service import (
    DocxImageError,
    DocxParseError,
    DocxParseOutcome,
    DocxService,
)

from .pdf_fallback import PdfFallback


logger = logging.getLogger(__name__)


class DocxFlow:
    """DOCX 可解析时只走原生解析；无法分析时转 PDF。"""

    def __init__(
        self,
        docx_service: DocxService,
        pdf_fallback: PdfFallback,
    ) -> None:
        self._docx_service = docx_service
        self._pdf_fallback = pdf_fallback

    def parse_native(self, docx_path: str) -> DocxParseOutcome:
        """执行 DOCX 原生解析，返回内部结果。"""
        return self._docx_service.parse(docx_path)

    def parse(self, docx_path: str) -> List[Dict[str, Any]]:
        try:
            outcome = self.parse_native(docx_path)
        except DocxImageError as ex:
            logger.error(
                "DOCX 图片识别失败，禁止转 PDF: %s, error=%s",
                docx_path,
                ex,
            )
            raise DocxParseError(
                f"DOCX 图片识别失败，未启用 PDF 兜底: {ex}"
            ) from ex

        if not outcome.needs_pdf_fallback:
            logger.info(
                "DOCX 原生解析完成: %s, 元素数=%s",
                docx_path,
                len(outcome.items),
            )
            return outcome.items

        reason = (
            outcome.fallback_reason
            or "unknown_docx_parse_failure"
        )

        # DOCX 自身无法分析，直接转 PDF 解析。
        logger.warning(
            "DOCX 原生解析不可用，转 PDF 解析: %s, 原因=%s",
            docx_path,
            reason,
        )
        return self._pdf_fallback.parse(
            office_path=docx_path,
            fallback_from="docx-native",
            fallback_reason=reason,
        )
