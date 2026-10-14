import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.v1 import router_files
from app.core.utils.config import validate_media_config


logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("应用正在启动")
    validate_media_config()
    yield
    logger.info("应用正在关闭")


app = FastAPI(
    title="知识库文件解析",
    description="知识库文件解析API",
    version="1.0.0",
    lifespan=lifespan,
)

# 挂载 API 路由
app.include_router(router_files, prefix="/api/v1", tags=["parser"])
