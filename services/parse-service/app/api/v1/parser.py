import logging
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, UploadFile, File, Form, HTTPException
from starlette.concurrency import run_in_threadpool

from app.core.img_service import image_uploader
from app.core.img_service import retry
from app.core.img_service import vlm_client
from app.core.img_service.image_uploader import ImageUploadError
from app.core.img_service.vlm_client import VlmClientError
from app.core.unstructured_parser import UnstructuredParser
from app.core.utils import config


logger = logging.getLogger(__name__)
router_files = APIRouter()

REQUIRED_FAILURE_STAGES = {
    "ocr",
    "vlm",
    "upload",
    "figure",
}


def _raise_if_required_failure(warnings: List[Dict[str, Any]]) -> None:
    """拒绝带必需图片处理失败的成功响应。"""
    required_failures = [
        item
        for item in warnings
        if item.get("stage") in REQUIRED_FAILURE_STAGES
    ]
    if required_failures:
        raise HTTPException(
            status_code=502,
            detail={
                "message": "文档解析存在必需图片处理失败，已拒绝返回部分结果",
                "failures": required_failures,
            },
        )


def _parse_with_upload_context(
    parser: UnstructuredParser,
    file_path: str,
    document_id: Optional[str],
    source_filename: Optional[str],
) -> Dict[str, Any]:
    """在线程中绑定图片上传上下文，再执行同步解析器。"""
    retry.reset_failures()
    upload_context_token = image_uploader.set_upload_context(document_id)
    try:
        elements = parser.parse(
            file_path,
            source_filename=source_filename,
        )
        return {"elements": elements, "warnings": retry.collect_failures()}
    finally:
        image_uploader.reset_upload_context(upload_context_token)


async def _write_upload_to_temp(file: UploadFile, temp_path: str) -> int:
    """分块写入上传文件，避免整文件驻留内存。"""
    total_bytes = 0
    chunk_size = max(1, int(config.UPLOAD_CHUNK_SIZE))
    max_bytes = max(0, int(config.UPLOAD_MAX_BYTES))

    with open(temp_path, "wb") as handle:
        while True:
            chunk = await file.read(chunk_size)
            if not chunk:
                break
            total_bytes += len(chunk)
            if max_bytes > 0 and total_bytes > max_bytes:
                raise HTTPException(
                    status_code=413,
                    detail=(
                        f"上传文件超过限制: {total_bytes} bytes > "
                        f"{max_bytes} bytes"
                    ),
                )
            handle.write(chunk)

    return total_bytes


@router_files.post("/extractor")
async def extract_file(
    file: UploadFile = File(..., description="要解析的文件"),
    file_type: str = Form(..., description="文件类型，如txt、pdf等"),
    document_id: Optional[str] = Form(
        default=None,
        description="所属文档 ID，图片上传到 MinIO 时必须传入",
    ),
) -> Dict[str, Any]:
    """
    解析文件并返回解析结果

    - 使用 UnstructuredParser 解析文件
    - 返回解析结果
    """
    logger.info(
        "开始解析上传文件: filename=%s, file_type=%s",
        file.filename,
        file_type,
    )
    temp_file_path = None
    parser = UnstructuredParser()

    try:
        if not file.filename:
            raise HTTPException(status_code=400, detail="文件名不能为空")

        with tempfile.NamedTemporaryFile(
            delete=False,
            suffix=Path(file.filename).suffix,
        ) as tmp:
            temp_file_path = tmp.name

        total_bytes = await _write_upload_to_temp(file, temp_file_path)
        logger.info(
            "上传文件已落盘: filename=%s, bytes=%s, temp=%s",
            file.filename,
            total_bytes,
            temp_file_path,
        )

         # 同步解析器不能在 async endpoint 内直接运行，否则会阻塞事件循环。
        payload = await run_in_threadpool(
            _parse_with_upload_context,
            parser,
            temp_file_path,
            document_id,
            file.filename,
        )
        elements = payload.get("elements", [])
        warnings = payload.get("warnings", [])
        _raise_if_required_failure(warnings)

        return {
            "status": "success",
            "filename": file.filename,
            "file_type": file_type,
            "elements_count": len(elements),
            "elements": elements,
            "warnings": warnings,
        }

    except HTTPException as ex:
        logger.warning(
            "文件解析请求失败: filename=%s, error=%s",
            file.filename,
            ex.detail,
        )
        raise
    except Exception as ex:
        logger.exception("文件解析失败: filename=%s", file.filename)
        raise HTTPException(
            status_code=500,
            detail=f"文件解析失败: {str(ex)}",
        ) from ex
    finally:
        if temp_file_path and os.path.exists(temp_file_path):
            try:
                os.remove(temp_file_path)
            except Exception as cleanup_error:
                logger.warning("清理临时文件失败: %s", cleanup_error)




def _vlm_recognize_with_upload(
    image_path: str,
    filename: str,
    mime_type: Optional[str],
    document_id: str,
) -> Dict[str, Any]:
    """在线程中绑定图片上传上下文，执行 VLM 识别并回传原图。

    与 ``_parse_with_upload_context`` 同款：ContextVar 只在本线程内生效，
    因此必须在进入线程池的函数里设置，不能在 async endpoint 里设置。
    """
    retry.reset_failures()
    upload_context_token = image_uploader.set_upload_context(document_id)
    try:
        vlm_result = vlm_client.describe_image(image_path)
        with open(image_path, "rb") as handle:
            image_bytes = handle.read()
        upload_meta = image_uploader.upload_image(
            data=image_bytes,
            mime_type=mime_type,
            filename=filename,
            source_type="image",
            source_ref=filename,
            document_id=document_id,
        )
        return {
            "vlm": vlm_result,
            "upload": upload_meta,
            "warnings": retry.collect_failures(),
        }
    finally:
        image_uploader.reset_upload_context(upload_context_token)


@router_files.post("/extractor/vlm")
async def vlm_extract(
    file: UploadFile = File(..., description="要解析的图片文件"),
    file_type: str = Form(..., description="文件类型，如png、jpg等"),
    document_id: Optional[str] = Form(
        default=None,
        description="所属文档 ID，图片回传 MinIO 时必须传入",
    ),
) -> Dict[str, Any]:
    """视觉解析：对图片跑 VLM，返回「摘要 + 原始信息 + 文件id」。

    与 ``/extractor`` 的差异：本接口只跑视觉模型，不做 OCR 与切片，也不返回
    elements —— 面向「这张图讲了什么」的轻量场景，响应体小、耗时短。

    响应字段：
        - ``summary``：VLM 给出的语义摘要
        - ``raw``：VLM 未加工的原始输出文本
        - ``file_id``：原图回传 MinIO 后的对象标识（即 image_minio_path），
          前端可据此回源取图
        - ``bucket``：原图所在的 MinIO 桶
        - ``image_type``：VLM 判定的图片类型
          （table/chart/diagram/screenshot/seal/photo/other）
    """
    logger.info(
        "开始视觉解析上传文件: filename=%s, file_type=%s, document_id=%s",
        file.filename,
        file_type,
        document_id,
    )
    temp_file_path = None

    try:
        if not file.filename:
            raise HTTPException(status_code=400, detail="文件名不能为空")

        suffix = Path(file.filename).suffix.lower()
        if suffix not in config.IMAGE_SUFFIXES:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"仅支持图片文件: {file.filename}，"
                    f"允许的扩展名={sorted(config.IMAGE_SUFFIXES)}"
                ),
            )

        # 文件id 来自「原图回传 MinIO」，缺 document_id 就没有目标路径。
        # 提前拦截，避免下游抛出难以理解的 missing_document_id。
        document_id = (document_id or "").strip()
        if not document_id:
            raise HTTPException(
                status_code=400,
                detail="document_id 不能为空：返回文件id需要把原图回传 MinIO",
            )

        if not config.VLM_ENABLED:
            raise HTTPException(
                status_code=503,
                detail="视觉模型未启用（VLM_ENABLED=false）",
            )

        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            temp_file_path = tmp.name

        total_bytes = await _write_upload_to_temp(file, temp_file_path)
        logger.info(
            "视觉解析文件已落盘: filename=%s, bytes=%s, temp=%s",
            file.filename,
            total_bytes,
            temp_file_path,
        )

        # content_type 只在确实是图片时透传，否则交给 upload_image 按扩展名推断
        content_type = (file.content_type or "").strip().lower()
        mime_type = content_type if content_type.startswith("image/") else None

        # VLM 与图片上传都是 requests 同步阻塞调用，必须放线程池，
        # 否则会堵死事件循环（与 /extractor 同一原因）。
        payload = await run_in_threadpool(
            _vlm_recognize_with_upload,
            temp_file_path,
            file.filename,
            mime_type,
            document_id,
        )
        vlm_result = payload.get("vlm") or {}
        upload_meta = payload.get("upload") or {}
        warnings = payload.get("warnings", [])

        # VLM / 上传失败会登记到 warnings，先按既有约定拒绝返回部分结果
        _raise_if_required_failure(warnings)

        if not vlm_result:
            raise HTTPException(status_code=502, detail="视觉识别未返回结果")

        file_id = upload_meta.get("image_minio_path")
        if not file_id:
            # 仅在「图片存储被关闭」等非失败降级路径下走到这里：
            # 没有对象标识就违背了本接口的核心契约，不能假装成功
            raise HTTPException(
                status_code=502,
                detail={
                    "message": "原图回传未取得对象标识，无法返回文件id",
                    "upload": upload_meta,
                },
            )

        return {
            "status": "success",
            "filename": file.filename,
            "file_type": file_type,
            "file_id": str(file_id),
            "bucket": upload_meta.get("image_minio_bucket"),
            "summary": str(vlm_result.get("description") or ""),
            "raw": str(vlm_result.get("raw") or ""),
            "image_type": str(vlm_result.get("type") or "other"),
            "warnings": warnings,
        }

    except HTTPException as ex:
        logger.warning(
            "视觉解析请求失败: filename=%s, error=%s",
            file.filename,
            ex.detail,
        )
        raise
    except (VlmClientError, ImageUploadError) as ex:
        logger.exception("视觉解析依赖失败: filename=%s", file.filename)
        raise HTTPException(
            status_code=502,
            detail=f"视觉解析依赖失败: {str(ex)}",
        ) from ex
    except Exception as ex:
        logger.exception("视觉解析失败: filename=%s", file.filename)
        raise HTTPException(
            status_code=500,
            detail=f"视觉解析失败: {str(ex)}",
        ) from ex
    finally:
        if temp_file_path and os.path.exists(temp_file_path):
            try:
                os.remove(temp_file_path)
            except Exception as cleanup_error:
                logger.warning("清理临时文件失败: %s", cleanup_error)


def _vlm_recognize_original(image_path: str) -> Dict[str, Any]:
    """在线程中执行 VLM 识别。

    不回传图片，因此**不需要**绑定 image_uploader 的上传上下文；
    但仍复用 retry 的失败登记，保证 VLM 失败时能按既有约定拒回部分结果。
    """
    retry.reset_failures()
    vlm_result = vlm_client.describe_image(image_path)
    return {"vlm": vlm_result, "warnings": retry.collect_failures()}


@router_files.post("/extractor/vlm/original")
async def vlm_extract_original(
    file: UploadFile = File(..., description="要解析的图片文件"),
    file_type: str = Form(..., description="文件类型，如png、jpg等"),
) -> Dict[str, Any]:
    """视觉解析（原始文件）：对图片跑 VLM，返回「摘要 + 原始信息」。

    与 ``/extractor/vlm`` 的差异：**只解析原始文件，不回传 MinIO**，
    因此**不需要 ``document_id``**，响应里也没有 ``file_id`` / ``bucket``。
    适用于只想拿到「这张图讲了什么」而不需要留存原图的场景。

    响应字段：
        - ``summary``：VLM 给出的语义摘要
        - ``raw``：VLM 未加工的原始输出文本
        - ``image_type``：VLM 判定的图片类型
          （table/chart/diagram/screenshot/seal/photo/other）
    """
    logger.info(
        "开始视觉解析（原始文件）: filename=%s, file_type=%s",
        file.filename,
        file_type,
    )
    temp_file_path = None

    try:
        if not file.filename:
            raise HTTPException(status_code=400, detail="文件名不能为空")

        suffix = Path(file.filename).suffix.lower()
        if suffix not in config.IMAGE_SUFFIXES:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"仅支持图片文件: {file.filename}，"
                    f"允许的扩展名={sorted(config.IMAGE_SUFFIXES)}"
                ),
            )

        if not config.VLM_ENABLED:
            raise HTTPException(
                status_code=503,
                detail="视觉模型未启用（VLM_ENABLED=false）",
            )

        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            temp_file_path = tmp.name

        total_bytes = await _write_upload_to_temp(file, temp_file_path)
        logger.info(
            "视觉解析文件已落盘: filename=%s, bytes=%s, temp=%s",
            file.filename,
            total_bytes,
            temp_file_path,
        )

        # VLM 是 requests 同步阻塞调用，必须放线程池，否则会堵死事件循环。
        payload = await run_in_threadpool(
            _vlm_recognize_original,
            temp_file_path,
        )
        vlm_result = payload.get("vlm") or {}
        warnings = payload.get("warnings", [])

        _raise_if_required_failure(warnings)

        if not vlm_result:
            raise HTTPException(status_code=502, detail="视觉识别未返回结果")

        return {
            "status": "success",
            "filename": file.filename,
            "file_type": file_type,
            "summary": str(vlm_result.get("description") or ""),
            "raw": str(vlm_result.get("raw") or ""),
            "image_type": str(vlm_result.get("type") or "other"),
            "warnings": warnings,
        }

    except HTTPException as ex:
        logger.warning(
            "视觉解析（原始文件）请求失败: filename=%s, error=%s",
            file.filename,
            ex.detail,
        )
        raise
    except VlmClientError as ex:
        logger.exception("视觉解析（原始文件）依赖失败: filename=%s", file.filename)
        raise HTTPException(
            status_code=502,
            detail=f"视觉解析依赖失败: {str(ex)}",
        ) from ex
    except Exception as ex:
        logger.exception("视觉解析（原始文件）失败: filename=%s", file.filename)
        raise HTTPException(
            status_code=500,
            detail=f"视觉解析失败: {str(ex)}",
        ) from ex
    finally:
        if temp_file_path and os.path.exists(temp_file_path):
            try:
                os.remove(temp_file_path)
            except Exception as cleanup_error:
                logger.warning("清理临时文件失败: %s", cleanup_error)