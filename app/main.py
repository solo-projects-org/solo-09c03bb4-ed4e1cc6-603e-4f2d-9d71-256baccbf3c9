"""FastAPI 入口：分段报送、成批补报/更正、排查查询。

设计要点
========
- 轨迹无解也留档：segment 与其诊断始终写入，diagnosis 随每次读数变更重算并持久化。
- 无效批次不触碰 readings/segments，仅向只追加的 readings_audit 写一条 reject。
- 查询直接返回持久化的 diagnosis，不重算、不重扫原始日志。
- 不提供任何删除接口；同一 (segment_id, t) 通过 UPSERT 只留一条。
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from . import database as db
from .schemas import BatchIn, SegmentIn
from .solver import solve_segment


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    title="风机偏航日志排查服务",
    description="分段偏航日志报送、成批更正与单点诊断（FastAPI + SQLite）",
    version="1.0.0",
    lifespan=lifespan,
)


@app.exception_handler(sqlite3.Error)
async def _sqlite_error_handler(_: Request, exc: sqlite3.Error) -> JSONResponse:
    return JSONResponse(status_code=500,
                        content={"error": "database_error", "detail": str(exc)})


@app.exception_handler(RequestValidationError)
async def _validation_handler(request: Request,
                              exc: RequestValidationError) -> JSONResponse:
    """校验失败（含批内同刻异值）统一 422；批次路由额外留 reject 审计。

    原档与诊断在任何情况下都不会被这类请求改动。
    """
    if request.method == "POST" and request.url.path.endswith("/readings"):
        segment_id = request.url.path.split("/")[2]
        try:
            with db.get_conn() as conn:
                if db.get_segment(conn, segment_id) is not None:
                    db.insert_audit(
                        conn, segment_id=segment_id, t=None, mod_angle=None,
                        action="reject",
                        reason="请求体校验失败，整批退回",
                        payload={"errors": jsonable_encoder(exc.errors()),
                                 "body": _safe_body(request)})
        except sqlite3.Error:
            pass  # 审计失败不影响校验响应
    return JSONResponse(
        status_code=422,
        content={"error": "validation_failed",
                 "detail": jsonable_encoder(exc.errors())},
    )


def _safe_body(request: Request) -> object:
    try:
        return request._body.decode("utf-8")  # type: ignore[attr-defined]
    except Exception:
        return None


def _recompute_and_persist(conn: sqlite3.Connection,
                           segment_row: sqlite3.Row) -> dict:
    """读取当前生效读数，重算诊断并持久化（诊断随读数一起更新）。"""
    rows = db.get_readings(conn, segment_row["segment_id"])
    readings = [(row["t"], row["mod_angle"]) for row in rows]
    diagnosis = solve_segment(
        t0=segment_row["t_start"],
        t1=segment_row["t_end"],
        angle0=segment_row["angle_start"],
        angle1=segment_row["angle_end"],
        speed_limit=segment_row["speed_limit"],
        readings=readings,
    )
    conn.execute(
        "UPDATE segments SET diagnosis = ?, "
        "updated_at = datetime('now') WHERE segment_id = ?",
        (json.dumps(diagnosis, ensure_ascii=False),
         segment_row["segment_id"]),
    )
    updated = db.get_segment(conn, segment_row["segment_id"])
    return db.segment_row_to_dict(updated)


def _reject(conn: sqlite3.Connection, segment_id: str, reason: str,
            payload: dict) -> None:
    """记录一次无效批次/报送；原档与诊断保持不变。"""
    db.insert_audit(conn, segment_id=segment_id, t=None, mod_angle=None,
                    action="reject", reason=reason, payload=payload)


# ---------------------------------------------------------------------
# 报送
# ---------------------------------------------------------------------
@app.post("/segments", status_code=201)
def create_segment(body: SegmentIn):
    with db.get_conn() as conn:
        if db.get_segment(conn, body.segment_id) is not None:
            raise HTTPException(
                status_code=409,
                detail=f"segment_id={body.segment_id} 已存在；"
                       f"中间读数请走 /segments/{{id}}/readings 批处理")
        payload = body.model_dump()
        diagnosis = solve_segment(
            t0=body.t_start, t1=body.t_end,
            angle0=body.angle_start, angle1=body.angle_end,
            speed_limit=body.speed_limit,
            readings=[(r.t, r.mod_angle) for r in body.readings],
        )
        # 主档、诊断、读数、首报流水在同一事务内写入；任一步失败整体回滚，
        # 不会留下没有流水的主档。
        conn.execute(
            "INSERT INTO segments (segment_id, t_start, t_end, angle_start, "
            "angle_end, speed_limit, diagnosis) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (body.segment_id, body.t_start, body.t_end, body.angle_start,
             body.angle_end, body.speed_limit,
             json.dumps(diagnosis, ensure_ascii=False)),
        )
        if body.readings:
            # 带逐点读数的首报：每个读数一条 initial（行为与旧版一致）。
            for r in body.readings:
                conn.execute(
                    "INSERT INTO readings (segment_id, t, mod_angle) "
                    "VALUES (?, ?, ?)",
                    (body.segment_id, r.t, r.mod_angle))
                db.insert_audit(conn, segment_id=body.segment_id, t=r.t,
                                mod_angle=r.mod_angle, action="initial",
                                reason=None, payload=payload)
        else:
            # 只带首尾实测的首报：同样留一条 initial，readings 为 []，
            # payload 仍为包含全部首报字段的 JSON 字符串。
            db.insert_audit(conn, segment_id=body.segment_id, t=None,
                            mod_angle=None, action="initial", reason=None,
                            payload=payload)
        segment = db.segment_row_to_dict(
            db.get_segment(conn, body.segment_id))
        segment["readings"] = [
            {"t": row["t"], "mod_angle": row["mod_angle"]}
            for row in db.get_readings(conn, body.segment_id)]
        return segment


@app.post("/segments/{segment_id}/readings")
def batch_readings(segment_id: str, body: BatchIn):
    """成批补报/更正中间读数：同刻 UPSERT 只留一条；冲突则整批退回。"""
    with db.get_conn() as conn:
        segment = db.get_segment(conn, segment_id)
        if segment is None:
            raise HTTPException(status_code=404,
                                detail=f"segment_id={segment_id} 不存在")
        payload = body.model_dump()

        # 窗口校验：任何一条越界，整批退回，原档和诊断不动。
        out_of_window = [
            r.t for r in body.readings
            if not (segment["t_start"] < r.t < segment["t_end"])
        ]
        if out_of_window:
            reason = (f"中间时刻 {out_of_window} 不在分段窗口 "
                      f"({segment['t_start']}, {segment['t_end']}) 内，整批退回")
            _reject(conn, segment_id, reason, payload)
            raise HTTPException(status_code=400, detail=reason)

        # UPSERT：同一 (segment_id, t) 只保留最新一条；无冲突则同值幂等。
        for r in body.readings:
            conn.execute(
                "INSERT INTO readings (segment_id, t, mod_angle) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT(segment_id, t) DO UPDATE SET "
                "mod_angle=excluded.mod_angle, updated_at=datetime('now')",
                (segment_id, r.t, r.mod_angle))
            db.insert_audit(conn, segment_id=segment_id, t=r.t,
                            mod_angle=r.mod_angle, action="upsert",
                            reason=None, payload=payload)

        updated = _recompute_and_persist(conn, segment)
        updated["readings"] = [
            {"t": row["t"], "mod_angle": row["mod_angle"]}
            for row in db.get_readings(conn, segment_id)]
        return updated


# ---------------------------------------------------------------------
# 排查查询（直接返回持久化诊断，不重算、不重扫原始日志）
# ---------------------------------------------------------------------
@app.get("/segments")
def query_segments():
    with db.get_conn() as conn:
        result = []
        for row in db.list_segments(conn):
            item = db.segment_row_to_dict(row)
            item["readings"] = [
                {"t": row2["t"], "mod_angle": row2["mod_angle"]}
                for row2 in db.get_readings(conn, row["segment_id"])]
            result.append(item)
        return {"segments": result, "count": len(result)}


@app.get("/segments/{segment_id}/diagnosis")
def get_diagnosis(segment_id: str):
    """排查接口：检修员先查哪几条读数，直接读库返回。"""
    with db.get_conn() as conn:
        segment = db.get_segment(conn, segment_id)
        if segment is None:
            raise HTTPException(status_code=404,
                                detail=f"segment_id={segment_id} 不存在")
        return {
            "segment_id": segment_id,
            "diagnosis": db.segment_row_to_dict(segment)["diagnosis"],
        }


@app.get("/segments/{segment_id}/audit")
def get_audit(segment_id: str):
    """只追加的报送/更正/拒收流水（原始日志留档，不删除）。"""
    with db.get_conn() as conn:
        if db.get_segment(conn, segment_id) is None:
            raise HTTPException(status_code=404,
                                detail=f"segment_id={segment_id} 不存在")
        rows = conn.execute(
            "SELECT id, t, mod_angle, action, reason, payload, created_at "
            "FROM readings_audit WHERE segment_id = ? ORDER BY seq, id",
            (segment_id,)).fetchall()
        return {"segment_id": segment_id, "entries": [dict(r) for r in rows]}


@app.get("/health")
def health():
    return {"status": "ok"}
