"""首报流水修复的专项测试。

覆盖：
- 只带首尾实测（readings=[]）的首报也留一条 initial，payload 为 JSON 字符串、
  含全部首报字段且 readings 为 []；
- 首报流水与主档/诊断/读数同事务，流水写失败则不留主档；
- 补回的首报排在后续流水前，反复查档/重启编号不变，且不会补出多条；
- 旧 SQLite 库（无 seq 列、缺 initial）启动迁移后可查回漏报首报与建段时间，
  即使后来已补报读数；
- 原本带逐点首报的分段照旧，既有流水编号/内容/相对顺序不变。
"""
import json
import os
import sqlite3
import tempfile

import pytest

from app import database as db
from app.main import app
from fastapi.testclient import TestClient


def _empty_segment(seg_id):
    return {
        "segment_id": seg_id, "t_start": 0, "t_end": 60,
        "angle_start": 0, "angle_end": 10, "speed_limit": 60,
        "readings": [],
    }


def test_empty_readings_initial_gets_one_audit_entry(client):
    r = client.post("/segments", json=_empty_segment("seg-empty-1"))
    assert r.status_code == 201
    entries = client.get(
        "/segments/seg-empty-1/audit").json()["entries"]
    assert len(entries) == 1
    entry = entries[0]
    assert entry["action"] == "initial"
    assert entry["t"] is None
    assert entry["mod_angle"] is None
    # payload 仍是 JSON 字符串（不是对象），包含全部首报字段，readings 为 []
    assert isinstance(entry["payload"], str)
    payload = json.loads(entry["payload"])
    assert payload == {
        "segment_id": "seg-empty-1",
        "t_start": 0, "t_end": 60,
        "angle_start": 0, "angle_end": 10,
        "speed_limit": 60, "readings": [],
    }


def test_empty_initial_ranks_before_later_entries_and_id_is_stable(client):
    client.post("/segments", json=_empty_segment("seg-empty-2"))
    client.post("/segments/seg-empty-2/readings",
                json={"readings": [{"t": 30, "mod_angle": 5}]})
    client.post("/segments/seg-empty-2/readings",
                json={"readings": [{"t": 45, "mod_angle": 7}]})

    def ids_in_order():
        entries = client.get(
            "/segments/seg-empty-2/audit").json()["entries"]
        return [(e["id"], e["action"], e["t"]) for e in entries]

    first = ids_in_order()
    assert [a for _, a, _ in first] == ["initial", "upsert", "upsert"]
    assert first[0][1] == "initial" and first[0][2] is None
    initial_id = first[0][0]
    # 反复查档编号与顺序不变
    assert ids_in_order() == first

    # 重启（重新跑初始化/迁移）后编号、顺序仍不变，也不会补出第二条 initial
    db.init_db()
    second = ids_in_order()
    assert second == first
    assert second[0][0] == initial_id
    assert sum(1 for _, a, _ in second if a == "initial") == 1


def test_audit_write_failure_rolls_back_segment(client, monkeypatch):
    calls = {"n": 0}
    real_insert_audit = db.insert_audit

    def flaky_insert_audit(conn, **kwargs):
        calls["n"] += 1
        raise sqlite3.Error("audit disk full")

    monkeypatch.setattr(db, "insert_audit", flaky_insert_audit)
    # 空读数首报：主档插入后、流水写入时失败 → 500 且不留主档/读数
    r = client.post("/segments", json=_empty_segment("seg-atomic-empty"))
    assert r.status_code == 500
    with db.get_conn() as conn:
        assert db.get_segment(conn, "seg-atomic-empty") is None
        n = conn.execute(
            "SELECT COUNT(*) c FROM readings_audit WHERE segment_id=?",
            ("seg-atomic-empty",)).fetchone()["c"]
        assert n == 0
    assert calls["n"] == 1

    monkeypatch.setattr(db, "insert_audit", real_insert_audit)
    # 带读数首报同样要求原子性
    def flaky_second(conn, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise sqlite3.Error("audit disk full")

    monkeypatch.setattr(db, "insert_audit", flaky_second)
    body = _empty_segment("seg-atomic-mid")
    body["readings"] = [{"t": 20, "mod_angle": 1}, {"t": 40, "mod_angle": 2}]
    r2 = client.post("/segments", json=body)
    assert r2.status_code == 500
    with db.get_conn() as conn:
        assert db.get_segment(conn, "seg-atomic-mid") is None
        n = conn.execute(
            "SELECT COUNT(*) c FROM readings WHERE segment_id=?",
            ("seg-atomic-mid",)).fetchone()["c"]
        assert n == 0


def test_legacy_sqlite_db_backfills_missing_initial_and_preserves_history():
    legacy_dir = tempfile.mkdtemp(prefix="yaw-legacy-")
    legacy_path = os.path.join(legacy_dir, "legacy.db")

    # 手工造一个“旧版”库：readings_audit 没有 seq 列。
    conn = sqlite3.connect(legacy_path)
    conn.executescript(
        """
        CREATE TABLE segments (
            segment_id   TEXT PRIMARY KEY,
            t_start      INTEGER NOT NULL,
            t_end        INTEGER NOT NULL,
            angle_start  INTEGER NOT NULL,
            angle_end    INTEGER NOT NULL,
            speed_limit  INTEGER NOT NULL,
            diagnosis    TEXT NOT NULL,
            created_at   TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at   TEXT NOT NULL DEFAULT (datetime('now'))
        );
        CREATE TABLE readings (
            segment_id  TEXT NOT NULL,
            t           INTEGER NOT NULL,
            mod_angle   INTEGER NOT NULL CHECK (mod_angle >= 0 AND mod_angle < 360),
            updated_at  TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (segment_id, t)
        );
        CREATE TABLE readings_audit (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            segment_id  TEXT NOT NULL,
            t           INTEGER,
            mod_angle   INTEGER,
            action      TEXT NOT NULL,
            reason      TEXT,
            payload     TEXT NOT NULL,
            created_at  TEXT NOT NULL DEFAULT (datetime('now'))
        );
        """
    )
    # 旧版 A：空读数首报（漏 initial），后来补报过读数，只有 upsert 流水
    conn.execute(
        "INSERT INTO segments (segment_id, t_start, t_end, angle_start, "
        "angle_end, speed_limit, diagnosis, created_at) "
        "VALUES ('legacy-A', 0, 60, 0, 10, 60, '{}', '2026-01-02 03:04:05')")
    conn.execute(
        "INSERT INTO readings (segment_id, t, mod_angle) "
        "VALUES ('legacy-A', 30, 5)")
    conn.execute(
        "INSERT INTO readings_audit (segment_id, t, mod_angle, action, payload) "
        "VALUES ('legacy-A', 30, 5, 'upsert', '{\"readings\":[{\"t\":30}]}')")
    # 旧版 B：原本带逐点首报，每个读数一条 initial——必须照旧不动
    conn.execute(
        "INSERT INTO segments (segment_id, t_start, t_end, angle_start, "
        "angle_end, speed_limit, diagnosis) "
        "VALUES ('legacy-B', 0, 60, 0, 10, 60, '{}')")
    conn.execute(
        "INSERT INTO readings_audit (segment_id, t, mod_angle, action, payload) "
        "VALUES ('legacy-B', 20, 1, 'initial', '{\"readings\":[{\"t\":20}]}')")
    conn.execute(
        "INSERT INTO readings_audit (segment_id, t, mod_angle, action, payload) "
        "VALUES ('legacy-B', 40, 2, 'initial', '{\"readings\":[{\"t\":40}]}')")
    conn.commit()
    conn.close()

    # 启动迁移
    db.init_db(legacy_path)
    conn = sqlite3.connect(legacy_path)
    conn.row_factory = sqlite3.Row

    cols = {r["name"] for r in conn.execute("PRAGMA table_info(readings_audit)")}
    assert "seq" in cols

    rows_a = conn.execute(
        "SELECT * FROM readings_audit WHERE segment_id='legacy-A' "
        "ORDER BY seq, id").fetchall()
    # 补回的首报排在补报 upsert 前，且只有一条
    assert [r["action"] for r in rows_a] == ["initial", "upsert"]
    backfill = rows_a[0]
    assert backfill["t"] is None and backfill["mod_angle"] is None
    payload = json.loads(backfill["payload"])
    assert payload["readings"] == []
    assert payload["segment_id"] == "legacy-A"
    assert payload["t_start"] == 0 and payload["speed_limit"] == 60
    # 建段时间随补录条可查回
    assert backfill["created_at"] == "2026-01-02 03:04:05"
    # 既有 upsert 的 id/内容不动
    assert rows_a[1]["id"] == 1 and rows_a[1]["t"] == 30
    assert rows_a[1]["mod_angle"] == 5

    rows_b = conn.execute(
        "SELECT * FROM readings_audit WHERE segment_id='legacy-B' "
        "ORDER BY seq, id").fetchall()
    assert [r["action"] for r in rows_b] == ["initial", "initial"]
    assert [r["id"] for r in rows_b] == [2, 3]  # 既有编号不变
    assert [r["t"] for r in rows_b] == [20, 40]  # 内容与相对顺序不变

    # 再迁移一次：幂等，不补出第二条
    db.init_db(legacy_path)
    n_a = conn.execute(
        "SELECT COUNT(*) c FROM readings_audit "
        "WHERE segment_id='legacy-A' AND action='initial'").fetchone()["c"]
    n_b = conn.execute(
        "SELECT COUNT(*) c FROM readings_audit "
        "WHERE segment_id='legacy-B'").fetchone()["c"]
    assert n_a == 1 and n_b == 2
    conn.close()

    # 通过 API 也能查回漏报首报，且排在最前
    old_path = db.DB_PATH
    try:
        db.DB_PATH = legacy_path
        with TestClient(app) as c:
            entries = c.get("/segments/legacy-A/audit").json()["entries"]
            assert entries[0]["action"] == "initial"
            assert json.loads(entries[0]["payload"])["readings"] == []
            assert entries[1]["action"] == "upsert"
    finally:
        db.DB_PATH = old_path


def test_pointwise_initial_segment_unchanged(client):
    body = _empty_segment("seg-pointwise")
    body["readings"] = [{"t": 20, "mod_angle": 1}, {"t": 40, "mod_angle": 2}]
    assert client.post("/segments", json=body).status_code == 201
    entries = client.get(
        "/segments/seg-pointwise/audit").json()["entries"]
    assert [e["action"] for e in entries] == ["initial", "initial"]
    assert [(e["t"], e["mod_angle"]) for e in entries] == [(20, 1), (40, 2)]
    for e in entries:
        payload = json.loads(e["payload"])
        assert payload["readings"] == body["readings"]
