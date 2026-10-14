import re
from typing import Any, Dict, List, Optional

from app.core.utils import config

from .models import FallbackReason


class DocxResultValidator:
    """判断原生 DOCX 结果是否可用。"""
    """DOCX 原生结果有效性校验。"""

    def validate(
        self,
        items: List[Dict[str, Any]],
        *,
        image_state=None,
        min_text_chars: Optional[int] = None,
    ) -> Optional[str]:
        """返回 PDF 兜底原因；结果可用时返回 None。"""
        # 图片链路已判定需要兜底时优先返回
        if image_state is not None and image_state.fallback_required:
            return image_state.fallback_reason or FallbackReason.IMAGE_FAILED

        if not items:
            return FallbackReason.EMPTY

        useful_chars = 0
        for item in items:
            text = item.get("text") or ""
            # 表格 HTML 也算有效文字，先剥标签再统计
            text = re.sub(r"<[^>]+>", " ", text)
            text = re.sub(r"\s+", "", text)
            useful_chars += len(text)

        min_chars = int(
            config.DOCX_NATIVE_MIN_TEXT_CHARS
            if min_text_chars is None
            else min_text_chars
        )
        if useful_chars < min_chars:
            return f"{FallbackReason.TEXT_TOO_SHORT}:{useful_chars}"

        return None