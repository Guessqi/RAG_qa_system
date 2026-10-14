"""公共图片 asset/occurrence 任务队列。

队列只负责并发、去重、占位符和 resolve，不处理任何格式特有的元数据。
DOCX、PDF、Excel 通过各自的 adapter 接入。
"""

from __future__ import annotations

import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import copy_context
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .image_queue_models import ImageAssetResult, ImageOccurrence
from .retry import merge_failures


class ImageQueueError(RuntimeError):
    """公共图片队列错误。"""


class ImageQueueAdapter:
    """格式适配器基类。"""

    def should_process(self, ref: Dict[str, Any]) -> bool:
        """判断引用是否需要进入队列。"""
        return True

    def asset_digest(self, ref: Dict[str, Any]) -> str:
        """返回用于 asset 去重的图片摘要。"""
        raise NotImplementedError

    def next_image_index(
        self,
        ref: Dict[str, Any],
        occurrence_sequence: int,
    ) -> int:
        """返回格式自己的图片序号。"""
        return occurrence_sequence

    def recognize_asset(
        self,
        asset_id: str,
        ref: Dict[str, Any],
        source_path: str,
        document_id: str,
        prompt: Optional[str],
    ) -> ImageAssetResult:
        """上传并识别一个图片资产。"""
        raise NotImplementedError

    def make_placeholder(
        self,
        *,
        ref: Dict[str, Any],
        context: Dict[str, Any],
        asset_id: str,
        occurrence_id: str,
        order_key: str,
        image_index: int,
    ) -> Dict[str, Any]:
        """生成格式自己的占位元素。"""
        raise NotImplementedError

    def apply_occurrence(
        self,
        asset_result: ImageAssetResult,
        occurrence: ImageOccurrence,
    ) -> List[Dict[str, Any]]:
        """把资产结果应用到一次 occurrence。"""
        raise NotImplementedError

    def placeholder_task_id(self, placeholder: Mapping[str, Any]) -> str:
        """返回占位元素对应的 task_id。"""
        metadata = placeholder.get("metadata") or {}
        for key in (
            "docx_image_task_id",
            "pdf_image_task_id",
            "xlsx_image_task_id",
            "image_task_id",
        ):
            value = metadata.get(key)
            if value:
                return str(value)
        raise ImageQueueError("图片占位元素缺少 task_id")

    def on_asset_error(
        self,
        occurrence: ImageOccurrence,
        result: ImageAssetResult,
    ) -> List[Dict[str, Any]]:
        """stop_on_error=False 时，格式可返回失败占位结果。"""
        return []

    def make_error(self, error: BaseException) -> BaseException:
        """把公共队列错误转换为格式自己的异常。"""
        return ImageQueueError(str(error))

    def on_submit(self, occurrence: ImageOccurrence) -> None:
        """提交 occurrence 后的可选钩子。"""

    def on_asset_registered(self, asset_id: str) -> None:
        """登记一个全新图片资产（未被本队列去重命中）后的可选钩子。"""

    def on_resolve(
        self,
        occurrence: ImageOccurrence,
        result: ImageAssetResult,
        resolved: List[Dict[str, Any]],
    ) -> None:
        """resolve 完成后的可选钩子。"""

    def close(self) -> None:
        """释放适配器资源。"""


class ImageTaskQueue:
    """公共图片任务队列。

    每个解析任务必须创建一个独立实例，禁止做成模块级全局单例。
    """

    def __init__(
        self,
        adapter: ImageQueueAdapter,
        *,
        source_path: str,
        document_id: str,
        workers: int,
        max_pending: int,
        stop_on_error: bool,
        prompt: Optional[str] = None,
        deduplicate_by_hash: bool = True,
    ) -> None:
        self._adapter = adapter
        self._source_path = source_path
        self._document_id = str(document_id or "")
        self._max_pending = max(1, int(max_pending))
        self._stop_on_error = bool(stop_on_error)
        self._prompt = prompt
        self._deduplicate_by_hash = bool(deduplicate_by_hash)
        self._pool = ThreadPoolExecutor(
            max_workers=max(1, int(workers)),
            thread_name_prefix="image_task",
        )
        self._futures: Dict[str, Future[ImageAssetResult]] = {}
        self._occurrences: List[ImageOccurrence] = []
        self._next_occurrence = 0
        self._closed = False

    def submit(
        self,
        ref: Dict[str, Any],
        *,
        context: Dict[str, Any],
        order_key: str,
    ) -> List[Dict[str, Any]]:
        """提交一次图片出现位置，返回占位元素列表。"""
        if not self._adapter.should_process(ref):
            return []
        if self._closed:
            raise ImageQueueError("图片队列已关闭，禁止继续提交")

        self._wait_for_capacity()

        digest = str(self._adapter.asset_digest(ref) or "").strip()
        if not digest:
            raise ImageQueueError("图片 asset_digest 为空")

        occurrence_sequence = self._next_occurrence
        self._next_occurrence += 1

        if self._deduplicate_by_hash:
            asset_id = digest
        else:
            asset_id = f"{digest}:{occurrence_sequence:08d}"

        occurrence_id = f"{asset_id}:{occurrence_sequence:08d}"
        unique_order_key = f"{order_key}:{occurrence_sequence:08d}"
        image_index = self._adapter.next_image_index(
            ref,
            occurrence_sequence,
        )

        if asset_id not in self._futures:
            self._adapter.on_asset_registered(asset_id)
            task_context = copy_context()
            future = self._pool.submit(
                task_context.run,
                self._recognize_asset,
                asset_id,
                dict(ref),
            )
            self._futures[asset_id] = future

        placeholder = self._adapter.make_placeholder(
            ref=ref,
            context=context,
            asset_id=asset_id,
            occurrence_id=occurrence_id,
            order_key=unique_order_key,
            image_index=image_index,
        )
        occurrence = ImageOccurrence(
            occurrence_id=occurrence_id,
            asset_id=asset_id,
            order_key=unique_order_key,
            image_index=image_index,
            ref=dict(ref),
            context=dict(context),
            placeholder=placeholder,
        )
        self._occurrences.append(occurrence)
        self._adapter.on_submit(occurrence)
        return [placeholder]

    def resolve(self) -> Dict[str, List[Dict[str, Any]]]:
        """等待资产完成，并按 occurrence 生成回写结果。"""
        results: Dict[str, ImageAssetResult] = {}
        first_error: Optional[BaseException] = None

        for asset_id, future in list(self._futures.items()):
            try:
                result = future.result()
            except BaseException as ex:  # noqa: BLE001
                result = ImageAssetResult(
                    asset_id=asset_id,
                    items=[],
                    upload_meta={},
                    error=ex,
                )
            results[asset_id] = result
            merge_failures(result.failures)
            if result.error is not None and first_error is None:
                first_error = result.error
                if self._stop_on_error:
                    for pending in self._futures.values():
                        pending.cancel()

        if first_error is not None and self._stop_on_error:
            raise self._adapter.make_error(first_error) from first_error

        output: Dict[str, List[Dict[str, Any]]] = {}
        for occurrence in self._occurrences:
            result = results.get(occurrence.asset_id)
            if result is None:
                raise self._adapter.make_error(
                    ImageQueueError(
                        f"图片资产缺少结果: asset_id={occurrence.asset_id}"
                    )
                )

            if result.error is not None:
                resolved = self._adapter.on_asset_error(occurrence, result)
            else:
                resolved = self._adapter.apply_occurrence(result, occurrence)

            task_id = self._adapter.placeholder_task_id(
                occurrence.placeholder
            )
            output[task_id] = resolved
            self._adapter.on_resolve(occurrence, result, resolved)

        return output

    def close(self) -> None:
        """关闭线程池，确保没有遗留任务。"""
        if self._closed:
            return
        self._closed = True
        self._adapter.close()
        self._pool.shutdown(wait=True, cancel_futures=True)

    def _recognize_asset(
        self,
        asset_id: str,
        ref: Dict[str, Any],
    ) -> ImageAssetResult:
        """worker 入口；异常必须转成结果回传主线程。"""
        try:
            return self._adapter.recognize_asset(
                asset_id=asset_id,
                ref=ref,
                source_path=self._source_path,
                document_id=self._document_id,
                prompt=self._prompt,
            )
        except BaseException as ex:  # noqa: BLE001
            return ImageAssetResult(
                asset_id=asset_id,
                items=[],
                upload_meta={},
                error=ex,
            )

    def _wait_for_capacity(self) -> None:
        while True:
            active = sum(
                1 for future in self._futures.values()
                if not future.done()
            )
            if active < self._max_pending:
                return
            time.sleep(0.02)

    def replace_placeholders(
        self,
        items: Sequence[Dict[str, Any]],
        resolved: Mapping[str, List[Dict[str, Any]]],
        *,
        pending_key: str,
        task_id_key: str,
    ) -> List[Dict[str, Any]]:
        """按原顺序用 resolve 结果替换占位元素。"""
        output: List[Dict[str, Any]] = []
        for item in items:
            metadata = item.get("metadata") or {}
            if not bool(metadata.get(pending_key)):
                output.append(item)
                continue

            task_id = str(metadata.get(task_id_key) or "")
            replacement = resolved.get(task_id)
            if replacement is None:
                raise ImageQueueError(
                    f"图片占位元素缺少识别结果: task_id={task_id}"
                )
            if not replacement:
                # 空列表会把图片静默丢掉，必须整单失败。
                raise ImageQueueError(
                    f"图片占位元素识别结果为空，拒绝整份解析: task_id={task_id}"
                )
            output.extend(replacement)
        return output


__all__ = [
    "ImageAssetResult",
    "ImageOccurrence",
    "ImageQueueAdapter",
    "ImageQueueError",
    "ImageTaskQueue",
]
