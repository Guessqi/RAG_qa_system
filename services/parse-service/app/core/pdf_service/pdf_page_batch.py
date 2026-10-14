import logging
import os
import tempfile
import threading
import contextvars
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from operator import itemgetter
from typing import Any, Dict, List, Optional, Tuple
from app.core.img_service import retry

import pypdfium2 as pdfium

from app.core.img_service import ocr_client
from app.core.img_service import vlm_client
from app.core.pdf_service import pdf_figures
from app.core.utils import config
import time


logger = logging.getLogger(__name__)


class PdfPageBatchProcessor:
    """PDF 页级渲染、OCR、VLM 与分批执行服务。"""

    def process(
        self,
        pdf_path: str,
        page_numbers: List[int],
        extra_figure_regions: Optional[Dict[int, List[Dict[str, Any]]]] = None,
    ) -> List[Dict[str, Any]]:
        """处理全部目标页，页面只分批，不截断丢弃。"""
        if not config.OCR_ENABLED:
            return []

        full_page_ocr_pages = {int(page) for page in page_numbers}
        forced_figure_pages = {
            int(page): list(regions or [])
            for page, regions in (extra_figure_regions or {}).items()
        }

        targets, full_page_ocr_pages, forced_figure_pages = self._resolve_targets(
            pdf_path=pdf_path,
            full_page_ocr_pages=full_page_ocr_pages,
            forced_figure_pages=forced_figure_pages,
        )
        if not targets:
            return []

        all_items: List[Dict[str, Any]] = []
        page_vlm_used = 0
        image_queue = None
        if config.PDF_IMAGE_QUEUE_ENABLED and config.PDF_FIGURE_ENABLED:
            from app.core.img_service.image_uploader import (
                get_upload_document_id,
            )
            from app.core.pdf_service.image_queue import PdfImageTaskQueue

            image_queue = PdfImageTaskQueue(
                source_path=pdf_path,
                upload_document_id=get_upload_document_id(),
                workers=max(1, int(config.IMAGE_QUEUE_WORKERS)),
                max_pending=max(1, int(config.IMAGE_QUEUE_MAX_PENDING)),
                stop_on_error=bool(config.IMAGE_QUEUE_STOP_ON_ERROR),
            )
        if int(config.PDF_VLM_TIME_BUDGET_SECONDS) > 0:
            raise RuntimeError(
                "PDF_VLM_TIME_BUDGET_SECONDS 已启用，但当前严格策略不允许"
                "因预算耗尽跳过必需图片。请移除该配置，或改为任务级超时后整份失败。"
            )

        vlm_deadline = None
        pdf = None

        try:
            pdf = pdfium.PdfDocument(pdf_path)
            total_pages = len(pdf)
            # _resolve_targets() 只应用显式运维硬上限；这里再按 PDF
            # 真实页数过滤，保证批次数量、批次页码和日志只包含有效页。
            targets = [
                page for page in targets
                if 1 <= page <= total_pages
            ]
            if not targets:
                return []

            batch_size = max(1, config.OCR_PAGE_BATCH_SIZE)
            total_batches = (
                len(targets) + batch_size - 1
            ) // batch_size

            for batch_index, start in enumerate(
                range(0, len(targets), batch_size),
                start=1,
            ):
                batch_pages = targets[start:start + batch_size]
                logger.info(
                    "PDF 分批 OCR/VLM: %s, 第 %s/%s 批, 页数 %s, 页码 %s",
                    pdf_path,
                    batch_index,
                    total_batches,
                    len(batch_pages),
                    batch_pages,
                )

                batch_items, page_vlm_used = self._process_batch(
                    pdf=pdf,
                    total_pages=total_pages,
                    page_numbers=batch_pages,
                    full_page_ocr_pages=full_page_ocr_pages,
                    forced_figure_pages=forced_figure_pages,
                    page_vlm_used=page_vlm_used,
                    vlm_deadline=vlm_deadline,
                    image_queue=image_queue,
                )
                all_items.extend(batch_items)

            if image_queue is not None:
                resolved = image_queue.resolve()
                all_items = image_queue.replace_placeholders(
                    all_items,
                    resolved,
                    pending_key="pdf_image_pending",
                    task_id_key="pdf_image_task_id",
                )

            return all_items
        finally:
            if pdf is not None:
                pdf.close()
            if image_queue is not None:
                image_queue.close()

    def _resolve_targets(
        self,
        pdf_path: str,
        full_page_ocr_pages: set,
        forced_figure_pages: Dict[int, List[Dict[str, Any]]],
    ) -> Tuple[List[int], set, Dict[int, List[Dict[str, Any]]]]:
        """计算全部目标页，并仅应用显式配置的全局硬上限。"""
        targets = sorted(full_page_ocr_pages | set(forced_figure_pages))
        if (
            config.OCR_HARD_MAX_PAGES > 0
            and len(targets) > config.OCR_HARD_MAX_PAGES
        ):
            raise ValueError(
                "PDF 待处理页数超过 OCR_HARD_MAX_PAGES: "
                f"pdf={pdf_path}, targets={len(targets)}, "
                f"limit={config.OCR_HARD_MAX_PAGES}"
            )

        return targets, full_page_ocr_pages, forced_figure_pages

    def _process_batch(
        self,
        pdf: Any,
        total_pages: int,
        page_numbers: List[int],
        full_page_ocr_pages: set,
        forced_figure_pages: Dict[int, List[Dict[str, Any]]],
        page_vlm_used: int,
        vlm_deadline: Optional[float],
        image_queue=None,
    ) -> Tuple[List[Dict[str, Any]], int]:
        """处理一个页范围批次，阶段 A 并发 OCR，阶段 B 串行 VLM。"""
        targets = sorted(
            page for page in page_numbers
            if 1 <= page <= total_pages
        )
        if not targets:
            return [], page_vlm_used

        items: List[Dict[str, Any]] = []
        render_lock = threading.Lock()
        render_worker = partial(self._render_and_ocr, pdf, render_lock)
        workers = max(
            1,
            min(config.OCR_PAGE_WORKERS, max(1, len(targets))),
        )

        if workers <= 1:
            for page_no in targets:
                rendered: List[Dict[str, Any]] = []
                try:
                    got = self._render_and_ocr(
                        pdf,
                        render_lock,
                        page_no,
                    )
                    if got:
                        rendered.append(got)

                    for entry in rendered:
                        page_items, page_vlm_used = (
                            self._process_rendered_page(
                                entry=entry,
                                full_page_ocr_pages=full_page_ocr_pages,
                                forced_figure_pages=forced_figure_pages,
                                page_vlm_used=page_vlm_used,
                                vlm_deadline=vlm_deadline,
                                image_queue=image_queue,
                            )
                        )
                        items.extend(page_items)
                finally:
                    self._cleanup_rendered_pages(rendered)

            return items, page_vlm_used

        with ThreadPoolExecutor(max_workers=workers) as pool:
            for start in range(0, len(targets), workers):
                window = targets[start:start + workers]
                rendered: List[Dict[str, Any]] = []
                try:
                    futures = [
                        pool.submit(
                            contextvars.copy_context().run,
                            render_worker,
                            page_no,
                        )
                        for page_no in window
                    ]
                    for future in futures:
                        got = future.result()
                        if got:
                            rendered.append(got)

                    rendered.sort(key=itemgetter('page'))
                    for entry in rendered:
                        page_items, page_vlm_used = (
                            self._process_rendered_page(
                                entry=entry,
                                full_page_ocr_pages=full_page_ocr_pages,
                                forced_figure_pages=forced_figure_pages,
                                page_vlm_used=page_vlm_used,
                                vlm_deadline=vlm_deadline,
                                image_queue=image_queue,
                            )
                        )
                        items.extend(page_items)
                finally:
                    self._cleanup_rendered_pages(rendered)

        return items, page_vlm_used

    def _render_page(
        self,
        pdf: Any,
        render_lock: threading.Lock,
        page_no: int,
    ) -> Tuple[str, Tuple[float, float]]:
        """渲染单页并保存为临时 JPEG。"""
        with render_lock:
            pdf_page = pdf[page_no - 1]
            pdf_page_size = (
                float(pdf_page.get_width()),
                float(pdf_page.get_height()),
            )
            bitmap = pdf_page.render(
                scale=config.OCR_PDF_RENDER_SCALE
            )
            pil_image = bitmap.to_pil()

        try:
            max_side = int(config.OCR_PDF_RENDER_MAX_SIDE)
            if max_side > 0:
                pil_image.thumbnail((max_side, max_side))

            if pil_image.mode != 'RGB':
                pil_image = pil_image.convert('RGB')

            fd, tmp_path = tempfile.mkstemp(suffix='.jpg')
            with os.fdopen(fd, 'wb') as handle:
                pil_image.save(
                    handle,
                    format='JPEG',
                    quality=max(
                        1,
                        min(100, int(config.OCR_PDF_JPEG_QUALITY)),
                    ),
                    optimize=True,
                )
            return tmp_path, pdf_page_size
        finally:
            try:
                pil_image.close()
            except Exception:
                pass

    def _render_and_ocr(
        self,
        pdf: Any,
        render_lock: threading.Lock,
        page_no: int,
    ) -> Dict[str, Any]:
        """渲染一页并跑整页 OCR。失败时清理临时文件并抛错。"""
        tmp_path = None
        try:
            tmp_path, pdf_page_size = self._render_page(
                pdf,
                render_lock,
                page_no,
            )
            page_result = ocr_client.recognize_page(tmp_path)
            return {
                'page': page_no,
                'path': tmp_path,
                'result': page_result,
                'pdf_page_size': pdf_page_size,
            }
        except Exception as ex:
            retry.record_failure(
                "ocr",
                ex,
                source_type="pdf_page",
                source_ref=f"page:{page_no}",
            )
            self._remove_file(tmp_path)
            raise RuntimeError(f"第 {page_no} 页渲染或 OCR 失败") from ex

    def _process_rendered_page(
        self,
        entry: Dict[str, Any],
        full_page_ocr_pages: set,
        forced_figure_pages: Dict[int, List[Dict[str, Any]]],
        page_vlm_used: int,
        vlm_deadline: Optional[float],
        image_queue=None,
    ) -> Tuple[List[Dict[str, Any]], int]:
        """处理单页 OCR 结果、页级 VLM、页内小块和元数据。"""
        page_no = entry['page']
        tmp_path = entry['path']
        page_result = entry['result']
        is_full_page_ocr = page_no in full_page_ocr_pages
        forced_regions = (
            None
            if is_full_page_ocr
            else forced_figure_pages.get(page_no, [])
        )
        items: List[Dict[str, Any]] = []

        try:
            page_items = page_result['items']
            page_vlm_items, page_vlm_used = self._run_page_vlm(
                page_no=page_no,
                tmp_path=tmp_path,
                page_result=page_result,
                page_items=page_items,
                is_full_page_ocr=is_full_page_ocr,
                page_vlm_used=page_vlm_used,
                vlm_deadline=vlm_deadline,
            )

            figure_vlm_allowed = self._vlm_budget_available(
                vlm_deadline
            )
            figure_items = pdf_figures.recognize_figures(
                page_image_path=tmp_path,
                page_result=page_result,
                items=page_items,
                page=page_no,
                allow_vlm=(
                    figure_vlm_allowed
                    and pdf_figures.decide_figure_vlm(
                        bool(page_vlm_items)
                    )
                ),
                extra_regions=forced_regions,
                dedup_against_page=is_full_page_ocr,
                force_vlm=(
                    figure_vlm_allowed
                    and not is_full_page_ocr
                    and config.PDF_TEXT_PAGE_FIGURE_FORCE_VLM
                ),
                image_queue=image_queue,
            )

            if not is_full_page_ocr:
                page_items = []

            if (
                page_vlm_items
                and str(config.PDF_PAGE_VLM_MODE or '').strip().lower()
                == 'merge'
            ):
                page_items = []

            page_items = pdf_figures.interleave(
                page_items,
                figure_items + page_vlm_items,
            )

            if (
                not page_items
                and is_full_page_ocr
                and config.VLM_ENABLED
                and not self._page_vlm_enabled(is_full_page_ocr)
            ):
                page_items = vlm_client.recognize(tmp_path, page=page_no)

            items = self._attach_page_metadata(
                page_items=page_items,
                page_no=page_no,
                page_result=page_result,
                pdf_page_size=entry['pdf_page_size'],
                is_full_page_ocr=is_full_page_ocr,
            )

            logger.info(
                "第 %s 页完成: 文字/OCR %s 个 + 小块图片 %s 个 + 页级语义 %s 个",
                page_no,
                len(page_items) - len(figure_items) - len(page_vlm_items),
                len(figure_items),
                len(page_vlm_items),
            )
        except Exception as ex:
            raise RuntimeError(f"第 {page_no} 页 OCR/VLM 处理失败") from ex
        finally:
            self._remove_file(tmp_path)

        return items, page_vlm_used

    def _run_page_vlm(
        self,
        page_no: int,
        tmp_path: str,
        page_result: Dict[str, Any],
        page_items: List[Dict[str, Any]],
        is_full_page_ocr: bool,
        page_vlm_used: int,
        vlm_deadline: Optional[float],
    ) -> Tuple[List[Dict[str, Any]], int]:
        """执行单页 VLM，并返回更新后的全文档 VLM 页预算。"""
        if not self._page_vlm_enabled(is_full_page_ocr):
            return [], page_vlm_used

        if not self._vlm_budget_available(vlm_deadline):
            raise RuntimeError(
                f"第 {page_no} 页 VLM 时间预算耗尽，整份解析失败"
            )


        page_vlm_items = pdf_figures.recognize_page_level(
            page_image_path=tmp_path,
            page_result=page_result,
            items=page_items,
            page=page_no,
        )
        if page_vlm_items:
            page_vlm_used += 1
        return page_vlm_items, page_vlm_used

    @staticmethod
    def _vlm_budget_available(
        vlm_deadline: Optional[float],
    ) -> bool:
        """判断整份文档是否还有 VLM 时间预算。"""
        return (
            vlm_deadline is None
            or time.monotonic() < vlm_deadline
        )

    def _page_vlm_enabled(self, is_full_page_ocr: bool) -> bool:
        mode = str(config.PDF_PAGE_VLM_MODE or '').strip().lower()
        return (
            is_full_page_ocr
            and config.PDF_PAGE_VLM_ENABLED
            and mode in ('element', 'merge')
        )

    def _attach_page_metadata(
        self,
        page_items: List[Dict[str, Any]],
        page_no: int,
        page_result: Dict[str, Any],
        pdf_page_size: Tuple[float, float],
        is_full_page_ocr: bool,
    ) -> List[Dict[str, Any]]:
        """给本页元素补齐页码、坐标系和图片来源元数据。"""
        output: List[Dict[str, Any]] = []
        for item in page_items:
            meta = item.get('metadata') or {}
            meta['page'] = page_no
            meta['ocr_page_size'] = [
                int(page_result.get('width') or 0),
                int(page_result.get('height') or 0),
            ]
            meta['bbox_space'] = 'ocr'
            meta['image_origin'] = (
                meta.get('image_origin')
                or 'pdf_page_render'
            )

            if not is_full_page_ocr:
                meta['figure_page_source'] = 'text_page_pdf_image'
                meta['forced_figure_page'] = True
                item['metadata'] = meta
                self._convert_item_bbox_to_pdf(
                    item,
                    page_result,
                    pdf_page_size,
                )
            else:
                item['metadata'] = meta

            output.append(item)
        return output

    def _convert_item_bbox_to_pdf(
        self,
        item: Dict[str, Any],
        page_result: Dict[str, Any],
        pdf_page_size: Tuple[float, float],
    ) -> None:
        """把 OCR 像素 bbox 转成 PDF 点坐标。"""
        metadata = item.get('metadata') or {}
        bbox = metadata.get('bbox')
        if not bbox or len(bbox) != 4:
            return

        ocr_w = float(page_result.get('width') or 0)
        ocr_h = float(page_result.get('height') or 0)
        pdf_w, pdf_h = pdf_page_size
        if ocr_w <= 0 or ocr_h <= 0 or pdf_w <= 0 or pdf_h <= 0:
            return

        metadata['ocr_bbox'] = [float(v) for v in bbox]
        metadata['bbox'] = [
            float(bbox[0]) * pdf_w / ocr_w,
            float(bbox[1]) * pdf_h / ocr_h,
            float(bbox[2]) * pdf_w / ocr_w,
            float(bbox[3]) * pdf_h / ocr_h,
        ]
        metadata['bbox_space'] = 'pdf'
        metadata['pdf_page_size'] = [pdf_w, pdf_h]

        figure_bbox = metadata.get('figure_bbox')
        if figure_bbox and len(figure_bbox) == 4:
            metadata['figure_bbox_ocr'] = [
                float(v) for v in figure_bbox
            ]
            metadata['figure_bbox'] = [
                float(figure_bbox[0]) * pdf_w / ocr_w,
                float(figure_bbox[1]) * pdf_h / ocr_h,
                float(figure_bbox[2]) * pdf_w / ocr_w,
                float(figure_bbox[3]) * pdf_h / ocr_h,
            ]

        item['metadata'] = metadata

    def _cleanup_rendered_pages(
        self,
        rendered: List[Dict[str, Any]],
    ) -> None:
        for entry in rendered:
            self._remove_file(entry.get('path'))

    def _remove_file(self, path: Optional[str]) -> None:
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass
