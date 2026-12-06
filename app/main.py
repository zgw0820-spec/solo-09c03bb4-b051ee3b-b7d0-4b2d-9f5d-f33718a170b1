"""FastAPI 应用：异地机房巡检包接收前核验服务。"""
from __future__ import annotations

from fastapi import Depends, FastAPI, HTTPException

from app.config import settings
from app.models import VerifyRequest, VerifyResponse
from app.storage import MinIOStore, ObjectStore
from app.verification import VerificationCache, VerificationService

app = FastAPI(
    title="巡检包接收核验服务",
    description=(
        "异地机房接手巡检包下载前，核实备站是否收齐：核对版本化桶中各对象键的当前版本、"
        "长度与 SHA-256，并在读取额度内实读核验；全批吻合后下发含版本 ID 的下载清单。"
    ),
    version="1.0.0",
)

_cache = VerificationCache(settings.cache_path)
_store: ObjectStore = MinIOStore()


def get_store() -> ObjectStore:
    return _store


def get_service(store: ObjectStore = Depends(get_store)) -> VerificationService:
    return VerificationService(store=store, cache=_cache, bucket=settings.minio_bucket)


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "bucket": settings.minio_bucket, "endpoint": settings.minio_endpoint}


@app.post("/api/v1/manifests/verify", response_model=VerifyResponse)
def verify_manifest(
    req: VerifyRequest,
    service: VerificationService = Depends(get_service),
) -> VerifyResponse:
    try:
        return service.verify(items=list(req.manifest), quota=req.read_quota)
    except Exception as exc:  # 存储不可达等基础设施错误 -> 502
        raise HTTPException(status_code=502, detail=f"核验服务执行失败：{exc}") from exc
