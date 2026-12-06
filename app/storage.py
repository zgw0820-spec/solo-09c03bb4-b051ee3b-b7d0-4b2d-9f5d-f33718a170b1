"""对象存储抽象：MinIO/S3 实现与测试用内存实现。"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Dict, Iterator, Optional, Protocol

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from app.config import settings


@dataclass(frozen=True)
class ObjectMeta:
    key: str
    version_id: str
    size: int


class ObjectStore(Protocol):
    def head(self, key: str) -> Optional[ObjectMeta]: ...

    def stream(self, key: str) -> Iterator[bytes]:
        """顺序产出对象字节；实现需保证中途抛异常时，已产出的字节仍被计入。"""
        ...


class MinIOStore:
    """基于 boto3 的 MinIO（S3 兼容、版本化桶）实现。"""

    def __init__(self) -> None:
        self._client = boto3.client(
            "s3",
            endpoint_url=f"https://{settings.minio_endpoint}"
            if settings.minio_secure
            else f"http://{settings.minio_endpoint}",
            aws_access_key_id=settings.minio_access_key,
            aws_secret_access_key=settings.minio_secret_key,
            config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
            region_name="us-east-1",
        )
        self._bucket = settings.minio_bucket
        self._fail_after = settings.fail_after_bytes

    def head(self, key: str) -> Optional[ObjectMeta]:
        try:
            resp = self._client.head_object(Bucket=self._bucket, Key=key)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if code in ("404", "NoSuchKey", "NotFound") or status == 404:
                return None
            raise
        version_id = resp.get("VersionId") or "null"
        return ObjectMeta(key=key, version_id=str(version_id), size=int(resp["ContentLength"]))

    def stream(self, key: str) -> Iterator[bytes]:
        resp = self._client.get_object(Bucket=self._bucket, Key=key)
        body = resp["Body"]
        produced = 0
        try:
            while True:
                # 演示/测试用故障注入：已产出达到阈值后，下一次读取中断，已产出字节保留
                if 0 <= self._fail_after <= produced and produced > 0:
                    raise IOError(f"模拟读取中断：对象 {key} 已读 {produced} 字节后连接失败")
                chunk = body.read(settings.chunk_size)
                if not chunk:
                    break
                produced += len(chunk)
                yield chunk
        finally:
            body.close()


class InMemoryStore:
    """测试用内存对象存储，支持多版本与读取故障注入。"""

    def __init__(self, fail_after_bytes: int = -1, chunk_size: int | None = None) -> None:
        # key -> [{"version_id", "data", "size"}]，末尾为当前版本
        self._objects: Dict[str, list] = {}
        self._fail_after = fail_after_bytes
        self._chunk_size = chunk_size if chunk_size is not None else settings.chunk_size

    def put(self, key: str, data: bytes, version_id: Optional[str] = None) -> ObjectMeta:
        versions = self._objects.setdefault(key, [])
        if version_id is None:
            version_id = f"v{len(versions) + 1}"
        versions.append({"version_id": version_id, "data": data, "size": len(data)})
        return ObjectMeta(key=key, version_id=version_id, size=len(data))

    def head(self, key: str) -> Optional[ObjectMeta]:
        versions = self._objects.get(key)
        if not versions:
            return None
        cur = versions[-1]
        return ObjectMeta(key=key, version_id=cur["version_id"], size=cur["size"])

    def stream(self, key: str) -> Iterator[bytes]:
        versions = self._objects.get(key)
        if not versions:
            raise FileNotFoundError(key)
        data: bytes = versions[-1]["data"]
        produced = 0
        step = self._chunk_size
        for start in range(0, len(data), step):
            # 已产出达到阈值后，下一次读取中断；最后一块产出后不再注入
            if 0 <= self._fail_after <= produced and produced < len(data):
                raise IOError(f"模拟读取中断：对象 {key} 已读 {produced} 字节后连接失败")
            chunk = data[start : start + step]
            produced += len(chunk)
            yield chunk

    @staticmethod
    def sha256(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()
