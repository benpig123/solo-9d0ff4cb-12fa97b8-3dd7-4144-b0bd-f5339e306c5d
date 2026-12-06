#!/usr/bin/env python3
"""构造裁决逻辑所需的故障母盘夹具（全部由样盘确定性变异而来）。

产物（默认输出到 --outdir）：

* ``sample-master.raw``            完好母盘（主备均有效且一致）
* ``bad-primary-header.raw``       主 GPT 头被改 1 字节 -> 主头 CRC32 失败，备份完好
* ``bad-primary-entries.raw``      主分区项数组被改 1 字节 -> 主数组 CRC32 失败，备份完好
* ``both-bad.raw``                 主头与备份头各损坏 -> 两份都坏
* ``inconsistent.raw``             两份都重新算好 CRC 仍各自有效，但备份数组中
                                   slot0 的 PARTUUID 被改 -> 都有效却不一致

用法：
    python scripts/make_fixtures.py --outdir /tmp/gpt-dr-live/fixtures
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from app import gpt  # noqa: E402
from app.sample import build_sample_master  # noqa: E402


def _write(path: Path, data: bytearray | bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(data))
    return path


def create_fixtures(outdir: str | Path, sample_size_mib: int = 32) -> dict:
    out = Path(outdir)
    out.mkdir(parents=True, exist_ok=True)

    good_path = out / "sample-master.raw"
    build_sample_master(good_path, size_mib=sample_size_mib)
    good = bytearray(good_path.read_bytes())
    inspection = gpt.inspect_disk_bytes(bytes(good))
    layout = inspection.layout
    assert layout is not None and inspection.primary.valid and inspection.backup.valid

    manifest: dict[str, dict] = {}

    # 1) 坏主表（主头单字节篡改，CRC 必然不匹配；备份表保持完好）
    p_header_off = layout.primary_header_lba * gpt.SECTOR_SIZE
    bad_p_hdr = bytearray(good)
    bad_p_hdr[p_header_off + 24] ^= 0xFF  # MyLBA 字段低字节
    p1 = _write(out / "bad-primary-header.raw", bad_p_hdr)
    insp = gpt.inspect_path(p1)
    manifest["bad-primary-header.raw"] = {
        "primary_valid": insp.primary.valid,
        "primary_reason": insp.primary.reason,
        "backup_valid": insp.backup.valid,
    }

    # 2) 坏主表分区项数组（改 slot0 类型 GUID 的一个字节，数组 CRC 失败）
    p_arr_off = layout.primary_entries_lba * gpt.SECTOR_SIZE
    bad_p_arr = bytearray(good)
    bad_p_arr[p_arr_off + 0 * gpt.PARTITION_ENTRY_SIZE + 1] ^= 0x01
    p2 = _write(out / "bad-primary-entries.raw", bad_p_arr)
    insp = gpt.inspect_path(p2)
    manifest["bad-primary-entries.raw"] = {
        "primary_valid": insp.primary.valid,
        "primary_reason": insp.primary.reason,
        "backup_valid": insp.backup.valid,
    }

    # 3) 两份都坏（主头、备头各篡改一字节）
    bad_both = bytearray(good)
    bad_both[p_header_off + 30] ^= 0xFF  # 主头 AlternateLBA 附近
    b_header_off = layout.backup_header_lba * gpt.SECTOR_SIZE
    bad_both[b_header_off + 24] ^= 0xFF  # 备头 MyLBA
    p3 = _write(out / "both-bad.raw", bad_both)
    insp = gpt.inspect_path(p3)
    manifest["both-bad.raw"] = {
        "primary_valid": insp.primary.valid,
        "primary_reason": insp.primary.reason,
        "backup_valid": insp.backup.valid,
        "backup_reason": insp.backup.reason,
    }

    # 4) 都有效却不一致：修改备份数组 slot0 的 UniquePartitionGUID，
    #    重算备份数组 CRC 与备份头 CRC，使备份表“自洽但与主表不同”
    incons = bytearray(good)
    b_arr_off = layout.backup_entries_lba * gpt.SECTOR_SIZE
    slot0_unique_off = b_arr_off + 0 * gpt.PARTITION_ENTRY_SIZE + 16
    fake_uuid = uuid.UUID("11111111-2222-3333-4444-555555555555")
    incons[slot0_unique_off : slot0_unique_off + 16] = gpt.uuid_to_gpt_guid(fake_uuid)
    new_array = bytes(incons[b_arr_off : b_arr_off + gpt.ENTRY_ARRAY_BYTES])
    new_array_crc = gpt.crc32_ieee(new_array)
    disk_guid = inspection.backup.header.disk_guid  # type: ignore[union-attr]
    new_b_header = gpt.build_header_sector("backup", layout, disk_guid, new_array_crc)
    bh_off = layout.backup_header_lba * gpt.SECTOR_SIZE
    incons[bh_off : bh_off + gpt.SECTOR_SIZE] = new_b_header
    p4 = _write(out / "inconsistent.raw", incons)
    insp = gpt.inspect_path(p4)
    try:
        decision = gpt.adjudicate(insp)
        adj = {"decision": "generate", "mode": decision.mode, "message": decision.message}
    except gpt.MasterRejected as exc:
        adj = {"decision": "refuse", "code": exc.code, "message": exc.message}
    manifest["inconsistent.raw"] = {
        "primary_valid": insp.primary.valid,
        "backup_valid": insp.backup.valid,
        "adjudication": adj,
    }

    # 5) 完好样盘的裁决
    manifest["sample-master.raw"] = {
        "primary_valid": inspection.primary.valid,
        "backup_valid": inspection.backup.valid,
        "adjudication": gpt.adjudicate(inspection).to_dict(),
    }

    report = {"outdir": str(out), "fixtures": manifest}
    (out / "manifest.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="构造 GPT 双表裁决故障夹具")
    parser.add_argument("--outdir", default="/tmp/gpt-dr-live/fixtures", help="夹具输出目录")
    parser.add_argument("--size-mib", type=int, default=32)
    args = parser.parse_args()
    report = create_fixtures(args.outdir, args.size_mib)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
