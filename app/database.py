"""SQLite 持久化层。

三张表：
- segments      每个分段一行，诊断结果随读数一起更新，查询直接返回。
- readings      当前生效的中间读数，同一分段同一时刻只有一条（UPSERT）。
- readings_audit 只追加的原始报送/更正/拒收流水，任何记录都不删除。

readings_audit.seq 是显式排序号：运行期新写入的流水 seq 与其自增 id 相同；
为旧库补录的“漏报首报”取该分段最小 seq 再减 1，从而排在既有流水之前，
且不改动任何既有记录的 id 与内容。查询统一按 (seq, id) 排序。
"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from typing import Any, Iterator

DB_PATH = os.environ.get("YAW_DB_PATH", "/data/yaw.db")

_SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS segments (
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

CREATE TABLE IF NOT EXISTS readings (
    segment_id  TEXT NOT NULL,
    t           INTEGER NOT NULL,
    mod_angle   INTEGER NOT NULL CHECK (mod_angle >= 0 AND mod_angle < 360),
    updated_at  TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (segment_id, t),
    FOREIGN KEY (segment_id) REFERENCES segments(segment_id)
);

CREATE TABLE IF NOT EXISTS readings_audit (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    segment_id  TEXT NOT NULL,
    t           INTEGER,
    mod_angle   INTEGER,
    action      TEXT NOT NULL CHECK (action IN
                 ('initial', 'upsert', 'reject', 'segment_reject')),
    reason      TEXT,
    payload     TEXT NOT NULL,
    seq         INTEGER NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_audit_segment ON readings_audit(segment_id);
CREATE INDEX IF NOT EXISTS idx_readings_segment ON readings(segment_id);
"""


def get_db_path() -> str:
    return DB_PATH


def init_db(db_path: str | None = None) -> None:
    path = db_path or DB_PATH
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(_SCHEMA)
        _migrate_audit_seq(conn)
        _backfill_missing_initial(conn)
        conn.commit()
    finally:
        conn.close()


def _migrate_audit_seq(conn: sqlite3.Connection) -> None:
    """旧库没有 seq 列：补列并令既有流水 seq = id，保持原排序与原 id 不变。

    幂等：列已存在（含新库）时直接返回，绝不重排任何既有记录。
    """
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(readings_audit)")}
    if "seq" in columns:
        return
    conn.execute("ALTER TABLE readings_audit ADD COLUMN seq INTEGER")
    conn.execute("UPDATE readings_audit SET seq = id")


def _backfill_missing_initial(conn: sqlite3.Connection) -> None:
    """为旧库中“空读数首报却没有任何 initial 流水”的分段补录一条 initial。

    补录特征（与新路径保持一致）：
    - t/mod_angle 为 NULL，payload 为完整首报字段且 readings 为 []（JSON 字符串）；
    - seq 取该分段当前最小 seq 再减 1，稳定排在该分段所有既有流水之前；
    - created_at 取主档建段时间，查档可还原建段时间。
    幂等：已有任意 initial 流水的分段跳过，重启/重复执行不会补出多条；
    原本带逐点首报（每点一条 initial）的分段不受影响。
    """
    rows = conn.execute(
        "SELECT s.* FROM segments s "
        "WHERE NOT EXISTS ( "
        "    SELECT 1 FROM readings_audit a "
        "    WHERE a.segment_id = s.segment_id AND a.action = 'initial')"
    ).fetchall()
    for seg in rows:
        min_seq = conn.execute(
            "SELECT MIN(seq) AS m FROM readings_audit WHERE segment_id = ?",
            (seg["segment_id"],)).fetchone()["m"]
        seq = (min_seq - 1) if min_seq is not None else 1
        payload = {
            "segment_id": seg["segment_id"],
            "t_start": seg["t_start"],
            "t_end": seg["t_end"],
            "angle_start": seg["angle_start"],
            "angle_end": seg["angle_end"],
            "speed_limit": seg["speed_limit"],
            "readings": [],
        }
        conn.execute(
            "INSERT INTO readings_audit "
            "(segment_id, t, mod_angle, action, reason, payload, seq, created_at) "
            "VALUES (?, NULL, NULL, 'initial', NULL, ?, ?, ?)",
            (seg["segment_id"], json.dumps(payload, ensure_ascii=False),
             seq, seg["created_at"]))


@contextmanager
def get_conn(db_path: str | None = None) -> Iterator[sqlite3.Connection]:
    """请求级连接。

    HTTPException 属于“业务上预期的拒收”：其触发前写入的 reject 审计
    必须保留，因此提交；其余异常（含 sqlite3.Error）才回滚。
    """
    from fastapi import HTTPException

    conn = sqlite3.connect(db_path or DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    except HTTPException:
        conn.commit()
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_segment(conn: sqlite3.Connection, segment_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM segments WHERE segment_id = ?", (segment_id,)
    ).fetchone()


def list_segments(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute(
        "SELECT * FROM segments ORDER BY created_at, segment_id"))


def get_readings(conn: sqlite3.Connection,
                 segment_id: str) -> list[sqlite3.Row]:
    return list(conn.execute(
        "SELECT t, mod_angle, updated_at FROM readings "
        "WHERE segment_id = ? ORDER BY t", (segment_id,)))


def insert_audit(conn: sqlite3.Connection, *, segment_id: str,
                 t: int | None, mod_angle: int | None, action: str,
                 reason: str | None, payload: Any) -> None:
    cur = conn.execute(
        "INSERT INTO readings_audit "
        "(segment_id, t, mod_angle, action, reason, payload, seq) "
        "VALUES (?, ?, ?, ?, ?, ?, 0)",
        (segment_id, t, mod_angle, action, reason,
         json.dumps(payload, ensure_ascii=False)))
    # 运行期流水的排序号与自增 id 绑定：反复查档、重启后编号与顺序都不变。
    conn.execute(
        "UPDATE readings_audit SET seq = id WHERE id = ?",
        (cur.lastrowid,))


def segment_row_to_dict(row: sqlite3.Row) -> dict:
    data = dict(row)
    data["diagnosis"] = json.loads(data["diagnosis"])
    return data
