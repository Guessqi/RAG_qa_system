import asyncio
import json
import logging
import os
import tempfile
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, UploadFile, File, Form, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from app.core.heartbeat import (
    NDJSON_MEDIA_TYPE,
    HeartbeatStreamService,
    ParseProgressTracker,
    bind_current_tracker,
    encode_event,
    reset_current_tracker,
)
from app.core.img_service import image_uploader
from app.core.img_service import deferred, image_recognizer
from app.core.img_service import retry
from app.core.img_service import vlm_client
from app.core.img_service.image_uploader import ImageUploadError
from app.core.img_service.vlm_client import VlmClientError
from app.core.unstructured_parser import UnstructuredParser
from app.core.pdf_service.pdf_page_batch import PdfPageBatchProcessor
from app.core.utils import config


logger = logging.getLogger(__name__)
router_files = APIRouter()


class FinalizeDeferredRequest(BaseModel):
    file_type: str
    elements: List[Dict[str, Any]]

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
    tracker: Optional[ParseProgressTracker] = None,
    image_recognition_mode: str = "sync",
    parser_options: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """在线程中绑定图片上传上下文，再执行同步解析器。"""
    retry.reset_failures()
    upload_context_token = image_uploader.set_upload_context(document_id)
    tracker_token = bind_current_tracker(tracker) if tracker is not None else None
    defer_token = deferred.set_defer_mode(
        image_recognition_mode.strip().lower() == "defer"
    )
    try:
        if tracker is not None:
            tracker.begin_phase(f"parse:{Path(file_path).suffix.lower()}")
        elements = parser.parse(
            file_path,
            source_filename=source_filename,
            options=parser_options,
        )
        pending_images = sum(
            1
            for item in elements
            if (item.get("metadata") or {}).get("image_recognition_status")
            == "pending"
        )
        return {
            "elements": elements,
            "warnings": retry.collect_failures(),
            "deferred": bool(pending_images),
            "pending_images": pending_images,
        }
    finally:
        deferred.reset_defer_mode(defer_token)
        if tracker_token is not None:
            reset_current_tracker(tracker_token)
        image_uploader.reset_upload_context(upload_context_token)


def _remove_temp_file(path: Optional[str]) -> None:
    if not path or not os.path.exists(path):
        return
    try:
        os.remove(path)
    except Exception as cleanup_error:
        logger.warning("清理临时文件失败: %s", cleanup_error)


async def _run_watchdog_parse(
    *,
    parser: UnstructuredParser,
    temp_file_path: str,
    document_id: Optional[str],
    source_filename: Optional[str],
    tracker: ParseProgressTracker,
    image_recognition_mode: str,
    parser_options: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """执行解析任务，不把解析线程生命周期绑定到 HTTP 连接。"""

    try:
        payload = await run_in_threadpool(
            _parse_with_upload_context,
            parser,
            temp_file_path,
            document_id,
            source_filename,
            tracker,
            image_recognition_mode,
            parser_options,
        )
        _raise_if_required_failure(payload.get("warnings", []))
        return payload
    finally:
        # 即使客户端已经断连，解析线程也可能仍在结束阶段，必须等待其真正返回后清理。
        _remove_temp_file(temp_file_path)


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
    request: Request = None,
    file: UploadFile = File(..., description="要解析的文件"),
    file_type: str = Form(..., description="文件类型，如txt、pdf等"),
    document_id: Optional[str] = Form(
        default=None,
        description="所属文档 ID，图片上传到 MinIO 时必须传入",
    ),
    watchdog: bool = Form(False, description="是否返回 NDJSON 看门狗流"),
    grace_seconds: Optional[int] = Form(
        default=None,
        description="宽限期秒数，默认使用 HEARTBEAT_GRACE_SECONDS",
    ),
    image_recognition_mode: str = Form(
        "sync",
        description="图片识别模式：sync=同步，defer=上传后异步识别",
    ),
    source_offset: int = Form(0, description="全局图片 occurrence 起始序号"),
    heading_path_json: str = Form("[]", description="段起始标题栈 JSON"),
    segment_index: int = Form(0, description="段顺序，从 0 开始"),
    segment_start_line: int = Form(0, description="段起始行，1-based"),
    segment_end_line: int = Form(0, description="段结束行，inclusive"),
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
    cleanup_owned_by_task = False
    parser = UnstructuredParser()
    image_recognition_mode = image_recognition_mode.strip().lower()
    if image_recognition_mode not in {"sync", "defer"}:
        raise HTTPException(status_code=400, detail="image_recognition_mode 非法")
    if source_offset < 0:
        raise HTTPException(status_code=400, detail="source_offset 不能为负数")
    if segment_index < 0:
        raise HTTPException(status_code=400, detail="segment_index 不能为负数")
    if segment_start_line < 0 or segment_end_line < 0:
        raise HTTPException(status_code=400, detail="segment 行号不能为负数")
    try:
        heading_path = json.loads(heading_path_json or "[]")
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="heading_path_json 非法") from exc
    if not isinstance(heading_path, list) or not all(
        isinstance(item, str) for item in heading_path
    ):
        raise HTTPException(status_code=400, detail="heading_path 必须是字符串数组")
    parser_options = {
        "source_offset": source_offset,
        "heading_path": heading_path,
        "segment_index": segment_index,
        "segment_start_line": segment_start_line,
        "segment_end_line": segment_end_line,
    }
    if (
        image_recognition_mode == "defer"
        and Path(file.filename or "").suffix.lower()
        not in {".docx", ".pdf", ".md"}
    ):
        raise HTTPException(
            status_code=400,
            detail="defer 模式第一阶段仅支持 DOCX、PDF 与 Markdown",
        )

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

        if not watchdog:
            # 同步解析器不能在 async endpoint 内直接运行，否则会阻塞事件循环。
            payload = await run_in_threadpool(
                _parse_with_upload_context,
                parser,
                temp_file_path,
                document_id,
                file.filename,
                None,
                image_recognition_mode,
                parser_options,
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
                "deferred": bool(payload.get("deferred")),
                "pending_images": int(payload.get("pending_images") or 0),
            }

        if not config.HEARTBEAT_ENABLED:
            raise HTTPException(status_code=503, detail="心跳机制未启用")

        request_id = str(uuid.uuid4())
        tracker = ParseProgressTracker(request_id, document_id)
        effective_grace = (
            int(grace_seconds)
            if grace_seconds is not None
            else int(config.HEARTBEAT_GRACE_SECONDS)
        )
        if effective_grace < 0:
            raise HTTPException(status_code=400, detail="grace_seconds 不能为负数")

        service = HeartbeatStreamService(
            grace_seconds=effective_grace,
            heartbeat_interval_seconds=float(config.HEARTBEAT_INTERVAL_SECONDS),
            progress_idle_seconds=float(config.HEARTBEAT_PROGRESS_IDLE_SECONDS),
        )
        parse_task = asyncio.create_task(
            _run_watchdog_parse(
                parser=parser,
                temp_file_path=temp_file_path,
                document_id=document_id,
                source_filename=file.filename,
                tracker=tracker,
                image_recognition_mode=image_recognition_mode,
                parser_options=parser_options,
            )
        )
        cleanup_owned_by_task = True

        def result_event_factory(payload: Dict[str, Any]) -> Dict[str, Any]:
            elements = payload.get("elements", [])
            return {
                "type": "result",
                "status": "success",
                "request_id": request_id,
                "filename": file.filename,
                "file_type": file_type,
                "elements_count": len(elements),
                "elements": elements,
                "warnings": payload.get("warnings", []),
                "deferred": bool(payload.get("deferred")),
                "pending_images": int(payload.get("pending_images") or 0),
            }

        async def event_bytes():
            async for event in service.iter_events(
                tracker=tracker,
                parse_future=parse_task,
                result_event_factory=result_event_factory,
            ):
                if request is not None and await request.is_disconnected():
                    logger.info(
                        "客户端已断开，停止发送心跳流: request_id=%s",
                        request_id,
                    )
                    break
                yield encode_event(event)

        return StreamingResponse(
            event_bytes(),
            media_type=NDJSON_MEDIA_TYPE,
            headers={
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",
            },
        )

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
        if not cleanup_owned_by_task:
            _remove_temp_file(temp_file_path)


def _run_single_image_recognition(
    *,
    image_path: str,
    prompt: Optional[str],
    tracker: Optional[ParseProgressTracker],
) -> Dict[str, Any]:
    tracker_token = bind_current_tracker(tracker) if tracker is not None else None
    retry.reset_failures()
    try:
        if tracker is not None:
            tracker.begin_phase("image_recognize")
        elements = image_recognizer.recognize_with_retry(
            image_path=image_path,
            prompt=prompt,
            source_type="image",
            source_ref=image_path,
        )
        if len(elements) != 1:
            raise RuntimeError(
                f"单图识别必须返回一个元素，实际={len(elements)}"
            )
        return {"elements": elements, "warnings": retry.collect_failures()}
    finally:
        if tracker_token is not None:
            reset_current_tracker(tracker_token)


def _parse_pdf_page_size(raw: str) -> tuple[float, float]:
    try:
        value = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return 0.0, 0.0
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return 0.0, 0.0
    try:
        return float(value[0]), float(value[1])
    except (TypeError, ValueError):
        return 0.0, 0.0


def _run_pdf_page_recognition(
    *,
    image_path: str,
    page: int,
    pdf_page_size: tuple[float, float],
    tracker: Optional[ParseProgressTracker],
    input_kind: str = "image",
) -> Dict[str, Any]:
    tracker_token = bind_current_tracker(tracker) if tracker is not None else None
    retry.reset_failures()
    try:
        if tracker is not None:
            tracker.begin_phase("pdf_page_recognize")
        processor = PdfPageBatchProcessor()
        if input_kind == "pdf":
            items, size = processor.recognize_deferred_pdf_page(
                pdf_path=image_path,
                page=page,
                pdf_page_size=pdf_page_size,
            )
        else:
            items, size = processor.recognize_deferred_page(
                image_path=image_path,
                page=page,
                pdf_page_size=pdf_page_size,
            )
        if not items:
            raise RuntimeError(f"PDF 页面 OCR/VLM 未产出内容: page={page}")
        return {
            "page": page,
            "items": items,
            "width": size["width"],
            "height": size["height"],
            "warnings": retry.collect_failures(),
        }
    finally:
        if tracker_token is not None:
            reset_current_tracker(tracker_token)


async def _stream_recognition_result(
    *,
    request: Optional[Request],
    request_id: str,
    document_id: Optional[str],
    watchdog: bool,
    grace_seconds: Optional[int],
    runner,
    result_factory,
):
    if not watchdog:
        return await run_in_threadpool(runner, None)
    if not config.HEARTBEAT_ENABLED:
        raise HTTPException(status_code=503, detail="心跳机制未启用")

    tracker = ParseProgressTracker(request_id, document_id)
    task = asyncio.create_task(run_in_threadpool(runner, tracker))
    service = HeartbeatStreamService(
        grace_seconds=float(
            grace_seconds
            if grace_seconds is not None
            else config.HEARTBEAT_GRACE_SECONDS
        ),
        heartbeat_interval_seconds=float(config.HEARTBEAT_INTERVAL_SECONDS),
        progress_idle_seconds=float(config.HEARTBEAT_PROGRESS_IDLE_SECONDS),
    )

    async def event_bytes():
        async for event in service.iter_events(
            tracker=tracker,
            parse_future=task,
            result_event_factory=result_factory,
        ):
            if request is not None and await request.is_disconnected():
                break
            yield encode_event(event)

    return StreamingResponse(
        event_bytes(),
        media_type=NDJSON_MEDIA_TYPE,
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
        },
    )


@router_files.post("/image/recognize")
async def recognize_single_image(
    request: Request,
    file: UploadFile = File(..., description="待识别图片"),
    prompt: Optional[str] = Form(default=None),
    watchdog: bool = Form(default=True),
    grace_seconds: Optional[int] = Form(default=None),
    document_id: Optional[str] = Form(default=None),
    x_request_id: Optional[str] = Header(default=None, alias="X-Request-ID"),
):
    """独立单图 OCR/VLM 接口，供异步图片 Worker 调用。"""

    if not file.filename:
        raise HTTPException(status_code=400, detail="文件名不能为空")
    request_id = (x_request_id or "").strip() or str(uuid.uuid4())
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            delete=False,
            suffix=Path(file.filename).suffix or ".img",
        ) as tmp:
            temp_path = tmp.name
        await _write_upload_to_temp(file, temp_path)

        def runner(tracker):
            try:
                return _run_single_image_recognition(
                    image_path=temp_path,
                    prompt=prompt,
                    tracker=tracker,
                )
            finally:
                _remove_temp_file(temp_path)

        def result_factory(payload):
            return {
                "type": "result",
                "status": "success",
                "request_id": request_id,
                "elements": payload["elements"],
                "warnings": payload.get("warnings", []),
            }

        response = await _stream_recognition_result(
            request=request,
            request_id=request_id,
            document_id=document_id,
            watchdog=watchdog,
            grace_seconds=grace_seconds,
            runner=runner,
            result_factory=result_factory,
        )
        if isinstance(response, dict):
            return {
                "status": "success",
                **response,
            }
        return response
    finally:
        if not watchdog or not isinstance(locals().get("response"), StreamingResponse):
            _remove_temp_file(temp_path)


@router_files.post("/page/recognize")
async def recognize_pdf_page(
    request: Request,
    file: UploadFile = File(..., description="PDF 渲染页图片"),
    page: int = Form(...),
    pdf_page_size: str = Form(default="[]"),
    input_kind: str = Form(default="image"),
    watchdog: bool = Form(default=True),
    grace_seconds: Optional[int] = Form(default=None),
    document_id: Optional[str] = Form(default=None),
    x_request_id: Optional[str] = Header(default=None, alias="X-Request-ID"),
):
    """独立 PDF 单页 OCR/VLM 接口。"""

    if page < 1:
        raise HTTPException(status_code=400, detail="page 必须从 1 开始")
    if not file.filename:
        raise HTTPException(status_code=400, detail="文件名不能为空")
    request_id = (x_request_id or "").strip() or str(uuid.uuid4())
    page_size = _parse_pdf_page_size(pdf_page_size)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            delete=False,
            suffix=Path(file.filename).suffix or ".jpg",
        ) as tmp:
            temp_path = tmp.name
        await _write_upload_to_temp(file, temp_path)

        def runner(tracker):
            try:
                return _run_pdf_page_recognition(
                    image_path=temp_path,
                    page=page,
                    pdf_page_size=page_size,
                    tracker=tracker,
                    input_kind=input_kind,
                )
            finally:
                _remove_temp_file(temp_path)

        def result_factory(payload):
            return {
                "type": "result",
                "status": "success",
                "request_id": request_id,
                "page": page,
                "result": {
                    "items": payload["items"],
                    "width": payload.get("width", 0),
                    "height": payload.get("height", 0),
                },
                "warnings": payload.get("warnings", []),
            }

        response = await _stream_recognition_result(
            request=request,
            request_id=request_id,
            document_id=document_id,
            watchdog=watchdog,
            grace_seconds=grace_seconds,
            runner=runner,
            result_factory=result_factory,
        )
        if isinstance(response, dict):
            return {"status": "success", **response}
        return response
    finally:
        if not watchdog or not isinstance(locals().get("response"), StreamingResponse):
            _remove_temp_file(temp_path)


@router_files.post("/extractor/finalize")
async def finalize_deferred_extractor(
    payload: FinalizeDeferredRequest,
) -> Dict[str, Any]:
    """对异步合并后的原始元素重新执行格式收尾和统一切片。"""

    if not payload.elements:
        raise HTTPException(status_code=400, detail="elements 不能为空")

    parser = UnstructuredParser()
    elements = await run_in_threadpool(
        parser.finalize_deferred,
        payload.file_type,
        payload.elements,
    )
    return {
        "status": "success",
        "file_type": payload.file_type,
        "elements": elements,
    }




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
