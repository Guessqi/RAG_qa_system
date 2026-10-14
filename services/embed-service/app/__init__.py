"""embed-service：摄入链路第 4 阶段（向量化）。

**硬约束**：本服务只算向量、只产出「待写入载荷」；不连 Milvus、不连 MySQL、
不生成 sparse_vector、不做任何写入动作。
"""

__all__ = ["__version__"]

__version__ = "0.3.0"
