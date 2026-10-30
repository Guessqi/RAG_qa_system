import logging
from typing import Any, Dict, List

from app.core.img_service import image_uploader
from app.core.img_service import deferred
from app.core.utils import config

from .blocks import DocxBlockParser
from .embedded_objects import (
    OLE_OBJECT_TAG,
    DocxEmbeddedObjectProcessor,
)
from .context_tracker import DocxSectionTracker
from .exceptions import DocxImageError
from .image_queue import DocxImageTaskQueue
from .long_document import (
    DocxLongDocAttempt,
    DocxLongDocOptions,
    JsonlItemSink,
    MemoryItemSink,
    should_use_long_doc_mode,
)

logger = logging.getLogger(__name__)


class DocxNativeParser:
    """使用 python-docx 打开 DOCX 并启动块遍历。"""

    def __init__(self, block_parser=None, embedded_processor=None):
        """初始化块遍历器与内嵌对象处理器。"""
        self._embedded_processor = (
            embedded_processor or DocxEmbeddedObjectProcessor()
        )
        self._block_parser = block_parser or DocxBlockParser(
            embedded_processor=self._embedded_processor
        )
        # 最近一次解析是否进入长文档模式，供统计与日志读取。
        self.last_long_doc_mode = False

    def parse(
        self,
        docx_path: str,
        *,
        image_processor,
        image_state,
        options,
    ) -> List[Dict[str, Any]]:
        """解析 DOCX 正文段落、表格与内嵌图片。"""
        try:
            from docx import Document
        except Exception as ex:
            from .exceptions import DocxNativeError

            raise DocxNativeError("python-docx 不可用，需要回退 PDF") from ex

        document = Document(docx_path)

        long_options = DocxLongDocOptions(
            enabled=config.DOCX_LONG_DOC_ENABLED,
            min_blocks=config.DOCX_LONG_DOC_MIN_BLOCKS,
            min_chars=config.DOCX_LONG_DOC_MIN_CHARS,
            min_file_bytes=config.DOCX_LONG_DOC_MIN_FILE_BYTES,
            min_image_assets=config.DOCX_LONG_DOC_MIN_IMAGE_ASSETS,
            body_batch_size=config.DOCX_BODY_BATCH_SIZE,
            image_batch_size=config.DOCX_IMAGE_BATCH_SIZE,
            temp_root=config.DOCX_LONG_DOC_TEMP_DIR,
            keep_temp_on_success=config.DOCX_LONG_DOC_KEEP_TEMP_ON_SUCCESS,
            keep_temp_on_failure=config.DOCX_LONG_DOC_KEEP_TEMP_ON_FAILURE,
        )

        self.last_long_doc_mode = False
        attempt = None
        sink = None
        image_queue = None
        success = False

        try:
            if should_use_long_doc_mode(
                docx_path=docx_path,
                estimated_blocks=(
                    self._estimate_blocks(document)
                    + self._estimate_embedded_objects(document)
                ),
                estimated_chars=self._estimate_chars(document),
                image_asset_count=self._estimate_image_assets(document),
                options=long_options,
            ):
                attempt = DocxLongDocAttempt.create(
                    source_path=docx_path,
                    options=long_options,
                )
                sink = JsonlItemSink(str(attempt.body_path))
                self.last_long_doc_mode = True
                logger.info(
                    "DOCX 进入长文档模式: %s, attempt=%s",
                    docx_path,
                    attempt.attempt_dir,
                )
            else:
                sink = MemoryItemSink()

            if config.DOCX_IMAGE_QUEUE_ENABLED:
                image_queue = DocxImageTaskQueue(
                    image_processor=image_processor,
                    source_path=docx_path,
                    upload_document_id=image_uploader.get_upload_document_id(),
                    workers=max(1, int(config.DOCX_IMAGE_QUEUE_WORKERS)),
                    max_pending=max(1, int(config.DOCX_IMAGE_QUEUE_MAX_PENDING)),
                    stop_on_error=bool(config.DOCX_IMAGE_QUEUE_STOP_ON_ERROR),
                    prompt=options.vlm_prompt,
                    image_state=image_state,
                    attempt=attempt,
                    batch_size=max(0, int(config.DOCX_IMAGE_BATCH_SIZE)),
                    defer_upload=deferred.is_defer_mode(),
                )

            section_tracker = DocxSectionTracker()

            self._block_parser.walk(
                blocks=document.iter_inner_content(),
                document=document,
                source_path=docx_path,
                out=sink,
                depth=0,
                table_index=0,
                image_processor=image_processor,
                image_state=image_state,
                options=options,
                image_queue=image_queue,
                section_tracker=section_tracker,
            )

            items = self._read_items(sink)

            if image_queue is not None and not deferred.is_defer_mode():
                resolved = image_queue.resolve()
                items = self._replace_placeholders(items, resolved)

            if not deferred.is_defer_mode():
                self._assert_no_pending(items)
            success = True
            return items

        except Exception:
            if attempt is not None:
                attempt.cleanup_on_failure()
            raise

        finally:
            if sink is not None:
                sink.close()
            if image_queue is not None:
                image_queue.close()
            if attempt is not None and success:
                attempt.cleanup_on_success()

    # ---------- 私有辅助 ----------

    @staticmethod
    def _read_items(sink) -> List[Dict[str, Any]]:
        """从内存 sink 或 JSONL sink 取回正文元素。"""
        if isinstance(sink, JsonlItemSink):
            return sink.read_items()
        return sink.items

    @staticmethod
    def _replace_placeholders(
        items: List[Dict[str, Any]],
        resolved: Dict[str, List[Dict[str, Any]]],
    ) -> List[Dict[str, Any]]:
        """用资产识别结果就地替换图片占位符，保持文档顺序。

        就地替换避免再复制一份完整元素列表，长文档下峰值内存只保留一份。
        """
        index = 0
        while index < len(items):
            item = items[index]
            metadata = item.get("metadata") or {}
            if not bool(metadata.get("docx_image_pending")):
                index += 1
                continue

            task_id = str(metadata.get("docx_image_task_id") or "")
            replacement = resolved.get(task_id)
            if not replacement:
                # 空列表会把图片静默丢掉，必须整单失败。
                raise DocxImageError(
                    "DOCX 图片占位符缺少识别结果，拒绝整份解析: "
                    f"task_id={task_id}"
                )
            items[index:index + 1] = replacement
            index += len(replacement)

        return items

    @staticmethod
    def _assert_no_pending(items: List[Dict[str, Any]]) -> None:
        """最终结果不允许残留图片占位符。"""
        for item in items:
            metadata = item.get("metadata") or {}
            if bool(metadata.get("docx_image_pending")):
                raise DocxImageError(
                    "DOCX 图片占位符未回写，拒绝整份解析: "
                    f"task_id={metadata.get('docx_image_task_id')}"
                )

    @staticmethod
    def _estimate_blocks(document) -> int:
        """用段落数加表格数粗略估算块数量。"""
        try:
            return len(document.paragraphs) + len(document.tables)
        except Exception:
            return 0

    @staticmethod
    def _estimate_chars(document) -> int:
        """用正文段落文本长度粗略估算字符数量。"""
        try:
            return sum(len(p.text or "") for p in document.paragraphs)
        except Exception:
            return 0

    def _estimate_image_assets(self, document) -> int:
        """按关系里的图片 part 去重，估算图片资产数量。

        OLE 预览图由内嵌对象链路处理，不计入普通图片资产，避免长文档
        模式被预览图误触发。
        """
        seen = set()
        try:
            rels = document.part.rels
        except Exception:
            return 0

        preview_names = self._embedded_processor.preview_part_names(document)
        for rel in rels.values():
            part = getattr(rel, "target_part", None)
            if part is None:
                continue
            part_name = str(getattr(part, "partname", ""))
            if part_name in preview_names:
                continue
            content_type = str(getattr(part, "content_type", "") or "")
            if not content_type.startswith("image/"):
                continue
            seen.add(part_name)

        return len(seen)

    @staticmethod
    def _estimate_embedded_objects(document) -> int:
        """统计正文中的 OLE 内嵌对象数量，供长文档阈值估算。"""
        try:
            body = document.element.body
        except AttributeError:
            return 0
        count = 0
        for node in body.iter():
            if node.tag == OLE_OBJECT_TAG:
                count += 1
        return count
