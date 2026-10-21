"""DOCX 服务包异常定义。"""



class DocxParseError(Exception):
    """DOCX 解析基础异常。"""


class DocxNativeError(DocxParseError):
    """DOCX 自身结构、依赖或 OOXML 解析失败，允许 PDF 兜底。"""


class DocxVisualUnsupportedError(DocxParseError):
    """DOCX 内存在原生解析器无法提取的图形，允许 PDF 兜底。"""


class DocxImageError(DocxParseError):
    """DOCX 图片 OCR、VLM 或上传失败，禁止转 PDF，直接拒绝。"""


class DocxVisualRasterError(DocxImageError):
    """DOCX 内嵌 EMF/WMF 局部栅格化失败，禁止转 PDF。"""


class DocxEmbeddedObjectError(DocxParseError):
    """DOCX 内嵌对象解析、预览图兜底或上传失败，默认禁止静默丢失。"""


class DocxEmbeddedObjectUnsupportedError(DocxEmbeddedObjectError):
    """内嵌对象类型不支持，且没有可用预览图，允许上层走 PDF 兜底。"""


class DocxFallbackRequired(Exception):
    """原生解析无法覆盖当前文档，需要上层转 PDF。

    仅在库内测试或强制直连调用时使用；
    DocxService.parse() 正常路径通过 DocxParseOutcome 表达同一语义。
    """

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)
