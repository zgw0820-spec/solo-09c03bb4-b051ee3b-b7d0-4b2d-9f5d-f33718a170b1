"""MinIOStore 适配器测试：用假 S3 客户端验证 head/stream 与故障注入，不依赖真实 MinIO。"""
from __future__ import annotations

import hashlib

import pytest

from app.storage import MinIOStore, ObjectMeta


class FakeBody:
    def __init__(self, data: bytes, chunk_size: int):
        self._data = data
        self._chunk = chunk_size
        self._pos = 0
        self.closed = False

    def read(self, n: int) -> bytes:
        n = min(n, self._chunk)
        part = self._data[self._pos : self._pos + n]
        self._pos += len(part)
        return part

    def close(self) -> None:
        self.closed = True


class FakeS3Client:
    def __init__(self, objects: dict, missing: bool = False):
        # key -> (version_id, data)
        self._objects = objects
        self._missing = missing

    def head_object(self, Bucket: str, Key: str):
        if self._missing or Key not in self._objects:
            from botocore.exceptions import ClientError

            raise ClientError(
                {"Error": {"Code": "404"}, "ResponseMetadata": {"HTTPStatusCode": 404}},
                "HeadObject",
            )
        version_id, data = self._objects[Key]
        return {"VersionId": version_id, "ContentLength": len(data)}

    def get_object(self, Bucket: str, Key: str):
        if Key not in self._objects:
            from botocore.exceptions import ClientError

            raise ClientError(
                {"Error": {"Code": "NoSuchKey"}, "ResponseMetadata": {"HTTPStatusCode": 404}},
                "GetObject",
            )
        return {"Body": FakeBody(self._objects[Key][1], chunk_size=4)}


@pytest.fixture
def store(monkeypatch):
    s = MinIOStore.__new__(MinIOStore)
    s._bucket = "bkt"
    s._fail_after = -1
    return s


def test_head_returns_version_meta(store):
    store._client = FakeS3Client({"k": ("ver-123", b"abcd")})
    meta = store.head("k")
    assert meta == ObjectMeta(key="k", version_id="ver-123", size=4)


def test_head_missing_returns_none(store):
    store._client = FakeS3Client({}, missing=True)
    assert store.head("nope") is None


def test_stream_full_content_and_hash(store):
    data = b"abcdefghij"
    store._client = FakeS3Client({"k": ("v1", data)})
    chunks = list(store.stream("k"))
    assert b"".join(chunks) == data
    assert hashlib.sha256(b"".join(chunks)).hexdigest() == hashlib.sha256(data).hexdigest()


def test_stream_fail_injection_keeps_bytes_alread_produced(store):
    store._fail_after = 4
    data = b"abcdefghij"  # 10 字节，块大小 4
    store._client = FakeS3Client({"k": ("v1", data)})
    out = b""
    with pytest.raises(IOError, match="模拟读取中断"):
        for chunk in store.stream("k"):
            out += chunk
    assert out == b"abcd"  # 中断前已产出的字节保留


def test_stream_missing_key_raises(store):
    store._client = FakeS3Client({})
    with pytest.raises(Exception):
        list(store.stream("nope"))
