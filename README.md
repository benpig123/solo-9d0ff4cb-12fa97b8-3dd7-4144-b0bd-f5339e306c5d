# GPT 灾备数据盘副本服务

灾备值班员从**同一块本地只读 RAW 母盘**生成多份数据盘副本的 FastAPI 服务，
**同时支持把异地送来的 RAW 灾备盘按收件文件名验收入库**。
生成的每份副本使用独立的新磁盘 GUID 与分区 PARTUUID，挂载后可用 PARTUUID 区分各份副本；
**验收入库的来件则原样保留其原有磁盘 GUID 与全部 PARTUUID**（不轮换、不重建 GPT），
入库后仍按原来的 PARTUUID 挂载。服务按题目约束固定 **512 字节扇区、128 个分区项、每项 128 字节**，
对主备两份 GPT 表做裁决、重建与 CRC32 校验，并提供**按副本号分段读取**与**整盘下载**，
两种读取的重叠字节保证一致。

- 技术栈：Python 3.11 + FastAPI + Uvicorn + 纯标准库 GPT/CRC 实现（`app/gpt.py`）
- 启动方式：Docker Compose（推荐）或本地 `uvicorn`
- 自带 32 MiB 确定性演示样盘 `data/sample-master.raw`（3 个分区，含中文名与可读内容标记）
- 交互式文档：`http://localhost:8080/docs`（Swagger 资源已本地化，离线可开）
- 值班控制台：`http://localhost:8080/demo`（浏览器内完成生成、**来件验收入库**、GUID 核对、重叠比对）
- 验收入库三原则：**主备 GPT 都通过且一致才入库；磁盘 GUID/PARTUUID 撞库即报冲突标识与副本号并拒绝；
  验收与生成共用 `MAX_TOTAL_COPIES` 上限，并发不超限**。同名来件中途换件时，核验与入库使用同一被钉住的镜像。

---

## 1. Docker Compose 启动（交付标准方式）

```bash
cd /workspace
docker compose up --build
```

启动后：

| 入口 | 地址 | 说明 |
| --- | --- | --- |
| Swagger /docs | http://localhost:8080/docs | 可直接 Try it out 演示样盘 |
| 值班控制台 | http://localhost:8080/demo | 图形化核对 GUID 与重叠字节 |
| ReDoc | http://localhost:8080/redoc | 只读 API 文档 |
| 健康检查 | http://localhost:8080/healthz | 含母盘双表状态 |

Compose 将仓库内 `./data` 绑定到容器 `/app/data`：

- `./data/sample-master.raw` 即随服务提供的演示母盘（Docker 构建时也会在镜像内生成一份）；
- **异地来件投递到宿主机 `./data/inbox/<收件文件名>.raw`**（容器内 `/app/data/inbox`，由 `INBOX_DIR` 指定）；
  收件目录与副本库 `./data/copies` 在同一个绑定卷、同一文件系统上，来件只做整份投递或原子替换；
- 生成的副本落在宿主机 `./data/copies/copy-0001.raw`、`copy-0002.raw ...`，
  **验收入库的来件同样落到这里并按副本号连续编号**（记录中 `origin=intake`、`inbox_name=收件文件名`，
  字节与来件逐字节相同、GUID 原样保留）；元数据与 SHA256 记录在 `./data/copies/registry.json`，重启容器不丢；
- 验收过程中的私有暂存镜像在 `./data/copies/.staging/`，成功即原子改名为正式副本，失败/中断残留启动时清扫；
- 容器内置 healthcheck 访问 `/healthz`（响应含 `inbox_dir`、`inbox_file_count`、
  `inbox_and_store_same_filesystem`、`copy_count`、`max_total_copies`）。

### 处理值班员自己的母盘

把母盘放到宿主机（例如 `/srv/dr/master.raw`），在 `docker-compose.yml` 中增加只读挂载
并改环境变量：

```yaml
environment:
  MASTER_RAW_PATH: /masters/master.raw
volumes:
  - ./data:/app/data
  - /srv/dr/master.raw:/masters/master.raw:ro   # 母盘以只读方式挂入
```

服务代码始终以 `rb`（`O_RDONLY` 语义）打开母盘，任何生成流程都只写副本文件，绝不写母盘。

---

## 2. 本地直接运行（无 Docker 时）

```bash
python3 -m pip install -r requirements.txt
python3 scripts/make_sample_master.py          # 已随仓库提供 data/sample-master.raw，可跳过
bash run_local.sh                              # 监听 0.0.0.0:8000
# 或： python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

可用环境变量覆盖配置（见 `app/config.py`）：

| 变量 | 默认 | 含义 |
| --- | --- | --- |
| `MASTER_RAW_PATH` | `<仓库>/data/sample-master.raw` | 本地 RAW 母盘路径（生成流程的源） |
| `INBOX_DIR` | `<仓库>/data/inbox` | 异地来件收件目录；按收件文件名验收入库的入口，应与 `COPY_STORE_DIR` 同一文件系统 |
| `COPY_STORE_DIR` | `<仓库>/data/copies` | 副本与 registry 目录（生成与验收共用） |
| `MAX_RANGE_BYTES` | `67108864` | 单次分段读取最大字节数 |
| `MAX_BATCH` | `16` | 单次 POST 最多生成份数 |
| `MAX_TOTAL_COPIES` | `100` | 副本总数上限（**生成与验收入库共用**，并发也不超限） |
| `HOST` / `PORT` | `0.0.0.0` / `8000` | 监听地址 |

---

## 3. 主备 GPT 裁决规则（核心）

服务对母盘的主表（LBA1 头 + LBA2..33 数组）与备份表（尾部 32 扇区数组 + 末扇区头）
分别做：签名/版本/结构约束检查 → 头 CRC32（CRC 字段清零、覆盖 92 字节）→
分区项数组 CRC32（128×128 字节）→ 分区 LBA 边界检查。

| 母盘状态 | 裁决 | 生成行为 | HTTP |
| --- | --- | --- | --- |
| 主备都有效且逐字节一致 | `both-consistent`，以主表为源 | 正常生成 | 201 |
| 仅主表有效（备份坏） | `primary-only`，以主表重建 | 生成并重建备份表 | 201 |
| 仅备份表有效（主表坏） | `backup-only`，以备份重建主表 | 生成并重建主表 | 201 |
| 两份都坏 | `BOTH_TABLES_BAD` | **拒绝生成**，返回双方具体原因 | 409 |
| 两份都有效但内容不一致 | `TABLES_INCONSISTENT` | **拒绝生成**，定位首个差异字段/偏移 | 409 |

每份副本：

1. 整盘流式逐字节拷贝母盘（分区数据、间隙字节全部保留）；
2. 分配全新 `uuid4` 磁盘 GUID；每个已用分区分配全新 `uuid4` 唯一 GUID（PARTUUID）；
   分区**类型 GUID、起止 LBA、属性、UTF-16LE 名称、槽位**保持不变；
3. 重写保护 MBR（LBA0，`0xEE`）、主/备 GPT 头与两份分区项数组，CRC32 全部重算；
   主备数组逐字节相同、头字段除 MyLBA/AlternateLBA/头 CRC 外一致；
4. 落盘后立即重新解析副本自检（`/verify` 等价逻辑），不过则整批失败；
5. 记录 SHA256 与元数据到 `registry.json`。

GPT GUID 在磁盘上是混合端序（Data1/2/3 小端），本项目用 `uuid.UUID(bytes_le=...)`
正确转换；分段读出的 16 字节可按同一规则解码核对。

关键绝对偏移（512B 扇区）：

- 磁盘 GUID：主头内偏移 56 → 整盘 **568**（备份头在 `(N-1)*512+56`）；
- 分区 `k` 的 PARTUUID：`1024 + k*128 + 16`（如 slot0 = **1040**）；
- 分区 `k` 类型 GUID：`1024 + k*128`；
- 分区数据起始：`start_lba * 512`（元数据接口直接给出 `payload_offset`）。

---

## 4. API 一览

| 方法与路径 | 作用 |
| --- | --- |
| `GET /healthz` | 健康检查 + 母盘双表状态 + 收件目录/同文件系统 + 副本数与上限 |
| `GET /api/v1/master` | 母盘体检、主备摘要、裁决结论、分区与偏移 |
| `GET /api/v1/inbox` | 列出收件目录 `INBOX_DIR` 中的来件文件名/大小/时间与同文件系统标志 |
| `POST /api/v1/intake/{filename}` | **按收件文件名验收入库**（201）：钉住同一份镜像流式入库，保留原 GUID/PARTUUID |
| `POST /api/v1/intake` | 同上，JSON body `{"filename": "...", "note": "..."}` |
| `POST /api/v1/inbox/{filename}/accept` | 同上的别名路径，便于不同调用方约定 |
| `POST /api/v1/copies` |  Body `{"count": 2}` 生成一批副本（201 返回全部元数据，换新 GUID） |
| `GET /api/v1/copies` | 副本清单（含 `origin`：`generated`/`intake`/`recovered` 与 `inbox_name`） |
| `GET /api/v1/copies/{n}` | 副本 #n 完整元数据（GUID、SHA256、来源表、入库方式） |
| `GET /api/v1/copies/{n}/partitions` | 副本分区表（含各 GUID 字段字节偏移） |
| `GET /api/v1/copies/{n}/verify` | 重新解析副本，核验主备 CRC32 与一致性 |
| `GET /api/v1/copies/{n}/range?offset=0&length=512` | 分段读取原始字节（`application/octet-stream`），带 `Content-Range`、`X-SHA256` |
| `GET /api/v1/copies/{n}/download` | 整盘 RAW 下载（`attachment`，原生支持 `Range` → 206） |

错误响应统一为 `{"detail": {"code": "...", "message": "...", ...}}`。验收入库特有状态码：

| HTTP | `code` | 含义与附带信息 |
| --- | --- | --- |
| 400 | `INVALID_FILENAME` / `TOO_MANY_COPIES` / `INBOX_FILE_OPEN_FAILED` | 文件名含路径分隔符/穿越；共用总数上限已满；来件无法打开 |
| 404 | `INBOX_FILE_NOT_FOUND` | 收件目录中没有该文件名（或已被移走） |
| 409 | `INTAKE_TABLES_INVALID` | 主备 GPT 未全部通过校验（附 `primary`/`backup` 摘要与双方原因；**验收不做单表重建**） |
| 409 | `INTAKE_TABLES_INCONSISTENT` | 主备都合法但内容不一致（附首个差异定位 `problems`） |
| 409 | `GUID_CONFLICT` | 磁盘 GUID 或任一 PARTUUID 与库中副本重复；`conflicts[]` 逐项给出 `guid`、来件位置（类型/slot/名称）、`existing_copy_no` 与库中位置 |

### /docs 演示手顺（curl 版）

```bash
# 1) 看样盘裁决（应为 both-consistent，3 个分区）
curl -s http://localhost:8080/api/v1/master | python3 -m json.tool

# 2) 生成两份副本
curl -s -X POST http://localhost:8080/api/v1/copies \
  -H 'Content-Type: application/json' -d '{"count":2}' | python3 -m json.tool

# 3) 按副本号读磁盘 GUID（偏移 568，16 字节），按 GPT 混合端序解码应等于元数据 disk_guid
curl -s "http://localhost:8080/api/v1/copies/1/range?offset=568&length=16" | xxd

# 4) 读副本 1 的 slot0 PARTUUID（偏移 1040）
curl -s "http://localhost:8080/api/v1/copies/1/range?offset=1040&length=16" | xxd

# 5) 下载整盘并与分段读取做重叠比对
curl -s -o copy1.raw http://localhost:8080/api/v1/copies/1/download
curl -s "http://localhost:8080/api/v1/copies/1/range?offset=2048&length=2048" -o seg.bin
cmp -n 2048 <(dd if=copy1.raw bs=1 skip=2048 count=2048 2>/dev/null) seg.bin && echo OVERLAP-OK

# 6) 副本自检
curl -s http://localhost:8080/api/v1/copies/1/verify | python3 -m json.tool
```

也可以直接打开 http://localhost:8080/demo ，页面会把上述步骤做成按钮，
并在浏览器内自动解码 GUID、比对 `/range` 与 `/download` 同区间字节。

### 异地来件验收入库演示（/docs 样盘，题目新增主流程）

一键脚本（自动投递样盘 → 验收 → 核对原 PARTUUID → 下载比对 → 删来件读回 → blkid）：

```bash
docker compose up --build        # 另一个终端；或本地 bash run_local.sh 后用 BASE_URL=http://localhost:8000
bash scripts/demo_intake.sh http://localhost:8080
```

手工 curl 等价步骤（与 Swagger `/docs` 中 `POST /api/v1/intake/{filename}` 的 Try it out 相同）：

```bash
# 1) 把随仓样盘当作异地来件，整份投递到收件目录（先写临时文件再原子改名）
mkdir -p data/inbox
cp data/sample-master.raw data/inbox/offsite-dr-sample.raw.tmp
mv -f data/inbox/offsite-dr-sample.raw.tmp data/inbox/offsite-dr-sample.raw

# 2) 看收件目录（/healthz 也会报告 inbox_file_count 与 inbox_and_store_same_filesystem）
curl -s http://localhost:8080/api/v1/inbox | python3 -m json.tool

# 3) 按收件文件名验收入库 -> 201，副本号 1，origin=intake，GUID 全部是来件原值
curl -s -X POST http://localhost:8080/api/v1/intake/offsite-dr-sample.raw \
  | python3 -m json.tool

# 4) 按副本号读回原磁盘 GUID@568 与原 PARTUUID（slot0=1040 / slot1=1168 / slot2=1296）
curl -s "http://localhost:8080/api/v1/copies/1/range?offset=568&length=16" | xxd
curl -s "http://localhost:8080/api/v1/copies/1/range?offset=1040&length=16" | xxd

# 5) 撞库演练：同名（同 GUID）再验收一次 -> 409 GUID_CONFLICT，报出标识与副本号 #1
curl -s -X POST http://localhost:8080/api/v1/intake/offsite-dr-sample.raw | python3 -m json.tool

# 6) 删掉收件来件，入库副本仍可整盘下载且 SHA256 与样盘一致
rm data/inbox/offsite-dr-sample.raw
curl -s -o after.raw http://localhost:8080/api/v1/copies/1/download
sha256sum data/sample-master.raw after.raw
```

一次真实撞库响应（节选，完整 4 处冲突 = 1 个磁盘 GUID + 3 个 PARTUUID）：

```json
{
  "detail": {
    "code": "GUID_CONFLICT",
    "message": "来件磁盘 GUID 或 PARTUUID 与库中已有副本重复，拒绝入库：标识 EC1F5926-84D2-5E91-BBB0-42CB1098B776：来件磁盘 GUID 与库中副本 #1 的磁盘 GUID重复；……",
    "conflict_count": 4,
    "conflicts": [
      {
        "guid": "EC1F5926-84D2-5E91-BBB0-42CB1098B776",
        "incoming": {"identifier_type": "disk_guid", "slot": null, "partition_name": null},
        "existing_copy_no": 1,
        "existing": {"identifier_type": "disk_guid", "slot": null, "partition_name": null}
      }
    ]
  }
}
```

**同名换件为什么不会用错镜像**：验收开始时对 `data/inbox/<文件名>` 只 `os.open` 一次并
`fstat` 钉住该 inode，随后以 1 MiB 分块从**同一个 fd** 流式拷贝到副本库私有暂存
`data/copies/.staging/<accept-id>-copy-NNNN.raw` 并计算 SHA256；主备 GPT 校验与 GUID 查重
都针对这份暂存字节（即随后原子改名成 `copy-NNNN.raw` 的同一份镜像）。即使收件路径上的同名文件
在中途被 `rename` 原子替换或删除，已打开的 fd 仍读旧 inode，核验与入库永远是同一份完整镜像，
不会出现半新半旧拼接。`scripts/run_intake_check.sh` 的场景 2 用两块 64 MiB 不同 GUID 镜像
以每秒上万次原子替换轰击约 0.6 s 的验收请求（实测一轮 10845 次替换），实测入库字节恰好等于其中一份完整镜像（39 项检查全过）。

**失败/中断不可查**：校验不通过、GUID 冲突、超上限都在写正式副本前拒绝并清理暂存；
提交顺序是“先原子写 `registry.json`（含新记录）→ 再 `os.replace` 暂存为 `copy-NNNN.raw`”，
崩溃窗口内未提交的镜像只留在 `.staging/`（文件名不匹配 `copy-*.raw`，不会被扫描恢复），
服务启动时清扫 `.staging/`；注册表中“文件缺失”的悬空记录加载时即过滤。因此未入库镜像重启前后
都不能经 API 查到。

### 故障母盘演练

```bash
python3 scripts/make_fixtures.py --outdir /tmp/gpt-fixtures
# 生成：sample-master.raw / bad-primary-header.raw / bad-primary-entries.raw
#       both-bad.raw / inconsistent.raw / manifest.json
MASTER_RAW_PATH=/tmp/gpt-fixtures/bad-primary-header.raw \
COPY_STORE_DIR=/tmp/gpt-fixtures/store-bad \
  python3 -m uvicorn app.main:app --port 8000
# 随后 POST /api/v1/copies 仍可成功（以备份表重建）；
# 换成 both-bad.raw 或 inconsistent.raw 时 POST 返回 409 与原因。
```

---

## 5. 目录结构

```
/workspace
├── app/
│   ├── gpt.py            # GPT 常量/CRC32/GUID 端序/解析校验/裁决/MBR+头+数组构建/定点写入
│   ├── sample.py         # 确定性 32MiB 演示样盘生成（3 分区 + 内容标记）
│   ├── copies.py         # 新 GUID 方案、流式整盘拷贝、GPT 重建、副本自检/SHA256
│   ├── intake.py         # 验收入库：收件名安全校验、钉住 inode 流式暂存、双表验收、GUID 查重
│   ├── store.py          # 副本落盘 + registry.json + .staging 清扫 + 生成/验收共用锁与上限
│   ├── config.py          # 环境变量配置（MASTER/INBOX/STORE/上限等）
│   ├── main.py           # FastAPI 路由（含 /api/v1/inbox 与 /api/v1/intake/*）、本地 /docs、/demo
│   └── static/
│       ├── demo.html     # 值班控制台（无依赖原生 JS，含③验收入库面板）
│       └── swagger/      # 本地化 Swagger UI 资源（离线 /docs）
├── scripts/
│   ├── make_sample_master.py  # 生成样盘 CLI（Docker 构建也调用）
│   ├── make_fixtures.py       # 构造坏主表/双坏/不一致夹具
│   ├── run_live_check.sh      # 一键起 4 个真实 uvicorn 并跑生成流程 91 项 HTTP 实测
│   ├── run_intake_check.sh    # 一键起 3 个真实 uvicorn 跑验收/同名换件/并发撞号/共用上限 39 项实测 + blkid
│   └── demo_intake.sh         # 对已启动的 Compose/本地服务跑样盘验收入库演示全流程
├── tests/
│   ├── test_gpt_core.py  # 核心/裁决/重建单测（15 项）
│   ├── test_api.py       # 生成流程 TestClient API 测试（11 项）
│   ├── test_intake.py    # 验收入库专项测试（14 项：保留原 GUID/撞库/双表/共用上限/混合并发/重启）
│   ├── e2e_http.py       # 对运行中服务的生成流程 91 项真实 HTTP 检查
│   └── intake_live.py   # 验收四场景真实 HTTP 驱动（39 项断言 + 换件风暴）
├── data/
│   └── sample-master.raw      # 随服务交付的演示母盘（32 MiB，sha256 1689ea21…204）
│       # data/inbox/ 收件目录、data/copies/ 副本库为运行时目录（.gitignore 忽略，启动自动创建）
├── docs/
│   ├── pytest-output.txt                  # 基线 26 项测试通过的原始记录
│   ├── pytest-intake-output.txt           # 全量 40 项测试通过的原始记录（26 基线 + 14 验收）
│   ├── live-check-output.txt              # 基线 91 项真实 HTTP 实测原始记录
│   ├── live-check-regression-after-intake.txt  # 加入验收功能（含生成暂存化重构）后基线 91 项回归记录（仍 91/91）
│   ├── intake-live-output.txt             # 验收四场景 39 项真实 HTTP 实测 + blkid 原始记录
│   ├── DELIVERY_REPORT.md                 # 基线实现说明 / 实测结果 / 余项
│   └── INTAKE_DELIVERY_REPORT.md          # 本次验收入库功能：实现内容 / 实测结果 / 余项
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── run_local.sh
├── .dockerignore / .gitignore
```

---

## 6. 测试与自检

```bash
# 单元 + API 测试（测试依赖见 requirements-dev.txt：pytest、httpx）
python3 -m pip install -r requirements-dev.txt
python3 -m pytest tests/ -q                 # 期望 40 passed（26 基线 + 14 验收专项）

# 基线生成流程真实 uvicorn 多实例端到端（自动生成夹具、起停 4 个服务、91 项断言）
bash scripts/run_live_check.sh

# 验收入库四场景真实 HTTP 实测（起 3 个服务：样盘验收+同名换件风暴；并发撞号；共用上限）
bash scripts/run_intake_check.sh            # 期望 39/39 PASS，退出码 0，附 blkid 核对

# 对 Docker Compose 启动的服务做 /docs 样盘演示
docker compose up --build                   # http://localhost:8080/docs
bash scripts/demo_intake.sh http://localhost:8080
```

基线交付的实测结果见 [`docs/DELIVERY_REPORT.md`](docs/DELIVERY_REPORT.md)；
本次验收入库功能的实现内容、实测结果与余项见
[`docs/INTAKE_DELIVERY_REPORT.md`](docs/INTAKE_DELIVERY_REPORT.md)，
原始记录为 [`docs/pytest-intake-output.txt`](docs/pytest-intake-output.txt)、
[`docs/intake-live-output.txt`](docs/intake-live-output.txt) 与
[`docs/live-check-regression-after-intake.txt`](docs/live-check-regression-after-intake.txt)。
