"""生成随服务交付的演示用 RAW 母盘（确定性内容，便于 /docs 演示与自动核对）。

样盘为 32 MiB、512B 扇区、128 项/128B 项的标准 GPT，含 3 个带可读标记的分区：

* slot 0 ``灾备主数据``   Microsoft 基本数据，1 MiB 起，8 MiB；
* slot 1 ``DR-LOG-01``    Linux 文件系统，12 MiB 起，4 MiB；
* slot 2 ``归档副本``     Microsoft 基本数据，20 MiB 起，4 MiB。

每个分区内部写入可识别的文本标记与确定性伪随机填充，因此分段读取
（``/range``）与整盘下载（``/download``）的重叠字节可以逐字节比对。
"""

from __future__ import annotations

import random
import uuid
from dataclasses import dataclass
from pathlib import Path

from . import gpt

SAMPLE_SIZE_MIB = 32
SAMPLE_DISK_GUID_NAMESPACE = "gpt-dr-copy-service/sample-master/disk"


@dataclass(frozen=True)
class SamplePartitionSpec:
    slot: int
    name: str
    type_guid: str
    start_mib: int
    size_mib: int
    seed: int

    @property
    def start_lba(self) -> int:
        return self.start_mib * 1024 * 1024 // gpt.SECTOR_SIZE

    @property
    def sectors(self) -> int:
        return self.size_mib * 1024 * 1024 // gpt.SECTOR_SIZE

    @property
    def end_lba(self) -> int:
        return self.start_lba + self.sectors - 1


SAMPLE_PARTITIONS: list[SamplePartitionSpec] = [
    SamplePartitionSpec(
        slot=0,
        name="灾备主数据",
        type_guid=gpt.GUID_BASIC_DATA,
        start_mib=1,
        size_mib=8,
        seed=0x51A70001,
    ),
    SamplePartitionSpec(
        slot=1,
        name="DR-LOG-01",
        type_guid=gpt.GUID_LINUX_FS,
        start_mib=12,
        size_mib=4,
        seed=0x51A70002,
    ),
    SamplePartitionSpec(
        slot=2,
        name="归档副本",
        type_guid=gpt.GUID_BASIC_DATA,
        start_mib=20,
        size_mib=4,
        seed=0x51A70003,
    ),
]


def sample_disk_guid() -> uuid.UUID:
    return uuid.uuid5(uuid.NAMESPACE_DNS, SAMPLE_DISK_GUID_NAMESPACE)


def sample_partition_unique_guid(spec: SamplePartitionSpec) -> uuid.UUID:
    return uuid.uuid5(uuid.NAMESPACE_DNS, f"{SAMPLE_DISK_GUID_NAMESPACE}/p{spec.slot}")


def _fill_partition_payload(image: bytearray, spec: SamplePartitionSpec, index: int) -> None:
    start = spec.start_lba * gpt.SECTOR_SIZE
    end = (spec.end_lba + 1) * gpt.SECTOR_SIZE
    rng = random.Random(spec.seed)

    # 分区起始标记扇区：写明母盘、分区编号、名称、类型、LBA 范围
    header = (
        "GPT-DR-SAMPLE/v1\n"
        f"master=sample-master.raw\n"
        f"partition_index={index}\n"
        f"slot={spec.slot}\n"
        f"name={spec.name}\n"
        f"type_guid={spec.type_guid}\n"
        f"start_lba={spec.start_lba}\n"
        f"end_lba={spec.end_lba}\n"
        f"size_bytes={end - start}\n"
        "note=这是灾备副本服务的演示母盘，分区内容在各副本中保持不变\n"
    ).encode("utf-8")
    if len(header) > gpt.SECTOR_SIZE:
        raise RuntimeError("样盘分区头标记超过 512 字节")
    image[start : start + gpt.SECTOR_SIZE] = header.ljust(gpt.SECTOR_SIZE, b"\x00")

    # 每 4KiB 一个块：块首写块标记，其余用确定性字节填充
    block = 4096
    pos = start + gpt.SECTOR_SIZE
    block_index = 0
    while pos + block <= end:
        marker = (
            f"[SAMPLE-BLOCK] p={index} slot={spec.slot} block={block_index} "
            f"lba={pos // gpt.SECTOR_SIZE} magic=DRCOPY-BLOCK\n"
        ).encode("utf-8")
        chunk = bytearray(rng.randbytes(block))
        chunk[0 : len(marker)] = marker
        image[pos : pos + block] = chunk
        pos += block
        block_index += 1

    if pos < end:
        image[pos:end] = rng.randbytes(end - pos)

    # 分区末尾标记扇区
    tail = (
        f"[SAMPLE-END] partition_index={index} slot={spec.slot} "
        f"end_lba={spec.end_lba} magic=DRCOPY-END\n"
    ).encode("utf-8")
    tail_off = end - gpt.SECTOR_SIZE
    image[tail_off : tail_off + len(tail)] = tail


def build_sample_master(path: str | Path, size_mib: int = SAMPLE_SIZE_MIB) -> dict:
    """在 ``path`` 生成确定性样盘 RAW，并返回摘要信息。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    size_bytes = size_mib * 1024 * 1024
    layout = gpt.DiskLayout(size_bytes)
    image = bytearray(size_bytes)

    slots: list[gpt.PartitionEntry | None] = [None] * gpt.MAX_PARTITION_ENTRIES
    for index, spec in enumerate(SAMPLE_PARTITIONS):
        entry = gpt.PartitionEntry(
            type_guid=uuid.UUID(spec.type_guid),
            unique_guid=sample_partition_unique_guid(spec),
            start_lba=spec.start_lba,
            end_lba=spec.end_lba,
            attributes=0,
            name=spec.name,
            slot=spec.slot,
        )
        slots[spec.slot] = entry
        _fill_partition_payload(image, spec, index)

    entry_array = gpt.build_entry_array(slots)
    array_crc = gpt.crc32_ieee(entry_array)
    disk_guid = sample_disk_guid()
    mbr = gpt.build_protective_mbr(layout.total_sectors)
    primary_header = gpt.build_header_sector("primary", layout, disk_guid, array_crc)
    backup_header = gpt.build_header_sector("backup", layout, disk_guid, array_crc)
    gpt.apply_gpt_regions(
        image,
        layout,
        mbr=mbr,
        primary_header=primary_header,
        entry_array=entry_array,
        backup_header=backup_header,
    )

    # 原子落盘：先写临时文件再替换，避免半截样盘
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(bytes(image))
    tmp.replace(path)

    return {
        "path": str(path),
        "size_bytes": size_bytes,
        "size_mib": size_mib,
        "total_sectors": layout.total_sectors,
        "disk_guid": str(disk_guid).upper(),
        "partitions": [e.to_meta() for e in slots if e is not None],
    }


if __name__ == "__main__":  # pragma: no cover - 手工脚本入口
    import argparse
    import json

    parser = argparse.ArgumentParser(description="生成 GPT 灾备副本服务的演示样盘 RAW")
    parser.add_argument("--path", default=str(Path(__file__).resolve().parent.parent / "data" / "sample-master.raw"))
    parser.add_argument("--size-mib", type=int, default=SAMPLE_SIZE_MIB)
    args = parser.parse_args()
    info = build_sample_master(args.path, args.size_mib)
    print(json.dumps(info, ensure_ascii=False, indent=2))
