"""文档入库切片元数据的轻量字段白名单和限制。

**原样移植**，唯一来源（只读参考，未修改）：
    ``D:\\Code\\reemoon-ai-develop\\reemoon-ai-sys\\app\\constants\\ingest_metadata.py``
    逐项对应关系见每一项的 ``ingest_metadata.py:行号`` 注释。

另附两处从 ``app/ai/ingest/ingest_file.py`` 移植的常量：
    * ``HTML_TAG_RE``        ← ingest_file.py:50-52  ``_HTML_TAG_RE``
    * ``TABLE_HTML_TAG_RE``  ← ingest_file.py:56-60  ``_TABLE_HTML_TAG_RE``
    * ``MILVUS_INGEST_ONLY_FIELDS`` / ``RESERVED_MILVUS_FIELDS``
                             ← ingest_file.py:437-439 / 442-450

⚠️ 源文件里的 ``LIGHT_METADATA_FIELDS`` 存在**重复项**（``pre_chunked``、
``chunking_owner`` 各出现两次：ingest_metadata.py:22-23 与 123-124）。
本移植**保留重复**以保证逐项一致，不去重（去重会改变元数据写入顺序中
"先出现的键"语义，虽然对 dict 赋值无影响，但会破坏与源文件的逐项可比对性）。
"""

import re

# --------------------------------------------------------------------------- #
# ingest_metadata.py:8-137  LIGHT_METADATA_FIELDS
# --------------------------------------------------------------------------- #
# 只写入轻量、可定位、可用于分组或审计的解析器字段。
# 正文、表格 HTML（text_as_html）、完整章节树等大数据不进入 chunk metadata。
# OCR / VLM 原文（ocr_text / vlm_description）为**按需开放**字段：
# 一是会明显增大 metadata 体积，二是上游文本长度本身无硬保证，
# 因此必须在 METADATA_TEXT_LIMITS 里给出上限（否则会落到 500 字默认值被二次截断）。
LIGHT_METADATA_FIELDS = (
    "filename",
    "page",
    "page_index",
    "bbox",
    "bbox_space",
    "ocr_page_size",
    "pdf_page_size",
    "source_pages",
    "ocr_bbox",
    "chunking_strategy",
    "chunking_scope",
    # 解析侧最终切片契约（Markdown 链路已全量下沉到 unstructured_parser）：
    # 主服务据 pre_chunked / chunking_owner 判断是否跳过二次切片。
    "pre_chunked",
    "chunking_owner",
    "chunk_count",
    "parser_chunk_index",
    "chunk_group_id",
    "chunk_group_index",
    "chunk_group_count",
    "chunk_source_count",
    "is_continuation",
    "chapter_id",
    "chapter_number",
    "chapter_title",
    "chapter_level",
    "chapter_path",
    "parent_chapter_id",
    "chapter_merge_count",
    "chapter_part",
    "chapter_part_count",
    "chapter_split_reason",
    "chapter_meta_ref",
    "block_label",
    "block_id",
    "block_order",
    "merge_origin",
    "parser_engine",
    "native_parse",
    "converted_from",
    "converted_to",
    "doc_conversion_engine",
    "fallback_from",
    "fallback_reason",
    "table_id",
    "table_index",
    "num_carried_over_header_rows",
    "table_header_text",
    "table_text",
    "image_origin",
    "image_minio_bucket",
    "image_minio_path",
    "image_upload_status",
    "image_upload_error",
    "image_mime_type",
    "image_table_content_type",
    "caption",
    "ocr_block_count",
    # OCR 版面还原文本（image_recognizer.merge 写入）
    "ocr_text",
    # VLM 语义描述（image_recognizer.merge 写入）
    "vlm_description",
    # 该元素最终包含哪些分段：['ocr'] / ['vlm'] / ['ocr','vlm']（pdf_figures 写入）
    "text_sections",
    "vlm_model",
    "vlm_type",
    "vlm_attempted",
    "vlm_result_status",
    "vlm_decision_reason",
    "text_section",
    "page_label",
    "figure_label",
    "figure_score",
    "figure_bbox",
    "figure_bbox_ocr",
    "figure_page_source",
    "forced_figure_page",
    "layout_frame_line",
    "layout_frame_from_table",
    "docx_image_index",
    "docx_relationship_id",
    "docx_image_part",
    "docx_image_content_type",
    "docx_image_context",
    "docx_nesting_level",
    "docx_table_index",
    "docx_merge_role",
    "docx_merge_source_paragraphs",
    "docx_merge_rule",
    "docx_heading_level",
    "docx_merge_depth",
    "docx_merge_root_depth",
    "docx_numbering_prefix",
    "docx_split_index",
    "docx_split_total",
    "md_image_index",
    "md_image_ref",
    "md_image_kind",
    "md_image_error",
    "md_image_resolved",
    "md_image_mime_type",
    "md_image_base64_len",
    "md_image_url",
    "xlsx_image_origin",
    "xlsx_sheet",
    "xlsx_sheet_index",
    "xlsx_row",
    "xlsx_col",
    "xlsx_image_id",
    "xlsx_image_bytes",
    "xlsx_image_mime_type",
    "xlsx_image_resolved",
    "xlsx_image_error",
    "original_filename",
    "pre_chunked",
    "chunking_owner",
    "ppt_slide_number",
    "ppt_slide_index",
    "ppt_shape_id",
    "ppt_shape_name",
    "ppt_shape_type",
    "ppt_shape_order",
    "ppt_media_order",
    "ppt_media_ref",
    "ppt_paragraph_index",
    "ppt_notes",
    "ppt_item_kind",
    "ppt_bbox",
)

# ingest_metadata.py:139-154
LIGHT_CONTEXT_FIELDS = (
    "section_path",
    "chapter_id",
    "chapter_number",
    "chapter_title",
    "chapter_level",
    "parent_chapter_id",
    "caption",
    "page",
    "bbox",
    "group_id",
    "prev_chunk_id",
    "next_chunk_id",
    "context_prev_chunk_id",
    "context_next_chunk_id",
)

# ingest_metadata.py:156-165
# 只允许这些语义型字段进入 dense embedding。
# 这里控制的是“送给 Ollama 的文本”，不改变原始 metadata 落库。
EMBED_METADATA_WHITELIST = (
    "element_type",
    "chapter_title",
    "chapter_path",
    "section_path",
    "caption",
    "table_header_text",
)

# ingest_metadata.py:167-173
# 允许进入 LLM metadata 渲染的字段。
# 该白名单必须保持很小，否则 SentenceSplitter 仍会按 LLM metadata 缩小正文预算。
LLM_METADATA_WHITELIST = (
    "element_type",
    "source",
    "page",
)

# ingest_metadata.py:175-177
# 仅供 LlamaIndex embedding 使用的临时 metadata key。
# 该 key 不落 Milvus metadata JSON。
EMBEDDING_METADATA_KEY = "embedding_metadata"

# ingest_metadata.py:179-192
METADATA_TEXT_LIMITS = {
    "caption": 200,
    "chapter_title": 300,
    "table_header_text": 500,
    # 解析侧生成的表格纯文本，供入库侧做 dense 输入（不落 Milvus metadata）。
    # 上限取 Milvus VARCHAR 允许的最大值，避免在入库前被二次截断。
    "table_text": 20000,
    # OCR / VLM 原文上限。上游各链路自身的截断值（供对照调整）：
    #   PDF_FIGURE_OCR_MAX_CHARS=600、PDF_FIGURE_VLM_MAX_CHARS=450、
    #   IMG_MERGE_DESC_MAX_CHARS=1200、PDF_PAGE_VLM_MAX_CHARS=800。
    # ⚠️ 此处若小于上游上限，会在这里被二次截断（尾部丢失并补 "..."）。
    "ocr_text": 600,
    "vlm_description": 200,
}

# ingest_metadata.py:194-197
DEFAULT_METADATA_TEXT_LIMIT = 500
MAX_LIGHT_SEQUENCE_ITEMS = 64
MAX_SOURCE_ELEMENT_IDS = 64
SOURCE_ELEMENT_ID_HEAD_TAIL = 16

# --------------------------------------------------------------------------- #
# ingest_file.py:50-52  _HTML_TAG_RE
# --------------------------------------------------------------------------- #
# 只匹配真正的 HTML 标签（标签名必须以字母开头）。
# 不能用 r"<[^>]+>"：它会把单元格正文里的占位符误判成 HTML，
# 例如 "<|设计经验|>"，导致整单被拒绝入库。
HTML_TAG_RE = re.compile(
    r"</?[A-Za-z][A-Za-z0-9:_-]*(?:\s[^<>]*)?/?>"
)

# 源文件中的私有别名（保持同名，便于逐行对照）
_HTML_TAG_RE = HTML_TAG_RE

# --------------------------------------------------------------------------- #
# ingest_file.py:56-60  _TABLE_HTML_TAG_RE
# --------------------------------------------------------------------------- #
# table_text 只允许出现普通文本；这里只拦解析器生成的表格结构标签，避免
# 把表格单元格中的 <token>、XML 示例等正常业务内容误判为 HTML 残留。
TABLE_HTML_TAG_RE = re.compile(
    r"</?(?:table|thead|tbody|tfoot|tr|td|th|caption|colgroup|col)"
    r"(?:\s[^<>]*)?/?>",
    re.IGNORECASE,
)

_TABLE_HTML_TAG_RE = TABLE_HTML_TAG_RE

# --------------------------------------------------------------------------- #
# ingest_file.py:437-450
# --------------------------------------------------------------------------- #
# 仅用于 LlamaIndex 入库链路、不得写入 Milvus metadata JSON 的临时字段。
MILVUS_INGEST_ONLY_FIELDS = frozenset({
    EMBEDDING_METADATA_KEY,
})

# 源文件中的私有别名
_MILVUS_INGEST_ONLY_FIELDS = MILVUS_INGEST_ONLY_FIELDS

# Milvus 记录中已占用的字段名，其余解析器元数据统一收进 metadata(map)
RESERVED_MILVUS_FIELDS = frozenset({
    "id", "vector", "text", "doc_id", "chunk_id", "kb_code", "parent_id",
    "source", "file_name", "element_type", "chunk_index", "tags", "metadata",
    "level", "effective_level", "is_deleted", "disabled", "created_at",
    "business_domain_code", "business_domain_id", "knowledge_base_id",
    "document_id",
    # 解析侧表格纯文本：仅用于入库时计算 dense 向量，不落 Milvus metadata JSON。
    "table_text",
})

_RESERVED_MILVUS_FIELDS = RESERVED_MILVUS_FIELDS

# --------------------------------------------------------------------------- #
# 本服务补充：TextTruncator 的类级默认值（text_cleaner.py:11）
# --------------------------------------------------------------------------- #
DEFAULT_MAX_TEXT_LENGTH = 1200

__all__ = [
    "DEFAULT_MAX_TEXT_LENGTH",
    "DEFAULT_METADATA_TEXT_LIMIT",
    "EMBEDDING_METADATA_KEY",
    "EMBED_METADATA_WHITELIST",
    "HTML_TAG_RE",
    "LIGHT_CONTEXT_FIELDS",
    "LIGHT_METADATA_FIELDS",
    "LLM_METADATA_WHITELIST",
    "MAX_LIGHT_SEQUENCE_ITEMS",
    "MAX_SOURCE_ELEMENT_IDS",
    "METADATA_TEXT_LIMITS",
    "MILVUS_INGEST_ONLY_FIELDS",
    "RESERVED_MILVUS_FIELDS",
    "SOURCE_ELEMENT_ID_HEAD_TAIL",
    "TABLE_HTML_TAG_RE",
]
