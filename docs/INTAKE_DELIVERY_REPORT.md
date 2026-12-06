# 交付报告：异地 RAW 灾备盘按收件文件名验收入库（intake）

- 交付日期：2026-12-06
- 工作目录：`/workspace`（在基线 `docs/DELIVERY_REPORT.md` 所述“GPT 灾备副本服务”之上增量交付）
- 一句话结论：**题目新增的验收入库能力已全部实现并通过实测：全量 40 项 pytest 全过（含新增 14 项验收专项，并发用例连跑 6 轮稳定）；对 3 个真实 uvicorn 进程的验收入库三场景 39 项 HTTP 检查全过（样盘验收+删来件读回、10845 次同名换件风暴、8 并发撞号、验收/生成混合共用上限）；基线 91 项真实 HTTP 回归仍 91/91；`scripts/demo_intake.sh` 按 Compose 同款 8080 配置跑通，`blkid` 独立确认入库副本 PTUUID 就是来件原磁盘 GUID。本沙箱无 Docker 守护进程，`docker compose up` 未在本机实际执行（见第 6 节余项），但 Compose 配置、Dockerfile 与容器启动命令均已做等价验证。**

---

## 1. 需求对照与实现位置

| 题目要求 | 实现 | 位置 |
| --- | --- | --- |
| 异地 RAW 盘沿用**原来的 PARTUUID** 挂载 | 验收**原样保存整盘字节**，不重建 GPT、不轮换任何 GUID；记录 `disk_guid`/`partitions[].unique_guid` 直接取自来件主表；`/range` 按偏移可读出原 GUID，`blkid` 报同一 PTUUID | `app/intake.py:verify_intake_image`、`app/store.py:intake_from_inbox`、`app/main.py` 验收路由 |
| 加一个**按收件文件名验收入库**的 API | `POST /api/v1/intake/{filename}`（路径式）、`POST /api/v1/intake`（JSON `{"filename"}`）、别名 `POST /api/v1/inbox/{filename}/accept`；另有 `GET /api/v1/inbox` 列出来件 | `app/main.py:_run_intake/list_inbox/intake_by_*` |
| 收件目录与副本库同一文件系统；来件只整份投递或原子替换 | 标准布局 `data/inbox` 与 `data/copies` 同在 `./data` 绑定卷；`INBOX_DIR`/`COPY_STORE_DIR` 可配；`/healthz` 与 `/api/v1/inbox` 回显 `inbox_and_store_same_filesystem`（`st_dev` 比较） | `app/config.py`、`docker-compose.yml`、`app/main.py:healthz/list_inbox` |
| 同名文件中途换掉，核验和入库须用**同一份镜像** | 验收开始对文件名 `os.open` 一次 + `fstat` 钉住 inode，从**同一 fd** 1 MiB 分块流式写到库内私有 `.staging/<accept-id>.raw` 并算 SHA256；GPT 验收/查重针对该暂存字节，提交时原子改名为 `copy-NNNN.raw`；全程不再按路径重开来件 | `app/intake.py:stream_pinned_to_staging`、`app/store.py:commit_staged` |
| 主备 GPT 都校验通过且**一致**才可入库 | `gpt.inspect_path` 双表体检 + `gpt.compare_consistency`（磁盘 GUID/可用 LBA/16384B 数组逐字节）；任一表无效 → `INTAKE_TABLES_INVALID` 409（附双方原因，**不做**单表重建）；都有效但不一致 → `INTAKE_TABLES_INCONSISTENT` 409（附差异定位） | `app/intake.py:verify_intake_image/raise_for_verification` |
| 磁盘 GUID 或 PARTUUID 与库中副本重复 → 报**冲突标识和副本号**并拒绝 | 库内全部 `disk_guid`+各分区 `unique_guid` 建大写 GUID→归属索引；来件 1 个磁盘 GUID + 每分区 PARTUUID 逐一查重；`GUID_CONFLICT` 409，`conflicts[]` 每项含 `guid`、来件位置（类型/slot/名称）、`existing_copy_no`、库中位置；中文 message 直接列出“标识 X：来件…与副本 #N…重复” | `app/intake.py:build_library_guid_index/find_guid_conflicts/conflict_message` |
| 接收入库与原有生成**共用副本总数上限**，并发也不能超限 | 两条路径统一走 `CopyStore.admit_slots(max_total)`：判定口径 `已提交记录数 + 在途名额 + 本次申请数 ≤ MAX_TOTAL_COPIES`；名额在短锁内增减，IO 在锁外；提交点在同一把锁内连续编号。实测 cap=5 混合 6 并发恰 4 成功 2 个 `TOO_MANY_COPIES`，终态编号 1..5 | `app/store.py:admit_slots/release_slots/commit_staged/create_batch/intake_from_inbox` |
| 大盘**流式处理** | 来件→暂存与生成→暂存均为 1 MiB 块 `os.read`/`copyfileobj`，GPT 体检只 seek 读 4 个必要扇区组（不整盘入内存）；暂存/正式文件均为磁盘文件 | `app/intake.py`、`app/copies.py`、`app/gpt.py:inspect_file_object` |
| 入库后按副本号查详情、读分段、下载；来件被换/删也能读回全部原始字节 | 入库即把完整字节存为 `data/copies/copy-NNNN.raw`（与收件文件无关的独立副本）；既有 `GET /copies/{n}`、`/partitions`、`/range`、`/download`（含 206）、`/verify` 全部按号可用；实测删除收件文件后整盘 SHA256 仍等于来件 | `app/main.py` 既有读路由（记录新增 `origin/inbox_name` 字段自动透出） |
| 失败或中断且未入库的镜像，重启前后都查不到 | 失败路径清理暂存并归还名额；正式 `copy-NNNN.raw` 只在“注册表原子持久化成功 + 暂存原子改名”后出现；未提交镜像只在 `.staging/`（不匹配 `copy-*.raw`，`_scan_disk` 不会恢复）；`CopyStore` 启动清扫 `.staging/`；注册表中文件缺失的悬空记录加载时过滤。专项测试模拟了半截暂存 + 悬空 registry 行 + 重建 store | `app/store.py:__init__/_sweep_staging/_load`、`tests/test_intake.py::test_interrupted...` |
| Docker Compose 启动，从 /docs 用样盘演示 | Compose 增加 `INBOX_DIR=/app/data/inbox`（`./data` 绑定已覆盖）；Dockerfile 预建 inbox；`/docs` 本地化 Swagger 含全部新路由；`scripts/demo_intake.sh` 一键样盘全流程；`/demo` 新增③验收入库面板（列收件、验收、冲突表、GUID 展示） | `docker-compose.yml`、`Dockerfile`、`scripts/demo_intake.sh`、`app/static/demo.html`、`app/main.py` |
| 交付前核对改动并试跑三项 + 写清实现/结果/余项 | 本报告 + `docs/pytest-intake-output.txt`（40 passed）+ `docs/intake-live-output.txt`（39/39 + blkid）+ `docs/live-check-regression-after-intake.txt`（91/91）；新增 `scripts/run_intake_check.sh` 可复跑 | `docs/`、`scripts/`、`tests/` |

---

## 2. 实现说明

### 2.1 新增模块 `app/intake.py`

- `IntakeRejected(gpt.GptError)`：携带 `http_status`（400/404/409/500）与 `details`，路由据此生成与基线同构的 `{"detail": {"code", "message", ...}}` 错误体。
- `safe_inbox_path(inbox_dir, filename)`：只接受收件目录内单层裸文件名——拒绝空名/NUL/超长(>255)/`.`/`..`/`/`/`\\`/basename 不一致，杜绝路径穿越；HTTP 层 `{filename}` 路由本身也不匹配 `/`。
- `stream_pinned_to_staging()`：`os.open(O_RDONLY|O_CLOEXEC)` → `fstat` 要求常规文件 → 单 fd 1 MiB 循环 `os.read` 写入 `.staging/<accept-id>.raw`，同时更新 SHA256、累计字节数，落盘 `flush+fsync`；返回 `PinnedCopy(size, sha256, dev, ino)`。源路径只解析一次。
- `verify_intake_image()` / `raise_for_verification()`：对**暂存文件**调用 `gpt.inspect_path`，要求主备均有效且 `compare_consistency` 无问题；不通过时把双方 `summary()`/`reason`/差异 `problems` 放进错误明细。
- GUID 查重：`GuidRef(guid, role, slot, name)`；`build_library_guid_index(records)` 把每条记录的磁盘 GUID 与全部分区 `unique_guid` 统一建成大写索引（跨磁盘/分区类别也能发现碰撞）；`find_guid_conflicts()` 产出结构化冲突；`conflict_message()` 生成带标识与副本号的中文摘要。
- `list_inbox_files()`：仅列常规文件的 `filename/size_bytes/modified_at`，不哈希、不读盘。

### 2.2 存储层并发与崩溃顺序（`app/store.py`）

- `CopyRecord` 新增 `origin: "generated"|"intake"|"recovered"` 与 `inbox_name: str|None`，`from_dict` 全部带默认值，**旧 registry.json 可直接加载**；`to_dict()` 自动透出给所有读 API。
- `CopyStore.__init__` 新增 `.staging/` 并 `_sweep_staging()` 启动清扫。
- 统一准入：`admit_slots(count, max_total)` 在 `RLock` 内按 `len(_records) + _inflight_slots + count > max_total` 拒绝并累加在途名额；`release_slots(n)` 失败归还。生成与验收、HTTP 并发与线程内直调走同一逻辑。
- 统一提交 `commit_staged(rec, staging, conflict_refs=None)`（短锁）：
  1. 验收路径在锁内对**当前已提交**记录做最终 GUID 查重（关闭“两个并发同 GUID 都通过前置检查”的竞态；后提交者收到先到副本号）；
  2. 按 `max(_records)+1` 分配连续副本号、定名 `copy-NNNN.raw`（保证库内编号始终 1..N 无空号；并发同 GUID 的胜出者必为 #1）；
  3. 插入记录并原子 `registry.json.tmp + os.replace`；
  4. `os.replace(staging, final)` 原子落位并校验大小；改名失败回滚注册表；
  5. `_inflight_slots -= 1`。
- `create_batch` 改为“准入 N 名额 → 每份写到 `.staging/<batch>-<i>.raw` → 流式拷贝+重建 GPT+`verify_copy_file`+SHA256（锁外）→ `commit_staged` 逐条提交 → 异常归还未消费名额”。对外响应结构、副本号顺序、元数据与基线完全一致（基线 91 项 e2e 全过佐证）。
- `intake_from_inbox` 改为“校验文件名 → 准入 1 名额 → 钉住流式暂存 → 双表验收 → 构造 `origin=intake` 记录 → `commit_staged(..., conflict_refs)` → 返回记录与验收报告”；`except BaseException` 清理暂存并归还名额。

> 为什么这样设计：最初版本把整条流水线放在一把大锁内（正确但大盘 IO 期间会阻塞同进程的读路径/健康检查）；中间版本改用“预分配编号集合”，压测发现并发下可能出现高号先提交、低号失败留空号（13 项测试连跑出现 1 次 flake）。最终的“名额计数 + 提交点连续编号 + 锁外 IO”同时满足：上限在真实并发重叠 IO 下不超限、编号连续不重号、同 GUID 撞号报告准确、锁持有时间只剩注册表写入与 rename。

### 2.3 API 与展示（`app/main.py`、`app/static/demo.html`）

- 新增 `intake` OpenAPI 标签与 4 个路由；成功响应为 `201 {"accepted":true,"message":...,"copy_no":N,"origin":"intake",...,"copy":{完整记录},"intake":{验收报告}}`，顶层与 `copy` 内都有 `copy_no/disk_guid/sha256`，便于不同调用方取值。
- `/healthz` 增加 `inbox_dir/inbox_file_count/inbox_and_store_same_filesystem/max_total_copies`；原有字段不变。
- 错误映射：`IntakeRejected` 用其自带 `http_status/detail`；`gpt.GptError`（含 `TOO_MANY_COPIES`）与 `POST /copies` 一致映射 400。
- `/demo` 新增“③ 异地来件验收入库”面板：刷新收件目录（含同文件系统标志）、下拉选择来件、一键验收、成功后展示副本号/原磁盘 GUID/各原 PARTUUID 并自动跳到该副本；失败时渲染冲突表（GUID/来件位置/已有副本号）。副本清单新增“来源”列（📥 验收入库 / 母盘生成 / 扫描恢复）与收件名。

### 2.4 部署与演示

- `docker-compose.yml`：新增 `INBOX_DIR: /app/data/inbox` 与注释；`./data:/app/data` 单卷同时承载样盘、`inbox/`、`copies/`，天然同文件系统；`MAX_TOTAL_COPIES=100` 为生成/验收共享上限。
- `Dockerfile`：构建期 `mkdir -p /app/data/inbox /app/data/copies`、烤入样盘、`ENV INBOX_DIR=...`；运行命令仍是实测过的 `uvicorn app.main:app`。
- `.gitignore`/`.dockerignore` 增加 `data/inbox/`（来件是运行时大文件，不进交付）。
- `scripts/demo_intake.sh`：对任意 `BASE_URL`（默认 Compose 的 `http://localhost:8080`）执行投递→`/inbox`→验收→Python 标准库解码 4 个 GUID 偏移→`/verify`→下载 SHA 比对→删来件再下载 `cmp`→`blkid`。
- `scripts/run_intake_check.sh` + `tests/intake_live.py`：三服务真实 HTTP 编排与 39 项断言（见第 3 节）。

---

## 3. 实测结果（均为本环境真实执行，原始记录在 `docs/`）

测试环境：容器内 Ubuntu（内核 6.8），Python 3.11.2；系统无 pip，按基线同款方式用 get-pip 把依赖装到 `/tmp/pylibs`（fastapi 0.165.2 / uvicorn 0.55.0 / pydantic 2.14.4 / pytest 9.2.0 / httpx 0.29.0 / PyYAML 6.0.4），以 `PYTHONPATH=/tmp/pylibs` 运行。**环境无 docker/podman、无 `/var/run/docker.sock`、uid 1001 无 root**。

### 3.1 自动化测试：40 passed

命令：`PYTHONPATH=/tmp/pylibs python3 -m pytest tests/ -v` → **40 passed**（基线 15 核心 + 11 API = 26，全部仍通过；新增 `tests/test_intake.py` 14 项）。原始记录：`docs/pytest-intake-output.txt`。

新增 14 项覆盖：
1. 样盘验收保留原磁盘 GUID `EC1F5926-…` 与 3 个 uuid5 原 PARTUUID；`/range` 偏移解码逐一一致；下载 SHA=样盘 `1689ea21…204`；**删除收件文件后下载仍逐字节一致**；
2. JSON body / 中文文件名路径 / `/inbox/{name}/accept` 别名三入口；
3. 同磁盘 GUID（换收件名）→ 409 `GUID_CONFLICT`，4 处冲突均带 `existing_copy_no=1`，库内仅 `copy-0001.raw`；
4. 新磁盘 GUID + 复用 slot0 PARTUUID → 冲突定位到 partuuid/slot0/副本 #1；
5. 双坏 / 仅主表坏（验收也拒，区别于生成的单表重建）/ 主备不一致 → 对应 409 code 与原因；缺文件 404；路径穿越被 `safe_inbox_path` 拒为 400；
6. cap=2 下“生成 #1 + 验收 #2”后两条路径都被 `TOO_MANY_COPIES` 挡为 400；
7. 8 线程同文件并发：恰 1 成功（#1）、7 个 `GUID_CONFLICT`，`.staging` 空、在途名额归零；
8. 8 个不同文件 cap=3 并发：成功号恰为 [1,2,3]，5 个 `TOO_MANY_COPIES`，重启 store 记录完整；
9. **3 验收 + 2 生成混合 5 线程 cap=4**：恰 4 成功（编号 1..4）、1 个上限拒绝，两种 origin 都在，暂存无残留；
10. 失败验收 + 模拟 `.staging` 半截文件 + 注册表悬空 `copy-0005` 行 → 新建 `CopyStore`（重启）清扫暂存、过滤悬空行，API 查 #1/#5 均 404；
11. 单 fd 在 `os.replace` 同名换件后仍读旧 inode 完整字节（钉住机制的内核语义锁定）；
12. 请求前同名 A→B 原子换件后验收，入库的是当前命名 B 的 GUID/SHA；
13. `/healthz` 与 `/api/v1/inbox` 新字段与子目录排除规则。

稳定性：`tests/test_intake.py` 单独连跑 6 轮均 14 passed（开发中曾用“预分配编号”实现抓到 1 次并发 flake 并据此重构为提交点连续编号，重构后未再复现）。

### 3.2 验收入库真实 HTTP：39/39（`bash scripts/run_intake_check.sh`，退出码 0）

原始记录：`docs/intake-live-output.txt`（含 blkid 段）。三个真实 uvicorn 进程（与 Docker CMD 同入口）：

- **场景 1（18090，16 项）验收入库**：样盘原子投递为 `offsite-dr-sample.raw` → 201 副本 #1 `origin=intake`；原磁盘 GUID 与三 PARTUUID（`F0426A90-…`/`D398331D-…`/`1EBCA0B0-…`）经 HTTP `/range` 解码全部一致；`/verify overall_valid=true`；下载 33,554,432B SHA `1689ea21…204` 与来件相同；删除来件后再次下载哈希不变；JSON 入口副本 #2 正常。
- **场景 2（18090，6 项）同名换件**：两块 64 MiB 不同 GUID 合法盘 A/B，换件线程在 **0.57 s 的验收请求期间完成 10,845 次 `os.link+os.replace` 原子替换（0 错误）**；验收仍 201（副本 #3），下载 64 MiB SHA 恰好等于胜出方 A（`edc87583…`，B=`f9570520…`），元数据 GUID/验收报告 SHA/`/verify` 全部与 A 一致——证明入库的是被钉住的某一份完整镜像而非拼接；另有 C→D 请求前换件对照，入库 D。
- **场景 3a（18091，7 项）并发撞号**：8 个并发同一 `collide.raw`（32MiB 固定 GUID）→ **恰 1×201（#1，GUID `C011DE00-…0001`）+ 7×409 `GUID_CONFLICT`**，每条冲突的磁盘 GUID 条目都带 `existing_copy_no=1`；库内仅 #1，`.staging` 空。
- **场景 3b（18092，6 项）共用上限**：cap=5，种子验收 #1；随后 3 验收 + 3 生成共 6 个并发 → 当轮结果 `intake:201×3, generate:201×1, generate:400 TOO_MANY×2`（调度相关），**恰 4 成功、2 个上限拒绝**；终态 5 份副本编号恰为 1..5（当轮 origins：intake 4 / generated 1），按号 GUID 核对全过，正式文件 `copy-0001..0005.raw` 齐备、`.staging` 零残留。
- **blkid 交叉验证**（独立于本项目解析器）：demo `copy-0001.raw` → `PTTYPE=gpt PTUUID=ec1f5926-84d2-5e91-bbb0-42cb1098b776`；collide `copy-0001.raw` → `PTUUID=c011de00-0000-4000-8000-000000000001`；cap `copy-0001.raw` → `PTUUID=5eed0001-0000-4000-8000-000000000001`，均与入库元数据（大小写无关）一致，证明保留原 GUID 的 GPT 被系统工具认可、可按原 PTUUID 挂载。

### 3.3 基线回归：91/91（`PYTHONPATH=/tmp/pylibs bash scripts/run_live_check.sh`，退出码 0）

并发重构把生成路径也改为“暂存→提交”后，重跑基线四服务 91 项真实 HTTP 检查：**检查项 91 个：通过 91，失败 0**（含完好样盘两份新 GUID 副本的 GUID/重叠比对、坏主表 backup-only 重建、双坏 409、不一致 409 定位）。原始记录：`docs/live-check-regression-after-intake.txt`。

### 3.4 Compose 同款 8080 演示（`scripts/demo_intake.sh`）

以与 `docker-compose.yml` 相同的环境变量（`MASTER_RAW_PATH=/workspace/data/sample-master.raw`、`INBOX_DIR=/workspace/data/inbox`、`COPY_STORE_DIR=/workspace/data/copies`、端口 8080）启动 `uvicorn app.main:app` 后运行 `bash scripts/demo_intake.sh http://localhost:8080`：脚本 8 步全部成功——healthz 新字段正常、`/docs` 200、`/demo` 200、本地 swagger js 200；验收 #1 四个 GUID 解码一致；verify `overall_valid=True`；下载 SHA 与样盘相同 `DOWNLOAD-MATCH-OK`；删来件后 `cmp` 一致 `READBACK-AFTER-INBOX-DELETE-OK`；blkid `PTUUID=ec1f5926-…`。随后手工重投同一样盘再验收，得到 409 `GUID_CONFLICT` 与上述中文冲突明细。演示产生的 `data/copies`、`data/inbox` 运行时产物已清理，`data/` 仅保留随仓样盘。

### 3.5 静态/配置核对

- `python3 -m compileall app scripts tests` 通过；`bash -n` 三个 shell 脚本通过；`tests/intake_live.py`  py_compile 通过。
- PyYAML 解析 `docker-compose.yml` 并断言：端口 `8080:8000`、`INBOX_DIR=/app/data/inbox`、`COPY_STORE_DIR=/app/data/copies`、`MAX_TOTAL_COPIES=100`、卷 `./data:/app/data`。
- OpenAPI（`/openapi.json`）确认含 `GET /api/v1/inbox`、`POST /api/v1/intake`、`POST /api/v1/intake/{filename}`、`POST /api/v1/inbox/{filename}/accept`。

---

## 4. 交付前改动核对

- **新增文件**：`app/intake.py`（验收核心）、`tests/test_intake.py`（14 项）、`tests/intake_live.py`（39 项驱动）、`scripts/run_intake_check.sh`（三服务编排）、`scripts/demo_intake.sh`（/docs 样盘演示）、`docs/INTAKE_DELIVERY_REPORT.md`、`docs/pytest-intake-output.txt`、`docs/intake-live-output.txt`、`docs/live-check-regression-after-intake.txt`。
- **修改文件**：`app/config.py`（`INBOX_DIR` 设置，带默认值，旧 `Settings(...)` 关键字构造不受影响）、`app/gpt.py`（抽出 `inspect_file_object(fh, size)`，`inspect_path` 复用，行为不变）、`app/store.py`（记录新字段、`.staging` 清扫、名额准入/统一提交、生成与验收共用）、`app/main.py`（4 个 intake/inbox 路由、healthz 字段、OpenAPI 标签/描述）、`app/static/demo.html`（③验收面板 + 来源列）、`docker-compose.yml`、`Dockerfile`、`run_local.sh`、`.gitignore`、`.dockerignore`、`README.md`。
- **只读性审计**：来件与母盘在应用代码中均以 `rb`/`os.O_RDONLY` 打开；写目标只有副本库 `.staging/` 与最终 `copy-NNNN.raw`、`registry.json`（原子替换）。收件文件本身不被移动、删除或改写（演示脚本与运维清理是仓库外动作）。
- **运行时残留清理**：所有实测服务均由脚本 trap 或显式停止，`pgrep -f '[u]vicorn app.main'` 无残留；实测工作目录在 `/tmp/gpt-intake-live`、`/tmp/gpt-dr-live`、`/tmp/intake-smoke-*`；仓库内 `/workspace/data/copies`、`/workspace/data/inbox`、`.pytest_cache`、`__pycache__` 已清理，`data/` 仅 `sample-master.raw`。
- 未执行 git commit/push（遵循“仅在用户要求时提交”）；当前分支 `main`，可按需要补带 `Co-Authored-By: Claude Code <noreply@anthropic.com>` 的提交。

---

## 5. 设计取舍说明

1. **验收保留原盘、不做“单表重建”**：题目明确异地盘要沿用原 PARTUUID 挂载，因此验收语义比生成更严格——必须主备双表都有效且一致，原样字节入库；单表损坏的来件直接 409 并附双方原因，由值班员走灾备流程修复后重投，而不是像母盘生成那样自动重建换 GUID。
2. **拷贝入库而非 rename 移动收件**：收件目录是投递区，服务只读取不消费；库内持有独立完整字节，保证“来件被换掉或删除也能读回”，也避免把投递方文件移走带来的权责问题。同文件系统前提主要保证投递侧 rename 原子性与（未来可选的）零拷贝落库；当前实现用流式拷贝，跨文件系统也能工作。
3. **钉住 fd + 私有暂存 + 提交点查重**：把“同一份镜像”从口头保证变成结构保证——核验对象就是将要改名入库的暂存字节；并发同 GUID 的竞态由提交点锁内二次查重收敛，冲突报出的副本号始终是先提交者。
4. **名额计数而非大锁全程串行**：上限判定把在途 IO 名额计入，IO 移出锁外以支持大盘并发与健康检查响应；编号在提交点分配以保持 1..N 连续。代价是提交顺序与请求到达顺序不必一致（副本号仅为库内标识，列表按号排序，读路径全部按号寻址）。
5. **统一错误契约与多入口**：沿用基线 `detail.code/message` 风格与 409/400 分工；同时提供路径式、JSON 式、别名三个入口以兼容不同调用方与 Swagger Try-it-out 习惯。

---

## 6. 余项与局限（如实说明）

1. **Docker Compose 未在本沙箱实跑**：环境内没有 `docker`/`podman`/`nerdctl`、无 `/var/run/docker.sock`，当前用户 uid 1001 无 root、容器内无 `CAP_SYS_ADMIN`，无法启动守护进程。已做的等价验证：compose YAML 结构/环境/卷断言、Dockerfile 所声明的同一启动命令 `uvicorn app.main:app` 在本机以 Compose 同款环境变量在 8080 真实运行并跑通 `scripts/demo_intake.sh`、全部 HTTP 实测均为真实 uvicorn 进程、依赖版本即实测安装版本、Swagger 资源本地化。**建议在有 Docker 的交付机执行 `cd /workspace && docker compose up --build` 后开 `http://localhost:8080/docs`，在 `POST /api/v1/intake/{filename}` 上用 `scripts/demo_intake.sh` 的投递步骤演示一次**（构建期需访问 PyPI；运行期 /docs 不依赖外网）。
2. **超大盘的同步请求**：验收/生成仍是请求内完成（流式但同步），耗时与镜像容量线性；TB 级来件建议后续加异步任务（任务 ID/进度/取消）、限速与断点续传；当前 1 MiB 分块内存恒定，64 MiB 换件实测请求 0.57 s（含上万次换件竞争）。
3. **单容器进程内锁**：`RLock + registry.json 原子替换 + .staging 清扫` 适合单 Compose 实例；若多个服务副本共享同一 `data` 卷，需要换成数据库/文件锁（如 `fcntl.flock` 注册表锁或 SQLite），否则多进程准入不互斥。
4. **安全/运维**：服务无鉴权/TLS/审计；收件文件名已做单层白名单校验，但收件目录本身应只允许受信投递账号写入；生产建议置于内网反向代理后并加认证。
5. **GPT 兼容面**：验收与生成共用解析器的固定约束（512B 扇区、128 项、128B 项、HeaderSize=92、GPT 1.x）；4Kn/更大项数等会以明确 code 拒绝（符合本题范围）。GUID 查重覆盖磁盘 GUID 与全部分区 PARTUUID 的统一索引，但未对“来件内部两个分区 GUID 互相同”做额外拒绝（真实灾备盘不应出现；响应 warnings 保留重叠等提示）。
6. **测试依赖**：`pytest`/`httpx`/`PyYAML` 在 `requirements-dev.txt`，运行时镜像只装 `requirements.txt`；`docs/` 下 transcript 中随机/调度相关值（换件胜出方、3b 当轮 origins 分布）复跑会变化，但所有断言逻辑与结论稳定；固定的样盘 GUID/SHA 与夹具 GUID 不变。

---

## 7. 复现命令（交付机验收清单）

```bash
cd /workspace
python3 -m pip install -r requirements-dev.txt      # 或复用 /tmp/pylibs（本沙箱）
python3 -m pytest tests/ -q                          # 期望 40 passed
bash scripts/run_intake_check.sh                     # 期望 39/39 PASS、退出码 0、blkid 三行 PTUUID
bash scripts/run_live_check.sh                       # 期望基线 91/91 PASS（回归）
docker compose up --build                            # 有 Docker 时；http://localhost:8080/docs
bash scripts/demo_intake.sh http://localhost:8080    # 样盘验收入库全流程 8 步 OK
```

任何一项与预期不符，优先查看 `/tmp/gpt-intake-live/server-*.log`（验收脚本）、
`/tmp/gpt-dr-live/server-*.log`（基线脚本）或 `docker compose logs gpt-dr-copy`。
