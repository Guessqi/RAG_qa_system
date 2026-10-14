from fastapi import APIRouter

from app.api.v1.parser import router_files
v1_router = APIRouter()


v1_router.include_router(router_files, prefix="/files", tags=["文件处理"])