class DocServiceError(RuntimeError):
    """doc_service 基础异常。"""


class UnsupportedDocumentTypeError(DocServiceError):
    """传入的文件后缀不是 .doc 或 .docx。"""