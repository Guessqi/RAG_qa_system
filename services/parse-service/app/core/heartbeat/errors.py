"""心跳跟踪与流式输出的领域异常。"""


class HeartbeatError(RuntimeError):
    """心跳跟踪与流式输出的基础异常。"""


class HeartbeatProtocolError(HeartbeatError):
    """心跳事件格式错误或协议不受支持。"""


class HeartbeatStalledError(HeartbeatError):
    """解析任务已停止产生可观测进度。"""


class HeartbeatLeaseExpiredError(HeartbeatError):
    """有界外部等待已超过截止时间。"""


class HeartbeatConflictError(HeartbeatError):
    """当前心跳状态不允许执行该状态变更。"""
