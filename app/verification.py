"""核验服务：版本核对、额度控制、摘要缓存复用与换版标记。"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from app.config import Settings, settings
from app.models import (
    DownloadEntry,
    ItemResult,
    ItemStatus,
    ManifestItem,
    VerifyResponse,
)
from app.storage import ObjectMeta, ObjectStore


@dataclass
class CachedEntry:
    version_id: str
    size: int
    sha256: str


class VerificationCache:
    """已核验摘要缓存，按 (bucket, key, version_id) 复用，文件持久化。"""

    def __init__(self, path: str) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._data: Dict[str, Dict[str, CachedEntry]] = {}
        self._load()

    def _load(self) -> None:
        try:
            with open(self._path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except FileNotFoundError:
            return
        except (json.JSONDecodeError, OSError):
            # 缓存损坏不影响正确性：当作空缓存处理
            return
        for bucket, items in raw.get("buckets", {}).items():
            self._data[bucket] = {
                key: CachedEntry(**entry) for key, entry in items.items()
            }

    def _flush_locked(self) -> None:
        directory = os.path.dirname(self._path) or "."
        os.makedirs(directory, exist_ok=True)
        payload = {
            "buckets": {
                bucket: {
                    key: entry.__dict__ for key, entry in items.items()
                }
                for bucket, items in self._data.items()
            }
        }
        fd, tmp = tempfile.mkstemp(prefix=".cache-", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False)
            os.replace(tmp, self._path)
        except BaseException:
            os.unlink(tmp)
            raise

    def get(self, bucket: str, key: str, version_id: str) -> Optional[CachedEntry]:
        with self._lock:
            entry = self._data.get(bucket, {}).get(key)
            if entry and entry.version_id == version_id:
                return entry
        return None

    def put(self, bucket: str, key: str, entry: CachedEntry) -> None:
        with self._lock:
            self._data.setdefault(bucket, {})[key] = entry
            self._flush_locked()


class QuotaTracker:
    """本次读取额度跟踪：任何已产出字节（含失败前读到的）都计入。"""

    def __init__(self, quota: int) -> None:
        self.quota = quota
        self.used = 0

    @property
    def remaining(self) -> int:
        return self.quota - self.used

    def take(self, n: int) -> None:
        """登记一个已交付数据块的 n 字节；剩余额度不足整块时拒绝。

        数据块是流式交付的最小单位：块未完整交付前不构成“已读到”，
        因此超额块不计入实读量；此前完整交付的块均已如实记账。
        """
        if n > self.remaining:
            raise QuotaExceeded(self.remaining, n)
        self.used += n


class QuotaExceeded(RuntimeError):
    def __init__(self, remaining: int, wanted: int) -> None:
        super().__init__(f"读取额度不足：剩余 {remaining} 字节，本次需要 {wanted} 字节")
        self.remaining = remaining
        self.wanted = wanted


class VerificationService:
    def __init__(
        self,
        store: ObjectStore,
        cache: VerificationCache,
        bucket: str,
        cfg: Settings = settings,
        chunk_size: int | None = None,
    ) -> None:
        self._store = store
        self._cache = cache
        self._bucket = bucket
        self._cfg = cfg
        self._chunk_size = chunk_size if chunk_size is not None else cfg.chunk_size

    def verify(self, items: List[ManifestItem], quota: int) -> VerifyResponse:
        tracker = QuotaTracker(quota)
        results: List[ItemResult] = []

        for item in items:
            results.append(self._verify_one(item, tracker))

        all_matched = all(
            r.status in (ItemStatus.VERIFIED, ItemStatus.CACHE_HIT) for r in results
        )
        total = tracker.used
        download_list: Optional[List[DownloadEntry]] = None
        if all_matched:
            download_list = [
                DownloadEntry(
                    key=r.key,
                    version_id=r.version_id,  # type: ignore[arg-type]
                    size=r.actual_size if r.actual_size is not None else r.expected_size,
                    sha256=r.actual_sha256 or r.expected_sha256,
                )
                for r in results
            ]
        return VerifyResponse(
            all_matched=all_matched,
            read_quota=quota,
            total_bytes_read=total,
            quota_remaining=tracker.remaining,
            results=results,
            download_list=download_list,
        )

    def _verify_one(self, item: ManifestItem, tracker: QuotaTracker) -> ItemResult:
        result = ItemResult(
            key=item.key,
            status=ItemStatus.PENDING_RECHECK,
            expected_size=item.size,
            expected_sha256=item.sha256,
        )
        # 1) 出清单前核对当前版本
        try:
            meta = self._store.head(item.key)
        except Exception as exc:  # 存储侧故障按读取错误上报
            result.status = ItemStatus.READ_ERROR
            result.reason = f"查询对象元数据失败：{exc}"
            return result

        if meta is None:
            result.status = ItemStatus.MISSING
            result.reason = "桶中不存在该对象键，备站缺件"
            return result
        result.version_id = meta.version_id
        result.actual_size = meta.size

        # 2) 长度先比对（HEAD 不消耗读取额度）
        if meta.size != item.size:
            result.status = ItemStatus.LENGTH_MISMATCH
            result.reason = (
                f"长度不符：清单声明 {item.size} 字节，当前版本实际 {meta.size} 字节"
            )
            return result

        # 3) 复用同一对象版本已核验的摘要
        cached = self._cache.get(self._bucket, item.key, meta.version_id)
        if cached is not None:
            if cached.size == meta.size and cached.sha256 == item.sha256.lower():
                result.status = ItemStatus.CACHE_HIT
                result.actual_sha256 = cached.sha256
                result.reason = (
                    f"版本 {meta.version_id} 此前已核验，复用缓存摘要，本次未读取对象内容"
                )
                return result
            # 同版本缓存与清单不一致：缓存是实算结果，以实算为准，标记不符
            result.status = ItemStatus.DIGEST_MISMATCH
            result.actual_sha256 = cached.sha256
            result.reason = (
                f"已核验缓存摘要 {cached.sha256} 与清单声明 {item.sha256} 不符"
            )
            return result

        # 4) 无缓存：需全量实读核验（换版对象同样走这里，旧版本缓存不复用）
        #    额度完全为 0：无从读起，直接标待复查；有余量则进入流式核验，
        #    中途额度耗尽时已读到的字节照常计入实读总量。
        if tracker.remaining == 0:
            result.status = ItemStatus.PENDING_RECHECK
            result.reason = (
                f"对象已换版或首次核验（当前版本 {meta.version_id} 无缓存），"
                f"本次读取额度已用尽，需 {meta.size} 字节方可复查，标记待复查"
            )
            return result

        digest, bytes_read, error = self._stream_hash(item.key, meta, tracker)
        result.bytes_read = bytes_read
        if error is not None:
            # 读取失败前已读到的字节已由 tracker 计入实读总量
            if isinstance(error, QuotaExceeded):
                result.status = ItemStatus.QUOTA_EXCEEDED
                result.reason = (
                    f"读取到第 {bytes_read} 字节时额度用尽，已读字节计入本次实读量；{error}"
                )
            else:
                result.status = ItemStatus.READ_ERROR
                result.reason = (
                    f"读取到第 {bytes_read} 字节时失败，已读字节计入本次实读量：{error}"
                )
            result.actual_sha256 = digest.hexdigest() if bytes_read else None
            return result

        actual_sha = digest.hexdigest()
        result.actual_sha256 = actual_sha
        if actual_sha != item.sha256.lower():
            result.status = ItemStatus.DIGEST_MISMATCH
            result.reason = f"实算 SHA-256 {actual_sha} 与清单声明 {item.sha256} 不符"
            return result

        # 5) 全批吻合的事实落缓存，后续同版本可直接复用
        self._cache.put(
            self._bucket,
            item.key,
            CachedEntry(version_id=meta.version_id, size=meta.size, sha256=actual_sha),
        )
        result.status = ItemStatus.VERIFIED
        result.reason = "全量读取核验通过"
        return result

    def _stream_hash(
        self,
        key: str,
        meta: ObjectMeta,
        tracker: QuotaTracker,
    ) -> Tuple[hashlib._Hash, int, Optional[Exception]]:
        digest = hashlib.sha256()
        bytes_read = 0
        try:
            for chunk in self._store.stream(key):
                # 先扣额度再入摘要；超额块未完整交付，不计入 bytes_read，
                # 此前完整交付的块都已计入，符合“失败前已读到的字节也算”
                tracker.take(len(chunk))
                digest.update(chunk)
                bytes_read += len(chunk)
        except QuotaExceeded as exc:
            return digest, bytes_read, exc
        except Exception as exc:  # 网络中断、对象被并发删除等
            return digest, bytes_read, exc
        if bytes_read != meta.size:
            return (
                digest,
                bytes_read,
                IOError(
                    f"流提前结束：期望 {meta.size} 字节，实际仅读到 {bytes_read} 字节"
                ),
            )
        return digest, bytes_read, None
