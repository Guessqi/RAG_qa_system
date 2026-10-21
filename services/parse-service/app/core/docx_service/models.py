from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


class FallbackReason:
    """PDF 兜底原因常量，避免魔法字符串散落在各处。"""
    """DOCX 服务包的数据结构定义。"""

    # 原生解析被配置关闭
    DISABLED = "native_disabled"
    # 原生解析抛出异常（依赖缺失、文件损坏、OOXML 异常）
    EXCEPTION = "native_exception"
    # 原生解析没有任何可用元素
    EMPTY = "empty_native_result"
    # 原生结果有效文字少于阈值
    TEXT_TOO_SHORT = "native_text_chars_below_min"
    # 图片 OCR/VLM 失败或返回空
    IMAGE_FAILED = "docx_image_ocr_vlm_failed"
    # 存在无法提取 bitmap 的图形（EMF/WMF、SmartArt、Word 画布）
    VISUAL_UNSUPPORTED = "docx_visual_requires_pdf"
    # 内嵌对象类型不支持，且没有可用预览图
    EMBEDDED_UNSUPPORTED = "docx_embedded_object_unsupported"
    # 内嵌对象解析失败；仅用于日志/统计，默认不静默转 PDF
    EMBEDDED_FAILED = "docx_embedded_object_failed"


@dataclass
class DocxParseOptions:
    """DOCX 解析选项。

    默认值在 DocxService 内从 config 读取，避免在导入期固化环境变量。
    """

    # 是否启用原生解析；False 时直接要求 PDF 兜底
    enable_native: Optional[bool] = None
    # 是否启用正文图片的 OCR + VLM
    enable_images: Optional[bool] = None
    # 显式提示词覆盖；None 表示使用 vlm_client 默认提示词
    vlm_prompt: Optional[str] = None
    # 原生结果最小有效文字长度；None 表示使用 config.DOCX_NATIVE_MIN_TEXT_CHARS
    min_text_chars: Optional[int] = None


@dataclass
class ImageState:
    """单次 DOCX 解析过程中的图片状态。"""

    # 兼容同步路径，保留旧字段；队列模式不再用它判断跳过。
    seen_hashes: set = field(default_factory=set)

    # 图片出现位置数量，不是图片资产数量。
    image_index: int = 0

    # 图片资产数量，相同 sha256 只计一次。
    image_asset_count: int = 0

    # 是否已判定必须回退 PDF。
    fallback_required: bool = False

    # 回退原因（fallback_required 为 True 时有效）。
    fallback_reason: Optional[str] = None

    # 无可用图片 relationship、无法局部栅格化的图形统计。
    unresolved_visual_count: int = 0
    unresolved_visual_samples: List[str] = field(default_factory=list)

    def next_image_index(self) -> int:
        """分配下一个图片出现位置序号。"""
        current = self.image_index
        self.image_index += 1
        return current

    def register_asset(self) -> int:
        """登记一个新图片资产，返回当前资产数量。"""
        self.image_asset_count += 1
        return self.image_asset_count

    def require_fallback(self, reason: str) -> None:
        """标记本次解析需要 PDF 兜底，保留首个原因。"""
        if not self.fallback_required:
            self.fallback_required = True
            self.fallback_reason = reason

    def record_unresolved_visual(self, reason: str) -> None:
        """记录无法局部栅格化的图形；不触发 PDF 兜底。"""
        self.unresolved_visual_count += 1
        if len(self.unresolved_visual_samples) < 20:
            self.unresolved_visual_samples.append(str(reason))


@dataclass
class DocxParseOutcome:
    """DOCX 服务返回结果；需要兜底时由上层切换到 PDF 路径。"""

    items: List[Dict[str, Any]]
    needs_pdf_fallback: bool
    fallback_reason: Optional[str] = None
    # 统计信息，便于日志与回归对比
    stats: Dict[str, Any] = field(default_factory=dict)
