"""FastAPI 路由层测试：TestClient 覆盖生成、分段读取、下载/Range 重叠、拒绝路径。"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import gpt
from app.config import Settings
from app.main import create_app
from app.sample import build_sample_master
from scripts.make_fixtures import create_fixtures


def make_client(tmp_path: Path, master: Path, store: Path, **over) -> TestClient:
    cfg = Settings(
        master_raw_path=master,
        master_explicit=True,
        copy_store_dir=store,
        max_range_bytes=64 * 1024 * 1024,
        max_batch=over.get("max_batch", 16),
        max_total_copies=100,
        host="127.0.0.1",
        port=0,
    )
    app = create_app(cfg)
    client = TestClient(app)
    client.__enter__()
    return client


@pytest.fixture()
def good_env(tmp_path):
    master = tmp_path / "sample-master.raw"
    build_sample_master(master)
    store = tmp_path / "copies"
    client = make_client(tmp_path, master, store)
    yield client, master, store
    client.__exit__(None, None, None)


@pytest.fixture()
def fixture_env(tmp_path):
    fxdir = tmp_path / "fixtures"
    create_fixtures(fxdir)
    return fxdir


def test_health_and_docs(good_env):
    client, _, _ = good_env
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"
    assert r.json()["constraints"]["max_partition_entries"] == 128
    assert client.get("/docs").status_code == 200
    assert client.get("/openapi.json").status_code == 200


def test_master_adjudication(good_env):
    client, master, _ = good_env
    r = client.get("/api/v1/master")
    assert r.status_code == 200
    data = r.json()
    assert data["adjudication"]["decision"] == "generate"
    assert data["adjudication"]["mode"] == "both-consistent"
    assert len(data["partitions"]) == 3
    assert data["master"]["primary"]["valid"] is True
    assert data["master"]["backup"]["valid"] is True


def test_create_two_copies_and_metadata(good_env):
    client, _, _ = good_env
    r = client.post("/api/v1/copies", json={"count": 2})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["count"] == 2
    nos = [c["copy_no"] for c in body["copies"]]
    assert nos == [1, 2]
    c1, c2 = body["copies"]
    assert c1["disk_guid"] != c2["disk_guid"]
    g1 = [p["unique_guid"] for p in c1["partitions"]]
    g2 = [p["unique_guid"] for p in c2["partitions"]]
    assert len(set(g1)) == 3 and len(set(g2)) == 3
    assert set(g1).isdisjoint(set(g2))
    # 类型/位置/名称保留
    master = client.get("/api/v1/master").json()["partitions"]
    m_by_slot = {p["slot"]: p for p in master}
    for c in (c1, c2):
        for p in c["partitions"]:
            m = m_by_slot[p["slot"]]
            assert p["type_guid"] == m["type_guid"]
            assert p["start_lba"] == m["start_lba"]
            assert p["end_lba"] == m["end_lba"]
            assert p["name"] == m["name"]

    lst = client.get("/api/v1/copies").json()
    assert lst["count"] == 2
    assert client.get("/api/v1/copies/1").json()["disk_guid"] == c1["disk_guid"]
    assert client.get("/api/v1/copies/99").status_code == 404


def test_range_read_guid_matches_metadata_and_download_overlap(good_env):
    client, master, store = good_env
    created = client.post("/api/v1/copies", json={"count": 2}).json()["copies"]
    c1, c2 = created

    # 1) 读副本 #1 的磁盘 GUID 字段（主头 LBA1 内偏移 56 => 整盘偏移 568，len=16）
    r = client.get("/api/v1/copies/1/range", params={"offset": gpt.PRIMARY_DISK_GUID_BYTE_OFFSET, "length": 16})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/octet-stream")
    assert r.headers["x-copy-no"] == "1"
    assert r.headers["content-range"] == "bytes 568-583/33554432"
    assert gpt.gpt_guid_to_uuid(r.content) == __import__("uuid").UUID(c1["disk_guid"])
    assert r.headers["x-sha256"] == hashlib.sha256(r.content).hexdigest()

    # 2) 读每个分区的 PARTUUID 字段，与元数据逐一核对（两份副本都测）
    for c in (c1, c2):
        for p in c["partitions"]:
            rr = client.get(
                f"/api/v1/copies/{c['copy_no']}/range",
                params={"offset": p["unique_guid_offset"], "length": 16},
            )
            assert rr.status_code == 200
            assert str(gpt.gpt_guid_to_uuid(rr.content)).upper() == p["unique_guid"]

    # 3) 分区内容首扇区：两份副本彼此一致，且与母盘同区间一致
    for p in c1["partitions"]:
        a = client.get("/api/v1/copies/1/range", params={"offset": p["payload_offset"], "length": 512}).content
        b = client.get("/api/v1/copies/2/range", params={"offset": p["payload_offset"], "length": 512}).content
        assert a == b
        mslice = master.read_bytes()[p["payload_offset"] : p["payload_offset"] + 512]
        assert a == mslice
        assert a.startswith(b"GPT-DR-SAMPLE")

    # 4) 分段读取与整盘下载的重叠字节一致（全量下载后切片比对）
    dl1 = client.get("/api/v1/copies/1/download")
    assert dl1.status_code == 200
    assert dl1.headers["content-disposition"].startswith("attachment")
    full1 = dl1.content
    assert len(full1) == c1["size_bytes"]
    for offset, length in [(0, 512), (56, 16), (1024 + 0 * 128 + 16, 16), (2048 * 512 + 123, 4096)]:
        seg = client.get("/api/v1/copies/1/range", params={"offset": offset, "length": length}).content
        assert full1[offset : offset + length] == seg

    # 5) 下载端点的 HTTP Range（206）与分段端点一致
    rr = client.get("/api/v1/copies/2/download", headers={"Range": "bytes=1000-1015"})
    assert rr.status_code == 206
    assert rr.headers["content-range"] == "bytes 1000-1015/33554432"
    seg = client.get("/api/v1/copies/2/range", params={"offset": 1000, "length": 16}).content
    assert rr.content == seg

    # 6) 落盘文件 SHA256 与注册表一致
    assert hashlib.sha256((store / c1["filename"]).read_bytes()).hexdigest() == c1["sha256"]


def test_range_validation_errors(good_env):
    client, _, _ = good_env
    client.post("/api/v1/copies", json={"count": 1})
    assert client.get("/api/v1/copies/1/range", params={"offset": 999_999_999, "length": 16}).status_code == 400
    assert client.get("/api/v1/copies/1/range", params={"offset": 0, "length": 999_999_999}).status_code == 400
    assert client.get("/api/v1/copies/1/range", params={"offset": 33554400, "length": 1000}).status_code == 400
    assert client.get("/api/v1/copies/1/range", params={"offset": -1, "length": 16}).status_code == 422


def test_verify_endpoint(good_env):
    client, _, _ = good_env
    client.post("/api/v1/copies", json={"count": 1})
    r = client.get("/api/v1/copies/1/verify")
    assert r.status_code == 200
    d = r.json()
    assert d["overall_valid"] is True
    assert d["arrays_identical"] is True
    assert d["primary"]["valid"] and d["backup"]["valid"]


def test_count_limit(good_env):
    client, _, _ = good_env
    r = client.post("/api/v1/copies", json={"count": 17})
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "COUNT_TOO_LARGE"


# ---------------------------------------------------------------------------
# 故障母盘通过 HTTP 的行为
# ---------------------------------------------------------------------------

def test_bad_primary_http_recovery(fixture_env, tmp_path):
    master = fixture_env / "bad-primary-header.raw"
    store = tmp_path / "copies-badp"
    client = make_client(tmp_path, master, store)
    try:
        m = client.get("/api/v1/master").json()
        assert m["master"]["primary"]["valid"] is False
        assert m["master"]["primary"]["code"] == "HEADER_CRC_MISMATCH"
        assert m["master"]["backup"]["valid"] is True
        assert m["adjudication"]["decision"] == "generate"
        assert m["adjudication"]["mode"] == "backup-only"

        r = client.post("/api/v1/copies", json={"count": 2})
        assert r.status_code == 201, r.text
        copies = r.json()["copies"]
        assert [c["copy_no"] for c in copies] == [1, 2]
        for c in copies:
            v = client.get(f"/api/v1/copies/{c['copy_no']}/verify").json()
            assert v["overall_valid"] is True
            assert v["primary"]["valid"] and v["backup"]["valid"]
        # 分段读取新 PARTUUID 可核对
        c1 = copies[0]
        p0 = c1["partitions"][0]
        rr = client.get(f"/api/v1/copies/1/range", params={"offset": p0["unique_guid_offset"], "length": 16})
        assert str(gpt.gpt_guid_to_uuid(rr.content)).upper() == p0["unique_guid"]
    finally:
        client.__exit__(None, None, None)


def test_both_bad_http_refused(fixture_env, tmp_path):
    master = fixture_env / "both-bad.raw"
    store = tmp_path / "copies-bothbad"
    client = make_client(tmp_path, master, store)
    try:
        m = client.get("/api/v1/master").json()
        assert m["adjudication"]["decision"] == "refuse"
        assert m["adjudication"]["code"] == "BOTH_TABLES_BAD"
        assert m["adjudication"]["primary_reason"]
        assert m["adjudication"]["backup_reason"]
        r = client.post("/api/v1/copies", json={"count": 2})
        assert r.status_code == 409
        detail = r.json()["detail"]
        assert detail["code"] == "BOTH_TABLES_BAD"
        assert "均无效" in detail["message"]
        assert client.get("/api/v1/copies").json()["count"] == 0
    finally:
        client.__exit__(None, None, None)


def test_inconsistent_http_refused(fixture_env, tmp_path):
    master = fixture_env / "inconsistent.raw"
    store = tmp_path / "copies-incons"
    client = make_client(tmp_path, master, store)
    try:
        m = client.get("/api/v1/master").json()
        assert m["master"]["primary"]["valid"] is True
        assert m["master"]["backup"]["valid"] is True
        assert m["adjudication"]["decision"] == "refuse"
        assert m["adjudication"]["code"] == "TABLES_INCONSISTENT"
        assert "UniquePartitionGUID" in m["adjudication"]["message"]
        r = client.post("/api/v1/copies", json={"count": 1})
        assert r.status_code == 409
        assert r.json()["detail"]["code"] == "TABLES_INCONSISTENT"
        assert client.get("/api/v1/copies").json()["count"] == 0
    finally:
        client.__exit__(None, None, None)


def test_missing_master_503(tmp_path):
    cfg = Settings(
        master_raw_path=tmp_path / "nope.raw",
        master_explicit=True,
        copy_store_dir=tmp_path / "store",
        max_range_bytes=1024, max_batch=4, max_total_copies=10,
        host="x", port=0,
    )
    client = TestClient(create_app(cfg))
    client.__enter__()
    try:
        assert client.get("/api/v1/master").status_code == 503
        assert client.post("/api/v1/copies", json={"count": 1}).status_code == 503
    finally:
        client.__exit__(None, None, None)
