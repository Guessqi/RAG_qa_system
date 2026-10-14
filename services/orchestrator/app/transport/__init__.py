"""编排器的传输层。

三种形态：
  * ``http``   —— 全部阶段走 HTTP（默认）
  * ``hybrid`` —— 解析走 HTTP，其余走 MQ（当前唯一可用的 MQ 形态）
  * ``mq``     —— 全部走 MQ（解析阶段因需传字节会显式报错，等解析服务支持 source_uri）
"""

from .factory import DEFAULT_PARSE_PATH, build_endpoints, build_transport
from .http import HTTPTransport
from .hybrid import HybridTransport
from .mq import Broker, InMemoryBroker, MqTransport, RedisStreamBroker

__all__ = [
    "Broker",
    "DEFAULT_PARSE_PATH",
    "HTTPTransport",
    "HybridTransport",
    "InMemoryBroker",
    "MqTransport",
    "RedisStreamBroker",
    "build_endpoints",
    "build_transport",
]
