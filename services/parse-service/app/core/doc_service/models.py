from typing import Any, Callable, Dict, List, Optional, Protocol


PdfParser = Callable[[str], List[Dict[str, Any]]]


class OfficeConverterProtocol(Protocol):
    """doc_service 对 LibreOffice 转换器的最小依赖。"""

    def convert_to_pdf(self, source_path: str) -> str:
        ...

    def convert_doc_to_docx(self, source_path: str) -> str:
        ...

    def cleanup(self, converted_path: Optional[str]) -> None:
        ...