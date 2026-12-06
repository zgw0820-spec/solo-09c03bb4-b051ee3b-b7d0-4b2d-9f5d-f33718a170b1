"""构造 /api/v1/manifests/verify 请求载荷（演示用）。

发布清单本应由发布方下发；这里直接从 MinIO 读取真实元数据与摘要，
并提供开关模拟缺件、摘要不符、长度不符、低额度等场景。

在 verifier 容器内运行：
  python scripts/make_request.py --quota 1048576
  python scripts/make_request.py --tamper-digest inspection/checksums.txt
  python scripts/make_request.py --drop inspection/release-note.txt
  python scripts/make_request.py --wrong-size inspection/checksums.txt
  python scripts/make_request.py --quota 16
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os

import boto3
from botocore.config import Config

DEFAULT_KEYS = [
    "inspection/daily-2026-12-06.tar.gz",
    "inspection/checksums.txt",
    "inspection/release-note.txt",
]


def client() -> boto3.client:
    return boto3.client(
        "s3",
        endpoint_url=f"http://{os.environ.get('MINIO_ENDPOINT', 'minio:9000')}",
        aws_access_key_id=os.environ.get("MINIO_ACCESS_KEY", "minioadmin"),
        aws_secret_access_key=os.environ.get("MINIO_SECRET_KEY", "minioadmin"),
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
        region_name="us-east-1",
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--quota", type=int, default=10 * 1024 * 1024)
    parser.add_argument("--keys", nargs="*", default=DEFAULT_KEYS)
    parser.add_argument("--drop", help="从清单中剔除该键，模拟备站缺件对照（实际桶内仍有）")
    parser.add_argument("--missing-key", help="追加一个桶中不存在的键")
    parser.add_argument("--tamper-digest", help="把该键的摘要改错一位")
    parser.add_argument("--wrong-size", help="把该键的长度改错")
    args = parser.parse_args()

    s3 = client()
    bucket = os.environ.get("MINIO_BUCKET", "inspection-packages")
    manifest = []
    for key in args.keys:
        if key == args.drop:
            continue
        head = s3.head_object(Bucket=bucket, Key=key)
        digest = hashlib.sha256()
        resp = s3.get_object(Bucket=bucket, Key=key)
        while True:
            chunk = resp["Body"].read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
        resp["Body"].close()
        sha = digest.hexdigest()
        size = head["ContentLength"]
        if key == args.tamper_digest:
            sha = ("0" if sha[0] != "0" else "1") + sha[1:]
        if key == args.wrong_size:
            size += 999
        manifest.append({"key": key, "size": size, "sha256": sha})

    if args.missing_key:
        manifest.append(
            {"key": args.missing_key, "size": 10, "sha256": "0" * 64}
        )

    print(json.dumps({"read_quota": args.quota, "manifest": manifest}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
