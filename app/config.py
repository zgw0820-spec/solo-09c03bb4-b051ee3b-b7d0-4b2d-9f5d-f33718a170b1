"""运行期配置，全部来自环境变量，12-factor 风格。"""
from __future__ import annotations

import os
from dataclasses import dataclass


def _env(key: str, default: str) -> str:
    value = os.environ.get(key)
    return value if value not in (None, "") else default


def _int(key: str, default: int) -> int:
    raw = os.environ.get(key)
    if raw in (None, ""):
        return default
    try:
        return int(raw)
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    minio_endpoint: str = _env("MINIO_ENDPOINT", "minio:9000")
    minio_access_key: str = _env("MINIO_ACCESS_KEY", "minioadmin")
    minio_secret_key: str = _env("MINIO_SECRET_KEY", "minioadmin")
    minio_bucket: str = _env("MINIO_BUCKET", "inspection-packages")
    minio_secure: bool = _env("MINIO_SECURE", "false").lower() == "true"
    # 每次 range GET 的块大小
    chunk_size: int = _int("CHUNK_SIZE", 1024 * 1024)
    # 已核验摘要缓存文件（挂载卷持久化，容器重建后仍可复用）
    cache_path: str = _env("CACHE_PATH", "/data/verification-cache.json")
    # 读取失败注入：object key 读到第 N 字节时流中断（仅测试/演示用）
    fail_after_bytes: int = _int("FAIL_AFTER_BYTES", -1)


settings = Settings()
