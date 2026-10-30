"""错误类型（叶子模块：不 import 本包内任何其它模块，避免循环导入）。

分四类，对应四种**处置方式不同**的失败：

======================  ==========================================================
异常                     语义与处置
======================  ==========================================================
``StorageError``         本服务所有存储相关异常的基类
``StorageConfigError``   配置缺失/非法 → HTTP 503（客户端重试无意义，需要改配置）
``StorageKeyError``      调用方给的对象键非法（路径穿越、空 document_id）→ HTTP 400
``StorageObjectNotFound``对象确实不存在（**只有下载**会用到）→ HTTP 404
``StorageBackendError``  后端临时失败（IO / 网络 / 非 2xx）→ HTTP 500（客户端可重试）
======================  ==========================================================

``StorageObjectNotFound`` 是 ``StorageBackendError`` 的子类，但**语义不同**：它不是
"后端坏了"，而是"这个对象就是没有"。上传/删除接口把它当成功/幂等处理（没有
object_created 语义），只有下载接口把它映射成 404 —— 这样"删一个不存在的对象"
不会退化成 500，而"下载一个不存在的对象"又不会被误报成服务端故障。

``StorageKeyError`` 是 ``ValueError`` 的子类、``StorageConfigError`` 是
``RuntimeError`` 的子类，方便调用方按需要收窄。
"""

from __future__ import annotations

__all__ = [
    "StorageError",
    "StorageConfigError",
    "StorageKeyError",
    "StorageObjectNotFound",
    "StorageBackendError",
]


class StorageError(RuntimeError):
    """本服务所有存储相关异常的基类。"""


class StorageConfigError(StorageError):
    """配置问题：后端必填参数缺失、取值非法。

    必须给出**可读**的报错（点名是哪个环境变量），不能漏成 ``KeyError``。
    """


class StorageKeyError(StorageError, ValueError):
    """对象键非法：空 ``document_id``、含 ``../`` 穿越片段、绝对路径等。"""


class StorageBackendError(StorageError):
    """后端侧失败：本地 IO 错误、HTTP 非 2xx、响应无法解析。

    ``status`` / ``code`` 是**远端**返回的状态（有则填），便于排查与重试判定。
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class StorageObjectNotFound(StorageBackendError):
    """要读的对象不存在（后端正常、对象确实没有）→ 下载接口映射成 HTTP 404。

    继承 ``StorageBackendError`` 是为了让"只按后端失败兜底"的老代码仍然能捕获它；
    下载接口**先**按它判 404，所以不会被当成 500。
    """
