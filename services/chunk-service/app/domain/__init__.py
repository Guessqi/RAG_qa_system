"""chunk-service 的领域层（纯 python，不依赖 fastapi）。

对外只需要 :func:`app.domain.service.run_chunk`。
"""

from app.domain.service import ChunkError, run_chunk

__all__ = ["ChunkError", "run_chunk"]
