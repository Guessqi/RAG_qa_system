"""filter-service 的 domain 层：纯 python（stdlib + pydantic），不依赖 fastapi。

模块职责：
    * ``constants``  —— 从 ``app/constants/ingest_metadata.py`` 原样移植的常量与正则；
    * ``cleaner``    —— 从 ``app/ai/ingest/text_cleaner.py`` 移植的 TextCleaner / TextTruncator；
    * ``metadata``   —— 从 ``app/ai/ingest/ingest_file.py`` 移植的元数据构造函数；
    * ``validation`` —— 入库侧表格硬校验（ingest_file.py:921-968）前置为过滤侧校验；
    * ``service``    —— 编排入口 ``run_filter()``。
"""

from .service import run_filter

__all__ = ["run_filter"]
