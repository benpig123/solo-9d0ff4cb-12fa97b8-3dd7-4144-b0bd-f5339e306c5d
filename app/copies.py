"""副本生成：为每份副本分配全新磁盘 GUID 与分区 PARTUUID，重建主备 GPT。

分区的类型 GUID、LBA 位置、属性、名称以及分区内容（整盘逐字节拷贝）全部保留；
只有 GPT 结构区（LBA0 MBR、LBA1 主头、LBA2..33 主项数组、尾部备项数组/备头）
被重建覆盖。
"""

from __future__ import annotations

import hashlib
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path

from . import gpt


@dataclass
class CopyPlan:
    copy_no: int
    source_kind: str
    disk_guid: uuid.UUID
    slots: list[gpt.PartitionEntry | None]  # 128 槽，已换好新的唯一 GUID
    partitions: list[gpt.PartitionEntry]

    def meta_partitions(self) -> list[dict]:
        return [e.to_meta() for e in self.partitions]


def plan_copy(
    inspection: gpt.DiskInspection,
    decision: gpt.Decision,
    copy_no: int,
    *,
    disk_guid: uuid.UUID | None = None,
    guid_factory=uuid.uuid4,
) -> CopyPlan:
    """根据裁决选定的源表，制定某一副本的新 GUID 方案（不触碰镜像内容）。"""
    if inspection.layout is None:
        raise gpt.GptError("NO_LAYOUT", "母盘布局不可用，无法制定副本方案")
    source = inspection.source_status(decision.source_kind)
    if not source.valid:
        raise gpt.GptError(
            "SOURCE_INVALID", f"裁决来源表 {decision.source_kind} 并不有效，不能生成"
        )

    new_disk_guid = disk_guid or guid_factory()
    slots: list[gpt.PartitionEntry | None] = [None] * gpt.MAX_PARTITION_ENTRIES
    new_partitions: list[gpt.PartitionEntry] = []
    for entry in source.entries:
        # 仅更换“分区唯一 GUID（PARTUUID）”；类型/位置/属性/名称原样保留
        rebuilt = gpt.PartitionEntry(
            type_guid=entry.type_guid,
            unique_guid=guid_factory(),
            start_lba=entry.start_lba,
            end_lba=entry.end_lba,
            attributes=entry.attributes,
            name=entry.name,
            slot=entry.slot,
        )
        slots[entry.slot] = rebuilt
        new_partitions.append(rebuilt)

    new_partitions.sort(key=lambda e: e.slot)
    return CopyPlan(
        copy_no=copy_no,
        source_kind=decision.source_kind,
        disk_guid=new_disk_guid,
        slots=slots,
        partitions=new_partitions,
    )


def build_regions(plan: CopyPlan, layout: gpt.DiskLayout) -> dict[str, bytes]:
    """由方案生成五块待写入的 GPT 区域字节。"""
    entry_array = gpt.build_entry_array(plan.slots)
    array_crc = gpt.crc32_ieee(entry_array)
    return {
        "mbr": gpt.build_protective_mbr(layout.total_sectors),
        "primary_header": gpt.build_header_sector("primary", layout, plan.disk_guid, array_crc),
        "entry_array": entry_array,
        "backup_header": gpt.build_header_sector("backup", layout, plan.disk_guid, array_crc),
    }


def build_copy_bytes(
    master_bytes: bytes,
    inspection: gpt.DiskInspection,
    decision: gpt.Decision,
    copy_no: int,
    *,
    disk_guid: uuid.UUID | None = None,
    guid_factory=uuid.uuid4,
) -> tuple[bytes, CopyPlan]:
    """在内存中构建整盘副本（主要用于单元测试与小规模校验）。"""
    if inspection.layout is None:
        inspection = gpt.inspect_disk_bytes(master_bytes)
    layout = inspection.layout
    assert layout is not None
    plan = plan_copy(
        inspection, decision, copy_no, disk_guid=disk_guid, guid_factory=guid_factory
    )
    regions = build_regions(plan, layout)
    image = bytearray(master_bytes)
    gpt.apply_gpt_regions(image, layout, **regions)
    return bytes(image), plan


def generate_copy_file(
    master_path: str | Path,
    dst_path: str | Path,
    inspection: gpt.DiskInspection,
    decision: gpt.Decision,
    copy_no: int,
    *,
    chunk_size: int = 1024 * 1024,
) -> CopyPlan:
    """流式把只读母盘逐字节拷贝到目标文件，再定点重建 GPT 区域。

    母盘以 ``rb`` 打开（Linux 下即 O_RDONLY 语义），全程不写母盘；
    分区数据区与任何间隙字节都随整盘拷贝原样保留。
    """
    master_path = Path(master_path)
    dst_path = Path(dst_path)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    if inspection.layout is None:
        raise gpt.GptError("NO_LAYOUT", "母盘布局不可用")
    layout = inspection.layout
    plan = plan_copy(inspection, decision, copy_no)
    regions = build_regions(plan, layout)

    # 1) 整盘流式复制（保留全部原始字节，包括分区内容与空闲间隙）
    with open(master_path, "rb") as src, open(dst_path, "wb") as dst:
        shutil.copyfileobj(src, dst, length=chunk_size)
        dst.flush()

    # 2) 覆盖重建 GPT 结构区
    with open(dst_path, "r+b") as fh:
        gpt.write_gpt_regions_to_file(fh, layout, **regions)

    # 3) 同步元数据并返回方案（调用方随后可做独立校验）
    return plan


def sha256_file(path: str | Path, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def verify_copy_file(path: str | Path) -> dict:
    """重新解析一份已生成副本，核验主备 CRC 与相互一致性，返回结构化报告。"""
    inspection = gpt.inspect_path(path)
    p, b = inspection.primary, inspection.backup
    consistent = True
    problems: list[str] = []
    if p.valid and b.valid:
        problems = gpt.compare_consistency(p, b)
        consistent = not problems
    elif p.valid != b.valid:
        consistent = False
        problems.append("主备表有效性不一致（一份有效、一份无效）")
    else:
        consistent = False
        problems.append("主备表均无效")

    overall = bool(p.valid and b.valid and consistent)
    return {
        "path": str(path),
        "size_bytes": inspection.size_bytes,
        "overall_valid": overall,
        "primary": p.summary(),
        "backup": b.summary(),
        "arrays_identical": p.entries_raw == b.entries_raw if p.entries_raw and b.entries_raw else False,
        "consistency_problems": problems,
        "warnings": inspection.warnings,
        "partitions": [e.to_meta() for e in inspection.all_partitions()],
    }
