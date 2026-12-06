# 异地机房巡检包接收核验服务

异地机房接手巡检包下载**之前**，先核实备站是否已收齐、收对。服务通过 FastAPI
接入本地 MinIO 的**版本化桶**，接收发布方下发的清单（对象键、长度、SHA-256）与
本次读取额度，逐键核验后回包；只有全批吻合才下发**含版本 ID 的下载清单**，供下游
按已核对的固定版本取包。

## 1. 核验规则（与需求逐条对应）

1. **出清单前先核对当前版本**：对每个键先 `HEAD` 取当前 `VersionId` 与长度。
   对象已换版时，旧版本缓存不再适用，按新版本重新走核验流程；额度为 0 无法复查时
   标记 `PENDING_RECHECK`（待复查）。
2. **读取额度硬约束**：本次请求携带 `read_quota`（字节）。逐键顺序处理、共享额度，
   实读总量绝不超额；额度只在 GET 对象内容时消耗，HEAD 元数据不计。
3. **失败前已读字节照算**：流式分块读取，每完整交付一个数据块才扣额度并计入
   `bytes_read`；读取中断或额度耗尽时，此前已交付的块全部计入 `total_bytes_read`，
   对应键标记 `READ_ERROR` / `QUOTA_EXCEEDED` 并写明已读字节数与原因。
4. **同版本摘要复用**：核验通过的 `(桶, 键, 版本 ID, 长度, SHA-256)` 落盘缓存
   （挂载卷，容器重启不丢）。再次核验同一对象版本时直接 `CACHE_HIT`，**零读取、
   不耗额度**；版本 ID 变化即缓存失效。
5. **逐键结果与回包**：每个键给出状态、期望/实际长度、期望/实际摘要、版本 ID、
   实读字节数和原因；汇总实读总量与剩余额度。
6. **全批吻合才给下载清单**：仅当所有键为 `VERIFIED` 或 `CACHE_HIT` 时，
   `download_list` 才非空，每项带 `version_id / size / sha256`；任一键不符、缺件、
   待复查或读取失败，`all_matched=false` 且 `download_list=null`。

### 逐键状态码

| 状态 | 含义 |
| --- | --- |
| `VERIFIED` | 全量实读，长度与 SHA-256 均一致 |
| `CACHE_HIT` | 同一对象版本此前已核验，复用缓存摘要，本次零读取 |
| `MISSING` | 桶中无此键，备站缺件 |
| `LENGTH_MISMATCH` | 当前版本长度与清单不符（HEAD 阶段判定，不耗额度） |
| `DIGEST_MISMATCH` | 实算（或已核验缓存中的）SHA-256 与清单不符 |
| `QUOTA_EXCEEDED` | 剩余额度不足以完成核验，已读字节照实计入 |
| `READ_ERROR` | 读取过程中失败，失败前已读字节照实计入 |
| `PENDING_RECHECK` | 换版/首次核验对象无缓存且本次无额度，标记待复查 |

## 2. 目录结构

```
app/
  config.py        # 环境变量配置
  models.py        # 请求/响应 Pydantic 模型与状态枚举
  storage.py       # ObjectStore 抽象：MinIOStore（boto3）+ InMemoryStore（测试）
  verification.py  # 核验服务：版本核对、额度跟踪、摘要缓存、换版处理
  main.py          # FastAPI 入口（/health、/api/v1/manifests/verify）
scripts/
  seed_minio.py      # 一次性写入演示对象（幂等）
  republish_minio.py # 重新发布对象制造新版本
  make_request.py    # 按 MinIO 真实内容构造核验请求（含篡改/缺件/低额度开关）
  offline_demo.py    # 无需 Docker 的离线全场景演示
  demo.sh            # Docker Compose 端到端试跑脚本
tests/               # 25 个 pytest 用例（服务/API/MinIO 适配器）
docker-compose.yml   # minio + bucket 初始化 + verifier + seed
Dockerfile
```

## 3. Docker Compose 启动

```bash
docker compose up -d --build          # 启动 MinIO（版本化桶）与核验服务
docker compose run --rm seed          # 写入演示巡检包对象（幂等，可重复执行）
curl -s http://127.0.0.1:8000/health  # 健康检查
```

- MinIO S3 API：`127.0.0.1:9000`；管理控制台：`127.0.0.1:9001`（minioadmin/minioadmin）
- `bucket-init` 服务自动建桶 `inspection-packages` 并开启版本控制（`mc version enable`）
- 核验缓存通过命名卷 `verifier-cache` 持久化到 `/data/verification-cache.json`
- 清理：`docker compose down -v`

### 一键试跑全部场景

```bash
./scripts/demo.sh
```

脚本依次演示：全批吻合出下载清单 → 二次核验缓存命中（零实读）→ 摘要不符 →
长度不符 → 缺件 → 额度不足（已读字节计入）→ 换版待复查 → 补足额度复查通过。

## 4. API 请求示例

### 请求

`POST /api/v1/manifests/verify`

```json
{
  "read_quota": 10485760,
  "manifest": [
    {
      "key": "inspection/daily-2026-12-06.tar.gz",
      "size": 240,
      "sha256": "8bb32989271b3590b75e4b0a0e3843c296ad563d522a6982920fa6b363821f5a"
    },
    {
      "key": "inspection/checksums.txt",
      "size": 120,
      "sha256": "ce08bda2202730c0a752b1c166826825b17e2efce02b91e41c118c1ecb37a42d"
    }
  ]
}
```

可用容器内脚本直接生成与桶内真实内容匹配的请求体：

```bash
docker compose exec verifier python scripts/make_request.py --quota 10485760 > /tmp/req.json
curl -s -X POST http://127.0.0.1:8000/api/v1/manifests/verify \
  -H 'Content-Type: application/json' --data @/tmp/req.json | python3 -m json.tool
```

异常场景开关：`--tamper-digest <key>`（摘要不符）、`--wrong-size <key>`（长度不符）、
`--missing-key <key>`（缺件）、`--drop <key>`（剔除清单条目）、`--quota N`（低额度）。

### 成功回包（全批吻合，含版本 ID 下载清单）

```json
{
  "all_matched": true,
  "read_quota": 10485760,
  "total_bytes_read": 360,
  "quota_remaining": 10485210,
  "results": [
    {
      "key": "inspection/daily-2026-12-06.tar.gz",
      "status": "VERIFIED",
      "expected_size": 240,
      "actual_size": 240,
      "expected_sha256": "8bb3…1f5a",
      "actual_sha256": "8bb3…1f5a",
      "version_id": "f7c9…",
      "bytes_read": 240,
      "reason": "全量读取核验通过"
    }
  ],
  "download_list": [
    {
      "key": "inspection/daily-2026-12-06.tar.gz",
      "version_id": "f7c9…",
      "size": 240,
      "sha256": "8bb3…1f5a"
    }
  ]
}
```

### 失败回包示例（额度不足，已读字节计入，不给下载清单）

```json
{
  "all_matched": false,
  "read_quota": 8,
  "total_bytes_read": 8,
  "quota_remaining": 0,
  "results": [
    {
      "key": "inspection/daily-2026-12-06.tar.gz",
      "status": "QUOTA_EXCEEDED",
      "expected_size": 240,
      "actual_size": 240,
      "version_id": "v1",
      "bytes_read": 8,
      "reason": "读取到第 8 字节时额度用尽，已读字节计入本次实读量：读取额度不足：剩余 0 字节，本次需要 4 字节"
    }
  ],
  "download_list": null
}
```

换版待复查：状态为 `PENDING_RECHECK`，回包带新版本 `version_id` 与"需 N 字节方可复查"。
读取中断：状态为 `READ_ERROR`，`bytes_read` 为中断前已完整交付的字节数。

## 5. 本地自测（无需 Docker）

```bash
pip install -r requirements-dev.txt
pytest -q                      # 25 个用例
python3 scripts/offline_demo.py  # 8 个场景的完整回包演示
```

## 6. 配置项（环境变量）

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `MINIO_ENDPOINT` | `minio:9000` | MinIO S3 API 地址 |
| `MINIO_ACCESS_KEY` / `MINIO_SECRET_KEY` | `minioadmin` | 凭证 |
| `MINIO_BUCKET` | `inspection-packages` | 版本化桶名 |
| `MINIO_SECURE` | `false` | 是否 HTTPS |
| `CHUNK_SIZE` | `1048576` | 流式读取块大小（字节） |
| `CACHE_PATH` | `/data/verification-cache.json` | 已核验摘要缓存文件 |
| `FAIL_AFTER_BYTES` | `-1` | 故障注入：读到 N 字节后中断（仅演示/测试，-1 关闭） |

## 7. 设计说明与边界

- **为什么缓存按版本 ID 索引**：MinIO 版本化桶中同键可有多版本，下游必须按核验时
  锁定的版本取包。缓存命中条件严格要求版本 ID 一致，换版后自动失效，杜绝"拿旧版本
  摘要顶替新版本"。
- **额度语义**：数据块是流式交付的最小单位，块完整交付才构成"已读到"。因此
  `CHUNK_SIZE` 决定额度记账粒度；生产可调大（默认 1 MiB）以降低请求次数。
- **并发**：缓存读写带线程锁并以原子替换落盘；uvicorn 多 worker 部署时建议挂载
  共享卷，或把缓存替换为外部 KV（当前实现为单实例文件缓存）。
- **安全**：服务仅做读取与 HEAD，不向桶写入业务对象；凭证经环境变量注入，端口仅绑定
  `127.0.0.1`。
