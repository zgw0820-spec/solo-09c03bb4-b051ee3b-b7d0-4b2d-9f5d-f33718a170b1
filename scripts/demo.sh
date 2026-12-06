#!/usr/bin/env bash
# 端到端演示脚本：启动 Docker Compose 栈并依次试跑各核验场景。
# 依赖：docker / docker compose、curl、python3（仅用于 JSON 美化，可选 jq）。
set -euo pipefail

cd "$(dirname "$0")/.."
COMPOSE="docker compose"
API="http://127.0.0.1:8000"
EXEC="$COMPOSE exec -T verifier python"

pretty() {
  if command -v jq >/dev/null 2>&1; then jq .; else python3 -m json.tool; fi
}

post() {
  local label="$1"; shift
  echo
  echo "==================== $label ===================="
  curl -sS -X POST "$API/api/v1/manifests/verify" \
    -H "Content-Type: application/json" "$@" | pretty
}

echo "== 1/9 构建并启动 MinIO（版本化桶）与核验服务 =="
$COMPOSE up -d --build
$COMPOSE run --rm seed

echo "== 2/9 健康检查 =="
curl -sS "$API/health" | pretty

echo "== 3/9 首次核验：全批吻合，应返回含版本 ID 的下载清单 =="
$EXEC scripts/make_request.py --quota 10485760 > /tmp/req-ok.json
post "首次核验（VERIFIED + download_list）" --data @/tmp/req-ok.json

echo "== 4/9 同清单二次核验：命中缓存，实读量应为 0 =="
post "缓存复用（CACHE_HIT，total_bytes_read=0）" --data @/tmp/req-ok.json

echo "== 5/9 摘要被篡改：应报 DIGEST_MISMATCH 且不给下载清单 =="
$EXEC scripts/make_request.py --quota 10485760 \
  --tamper-digest inspection/checksums.txt > /tmp/req-bad-digest.json
post "摘要不符（DIGEST_MISMATCH）" --data @/tmp/req-bad-digest.json

echo "== 6/9 长度不符：应报 LENGTH_MISMATCH，HEAD 不耗额度 =="
$EXEC scripts/make_request.py --quota 10485760 \
  --wrong-size inspection/checksums.txt > /tmp/req-bad-size.json
post "长度不符（LENGTH_MISMATCH）" --data @/tmp/req-bad-size.json

echo "== 7/9 清单含不存在的键：应报 MISSING =="
$EXEC scripts/make_request.py --quota 10485760 \
  --missing-key inspection/not-received.tar > /tmp/req-missing.json
post "缺件（MISSING）" --data @/tmp/req-missing.json

echo "== 8/9 额度不足：先读到耗尽，已读字节计入实读量 =="
$EXEC scripts/make_request.py --quota 16 > /tmp/req-quota.json
post "读取额度不足（QUOTA_EXCEEDED，bytes_read 如实计入）" --data @/tmp/req-quota.json

echo "== 9/9 换版：重新发布对象后旧缓存失效，零额度时标待复查 =="
$COMPOSE exec -T verifier python scripts/republish_minio.py inspection/release-note.txt
$EXEC scripts/make_request.py --quota 0 > /tmp/req-pending.json
post "换版待复查（PENDING_RECHECK，download_list 为空）" --data @/tmp/req-pending.json
echo "-- 补足额度复查：应恢复 VERIFIED 并更新缓存 --"
$EXEC scripts/make_request.py --quota 10485760 > /tmp/req-recheck.json
post "换版后复查通过（VERIFIED）" --data @/tmp/req-recheck.json

echo
echo "演示完成。清理：docker compose down -v"
