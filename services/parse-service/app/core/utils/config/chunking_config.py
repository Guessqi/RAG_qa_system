"""Chunking 配置。"""

import os

from app.core.utils.env import _get_bool, _get_int
from ._helpers import _get_list

__all__ = [
    "CHUNKING_ENABLED",
    "CHUNKING_STRATEGY",
    "CHUNKING_MAX_CHARACTERS",
    "CHUNKING_NEW_AFTER_N_CHARS",
    "CHUNKING_OVERLAP",
    "CHUNKING_IMAGE_OVERLAP",
    "CHUNKING_OVERLAP_ALL",
    "CHUNKING_COMBINE_TEXT_UNDER_N_CHARS",
    "CHUNKING_MULTIPAGE_SECTIONS",
    "CHUNKING_REPEAT_TABLE_HEADERS",
    "CHUNKING_SKIP_TABLE_CHUNKING",
    "CHUNKING_TABLE_COLUMN_GROUP_ENABLED",
    "CHUNKING_TABLE_COLUMN_GROUP_EXCEL_ONLY",
    "CHUNKING_TABLE_COLUMN_GROUP_MIN_COLUMNS",
    "CHUNKING_TABLE_COLUMN_GROUP_MAX_HEADER_CHARS",
    "CHUNKING_TABLE_COLUMN_GROUP_KEY_COLUMNS",
    "CHUNKING_TABLE_COLUMN_GROUP_DROP_EMPTY_COLUMNS",
    "CHUNKING_TABLE_COLUMN_GROUP_DROP_EMPTY_ROWS",
    "CHUNKING_TABLE_COLUMN_GROUP_CONFIG_PATH",
    "CHUNKING_TABLE_LONG_MIN_ROWS",
    "CHUNKING_TABLE_LONG_ROW_BATCH_ENABLED",
    "CHUNKING_TABLE_LONG_ROW_BATCH_SIZE",
    "CHUNKING_TABLE_LONG_ROW_SPLIT_OVERSIZED",
    "CHUNKING_TABLE_HEADER_CHECK_ENABLED",
    "CHUNKING_REQUIRE_TABLE_HEADERS",
    "CHUNKING_TABLE_ADAPTIVE_MAX_ENABLED",
    "CHUNKING_TABLE_MAX_CHARACTERS",
    "CHUNKING_TABLE_HEADER_MIN_BUDGET",
    "CHUNKING_CONTEXT_ENABLED",
    "CHUNKING_CONTEXT_NEIGHBOR_CHARS",
    "CHUNKING_CONTEXT_INCLUDE_NEIGHBORS",
    "CHUNKING_CONTEXT_EMBEDDING_MAX_CHARS",
    "CHUNKING_CONTEXT_CAPTION_MAX_CHARS",
]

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


# 列分组前缀**不在环境变量里配置**：
# 唯一来源是 config/table_column_groups.yaml 的 defaults.groups[].prefixes
# （见 chunking/table_column_grouper.py:20-24、:744-746、:772）。
# 历史上这里有个 CHUNKING_TABLE_COLUMN_GROUP_PREFIXES 但从未被切片逻辑读取，
# 已于 2026-10-14 删除，避免运维误以为可以调参。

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


# 长表可见文本目标**不在环境变量里配置**：
# 实际生效的是 CHUNKING_TABLE_MAX_CHARACTERS（见下方，默认 2000），
# 由 chunking/table_row_batcher.py:466-472 与 chunking/chunk_service.py:329 消费。
# 历史上这里有个 CHUNKING_TABLE_LONG_ROW_TARGET_CHARS 但从未被读取，
# 已于 2026-10-14 删除。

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

