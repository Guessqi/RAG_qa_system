"""解析服务配置包。

原 app/core/utils/config.py 按类型拆分；所有常量仍由本包全量导出。
"""

from .common_config import *
from .heartbeat_config import *
from .storage_config import *
from .ocr_config import *
from .vlm_config import *
from .image_pipeline_config import *
from .chunking_config import *
from .pdf_config import *
from .office_config import *
from .markdown_config import *
from .txt_config import *
from .csv_config import *
from .excel_config import *
from .ppt_config import *


def validate_media_config() -> None:
    """启动阶段校验媒体链路配置及严格模式约束。"""
    if VLM_PROVIDER not in {'ollama', 'openai'}:
        raise RuntimeError('VLM_PROVIDER 必须是 ollama 或 openai')
    if OCR_PROVIDER != 'pp_structure':
        raise RuntimeError('OCR_PROVIDER 目前仅支持 pp_structure')
    if OCR_API_KEY_HEADER not in {'Authorization', 'X-API-Key', 'api-key'}:
        raise RuntimeError('OCR_API_KEY_HEADER 不受支持')
    if HEARTBEAT_INTERVAL_SECONDS <= 0:
        raise RuntimeError("HEARTBEAT_INTERVAL_SECONDS 必须大于 0")
    if HEARTBEAT_GRACE_SECONDS < 0:
        raise RuntimeError("HEARTBEAT_GRACE_SECONDS 不能为负数")
    if HEARTBEAT_INTERVAL_SECONDS * 4 > HEARTBEAT_PROGRESS_IDLE_SECONDS:
        raise RuntimeError(
            "HEARTBEAT_INTERVAL_SECONDS 必须显著小于进度空闲阈值"
        )
    if HEARTBEAT_LEASE_MAX_SECONDS <= 0:
        raise RuntimeError("HEARTBEAT_LEASE_MAX_SECONDS 必须大于 0")

    if STRICT_MEDIA_REQUIRED and not DOCX_IMAGE_FAIL_FAST:
        raise RuntimeError(
            "严格模式下 DOCX_IMAGE_FAIL_FAST 必须为 True"
        )
    if STRICT_MEDIA_REQUIRED and not VLM_FAIL_FAST:
        raise RuntimeError(
            "严格模式下 VLM_FAIL_FAST 必须为 True"
        )
    if STRICT_MEDIA_REQUIRED and not IMAGE_UPLOAD_FAIL_FAST:
        raise RuntimeError(
            "严格模式下 IMAGE_UPLOAD_FAIL_FAST 必须为 True"
        )

    if not IMAGE_STORAGE_ENABLED:
        if STRICT_MEDIA_REQUIRED:
            raise RuntimeError(
                "严格模式下必须启用图片存储：请设置 "
                "IMAGE_STORAGE_ENABLED=true，或把 "
                "STRICT_MEDIA_REQUIRED 设为 false"
            )
        return

    missing = []
    if not IMAGE_STORAGE_API_URL:
        missing.append('IMAGE_STORAGE_API_URL')
    if IMAGE_STORAGE_AUTH_ENABLED and not INTERNAL_IMAGE_UPLOAD_TOKEN:
        missing.append('INTERNAL_IMAGE_UPLOAD_TOKEN')

    if missing:
        names = ', '.join(missing)
        raise RuntimeError(
            f'图片存储已启用，但缺少必需配置: {names}'
        )
