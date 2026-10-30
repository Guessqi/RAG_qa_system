"""本地文件系统后端（``STORAGE_BACKEND=local``，默认）。

用途：**离线自检 / 单机联调 / 无 MinIO 环境的兜底**。它不是"玩具实现"——
它把契约里那几个最容易出错的语义一次做对：

* **去重是精确的**：同名对象存在时会**逐字节比对 sha256**，只有内容完全一致才
  算复用（``created=False, existed=True``）；内容不同则覆盖并报告 ``created=True``，
  绝不把 A 图的内容当成 B 图返回。
* **落盘是原子的**：先写同目录临时文件再 ``os.replace``，避免解析器/浏览器读到
  半截文件。
* **逻辑桶名是 ``local``、路径是相对键**（不是绝对路径）—— 切后端时数据库里
  ``image_minio_bucket`` / ``image_minio_path`` 的形态保持一致。
"""

from __future__ import annotations

import hashlib
import os
import uuid
from pathlib import Path
from typing import Any

from ..errors import StorageBackendError, StorageObjectNotFound
from ..keys import key_to_path, normalize_key
from ..settings import Settings
from .base import DeleteResult, ObjectStat, ObjectStream, PutResult, StorageBackend

__all__ = ["LocalBackend"]

CHUNK = 1024 * 1024


class LocalBackend(StorageBackend):
    """把对象写进 ``STORAGE_LOCAL_ROOT`` 下的相对键路径。"""

    name = "local"
    LOGICAL_BUCKET = "local"

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self.root = settings.local_root_path

    @property
    def bucket(self) -> str:
        return self.LOGICAL_BUCKET

    # ------------------------------------------------------------------ #
    def describe(self) -> dict[str, Any]:
        return {
            "backend": self.name,
            "bucket": self.bucket,
            "root": str(self.root),
            "root_exists": self.root.is_dir(),
            "url_prefix": self.settings.local_url_prefix,
        }

    # ------------------------------------------------------------------ #
    def put(
        self,
        key: str,
        data: bytes,
        content_type: str,
        *,
        sha256: str = "",
        dedup: bool = True,
    ) -> PutResult:
        normalized = normalize_key(key)
        path = key_to_path(self.root, normalized)
        digest = (sha256 or "").strip().lower() or hashlib.sha256(data).hexdigest()
        existed_before = path.is_file()

        if dedup and existed_before:
            existing = self._stat_path(path, normalized, compute_sha256=True)
            if existing is not None and existing.sha256 == digest and existing.size == len(data):
                # 内容完全一致 → 复用，不重写（解析器不会回滚这个对象）
                return self._result(
                    normalized, data, content_type, digest,
                    created=False, existed=True, etag=existing.etag, path=path,
                )
            if existing is not None and existing.size != len(data):
                # 同名不同内容 → 覆盖（下面照常写），并如实报告 existed=True
                pass

        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}")
            try:
                with open(tmp, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp, path)
            finally:
                if tmp.exists():
                    try:
                        tmp.unlink()
                    except OSError:
                        pass
        except OSError as ex:
            raise StorageBackendError(f"本地写入失败：key={normalized}, path={path}, error={ex}") from ex

        return self._result(
            normalized, data, content_type, digest,
            created=True, existed=existed_before, etag=digest, path=path,
        )

    # ------------------------------------------------------------------ #
    def delete(self, key: str) -> DeleteResult:
        normalized = normalize_key(key)
        path = key_to_path(self.root, normalized)
        if not path.is_file():
            if path.exists() and path.is_dir():
                raise StorageBackendError(
                    f"本地删除失败：key={normalized} 是一个目录（不是对象），拒绝删除"
                )
            return DeleteResult(
                key=normalized, bucket=self.bucket, deleted=False, existed=False, backend=self.name
            )
        try:
            path.unlink()
            self._prune_empty_dirs(path.parent)
        except OSError as ex:
            raise StorageBackendError(f"本地删除失败：key={normalized}, path={path}, error={ex}") from ex
        return DeleteResult(
            key=normalized, bucket=self.bucket, deleted=True, existed=True, backend=self.name
        )

    # ------------------------------------------------------------------ #
    def stat(self, key: str) -> ObjectStat | None:
        normalized = normalize_key(key)
        return self._stat_path(key_to_path(self.root, normalized), normalized, compute_sha256=True)

    # ------------------------------------------------------------------ #
    def open_object(self, key: str) -> ObjectStream:
        """打开本地文件做流式读取（不把整个文件读进内存）。

        ``stat`` 会算 sha256（那是元信息接口，值钱），这里**不算** —— 下载路径上
        多读一遍文件只会白费 IO；完整性校验由调用方用自己记的 sha256 做。
        """
        normalized = normalize_key(key)
        path = key_to_path(self.root, normalized)
        if not path.is_file():
            if path.exists() and path.is_dir():
                raise StorageBackendError(
                    f"本地下载失败：key={normalized} 是一个目录（不是对象），拒绝读取"
                )
            raise StorageObjectNotFound(f"本地下载失败：key={normalized} 不存在")
        try:
            size = int(path.stat().st_size)
            handle = open(path, "rb")
        except OSError as ex:
            raise StorageBackendError(
                f"本地下载失败：key={normalized}, path={path}, error={ex}"
            ) from ex
        return ObjectStream(
            key=normalized,
            bucket=self.bucket,
            content_type=_content_type_for(path),
            size=size,
            backend=self.name,
            source=handle,
        )

    # ------------------------------------------------------------------ #
    # 内部
    # ------------------------------------------------------------------ #
    def _stat_path(self, path: Path, key: str, *, compute_sha256: bool) -> ObjectStat | None:
        if not path.is_file():
            return None
        try:
            stat_result = path.stat()
            digest = _sha256_file(path) if compute_sha256 else ""
        except OSError as ex:
            raise StorageBackendError(f"本地读取元信息失败：key={key}, path={path}, error={ex}") from ex
        return ObjectStat(
            key=key,
            size=int(stat_result.st_size),
            etag=digest or f"size-{stat_result.st_size}",
            content_type=_content_type_for(path),
            sha256=digest,
            last_modified=_iso_utc(stat_result.st_mtime),
            backend=self.name,
        )

    def _result(
        self,
        key: str,
        data: bytes,
        content_type: str,
        digest: str,
        *,
        created: bool,
        existed: bool,
        etag: str,
        path: Path,
    ) -> PutResult:
        return PutResult(
            key=key,
            bucket=self.bucket,
            size=len(data),
            sha256=digest,
            content_type=content_type,
            created=created,
            existed=existed,
            etag=etag,
            url=self.settings.url_for_key(key),
            backend=self.name,
        )

    def _prune_empty_dirs(self, start: Path) -> None:
        """删掉对象后顺手清理空目录（到根为止），避免 ``.storage`` 里堆一堆空目录。"""
        base = self.root.resolve()
        current = start.resolve()
        while current != base and base in current.parents:
            try:
                next(current.iterdir())
                return
            except StopIteration:
                try:
                    current.rmdir()
                except OSError:
                    return
                current = current.parent
            except OSError:
                return


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(CHUNK)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def _content_type_for(path: Path) -> str:
    import mimetypes

    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def _iso_utc(timestamp: float) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat(timespec="seconds")
