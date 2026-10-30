"""Pdf 配置。"""

import os

from app.core.utils.env import _get_bool, _get_float, _get_int
from .storage_config import IMAGE_UPLOAD_BEFORE_RECOGNIZE

__all__ = [
    "OCR_MAX_PAGES",
    "OCR_PAGE_BATCH_SIZE",
    "OCR_HARD_MAX_PAGES",
    "OCR_PDF_RENDER_SCALE",
    "OCR_PDF_RENDER_MAX_SIDE",
    "OCR_PDF_JPEG_QUALITY",
    "PDF_FIGURE_ENABLED",
    "PDF_FIGURE_LABELS",
    "PDF_FIGURE_ENGINE",
    "PDF_FIGURE_MIN_SCORE",
    "PDF_FIGURE_MIN_PX",
    "PDF_FIGURE_MIN_AREA_RATIO",
    "PDF_FIGURE_MAX_AREA_RATIO",
    "PDF_FIGURE_TABLE_IOU",
    "PDF_FIGURE_DEDUP_IOU",
    "PDF_FIGURE_DEDUP_RATIO",
    "PDF_FIGURE_MAX_PER_PAGE",
    "PDF_FIGURE_CROP_PAD",
    "PDF_FIGURE_OCR_MAX_CHARS",
    "PDF_FIGURE_VLM_MAX_CHARS",
    "PDF_FIGURE_VLM_PROMPT",
    "OCR_PAGE_WORKERS",
    "PDF_PAGE_VLM_MIN_OCR_CHARS",
    "PDF_FIGURE_VLM_MODE",
    "PDF_FIGURE_REUSE_PAGE_OCR",
    "PDF_FIGURE_VLM_MIN_OCR_CHARS",
    "PDF_FIGURE_VLM_FORCE_LABELS",
    "PDF_FIGURE_SKIP_VLM_LABELS",
    "PDF_FIGURE_SKIP_LABELS",
    "PDF_PAGE_VLM_ENABLED",
    "PDF_PAGE_VLM_MODE",
    "PDF_PAGE_VLM_CONTENT_TYPE",
    "PDF_PAGE_VLM_MAX_CHARS",
    "PDF_PAGE_VLM_MAX_PAGES",
    "PDF_VLM_TIME_BUDGET_SECONDS",
    "PDF_PAGE_VLM_AS_OCR_CONTEXT",
    "PDF_PAGE_VLM_PROMPT",
    "PDFPLUMBER_TABLE_ENABLED",
    "PDFPLUMBER_TABLE_TEXT_FALLBACK",
    "PDFPLUMBER_TABLE_MIN_ROWS",
    "PDFPLUMBER_TABLE_MIN_COLS",
    "PDFPLUMBER_TABLE_MIN_MATCH_CHARS",
    "PDFPLUMBER_TABLE_DEDUP_BBOX_OVERLAP",
    "PDFPLUMBER_TABLE_DEDUP_REQUIRE_BBOX",
    "STRUCTURED_OUTPUT_DEFAULT_VIEW",
    "STRUCTURED_TABLE_NORMALIZE_TEXT",
    "STRUCTURED_TABLE_ENABLED",
    "HEADER_FOOTER_ENABLED",
    "HEADER_FOOTER_MIN_REPEAT_PAGES",
    "HEADER_FOOTER_BOTTOM_RATIO",
    "HEADER_FOOTER_TABLE_MAX_ROWS",
    "HEADER_FOOTER_TABLE_CELL_MAX_CHARS",
    "HEADER_FOOTER_TABLE_REQUIRE_REPEAT",
    "HEADER_FOOTER_TABLE_REQUIRE_TOP",
    "HEADER_FOOTER_TOP_RATIO",
    "HEADER_FOOTER_MASK_DIGITS",
    "PDF_TEXT_PAGE_FIGURE_ENABLED",
    "PDF_TEXT_PAGE_FIGURE_TAGS",
    "PDF_TEXT_PAGE_FIGURE_INCLUDE_UNTAGGED",
    "PDF_TEXT_PAGE_FIGURE_MIN_SIDE",
    "PDF_TEXT_PAGE_FIGURE_MIN_AREA_RATIO",
    "PDF_TEXT_PAGE_FIGURE_MAX_AREA_RATIO",
    "PDF_TEXT_PAGE_FIGURE_MAX_PAGES",
    "PDF_TEXT_PAGE_FIGURE_FORCE_VLM",
    "PDF_STRUCTURED_DEDUP_SHORT_OCR",
    "PDF_STRUCTURED_DEDUP_MAX_GAP_RATIO",
    "PDF_STRUCTURED_BLOCK_MERGE_ENABLED",
    "PDF_MERGE_PAGE_MAX_CHARS",
    "PDF_MERGE_CROSS_PAGE_PREV_BOTTOM_RATIO",
    "PDF_MERGE_CROSS_PAGE_NEXT_TOP_RATIO",
    "PDF_MERGE_CROSS_PAGE_ENABLED",
    "PDF_MERGE_GAP_RATIO",
    "PDF_MERGE_INDENT_RATIO",
    "PDF_MERGE_TITLE_MODE",
    "PDF_CHAPTER_TREE_ENABLED",
    "PDF_CHAPTER_TREE_PRESERVE_IMAGE_ITEMS",
    "PDF_CHAPTER_TREE_MODE",
    "PDF_CHAPTER_ANNOTATE_WHEN_CHUNKING",
    "PDF_CHAPTER_HEADING_MAX_CHARS",
    "PDF_CHAPTER_AUTO_CHAPTER_MAX_PAGES",
    "PDF_CHAPTER_AUTO_CHAPTER_MAX_ITEMS",
    "PDF_CHAPTER_AUTO_ID_PREFIX",
    "PDF_CHAPTER_RENDER_FORMAT",
    "PDF_CHAPTER_STORE_TREE",
    "PDF_CHAPTER_COMPACT_METADATA",
    "PDF_FIGURE_UPLOAD_BEFORE_RECOGNIZE",
    "PDFPLUMBER_TABLE_CELL_MAX_CHARS",
]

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
# 历史配置，仅为兼容旧环境变量保留。页级 OCR/VLM 已在代码层强制逐页执行。
OCR_PAGE_WORKERS: int = _get_int('OCR_PAGE_WORKERS', 1)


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


# 页眉表格是否必须"跨页重复"才判定。
# true（默认）：同一张表在 >= HEADER_FOOTER_MIN_REPEAT_PAGES 页出现才算页眉，
#              避免把正文里的 4 行以内小表格误删。
# false：退回旧行为，只看行数与 cell 长度。
HEADER_FOOTER_TABLE_REQUIRE_REPEAT: bool = _get_bool(
    "HEADER_FOOTER_TABLE_REQUIRE_REPEAT",
    True,
)


# 页眉表格是否必须落在页面顶部区域（bbox 底边 <= 页高 * HEADER_FOOTER_TOP_RATIO）。
# true（默认）：与文字页眉口径一致。
# false：不校验位置。
HEADER_FOOTER_TABLE_REQUIRE_TOP: bool = _get_bool(
    "HEADER_FOOTER_TABLE_REQUIRE_TOP",
    True,
)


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


# PDF 页内裁剪图单独覆盖总开关；不显式配置时跟随总开关。
PDF_FIGURE_UPLOAD_BEFORE_RECOGNIZE: bool = _get_bool(
    'PDF_FIGURE_UPLOAD_BEFORE_RECOGNIZE',
    IMAGE_UPLOAD_BEFORE_RECOGNIZE,
)


# 单个 cell 超过此字符数，视为「正文被页眉表格误吞」，需拆离成独立文字元素
PDFPLUMBER_TABLE_CELL_MAX_CHARS: int = _get_int(
    "PDFPLUMBER_TABLE_CELL_MAX_CHARS",
    300,
)

