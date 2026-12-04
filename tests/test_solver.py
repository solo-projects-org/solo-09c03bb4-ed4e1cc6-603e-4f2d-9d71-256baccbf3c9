"""核心求解器单测 + 独立暴力求解器交叉验证。

暴力法不使用 solver 的区间传播思路，而是对每点的整圈数 k 做有限枚举，
穷举所有绝对角组合检查限速约束，用于交叉印证 O(n) 算法的
feasible / 单点候选结论。
"""
from itertools import product

import pytest

from app.solver import (
    edge_bounds,
    feasible_range,
    snap_down,
    snap_up,
    solve_segment,
    turn_shifts,
)


def brute_force(t0, t1, a0, a1, speed, readings, drop=None):
    """枚举整圈数 k，判断去掉时刻 drop 后是否存在可行轨迹。

    完备性：任何可行解都满足 |a_i| ≤ |a0| + 首端到 i 的累计预算
    （三角不等式），据此为每个中间点确定紧致的 k 枚举范围，不漏解。
    """
    kept = [(t, m) for t, m in readings if t != drop]
    times = [t0] + [t for t, _ in kept] + [t1]
    mods = [a0 % 360] + [m for _, m in kept] + [a1 % 360]
    fixed = [a0] + [None] * len(kept) + [a1]
    prefix_budget = [0]
    for i in range(1, len(times)):
        prefix_budget.append(
            prefix_budget[-1]
            + edge_bounds(speed, times[i] - times[i - 1]))
    choices = []
    for idx in range(len(times)):
        if fixed[idx] is not None:
            choices.append([fixed[idx]])
            continue
        bound = abs(a0) + prefix_budget[idx]
        k_min = -((bound + mods[idx] + 359) // 360)  # ceil((-B-m)/360)
        k_max = (bound - mods[idx]) // 360
        choices.append([mods[idx] + 360 * k
                        for k in range(k_min, k_max + 1)])
    for combo in product(*choices):
        ok = True
        for i in range(len(combo) - 1):
            if abs(combo[i + 1] - combo[i]) > edge_bounds(
                    speed, times[i + 1] - times[i]):
                ok = False
                break
        if ok:
            return True
    return False


def expected_diagnosis(t0, t1, a0, a1, speed, readings):
    if brute_force(t0, t1, a0, a1, speed, readings):
        return True, []
    candidates = [t for t, _ in readings
                  if brute_force(t0, t1, a0, a1, speed, readings, drop=t)]
    return False, candidates


# ---------------------------------------------------------------------
# 区间小工具
# ---------------------------------------------------------------------
def test_snap_helpers():
    assert snap_down(370) == 360
    assert snap_down(-10) == -360
    assert snap_up(370) == 720
    assert snap_up(-10) == 0
    assert snap_down(0) == 0 and snap_up(0) == 0


def test_feasible_range_basic_and_empty():
    assert feasible_range(-400, 400, 30) == (-330, 390)  # -330,30,390
    assert feasible_range(31, 359, 0) is None            # 无 0 模值
    assert feasible_range(0, 0, 0) == (0, 0)
    assert feasible_range(-360, -360, 0) == (-360, -360)


# ---------------------------------------------------------------------
# 固定场景
# ---------------------------------------------------------------------
def test_consistent_simple():
    # 每 60s 最大 90°（限速 90°/min），真值 10→100→190→280
    d = solve_segment(0, 180, 10, 280, 90,
                      [(60, 100), (120, 190)])
    assert d["feasible"] is True
    assert d["status"] == "consistent"
    assert d["candidates"] == []


def test_negative_angles_allowed():
    # 真值 -20→80→180；模角 340,80,180；60s 预算 100°
    d = solve_segment(0, 120, -20, 180, 100, [(60, 80)])
    assert d["feasible"] is True


def test_multi_turn_absolute_angle():
    # 400°(模40) → 760°(模40)，跨一整圈，间隔 60s，限速 360°/min
    d = solve_segment(0, 60, 400, 760, 360, [])
    assert d["feasible"] is True


def test_single_point_candidate():
    # 60s 间隔、限速 90°/min（预算 90°），真值 0→90→180；读数 t=90 误为 30
    readings = [(60, 90), (90, 30), (120, 180)]
    d = solve_segment(0, 120, 0, 180, 90, readings)
    assert d["feasible"] is False
    assert d["status"] == "single_point"
    assert d["candidates"] == [90]


def test_no_single_point_bridge_gap():
    # 0→180 仅 60s，限速 60°/min：删掉任何单点后首尾直连仍差 180°
    readings = [(20, 10), (40, 20)]
    d = solve_segment(0, 60, 0, 180, 60, readings)
    assert d["feasible"] is False
    assert d["status"] == "no_single_point"
    assert d["candidates"] == []


def test_endpoint_itself_unreachable():
    # 无中间读数，首尾 0→100，60s 限速 60°/min，无解且无候选
    d = solve_segment(0, 60, 0, 100, 60, [])
    assert d["feasible"] is False
    assert d["status"] == "no_single_point"


def test_speed_limit_times_interval_is_integer_budget():
    # 限速 3°/min、间隔 20s → 预算 floor(60/60)=1°；差 2° 不可行
    d = solve_segment(0, 20, 0, 2, 3, [])
    assert d["feasible"] is False
    d2 = solve_segment(0, 20, 0, 1, 3, [])
    assert d2["feasible"] is True


def test_turn_shifts_narrow_edge_gap():
    # 预算 30°、模角从 0 到 200：最近的同余绝对角是 -160（差160°），
    # 任何整圈都不可能在 30° 内到达，必须判无解，不能被“连续区间”误判。
    assert turn_shifts(0, 200, 30) is None
    # 预算 170°：差 200° 与 -160°，仅 -160° 可达 ⇒ 唯一位移 -1
    assert turn_shifts(0, 200, 170) == (-1, -1)
    # 预算 200°：正向 200° 与反向 160° 都可达 ⇒ 位移 0 与 -1
    assert turn_shifts(0, 200, 200) == (-1, 0)


def test_narrow_budget_prevents_false_feasible():
    # 旧的“连续区间传播”会把不相连的同余邻域误并成可行，这里必须无解。
    # 0° → 200° 仅 60s，限速 30°/min（预算 30°），无中间读数。
    d = solve_segment(0, 60, 0, 200, 30, [])
    assert d["feasible"] is False
    assert d["status"] == "no_single_point"


def test_negative_turn_candidates_with_narrow_edges():
    # 真值需走负整圈：起点 10°，终点 -150°（模 210），间隔 60s、预算 160°
    # 中间插入一个坏点，确认候选诊断在窄边 + 负圈场景仍精确。
    # 真值轨迹 10 → -70（模290）→ -150（模210），每段 80°。
    d = solve_segment(0, 120, 10, -150, 80,
                      [(60, 100)])  # 100 是坏点（真值模 290）
    assert d["feasible"] is False
    assert d["candidates"] == [60]
    # 更正后有解
    d2 = solve_segment(0, 120, 10, -150, 80, [(60, 290)])
    assert d2["feasible"] is True


# ---------------------------------------------------------------------
# 随机交叉验证（暴力枚举对照 O(n) 算法）
# ---------------------------------------------------------------------
def _random_case(rng):
    speed = rng.randint(30, 200)              # 度/分钟
    n_mid = rng.randint(0, 4)
    times = sorted({rng.randint(1, 119) for _ in range(n_mid)})
    t0, t1 = 0, 120
    # 生成一条“真实”轨迹，再以一定概率污染若干读数
    a = rng.randint(-300, 300)
    true_angles = [a]
    ts = [t0] + times + [t1]
    for i in range(1, len(ts)):
        budget = speed * (ts[i] - ts[i - 1])
        a += rng.randint(-budget, budget)
        true_angles.append(a)
    readings = []
    for idx, t in enumerate(times):
        m = true_angles[idx + 1] % 360
        if rng.random() < 0.45:
            m = (m + rng.choice([-90, 60, 120, 180, 200])) % 360
        readings.append((t, m))
    return t0, t1, true_angles[0], true_angles[-1], speed, readings


@pytest.mark.parametrize("seed", range(80))
def test_cross_check_against_bruteforce(seed):
    import random
    rng = random.Random(seed)
    t0, t1, a0, a1, speed, readings = _random_case(rng)
    d = solve_segment(t0, t1, a0, a1, speed, readings)
    feasible, candidates = expected_diagnosis(
        t0, t1, a0, a1, speed, readings)
    assert d["feasible"] is feasible
    assert sorted(d["candidates"]) == sorted(candidates)
