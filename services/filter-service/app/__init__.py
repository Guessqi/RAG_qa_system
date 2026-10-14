"""过滤微服务（filter-service）。

摄入链路第二个阶段：对解析服务产出的元素做**清洗 / 截断 / 元数据补全 / 表格硬校验**。

本包顶层不导入 fastapi；只有 ``app.main`` 才做保护性导入，因此
``app.domain`` 在只有 stdlib + pydantic 的环境里也能导入与测试。
"""

__version__ = "0.1.0"
