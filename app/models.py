"""API 请求 / 响应模型。"""
from __future__ import annotations

from enum import Enum
from typing import List, Optional

import re

from pydantic import BaseModel, Field, field_validator

_HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")


class ManifestItem(BaseModel):
    key: str = Field(..., min_length=1, description="对象键")
    size: int = Field(..., ge=0, description="发布方声明的对象长度（字节）")
    sha256: str = Field(..., min_length=1, description="发布方声明的 SHA-256（十六进制）")

    @field_validator("sha256")
    @classmethod
    def _check_sha256(cls, value: str) -> str:
        if not _HEX64.fullmatch(value):
            raise ValueError("sha256 必须是 64 位十六进制字符串")
        return value.lower()


class VerifyRequest(BaseModel):
    manifest: List[ManifestItem] = Field(..., min_length=1)
    read_quota: int = Field(..., ge=0, description="本次读取额度（字节），实读总量不得超过")


class ItemStatus(str, Enum):
    VERIFIED = "VERIFIED"                # 全量读取且长度、摘要一致
    CACHE_HIT = "CACHE_HIT"              # 复用同一对象版本已核验摘要，未消耗额度
    MISSING = "MISSING"                  # 对象不存在
    LENGTH_MISMATCH = "LENGTH_MISMATCH"  # 当前长度与清单不符
    DIGEST_MISMATCH = "DIGEST_MISMATCH"  # 实算 SHA-256 与清单不符
    QUOTA_EXCEEDED = "QUOTA_EXCEEDED"    # 剩余额度不足以完成核验
    READ_ERROR = "READ_ERROR"            # 读取过程中失败（已读字节计入实读量）
    PENDING_RECHECK = "PENDING_RECHECK"  # 对象已换版，本次未能完成复查


class ItemResult(BaseModel):
    key: str
    status: ItemStatus
    expected_size: int
    actual_size: Optional[int] = None
    expected_sha256: str
    actual_sha256: Optional[str] = None
    version_id: Optional[str] = None
    bytes_read: int = 0
    reason: Optional[str] = None


class DownloadEntry(BaseModel):
    key: str
    version_id: str
    size: int
    sha256: str


class VerifyResponse(BaseModel):
    all_matched: bool
    read_quota: int
    total_bytes_read: int
    quota_remaining: int
    results: List[ItemResult]
    download_list: Optional[List[DownloadEntry]] = None
