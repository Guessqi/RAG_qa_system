from typing import Any, Dict, List, Optional

from .docx_flow import DocxFlow
from .metadata import apply_doc_to_docx_metadata
from .models import OfficeConverterProtocol
from .pdf_fallback import PdfFallback
from app.core.utils import config


class DocFlow:
    def __init__(
        self,
        converter: OfficeConverterProtocol,
        docx_flow: DocxFlow,
        pdf_fallback: PdfFallback,
    ) -> None:
        self._converter = converter
        self._docx_flow = docx_flow
        self._pdf_fallback = pdf_fallback

    def parse(self, doc_path: str) -> List[Dict[str, Any]]:
        if not config.DOC_CONVERT_TO_DOCX_ENABLED:
            return self._pdf_fallback.parse(
                office_path=doc_path,
                fallback_from="doc-direct-pdf",
            )

        converted_docx_path: Optional[str] = None

        try:
            converted_docx_path = self._converter.convert_doc_to_docx(
                doc_path
            )
            outcome = self._docx_flow.parse_native(
                converted_docx_path
            )
        except Exception as ex:
            return self._pdf_fallback.parse(
                office_path=doc_path,
                fallback_from="doc-via-docx",
                fallback_reason=f"doc_via_docx_failed: {ex}",
            )
        finally:
            self._converter.cleanup(converted_docx_path)

        if outcome.needs_pdf_fallback:
            return self._pdf_fallback.parse(
                office_path=doc_path,
                fallback_from="doc-via-docx",
                fallback_reason=outcome.fallback_reason,
            )

        apply_doc_to_docx_metadata(
            items=outcome.items,
            doc_path=doc_path,
        )
        return outcome.items