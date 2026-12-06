# 交付报告：GPT 灾备数据盘副本服务

- 交付日期：2026-12-06
- 工作目录：`/workspace`（git 仓库，基线提交 `35a39dd initial: platform archive`，交付内容全部为工作区新增文件，未提交 commit——任务未要求提交）
- 一句话结论：**服务已实现题目全部功能；26 项 pytest 全过；对真实 uvicorn 进程的 91 项 HTTP 检查全过，其中含“坏主表 + 两份副本分段读取 + 两种读取重叠一致”的完整实测；Docker Compose 交付物齐备并通过 YAML/入口校验，但本沙箱无 Docker 守护进程，`docker compose up` 未在本机实际执行（见第 6 节余项）。**

---

## 1. 需求对照与实现位置

| 题目要求 | 实现 | 位置 |
| --- | --- | --- |
| FastAPI 服务 | FastAPI 0.165 应用，9 个业务路由 + 本地 `/docs` + `/demo` | `app/main.py` |
| 从本地只读 RAW 母盘生成 GPT 副本 | 母盘仅 `open(..., "rb")`；流式整盘拷贝到副本后定点重建 GPT | `app/copies.py:134`、`app/gpt.py` |
| 限定 512B 扇区 / 128 分区项 / 每项 128B | 常量硬约束并在解析时强校验，不符即判该表无效/拒绝 | `app/gpt.py:30-46`、`parse_header_sector` |
| 用 PARTUUID 分辨各份副本 | 每份副本磁盘 GUID 与每个分区 UniqueGUID 全部 `uuid4` 换新；元数据给出字段绝对偏移；`/range` 可按偏移读出并解码核对 | `app/copies.py:46-80`、`app/main.py` |
| 仅一份主备表有效时用它重建 | 四态裁决 `both-consistent / primary-only / backup-only`，以有效表为源重建缺失/损坏的对端 | `app/gpt.py:adjudicate` |
| 两份都坏 → 说明原因并拒绝 | `BOTH_TABLES_BAD`，HTTP 409，返回主/备各自 code 与原因 | `app/gpt.py`、`app/main.py:create_copies` |
| 都有效却不一致 → 说明原因并拒绝 | `TABLES_INCONSISTENT`，逐字节比较数组并定位首个差异（slot/字段/偏移/差异字节数） | `app/gpt.py:compare_consistency` |
| 每副本独立新磁盘+分区 GUID | 每批每副本独立 `uuid4`；跨副本、跨母盘均不同（实测验证） | `app/copies.py:plan_copy` |
| 重建各自通过 CRC32 且相互一致的主备 GPT | 头 CRC（置零覆盖 92B）与数组 CRC（16384B）重算；主备写同一数组；落盘后 `verify_copy_file` 复检 | `app/gpt.py:build_header_sector/build_entry_array`、`app/store.py` |
| 保留分区类型、位置、内容 | 类型 GUID/起止 LBA/属性/名称/槽位原样；整盘字节拷贝，仅覆盖 LBA0/1/2-33 与尾部 GPT 区；测试逐分区比对 payload | `app/copies.py`、`tests/test_gpt_core.py` |
| 按副本号读指定字节范围核对编号 | `GET /api/v1/copies/{n}/range?offset&length`，原始字节 + `Content-Range` + `X-SHA256` | `app/main.py:read_range` |
| 下载整盘 | `GET /api/v1/copies/{n}/download`（FileResponse，附件名，原生 Range/206） | `app/main.py:download_copy` |
| 两种读取重叠字节一致 | 同一落盘文件的两种读路径；91 项实测中对每份副本 5 个区间 + 206 Range 逐一比对 | `tests/e2e_http.py` 场景 A/B |
| Docker Compose 启动 | `Dockerfile`（python:3.11-slim，构建期生成样盘，healthcheck）+ `docker-compose.yml`（8080:8000，`./data` 绑定） | 仓库根 |
| /docs 可演示样盘 | 随仓 32MiB 确定性样盘 `data/sample-master.raw`；Swagger 资源 vendor 到 `app/static/swagger/`，容器内 `/docs` 不依赖 CDN | `app/sample.py`、`app/static/` |
| 交付前核对改动 + 实测坏主表与两份副本分段读取 + 写清实现/结果/余项 | 本报告 + `docs/` 两份原始测试记录 + 可复跑脚本 | 本文档 |

---

## 2. 实现说明

### 2.1 GPT 二进制与 CRC（`app/gpt.py`，约 950 行）

- 布局严格按 512B 扇区推导：LBA0 保护 MBR；LBA1 主头；LBA2–33 主项数组（128×128=16384B=32 扇区）；
  可用区 LBA34..N-35；备份项数组 LBA N-33..N-2；备份头 LBA N-1。
- 头结构 `<8sIIIIQQQQ16sQIII>`（恰好 92B），项结构 `<16s16sQQQ72s>`（恰好 128B），
  模块加载时 `assert` 尺寸，杜绝结构漂移。
- CRC 用标准 IEEE CRC32（`zlib.crc32 & 0xffffffff`），并以检验向量 `crc32("123456789")=0xCBF43926` 锁定。
- GPT GUID 的混合端序用 `uuid.UUID(bytes_le=...)` / `UUID.bytes_le` 处理，
  已用 `010203...10 → 04030201-0605-0807-090a-0b0c0d0e0f10` 验证。
- 体检不抛异常：任何签名/版本/尺寸/LBA/CRC/边界问题都收敛为 `TableStatus(valid=False, code, reason)`，
  使“双坏”也能把两份表的原因都带回给值班员。
- 一致性比较是**严格语义**：两份头的 DiskGUID、可用 LBA、项数/项长必须相同，
  且 16384B 分区项数组逐字节相同；若不同，定位首个差异字节并映射到
  slot / 项内偏移 / 字段名（类型 GUID、PARTUUID、起止 LBA、属性、名称）。

### 2.2 裁决与生成流水线

1. `GET /api/v1/master` 或 `POST /copies` 调用 `gpt.inspect_path()`：只 `seek/read`
   四个必要扇区组（主/备头 + 主/备数组），不把大盘读进内存。
2. `gpt.adjudicate()` 输出 `Decision(source_kind, mode, message)` 或抛 `MasterRejected(code, message)`。
3. `CopyStore.create_batch()` 在锁内连续分配副本号（1,2,3…，持久化 `registry.json`，
   注册表丢失时可扫描 `copy-*.raw` 并重新解析 GPT 恢复记录）。
4. `copies.generate_copy_file()`：1 MiB 块流式 `shutil.copyfileobj` 整盘拷贝 →
   `r+b` 定点写 MBR/主头/主数组/备数组/备头 → `flush`。
5. `copies.verify_copy_file()` 重新解析落盘副本，要求主备均有效且数组一致；
   再算整盘 SHA256 入注册表。任一副本自检失败则该批返回 400（不会留下“宣称成功”的坏副本）。
6. 副本文件命名 `copy-{号:04d}.raw`；下载文件名 `gpt-dr-copy-{号:03d}.raw`。

### 2.3 两种读取路径的一致性设计

- `/range` 直接 `seek(offset).read(length)` 返回字节，并回显 `Content-Range`、`X-Copy-No`、
  `X-SHA256`（本段字节哈希）；offset/length 做边界与上限校验。
- `/download` 用 Starlette `FileResponse`，同一文件提供整盘下载与原生 `Range`（206）支持。
- 两条路径读的是同一个落盘文件、同一套扇区布局，因此重叠字节天然一致；
  测试仍在 HTTP 层逐区间断言（不是只在代码层假设）。

### 2.4 样盘与演示

- `app/sample.py` 确定性生成 32 MiB 样盘（固定 seed、`uuid5` 派生母盘与分区 GUID）：
  slot0 `灾备主数据`（基本数据，1MiB 起 8MiB）、slot1 `DR-LOG-01`（Linux FS，12MiB 起 4MiB）、
  slot2 `归档副本`（基本数据，20MiB 起 4MiB）。
- 每个分区写起始标记扇区、每 4KiB 带块标记的确定性填充、末尾标记，便于内容核对。
- 样盘文件已生成在 `data/sample-master.raw`（33,554,432 字节，
  SHA256 `1689ea21f6d7689e26b6d6c277b21c3995f8e9cce2c4f6e57aedfd6a2835b204`），
  主备均有效且一致，母盘 DiskGUID `EC1F5926-84D2-5E91-BBB0-42CB1098B776`。
- `/docs` 使用随包 vendor 的 `swagger-ui-dist@5` 资源（`app/static/swagger/`，
  已验证 `GET /docs` 200 且三个静态资源 200），容器内无需访问 CDN；
  `/demo` 是零依赖原生 JS 控制台，可一键生成副本、点选 GUID 偏移读取、浏览器内解码 UUID、
  并自动抓取整盘比对重叠区间。

### 2.5 容器化

- `Dockerfile`：`python:3.11-slim`，先装 `requirements.txt`（fastapi==0.165.2、
  uvicorn[standard]==0.55.0、pydantic==2.14.4，与本机实测版本一致），
  拷贝 `app/`、`scripts/`，构建期执行 `make_sample_master.py` 烤入样盘，
  暴露 8000，带 `urllib` healthcheck，CMD 即实测过的 `uvicorn app.main:app`。
- `docker-compose.yml`：`8080:8000`，环境变量指向 `/app/data/sample-master.raw`
  与 `/app/data/copies`，绑定 `./data:/app/data`（样盘随仓、副本落宿主机），
  `restart: unless-stopped`；注释给出只读挂载外部母盘的写法。
- `.dockerignore` 排除 `.git`、`tests/`、`docs/`、`*.md`、`data/copies/` 等。

---

## 3. 实测结果（均为本环境真实执行）

测试环境：Ubuntu（内核 6.8），Python 3.11.2；系统无 pip/venv，通过 get-pip 装 pip 26.3
到 `/tmp/pyhome` 并安装上述依赖；**本机没有 docker/podman 等容器运行时、无 root**。
原始记录：`docs/pytest-output.txt`、`docs/live-check-output.txt`。

### 3.1 自动化测试：26 passed

命令：`python3 -m pytest tests/ -v` → **26 passed**（15 个核心测试 + 11 个 API 测试）。

覆盖：CRC 标准向量；固定结构尺寸；GUID 端序；保护 MBR；坏尺寸拒绝；样盘双表有效/一致/
分区规格；头 CRC 独立重算；两份副本 GUID 全独立且异于母盘、类型/位置/名称/属性保留、
三分区 payload 逐字节一致；固定种子可复现；流式落盘 + `verify_copy_file`；
坏主头（`HEADER_CRC_MISMATCH`）与坏主数组（`ENTRIES_CRC_MISMATCH`）均能以备份重建；
双坏抛 `BOTH_TABLES_BAD`；不一致抛 `TABLES_INCONSISTENT` 且定位 PARTUUID 字段；
TestClient 下全路由、GUID 偏移读取、Content-Range、206 Range、下载重叠、404/400/422、
三种故障母盘 HTTP 409、母盘缺失 503、批次上限 400。

开发中测试真实抓到两个问题并已修复（体现测试有效性）：
1. 头结构 `unpack` 返回 14 个值（含签名），初版解包漏了签名导致所有头解析 PARSE_ERROR——已修正；
2. 磁盘 GUID 的整盘绝对偏移应为 `512+56=568`（初版测试/页面误用头内偏移 56，读到全零）——
   已在 `app/gpt.py` 增加 `PRIMARY_DISK_GUID_BYTE_OFFSET=568` 并同步测试与控制台。

### 3.2 真实 HTTP 端到端：91 项检查全部通过

`bash scripts/run_live_check.sh` 自动：生成 5 个夹具 → 在 18080/18081/18082/18083
启动 4 个**真实 uvicorn 进程**（不同母盘/不同副本目录）→ 运行 `tests/e2e_http.py`
（httpx 走真实 TCP）→ 清理进程。结果：

```
================ 实测汇总 ================
检查项 91 个：通过 91，失败 0
全部通过 ✅
```

四个场景：

**场景 A（完好样盘，端口 18080，两份副本分段读取）— 61 项**
- 裁决 `both-consistent`，3 分区（含中文名）；`POST /copies {"count":2}` → 201，副本号 1、2。
- 最终一轮随机 GUID（每轮重新生成，以下为 transcript 与落盘 registry 一致的数值）：
  - 副本 #1 DiskGUID `D04FD8E8-BC1F-49DC-8CEC-706A3EA08D08`
  - 副本 #2 DiskGUID `8E3A26C6-44C6-4DDB-9B1B-03479AA72493`
  - 均不同于母盘 `EC1F5926-84D2-5E91-BBB0-42CB1098B776`，且两份互不相同。
- 按偏移分段读取核对编号（HTTP 原始字节 → GPT 混合端序解码 → 与元数据全等）：
  - `GET /range?offset=568&length=16`（磁盘 GUID）两份副本均通过，
    响应 `Content-Range: bytes 568-583/33554432`，`X-SHA256` 与本段哈希一致；
  - 每个分区的 PARTUUID 偏移（slot0=1040、slot1=1168、slot2=1296）逐一读取核对通过，
    类型 GUID 偏移读取与原类型一致（如 slot0 `EBD0A0A2-...`）。
- 内容保留：三份分区的首 512B（`GPT-DR-SAMPLE/v1 ...` 标记）与中部 1024B 区间，
  分段字节与本地母盘同区间**逐字节相等**；两份副本同分区内容互等、同槽位 PARTUUID 互异。
- 整盘下载：两份均 200、长度 33,554,432；整盘 SHA256 与 registry 一致
  （#1 `c601c2c5b296c497…`、#2 `78f0d85216e786d4…`），下载字节与落盘文件一致。
- **重叠一致性**：每份副本比对 5 个区间（`[0,512)`、`[568,584)`、`[1040,1056)`、
  `[1049353,1051401)`、`[20983865,20984198)`）的 `/range` 字节与 `/download` 全量切片，全部相等；
  `GET /download -H 'Range: bytes=2048-4095'` 返回 206 且 `Content-Range: bytes 2048-4095/33554432`，
  body 与 `/range?offset=2048&length=2048` 相同。

**场景 B（坏主表，端口 18081）— 22 项，题目点名的“实测坏主表”**
- 夹具 `bad-primary-header.raw`：主头 MyLBA 字段处 1 字节翻转。服务体检：
  主表 `valid=false, code=HEADER_CRC_MISMATCH`，原因原文
  “primary GPT 头 CRC32 校验失败：存储 `0x95420148`，实算 `0x7BB928A1`”；
  备份表 `valid=true`；裁决 `backup-only`，消息明确“仅备份 GPT 表有效……以备份表重建主表”。
- `POST /copies count=2` → 201，两份副本 `source_table=backup`；
  `/verify` 两份均 `overall_valid=true`、主备有效、数组一致。
- 对两份副本重复磁盘 GUID@568、三个分区 PARTUUID 偏移的分段读取核对，全部与新元数据一致；
  三个分区首扇区内容与**损坏后的夹具母盘**同区间仍逐字节一致（损坏只在主头扇区，不涉分区）；
  range/download 重叠比对通过。
- 最终一轮坏主表重建副本的新 PTUUID：#1 `60D4AE2A-F390-4F38-B074-A25246094E3D`、
  #2 `7F2A1C40-3B9A-48BB-967A-FA91BC1A488E`。

**场景 C（两份都坏，端口 18082）— 5 项**
- 夹具 `both-bad.raw`（主头、备头各翻转 1 字节）：主头 CRC 存储 `0x95420148`/实算 `0xD3F0658D`；
  备头存储 `0xF732D9E0`/实算 `0x19C9F009`，双无效且双方原因都返回；
  裁决 `refuse/BOTH_TABLES_BAD`；`POST` → **HTTP 409**；副本列表保持 0。

**场景 D（都有效却不一致，端口 18083）— 5 项**
- 夹具 `inconsistent.raw`：仅把备份数组 slot0 的 UniquePartitionGUID 改成固定值，
  并重算备份数组 CRC 与备份头 CRC，因此两份表各自 CRC 都合法；
  服务检出“首个差异位于数组字节偏移 16（slot 0 项内偏移 16，字段 UniquePartitionGUID），
  共 16 个字节不同”；裁决 `refuse/TABLES_INCONSISTENT`；`POST` → **HTTP 409**；列表为空。

### 3.3 命令行与第三方交叉验证

- 按 Docker CMD 同款入口 `python3 -m uvicorn app.main:app`（默认配置，端口 18090）冒烟：
  `/healthz` 显示母盘存在、主备 `true`；`/docs` 200 且引用本地
  `/static/swagger/swagger-ui-bundle.js|.css|favicon`，三资源均 200；`/demo` 200；`/` 307→`/docs`。
- curl 实操（默认样盘）：`POST /copies {"count":2}` → 201；副本 #1 元数据 DiskGUID
  `D2CE021D-19AF-4C9A-9B32-A39B3EAB5CB3`；`GET /range?offset=568&length=16`
  返回原始字节 `1d02ced2af199a4c9b32a39b3eab5cb3`，按 GPT 混合端序解码正是
  `d2ce021d-19af-4c9a-9b32-a39b3eab5cb3`（与元数据一致，直观证明“按偏移读字节核对编号”）；
  副本 #2 整盘下载 33,554,432B，与分段区间 `[2048,4096)` 比对 `overlap identical: True`；
  `/verify` → `overall_valid=True`。
- 用 util-linux `blkid -p -o export`（独立于本项目的 GPT 解析器）检查落盘副本：
  最终一轮主服务副本 `copy-0001.raw` 报 `PTTYPE=gpt`、`PTUUID=d04fd8e8-bc1f-49dc-8cec-706a3ea08d08`，
  `copy-0002.raw` 报 `PTUUID=8e3a26c6-…`；坏主表重建副本报 `PTUUID=60d4ae2a-…/7f2a1c40-…`，
  与服务 registry 中的新磁盘 GUID 大小写无关地完全一致——说明重建的 GPT 头被系统工具认可。
- 静态校验：`python3 -m compileall app scripts tests` 通过；PyYAML 解析
  `docker-compose.yml` 通过并断言端口/环境/卷结构。

### 3.4 可复现实验命令

```bash
# 1) 单元 + API（依赖见 requirements / 测试需 pytest、httpx）
python3 -m pytest tests/ -v

# 2) 一键真实 HTTP 实测（脚本会建夹具、起 4 个 uvicorn、跑 91 项、自动清理）
bash scripts/run_live_check.sh

# 3) 容器方式（在有 Docker 的机器上）
docker compose up --build
# 浏览器打开 http://localhost:8080/docs 与 http://localhost:8080/demo
```

---

## 4. 交付前改动核对

- `git status --short`：基线提交为空仓库，交付物均为工作区新增（`app/`、`tests/`、`scripts/`、
  `data/sample-master.raw`、`docs/`、`Dockerfile`、`docker-compose.yml`、`requirements.txt`、
  `run_local.sh`、`.dockerignore`、`.gitignore`、`README.md`、本报告）。
- 代码规模：`app/` 约 1,914 行（含注释/文档字符串），`tests/` 约 898 行，`scripts/` 约 274 行。
- 只读性审计：`grep` 全部 `open(...)` 写模式，应用代码中唯一的目标文件写打开是
  `copies.py:134` 的 `open(dst_path, "wb")`；母盘路径只以 `"rb"` 打开；
  `sample.py` 的写仅用于“生成样盘”这一初始化动作（且默认样盘已随仓提供）。
- 运行时残留已清理：实测用副本与注册表全部落在 `/tmp/gpt-dr-live/`；
  冒烟产生的 `/workspace/data/copies/` 已删除（pytest 导入默认 app 时会由
  `CopyStore` 重新建一个空 `data/copies/registry.json`，该路径已在 `.gitignore` 中，
  不影响交付；Docker 中对应 `/app/data/copies` 为输出目录）。
- 后台进程已全部停止（最终 live 脚本的 `exec`+PID trap 清理验证通过：
  复跑后 `pgrep -af 'uvicorn app.main'` 无残留）。
- 未执行 git commit/push（遵循“仅在用户要求时提交”）；如需我可以按仓库约定补一个
  带 `Co-Authored-By: Claude Code <noreply@anthropic.com>` 的提交。

---

## 5. 设计取舍说明

- **严格一致性**：主备都有效时要求分区项数组逐字节相同。真实环境中若两份表因某次写入
  短暂分叉（且两边 CRC 都自洽），本服务按题目要求拒绝并给出差异定位，把选择权留给值班员，
  而不是静默选一份——这正是题目“都有效却不一致时说明原因并拒绝生成”的语义。
- **GUID 轮换范围**：只换磁盘 GUID 与分区 UniqueGUID（PARTUUID），
  分区类型 GUID 与所有几何/内容不动，保证“用 PARTUUID 分辨副本”的同时不改变磁盘用途。
- **整盘而非仅分区镜像**：采用整盘流式拷贝 + GPT 区定点覆盖，天然保留未分区间隙、
  分区内全部字节与样盘标记；代价是 IO 量等于母盘大小（样盘 32MiB，实测秒级）。
- **同步生成 + 落盘即检**：`POST /copies` 在请求内完成并返回完整元数据，便于 /docs 与脚本演示；
  每个副本落盘后立即独立复检，避免坏副本入库。

---

## 6. 余项与局限（如实说明）

1. **Docker 未在本沙箱实跑**：环境内无 `docker`/`podman`/`nerdctl` 等运行时、
   无 `/var/run/docker.sock`，当前用户 uid 1001 无 root，无法 `apt install`；
   因此 `docker compose build/up` 没有在本机执行。已做的等价验证：
   compose YAML 结构校验、Dockerfile 所声明的同一启动命令 `uvicorn app.main:app`
   在本机真实运行并通过全部 HTTP 实测、依赖版本即本机实测安装版本、
   Swagger 资源已本地化。**建议在有 Docker 的交付机执行 `docker compose up --build` 做一次冒烟**
   （构建期需访问 PyPI 安装 `requirements.txt`；运行期 `/docs` 不依赖外网 CDN）。
2. **超大母盘的任务化**：当前生成是同步请求，耗时与母盘容量线性相关；
   对 TB 级母盘或大批量副本，建议后续改为异步任务（后台 worker + 任务 ID + 进度查询）、
   断点/增量拷贝与限速。分段读取单次上限默认 64MiB（可用 `MAX_RANGE_BYTES` 调整）。
3. **安全与运维**：服务本身不含鉴权/TLS/审计日志，默认监听容器 8000、Compose 映射 8080；
   生产部署应置于内网反向代理之后并加认证与访问审计。母盘路径目前由单一环境变量配置，
   一次服务对应一块母盘（多母盘可起多实例或后续加母盘注册表）。
4. **注册表与并发**：`CopyStore` 用进程内锁 + 原子替换 `registry.json`，
   适合单容器；多副本实例共享同一卷时需要换用数据库/对象存储锁。
5. **GPT 兼容面**：解析器按题目约束只接受 512B 扇区、128 项、128B 项、HeaderSize=92、
   修订版本 1.x；对 4Kn 扇区、更大项数/项长、GPT 修订其他值会给出明确拒绝原因（符合本题范围）。
   未实现 GPT 分区属性的特殊语义处理（原样保留）、未写 UEFI 引导代码（保护 MBR 仅为标准占位）。
6. **测试依赖**：`pytest`/`httpx`/`PyYAML` 仅用于测试与校验，已单列在 `requirements-dev.txt`，
   运行时镜像只装 `requirements.txt`（fastapi、uvicorn、pydantic）；
   `docs/` 下两份 transcript 是本环境输出的原始记录（其中随机 GUID 为当次运行值，
   复跑会变化，但所有断言逻辑与结论稳定）。
7. vendored Swagger 资源取自交付时的 `swagger-ui-dist@5`（js/css/png），
   未附带 `swagger-ui-bundle.js.LICENSE.txt` 与 source map（bundle 头部保留了 license 注释）。

---

## 7. 交付物快速验收清单（建议在交付机执行）

```bash
cd /workspace
python3 -m pytest tests/ -q          # 期望 26 passed
bash scripts/run_live_check.sh       # 期望 91/91 PASS，退出码 0，无残留进程
docker compose up --build            # 期望 8080 健康；浏览器开 /docs、/demo
curl -s http://localhost:8080/api/v1/master | python3 -m json.tool
```

任何一项与预期不符，优先查看 `/tmp/gpt-dr-live/server-*.log`（live 脚本）或
`docker compose logs gpt-dr-copy`。
