"""GPT（GUID Partition Table）核心：常量、CRC32、解析、校验、重建。

本项目对母盘/副本施加统一约束（题目要求）：

* 扇区大小固定 512 字节；
* 分区项数量固定 128；
* 每个分区项固定 128 字节（分区项数组共 16384 字节 = 32 扇区）。

GPT 磁盘布局（LBA 均以 512 字节扇区为单位）::

    LBA 0                保护 MBR（512B）
    LBA 1                主 GPT 头（512B）
    LBA 2 .. LBA 33      主分区项数组（128 * 128B）
    LBA 34 .. N-35       可用区域（分区数据）
    LBA N-34 .. N-2      备份分区项数组（32 扇区）
    LBA N-1              备份 GPT 头

其中 N = 总扇区数。所有 CRC 均为 IEEE CRC32（与 ``zlib.crc32`` 一致）：
GPT 头 CRC 计算时把头部偏移 16 处的 CRC 字段先置零，只覆盖 ``HeaderSize``(=92) 字节；
分区项数组 CRC 覆盖 128*128 字节的完整数组。
"""

from __future__ import annotations

import struct
import uuid
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

# ---------------------------------------------------------------------------
# 固定约束
# ---------------------------------------------------------------------------

SECTOR_SIZE = 512
GPT_SIGNATURE = b"EFI PART"
GPT_REVISION = 0x00010000  # GPT 1.0
GPT_HEADER_SIZE = 92
MAX_PARTITION_ENTRIES = 128
PARTITION_ENTRY_SIZE = 128
ENTRY_ARRAY_BYTES = MAX_PARTITION_ENTRIES * PARTITION_ENTRY_SIZE  # 16384
ENTRY_ARRAY_SECTORS = ENTRY_ARRAY_BYTES // SECTOR_SIZE  # 32

MBR_LBA = 0
PRIMARY_HEADER_LBA = 1
PRIMARY_ENTRIES_LBA = 2
FIRST_USABLE_LBA = PRIMARY_ENTRIES_LBA + ENTRY_ARRAY_SECTORS  # 34

# GPT 头内字段偏移（字节）
HEADER_SIGNATURE_OFFSET = 0
HEADER_CRC_OFFSET = 16
HEADER_MY_LBA_OFFSET = 24
HEADER_DISK_GUID_OFFSET = 56
HEADER_ENTRIES_LBA_OFFSET = 72
HEADER_NUM_ENTRIES_OFFSET = 80
HEADER_ENTRY_SIZE_OFFSET = 84
HEADER_ENTRIES_CRC_OFFSET = 88
# 磁盘 GUID 在整盘镜像中的绝对字节偏移（主头位于 LBA1）
PRIMARY_DISK_GUID_BYTE_OFFSET = (
    PRIMARY_HEADER_LBA * SECTOR_SIZE + HEADER_DISK_GUID_OFFSET
)  # 568

# 常见分区类型 GUID（仅用于样盘与文档）
GUID_BASIC_DATA = "EBD0A0A2-B9E5-4433-87C0-68B6B72699C7"  # Microsoft basic data
GUID_LINUX_FS = "0FC63DAF-8483-4772-8E79-3D69D8477DE4"  # Linux filesystem
GUID_EFI_SYSTEM = "C12A7328-F81F-11D2-BA4B-00A0C93EC93B"  # EFI System

# GPT 头结构（小端），按偏移排布，pack 后恰好 92 字节
HEADER_STRUCT = struct.Struct("<8sIIIIQQQQ16sQIII")
# 分区项结构：类型GUID(16) 唯一GUID(16) 起始LBA(Q) 结束LBA(Q) 属性(Q) 名称(72 UTF-16LE)
ENTRY_STRUCT = struct.Struct("<16s16sQQQ72s")

assert HEADER_STRUCT.size == GPT_HEADER_SIZE
assert ENTRY_STRUCT.size == PARTITION_ENTRY_SIZE


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------

class GptError(Exception):
    """GPT 处理基础异常，携带机器可读 code 与中文说明。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message

    def to_dict(self) -> dict:
        return {"code": self.code, "message": self.message}


class GptTableInvalid(GptError):
    """某一份 GPT 表（头 + 分区项数组）无效。"""


class MasterRejected(GptError):
    """母盘主备表裁决结果为拒绝生成。"""


# ---------------------------------------------------------------------------
# CRC / GUID 工具
# ---------------------------------------------------------------------------

def crc32_ieee(data: bytes) -> int:
    """GPT 使用的 CRC32（IEEE 802.3 / zlib 同多项式），返回无符号 32 位。"""
    return zlib.crc32(data) & 0xFFFFFFFF


def gpt_guid_to_uuid(raw: bytes) -> uuid.UUID:
    """把磁盘上的 GPT GUID（混合端序）转为标准 UUID。

    GPT 的 16 字节 GUID 中 Data1/Data2/Data3 为小端，Data4 为原始字节，
    正是 ``uuid.UUID(bytes_le=...)`` 的编码。
    """
    return uuid.UUID(bytes_le=raw)


def uuid_to_gpt_guid(value: uuid.UUID) -> bytes:
    """标准 UUID 转为 GPT 磁盘字节序。"""
    return value.bytes_le


def hex_u32(value: int) -> str:
    return f"0x{value:08X}"


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class DiskLayout:
    """由磁盘总字节数推导的 GPT 布局（全部扇区 512B）。"""

    size_bytes: int

    def __post_init__(self) -> None:
        if self.size_bytes <= 0 or self.size_bytes % SECTOR_SIZE != 0:
            raise GptError(
                "BAD_DISK_SIZE",
                f"RAW 镜像大小 {self.size_bytes} 不是 512 的整数倍，无法按 512 字节扇区处理",
            )
        total = self.size_bytes // SECTOR_SIZE
        # 至少要放下：MBR + 主头 + 32 个主项扇区 + 1 个可用扇区 + 32 个备项扇区 + 备头
        if total < 2 * ENTRY_ARRAY_SECTORS + 4:
            raise GptError(
                "DISK_TOO_SMALL",
                f"磁盘仅 {total} 扇区，不足以容纳 128 项 GPT（至少 68 扇区）",
            )
        object.__setattr__(self, "total_sectors", total)

    total_sectors: int = field(init=False)

    @property
    def primary_header_lba(self) -> int:
        return PRIMARY_HEADER_LBA

    @property
    def primary_entries_lba(self) -> int:
        return PRIMARY_ENTRIES_LBA

    @property
    def backup_entries_lba(self) -> int:
        # 备份项数组紧挨备份头之前，占 32 扇区
        return self.total_sectors - 1 - ENTRY_ARRAY_SECTORS

    @property
    def backup_header_lba(self) -> int:
        return self.total_sectors - 1

    @property
    def first_usable_lba(self) -> int:
        return FIRST_USABLE_LBA

    @property
    def last_usable_lba(self) -> int:
        return self.backup_entries_lba - 1


@dataclass
class PartitionEntry:
    """一个 128 字节 GPT 分区项的逻辑表示。"""

    type_guid: uuid.UUID
    unique_guid: uuid.UUID
    start_lba: int
    end_lba: int  # 闭区间
    attributes: int = 0
    name: str = ""
    slot: int = -1  # 在 128 项数组中的下标（0..127）

    @property
    def is_used(self) -> bool:
        return self.type_guid != uuid.UUID(int=0)

    @property
    def start_byte(self) -> int:
        return self.start_lba * SECTOR_SIZE

    @property
    def end_byte_exclusive(self) -> int:
        return (self.end_lba + 1) * SECTOR_SIZE

    @property
    def size_bytes(self) -> int:
        return self.end_byte_exclusive - self.start_byte

    @property
    def entry_byte_offset(self) -> int:
        """该分区项在整盘镜像中的字节偏移（主项数组固定从 LBA2 开始）。"""
        return PRIMARY_ENTRIES_LBA * SECTOR_SIZE + self.slot * PARTITION_ENTRY_SIZE

    @property
    def unique_guid_offset(self) -> int:
        """UniquePartitionGUID 字段（项内偏移 16）在整盘中的字节偏移。"""
        return self.entry_byte_offset + 16

    @property
    def type_guid_offset(self) -> int:
        return self.entry_byte_offset

    def to_bytes(self) -> bytes:
        name_field = self.name.encode("utf-16-le", errors="strict")[: 72]
        name_field = name_field.ljust(72, b"\x00")
        return ENTRY_STRUCT.pack(
            uuid_to_gpt_guid(self.type_guid),
            uuid_to_gpt_guid(self.unique_guid),
            self.start_lba,
            self.end_lba,
            self.attributes & 0xFFFFFFFFFFFFFFFF,
            name_field,
        )

    @classmethod
    def from_bytes(cls, raw: bytes, slot: int = -1) -> "PartitionEntry":
        if len(raw) != PARTITION_ENTRY_SIZE:
            raise GptTableInvalid(
                "ENTRY_SIZE_BAD", f"分区项长度应为 128 字节，实际 {len(raw)}"
            )
        type_raw, uniq_raw, start_lba, end_lba, attributes, name_raw = ENTRY_STRUCT.unpack(raw)
        # 名称为 UTF-16LE，以 NUL 终止；去掉尾部填充与终止符
        name = name_raw.decode("utf-16-le", errors="replace").rstrip("\x00")
        return cls(
            type_guid=gpt_guid_to_uuid(type_raw),
            unique_guid=gpt_guid_to_uuid(uniq_raw),
            start_lba=start_lba,
            end_lba=end_lba,
            attributes=attributes,
            name=name,
            slot=slot,
        )

    def to_meta(self) -> dict:
        return {
            "slot": self.slot,
            "name": self.name,
            "type_guid": str(self.type_guid).upper(),
            "unique_guid": str(self.unique_guid).upper(),
            "start_lba": self.start_lba,
            "end_lba": self.end_lba,
            "start_byte": self.start_byte,
            "end_byte_exclusive": self.end_byte_exclusive,
            "size_bytes": self.size_bytes,
            "attributes": self.attributes,
            "entry_byte_offset": self.entry_byte_offset,
            "type_guid_offset": self.type_guid_offset,
            "unique_guid_offset": self.unique_guid_offset,
            "payload_offset": self.start_byte,
            "payload_length": self.size_bytes,
        }


@dataclass
class GptHeader:
    """解析后的 GPT 头（含校验结果）。"""

    kind: str  # 'primary' | 'backup'
    revision: int
    header_size: int
    stored_header_crc: int
    computed_header_crc: int
    header_crc_ok: bool
    my_lba: int
    alternate_lba: int
    first_usable_lba: int
    last_usable_lba: int
    disk_guid: uuid.UUID
    entries_lba: int
    num_entries: int
    entry_size: int
    stored_entries_crc: int
    computed_entries_crc: int | None = None
    entries_crc_ok: bool | None = None
    raw_sector: bytes = field(repr=False, default=b"")

    def to_summary(self) -> dict:
        return {
            "kind": self.kind,
            "my_lba": self.my_lba,
            "alternate_lba": self.alternate_lba,
            "first_usable_lba": self.first_usable_lba,
            "last_usable_lba": self.last_usable_lba,
            "disk_guid": str(self.disk_guid).upper(),
            "partition_entry_lba": self.entries_lba,
            "number_of_partition_entries": self.num_entries,
            "size_of_partition_entry": self.entry_size,
            "header_crc32": hex_u32(self.stored_header_crc),
            "header_crc32_computed": hex_u32(self.computed_header_crc),
            "header_crc_ok": self.header_crc_ok,
            "entries_crc32": hex_u32(self.stored_entries_crc),
            "entries_crc32_computed": (
                hex_u32(self.computed_entries_crc)
                if self.computed_entries_crc is not None
                else None
            ),
            "entries_crc_ok": self.entries_crc_ok,
        }


@dataclass
class TableStatus:
    """一份主/备 GPT 表的体检结果。"""

    kind: str
    valid: bool
    reason: str | None = None
    code: str | None = None
    header: GptHeader | None = None
    entries: list[PartitionEntry] = field(default_factory=list)  # 仅已使用项，保留 slot
    entries_raw: bytes | None = None  # 完整 128 项数组（16384B）

    def summary(self) -> dict:
        return {
            "kind": self.kind,
            "valid": self.valid,
            "code": self.code,
            "reason": self.reason,
            "used_partition_count": len(self.entries),
            "header": self.header.to_summary() if self.header else None,
        }


@dataclass
class DiskInspection:
    """整块 RAW 母盘的双表体检结果。"""

    size_bytes: int
    layout: DiskLayout | None
    primary: TableStatus
    backup: TableStatus
    warnings: list[str] = field(default_factory=list)

    def source_status(self, kind: str) -> TableStatus:
        return self.primary if kind == "primary" else self.backup

    def all_partitions(self) -> list[PartitionEntry]:
        """优先返回有效表中的分区（裁决前用于展示）。"""
        if self.primary.valid:
            return self.primary.entries
        if self.backup.valid:
            return self.backup.entries
        return []


@dataclass
class Decision:
    """主备裁决结论。"""

    source_kind: str  # 'primary' | 'backup'
    mode: str  # 'both-consistent' | 'primary-only' | 'backup-only'
    message: str

    def to_dict(self) -> dict:
        return {
            "decision": "generate",
            "source_table": self.source_kind,
            "mode": self.mode,
            "message": self.message,
        }


# ---------------------------------------------------------------------------
# 解析与校验
# ---------------------------------------------------------------------------

def _read_sector(data: bytes, lba: int) -> bytes:
    off = lba * SECTOR_SIZE
    return data[off : off + SECTOR_SIZE]


def parse_header_sector(
    sector: bytes,
    kind: str,
    layout: DiskLayout,
) -> GptHeader:
    """解析并全面校验一个 GPT 头扇区（不含分区项数组 CRC）。

    任何不符合约束/CRC 不符都抛 ``GptTableInvalid``。
    """
    expected_my = layout.primary_header_lba if kind == "primary" else layout.backup_header_lba
    expected_alt = layout.backup_header_lba if kind == "primary" else layout.primary_header_lba
    expected_entries_lba = (
        layout.primary_entries_lba if kind == "primary" else layout.backup_entries_lba
    )

    if len(sector) < GPT_HEADER_SIZE:
        raise GptTableInvalid(
            "HEADER_SHORT",
            f"{kind} GPT 头扇区仅 {len(sector)} 字节，不足 {GPT_HEADER_SIZE} 字节",
        )

    (
        parsed_signature,
        revision,
        header_size,
        stored_header_crc,
        _reserved,
        my_lba,
        alternate_lba,
        first_usable_lba,
        last_usable_lba,
        disk_guid_raw,
        entries_lba,
        num_entries,
        entry_size,
        stored_entries_crc,
    ) = HEADER_STRUCT.unpack(sector[: HEADER_STRUCT.size])

    if parsed_signature != GPT_SIGNATURE:
        shown = parsed_signature.hex(" ") if parsed_signature else "<空>"
        raise GptTableInvalid(
            "BAD_SIGNATURE",
            f"{kind} GPT 头签名错误：期望 {GPT_SIGNATURE!r}（EFI PART），实际 {shown!r}",
        )

    if (revision & 0xFFFF0000) != (GPT_REVISION & 0xFFFF0000):
        raise GptTableInvalid(
            "BAD_REVISION", f"不支持的 GPT 版本 revision={revision:#010x}（期望 0x00010000）"
        )
    if header_size != GPT_HEADER_SIZE:
        raise GptTableInvalid(
            "BAD_HEADER_SIZE",
            f"HeaderSize={header_size}，本服务固定按 {GPT_HEADER_SIZE} 字节处理",
        )

    # 头 CRC：CRC 字段清零后对前 HeaderSize 字节计算
    zeroed = bytearray(sector[:GPT_HEADER_SIZE])
    zeroed[16:20] = b"\x00\x00\x00\x00"
    computed_header_crc = crc32_ieee(bytes(zeroed))
    header_crc_ok = computed_header_crc == stored_header_crc
    if not header_crc_ok:
        raise GptTableInvalid(
            "HEADER_CRC_MISMATCH",
            f"{kind} GPT 头 CRC32 校验失败：存储 {hex_u32(stored_header_crc)}，"
            f"实算 {hex_u32(computed_header_crc)}（头部可能被损坏或篡改）",
        )

    if my_lba != expected_my:
        raise GptTableInvalid(
            "HEADER_LBA_MISMATCH",
            f"{kind} 头 MyLBA={my_lba}，与该表应在的 LBA {expected_my} 不符",
        )
    if alternate_lba != expected_alt:
        raise GptTableInvalid(
            "ALTERNATE_LBA_MISMATCH",
            f"{kind} 头 AlternateLBA={alternate_lba}，期望对端头位置 {expected_alt}",
        )
    if entries_lba != expected_entries_lba:
        raise GptTableInvalid(
            "ENTRIES_LBA_MISMATCH",
            f"{kind} 头 PartitionEntryLBA={entries_lba}，期望 {expected_entries_lba}",
        )
    if num_entries != MAX_PARTITION_ENTRIES:
        raise GptTableInvalid(
            "BAD_ENTRY_COUNT",
            f"NumberOfPartitionEntries={num_entries}，本服务限定 {MAX_PARTITION_ENTRIES}",
        )
    if entry_size != PARTITION_ENTRY_SIZE:
        raise GptTableInvalid(
            "BAD_ENTRY_SIZE",
            f"SizeOfPartitionEntry={entry_size}，本服务限定 {PARTITION_ENTRY_SIZE}",
        )
    if first_usable_lba != layout.first_usable_lba:
        raise GptTableInvalid(
            "BAD_FIRST_USABLE",
            f"FirstUsableLBA={first_usable_lba}，按固定布局应为 {layout.first_usable_lba}",
        )
    if last_usable_lba != layout.last_usable_lba:
        raise GptTableInvalid(
            "BAD_LAST_USABLE",
            f"LastUsableLBA={last_usable_lba}，按磁盘大小应为 {layout.last_usable_lba}",
        )

    return GptHeader(
        kind=kind,
        revision=revision,
        header_size=header_size,
        stored_header_crc=stored_header_crc,
        computed_header_crc=computed_header_crc,
        header_crc_ok=True,
        my_lba=my_lba,
        alternate_lba=alternate_lba,
        first_usable_lba=first_usable_lba,
        last_usable_lba=last_usable_lba,
        disk_guid=gpt_guid_to_uuid(disk_guid_raw),
        entries_lba=entries_lba,
        num_entries=num_entries,
        entry_size=entry_size,
        stored_entries_crc=stored_entries_crc,
        raw_sector=bytes(sector),
    )


def _parse_entry_array(array: bytes) -> list[PartitionEntry]:
    entries: list[PartitionEntry] = []
    for slot in range(MAX_PARTITION_ENTRIES):
        raw = array[slot * PARTITION_ENTRY_SIZE : (slot + 1) * PARTITION_ENTRY_SIZE]
        if len(raw) != PARTITION_ENTRY_SIZE:
            raise GptTableInvalid(
                "ENTRY_ARRAY_SHORT",
                f"分区项数组在 slot {slot} 处不足 128 字节",
            )
        if raw == b"\x00" * PARTITION_ENTRY_SIZE:
            continue  # 未使用项
        entry = PartitionEntry.from_bytes(raw, slot=slot)
        if entry.type_guid == uuid.UUID(int=0):
            continue
        if entry.end_lba < entry.start_lba:
            raise GptTableInvalid(
                "BAD_PARTITION_RANGE",
                f"slot {slot}（{entry.name or entry.type_guid}）EndLBA={entry.end_lba} "
                f"小于 StartLBA={entry.start_lba}",
            )
        entries.append(entry)
    return entries


def inspect_table_bytes(data: bytes, kind: str, layout: DiskLayout) -> TableStatus:
    """体检一份表；任何损坏都转成 ``valid=False`` 的状态而不是抛出。"""
    header_lba = layout.primary_header_lba if kind == "primary" else layout.backup_header_lba
    entries_lba = layout.primary_entries_lba if kind == "primary" else layout.backup_entries_lba
    label = "主表" if kind == "primary" else "备份表"

    try:
        hsector = _read_sector(data, header_lba)
        header = parse_header_sector(hsector, kind, layout)

        array = data[
            entries_lba * SECTOR_SIZE : entries_lba * SECTOR_SIZE + ENTRY_ARRAY_BYTES
        ]
        if len(array) != ENTRY_ARRAY_BYTES:
            raise GptTableInvalid(
                "ENTRY_ARRAY_SHORT",
                f"{label}分区项数组读取到 {len(array)} 字节，应为 {ENTRY_ARRAY_BYTES}",
            )

        computed_array_crc = crc32_ieee(array)
        header.computed_entries_crc = computed_array_crc
        header.entries_crc_ok = computed_array_crc == header.stored_entries_crc
        if not header.entries_crc_ok:
            raise GptTableInvalid(
                "ENTRIES_CRC_MISMATCH",
                f"{label}分区项数组 CRC32 校验失败：存储 {hex_u32(header.stored_entries_crc)}，"
                f"实算 {hex_u32(computed_array_crc)}（分区项被损坏或与头记录不符）",
            )

        entries = _parse_entry_array(array)

        # 分区范围必须落在可用区间内
        for e in entries:
            if e.start_lba < layout.first_usable_lba or e.end_lba > layout.last_usable_lba:
                raise GptTableInvalid(
                    "PARTITION_OUT_OF_BOUNDS",
                    f"{label} slot {e.slot}（{e.name or str(e.type_guid)}）范围 "
                    f"LBA {e.start_lba}..{e.end_lba} 超出可用区间 "
                    f"{layout.first_usable_lba}..{layout.last_usable_lba}",
                )

        return TableStatus(
            kind=kind, valid=True, header=header, entries=entries, entries_raw=array
        )
    except GptTableInvalid as exc:
        return TableStatus(
            kind=kind, valid=False, code=exc.code, reason=f"{label}无效：{exc.message}"
        )
    except Exception as exc:  # 防御性：解析期任何意外都视为该表无效并给出原因
        return TableStatus(
            kind=kind,
            valid=False,
            code="PARSE_ERROR",
            reason=f"{label}解析异常：{type(exc).__name__}: {exc}",
        )


def inspect_disk_bytes(data: bytes) -> DiskInspection:
    """对整块 RAW 镜像字节做双表体检。"""
    try:
        layout = DiskLayout(len(data))
    except GptError as exc:
        bad = TableStatus(
            kind="primary", valid=False, code=exc.code, reason=f"主表无法体检：{exc.message}"
        )
        bad_b = TableStatus(
            kind="backup", valid=False, code=exc.code, reason=f"备份表无法体检：{exc.message}"
        )
        return DiskInspection(len(data), None, bad, bad_b)

    primary = inspect_table_bytes(data, "primary", layout)
    backup = inspect_table_bytes(data, "backup", layout)

    warnings: list[str] = []
    for status in (primary, backup):
        if status.valid:
            es = sorted(status.entries, key=lambda e: e.start_lba)
            for a, b in zip(es, es[1:]):
                if b.start_lba <= a.end_lba:
                    warnings.append(
                        f"{status.kind} 表中 slot {a.slot} 与 slot {b.slot} 的分区 LBA 范围重叠"
                    )
    return DiskInspection(len(data), layout, primary, backup, warnings)


def inspect_path(path: str | Path) -> DiskInspection:
    """只读取必要扇区来体检磁盘文件（母盘始终以只读方式打开）。"""
    p = Path(path)
    size = p.stat().st_size
    with open(p, "rb") as fh:
        return inspect_file_object(fh, size)


def inspect_file_object(fh, size: int) -> DiskInspection:
    """对一个已打开的二进制文件对象做双表体检（只 seek/read 四个必要扇区组）。

    调用方可以让 ``fh`` 指向一个被固定的打开句柄（例如收件文件 ``os.open`` 后
    保持的 fd），从而保证体检的是某一时刻钉住的同一份 inode 镜像，
    不会因为路径上的同名文件被原子替换而读到另一份。
    """
    try:
        layout = DiskLayout(size)
    except GptError as exc:
        bad = TableStatus(
            kind="primary", valid=False, code=exc.code, reason=f"主表无法体检：{exc.message}"
        )
        bad_b = TableStatus(
            kind="backup", valid=False, code=exc.code, reason=f"备份表无法体检：{exc.message}"
        )
        return DiskInspection(size, None, bad, bad_b)

    def read_at(lba: int, n: int) -> bytes:
        fh.seek(lba * SECTOR_SIZE)
        return fh.read(n)

    data_primary_hdr = read_at(layout.primary_header_lba, SECTOR_SIZE)
    data_primary_arr = read_at(layout.primary_entries_lba, ENTRY_ARRAY_BYTES)
    data_backup_hdr = read_at(layout.backup_header_lba, SECTOR_SIZE)
    data_backup_arr = read_at(layout.backup_entries_lba, ENTRY_ARRAY_BYTES)

    # 复用基于字节片段的校验逻辑：拼出每表所需的最小上下文不便于复用，
    # 这里直接用“整盘片段”方式构造仅含相关区域的检查器。
    primary = _inspect_from_parts(
        "primary", layout, data_primary_hdr, data_primary_arr, read_at
    )
    backup = _inspect_from_parts(
        "backup", layout, data_backup_hdr, data_backup_arr, read_at
    )
    warnings: list[str] = []
    for status in (primary, backup):
        if status.valid:
            es = sorted(status.entries, key=lambda e: e.start_lba)
            for a, b in zip(es, es[1:]):
                if b.start_lba <= a.end_lba:
                    warnings.append(
                        f"{status.kind} 表中 slot {a.slot} 与 slot {b.slot} 的分区 LBA 范围重叠"
                    )
    return DiskInspection(size, layout, primary, backup, warnings)


def _inspect_from_parts(
    kind: str,
    layout: DiskLayout,
    header_sector: bytes,
    array: bytes,
    read_at,
) -> TableStatus:
    label = "主表" if kind == "primary" else "备份表"
    try:
        header = parse_header_sector(header_sector, kind, layout)
        if len(array) != ENTRY_ARRAY_BYTES:
            raise GptTableInvalid(
                "ENTRY_ARRAY_SHORT",
                f"{label}分区项数组读取到 {len(array)} 字节，应为 {ENTRY_ARRAY_BYTES}",
            )
        computed_array_crc = crc32_ieee(array)
        header.computed_entries_crc = computed_array_crc
        header.entries_crc_ok = computed_array_crc == header.stored_entries_crc
        if not header.entries_crc_ok:
            raise GptTableInvalid(
                "ENTRIES_CRC_MISMATCH",
                f"{label}分区项数组 CRC32 校验失败：存储 {hex_u32(header.stored_entries_crc)}，"
                f"实算 {hex_u32(computed_array_crc)}（分区项被损坏或与头记录不符）",
            )
        entries = _parse_entry_array(array)
        for e in entries:
            if e.start_lba < layout.first_usable_lba or e.end_lba > layout.last_usable_lba:
                raise GptTableInvalid(
                    "PARTITION_OUT_OF_BOUNDS",
                    f"{label} slot {e.slot}（{e.name or str(e.type_guid)}）范围 "
                    f"LBA {e.start_lba}..{e.end_lba} 超出可用区间 "
                    f"{layout.first_usable_lba}..{layout.last_usable_lba}",
                )
        return TableStatus(kind=kind, valid=True, header=header, entries=entries, entries_raw=array)
    except GptTableInvalid as exc:
        return TableStatus(kind=kind, valid=False, code=exc.code, reason=f"{label}无效：{exc.message}")
    except Exception as exc:  # noqa: BLE001
        return TableStatus(
            kind=kind,
            valid=False,
            code="PARSE_ERROR",
            reason=f"{label}解析异常：{type(exc).__name__}: {exc}",
        )


# ---------------------------------------------------------------------------
# 主备裁决
# ---------------------------------------------------------------------------

def compare_consistency(primary: TableStatus, backup: TableStatus) -> list[str]:
    """两份都有效时，比较它们是否描述同一份 GPT。返回不一致说明列表（空=一致）。"""
    problems: list[str] = []

    ph, bh = primary.header, backup.header
    assert ph is not None and bh is not None

    if ph.disk_guid != bh.disk_guid:
        problems.append(
            f"磁盘 GUID 不一致：主表 {ph.disk_guid} vs 备份表 {bh.disk_guid}"
        )
    if ph.first_usable_lba != bh.first_usable_lba or ph.last_usable_lba != bh.last_usable_lba:
        problems.append(
            f"可用 LBA 区间不一致：主表 [{ph.first_usable_lba}..{ph.last_usable_lba}] "
            f"vs 备份表 [{bh.first_usable_lba}..{bh.last_usable_lba}]"
        )
    if ph.num_entries != bh.num_entries or ph.entry_size != bh.entry_size:
        problems.append("分区项数量/项大小约束不一致")

    pa, ba = primary.entries_raw, backup.entries_raw
    if pa is None or ba is None:
        problems.append("分区项数组缺失，无法比较")
        return problems
    if pa == ba:
        return problems

    # 定位第一处字节差异，并映射到 slot / 字段，便于值班员理解
    first_diff = next(i for i, (x, y) in enumerate(zip(pa, ba)) if x != y)
    slot = first_diff // PARTITION_ENTRY_SIZE
    in_entry = first_diff % PARTITION_ENTRY_SIZE
    field_name = _entry_field_name(in_entry)
    problems.append(
        f"分区项数组内容不一致：首个差异位于数组字节偏移 {first_diff}"
        f"（slot {slot} 分区项内偏移 {in_entry}，字段 {field_name}）；"
        f"主备数组并非同一份副本，不能任选其一重建"
    )
    # 再统计差异字节数，给出规模概念
    diff_count = sum(1 for x, y in zip(pa, ba) if x != y)
    problems.append(f"两份分区项数组共有 {diff_count} 个字节不同")
    return problems


def _entry_field_name(offset_in_entry: int) -> str:
    if offset_in_entry < 16:
        return "PartitionTypeGUID（分区类型 GUID）"
    if offset_in_entry < 32:
        return "UniquePartitionGUID（分区唯一 GUID/PARTUUID）"
    if offset_in_entry < 40:
        return "StartingLBA（起始扇区）"
    if offset_in_entry < 48:
        return "EndingLBA（结束扇区）"
    if offset_in_entry < 56:
        return "Attributes（属性）"
    return "PartitionName（分区名 UTF-16LE）"


def adjudicate(inspection: DiskInspection) -> Decision:
    """按题目规则裁决母盘主备表，返回重建来源；不可接受则抛 ``MasterRejected``。"""
    p, b = inspection.primary, inspection.backup

    if not p.valid and not b.valid:
        raise MasterRejected(
            "BOTH_TABLES_BAD",
            "主 GPT 表与备份 GPT 表均无效（均未通过签名/结构/CRC32 校验），"
            "没有任何一份可用的分区表，拒绝生成副本。",
        )
    if p.valid and b.valid:
        problems = compare_consistency(p, b)
        if problems:
            raise MasterRejected(
                "TABLES_INCONSISTENT",
                "主备两份 GPT 表都通过了 CRC32 校验，但内容相互不一致；"
                "为避免擅自选择错误表，拒绝生成副本。" + "".join(f"\n  - {x}" for x in problems),
            )
        return Decision(
            source_kind="primary",
            mode="both-consistent",
            message=(
                "主表与备份表均有效且分区项数组逐字节一致；以主表为来源，"
                "为每个副本重新分配磁盘 GUID 与各分区 PARTUUID，并重算主备 CRC。"
            ),
        )
    if p.valid:
        return Decision(
            source_kind="primary",
            mode="primary-only",
            message=(
                f"仅主 GPT 表有效（{b.reason}）；"
                "按规则以主表重建，重新生成备份表，并为副本更换全部 GUID。"
            ),
        )
    return Decision(
        source_kind="backup",
        mode="backup-only",
        message=(
            f"仅备份 GPT 表有效（{p.reason}）；"
            "按规则以备份表重建主表，并重写主备 GPT 与 CRC，同时为副本更换全部 GUID。"
        ),
    )


# ---------------------------------------------------------------------------
# 重建 / 构建
# ---------------------------------------------------------------------------

def build_protective_mbr(total_sectors: int) -> bytes:
    """构造标准保护性 MBR（LBA0）：单个 0xEE 分区项覆盖整个 GPT 磁盘。"""
    mbr = bytearray(SECTOR_SIZE)
    entry = bytearray(16)
    entry[0] = 0x00  # 非可引导
    entry[1:4] = b"\x00\x01\x00"  # 起始 CHS（LBA1 的规范占位）
    entry[4] = 0xEE  # GPT Protective
    entry[5:8] = b"\xFF\xFF\xFF"  # 结束 CHS 占位
    struct.pack_into("<I", entry, 8, 1)  # 起始 LBA = 1
    struct.pack_into("<I", entry, 12, min(total_sectors - 1, 0xFFFFFFFF))
    mbr[446:462] = entry
    mbr[510:512] = b"\x55\xAA"
    return bytes(mbr)


def build_header_sector(
    kind: str,
    layout: DiskLayout,
    disk_guid: uuid.UUID,
    entries_crc32: int,
) -> bytes:
    """构建一个 512 字节 GPT 头扇区（CRC 已正确计算）。"""
    if kind == "primary":
        my_lba, alt_lba, entries_lba = (
            layout.primary_header_lba,
            layout.backup_header_lba,
            layout.primary_entries_lba,
        )
    elif kind == "backup":
        my_lba, alt_lba, entries_lba = (
            layout.backup_header_lba,
            layout.primary_header_lba,
            layout.backup_entries_lba,
        )
    else:
        raise GptError("BAD_KIND", f"未知表类型 {kind!r}")

    head = bytearray(SECTOR_SIZE)
    head[0:GPT_HEADER_SIZE] = HEADER_STRUCT.pack(
        GPT_SIGNATURE,
        GPT_REVISION,
        GPT_HEADER_SIZE,
        0,  # header CRC 占位，稍后计算
        0,  # reserved
        my_lba,
        alt_lba,
        layout.first_usable_lba,
        layout.last_usable_lba,
        uuid_to_gpt_guid(disk_guid),
        entries_lba,
        MAX_PARTITION_ENTRIES,
        PARTITION_ENTRY_SIZE,
        entries_crc32,
    )
    crc = crc32_ieee(bytes(head[:GPT_HEADER_SIZE]))  # CRC 字段当前为 0
    struct.pack_into("<I", head, 16, crc)
    return bytes(head)


def build_entry_array(slots: Sequence[PartitionEntry | None]) -> bytes:
    """把 128 个槽位（None 表示未使用）序列化为 16384 字节数组。"""
    if len(slots) != MAX_PARTITION_ENTRIES:
        raise GptError(
            "BAD_SLOT_COUNT", f"分区项槽位数必须为 {MAX_PARTITION_ENTRIES}，实际 {len(slots)}"
        )
    parts: list[bytes] = []
    for slot, entry in enumerate(slots):
        if entry is None:
            parts.append(b"\x00" * PARTITION_ENTRY_SIZE)
        else:
            if entry.slot != slot:
                raise GptError(
                    "SLOT_MISMATCH", f"槽位 {slot} 上的分区项 slot={entry.slot}"
                )
            parts.append(entry.to_bytes())
    array = b"".join(parts)
    assert len(array) == ENTRY_ARRAY_BYTES
    return array


def apply_gpt_regions(
    image: bytearray,
    layout: DiskLayout,
    *,
    mbr: bytes,
    primary_header: bytes,
    entry_array: bytes,
    backup_header: bytes,
) -> None:
    """把重建后的 MBR / 主备头 / 主备数组写入整盘 bytearray（就地修改）。"""
    if len(image) != layout.size_bytes:
        raise GptError("SIZE_MISMATCH", "镜像长度与布局不一致")
    image[MBR_LBA * SECTOR_SIZE : MBR_LBA * SECTOR_SIZE + SECTOR_SIZE] = mbr
    p_off = layout.primary_header_lba * SECTOR_SIZE
    image[p_off : p_off + SECTOR_SIZE] = primary_header
    pe_off = layout.primary_entries_lba * SECTOR_SIZE
    image[pe_off : pe_off + ENTRY_ARRAY_BYTES] = entry_array
    be_off = layout.backup_entries_lba * SECTOR_SIZE
    image[be_off : be_off + ENTRY_ARRAY_BYTES] = entry_array
    bh_off = layout.backup_header_lba * SECTOR_SIZE
    image[bh_off : bh_off + SECTOR_SIZE] = backup_header


def write_gpt_regions_to_file(
    fh,
    layout: DiskLayout,
    *,
    mbr: bytes,
    primary_header: bytes,
    entry_array: bytes,
    backup_header: bytes,
) -> None:
    """在已完整拷贝母盘内容的目标文件上，定点覆盖 GPT 区域。"""

    def write_at(offset: int, payload: bytes) -> None:
        fh.seek(offset)
        written = fh.write(payload)
        if written != len(payload):
            raise GptError("WRITE_SHORT", f"写入 {len(payload)} 字节仅完成 {written}")

    write_at(MBR_LBA * SECTOR_SIZE, mbr)
    write_at(layout.primary_header_lba * SECTOR_SIZE, primary_header)
    write_at(layout.primary_entries_lba * SECTOR_SIZE, entry_array)
    write_at(layout.backup_entries_lba * SECTOR_SIZE, entry_array)
    write_at(layout.backup_header_lba * SECTOR_SIZE, backup_header)
    fh.flush()
