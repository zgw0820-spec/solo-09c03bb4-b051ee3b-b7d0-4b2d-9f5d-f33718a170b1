"""一次性初始化：向版本化桶写入演示巡检包对象（幂等，已存在则跳过）。

容器内通过 docker compose run seed 执行；重复执行不会产生新版本。
需要制造换版场景时运行 scripts/republish_minio.py。
"""
from __future__ import annotations

import hashlib
import os
import time

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

ENDPOINT = os.environ.get("MINIO_ENDPOINT", "minio:9000")
ACCESS_KEY = os.environ.get("MINIO_ACCESS_KEY", "minioadmin")
SECRET_KEY = os.environ.get("MINIO_SECRET_KEY", "minioadmin")
BUCKET = os.environ.get("MINIO_BUCKET", "inspection-packages")

# 确定性演示内容，便于核对摘要
DEMO_OBJECTS = {
    "inspection/daily-2026-12-06.tar.gz": (
        b"PK\x03\x04 demo inspection package payload\n" * 200
    ),
    "inspection/checksums.txt": (
        b"sha256 checksums of the daily inspection package\n" * 50
    ),
    "inspection/release-note.txt": (
        "异地机房巡检包 2026-12-06 首次发布\n".encode("utf-8") * 30
    ),
}


def main() -> None:
    client = boto3.client(
        "s3",
        endpoint_url=f"http://{ENDPOINT}",
        aws_access_key_id=ACCESS_KEY,
        aws_secret_access_key=SECRET_KEY,
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
        region_name="us-east-1",
    )

    # 等待桶可用（bucket-init 完成后通常立即可用，这里再做兜底）
    for attempt in range(30):
        try:
            client.head_bucket(Bucket=BUCKET)
            break
        except ClientError:
            time.sleep(1)
    else:
        raise SystemExit(f"桶 {BUCKET} 在等待超时后仍不可用")

    for key, data in DEMO_OBJECTS.items():
        try:
            client.head_object(Bucket=BUCKET, Key=key)
            print(f"[skip] {key} 已存在，保持当前版本不变（幂等初始化）")
            continue
        except ClientError:
            pass
        resp = client.put_object(Bucket=BUCKET, Key=key, Body=data)
        digest = hashlib.sha256(data).hexdigest()
        print(
            f"[put ] {key} size={len(data)} sha256={digest} "
            f"version_id={resp.get('VersionId')}"
        )


if __name__ == "__main__":
    main()
