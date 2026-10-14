"""解析服务配置。

所有解析链路共用，统一从这里读取；
配置项只通过环境变量覆盖，不引入额外配置框架。
"""
import os
import tempfile

from app.core.utils.env import _get_bool, _get_float, _get_int


def _get_list(name: str, default: list[str]) -> list[str]:
    """读取逗号分隔的字符串列表；未设置时返回默认列表副本。"""

    raw = os.getenv(name, '').strip()
    if not raw:
        return list(default)
    return [part.strip() for part in raw.split(',') if part.strip()]


def validate_media_config() -> None:
    """启动阶段校验媒体链路配置及严格模式约束。"""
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

def _forbidden_limit(name: str) -> int:
    value = _get_int(name, 0)
    if value > 0:
        raise RuntimeError(
            f"{name}={value} 已被废弃。图片是必需内容，不允许设置数量上限。"
        )
    return 0

# ============ 图片存储（回传到 reemoon-ai-sys 的 MinIO）============
# 默认开启。启用时需提供 IMAGE_STORAGE_API_URL；
# 鉴权开启时还需提供 INTERNAL_IMAGE_UPLOAD_TOKEN。
IMAGE_STORAGE_ENABLED: bool = _get_bool('IMAGE_STORAGE_ENABLED', True)

# 不在代码里默认指向 127.0.0.1，避免解析器部署到独立容器或独立机器后，
# 请求被错误地发到解析器自身。
IMAGE_STORAGE_API_URL: str = os.getenv(
    'IMAGE_STORAGE_API_URL',
    'http://127.0.0.1:9999/v1/internal/images/upload',
).strip()

# 是否启用内部图片上传令牌鉴权。
# 必须与 reemoon-ai-sys 的 INTERNAL_IMAGE_UPLOAD_AUTH_ENABLED 保持一致。
IMAGE_STORAGE_AUTH_ENABLED: bool = _get_bool(
    'INTERNAL_IMAGE_UPLOAD_AUTH_ENABLED',
    True,
)

# 必须与 reemoon-ai-sys 的 INTERNAL_IMAGE_UPLOAD_TOKEN 相同。
INTERNAL_IMAGE_UPLOAD_TOKEN: str = os.getenv(
    'INTERNAL_IMAGE_UPLOAD_TOKEN',
    'fd1e0e2e3fedd2298a5d82090ab9e9d14b6439e8217412063512f292d495a118',
).strip()

# 请求超时，单位秒。
IMAGE_STORAGE_TIMEOUT: int = _get_int('IMAGE_STORAGE_TIMEOUT', 30)

# 本地预检查大小，避免把超大图片发到主服务。
IMAGE_STORAGE_MAX_BYTES: int = _get_int(
    'IMAGE_STORAGE_MAX_BYTES',
    20 * 1024 * 1024,
)

# 单张图片回传主服务的最大尝试次数（含首次）。
IMAGE_STORAGE_MAX_ATTEMPTS: int = _get_int('IMAGE_STORAGE_MAX_ATTEMPTS', 3)
# 首次重试前等待秒数。
IMAGE_STORAGE_RETRY_DELAY_SECONDS: float = _get_float('IMAGE_STORAGE_RETRY_DELAY_SECONDS', 1.0)
# 退避倍数：第 n 次等待 = delay * backoff^(n-1)。
IMAGE_STORAGE_RETRY_BACKOFF: float = _get_float('IMAGE_STORAGE_RETRY_BACKOFF', 2.0)

# 图片处理顺序：True = 先上传 MinIO 再跑 OCR/VLM；
# False = 保留旧的先识别后上传流程，用于一键回退。
IMAGE_UPLOAD_BEFORE_RECOGNIZE: bool = _get_bool(
    'IMAGE_UPLOAD_BEFORE_RECOGNIZE',
    True,
)

# PDF 页内裁剪图单独覆盖总开关；不显式配置时跟随总开关。
PDF_FIGURE_UPLOAD_BEFORE_RECOGNIZE: bool = _get_bool(
    'PDF_FIGURE_UPLOAD_BEFORE_RECOGNIZE',
    IMAGE_UPLOAD_BEFORE_RECOGNIZE,
)

# 识别阶段外层重试：一次完整 OCR+VLM 算一次尝试，空结果也计入失败。
IMAGE_RECOGNIZE_MAX_ATTEMPTS: int = _get_int(
    'IMAGE_RECOGNIZE_MAX_ATTEMPTS',
    3,
)
IMAGE_RECOGNIZE_RETRY_DELAY_SECONDS: float = _get_float(
    'IMAGE_RECOGNIZE_RETRY_DELAY_SECONDS',
    1.0,
)
IMAGE_RECOGNIZE_RETRY_BACKOFF: float = _get_float(
    'IMAGE_RECOGNIZE_RETRY_BACKOFF',
    2.0,
)

# 主服务内部回滚删除接口。
IMAGE_STORAGE_DELETE_API_URL: str = os.getenv(
    'IMAGE_STORAGE_DELETE_API_URL',
    'http://127.0.0.1:9999/v1/internal/images/delete',
).strip()

# 回滚删除最大尝试次数（含首次）。
IMAGE_STORAGE_DELETE_MAX_ATTEMPTS: int = _get_int(
    'IMAGE_STORAGE_DELETE_MAX_ATTEMPTS',
    3,
)
IMAGE_STORAGE_DELETE_RETRY_DELAY_SECONDS: float = _get_float(
    'IMAGE_STORAGE_DELETE_RETRY_DELAY_SECONDS',
    1.0,
)
IMAGE_STORAGE_DELETE_RETRY_BACKOFF: float = _get_float(
    'IMAGE_STORAGE_DELETE_RETRY_BACKOFF',
    2.0,
)

# 是否在识别最终失败后回滚删除本次新上传的图片。
IMAGE_ROLLBACK_ON_RECOGNIZE_FAILURE: bool = _get_bool(
    'IMAGE_ROLLBACK_ON_RECOGNIZE_FAILURE',
    True,
)

# ============ API 上传限制 ============
# 分块读取大小；用于流式写盘，避免一次性读完整文件。
UPLOAD_CHUNK_SIZE: int = _get_int('UPLOAD_CHUNK_SIZE', 1024 * 1024)

# 单文件最大字节数；0 表示不限制。默认 256 MiB。
UPLOAD_MAX_BYTES: int = _get_int(
    'UPLOAD_MAX_BYTES',
    800 * 1024 * 1024,
)

# ============ OCR 服务 ============
OCR_ENABLED: bool = _get_bool('OCR_ENABLED', True)
OCR_API_URL: str = os.getenv('OCR_API_URL', 'http://10.1.85.122:8001/ocr_structure')
# 表格与公式识别较慢，超时给足；实测单张小图约 4 秒
OCR_TIMEOUT: int = _get_int('OCR_TIMEOUT', 120)
# 整页 OCR 行与结构化块去重时的最小匹配字符数：
OCR_MIN_MATCH_CHARS: int = _get_int('OCR_MIN_MATCH_CHARS', 4)

# 去重匹配时是否忽略标点（全角/半角、中英文标点一律折算掉）。
OCR_MATCH_IGNORE_PUNCT: bool = _get_bool('OCR_MATCH_IGNORE_PUNCT', True)

# 整页 OCR 行的置信度下限，低于该值直接丢弃；0 = 不过滤
OCR_MIN_SCORE: float = _get_float('OCR_MIN_SCORE', 0.7)

# 整页 OCR 行里"没有任何文字或数字"的纯标点行（/ - · …）直接丢弃
OCR_DROP_PUNCT_ONLY: bool = _get_bool('OCR_DROP_PUNCT_ONLY', True)

# 单字符行若落在表格块 bbox 内则丢弃：
OCR_DROP_SINGLE_CHAR_IN_TABLE: bool = _get_bool('OCR_DROP_SINGLE_CHAR_IN_TABLE', True)

# 整页 OCR 的行，若落在 table 块 bbox 内、且文本已出现在该表格 HTML 里，判为重复剔除。
OCR_DROP_LINES_IN_TABLE_BBOX: bool = _get_bool('OCR_DROP_LINES_IN_TABLE_BBOX', True)
# 上述剔除的最短匹配字数。1 字极易误伤（印章里的"绿"、页码"1"），默认要求 >= 2 字
OCR_TABLE_LINE_MIN_MATCH_CHARS: int = _get_int('OCR_TABLE_LINE_MIN_MATCH_CHARS', 2)

# off   = 不还原版面框，保留原 table 元素
# keep  = 旧行为，整框合成一条
# split = 旧行为，每个非空行一条
# merge = 新行为，先展开为文本单元，再走 PDF 二次合并器
OCR_TABLE_LAYOUT_FRAME_MODE: str = os.getenv('OCR_TABLE_LAYOUT_FRAME_MODE', 'merge')
# 判据一：colspan 属性值合计 / 行数。实测版面框 2.13~3.88，真表格 0.31
OCR_TABLE_LAYOUT_COLSPAN_RATIO: float = _get_float('OCR_TABLE_LAYOUT_COLSPAN_RATIO', 1.5)
# 判据二：表格 bbox 面积 / 页面积。实测版面框 92%~100%，真表格 62%
OCR_TABLE_LAYOUT_AREA_RATIO: float = _get_float('OCR_TABLE_LAYOUT_AREA_RATIO', 0.7)
# 还原成正文时，短于该长度的行丢弃（表格里常见空的合并格）
OCR_TABLE_LAYOUT_MIN_LINE_CHARS: int = _get_int('OCR_TABLE_LAYOUT_MIN_LINE_CHARS', 2)
OCR_TABLE_LAYOUT_MAX_CELLS_PER_ROW: float = _get_float('OCR_TABLE_LAYOUT_MAX_CELLS_PER_ROW', 2.5)

OCR_TABLE_LAYOUT_LINE_BBOX_MODE: str = os.getenv(
    'OCR_TABLE_LAYOUT_LINE_BBOX_MODE', 'interpolate'
)
STRUCTURED_TABLE_DROP_EMPTY_ROWS: bool = _get_bool(
    'STRUCTURED_TABLE_DROP_EMPTY_ROWS', True
)

# 版面框展开成行后，是否把被 <tr> 切开的整句并回一段。
OCR_TABLE_LAYOUT_JOIN_LINES: bool = _get_bool('OCR_TABLE_LAYOUT_JOIN_LINES', True)

# 整体 OCR 的逐行元素是否合并成段落级元素（避免每行各占一个 {} 元素）
OCR_LINE_MERGE_MODE: str = os.getenv('OCR_LINE_MERGE_MODE', 'paragraph')
# 相邻行间距 <= 行高 × 此系数才并入同一段
OCR_LINE_MERGE_GAP_RATIO: float = _get_float('OCR_LINE_MERGE_GAP_RATIO', 0.8)
# 相邻行左边界偏差 <= 行高 × 此系数才并入同一段（防跨栏/跨单元格误合）
OCR_LINE_MERGE_INDENT_RATIO: float = _get_float('OCR_LINE_MERGE_INDENT_RATIO', 1.2)

# ============ 图片处理 ============
# 缩放前原文件硬上限：防止超大文件被整体读入内存或 PIL 解压炸弹。0=不限制。
OCR_RAW_FILE_MAX_BYTES: int = _get_int(
    'OCR_RAW_FILE_MAX_BYTES',
    100 * 1024 * 1024,
)
OCR_MAX_SIDE: int = _get_int('OCR_MAX_SIDE', 4000)
OCR_MAX_IMAGE_BYTES: int = _get_int('OCR_MAX_IMAGE_BYTES', 20 * 1024 * 1024)

# ============ 视觉模型（VLM）============
VLM_ENABLED: bool = _get_bool('VLM_ENABLED', True)
VLM_API_URL: str = os.getenv('VLM_API_URL', 'http://10.1.85.122:11434')
VLM_MODEL: str = os.getenv('VLM_MODEL', 'qwen3-vl:2b')
VLM_TIMEOUT: int = _get_int('VLM_TIMEOUT', 900)
VLM_NUM_CTX: int = _get_int('VLM_NUM_CTX', 2048)
VLM_MAX_TOKENS: int = _get_int('VLM_MAX_TOKENS', 1024)
VLM_TEMPERATURE: float = _get_float('VLM_TEMPERATURE', 0.1)
# 真正起作用的是下面的预填机制，本项保留仅为兼容旧环境变量
VLM_THINK: bool = _get_bool('VLM_THINK', False)
VLM_MAX_SIDE: int = _get_int('VLM_MAX_SIDE', 1280)
VLM_CONTENT_TYPE: str = os.getenv('VLM_CONTENT_TYPE', 'image')
VLM_PROMPT: str = os.getenv('VLM_PROMPT', '')

# 绕开 qwen3-vl 强制思考
VLM_PREFILL_THINK_MARKERS: bool = _get_bool('VLM_PREFILL_THINK_MARKERS', True)
VLM_THINK_PREFILL_TEXT: str = os.getenv(
    'VLM_THINK_PREFILL_TEXT',
    'Thinking Process:\n\n\n\nFinal Answer:\n',
)

# 是否在发送 VLM 前强制重新编码图片。
# 开启后，即使原图最长边小于 VLM_MAX_SIDE，也会走 JPEG 编码。
VLM_IMAGE_ENCODE_ENABLED: bool = _get_bool(
    "VLM_IMAGE_ENCODE_ENABLED",
    True,
)

# JPEG 质量。建议 85 到 90。
VLM_IMAGE_JPEG_QUALITY: int = _get_int(
    "VLM_IMAGE_JPEG_QUALITY",
    85,
)

# 单张 VLM 入参图片的最大字节数。
# 超过时先降 JPEG 质量，再缩小最大边。
# 0 表示不做字节上限检查。
VLM_MAX_IMAGE_BYTES: int = _get_int(
    "VLM_MAX_IMAGE_BYTES",
    1024 * 1024,
)

# VLM 失败时是否直接抛错。
# 开启后，网络错误、超时、空结果、协议错误都不能被吞掉。
VLM_FAIL_FAST: bool = _get_bool(
    "VLM_FAIL_FAST",
    True,
)

# ============ 图片文本识别（OCR）失败重试 ============
OCR_MAX_ATTEMPTS: int = _get_int('OCR_MAX_ATTEMPTS', 3)
OCR_RETRY_DELAY_SECONDS: float = _get_float('OCR_RETRY_DELAY_SECONDS', 1.0)
OCR_RETRY_BACKOFF: float = _get_float('OCR_RETRY_BACKOFF', 2.0)

# ============ 图片语义识别（VLM）失败重试 ============
# VLM 失败常是内存挤压 / 单实例排队，退避要给足。
VLM_MAX_ATTEMPTS: int = _get_int('VLM_MAX_ATTEMPTS', 3)
VLM_RETRY_DELAY_SECONDS: float = _get_float('VLM_RETRY_DELAY_SECONDS', 3.0)
VLM_RETRY_BACKOFF: float = _get_float('VLM_RETRY_BACKOFF', 2.0)

# ============ 单图双引擎合并（OCR + VLM 合成一块）============
# 图片文件是否走"OCR + VLM 合并"，关掉则退回 ocr_client（若也关则退回 partition_image）
IMG_MERGE_ENABLED: bool = _get_bool('IMG_MERGE_ENABLED', True)
# 合并时判定"VLM 转写已被 OCR 覆盖"的最小字符数，低于此值不去重
IMG_MERGE_MIN_MATCH_CHARS: int = _get_int('IMG_MERGE_MIN_MATCH_CHARS', 4)
# VLM 描述的最大保留字符数，超出截断（防止整块过大被下游截断），0 表示不限制
IMG_MERGE_DESC_MAX_CHARS: int = _get_int('IMG_MERGE_DESC_MAX_CHARS', 1200)
# 是否把 OCR 文本作为上下文喂给 VLM（让它只做补充与纠错）
VLM_AS_OCR_CONTEXT: bool = _get_bool('VLM_AS_OCR_CONTEXT', False)

# ============ PDF 页面数量设置 ============
# 兼容旧环境变量。注意：OCR_MAX_PAGES 不再作为“总页数硬截断”。
# 它只作为 OCR_PAGE_BATCH_SIZE 未显式配置时的默认批大小。
OCR_MAX_PAGES: int = _get_int('OCR_MAX_PAGES', 20)

# 单个 OCR/VLM 批次最多处理多少页。
# 超出后自动分批，页面不会丢失。
# 建议值：
#   20 = 更稳，临时图片更少，适合 VLM 开启的大扫描件；
#   50 = 兼容原有资源占用，批次更少。
OCR_PAGE_BATCH_SIZE: int = _get_int(
    'OCR_PAGE_BATCH_SIZE',
    OCR_MAX_PAGES if OCR_MAX_PAGES > 0 else 20,
)

# 可选的全局硬上限，默认 0 表示不限制总页数。
# 超过该值时直接抛错，不能再静默截断并返回不完整结果。
OCR_HARD_MAX_PAGES: int = _get_int('OCR_HARD_MAX_PAGES', 0)

# 页面渲染倍数，1.5 兼顾清晰度与耗时（实测 600x180 的页渲染成 1200x360）
OCR_PDF_RENDER_SCALE: float = _get_float('OCR_PDF_RENDER_SCALE', 1.5)

# 渲染长边上限；0 表示不缩放。默认在保存前就限制尺寸，避免 OCR 客户端再缩放一次。
OCR_PDF_RENDER_MAX_SIDE: int = _get_int(
    'OCR_PDF_RENDER_MAX_SIDE',
    4000,
)

# 页面临时图改用 JPEG，减少磁盘和上传内存。
OCR_PDF_JPEG_QUALITY: int = _get_int('OCR_PDF_JPEG_QUALITY', 85)

# ============ PDF 页面内图片区域（小块图）============
# 总开关。关闭时页内小图块不单独处理（整页 OCR 仍照常）
PDF_FIGURE_ENABLED: bool = _get_bool('PDF_FIGURE_ENABLED', True)
# layout_det_res.boxes 里哪些标签算"图片区域"。
# 实测服务会给出 seal（印章）这类无文字框，默认收进来。
PDF_FIGURE_LABELS: str = os.getenv('PDF_FIGURE_LABELS', 'figure,image,chart,diagram,flowchart,seal')
# 小图块跑什么：
#   ocr+vlm = OCR 版面还原 + VLM 语义描述，合并为一块（默认）
#   vlm     = 只跑 VLM（每块省一次 OCR 请求，表格结构会丢）
PDF_FIGURE_ENGINE: str = os.getenv('PDF_FIGURE_ENGINE', 'ocr+vlm')
# 版面框置信度下限
PDF_FIGURE_MIN_SCORE: float = _get_float('PDF_FIGURE_MIN_SCORE', 0.4)
# 区域最小边长（响应坐标系像素），过滤图标、下划线
PDF_FIGURE_MIN_PX: int = _get_int('PDF_FIGURE_MIN_PX', 80)
# 区域最小面积占页面比例，过滤细长条
PDF_FIGURE_MIN_AREA_RATIO: float = _get_float('PDF_FIGURE_MIN_AREA_RATIO', 0.005)
# 面积占页面比例 >= 此值视为"整页一张图"，不作为小图块处理
# （整页由页级路径负责，见下面的 PDF_PAGE_VLM_*）
PDF_FIGURE_MAX_AREA_RATIO: float = _get_float('PDF_FIGURE_MAX_AREA_RATIO', 0.7)
# 与表格块 bbox 的 IoU >= 此值则丢弃（表格已由 parsing_res_list 处理）
PDF_FIGURE_TABLE_IOU: float = _get_float('PDF_FIGURE_TABLE_IOU', 0.5)
# 两个图片框互相重叠的 IoU >= 此值视为重复，保留 score 高的
PDF_FIGURE_DEDUP_IOU: float = _get_float('PDF_FIGURE_DEDUP_IOU', 0.8)
# 小图块的 OCR 文本与整页文本的覆盖率 >= 此值 → 只保留 VLM 段（防止文字重复）
PDF_FIGURE_DEDUP_RATIO: float = _get_float('PDF_FIGURE_DEDUP_RATIO', 0.8)
# 单页最多处理多少个图片区域（按 score 从高到低取），0 表示不限
PDF_FIGURE_MAX_PER_PAGE: int = _get_int('PDF_FIGURE_MAX_PER_PAGE', 0)
# 裁剪时向外扩的像素数，防止切掉边缘文字
PDF_FIGURE_CROP_PAD: int = _get_int('PDF_FIGURE_CROP_PAD', 6)
# 小图块合并块里两段的长度上限。下游 TextTruncator 硬截断到 1200 字符
# （reemoon-ai-sys/app/ai/ingest/text_cleaner.py:8），
# 600 + 450 = 1050 < 1200，保证 VLM 段不会被 OCR 段挤掉
PDF_FIGURE_OCR_MAX_CHARS: int = _get_int('PDF_FIGURE_OCR_MAX_CHARS', 600)
PDF_FIGURE_VLM_MAX_CHARS: int = _get_int('PDF_FIGURE_VLM_MAX_CHARS', 450)
# 小图块的 VLM 提示词覆盖（留空则用通用提示词）
PDF_FIGURE_VLM_PROMPT: str = os.getenv('PDF_FIGURE_VLM_PROMPT', '')

# ============ 优化：削减调用量 ============
# OCR 是独立 HTTP 服务，多页并发安全；VLM 不在此列（单个 Ollama 实例，
# 并发会叠加 KV cache，实测可用内存仅约 9.0 GiB，会 OOM）
OCR_PAGE_WORKERS: int = _get_int('OCR_PAGE_WORKERS', 4)

# 页级 VLM 的"文字量闸门"：整页 OCR 文字达到该字符数就跳过页级 VLM。
# 0 = 关闭闸门（回到每页都跑）。设置了 PDF_PAGE_VLM_PROMPT 时闸门自动失效
PDF_PAGE_VLM_MIN_OCR_CHARS: int = _get_int('PDF_PAGE_VLM_MIN_OCR_CHARS', 100)

# 块级 VLM 模式：
#   always = 照旧，每块都跑（同一页会被描述两次，慢）
#   auto   = 页级 VLM 已经跑过就不再跑块级（默认）
#   never  = 从不跑，小图块只做 OCR
PDF_FIGURE_VLM_MODE: str = os.getenv('PDF_FIGURE_VLM_MODE', 'always')

# 小块图片复用整页 OCR 结果：区域内文字按 bbox 从整页结果里取，不再对裁剪图单独跑一次 OCR（实测裁剪块的 OCR 文字若被闸三判为"已被整页覆盖"就会被清空，等于白跑一次请求）
PDF_FIGURE_REUSE_PAGE_OCR: bool = _get_bool('PDF_FIGURE_REUSE_PAGE_OCR', True)

# 区域内 OCR 文字达到该字符数就不跑 VLM。0 = 关闭闸门（每块都跑）
PDF_FIGURE_VLM_MIN_OCR_CHARS: int = _get_int('PDF_FIGURE_VLM_MIN_OCR_CHARS', 0)

# 这些标签即使 OCR 字数超过阈值，也强制尝试 VLM。
PDF_FIGURE_VLM_FORCE_LABELS: str = os.getenv(
    'PDF_FIGURE_VLM_FORCE_LABELS',
    '',
)

# 这些版面标签的块永不跑 VLM。
PDF_FIGURE_SKIP_VLM_LABELS: str = os.getenv('PDF_FIGURE_SKIP_VLM_LABELS', 'seal')
PDF_FIGURE_SKIP_LABELS: str = os.getenv('PDF_FIGURE_SKIP_LABELS', 'seal')

# 严格模式：OCR/VLM/图片上传等必需资源失败时，直接终止整份解析。
STRICT_MEDIA_REQUIRED: bool = _get_bool(
    "STRICT_MEDIA_REQUIRED",
    True,
)

# 图片上传失败是否直接抛错。严格模式下必须为 True。
IMAGE_UPLOAD_FAIL_FAST: bool = _get_bool(
    "IMAGE_UPLOAD_FAIL_FAST",
    True,
)

# ============ 扫描页整页 VLM（OCR 保结构 + VLM 补语义）============
# 总开关。
PDF_PAGE_VLM_ENABLED: bool = _get_bool('PDF_PAGE_VLM_ENABLED', True)
# 模式：
#   element = OCR 文字保留为多条 + VLM 整页语义单独一条（默认，推荐）
#   merge   = 整页 OCR + VLM 合并成一条（会丢段落结构且易被 1200 字符截断，
#             仅用于兼容旧行为）
#   off     = 不跑
PDF_PAGE_VLM_MODE: str = os.getenv('PDF_PAGE_VLM_MODE', 'element')
# 整页语义元素的 content_type。
# ⚠️ 不要改成 image：全是文字的扫描件会跑进图像库，文本检索命中不到
PDF_PAGE_VLM_CONTENT_TYPE: str = os.getenv('PDF_PAGE_VLM_CONTENT_TYPE', 'text')
# 整页语义元素的最大字符数。必须显著小于下游硬截断值 1200
PDF_PAGE_VLM_MAX_CHARS: int = _get_int('PDF_PAGE_VLM_MAX_CHARS', 800)
# 单份文档最多给多少页跑页级 VLM，0 表示不限。
# 每页多一次推理，而主服务 timeout 目前固定 120 秒，
# 默认 20 已很激进，实际建议 5-10
PDF_PAGE_VLM_MAX_PAGES: int = _get_int('PDF_PAGE_VLM_MAX_PAGES', 0)

# 本 PDF 解析任务允许用于 VLM 的总墙钟时间；0 表示不限制。
PDF_VLM_TIME_BUDGET_SECONDS: int = _get_int(
    'PDF_VLM_TIME_BUDGET_SECONDS',
    0,
)

if PDF_VLM_TIME_BUDGET_SECONDS > 0:
    raise RuntimeError(
        "PDF_VLM_TIME_BUDGET_SECONDS > 0 会跳过必需 VLM，已不允许。"
        "请使用任务级超时并在超时后整份失败。"
    )

# 是否把整页 OCR 文字作为上下文喂给 VLM。
# 默认 False：num_ctx 默认 8192，图片本身占很多 token，
# 再塞几千字 OCR 文本有把图片挤出上下文的风险（表现为"模型看不见图"）
PDF_PAGE_VLM_AS_OCR_CONTEXT: bool = _get_bool('PDF_PAGE_VLM_AS_OCR_CONTEXT', False)
# 提示词覆盖。留空则按"OCR 是否已拿到文字"自动选内置提示词
PDF_PAGE_VLM_PROMPT: str = os.getenv('PDF_PAGE_VLM_PROMPT', '')



IMAGE_SUFFIXES = {'.png', '.jpg', '.jpeg', '.tiff', '.tif', '.bmp', '.webp'}

# ============ Office 文档转换（LibreOffice）============
# soffice/soffice.exe 的完整路径；留空则按 PATH 和常见安装目录查找。
LIBREOFFICE_PATH: str = os.getenv("LIBREOFFICE_PATH", "")

# 统一转换超时。新变量优先，旧 OFFICE_CONVERT_TIMEOUT 继续兼容。
LIBREOFFICE_TIMEOUT: int = _get_int(
    "LIBREOFFICE_TIMEOUT",
    _get_int("OFFICE_CONVERT_TIMEOUT", 120),
)
OFFICE_CONVERT_TIMEOUT: int = LIBREOFFICE_TIMEOUT

# 统一重试配置，Word 和 Excel 共用。
LIBREOFFICE_MAX_ATTEMPTS: int = _get_int(
    "LIBREOFFICE_MAX_ATTEMPTS",
    3,
)
LIBREOFFICE_RETRY_DELAY_SECONDS: float = _get_float(
    "LIBREOFFICE_RETRY_DELAY_SECONDS",
    0.5,
)

# .doc 是否先用 LibreOffice 转 .docx，再走 DOCX 原生解析。
# False = 跳过 .docx，直接走 .doc -> PDF -> PDF parser。
DOC_CONVERT_TO_DOCX_ENABLED: bool = _get_bool(
    "DOC_CONVERT_TO_DOCX_ENABLED",
    True,
)

# ============ PDF 文字层表格（pdfplumber）============
PDFPLUMBER_TABLE_ENABLED: bool = _get_bool(
    "PDFPLUMBER_TABLE_ENABLED",
    True,
)

# 无边框时是否按文字对齐继续尝试，默认关闭，避免误判
PDFPLUMBER_TABLE_TEXT_FALLBACK: bool = _get_bool(
    "PDFPLUMBER_TABLE_TEXT_FALLBACK",
    False,
)

# 过滤单行、单列等误检
PDFPLUMBER_TABLE_MIN_ROWS: int = _get_int(
    "PDFPLUMBER_TABLE_MIN_ROWS",
    2,
)
PDFPLUMBER_TABLE_MIN_COLS: int = _get_int(
    "PDFPLUMBER_TABLE_MIN_COLS",
    2,
)

# 普通文字参与表格去重匹配时的最小字符数
PDFPLUMBER_TABLE_MIN_MATCH_CHARS: int = _get_int(
    "PDFPLUMBER_TABLE_MIN_MATCH_CHARS",
    1,
)

# 正文与表格 bbox 的最小重叠比例，低于该值不去重
PDFPLUMBER_TABLE_DEDUP_BBOX_OVERLAP: float = _get_float(
    "PDFPLUMBER_TABLE_DEDUP_BBOX_OVERLAP",
    0.80,
)

# 正文没有 bbox 时是否禁止表格去重
PDFPLUMBER_TABLE_DEDUP_REQUIRE_BBOX: bool = _get_bool(
    "PDFPLUMBER_TABLE_DEDUP_REQUIRE_BBOX",
    True,
)

# ============ 结构化输出 ============
STRUCTURED_OUTPUT_DEFAULT_VIEW: str = os.getenv(
    "STRUCTURED_OUTPUT_DEFAULT_VIEW",
    "content",
)
STRUCTURED_TABLE_NORMALIZE_TEXT: bool = _get_bool(
    "STRUCTURED_TABLE_NORMALIZE_TEXT",
    True,
)

# 单个 cell 超过此字符数，视为「正文被页眉表格误吞」，需拆离成独立文字元素
PDFPLUMBER_TABLE_CELL_MAX_CHARS: int = _get_int(
    "PDFPLUMBER_TABLE_CELL_MAX_CHARS",
    300,
)

# 是否把表格结构挂到 metadata.structured_table
STRUCTURED_TABLE_ENABLED: bool = _get_bool(
    "STRUCTURED_TABLE_ENABLED",
    True,
)



# ============ 页眉 / 页脚 ============
# 是否剔除跨页重复的页眉 / 页脚（页眉表格、版权声明等）
HEADER_FOOTER_ENABLED: bool = _get_bool("HEADER_FOOTER_ENABLED", True)
# 同一内容至少出现在多少页，才认定为页眉 / 页脚
HEADER_FOOTER_MIN_REPEAT_PAGES: int = _get_int("HEADER_FOOTER_MIN_REPEAT_PAGES", 3)
# 页面底部区域比例：bbox 顶边 >= 页高 * 该值 视为底部
HEADER_FOOTER_BOTTOM_RATIO: float = _get_float("HEADER_FOOTER_BOTTOM_RATIO", 0.90)
# 页眉表格：行数不超过该值
HEADER_FOOTER_TABLE_MAX_ROWS: int = _get_int("HEADER_FOOTER_TABLE_MAX_ROWS", 4)
# 页眉表格：单 cell 最大字符数（超过说明混入正文，不当作页眉）
HEADER_FOOTER_TABLE_CELL_MAX_CHARS: int = _get_int("HEADER_FOOTER_TABLE_CELL_MAX_CHARS", 20)

# 页面顶部区域比例：bbox 底边 <= 页高 * 该值 视为顶部（页眉）。
# 0 = 关闭页眉规则。实测本例页眉底边在 3.5%~11.6%，取 0.15
HEADER_FOOTER_TOP_RATIO: float = _get_float('HEADER_FOOTER_TOP_RATIO', 0.15)

# 判定"跨页是否同一内容"时是否把数字折叠成 #：
# 页码「4/8」「5/8」只有数字在变，不折叠就永远匹配不上
HEADER_FOOTER_MASK_DIGITS: bool = _get_bool('HEADER_FOOTER_MASK_DIGITS', True)

# ============ 文字层 PDF 页面中的独立图片（DOC/DOCX 流程图、架构图）============
# 总开关。关闭时保持旧行为：有文字层页面不做图片 OCR。
PDF_TEXT_PAGE_FIGURE_ENABLED: bool = _get_bool(
    'PDF_TEXT_PAGE_FIGURE_ENABLED',
    True,
)

# 信任哪些 PDF 图片 tag。LibreOffice 转出的正文图片通常标记为 Figure，
# 页眉页脚小图通常标记为 Artifact。
PDF_TEXT_PAGE_FIGURE_TAGS: str = os.getenv(
    'PDF_TEXT_PAGE_FIGURE_TAGS',
    'figure',
)

# 没有 tag 时是否按尺寸和面积兜底识别。默认关闭，避免误把页眉 logo 当流程图。
PDF_TEXT_PAGE_FIGURE_INCLUDE_UNTAGGED: bool = _get_bool(
    'PDF_TEXT_PAGE_FIGURE_INCLUDE_UNTAGGED',
    True,
)

# 图片区域最小边长，单位按 PDF 页面坐标点估算。
PDF_TEXT_PAGE_FIGURE_MIN_SIDE: float = _get_float(
    'PDF_TEXT_PAGE_FIGURE_MIN_SIDE',
    80.0,
)

# 图片区域最小面积占页面比例。
PDF_TEXT_PAGE_FIGURE_MIN_AREA_RATIO: float = _get_float(
    'PDF_TEXT_PAGE_FIGURE_MIN_AREA_RATIO',
    0.02,
)

# 图片区域最大面积占页面比例。超过阈值通常说明它是整页扫描图。
PDF_TEXT_PAGE_FIGURE_MAX_AREA_RATIO: float = _get_float(
    'PDF_TEXT_PAGE_FIGURE_MAX_AREA_RATIO',
    0.95,
)

# 单个文档最多额外处理多少个“文字层中的图片页”，防止几十页附件拖垮解析。
PDF_TEXT_PAGE_FIGURE_MAX_PAGES: int = _get_int(
    'PDF_TEXT_PAGE_FIGURE_MAX_PAGES',
    0,
)

# 对文字层页面中识别出的流程图是否强制跑 VLM。
# 默认 True：流程图承载业务语义，已有 OCR 文字不代表 VLM 语义描述可以被跳过。
PDF_TEXT_PAGE_FIGURE_FORCE_VLM: bool = _get_bool(
    'PDF_TEXT_PAGE_FIGURE_FORCE_VLM',
    True,
)

# 是否删除与 parsing_res_list 结构化块重复的短 OCR 碎片。
PDF_STRUCTURED_DEDUP_SHORT_OCR: bool = _get_bool(
    'PDF_STRUCTURED_DEDUP_SHORT_OCR', True
)

# OCR 行框与结构化块 bbox 的最大允许纵向间距，按块高比例计算。
PDF_STRUCTURED_DEDUP_MAX_GAP_RATIO: float = _get_float(
    'PDF_STRUCTURED_DEDUP_MAX_GAP_RATIO', 0.5
)

# ============ PDF 结构化文本二次合并 ============
# 是否把 parsing_res_list 的文本块和版面框展开文本送进统一合并器。
PDF_STRUCTURED_BLOCK_MERGE_ENABLED: bool = _get_bool(
    'PDF_STRUCTURED_BLOCK_MERGE_ENABLED', True
)

# 单次合并结果最大字符数，建议小于下游 1200 字符硬截断。
PDF_MERGE_PAGE_MAX_CHARS: int = _get_int(
    'PDF_MERGE_PAGE_MAX_CHARS', 1100
)

# 上一页正文底边达到页高该比例后，才允许跨页续句合并。
PDF_MERGE_CROSS_PAGE_PREV_BOTTOM_RATIO: float = _get_float(
    'PDF_MERGE_CROSS_PAGE_PREV_BOTTOM_RATIO', 0.85
)

# 下一页正文顶边不超过页高该比例时，才允许跨页续句合并。
PDF_MERGE_CROSS_PAGE_NEXT_TOP_RATIO: float = _get_float(
    'PDF_MERGE_CROSS_PAGE_NEXT_TOP_RATIO', 0.15
)

# 是否合并相邻页之间的续句。
PDF_MERGE_CROSS_PAGE_ENABLED: bool = _get_bool(
    'PDF_MERGE_CROSS_PAGE_ENABLED', True
)

# 同页结构化块合并时，纵向间距阈值。
PDF_MERGE_GAP_RATIO: float = _get_float(
    'PDF_MERGE_GAP_RATIO', 0.8
)

# 同页结构化块合并时，左边界偏差阈值。
PDF_MERGE_INDENT_RATIO: float = _get_float(
    'PDF_MERGE_INDENT_RATIO', 1.2
)

# 标题策略：
#   independent    = 所有 paragraph_title 一律独立
#   numbered_root  = 带编号标题作为编号树根，无编号标题独立
PDF_MERGE_TITLE_MODE: str = os.getenv(
    'PDF_MERGE_TITLE_MODE', 'numbered_root'
)

# 是否启用 PDF 章节树合并。
PDF_CHAPTER_TREE_ENABLED: bool = _get_bool(
    'PDF_CHAPTER_TREE_ENABLED', True
)

# 章节树合并时是否保留图片元素为独立元素。
# True：图片 OCR/VLM 不进入正文；False：回退旧行为。
PDF_CHAPTER_TREE_PRESERVE_IMAGE_ITEMS: bool = _get_bool(
    'PDF_CHAPTER_TREE_PRESERVE_IMAGE_ITEMS',
    True,
)

# 运行模式：
#   merge    = 直接输出章节树合并结果
#   shadow   = 只记录日志，不改变输出
#   annotate = 只给原始元素标注章节，不合并整章文本
#   off      = 完全关闭
PDF_CHAPTER_TREE_MODE: str = os.getenv(
    'PDF_CHAPTER_TREE_MODE', 'merge'
)

# 当 CHUNKING_ENABLED=true 时，是否用章节标注替代整章合并。
# 默认 True。为了回退，可设置为 false。
PDF_CHAPTER_ANNOTATE_WHEN_CHUNKING: bool = _get_bool(
    'PDF_CHAPTER_ANNOTATE_WHEN_CHUNKING',
    True,
)

# 普通 text 块即使没有 paragraph_title 标签，
# 只要以编号开头且长度不超过该值，也允许作为章节标题。
PDF_CHAPTER_HEADING_MAX_CHARS: int = _get_int(
    'PDF_CHAPTER_HEADING_MAX_CHARS', 80
)

# 无标题文档的自动章节最大页数。
# 超过后创建新的 auto 章节，避免一个 unnumbered 吞掉全文。
PDF_CHAPTER_AUTO_CHAPTER_MAX_PAGES: int = _get_int(
    'PDF_CHAPTER_AUTO_CHAPTER_MAX_PAGES',
    20,
)

# 无标题文档的自动章节最大元素数。
PDF_CHAPTER_AUTO_CHAPTER_MAX_ITEMS: int = _get_int(
    'PDF_CHAPTER_AUTO_CHAPTER_MAX_ITEMS',
    200,
)

# 无标题文档的自动章节 ID 前缀。
PDF_CHAPTER_AUTO_ID_PREFIX: str = (
    os.getenv('PDF_CHAPTER_AUTO_ID_PREFIX', 'auto').strip()
    or 'auto'
)

# 章节输出格式：
#   plain    = 标题和正文直接用换行拼接
#   markdown = 标题使用 Markdown 标题符号
PDF_CHAPTER_RENDER_FORMAT: str = os.getenv(
    'PDF_CHAPTER_RENDER_FORMAT', 'plain'
)

# 章节树是否写入 metadata。
# annotate 模式下，只在文档第一个元素上写一份轻量大纲。
PDF_CHAPTER_STORE_TREE: bool = _get_bool(
    'PDF_CHAPTER_STORE_TREE', True
)

# 是否压缩章节级 metadata。
PDF_CHAPTER_COMPACT_METADATA: bool = _get_bool(
    'PDF_CHAPTER_COMPACT_METADATA', True
)

# ============ 通用字符切片 ============
# 是否启用统一字符切片。
# false = 保持旧的 DOCX/PDF 内部分片逻辑。
CHUNKING_ENABLED: bool = _get_bool(
    'CHUNKING_ENABLED',
    True,
)

# 切片策略。
# basic    = 只按字符软硬上限、overlap、表格隔离处理。
# by_title = 额外按 Title 元素切分章节。
CHUNKING_STRATEGY: str = os.getenv(
    'CHUNKING_STRATEGY',
    'by_title',
).strip().lower()

# 硬上限：任何 chunk 的可见文本不能超过该长度。
CHUNKING_MAX_CHARACTERS: int = _get_int(
    'CHUNKING_MAX_CHARACTERS',
    600,
)

# 软上限：当前 chunk 达到该长度后，不再继续追加后续元素。
CHUNKING_NEW_AFTER_N_CHARS: int = _get_int(
    'CHUNKING_NEW_AFTER_N_CHARS',
    900,
)

# 超长元素被切开时，后续 chunk 从上一个 chunk 复制多少尾部字符。
CHUNKING_OVERLAP: int = _get_int(
    'CHUNKING_OVERLAP',
    100,
)

# 图片 chunk 续块的 overlap。
# 图片正文是「OCR 正文 + VLM 说明」拼成的一条长文本，
# 字符级 overlap 会把上块尾部的 OCR 文本和「【视觉模型识别】」片段
# 复制进下块，表现为同一张图内容重复。
# 图片是独立语义单元，续块之间不需要复制尾部，默认 0。
# 置为 >0 可一键回退到旧的 overlap 行为。
CHUNKING_IMAGE_OVERLAP: int = _get_int(
    'CHUNKING_IMAGE_OVERLAP',
    0,
)

# 是否对普通整元素组合的 chunk 也做 overlap。
# 默认 false，避免破坏正常语义边界。
CHUNKING_OVERLAP_ALL: bool = _get_bool(
    'CHUNKING_OVERLAP_ALL',
    False,
)

# by_title 策略下，小于该长度的小章节尝试向后续 pre-chunk 合并。
CHUNKING_COMBINE_TEXT_UNDER_N_CHARS: int = _get_int(
    'CHUNKING_COMBINE_TEXT_UNDER_N_CHARS',
    900,
)

# by_title 策略下，是否允许一个章节跨页。
CHUNKING_MULTIPAGE_SECTIONS: bool = _get_bool(
    'CHUNKING_MULTIPAGE_SECTIONS',
    True,
)

# 超大表格拆成 TableChunk 时，是否重复表头。
CHUNKING_REPEAT_TABLE_HEADERS: bool = _get_bool(
    'CHUNKING_REPEAT_TABLE_HEADERS',
    True,
)

# true = 超大表格保持原样，不拆成 TableChunk。
CHUNKING_SKIP_TABLE_CHUNKING: bool = _get_bool(
    'CHUNKING_SKIP_TABLE_CHUNKING',
    False,
)

# 宽表是否启用列分组；默认开启，宽表必须完成列分组。
CHUNKING_TABLE_COLUMN_GROUP_ENABLED: bool = _get_bool(
    'CHUNKING_TABLE_COLUMN_GROUP_ENABLED',
    True,
)

# 是否只处理 Excel；宽表统一方案默认处理所有可解析表格。
CHUNKING_TABLE_COLUMN_GROUP_EXCEL_ONLY: bool = _get_bool(
    'CHUNKING_TABLE_COLUMN_GROUP_EXCEL_ONLY',
    False,
)

# 达到多少列后考虑列分组。
CHUNKING_TABLE_COLUMN_GROUP_MIN_COLUMNS: int = _get_int(
    'CHUNKING_TABLE_COLUMN_GROUP_MIN_COLUMNS',
    30,
)

# 分组后“主键列 + 分组表头”的纯文本目标长度。
CHUNKING_TABLE_COLUMN_GROUP_MAX_HEADER_CHARS: int = _get_int(
    'CHUNKING_TABLE_COLUMN_GROUP_MAX_HEADER_CHARS',
    280,
)

# 每个分组都需要重复的主键列。
CHUNKING_TABLE_COLUMN_GROUP_KEY_COLUMNS: list[str] = _get_list(
    'CHUNKING_TABLE_COLUMN_GROUP_KEY_COLUMNS',
    ['部门', '产品经理组', '人员', '岗位', '队长', '小队'],
)

# 默认按字段前缀识别业务分组。
CHUNKING_TABLE_COLUMN_GROUP_PREFIXES: list[str] = _get_list(
    'CHUNKING_TABLE_COLUMN_GROUP_PREFIXES',
    ['C3', 'C2', 'C1', 'X3', 'X2', 'X1'],
)

CHUNKING_TABLE_COLUMN_GROUP_DROP_EMPTY_COLUMNS: bool = _get_bool(
    'CHUNKING_TABLE_COLUMN_GROUP_DROP_EMPTY_COLUMNS',
    True,
)

CHUNKING_TABLE_COLUMN_GROUP_DROP_EMPTY_ROWS: bool = _get_bool(
    'CHUNKING_TABLE_COLUMN_GROUP_DROP_EMPTY_ROWS',
    True,
)

# table_column_groups.yaml 的路径；为空时用项目默认路径。
CHUNKING_TABLE_COLUMN_GROUP_CONFIG_PATH: str = os.getenv(
    'CHUNKING_TABLE_COLUMN_GROUP_CONFIG_PATH',
    '',
).strip()

# 达到多少行后进入长表行分批。
CHUNKING_TABLE_LONG_MIN_ROWS: int = _get_int(
    'CHUNKING_TABLE_LONG_MIN_ROWS',
    100,
)

# 长表是否先按行批次预切。
CHUNKING_TABLE_LONG_ROW_BATCH_ENABLED: bool = _get_bool(
    'CHUNKING_TABLE_LONG_ROW_BATCH_ENABLED',
    True,
)

# 每个行批次最多多少个数据行，仅控制内存和单次处理量。
CHUNKING_TABLE_LONG_ROW_BATCH_SIZE: int = _get_int(
    'CHUNKING_TABLE_LONG_ROW_BATCH_SIZE',
    500,
)

# 长表可见文本目标，最终仍由官方 chunker 控制。
CHUNKING_TABLE_LONG_ROW_TARGET_CHARS: int = _get_int(
    'CHUNKING_TABLE_LONG_ROW_TARGET_CHARS',
    600,
)

# 单个超长行是否按单元格继续拆，默认 true。
CHUNKING_TABLE_LONG_ROW_SPLIT_OVERSIZED: bool = _get_bool(
    'CHUNKING_TABLE_LONG_ROW_SPLIT_OVERSIZED',
    True,
)

# 是否校验「每个表格切片都包含表头」。
CHUNKING_TABLE_HEADER_CHECK_ENABLED: bool = _get_bool(
    'CHUNKING_TABLE_HEADER_CHECK_ENABLED',
    True,
)

# 兼容字段：保留旧配置便于回读，但表头缺失不再触发整单失败。
# 实际能否重复表头，由列分组、异常表兜底窗口和官方 chunker 共同决定。
CHUNKING_REQUIRE_TABLE_HEADERS: bool = _get_bool(
    'CHUNKING_REQUIRE_TABLE_HEADERS',
    False,
)

# 是否启用异常表自适应兜底窗口（仅列分组失败的表使用）。
CHUNKING_TABLE_ADAPTIVE_MAX_ENABLED: bool = _get_bool(
    'CHUNKING_TABLE_ADAPTIVE_MAX_ENABLED',
    True,
)

# 异常表兜底窗口上限；普通文本和宽表分组仍使用 CHUNKING_MAX_CHARACTERS。
CHUNKING_TABLE_MAX_CHARACTERS: int = _get_int(
    'CHUNKING_TABLE_MAX_CHARACTERS',
    2000,
)

# 计算兜底表格窗口时，除两倍表头长度外额外预留的字符。
CHUNKING_TABLE_HEADER_MIN_BUDGET: int = _get_int(
    'CHUNKING_TABLE_HEADER_MIN_BUDGET',
    200,
)

# ============ 切片上下文语义 ============
# 是否给图片、表格和普通文本 chunk 补充章节、图注、表题和邻居关系。
CHUNKING_CONTEXT_ENABLED: bool = _get_bool(
    'CHUNKING_CONTEXT_ENABLED',
    True,
)

# 前后邻居各截取多少字符写入 context 和 embedding_text。
CHUNKING_CONTEXT_NEIGHBOR_CHARS: int = _get_int(
    'CHUNKING_CONTEXT_NEIGHBOR_CHARS',
    100,
)

# 是否把前文尾部和后文头部写入 embedding_text。
CHUNKING_CONTEXT_INCLUDE_NEIGHBORS: bool = _get_bool(
    'CHUNKING_CONTEXT_INCLUDE_NEIGHBORS',
    True,
)

# embedding_text 最大字符数，只限制向量化文本，不限制正式 text。
CHUNKING_CONTEXT_EMBEDDING_MAX_CHARS: int = _get_int(
    'CHUNKING_CONTEXT_EMBEDDING_MAX_CHARS',
    2000,
)

# 图注、表题候选文本的最大字符数，超过后不当作图注。
CHUNKING_CONTEXT_CAPTION_MAX_CHARS: int = _get_int(
    'CHUNKING_CONTEXT_CAPTION_MAX_CHARS',
    120,
)

# =============== docx 开关 + pdf 兜底 =====================
# 是否启用 DOCX 原生解析
DOCX_NATIVE_PARSE_ENABLED: bool = _get_bool(
    "DOCX_NATIVE_PARSE_ENABLED",
    True,
)

# 原生结果有效文字少于此值时转 PDF
DOCX_NATIVE_MIN_TEXT_CHARS: int = _get_int(
    "DOCX_NATIVE_MIN_TEXT_CHARS",
    20,
)

# 允许被识别为“正文容器”的最大列数
DOCX_NATIVE_CONTAINER_TABLE_MAX_COLUMNS: int = _get_int(
    "DOCX_NATIVE_CONTAINER_TABLE_MAX_COLUMNS",
    1,
)
# 单列表格达到此段数时视为正文容器
DOCX_NATIVE_CONTAINER_TABLE_MIN_PARAGRAPHS: int = _get_int(
    "DOCX_NATIVE_CONTAINER_TABLE_MIN_PARAGRAPHS",
    5,
)
# 单列表格有效字符达到此值时视为正文容器
DOCX_NATIVE_CONTAINER_TABLE_MIN_CHARS: int = _get_int(
    "DOCX_NATIVE_CONTAINER_TABLE_MIN_CHARS",
    300,
)

# 是否启用 DOCX 内嵌图片的 OCR+VLM
DOCX_IMAGE_OCR_VLM_ENABLED: bool = _get_bool(
    "DOCX_IMAGE_OCR_VLM_ENABLED",
    True,
)
# 图片最小边低于此值时跳过
DOCX_IMAGE_MIN_SIDE_PX: int = _get_int(
    "DOCX_IMAGE_MIN_SIDE_PX",
    80,
)
# 图片像素面积低于此值时跳过
DOCX_IMAGE_MIN_AREA_PX: int = _get_int(
    "DOCX_IMAGE_MIN_AREA_PX",
    8000,
)
# 同一图片按内容 hash 去重
DOCX_IMAGE_DEDUP_BY_HASH: bool = _get_bool(
    "DOCX_IMAGE_DEDUP_BY_HASH",
    True,
)
# 新名称：DOCX 图片识别失败时直接终止，不转 PDF。
DOCX_IMAGE_FAIL_FAST: bool = _get_bool(
    "DOCX_IMAGE_FAIL_FAST",
    True,
)

# 兼容旧环境变量，但语义改为严格失败。
DOCX_IMAGE_FALLBACK_ON_FAILURE: bool = _get_bool(
    "DOCX_IMAGE_FALLBACK_ON_FAILURE",
    DOCX_IMAGE_FAIL_FAST,
)

# ============ DOCX 内嵌对象处理 ============
# 是否启用 w:object / o:OLEObject 解析。
DOCX_EMBEDDED_OBJECT_ENABLED: bool = _get_bool(
    "DOCX_EMBEDDED_OBJECT_ENABLED",
    True,
)

# 是否把内嵌 Excel 交给 ExcelService.parse()。
DOCX_EMBEDDED_EXCEL_ENABLED: bool = _get_bool(
    "DOCX_EMBEDDED_EXCEL_ENABLED",
    True,
)

# 是否把 OLE 预览图上传 MinIO，仅用于前端回显；不影响表格文本。
DOCX_EMBEDDED_PREVIEW_UPLOAD_ENABLED: bool = _get_bool(
    "DOCX_EMBEDDED_PREVIEW_UPLOAD_ENABLED",
    False,
)

# OLE 解析失败时是否回退预览图 OCR+VLM。
DOCX_EMBEDDED_FALLBACK_IMAGE: bool = _get_bool(
    "DOCX_EMBEDDED_FALLBACK_IMAGE",
    True,
)

# OLE 解析失败且没有可用的预览图时，是否整份失败。
# True：直接报错，禁止静默丢失；False：交给上层 PDF 兜底。
DOCX_EMBEDDED_FAIL_FAST: bool = _get_bool(
    "DOCX_EMBEDDED_FAIL_FAST",
    True,
)

# 是否启用段落合并（标题/正文/编号三级规则）
# 关闭后回到"一个 Word 段落 = 一个元素"的旧行为
DOCX_PARAGRAPH_MERGE_ENABLED: bool = _get_bool(
    "DOCX_PARAGRAPH_MERGE_ENABLED",
    True,
)

# 合并后单块的最大字符数；超过即按 段落 -> 句号 -> 分号 切分（约一页正文）
DOCX_MERGE_PAGE_MAX_CHARS: int = _get_int(
    "DOCX_MERGE_PAGE_MAX_CHARS",
    1200,
)

# ============ DOCX 长文档模式 ============
# 是否启用 DOCX 长文档临时文件与分批处理。
DOCX_LONG_DOC_ENABLED: bool = _get_bool(
    "DOCX_LONG_DOC_ENABLED",
    True,
)

# 长文档判定阈值。以下都是“进入长文档模式”的阈值，不是内容上限。
DOCX_LONG_DOC_MIN_BLOCKS: int = _get_int(
    "DOCX_LONG_DOC_MIN_BLOCKS",
    3000,
)
DOCX_LONG_DOC_MIN_CHARS: int = _get_int(
    "DOCX_LONG_DOC_MIN_CHARS",
    500000,
)
DOCX_LONG_DOC_MIN_FILE_BYTES: int = _get_int(
    "DOCX_LONG_DOC_MIN_FILE_BYTES",
    50 * 1024 * 1024,
)
DOCX_LONG_DOC_MIN_IMAGE_ASSETS: int = _get_int(
    "DOCX_LONG_DOC_MIN_IMAGE_ASSETS",
    50,
)

# 正文批次大小，只控制落盘和日志频率，不限制总元素数量。
DOCX_BODY_BATCH_SIZE: int = _get_int(
    "DOCX_BODY_BATCH_SIZE",
    200,
)

# 图片批次大小，只控制单批处理数量，不限制总图片数量。
DOCX_IMAGE_BATCH_SIZE: int = _get_int(
    "DOCX_IMAGE_BATCH_SIZE",
    10,
)

# 长文档临时目录。
DOCX_LONG_DOC_TEMP_DIR: str = os.getenv(
    "DOCX_LONG_DOC_TEMP_DIR",
    os.path.join(tempfile.gettempdir(), "unstructured_parser", "docx_long_docs"),
)

# 成功后是否保留临时目录。生产建议 False。
DOCX_LONG_DOC_KEEP_TEMP_ON_SUCCESS: bool = _get_bool(
    "DOCX_LONG_DOC_KEEP_TEMP_ON_SUCCESS",
    False,
)

# 失败后是否保留临时目录。只能用于排障，生产建议 False。
DOCX_LONG_DOC_KEEP_TEMP_ON_FAILURE: bool = _get_bool(
    "DOCX_LONG_DOC_KEEP_TEMP_ON_FAILURE",
    False,
)

# ============ DOCX 图片队列 ============
# 是否启用进程内图片任务队列。
# 首次上线可先 False，长文档功能稳定后再开启。
DOCX_IMAGE_QUEUE_ENABLED: bool = _get_bool(
    "DOCX_IMAGE_QUEUE_ENABLED",
    True,
)

# 图片 worker 数。VLM 后端是单实例时建议 1。
DOCX_IMAGE_QUEUE_WORKERS: int = _get_int(
    "DOCX_IMAGE_QUEUE_WORKERS",
    1,
)

# 最多允许多少个图片资产等待处理。
# 这不是图片数量上限，只用于背压控制。
DOCX_IMAGE_QUEUE_MAX_PENDING: int = _get_int(
    "DOCX_IMAGE_QUEUE_MAX_PENDING",
    32,
)

# 任一图片资产最终失败后，是否取消其他未完成任务。
# 严格策略下建议 True。
DOCX_IMAGE_QUEUE_STOP_ON_ERROR: bool = _get_bool(
    "DOCX_IMAGE_QUEUE_STOP_ON_ERROR",
    True,
)

# ============ 统一图片任务队列（PDF / DOCX / XLSX 共用内核）============
# 公共内核位于 app/core/img_service/image_queue.py，各格式通过 adapter 接入。
# 只负责并发、去重、占位符和 resolve；不改变任何格式的识别链路。
# 每个解析任务独立创建队列实例，禁止模块级全局单例。

# 公共默认：worker 数。VLM 后端是单实例时建议 1。
IMAGE_QUEUE_WORKERS: int = _get_int("IMAGE_QUEUE_WORKERS", 1)

# 公共默认：最多允许多少个图片资产等待处理（背压，不是数量上限）。
IMAGE_QUEUE_MAX_PENDING: int = _get_int("IMAGE_QUEUE_MAX_PENDING", 32)

# 公共默认：任一图片资产最终失败后，是否取消其他未完成任务。
IMAGE_QUEUE_STOP_ON_ERROR: bool = _get_bool(
    "IMAGE_QUEUE_STOP_ON_ERROR",
    True,
)

# PDF 页内小块图片队列开关。默认关闭，保持同步链路不变。
# 注意：页级图片 / 扫描页永远不进该队列。
PDF_IMAGE_QUEUE_ENABLED: bool = _get_bool(
    "PDF_IMAGE_QUEUE_ENABLED",
    True,
)

# XLSX 图片队列开关。默认关闭，保持同步链路不变。
XLSX_IMAGE_QUEUE_ENABLED: bool = _get_bool(
    "XLSX_IMAGE_QUEUE_ENABLED",
    True,
)

# PPT 内嵌图片队列开关。默认开启，与 DOCX/PDF/XLSX 共用同一内核。
PPT_IMAGE_QUEUE_ENABLED: bool = _get_bool(
    "PPT_IMAGE_QUEUE_ENABLED",
    True,
)

# ============ Markdown 图片（对齐 WeKnora：抽取 → 过滤/去重 → OCR+VLM）============
# 总开关：关闭后 md 图片仍保留占位元素，但不调用 OCR/VLM
MD_IMAGE_OCR_VLM_ENABLED: bool = _get_bool("MD_IMAGE_OCR_VLM_ENABLED", True)
# 最小边长，低于此值跳过（对齐 WeKnora minImageDimension=64，这里沿用 DOCX 的 80）
MD_IMAGE_MIN_SIDE_PX: int = _get_int("MD_IMAGE_MIN_SIDE_PX", 80)
# 最小像素面积，低于此值跳过
MD_IMAGE_MIN_AREA_PX: int = _get_int("MD_IMAGE_MIN_AREA_PX", 8000)
# 同一图片按内容 hash 去重
MD_IMAGE_DEDUP_BY_HASH: bool = _get_bool("MD_IMAGE_DEDUP_BY_HASH", True)
# md 图片专用 VLM 提示词；留空用通用提示词
MD_IMAGE_VLM_PROMPT: str = os.getenv("MD_IMAGE_VLM_PROMPT", "")
# 是否允许抓取远程 http(s) 图片。默认关闭：解析服务可能在内网，避免 SSRF
MD_IMAGE_ALLOW_REMOTE: bool = _get_bool("MD_IMAGE_ALLOW_REMOTE", False)
# 远程图片限额（对齐 WeKnora image_resolver.go:622-628）
MD_IMAGE_REMOTE_MAX_BYTES: int = _get_int("MD_IMAGE_REMOTE_MAX_BYTES", 10 * 1024 * 1024)
MD_IMAGE_REMOTE_MAX_COUNT: int = _get_int("MD_IMAGE_REMOTE_MAX_COUNT", 30)
MD_IMAGE_REMOTE_TIMEOUT: int = _get_int("MD_IMAGE_REMOTE_TIMEOUT", 15)
# 引用解析失败时是否保留占位元素（false = 静默丢弃）
MD_IMAGE_UNRESOLVED_KEEP_PLACEHOLDER: bool = _get_bool(
    "MD_IMAGE_UNRESOLVED_KEEP_PLACEHOLDER", True
)
# 解析侧上传原图。关闭后只识别不落 MinIO，仅用于本地调试。
MD_IMAGE_UPLOAD_ENABLED: bool = _get_bool(
    "MD_IMAGE_UPLOAD_ENABLED",
    True,
)
# 图片识别外层重试：空结果和异常都算一次失败尝试。
MD_IMAGE_RECOGNIZE_WITH_RETRY: bool = _get_bool(
    "MD_IMAGE_RECOGNIZE_WITH_RETRY",
    True,
)
# 解析前是否规范化 GFM 表格，跳过代码围栏。
MD_TABLE_NORMALIZE_ENABLED: bool = _get_bool(
    "MD_TABLE_NORMALIZE_ENABLED",
    True,
)
# Markdown 编码候选；前一项失败再试下一项。
# 不允许追加 latin-1：它几乎不会抛 UnicodeDecodeError，
# 会把乱码文档伪装成“解码成功”，导致错误内容进入索引。
MD_ENCODING_CANDIDATES: list[str] = _get_list(
    "MD_ENCODING_CANDIDATES",
    ["utf-8-sig", "utf-8", "gb18030", "gb2312", "gbk", "big5"],
)
# Markdown 切片使用标题感知策略。
MD_CHUNKING_STRATEGY: str = os.getenv(
    "MD_CHUNKING_STRATEGY",
    "by_title",
).strip().lower()
MD_CHUNKING_MULTIPAGE_SECTIONS: bool = _get_bool(
    "MD_CHUNKING_MULTIPAGE_SECTIONS",
    True,
)

# ============ Excel（xlsx）图片（对齐 WeKnora 的过滤 + 本仓库 OCR/VLM）============
# 总开关：关闭后正文仍解析，图片只保留占位元素
XLSX_IMAGE_OCR_VLM_ENABLED: bool = _get_bool(
    "XLSX_IMAGE_OCR_VLM_ENABLED",
    True,
)
# 单 workbook 最多处理多少张图片，避免恶意大文件拖死 OCR/VLM
XLSX_IMAGE_MAX_COUNT: int = _get_int(
    "XLSX_IMAGE_MAX_COUNT",
    200,
)
# 最小边长，低于此值跳过
XLSX_IMAGE_MIN_SIDE_PX: int = _get_int(
    "XLSX_IMAGE_MIN_SIDE_PX",
    80,
)
# 最小像素面积，低于此值跳过
XLSX_IMAGE_MIN_AREA_PX: int = _get_int(
    "XLSX_IMAGE_MIN_AREA_PX",
    8000,
)
# 同一图片按内容 SHA-256 去重
XLSX_IMAGE_DEDUP_BY_HASH: bool = _get_bool(
    "XLSX_IMAGE_DEDUP_BY_HASH",
    True,
)
# Excel 图片专用 VLM 提示词；留空使用通用提示词
XLSX_IMAGE_VLM_PROMPT: str = os.getenv(
    "XLSX_IMAGE_VLM_PROMPT",
    "",
)
# 是否允许为 =IMAGE(url) 联网取图。默认关闭，避免 SSRF 和内网探测
XLSX_IMAGE_ALLOW_REMOTE: bool = _get_bool(
    "XLSX_IMAGE_ALLOW_REMOTE",
    False,
)
# 远程图片限制
XLSX_IMAGE_REMOTE_MAX_BYTES: int = _get_int(
    "XLSX_IMAGE_REMOTE_MAX_BYTES",
    10 * 1024 * 1024,
)
XLSX_IMAGE_REMOTE_MAX_COUNT: int = _get_int(
    "XLSX_IMAGE_REMOTE_MAX_COUNT",
    30,
)
XLSX_IMAGE_REMOTE_TIMEOUT: int = _get_int(
    "XLSX_IMAGE_REMOTE_TIMEOUT",
    15,
)
# 图片未识别时是否保留可追溯占位元素
XLSX_IMAGE_KEEP_PLACEHOLDER: bool = _get_bool(
    "XLSX_IMAGE_KEEP_PLACEHOLDER",
    True,
)
# 是否让 partition_xlsx 生成 text_as_html。
# 默认 False：先保持现有 xlsx 文本输出，单独用开关控制行为变更。
XLSX_TABLE_STRUCTURE_ENABLED: bool = _get_bool(
    "XLSX_TABLE_STRUCTURE_ENABLED",
    True,
)

# ---------- Excel 多工作表识别 ----------
# 是否在每个工作表的第一个元素前插入边界标记（Title）。
# chunk_service 以标记为硬边界：先切断上一张表的 pending，再丢弃标记。
XLSX_SHEET_MARKER_ENABLED: bool = _get_bool(
    "XLSX_SHEET_MARKER_ENABLED",
    True,
)

# 是否在日志中输出每张工作表的元素数量。
XLSX_LOG_SHEET_COUNTS: bool = _get_bool(
    "XLSX_LOG_SHEET_COUNTS",
    True,
)

# True = 只要存在「声明了但没解析出元素」的工作表就整单失败；
# False = 仅记录 warning 日志，继续返回已解析内容（灰度期默认）。
XLSX_REQUIRE_ALL_SHEETS: bool = _get_bool(
    "XLSX_REQUIRE_ALL_SHEETS",
    False,
)

# True = openpyxl 因非法 sqref（逗号分隔等）读不了时，
#        重写 worksheet XML 的 sqref 后重试一次；
# False = 直接报错，行为与改动前一致。
XLSX_REPAIR_INVALID_SQREF: bool = _get_bool(
    "XLSX_REPAIR_INVALID_SQREF",
    True,
)

# 是否把 Excel 表格首行当表头（补 <thead>），配合 repeat_table_headers。
XLSX_TABLE_FIRST_ROW_AS_HEADER: bool = _get_bool(
    "XLSX_TABLE_FIRST_ROW_AS_HEADER",
    True,
)

# ============ PPT / PPTX 解析 ============
# PPT 解析总开关。
PPT_PARSER_ENABLED: bool = _get_bool(
    "PPT_PARSER_ENABLED",
    True,
)

# 是否解析演讲者备注（slide.notes_slide）。
# 备注通常是内部草稿/口播稿，默认 False 不入知识库；
# 开启后产出 ppt_item_kind="notes"，shape_order 记为 10**9（排在整页元素之后）。
PPT_INCLUDE_NOTES: bool = _get_bool(
    "PPT_INCLUDE_NOTES",
    True,
)

# 幻灯片内嵌图片是否跑 OCR + VLM。
# 关闭后 _recognize_image_refs() 直接返回空列表 —— 图片既不识别也不留占位元素。
PPT_IMAGE_OCR_VLM_ENABLED: bool = _get_bool(
    "PPT_IMAGE_OCR_VLM_ENABLED",
    True,
)

# 是否把图片本体上传到主服务 MinIO（复用 /v1/internal/images/upload）。
PPT_IMAGE_UPLOAD_ENABLED: bool = _get_bool(
    "PPT_IMAGE_UPLOAD_ENABLED",
    True,
)

# 每张幻灯片最多处理多少张图片（按 slide 内 shape 顺序取前 N 张）。
# 0 = 不限。
PPT_IMAGE_MAX_PER_SLIDE: int = _get_int(
    "PPT_IMAGE_MAX_PER_SLIDE",
    0,
)

# 是否允许矢量图（.wmf/.emf/.svg）栅格化后参与识别。
# True 时经 _rasterize_with_imagemagick() 调 ImageMagick 的 convert 转 PNG；
# False 时这类图片直接跳过（记 warning），只处理 PNG/JPG 等位图。
# ⚠️ 依赖容器内 /usr/bin/convert 存在（见 Dockerfile 的 imagemagick），缺失时是静默跳过而不是报错，排障时容易误判为图。
PPT_RASTERIZE_VECTOR_ENABLED: bool = _get_bool(
    "PPT_RASTERIZE_VECTOR_ENABLED",
    True,
)

# ============ PPT 内嵌音频 / 视频 ============
# 总开关。
PPT_MEDIA_AV_ENABLED: bool = _get_bool(
    "PPT_MEDIA_AV_ENABLED",
    False,
)

# 是否上传原始音频/视频（走 PPT_MEDIA_AV_STORAGE_API_URL）。
# 关闭时只做转写、不保留媒体对象，metadata 记 media_upload_status="disabled"。
# 上传失败时若 object_created=true 会自动回滚删除，避免留下孤儿对象。
PPT_MEDIA_AV_UPLOAD_ENABLED: bool = _get_bool(
    "PPT_MEDIA_AV_UPLOAD_ENABLED",
    True,
)

# 是否调用 ASR 转写。
# 关闭时在上传之后产出 media_parse_status="transcription_disabled" 占位，
# 不再请求 ASR 服务。
PPT_MEDIA_AV_TRANSCRIBE_ENABLED: bool = _get_bool(
    "PPT_MEDIA_AV_TRANSCRIBE_ENABLED",
    True,
)

# 每张幻灯片最多抽取多少个媒体（音频+视频合计）。
# 0 = 不限。超出的媒体保留为 media_parse_status="limit_exceeded" 占位。
PPT_MEDIA_AV_MAX_PER_SLIDE: int = _get_int(
    "PPT_MEDIA_AV_MAX_PER_SLIDE",
    2,
)

# 单个媒体文件字节上限。两处生效：
#   1) 抽取阶段超出即放弃（error=media_limit_exceeded:*）；
#   2) 上传前再校验一次（media_too_large），防止绕过第一道。
PPT_MEDIA_AV_MAX_BYTES: int = _get_int(
    "PPT_MEDIA_AV_MAX_BYTES",
    100 * 1024 * 1024,
)

# ---------- ASR（语音转文字）----------
# 调用由 PPT_MEDIA_AV_TRANSCRIBE_ENABLED 控制，与总开关共同生效。
PPT_MEDIA_AV_ASR_API_URL: str = os.getenv(
    "PPT_MEDIA_AV_ASR_API_URL",
    "",
).strip()

# ASR 鉴权。非空时作为 Bearer Token 发送；端点不需要鉴权时留空。
PPT_MEDIA_AV_ASR_API_KEY: str = os.getenv(
    "PPT_MEDIA_AV_ASR_API_KEY",
    "",
).strip()

# 转写模型名。默认 whisper-1（OpenAI 兼容端点通用名）。
PPT_MEDIA_AV_ASR_MODEL: str = os.getenv(
    "PPT_MEDIA_AV_ASR_MODEL",
    "whisper-1",
).strip()

# 转写语种提示（ISO-639-1，如 zh / en）。留空则交给模型自动判定。
PPT_MEDIA_AV_ASR_LANGUAGE: str = os.getenv(
    "PPT_MEDIA_AV_ASR_LANGUAGE",
    "zh",
).strip()

# ASR 响应格式。verbose_json 才能拿到 segments / duration（用于
# asr_segments / asr_duration_ms 落 metadata 与后续按时间定位）。
PPT_MEDIA_AV_ASR_RESPONSE_FORMAT: str = os.getenv(
    "PPT_MEDIA_AV_ASR_RESPONSE_FORMAT",
    "verbose_json",
).strip()

# 单次 ASR 请求超时（秒）。一段几分钟的会议录音转写常需数十秒，给足余量。
PPT_MEDIA_AV_ASR_TIMEOUT: int = _get_int(
    "PPT_MEDIA_AV_ASR_TIMEOUT",
    600,
)

# ASR 最大尝试次数（含首次）。失败按下面 delay 线性退避重试。
PPT_MEDIA_AV_ASR_MAX_ATTEMPTS: int = _get_int(
    "PPT_MEDIA_AV_ASR_MAX_ATTEMPTS",
    2,
)

# ASR 重试前等待秒数（第 n 次等待 = delay * n）。
PPT_MEDIA_AV_ASR_RETRY_DELAY_SECONDS: float = _get_float(
    "PPT_MEDIA_AV_ASR_RETRY_DELAY_SECONDS",
    1.0,
)

# ffmpeg 可执行文件路径。仅当媒体是视频时需要：
# 先抽成 16kHz 单声道 PCM wav 再送 ASR；纯音频文件不经过 ffmpeg。
PPT_MEDIA_AV_FFMPEG_PATH: str = os.getenv(
    "PPT_MEDIA_AV_FFMPEG_PATH",
    "ffmpeg",
).strip()

# ffmpeg 抽音轨超时（秒）。
PPT_MEDIA_AV_FFMPEG_TIMEOUT: int = _get_int(
    "PPT_MEDIA_AV_FFMPEG_TIMEOUT",
    600,
)

# 同一份音频是否复用转写结果（进程内缓存，不落盘）。
# 缓存键 = media_ref | sha256(音频) | asr_model | asr_language，
# 因此同一段音频在多个 slide 重复引用时只请求一次 ASR。
PPT_MEDIA_AV_REUSE_TRANSCRIPT_BY_HASH: bool = _get_bool(
    "PPT_MEDIA_AV_REUSE_TRANSCRIPT_BY_HASH",
    True,
)

# ---------- 音视频存储（回传到 reemoon-ai-sys）----------
# 复用图片接口的同一套鉴权：INTERNAL_IMAGE_UPLOAD_TOKEN
# + IMAGE_STORAGE_AUTH_ENABLED，走 X-Internal-Token 头。
PPT_MEDIA_AV_STORAGE_API_URL: str = os.getenv(
    "PPT_MEDIA_AV_STORAGE_API_URL",
    "http://127.0.0.1:9999/v1/internal/media/upload",
).strip()

# 媒体回滚删除接口（上传成功但后续转写失败时调用）。
PPT_MEDIA_AV_STORAGE_DELETE_API_URL: str = os.getenv(
    "PPT_MEDIA_AV_STORAGE_DELETE_API_URL",
    "http://127.0.0.1:9999/v1/internal/media/delete",
).strip()

# 媒体上传/删除请求超时（秒）。音视频体积大，比图片的 30 秒放宽。
PPT_MEDIA_AV_STORAGE_TIMEOUT: int = _get_int(
    "PPT_MEDIA_AV_STORAGE_TIMEOUT",
    120,
)

# 媒体上传最大尝试次数（含首次）；仅连接错误 / 超时 / 5xx / 429 会重试。
PPT_MEDIA_AV_STORAGE_MAX_ATTEMPTS: int = _get_int(
    "PPT_MEDIA_AV_STORAGE_MAX_ATTEMPTS",
    3,
)

# 媒体上传重试前等待秒数（第 n 次等待 = delay * backoff^(n-1)，backoff 固定 2）。
PPT_MEDIA_AV_STORAGE_RETRY_DELAY_SECONDS: float = _get_float(
    "PPT_MEDIA_AV_STORAGE_RETRY_DELAY_SECONDS",
    1.0,
)
