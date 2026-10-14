from __future__ import annotations

from dataclasses import dataclass

from app.core.utils import config


def _image_overlap(value: int, hard_max: int) -> int:
    """把图片 overlap 限制在 [0, hard_max-1]，非法值回退 0。"""

    try:
        result = int(value or 0)
    except (TypeError, ValueError):
        return 0
    if result < 0:
        return 0
    if result >= hard_max:
        return max(0, hard_max - 1)
    return result


@dataclass(frozen=True)
class ChunkOptions:
    """统一字符切片参数。"""

    enabled: bool
    strategy: str
    max_characters: int
    new_after_n_chars: int
    overlap: int
    overlap_all: bool
    combine_text_under_n_chars: int
    multipage_sections: bool
    repeat_table_headers: bool
    skip_table_chunking: bool
    # 图片 chunk 续块的独立 overlap，默认 0，避免图片内容被复制。
    image_chunk_overlap: int = 0
    table_column_group_enabled: bool = True
    table_column_group_excel_only: bool = False
    table_column_group_min_columns: int = 30
    table_column_group_max_header_chars: int = 280
    table_column_group_key_columns: tuple[str, ...] = ()
    table_column_group_prefixes: tuple[str, ...] = ()
    table_column_group_drop_empty_columns: bool = True
    table_column_group_drop_empty_rows: bool = True
    table_long_min_rows: int = 100
    table_long_row_batch_enabled: bool = True
    table_long_row_batch_size: int = 500
    table_long_row_target_chars: int = 600
    table_long_row_split_oversized: bool = True
    table_adaptive_max_enabled: bool = True
    table_max_characters: int = 2000
    table_header_min_budget: int = 200
    context_enabled: bool = True
    context_neighbor_chars: int = 200
    context_include_neighbors: bool = True
    context_embedding_max_chars: int = 2000
    context_caption_max_chars: int = 120

    @classmethod
    def from_config(cls) -> 'ChunkOptions':
        """从环境配置构造切片参数，并修正非法值。"""

        strategy = str(
            getattr(config, 'CHUNKING_STRATEGY', 'basic') or 'basic'
        ).strip().lower()
        if strategy not in {'basic', 'by_title'}:
            strategy = 'basic'

        hard_max = max(
            1,
            int(getattr(config, 'CHUNKING_MAX_CHARACTERS', 1200) or 1200),
        )

        soft_max = max(
            0,
            int(
                getattr(
                    config,
                    'CHUNKING_NEW_AFTER_N_CHARS',
                    hard_max,
                )
                or 0
            ),
        )
        if soft_max > hard_max:
            soft_max = hard_max

        overlap = max(
            0,
            int(getattr(config, 'CHUNKING_OVERLAP', 100) or 0),
        )
        if overlap >= hard_max:
            overlap = max(0, hard_max - 1)

        image_overlap = max(
            0,
            int(
                getattr(config, 'CHUNKING_IMAGE_OVERLAP', 0)
                or 0
            ),
        )
        if image_overlap >= hard_max:
            image_overlap = max(0, hard_max - 1)

        combine_under = max(
            0,
            int(
                getattr(
                    config,
                    'CHUNKING_COMBINE_TEXT_UNDER_N_CHARS',
                    soft_max,
                )
                or 0
            ),
        )
        if combine_under > hard_max:
            combine_under = hard_max

        return cls(
            enabled=bool(getattr(config, 'CHUNKING_ENABLED', True)),
            strategy=strategy,
            max_characters=hard_max,
            new_after_n_chars=soft_max,
            overlap=overlap,
            image_chunk_overlap=_image_overlap(
                image_overlap,
                hard_max,
            ),
            overlap_all=bool(
                getattr(config, 'CHUNKING_OVERLAP_ALL', False)
            ),
            combine_text_under_n_chars=combine_under,
            multipage_sections=bool(
                getattr(config, 'CHUNKING_MULTIPAGE_SECTIONS', True)
            ),
            repeat_table_headers=bool(
                getattr(config, 'CHUNKING_REPEAT_TABLE_HEADERS', True)
            ),
            skip_table_chunking=bool(
                getattr(config, 'CHUNKING_SKIP_TABLE_CHUNKING', False)
            ),
            table_column_group_enabled=bool(
                getattr(config, 'CHUNKING_TABLE_COLUMN_GROUP_ENABLED', True)
            ),
            table_column_group_excel_only=bool(
                getattr(config, 'CHUNKING_TABLE_COLUMN_GROUP_EXCEL_ONLY', False)
            ),
            table_column_group_min_columns=max(
                2,
                int(
                    getattr(
                        config,
                        'CHUNKING_TABLE_COLUMN_GROUP_MIN_COLUMNS',
                        30,
                    )
                    or 30
                ),
            ),
            table_column_group_max_header_chars=max(
                80,
                int(
                    getattr(
                        config,
                        'CHUNKING_TABLE_COLUMN_GROUP_MAX_HEADER_CHARS',
                        280,
                    )
                    or 280
                ),
            ),
            table_column_group_key_columns=tuple(
                getattr(
                    config,
                    'CHUNKING_TABLE_COLUMN_GROUP_KEY_COLUMNS',
                    (),
                )
                or ()
            ),
            table_column_group_prefixes=tuple(
                getattr(
                    config,
                    'CHUNKING_TABLE_COLUMN_GROUP_PREFIXES',
                    (),
                )
                or ()
            ),
            table_column_group_drop_empty_columns=bool(
                getattr(
                    config,
                    'CHUNKING_TABLE_COLUMN_GROUP_DROP_EMPTY_COLUMNS',
                    True,
                )
            ),
            table_column_group_drop_empty_rows=bool(
                getattr(
                    config,
                    'CHUNKING_TABLE_COLUMN_GROUP_DROP_EMPTY_ROWS',
                    True,
                )
            ),
            table_long_min_rows=max(
                2,
                int(getattr(config, 'CHUNKING_TABLE_LONG_MIN_ROWS', 100) or 100),
            ),
            table_long_row_batch_enabled=bool(
                getattr(config, 'CHUNKING_TABLE_LONG_ROW_BATCH_ENABLED', True)
            ),
            table_long_row_batch_size=max(
                1,
                int(
                    getattr(
                        config,
                        'CHUNKING_TABLE_LONG_ROW_BATCH_SIZE',
                        500,
                    )
                    or 500
                ),
            ),
            table_long_row_target_chars=max(
                80,
                int(
                    getattr(
                        config,
                        'CHUNKING_TABLE_LONG_ROW_TARGET_CHARS',
                        600,
                    )
                    or 600
                ),
            ),
            table_long_row_split_oversized=bool(
                getattr(
                    config,
                    'CHUNKING_TABLE_LONG_ROW_SPLIT_OVERSIZED',
                    True,
                )
            ),
            table_adaptive_max_enabled=bool(
                getattr(
                    config,
                    'CHUNKING_TABLE_ADAPTIVE_MAX_ENABLED',
                    True,
                )
            ),
            table_max_characters=max(
                1,
                int(
                    getattr(
                        config,
                        'CHUNKING_TABLE_MAX_CHARACTERS',
                        2000,
                    )
                    or 2000
                ),
            ),
            table_header_min_budget=max(
                0,
                int(
                    getattr(
                        config,
                        'CHUNKING_TABLE_HEADER_MIN_BUDGET',
                        200,
                    )
                    or 0
                ),
            ),
            context_enabled=bool(
                getattr(config, 'CHUNKING_CONTEXT_ENABLED', True)
            ),
            context_neighbor_chars=max(
                0,
                int(
                    getattr(
                        config,
                        'CHUNKING_CONTEXT_NEIGHBOR_CHARS',
                        200,
                    )
                    or 0
                ),
            ),
            context_include_neighbors=bool(
                getattr(
                    config,
                    'CHUNKING_CONTEXT_INCLUDE_NEIGHBORS',
                    True,
                )
            ),
            context_embedding_max_chars=max(
                1,
                int(
                    getattr(
                        config,
                        'CHUNKING_CONTEXT_EMBEDDING_MAX_CHARS',
                        2000,
                    )
                    or 2000
                ),
            ),
            context_caption_max_chars=max(
                1,
                int(
                    getattr(
                        config,
                        'CHUNKING_CONTEXT_CAPTION_MAX_CHARS',
                        120,
                    )
                    or 120
                ),
            ),
        )
