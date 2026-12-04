"""API 端到端测试：报送、成批更正、无效批次退回、诊断查询、留档。"""
from app import database as db


def _segment(seg_id, feasible=False, bad=False):
    if bad:
        # 首尾直连 0→180 / 60s，限速 60°/min（预算 60°），无解且无单点
        return {
            "segment_id": seg_id, "t_start": 0, "t_end": 60,
            "angle_start": 0, "angle_end": 180, "speed_limit": 60,
            "readings": [{"t": 30, "mod_angle": 10}],
        }
    if feasible:
        # 60s 间隔预算 90°，真值 10→100→190→280
        return {
            "segment_id": seg_id, "t_start": 0, "t_end": 180,
            "angle_start": 10, "angle_end": 280, "speed_limit": 90,
            "readings": [{"t": 60, "mod_angle": 100},
                         {"t": 120, "mod_angle": 190}],
        }
    # 单点可解释：t=120 的 30° 是坏点（真值 180°），60s 间隔预算恰好 90°
    # 真值轨迹 0(t0) → 90(t60) → 180(t120) → 270(t180)
    return {
        "segment_id": seg_id, "t_start": 0, "t_end": 180,
        "angle_start": 0, "angle_end": 270, "speed_limit": 90,
        "readings": [{"t": 60, "mod_angle": 90},
                     {"t": 120, "mod_angle": 30}],
    }


def test_create_consistent_segment_and_query(client):
    r = client.post("/segments", json=_segment("seg-ok", feasible=True))
    assert r.status_code == 201
    body = r.json()
    assert body["diagnosis"]["feasible"] is True
    assert body["diagnosis"]["status"] == "consistent"
    assert len(body["readings"]) == 2

    r2 = client.get("/segments/seg-ok/diagnosis")
    assert r2.status_code == 200
    assert r2.json()["diagnosis"]["status"] == "consistent"


def test_create_infeasible_segment_is_archived(client):
    r = client.post("/segments", json=_segment("seg-bad", bad=True))
    assert r.status_code == 201
    body = r.json()
    assert body["diagnosis"]["feasible"] is False
    assert body["diagnosis"]["status"] == "no_single_point"
    # 无解也留档
    r2 = client.get("/segments/seg-bad/diagnosis")
    assert r2.json()["diagnosis"]["status"] == "no_single_point"


def test_single_point_diagnosis(client):
    r = client.post("/segments", json=_segment("seg-sp"))
    body = r.json()
    assert body["diagnosis"]["feasible"] is False
    assert body["diagnosis"]["status"] == "single_point"
    # 坏点时刻 120 必须在候选里
    assert 120 in body["diagnosis"]["candidates"]


def test_batch_upsert_correction_recomputes_diagnosis(client):
    client.post("/segments", json=_segment("seg-fix"))
    # 把坏点 120:30 更正为 120:180，并补报一个新时刻 t=150
    r = client.post("/segments/seg-fix/readings", json={
        "readings": [
            {"t": 120, "mod_angle": 180},
            {"t": 150, "mod_angle": 225},
        ]})
    assert r.status_code == 200
    body = r.json()
    # 同一时刻只留一条
    assert sum(1 for x in body["readings"] if x["t"] == 120) == 1
    assert any(x["t"] == 150 and x["mod_angle"] == 225
               for x in body["readings"])
    # 诊断随读数一起更新（持久化，查询不重算）
    r2 = client.get("/segments/seg-fix/diagnosis")
    assert r2.json()["diagnosis"]["feasible"] is True


def test_batch_conflict_is_rejected_and_archive_untouched(client):
    client.post("/segments", json=_segment("seg-rej"))
    diag_before = client.get(
        "/segments/seg-rej/diagnosis").json()["diagnosis"]

    r = client.post("/segments/seg-rej/readings", json={
        "readings": [{"t": 60, "mod_angle": 11},
                     {"t": 60, "mod_angle": 22}]})
    assert r.status_code == 422  # 批内同刻异值 → 退回

    # 同值重复同样退回
    r2 = client.post("/segments/seg-rej/readings", json={
        "readings": [{"t": 60, "mod_angle": 11},
                     {"t": 60, "mod_angle": 11}]})
    assert r2.status_code == 422

    diag_after = client.get(
        "/segments/seg-rej/diagnosis").json()["diagnosis"]
    assert diag_after == diag_before  # 原档和诊断沿用

    audit = client.get("/segments/seg-rej/audit").json()["entries"]
    # 无效批次也留档：两次退回各一条 reject；没有任何 upsert 生效
    rejects = [e for e in audit if e["action"] == "reject"]
    assert len(rejects) == 2
    assert all(e["action"] != "upsert" for e in audit)


def test_batch_out_of_window_rejected_with_audit(client):
    client.post("/segments", json=_segment("seg-win"))
    r = client.post("/segments/seg-win/readings", json={
        "readings": [{"t": 0, "mod_angle": 5}]})
    assert r.status_code == 400
    audit = client.get("/segments/seg-win/audit").json()["entries"]
    assert any(e["action"] == "reject" and "窗口" in e["reason"]
               for e in audit)
    # 原读数不变
    seg = client.get("/segments").json()["segments"]
    target = next(s for s in seg if s["segment_id"] == "seg-win")
    assert all(x["t"] != 0 for x in target["readings"])


def test_duplicate_segment_id_conflicts(client):
    client.post("/segments", json=_segment("seg-dup", feasible=True))
    r = client.post("/segments", json=_segment("seg-dup", feasible=True))
    assert r.status_code == 409


def test_unknown_segment_returns_404(client):
    assert client.get("/segments/nope/diagnosis").status_code == 404
    assert client.post("/segments/nope/readings",
                       json={"readings": [{"t": 1, "mod_angle": 1}]}
                       ).status_code == 404


def test_validation_errors(client):
    # 模角越界
    r = client.post("/segments", json={
        "segment_id": "x", "t_start": 0, "t_end": 60,
        "angle_start": 0, "angle_end": 10, "speed_limit": 1,
        "readings": [{"t": 30, "mod_angle": 360}]})
    assert r.status_code == 422
    # 限速必须正整数
    r2 = client.post("/segments", json={
        "segment_id": "x", "t_start": 0, "t_end": 60,
        "angle_start": 0, "angle_end": 10, "speed_limit": 0,
        "readings": []})
    assert r2.status_code == 422
    # 时刻顺序
    r3 = client.post("/segments", json={
        "segment_id": "x", "t_start": 60, "t_end": 60,
        "angle_start": 0, "angle_end": 10, "speed_limit": 1,
        "readings": []})
    assert r3.status_code == 422
    # 布尔值不接受为整数
    r4 = client.post("/segments", json={
        "segment_id": "x", "t_start": 0, "t_end": 60,
        "angle_start": 0, "angle_end": 10, "speed_limit": 1,
        "readings": [{"t": True, "mod_angle": 1}]})
    assert r4.status_code == 422


def test_no_delete_route_exists(client):
    client.post("/segments", json=_segment("seg-nodelete", feasible=True))
    # 应用不注册任何 DELETE 路由：删除请求返回 405（方法不允许）/404（无此路由）
    assert client.delete("/segments/seg-nodelete").status_code in (404, 405)
    assert client.delete(
        "/segments/seg-nodelete/readings/60").status_code in (404, 405)


def test_audit_trail_append_only(client):
    client.post("/segments", json=_segment("seg-audit", feasible=True))
    client.post("/segments/seg-audit/readings",
                json={"readings": [{"t": 60, "mod_angle": 123}]})
    entries = client.get("/segments/seg-audit/audit").json()["entries"]
    actions = [e["action"] for e in entries]
    assert "initial" in actions
    assert "upsert" in actions
    # 更正后旧值仍可在审计流水里追溯
    upserts = [e for e in entries if e["action"] == "upsert"]
    assert upserts[-1]["mod_angle"] == 123

    # 直接核对 SQLite：读数表同刻仅一条，审计表只增不减
    with db.get_conn() as conn:
        cur = conn.execute(
            "SELECT COUNT(*) c FROM readings WHERE segment_id=? AND t=60",
            ("seg-audit",)).fetchone()
        assert cur["c"] == 1
        cur2 = conn.execute(
            "SELECT COUNT(*) c FROM readings_audit WHERE segment_id=?",
            ("seg-audit",)).fetchone()
        assert cur2["c"] == len(entries)
