"""副本落盘与编号注册表：副本号从 1 开始连续分配，元数据持久化到 registry.json。"""

from __future__ import annotations

import json
import os
import threading
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import copies as copies_mod
from . import gpt
from . import intake as intake_mod


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class CopyRecord:
    copy_no: int
    batch_id: str
    filename: str
    created_at: str
    source_table: str
    mode: str
    size_bytes: int
    disk_guid: str
    partitions: list[dict] = field(default_factory=list)
    sha256: str | None = None
    # origin='generated'：由 POST /copies 从母盘重建（换新 GUID）；
    # origin='intake'：由 POST /api/v1/intake/{文件名} 验收入库（保留原 GUID/PARTUUID）；
    # origin='recovered'：注册表损坏后按盘扫描恢复。
    origin: str = "generated"
    inbox_name: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "CopyRecord":
        return cls(
            copy_no=int(data["copy_no"]),
            batch_id=data.get("batch_id", "unknown"),
            filename=data["filename"],
            created_at=data.get("created_at", ""),
            source_table=data.get("source_table", "unknown"),
            mode=data.get("mode", ""),
            size_bytes=int(data["size_bytes"]),
            disk_guid=data["disk_guid"],
            partitions=list(data.get("partitions", [])),
            sha256=data.get("sha256"),
            origin=data.get("origin", "generated"),
            inbox_name=data.get("inbox_name"),
        )


class CopyStore:
    def __init__(self, store_dir: str | Path):
        self.dir = Path(store_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        # 验收入库的私有暂存区：中断/失败的镜像只落在这里，文件名不是 copy-*.raw，
        # 不会被 _scan_disk 当作正式副本；启动时清扫上次进程残留。
        self.staging_dir = self.dir / ".staging"
        self.staging_dir.mkdir(parents=True, exist_ok=True)
        self._sweep_staging()
        self.registry_path = self.dir / "registry.json"
        self._lock = threading.RLock()
        self._records: dict[int, CopyRecord] = {}
        # 在途名额计数：已准入但尚未提交的副本槽位（生成按份数、验收按 1）。
        # 与 _records 一起参与上限判定；副本号在提交点按已提交记录连续分配，
        # 因此并发下既不超上限、不重号，也不留空号。
        self._inflight_slots = 0
        self._load()

    def _sweep_staging(self) -> None:
        """删除暂存区内所有残留文件（进程崩溃/被杀后遗留的未入库镜像）。"""
        try:
            for child in self.staging_dir.iterdir():
                if child.is_file() or child.is_symlink():
                    child.unlink(missing_ok=True)
                elif child.is_dir():
                    import shutil

                    shutil.rmtree(child, ignore_errors=True)
        except OSError:
            pass

    # ---- 持久化 -----------------------------------------------------------

    def _load(self) -> None:
        if self.registry_path.exists():
            try:
                payload = json.loads(self.registry_path.read_text(encoding="utf-8"))
                for item in payload.get("copies", []):
                    rec = CopyRecord.from_dict(item)
                    if (self.dir / rec.filename).exists():
                        self._records[rec.copy_no] = rec
                return
            except (json.JSONDecodeError, KeyError, OSError):
                # 注册表损坏时退化为按文件扫描重建
                pass
        self._scan_disk()

    def _scan_disk(self) -> None:
        """注册表缺失/损坏时，从 copy-NNNN.raw 文件名与 GPT 内容重建记录。"""
        for path in sorted(self.dir.glob("copy-*.raw")):
            try:
                no = int(path.stem.split("-")[1])
            except (IndexError, ValueError):
                continue
            try:
                inspection = gpt.inspect_path(path)
                status = inspection.primary if inspection.primary.valid else inspection.backup
                if status.header is None:
                    continue
                rec = CopyRecord(
                    copy_no=no,
                    batch_id="recovered-from-disk",
                    filename=path.name,
                    created_at=datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
                    .strftime("%Y-%m-%dT%H:%M:%SZ"),
                    source_table=status.kind,
                    mode="recovered",
                    size_bytes=path.stat().st_size,
                    disk_guid=str(status.header.disk_guid).upper(),
                    partitions=[e.to_meta() for e in status.entries],
                    origin="recovered",
                )
                self._records[no] = rec
            except Exception:  # noqa: BLE001
                continue
        self._persist()

    def _persist(self) -> None:
        payload = {
            "schema": "gpt-dr-copy-registry/1",
            "next_copy_no": (max(self._records) + 1) if self._records else 1,
            "copies": [self._records[k].to_dict() for k in sorted(self._records)],
        }
        tmp = self.registry_path.with_name("registry.json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.registry_path)

    # ---- 查询 -------------------------------------------------------------

    def list_records(self) -> list[CopyRecord]:
        with self._lock:
            return [self._records[k] for k in sorted(self._records)]

    def get(self, copy_no: int) -> CopyRecord | None:
        with self._lock:
            return self._records.get(copy_no)

    def path_for(self, record: CopyRecord) -> Path:
        return self.dir / record.filename

    def count(self) -> int:
        with self._lock:
            return len(self._records)

    # ---- 并发准入与提交（生成与验收共用） --------------------------------

    def admit_slots(self, count: int, *, max_total: int = 100) -> None:
        """在短临界区内为本次操作预留 ``count`` 个副本名额并做共用上限检查。

        计数口径 = 已提交记录 ``_records`` + 在途名额 ``_inflight_slots``，因此
        多个并发请求（生成/验收混合）在彼此 IO 未完成时也不会突破
        ``max_total``。副本号不在此时分配，而在提交点按已提交记录连续编号，
        保证最终库内编号始终 1..N 连续、无空号、无重号。
        """
        if count <= 0:
            raise gpt.GptError("BAD_COUNT", f"申请副本数必须为正，实际 {count}")
        with self._lock:
            if len(self._records) + self._inflight_slots + count > max_total:
                raise gpt.GptError(
                    "TOO_MANY_COPIES",
                    f"副本总数将超过上限 {max_total}（已入库 {len(self._records)} 份、"
                    f"在途 {self._inflight_slots} 份，本次申请 {count} 份）；"
                    "母盘生成与来件验收入库共用该上限",
                )
            self._inflight_slots += count

    def release_slots(self, count: int) -> None:
        """操作失败时归还未提交的在途名额。"""
        with self._lock:
            self._inflight_slots = max(0, self._inflight_slots - count)

    def commit_staged(
        self,
        rec: CopyRecord,
        staging_path: str | Path,
        *,
        conflict_refs: list[intake_mod.GuidRef] | None = None,
    ) -> CopyRecord:
        """把已在私有暂存文件中完成处理/校验的副本提交入库（短锁）。

        步骤（同一把锁内）：可选的并发最终 GUID 查重 → 按当前已提交记录分配
        连续副本号并定名 → 插入记录并原子写 registry → 暂存文件原子改名为
        ``copy-NNNN.raw`` → 释放 1 个在途名额。注册表先于镜像改名提交，
        崩溃窗口内未完成的镜像只留在 ``.staging/``。
        """
        staging_path = Path(staging_path)
        with self._lock:
            if conflict_refs is not None:
                guid_index = intake_mod.build_library_guid_index(self._records.values())
                conflicts = intake_mod.find_guid_conflicts(conflict_refs, guid_index)
                if conflicts:
                    raise intake_mod.IntakeRejected(
                        "GUID_CONFLICT",
                        intake_mod.conflict_message(conflicts),
                        http_status=409,
                        details={
                            "conflicts": conflicts,
                            "conflict_count": len(conflicts),
                            "guid_index_size": len(guid_index),
                        },
                    )

            copy_no = (max(self._records) + 1) if self._records else 1
            rec.copy_no = copy_no
            rec.filename = f"copy-{copy_no:04d}.raw"
            final_path = self.dir / rec.filename

            self._records[copy_no] = rec
            try:
                self._persist()
            except OSError as exc:
                self._records.pop(copy_no, None)
                raise gpt.GptError(
                    "REGISTRY_WRITE_FAILED", f"注册表写入失败：{exc}"
                ) from exc
            try:
                os.replace(staging_path, final_path)
                if not final_path.is_file() or final_path.stat().st_size != rec.size_bytes:
                    raise OSError(f"正式副本文件落位校验异常：{final_path}")
            except Exception:
                self._records.pop(copy_no, None)
                try:
                    self._persist()
                except OSError:
                    pass
                intake_mod._unlink_quiet(final_path)
                raise
            self._inflight_slots -= 1
            return rec

    # ---- 生成 -------------------------------------------------------------

    def create_batch(
        self,
        master_path: str | Path,
        inspection: gpt.DiskInspection,
        decision: gpt.Decision,
        count: int,
        *,
        max_total: int = 100,
    ) -> tuple[str, list[CopyRecord]]:
        """生成一批副本。

        上限名额在短锁内通过 :meth:`admit_slots` 预留；整盘流式拷贝、GPT
        重建、自检与哈希都在锁外写到 ``.staging/`` 私有暂存文件；每份通过
        自检后由 :meth:`commit_staged` 在短锁内连续编号、提交注册表并原子
        改名。批次中途某份失败时，此前已提交的有效副本保留，未消费的名额
        归还。
        """
        batch_id = "batch-" + uuid.uuid4().hex[:12]
        self.admit_slots(count, max_total=max_total)
        created: list[CopyRecord] = []
        try:
            for i in range(count):
                staging_path = self.staging_dir / f"{batch_id}-{i:02d}.raw"
                plan = copies_mod.generate_copy_file(
                    master_path, staging_path, inspection, decision, i
                )
                # 生成后立即独立复核一次 CRC/一致性，确保落盘副本可信
                report = copies_mod.verify_copy_file(staging_path)
                if not report["overall_valid"]:
                    raise gpt.GptError(
                        "COPY_VERIFY_FAILED",
                        f"副本（批次 {batch_id} 第 {i + 1} 份）重建后自检未通过："
                        f"{report['consistency_problems']}",
                    )
                digest = copies_mod.sha256_file(staging_path)
                rec = CopyRecord(
                    copy_no=-1,  # 提交点按已提交记录连续分配
                    batch_id=batch_id,
                    filename="",
                    created_at=_now_iso(),
                    source_table=decision.source_kind,
                    mode=decision.mode,
                    size_bytes=inspection.size_bytes,
                    disk_guid=str(plan.disk_guid).upper(),
                    partitions=plan.meta_partitions(),
                    sha256=digest,
                    origin="generated",
                )
                self.commit_staged(rec, staging_path)
                created.append(rec)
        except BaseException:
            self.release_slots(count - len(created))
            raise
        return batch_id, created

    # ---- 验收入库（异地来件，保留原 PARTUUID） -----------------------------

    def intake_from_inbox(
        self,
        inbox_dir: str | Path,
        filename: str,
        *,
        max_total: int = 100,
        note: str | None = None,
    ) -> tuple[CopyRecord, dict]:
        """按收件文件名把一份异地 RAW 盘验收入库，返回 ``(记录, 验收报告)``。

        与 :meth:`create_batch` 共用 :meth:`admit_slots` 准入、同一把锁与
        同一个 ``MAX_TOTAL_COPIES`` 上限；名额在短锁内预留，钉住 inode 的流式
        搬运与 GPT 校验在锁外进行，因此生成/验收并发时 IO 可以重叠而上限与
        连续编号始终正确。

        镜像一致性：只对 ``stream_pinned_to_staging`` 从单个钉住 fd 流式得到的
        私有暂存字节做 GPT 验收，随后由 :meth:`commit_staged` 对同一份暂存字节
        做并发最终 GUID 查重、连续编号、提交注册表并原子改名。任何失败都清理
        暂存并归还名额；未提交的中断镜像只留在 ``.staging/``（启动清扫、不被
        扫描恢复），重启前后都不可经 API 查到。
        """
        inbox_path = intake_mod.safe_inbox_path(inbox_dir, filename)
        accept_id = intake_mod.new_accept_id()
        self.admit_slots(1, max_total=max_total)
        staging_path = self.staging_dir / f"{accept_id}.raw"

        rec: CopyRecord | None = None
        verification: intake_mod.IntakeVerification | None = None
        pinned: intake_mod.PinnedCopy | None = None
        try:
            # 1) 单次 open 钉住同名来件在验收开始时的 inode，流式整盘搬运到
            #    库内私有暂存文件（大盘 1MiB 分块，不整盘读入内存）。
            pinned = intake_mod.stream_pinned_to_staging(inbox_path, staging_path)

            # 2) 对“随后要入库的同一份暂存字节”做主备 GPT 验收：
            #    必须主备都有效且逐字节一致（验收不做单表重建、不换 GUID）。
            verification = intake_mod.verify_intake_image(staging_path)
            intake_mod.raise_for_verification(verification)

            insp = verification.inspection
            assert insp.primary.header is not None
            disk_guid = str(insp.primary.header.disk_guid).upper()
            partitions = [e.to_meta() for e in insp.primary.entries]

            # 3) 构造记录（编号/文件名在提交点分配），提交点做并发最终查重 +
            #    注册表先提交 + 暂存原子改名为 copy-NNNN.raw。
            rec = CopyRecord(
                copy_no=-1,
                batch_id=accept_id,
                filename="",
                created_at=_now_iso(),
                source_table="primary",
                mode="intake-both-consistent",
                size_bytes=pinned.size_bytes,
                disk_guid=disk_guid,
                partitions=partitions,
                sha256=pinned.sha256,
                origin="intake",
                inbox_name=filename,
            )
            rec = self.commit_staged(rec, staging_path, conflict_refs=verification.refs)
        except BaseException:
            intake_mod._unlink_quiet(staging_path)
            self.release_slots(1)
            raise

        assert rec is not None and verification is not None and pinned is not None
        report = {
            "accept_id": accept_id,
            "note": note,
            "inbox_name": filename,
            "inbox_dir": str(inbox_path.parent),
            "size_bytes": pinned.size_bytes,
            "sha256": pinned.sha256,
            "pinned_source_inode": pinned.source_ino,
            "pinned_source_dev": pinned.source_dev,
            "image_same_as_verified_staging": True,
            "gpt": {
                "decision": "accept",
                "mode": "both-consistent-preserve-guid",
                "primary_valid": verification.inspection.primary.valid,
                "backup_valid": verification.inspection.backup.valid,
                "arrays_identical": (
                    verification.inspection.primary.entries_raw
                    == verification.inspection.backup.entries_raw
                    and verification.inspection.primary.entries_raw is not None
                ),
                "primary": verification.inspection.primary.summary(),
                "backup": verification.inspection.backup.summary(),
                "warnings": verification.inspection.warnings,
            },
            "guid_preservation": {
                "disk_guid": rec.disk_guid,
                "partitions": [
                    {
                        "slot": p["slot"],
                        "name": p["name"],
                        "type_guid": p["type_guid"],
                        "unique_guid": p["unique_guid"],
                        "unique_guid_offset": p["unique_guid_offset"],
                    }
                    for p in rec.partitions
                ],
            },
            "guids_checked": len(verification.refs),
            "conflict_count": 0,
        }
        return rec, report
