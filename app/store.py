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
        )


class CopyStore:
    def __init__(self, store_dir: str | Path):
        self.dir = Path(store_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.registry_path = self.dir / "registry.json"
        self._lock = threading.RLock()
        self._records: dict[int, CopyRecord] = {}
        self._load()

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
        batch_id = "batch-" + uuid.uuid4().hex[:12]
        created: list[CopyRecord] = []
        with self._lock:
            if len(self._records) + count > max_total:
                raise gpt.GptError(
                    "TOO_MANY_COPIES",
                    f"副本总数将超过上限 {max_total}（现有 {len(self._records)}，本次申请 {count}）",
                )
            for _ in range(count):
                copy_no = (max(self._records) + 1) if self._records else 1
                filename = f"copy-{copy_no:04d}.raw"
                dst = self.dir / filename
                plan = copies_mod.generate_copy_file(
                    master_path, dst, inspection, decision, copy_no
                )
                # 生成后立即独立复核一次 CRC/一致性，确保落盘副本可信
                report = copies_mod.verify_copy_file(dst)
                if not report["overall_valid"]:
                    raise gpt.GptError(
                        "COPY_VERIFY_FAILED",
                        f"副本 {copy_no} 重建后自检未通过：{report['consistency_problems']}",
                    )
                digest = copies_mod.sha256_file(dst)
                rec = CopyRecord(
                    copy_no=copy_no,
                    batch_id=batch_id,
                    filename=filename,
                    created_at=_now_iso(),
                    source_table=decision.source_kind,
                    mode=decision.mode,
                    size_bytes=inspection.size_bytes,
                    disk_guid=str(plan.disk_guid).upper(),
                    partitions=plan.meta_partitions(),
                    sha256=digest,
                )
                self._records[copy_no] = rec
                created.append(rec)
            self._persist()
        return batch_id, created
