"""storage-service：可插拔的图片/媒体对象存储服务。

它替代原主服务（reemoon-ai-sys）的
``POST /v1/internal/images/upload`` 与 ``POST /v1/internal/images/delete``，
把"存到哪"变成配置项：``STORAGE_BACKEND = local | minio | oss``。

**对外契约以解析服务的源码为准**（逐字段兼容，解析器一个字都不用改）：

* ``services/parse-service/app/core/img_service/image_uploader.py``
  —— 上传/删除的请求与响应解读、``object_created``/``object_existed`` 的回滚语义、
  失败面（HTTP 状态 vs 业务 ``code``）。
* ``services/parse-service/app/core/utils/config/storage_config.py``
  —— ``IMAGE_STORAGE_*`` 全部变量的语义与默认值。

本服务只依赖标准库（外加可选的 pydantic），不引入任何云厂商 SDK。
"""

from __future__ import annotations

from .settings import VERSION, load_settings

__all__ = ["VERSION", "load_settings"]
