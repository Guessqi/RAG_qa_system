"""DOCX 长文档模式：attempt 目录、JSONL sink 与生命周期管理。"""

import json
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List


@dataclass(frozen=True)
class DocxLongDocOptions:
    """DOCX 长文档执行选项；阈值只切换模式，不限制内容总量。"""

    enabled: bool
    min_blocks: int
    min_chars: int
    min_file_bytes: int
    min_image_assets: int
    body_batch_size: int
    image_batch_size: int
    temp_root: str
    keep_temp_on_success: bool = False
    keep_temp_on_failure: bool = False


class ItemSink:
    """元素输出统一接口。"""

    def append(self, item: Dict[str, Any]) -> None:
        raise NotImplementedError

    def extend(self, items: Iterable[Dict[str, Any]]) -> None:
        for item in items:
            self.append(item)

    def close(self) -> None:
        """释放底层资源。"""


class MemoryItemSink(ItemSink):
    """短文档内存路径。"""

    def __init__(self) -> None:
        self.items: List[Dict[str, Any]] = []

    def append(self, item: Dict[str, Any]) -> None:
        self.items.append(item)


class JsonlItemSink(ItemSink):
    """长文档正文 JSONL 路径，避免正文结果长期驻留内存。"""

    def __init__(self, path: str) -> None:
        self.path = path
        self.index = 0
        self._handle = open(path, "a", encoding="utf-8")

    def append(self, item: Dict[str, Any]) -> None:
        record = {
            "order_index": self.index,
            "kind": _kind_from_item(item),
            "item": item,
        }
        self._handle.write(
            json.dumps(record, ensure_ascii=False, default=str) + "\n"
        )
        self.index += 1

    def close(self) -> None:
        if not self._handle.closed:
            self._handle.flush()
            self._handle.close()

    def iter_items(self) -> Iterator[Dict[str, Any]]:
        """按写入顺序读取正文元素。"""
        self.close()
        with open(self.path, "r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                record = json.loads(line)
                item = record.get("item")
                if isinstance(item, dict):
                    yield item

    def read_items(self) -> List[Dict[str, Any]]:
        """读取全部正文元素，供当前列表式 API 收口使用。"""
        return list(self.iter_items())


class DocxLongDocAttempt:
    """单次解析的临时文件边界；失败和成功都不会被下一轮复用。"""

    def __init__(
        self,
        source_path: str,
        options: DocxLongDocOptions,
    ) -> None:
        self.source_path = source_path
        self.options = options
        self.attempt_dir = (
            Path(options.temp_root) / f"attempt_{uuid.uuid4().hex}"
        )
        self.body_path = self.attempt_dir / "body.jsonl"
        self.image_refs_path = self.attempt_dir / "image_refs.jsonl"
        self.image_results_path = self.attempt_dir / "image_results.jsonl"
        self.errors_path = self.attempt_dir / "errors.jsonl"

    @classmethod
    def create(
        cls,
        *,
        source_path: str,
        options: DocxLongDocOptions,
    ) -> "DocxLongDocAttempt":
        attempt = cls(source_path=source_path, options=options)
        attempt.attempt_dir.mkdir(parents=True, exist_ok=False)
        attempt.body_path.touch()
        attempt.image_refs_path.touch()
        attempt.image_results_path.touch()
        return attempt

    def append_image_ref(self, record: Dict[str, Any]) -> None:
        """记录图片出现位置，不写 blob 本体。"""
        self._append_jsonl(self.image_refs_path, record)

    def append_image_result(self, record: Dict[str, Any]) -> None:
        """记录资产级识别结果和上传结果。"""
        self._append_jsonl(self.image_results_path, record)

    def append_error(self, record: Dict[str, Any]) -> None:
        """记录本次 attempt 的失败信息。"""
        self._append_jsonl(self.errors_path, record)

    def cleanup_on_success(self) -> None:
        """成功后清理 attempt。"""
        if self.options.keep_temp_on_success:
            return
        shutil.rmtree(self.attempt_dir, ignore_errors=True)

    def cleanup_on_failure(self) -> None:
        """失败后清理 attempt，禁止下一轮复用。"""
        if self.options.keep_temp_on_failure:
            return
        shutil.rmtree(self.attempt_dir, ignore_errors=True)

    @staticmethod
    def _append_jsonl(path: Path, record: Dict[str, Any]) -> None:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(record, ensure_ascii=False, default=str) + "\n"
            )


def should_use_long_doc_mode(
    *,
    docx_path: str,
    estimated_blocks: int,
    estimated_chars: int,
    image_asset_count: int,
    options: DocxLongDocOptions,
) -> bool:
    """根据结构指标决定是否进入长文档模式。"""
    if not options.enabled:
        return False

    file_bytes = Path(docx_path).stat().st_size
    return any([
        estimated_blocks >= options.min_blocks,
        estimated_chars >= options.min_chars,
        file_bytes >= options.min_file_bytes,
        image_asset_count >= options.min_image_assets,
    ])


def _kind_from_item(item: Dict[str, Any]) -> str:
    content_type = str(item.get("content_type") or "").lower()
    if content_type == "image":
        return "image"
    if content_type == "table":
        return "table"
    return "text"


def record_blob_ref(ref: Dict[str, Any]) -> Dict[str, Any]:
    """把图片引用转为可落盘 JSONL 的轻量记录。"""
    blob = ref.get("blob") or b""
    return {
        "relationship_id": ref.get("relationship_id"),
        "part_name": ref.get("part_name"),
        "content_type": ref.get("content_type"),
        "width_px": ref.get("width_px"),
        "height_px": ref.get("height_px"),
        "blob_size": len(blob),
        "unresolved_visual": bool(ref.get("unresolved_visual")),
    }

