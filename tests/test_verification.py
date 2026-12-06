"""核验服务单元测试：使用内存对象存储，不依赖 Docker/MinIO。"""
from __future__ import annotations

import hashlib

import pytest

from app.config import Settings
from app.models import ItemStatus, ManifestItem
from app.storage import InMemoryStore
from app.verification import VerificationCache, VerificationService


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def cfg(tmp_path):
    return Settings(
        minio_endpoint="local",
        minio_access_key="x",
        minio_secret_key="x",
        minio_bucket="test-bucket",
        minio_secure=False,
        chunk_size=4,  # 小块，便于覆盖分块与故障注入
        cache_path=str(tmp_path / "cache.json"),
        fail_after_bytes=-1,
    )


@pytest.fixture
def cache(tmp_path):
    return VerificationCache(str(tmp_path / "cache.json"))


def make_service(store, cache, cfg) -> VerificationService:
    return VerificationService(
        store=store, cache=cache, bucket="test-bucket", cfg=cfg, chunk_size=cfg.chunk_size
    )


def make_store(cfg, fail_after: int = -1) -> InMemoryStore:
    return InMemoryStore(fail_after_bytes=fail_after, chunk_size=cfg.chunk_size)


def item(key: str, data: bytes) -> ManifestItem:
    return ManifestItem(key=key, size=len(data), sha256=sha256(data))


def test_all_verified_and_download_list(cfg, cache):
    store = make_store(cfg)
    a, b = b"hello", b"world!!"
    store.put("pkg/a.tar", a)
    store.put("pkg/b.tar", b)
    svc = make_service(store, cache, cfg)

    resp = svc.verify([item("pkg/a.tar", a), item("pkg/b.tar", b)], quota=1024)

    assert resp.all_matched is True
    assert resp.total_bytes_read == len(a) + len(b)
    assert resp.quota_remaining == 1024 - len(a) - len(b)
    assert {r.status for r in resp.results} == {ItemStatus.VERIFIED}
    assert resp.download_list is not None
    assert {e.key for e in resp.download_list} == {"pkg/a.tar", "pkg/b.tar"}
    assert all(e.version_id for e in resp.download_list)


def test_missing_object(cfg, cache):
    store = make_store(cfg)
    store.put("pkg/a.tar", b"abc")
    svc = make_service(store, cache, cfg)

    resp = svc.verify(
        [item("pkg/a.tar", b"abc"), item("pkg/missing", b"zzz")], quota=1024
    )

    assert resp.all_matched is False
    assert resp.download_list is None
    statuses = {r.key: r.status for r in resp.results}
    assert statuses["pkg/missing"] == ItemStatus.MISSING
    missing = next(r for r in resp.results if r.key == "pkg/missing")
    assert "缺件" in (missing.reason or "")


def test_length_mismatch(cfg, cache):
    store = make_store(cfg)
    store.put("pkg/a.tar", b"abcd")
    svc = make_service(store, cache, cfg)
    wrong = ManifestItem(key="pkg/a.tar", size=99, sha256=sha256(b"abcd"))

    resp = svc.verify([wrong], quota=1024)

    assert resp.all_matched is False
    assert resp.results[0].status == ItemStatus.LENGTH_MISMATCH
    assert resp.total_bytes_read == 0  # HEAD 不耗额度


def test_digest_mismatch(cfg, cache):
    store = make_store(cfg)
    store.put("pkg/a.tar", b"abcd")
    svc = make_service(store, cache, cfg)
    wrong = ManifestItem(key="pkg/a.tar", size=4, sha256=sha256(b"xxxx"))

    resp = svc.verify([wrong], quota=1024)

    assert resp.results[0].status == ItemStatus.DIGEST_MISMATCH
    assert resp.results[0].actual_sha256 == sha256(b"abcd")
    assert resp.total_bytes_read == 4
    # 不符结果不得写缓存
    assert cache.get("test-bucket", "pkg/a.tar", "v1") is None


def test_cache_hit_skips_read(cfg, cache):
    store = make_store(cfg)
    store.put("pkg/a.tar", b"abcd")
    svc = make_service(store, cache, cfg)
    first = svc.verify([item("pkg/a.tar", b"abcd")], quota=1024)
    assert first.results[0].status == ItemStatus.VERIFIED
    assert first.total_bytes_read == 4

    # 第二次：同版本命中缓存，零读取
    second = svc.verify([item("pkg/a.tar", b"abcd")], quota=1024)
    assert second.results[0].status == ItemStatus.CACHE_HIT
    assert second.total_bytes_read == 0
    assert second.all_matched is True
    assert second.download_list[0].version_id == "v1"


def test_version_change_invalidates_cache_and_pending_when_quota_short(cfg, cache):
    store = make_store(cfg)
    store.put("pkg/a.tar", b"abcd")
    svc = make_service(store, cache, cfg)
    svc.verify([item("pkg/a.tar", b"abcd")], quota=1024)

    # 换版：新版本长度不同（模拟巡检包重新发布）
    new_data = b"abcdefgh"
    store.put("pkg/a.tar", new_data, version_id="v2")
    # 额度给 0：换版对象无法复查 -> 待复查，且不能复用旧版本缓存
    resp = svc.verify([item("pkg/a.tar", new_data)], quota=0)

    r = resp.results[0]
    assert r.version_id == "v2"
    assert r.status in (ItemStatus.QUOTA_EXCEEDED, ItemStatus.PENDING_RECHECK)
    assert resp.all_matched is False
    assert resp.download_list is None

    # 额度充足后复查通过并写入新缓存
    ok = svc.verify([item("pkg/a.tar", new_data)], quota=1024)
    assert ok.results[0].status == ItemStatus.VERIFIED
    again = svc.verify([item("pkg/a.tar", new_data)], quota=1024)
    assert again.results[0].status == ItemStatus.CACHE_HIT


def test_quota_exceeded_before_start(cfg, cache):
    store = make_store(cfg)
    store.put("pkg/a.tar", b"abcdefgh")
    svc = make_service(store, cache, cfg)

    resp = svc.verify([item("pkg/a.tar", b"abcdefgh")], quota=0)

    r = resp.results[0]
    assert r.status == ItemStatus.PENDING_RECHECK
    assert r.bytes_read == 0
    assert resp.total_bytes_read == 0


def test_partial_quota_reads_until_exhausted(cfg, cache):
    store = make_store(cfg)
    store.put("pkg/a.tar", b"abcdefgh")
    svc = make_service(store, cache, cfg)

    # 额度 4（一个块）< 对象 8：先实读 4 字节，下一块交付前额度耗尽
    resp = svc.verify([item("pkg/a.tar", b"abcdefgh")], quota=4)

    r = resp.results[0]
    assert r.status == ItemStatus.QUOTA_EXCEEDED
    assert r.bytes_read == 4
    assert resp.total_bytes_read == 4
    assert resp.quota_remaining == 0


def test_read_error_counts_bytes_already_read(cfg, cache):
    # 故障注入阈值 4：前 4 字节（一个整块）交付后，下一次读取中断
    store = make_store(cfg, fail_after=4)
    data = b"abcdefghijkl"  # 12 字节
    store.put("pkg/a.tar", data)
    svc = make_service(store, cache, cfg)

    resp = svc.verify([item("pkg/a.tar", data)], quota=1024)

    r = resp.results[0]
    assert r.status == ItemStatus.READ_ERROR
    assert r.bytes_read == 4  # 失败前已读到的字节照实计入
    assert resp.total_bytes_read == 4
    assert "已读字节计入" in (r.reason or "")


def test_mid_stream_quota_exhaustion_counts_read_bytes(cfg, cache):
    store = make_store(cfg)
    data = b"abcdefghijkl"  # 12 字节，chunk_size=4
    store.put("pkg/a.tar", data)
    svc = make_service(store, cache, cfg)

    # 额度只够前两个块（8 字节），第三个块扣额度时超额
    resp = svc.verify([item("pkg/a.tar", data)], quota=8)

    r = resp.results[0]
    assert r.status == ItemStatus.QUOTA_EXCEEDED
    assert r.bytes_read == 8
    assert resp.total_bytes_read == 8
    assert resp.quota_remaining == 0
    assert resp.all_matched is False


def test_quota_consumed_across_items_in_order(cfg, cache):
    store = make_store(cfg)
    store.put("pkg/a.tar", b"aaaa")  # 4
    store.put("pkg/b.tar", b"bbbbbbbb")  # 8
    svc = make_service(store, cache, cfg)

    resp = svc.verify(
        [item("pkg/a.tar", b"aaaa"), item("pkg/b.tar", b"bbbbbbbb")], quota=10
    )

    first, second = resp.results
    assert first.status == ItemStatus.VERIFIED
    assert second.status == ItemStatus.QUOTA_EXCEEDED
    # 第一项读 4，第二项在剩余 6 字节额度内实读一个块（4 字节）后耗尽
    assert second.bytes_read == 4
    assert resp.total_bytes_read == 8
    assert resp.quota_remaining == 2


def test_cache_persists_across_service_instances(tmp_path, cfg, cache):
    store = make_store(cfg)
    store.put("pkg/a.tar", b"abcd")
    svc1 = make_service(store, cache, cfg)
    svc1.verify([item("pkg/a.tar", b"abcd")], quota=1024)

    # 模拟容器重启：新建缓存实例从同一文件加载
    cache2 = VerificationCache(cfg.cache_path if hasattr(cfg, "cache_path") else str(tmp_path / "cache.json"))
    svc2 = make_service(store, cache2, cfg)
    resp = svc2.verify([item("pkg/a.tar", b"abcd")], quota=1024)
    assert resp.results[0].status == ItemStatus.CACHE_HIT
    assert resp.total_bytes_read == 0


def test_cached_digest_conflicts_with_manifest(cfg, tmp_path):
    store = make_store(cfg)
    store.put("pkg/a.tar", b"abcd")
    c = VerificationCache(str(tmp_path / "cache.json"))
    svc = make_service(store, c, cfg)
    # 先以正确清单核验，建立缓存
    svc.verify([item("pkg/a.tar", b"abcd")], quota=1024)
    # 再提交同版本但错误摘要的清单（合法的 64 位十六进制，但与实际不符）
    bad = ManifestItem(key="pkg/a.tar", size=4, sha256="0" * 64)
    resp = svc.verify([bad], quota=1024)
    assert resp.results[0].status == ItemStatus.DIGEST_MISMATCH
    assert resp.results[0].bytes_read == 0  # 直接用缓存实算值判定，无需再读
