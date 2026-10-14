from pathlib import Path
from typing import Any, Dict, List, Optional


def apply_doc_to_docx_metadata(
    items: List[Dict[str, Any]],
    doc_path: str,
) -> None:
    """写入 .doc -> .docx -> docx parser 成功后的 metadata。"""
    original_path = Path(doc_path)

    for item in items:
        metadata = item.setdefault("metadata", {})
        metadata["source"] = doc_path
        metadata["filename"] = original_path.name
        metadata["converted_from"] = "doc"
        metadata["converted_to"] = "docx"
        metadata["parser_engine"] = "docx"
        metadata["native_parse"] = True
        metadata["doc_conversion_engine"] = "libreoffice"


def apply_pdf_fallback_metadata(
    items: List[Dict[str, Any]],
    office_path: str,
    fallback_from: str,
    fallback_reason: Optional[str] = None,
) -> None:
    """写入 Office -> PDF -> PDF parser 路径的 metadata。"""
    original_path = Path(office_path)

    for item in items:
        metadata = item.setdefault("metadata", {})
        metadata["source"] = office_path
        metadata["filename"] = original_path.name
        metadata["converted_from"] = original_path.suffix.lower().lstrip(".")
        metadata["converted_to"] = "pdf"
        metadata["parser_engine"] = "pdf"
        metadata["native_parse"] = False
        metadata["fallback_from"] = fallback_from

        if fallback_reason:
            metadata["fallback_reason"] = fallback_reason