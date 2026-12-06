"""API 层测试：用依赖注入替换为内存存储，验证 HTTP 契约。"""
from __future__ import annotations

import hashlib
import types

import pytest
from fastapi.testclient import TestClient

from app.main import app, get_service
from app.storage import InMemoryStore
from app.verification import VerificationCache, VerificationService


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def ctx(tmp_path):
    store = InMemoryStore(chunk_size=4)
    a, b = b"hello", b"world!!"
    store.put("pkg/a.tar", a)
    store.put("pkg/b.tar", b)
    cache = VerificationCache(str(tmp_path / "cache.json"))
    service = VerificationService(
        store=store, cache=cache, bucket="test-bucket", chunk_size=4
    )
    app.dependency_overrides[get_service] = lambda: service
    with TestClient(app) as client:
        yield types.SimpleNamespace(
            client=client, store=store, payloads={"a": a, "b": b}
        )
    app.dependency_overrides.clear()


def manifest_item(key: str, data: bytes) -> dict:
    return {"key": key, "size": len(data), "sha256": sha256(data)}


def test_health(ctx):
    resp = ctx.client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


def test_verify_full_match_returns_download_list(ctx):
    body = {
        "read_quota": 1024,
        "manifest": [
            manifest_item("pkg/a.tar", ctx.payloads["a"]),
            manifest_item("pkg/b.tar", ctx.payloads["b"]),
        ],
    }
    resp = ctx.client.post("/api/v1/manifests/verify", json=body)
    assert resp.status_code == 200
    data = resp.json()
    assert data["all_matched"] is True
    assert data["total_bytes_read"] == 5 + 7
    assert len(data["download_list"]) == 2
    for entry in data["download_list"]:
        assert entry["version_id"]
        assert len(entry["sha256"]) == 64


def test_verify_missing_and_no_download_list(ctx):
    body = {
        "read_quota": 1024,
        "manifest": [
            manifest_item("pkg/a.tar", ctx.payloads["a"]),
            manifest_item("pkg/ghost.tar", b"xx"),
        ],
    }
    resp = ctx.client.post("/api/v1/manifests/verify", json=body)
    assert resp.status_code == 200
    data = resp.json()
    assert data["all_matched"] is False
    assert data["download_list"] is None
    statuses = {r["key"]: r["status"] for r in data["results"]}
    assert statuses["pkg/ghost.tar"] == "MISSING"


def test_verify_cache_hit_second_call_zero_read(ctx):
    body = {"read_quota": 1024, "manifest": [manifest_item("pkg/a.tar", ctx.payloads["a"])]}
    first = ctx.client.post("/api/v1/manifests/verify", json=body).json()
    assert first["results"][0]["status"] == "VERIFIED"

    second = ctx.client.post("/api/v1/manifests/verify", json=body).json()
    assert second["results"][0]["status"] == "CACHE_HIT"
    assert second["total_bytes_read"] == 0


def test_verify_version_change_marks_pending(ctx):
    new_data = b"hello-v2-new-content"
    ctx.store.put("pkg/a.tar", new_data, version_id="v2")
    body = {"read_quota": 0, "manifest": [manifest_item("pkg/a.tar", new_data)]}
    resp = ctx.client.post("/api/v1/manifests/verify", json=body).json()
    r = resp["results"][0]
    assert r["version_id"] == "v2"
    assert r["status"] == "PENDING_RECHECK"
    assert resp["all_matched"] is False


def test_verify_quota_exhaustion_counts_read(ctx):
    body = {
        "read_quota": 4,
        "manifest": [manifest_item("pkg/a.tar", ctx.payloads["a"])],  # 5 字节
    }
    data = ctx.client.post("/api/v1/manifests/verify", json=body).json()
    r = data["results"][0]
    assert r["status"] == "QUOTA_EXCEEDED"
    assert r["bytes_read"] == 4
    assert data["total_bytes_read"] == 4


def test_verify_bad_request_validation(ctx):
    # 缺少 read_quota / 空 manifest
    resp = ctx.client.post("/api/v1/manifests/verify", json={"manifest": []})
    assert resp.status_code == 422

    resp = ctx.client.post(
        "/api/v1/manifests/verify",
        json={"read_quota": -1, "manifest": [manifest_item("k", b"x")]},
    )
    assert resp.status_code == 422

    # sha256 不是 64 位十六进制
    resp = ctx.client.post(
        "/api/v1/manifests/verify",
        json={"read_quota": 10, "manifest": [{"key": "k", "size": 1, "sha256": "abc"}]},
    )
    assert resp.status_code == 422


def test_uppercase_sha256_is_accepted_and_normalized(ctx):
    payload = manifest_item("pkg/a.tar", ctx.payloads["a"])
    payload["sha256"] = payload["sha256"].upper()
    resp = ctx.client.post(
        "/api/v1/manifests/verify",
        json={"read_quota": 1024, "manifest": [payload]},
    )
    assert resp.status_code == 200
    assert resp.json()["results"][0]["status"] == "VERIFIED"
