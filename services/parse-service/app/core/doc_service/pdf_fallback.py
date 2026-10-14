from typing import Any, Dict, List, Optional

from .metadata import apply_pdf_fallback_metadata
from .models import OfficeConverterProtocol, PdfParser


class PdfFallback:
    """Office -> PDF -> PDF parser。"""

    def __init__(
        self,
        pdf_parser: PdfParser,
        converter: OfficeConverterProtocol,
    ) -> None:
        self._pdf_parser = pdf_parser
        self._converter = converter

    def parse(
        self,
        office_path: str,
        fallback_from: str,
        fallback_reason: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        converted_pdf_path: Optional[str] = None

        try:
            converted_pdf_path = self._converter.convert_to_pdf(
                office_path
            )
            items = self._pdf_parser(converted_pdf_path)
            apply_pdf_fallback_metadata(
                items=items,
                office_path=office_path,
                fallback_from=fallback_from,
                fallback_reason=fallback_reason,
            )
            return items
        finally:
            self._converter.cleanup(converted_pdf_path)