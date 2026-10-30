from app.core.img_service import retry
from app.core.img_service import deferred, ocr_client, vlm_client
from app.core.img_service import image_recognizer
from app.core.img_service import image_uploader
from app.core.img_service.image_recognizer import (
    OCR_SECTION_HEADER,
    VLM_SECTION_HEADER,
    merge,
    recognize,
)
from app.core.img_service.ocr_client import normalize_for_match, recognize_page
from app.core.img_service.vlm_client import describe_image

"""图片解析服务。

统一提供图片 OCR、VLM 与单图双引擎编排能力，供图片文件、DOCX 内嵌图片、
PDF 页内图片 / 扫描页等调用方复用：

- recognize: 单图 OCR + VLM 合并为一条元素
- recognize_page: 整页 OCR（文字块 + 图片区域），供 PDF 渲染页复用
- describe_image: 仅 VLM 语义识别
"""

__all__ = [
    'image_recognizer',
    'ocr_client',
    'deferred',
    'vlm_client',
    'recognize',
    'recognize_page',
    'describe_image',
    'merge',
    'normalize_for_match',
    'OCR_SECTION_HEADER',
    'VLM_SECTION_HEADER',
    "image_uploader",
    'retry',
]
