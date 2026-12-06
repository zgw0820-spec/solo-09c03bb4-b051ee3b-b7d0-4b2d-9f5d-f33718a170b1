"""重新发布指定对象，制造新版本，用于演示“换版 -> 待复查 -> 复查通过”流程。"""
from __future__ import annotations

import hashlib
import os
import sys
import time

import boto3
from botocore.config import Config

ENDPOINT = os.environ.get("MINIO_ENDPOINT", "minio:9000")
ACCESS_KEY = os.environ.get("MINIO_ACCESS_KEY", "minioadmin")
SECRET_KEY = os.environ.get("MINIO_SECRET_KEY", "minioadmin")
BUCKET = os.environ.get("MINIO_BUCKET", "inspection-packages")


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("用法: python republish_minio.py <object-key>")
    key = sys.argv[1]

    client = boto3.client(
        "s3",
        endpoint_url=f"http://{ENDPOINT}",
        aws_access_key_id=ACCESS_KEY,
        aws_secret_access_key=SECRET_KEY,
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
        region_name="us-east-1",
    )
    old = client.head_object(Bucket=BUCKET, Key=key)
    new_body = (
        f"republished at {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n"
    ).encode("utf-8") * 200
    resp = client.put_object(Bucket=BUCKET, Key=key, Body=new_body)
    print(f"[republish] {key}")
    print(f"  旧版本 version_id={old.get('VersionId')} size={old['ContentLength']}")
    print(
        f"  新版本 version_id={resp.get('VersionId')} size={len(new_body)} "
        f"sha256={hashlib.sha256(new_body).hexdigest()}"
    )


if __name__ == "__main__":
    main()
