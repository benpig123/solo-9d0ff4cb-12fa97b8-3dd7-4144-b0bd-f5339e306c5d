"""异地来件验收入库（intake）：按收件文件名把 RAW 灾备盘原样收入副本库。

与 ``app.copies`` 的“从母盘生成新副本”不同，验收入库**原样保留来件的磁盘 GUID
与每个分区的 PARTUUID**（不重建、不轮换 GUID、不重写 GPT），因为异地灾备盘还要
沿用原来的 PARTUUID 挂载。入库只接受：

1. 主 GPT 表与备份 GPT 表都通过签名/结构/CRC32/边界校验；
2. 两份表语义一致（磁盘 GUID、可用 LBA、128 项数组逐字节相同）；
3. 来件的磁盘 GUID 与任一 PARTUUID 不与库中已有副本重复。

同一份镜像的保证（题目点名“同名换件”）：

* 收件目录与副本库在同一文件系统，来件只以“整份投递”或“原子替换（rename）”
  方式到达；
* 验收开始时对收件文件名 ``os.open`` 一次并 ``fstat`` 钉住该 inode，之后整盘
  流式拷贝到副本库内的**私有暂存文件**（带 SHA256），全程不再按路径重新打开；
* 主备 GPT 校验、GUID 冲突核对都针对这份暂存字节（即随后原子改名入库的同一份
  镜像）。即使收件目录里的同名文件中途被 rename 换掉或删除，已打开的 fd 仍指向
  原 inode，核验与入库读到的始终是同一份完整镜像，不会出现半新半旧的拼接。

失败/中断且未提交注册表的镜像只存在于库内 ``.staging/`` 暂存目录（文件名不匹配
``copy-*.raw``，不会被扫描恢复），服务启动时清扫；因此重启前后都查不到。
"""

from __future__ import annotations

import hashlib
import os
import stat
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from . import gpt

CHUNK_SIZE = 1024 * 1024
MAX_FILENAME_LEN = 255


class IntakeRejected(gpt.GptError):
    """验收入库被拒绝（文件缺失 / GPT 不合格 / GUID 冲突 / 文件名非法等）。

    ``http_status`` 供路由层选择状态码；``details`` 会合并进错误响应的 detail。
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        http_status: int = 409,
        details: dict | None = None,
    ):
        super().__init__(code, message)
        self.http_status = http_status
        self.details = details or {}

    def to_detail(self) -> dict:
        return {"code": self.code, "message": self.message, **self.details}


# ---------------------------------------------------------------------------
# 文件名 / 路径安全
# ---------------------------------------------------------------------------

def safe_inbox_path(inbox_dir: str | Path, filename: str) -> Path:
    """把 API 传入的收件文件名限定为收件目录内的单层裸文件名。

    拒绝绝对路径、``..``、路径分隔符（POSIX 下 ``/`` 与 ``\\`` 都显式拒绝）、
    NUL 与超长名，杜绝路径穿越读取收件目录之外的文件。
    """
    if not isinstance(filename, str) or not filename:
        raise IntakeRejected(
            "INVALID_FILENAME", "收件文件名不能为空", http_status=400
        )
    if "\x00" in filename:
        raise IntakeRejected(
            "INVALID_FILENAME", "收件文件名包含 NUL 字符", http_status=400
        )
    if len(filename) > MAX_FILENAME_LEN:
        raise IntakeRejected(
            "INVALID_FILENAME",
            f"收件文件名长度超过 {MAX_FILENAME_LEN} 字符",
            http_status=400,
        )
    if filename in (".", "..") or "/" in filename or "\\" in filename:
        raise IntakeRejected(
            "INVALID_FILENAME",
            "收件文件名必须是收件目录内的单层文件名，不能包含路径分隔符或 ..",
            http_status=400,
        )
    if Path(filename).name != filename:
        raise IntakeRejected(
            "INVALID_FILENAME", "收件文件名不合法（解析出的 basename 不一致）",
            http_status=400,
        )
    inbox = Path(inbox_dir)
    return inbox / filename


def list_inbox_files(inbox_dir: str | Path) -> list[dict]:
    """列出收件目录中的常规文件（供 /docs 演示选择文件名），不做哈希/读盘。"""
    inbox = Path(inbox_dir)
    if not inbox.is_dir():
        return []
    items: list[dict] = []
    for p in sorted(inbox.iterdir(), key=lambda x: x.name):
        try:
            st = p.stat()
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        items.append(
            {
                "filename": p.name,
                "size_bytes": st.st_size,
                "modified_at": _iso_mtime(st.st_mtime),
            }
        )
    return items


def _iso_mtime(ts: float) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# 钉住 inode 的流式搬运
# ---------------------------------------------------------------------------

@dataclass
class PinnedCopy:
    """一次“钉住句柄 → 私有暂存文件”流式搬运的结果。"""

    source_path: Path
    staging_path: Path
    size_bytes: int
    sha256: str
    source_dev: int
    source_ino: int


def stream_pinned_to_staging(
    source_path: Path,
    staging_path: Path,
    *,
    chunk_size: int = CHUNK_SIZE,
) -> PinnedCopy:
    """用单个只读 fd 钉住来件 inode，流式整盘拷贝到 ``staging_path`` 并计算 SHA256。

    源路径只在 ``os.open`` 时解析一次；之后即使同名路径被原子替换/删除，
    本函数读取的仍是打开时钉住的那份完整 inode。目标是副本库 ``.staging/``
    下的私有文件，调用方完成校验/冲突核对后才原子改名为正式副本文件。
    """
    staging_path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(source_path, flags)
    except FileNotFoundError as exc:
        raise IntakeRejected(
            "INBOX_FILE_NOT_FOUND",
            f"收件目录中找不到来件文件：{source_path.name}",
            http_status=404,
            details={"inbox_name": source_path.name, "inbox_dir": str(source_path.parent)},
        ) from exc
    except OSError as exc:
        raise IntakeRejected(
            "INBOX_FILE_OPEN_FAILED",
            f"无法打开来件文件 {source_path.name}：{type(exc).__name__}: {exc}",
            http_status=400,
        ) from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise IntakeRejected(
                "INBOX_NOT_REGULAR_FILE",
                f"来件 {source_path.name} 不是常规文件（可能是目录/设备/FIFO），不能验收入库",
                http_status=400,
            )
        digest = hashlib.sha256()
        total = 0
        with open(staging_path, "wb") as dst:
            while True:
                chunk = os.read(fd, chunk_size)
                if not chunk:
                    break
                dst.write(chunk)
                digest.update(chunk)
                total += len(chunk)
            dst.flush()
            os.fsync(dst.fileno())
    except IntakeRejected:
        _unlink_quiet(staging_path)
        raise
    except OSError as exc:
        _unlink_quiet(staging_path)
        raise IntakeRejected(
            "INBOX_STREAM_FAILED",
            f"流式读取/暂存来件失败：{type(exc).__name__}: {exc}",
            http_status=500,
        ) from exc
    finally:
        os.close(fd)

    return PinnedCopy(
        source_path=source_path,
        staging_path=staging_path,
        size_bytes=total,
        sha256=digest.hexdigest(),
        source_dev=st.st_dev,
        source_ino=st.st_ino,
    )


def _unlink_quiet(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# 主备 GPT 验收
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class GuidRef:
    """来件中一个需要参与查重的 GUID 引用。"""

    guid: str  # 大写标准 UUID 字符串
    role: str  # 'disk_guid' | 'partuuid'
    slot: int | None = None
    name: str | None = None


@dataclass
class IntakeVerification:
    inspection: gpt.DiskInspection
    problems: list[str]
    refs: list[GuidRef] = field(default_factory=list)

    @property
    def consistent(self) -> bool:
        return bool(
            self.inspection.primary.valid
            and self.inspection.backup.valid
            and not self.problems
        )


def verify_intake_image(image_path: str | Path) -> IntakeVerification:
    """对即将入库的那份镜像做“主备都有效且一致”验收，并抽出全部 GUID 引用。"""
    inspection = gpt.inspect_path(image_path)
    p, b = inspection.primary, inspection.backup

    problems: list[str] = []
    if p.valid and b.valid:
        problems = gpt.compare_consistency(p, b)
    elif p.valid != b.valid:
        problems.append("主备 GPT 表有效性不一致（一份有效、一份无效），验收入库要求两份都通过")
    else:
        problems.append("主 GPT 表与备份 GPT 表均未通过校验")

    refs: list[GuidRef] = []
    if p.valid and p.header is not None:
        refs.append(
            GuidRef(guid=str(p.header.disk_guid).upper(), role="disk_guid")
        )
        for e in p.entries:
            refs.append(
                GuidRef(
                    guid=str(e.unique_guid).upper(),
                    role="partuuid",
                    slot=e.slot,
                    name=e.name or None,
                )
            )
    return IntakeVerification(inspection=inspection, problems=problems, refs=refs)


def raise_for_verification(verification: IntakeVerification) -> None:
    """验收不通过时抛出带双方原因的 IntakeRejected（HTTP 409）。"""
    insp = verification.inspection
    p, b = insp.primary, insp.backup
    if p.valid and b.valid and not verification.problems:
        return
    if not (p.valid and b.valid):
        raise IntakeRejected(
            "INTAKE_TABLES_INVALID",
            "来件主备 GPT 未全部通过校验，按验收规则拒绝入库（不做单表重建、不轮换 GUID）。",
            http_status=409,
            details={
                "primary": p.summary(),
                "backup": b.summary(),
                "primary_reason": p.reason,
                "backup_reason": b.reason,
            },
        )
    raise IntakeRejected(
        "INTAKE_TABLES_INCONSISTENT",
        "来件主备两份 GPT 都通过 CRC32，但内容相互不一致，按验收规则拒绝入库。",
        http_status=409,
        details={
            "problems": verification.problems,
            "primary": p.summary(),
            "backup": b.summary(),
        },
    )


# ---------------------------------------------------------------------------
# GUID / PARTUUID 查重
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class GuidOwner:
    """库中某个 GUID 的归属（某副本的磁盘 GUID 或某分区 PARTUUID）。"""

    copy_no: int
    role: str  # 'disk_guid' | 'partuuid'
    slot: int | None = None
    name: str | None = None


def build_library_guid_index(records: Iterable) -> dict[str, list[GuidOwner]]:
    """把库中全部副本的磁盘 GUID 与所有分区 PARTUUID 建成 大写GUID -> 归属列表。"""
    index: dict[str, list[GuidOwner]] = {}
    for rec in records:
        disk = str(getattr(rec, "disk_guid", "") or "").strip().upper()
        if disk:
            index.setdefault(disk, []).append(GuidOwner(rec.copy_no, "disk_guid"))
        for part in getattr(rec, "partitions", []) or []:
            guid = str(part.get("unique_guid", "") or "").strip().upper()
            if guid:
                index.setdefault(guid, []).append(
                    GuidOwner(
                        rec.copy_no,
                        "partuuid",
                        slot=part.get("slot"),
                        name=part.get("name") or None,
                    )
                )
    return index


def find_guid_conflicts(
    refs: Iterable[GuidRef], index: dict[str, list[GuidOwner]]
) -> list[dict]:
    """逐个来件 GUID 查库，返回冲突明细（冲突标识 + 库中副本号 + 双方位置）。"""
    conflicts: list[dict] = []
    for ref in refs:
        for owner in index.get(ref.guid, []):
            conflicts.append(
                {
                    "guid": ref.guid,
                    "incoming": {
                        "identifier_type": ref.role,
                        "slot": ref.slot,
                        "partition_name": ref.name,
                    },
                    "existing_copy_no": owner.copy_no,
                    "existing": {
                        "identifier_type": owner.role,
                        "slot": owner.slot,
                        "partition_name": owner.name,
                    },
                }
            )
    return conflicts


def conflict_message(conflicts: list[dict]) -> str:
    """生成给值班员的中文冲突摘要（含冲突标识与副本号）。"""
    parts = []
    for c in conflicts[:8]:
        inc = c["incoming"]
        where = "磁盘 GUID" if inc["identifier_type"] == "disk_guid" else (
            f"分区 PARTUUID（slot {inc['slot']}"
            + (f"，{inc['partition_name']}" if inc.get("partition_name") else "")
            + "）"
        )
        ex = c["existing"]
        ex_where = "磁盘 GUID" if ex["identifier_type"] == "disk_guid" else (
            f"分区 PARTUUID（slot {ex.get('slot')}）"
        )
        parts.append(
            f"标识 {c['guid']}：来件{where} 与库中副本 #{c['existing_copy_no']} 的{ex_where}重复"
        )
    more = f"（共 {len(conflicts)} 处冲突，仅列前 8 处）" if len(conflicts) > 8 else ""
    return "来件磁盘 GUID 或 PARTUUID 与库中已有副本重复，拒绝入库：" + "；".join(parts) + more


def new_accept_id() -> str:
    return "accept-" + uuid.uuid4().hex[:12]
