from pathlib import Path
from typing import Any, Dict, List, Optional

from app.core.docx_service import DocxService

from app.core.utils.libreoffice import LibreOfficeConverter
from .doc_flow import DocFlow
from .docx_flow import DocxFlow
from .exceptions import UnsupportedDocumentTypeError
from .models import OfficeConverterProtocol, PdfParser
from .pdf_fallback import PdfFallback


class DocService:
    """Word 文档统一入口。"""

    def __init__(
        self,
        pdf_parser: PdfParser,
        docx_service: Optional[DocxService] = None,
        converter: Optional[OfficeConverterProtocol] = None,
    ) -> None:
        self._converter = converter or LibreOfficeConverter()
        self._docx_service = docx_service or DocxService()

        self._pdf_fallback = PdfFallback(
            pdf_parser=pdf_parser,
            converter=self._converter,
        )
        self._docx_flow = DocxFlow(
            docx_service=self._docx_service,
            pdf_fallback=self._pdf_fallback,
        )
        self._doc_flow = DocFlow(
            converter=self._converter,
            docx_flow=self._docx_flow,
            pdf_fallback=self._pdf_fallback,
        )

    def parse(self, office_path: str) -> List[Dict[str, Any]]:
        suffix = Path(office_path).suffix.lower()

        if suffix == ".docx":
            return self._docx_flow.parse(office_path)

        if suffix == ".doc":
            return self._doc_flow.parse(office_path)

        raise UnsupportedDocumentTypeError(
            f"不支持的 Office 文档类型: {suffix}"
        )