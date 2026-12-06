#!/usr/bin/env python3
"""无 Docker 离线演示：内存对象存储 + 真实核验服务，覆盖全部核验分支。

运行：python3 scripts/offline_demo.py
输出每个场景的完整回包 JSON（与 HTTP 接口同构，可直接对照）。
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.models import ManifestItem
from app.storage import InMemoryStore
from app.verification import VerificationCache, VerificationService

CHUNK = 4  # 小块，便于演示中途耗尽与读取失败


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def item(key: str, data: bytes) -> ManifestItem:
    return ManifestItem(key=key, size=len(data), sha256=sha256(data))


def show(title: str, resp) -> None:
    print(f"\n==================== {title} ====================")
    print(json.dumps(resp.model_dump(mode="json"), ensure_ascii=False, indent=2))


def main() -> None:
    tmp = tempfile.mkdtemp(prefix="offline-demo-")
    cache = VerificationCache(f"{tmp}/cache.json")
    store = InMemoryStore(chunk_size=CHUNK)

    pkg_a = b"PK\x03\x04 inspection payload\n" * 10   # 230 字节
    pkg_b = b"checksums line\n" * 8                    # 120 字节
    store.put("inspection/daily-2026-12-06.tar.gz", pkg_a)
    store.put("inspection/checksums.txt", pkg_b)

    svc = VerificationService(store=store, cache=cache, bucket="demo", chunk_size=CHUNK)

    # 1. 全批吻合 -> 含版本 ID 的下载清单
    ok = svc.verify([item("inspection/daily-2026-12-06.tar.gz", pkg_a),
                     item("inspection/checksums.txt", pkg_b)], quota=4096)
    show("1. 首次核验全批吻合（VERIFIED + download_list）", ok)

    # 2. 同版本二次核验 -> 缓存命中，零实读
    cached = svc.verify([item("inspection/daily-2026-12-06.tar.gz", pkg_a),
                         item("inspection/checksums.txt", pkg_b)], quota=4096)
    show("2. 同版本复查（CACHE_HIT，total_bytes_read=0）", cached)

    # 3. 摘要不符
    bad_digest = ManifestItem(key="inspection/checksums.txt", size=len(pkg_b), sha256="0" * 64)
    show("3. 摘要不符（DIGEST_MISMATCH）", svc.verify([bad_digest], quota=4096))

    # 4. 长度不符
    bad_size = ManifestItem(key="inspection/checksums.txt", size=len(pkg_b) + 99, sha256=sha256(pkg_b))
    show("4. 长度不符（LENGTH_MISMATCH，不耗读取额度）", svc.verify([bad_size], quota=4096))

    # 5. 缺件
    missing = ManifestItem(key="inspection/ghost.tar", size=8, sha256=sha256(b"xxxxxxxx"))
    show("5. 缺件（MISSING，不给下载清单）", svc.verify([missing], quota=4096))

    # 6. 额度不足，流式读到耗尽（已读字节计入）。用独立缓存避免命中场景 1 的缓存
    fresh_cache_1 = VerificationCache(f"{tmp}/cache-q.json")
    quota_svc = VerificationService(store=store, cache=fresh_cache_1, bucket="demo", chunk_size=CHUNK)
    show("6. 额度不足（QUOTA_EXCEEDED，已读 8 字节照实计入）",
         quota_svc.verify([item("inspection/daily-2026-12-06.tar.gz", pkg_a)], quota=8))

    # 7. 读取失败：失败前字节计入（独立存储与缓存，确保走真实读取路径）
    fail_store = InMemoryStore(fail_after_bytes=8, chunk_size=CHUNK)
    fail_store.put("inspection/daily-2026-12-06.tar.gz", pkg_a)
    fail_svc = VerificationService(
        store=fail_store, cache=VerificationCache(f"{tmp}/cache-f.json"),
        bucket="demo", chunk_size=CHUNK,
    )
    show("7. 读取中断（READ_ERROR，失败前已读 8 字节计入实读量）",
         fail_svc.verify([item("inspection/daily-2026-12-06.tar.gz", pkg_a)], quota=4096))

    # 8. 换版 -> 旧缓存失效；零额度标待复查；补足后复查通过
    new_b = b"checksums line republished\n" * 8
    store.put("inspection/checksums.txt", new_b, version_id="v2")
    show("8a. 换版且额度为 0（PENDING_RECHECK）",
         svc.verify([item("inspection/checksums.txt", new_b)], quota=0))
    rechecked = svc.verify([item("inspection/checksums.txt", new_b)], quota=4096)
    show("8b. 换版后补足额度复查（VERIFIED，新版本写入缓存）", rechecked)
    show("8c. 再复查（CACHE_HIT，版本 v2）",
         svc.verify([item("inspection/checksums.txt", new_b)], quota=4096))


if __name__ == "__main__":
    main()
