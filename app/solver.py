"""偏航分段轨迹求解与单点诊断。

模型
----
每个时刻 i 有一个模角 m_i ∈ [0, 359]（绝对角对 360° 取模），其真实绝对角
a_i 满足 a_i ≡ m_i (mod 360)，即

    a_i = m_i + 360·k_i，k_i 为任意整数（可为负、可含任意整圈）。

首尾时刻的绝对角由检修实测给定，其整圈数 k 随之确定。相邻时刻 t_i、t_{i+1}
之间的限速约束为：

    |a_{i+1} - a_i| ≤ floor(speed_limit · (t_{i+1} - t_i) / 60)

限速单位为度/分钟、时刻为整数秒、角度为整度，故预算向下取整。

算法（在整圈数 k 上做精确的整数区间传播）
-----------------------------------------
设 d = m_{i+1} - m_i ∈ (-359, 359]，边预算 C。限速条件等价于

    -C ≤ d + 360·(k_{i+1} - k_i) ≤ C
    ⇒ k_{i+1} - k_i ∈ [ceil((-C-d)/360), floor((C-d)/360)]

该位移集合至多含两个整数。若点 i 的可行整圈数为连续整数区间
[lk_i, hk_i]，则点 i+1 的可行整圈数恰为

    [lk_i + smin, hk_i + smax]

——这是精确集合，不存在“把同余值当连续区间”导致的空隙误差。从首端点
前向传播、从末端点后向传播各一次（O(n)）。

- 前向不断裂且末端实测整圈数落进可行区间 ⇒ 整段有解（与实测相符）。
- 否则对每个中间时刻 i 做 O(1) 判定：忽略 i 后，i-1 的前缀整圈区间按
  合并间隔 (t_{i+1}-t_{i-1}) 的预算传播到 i+1，与 i+1 的后缀整圈区间
  是否有整数交集。有交集则该时刻为可解释单点；全部不成立则报无单点解释。

诊断全程一次前向、一次后向、一轮 O(1) 候选判定，不为每个候选重验全段。
"""
from __future__ import annotations

from dataclasses import dataclass

FULL_TURN = 360

STATUS_CONSISTENT = "consistent"
STATUS_SINGLE_POINT = "single_point"
STATUS_NO_SINGLE_POINT = "no_single_point"


def edge_bounds(speed_limit: int, dt: int) -> int:
    """相邻时刻允许的最大绝对角变化量（整度）。

    限速单位为度/分钟、间隔 dt 为整数秒，物理预算为
    speed_limit·|dt|/60；角度只取整度，允许的最大整数变化量向下取整。
    """
    return (speed_limit * abs(dt)) // 60


def _ceil_div(a: int, b: int) -> int:
    """b > 0 时的整数上取整除法。"""
    return -((-a) // b)


def turn_shifts(mod_from: int, mod_to: int, budget: int) -> tuple[int, int] | None:
    """边 (mod_from → mod_to) 在给定整度预算下允许的整圈数位移 [smin, smax]。

    无解（预算 0 且两模角不同等）时返回 None。
    """
    d = mod_to - mod_from
    s_min = _ceil_div(-budget - d, FULL_TURN)
    s_max = (budget - d) // FULL_TURN
    if s_min > s_max:
        return None
    return s_min, s_max


def snap_down(value: int, mod: int = FULL_TURN) -> int:
    """不大于 value 且同余于 0 (mod mod) 的最大整数。"""
    return value - (value % mod)


def snap_up(value: int, mod: int = FULL_TURN) -> int:
    """不小于 value 且同余于 0 (mod mod) 的最小整数。"""
    remainder = value % mod
    return value if remainder == 0 else value + (mod - remainder)


def feasible_range(low: int, high: int, mod_angle: int) -> tuple[int, int] | None:
    """闭区间 [low, high] 内所有 ≡ mod_angle (mod 360) 的整数构成的区间。

    工具函数：返回连续整数闭区间；不存在这样的整数时返回 None。
    """
    lo_k = _ceil_div(low - mod_angle, FULL_TURN)
    hi_k = (high - mod_angle) // FULL_TURN
    if lo_k > hi_k:
        return None
    return mod_angle + FULL_TURN * lo_k, mod_angle + FULL_TURN * hi_k


@dataclass
class Point:
    t: int
    mod_angle: int


def _turn_of(absolute_angle: int, mod_angle: int) -> int:
    """由实测绝对角与模角反解整圈数 k：a = m + 360k。"""
    return (absolute_angle - mod_angle) // FULL_TURN


def _forward(points: list[Point], start_turn: int, speed_limit: int):
    """前向传播整圈数可行区间，返回 (lk, hk, 首个断裂下标)。

    断裂下标 j 表示边 (j-1 → j) 无法满足；j == n 表示全程未断裂。
    """
    n = len(points)
    lk = [0] * n
    hk = [0] * n
    lk[0] = hk[0] = start_turn
    j = n
    for i in range(1, n):
        budget = edge_bounds(speed_limit, points[i].t - points[i - 1].t)
        shifts = turn_shifts(points[i - 1].mod_angle,
                             points[i].mod_angle, budget)
        if shifts is None:
            j = i
            break
        s_min, s_max = shifts
        lk[i] = lk[i - 1] + s_min
        hk[i] = hk[i - 1] + s_max
    return lk, hk, j


def _backward(points: list[Point], end_turn: int, speed_limit: int):
    """后向传播整圈数可行区间，返回 (lk, hk, 首个断裂下标)。

    断裂下标 b 表示边 (b → b+1) 无法满足；b == -1 表示全程未断裂。
    未计算到的位置取 None。
    """
    n = len(points)
    lk: list[int | None] = [None] * n
    hk: list[int | None] = [None] * n
    lk[-1] = hk[-1] = end_turn
    b = -1
    for i in range(n - 2, -1, -1):
        budget = edge_bounds(speed_limit, points[i + 1].t - points[i].t)
        shifts = turn_shifts(points[i].mod_angle,
                             points[i + 1].mod_angle, budget)
        if shifts is None:
            b = i
            break
        s_min, s_max = shifts
        # k_{i+1} = k_i + s，s ∈ [s_min, s_max]
        # ⇒ k_i ∈ [lk_{i+1} - s_max, hk_{i+1} - s_min]
        lk[i] = lk[i + 1] - s_max
        hk[i] = hk[i + 1] - s_min
    return lk, hk, b


def diagnose(points: list[Point], start_angle: int, end_angle: int,
             speed_limit: int) -> dict:
    """对一条完整轨迹（含首尾端点）求解并给出单点诊断。

    points 需按时刻升序，points[0] / points[-1] 为首尾端点，其模角由
    实测绝对角取模得到。返回可直接 JSON 序列化的诊断字典。
    """
    n = len(points)
    if n < 2:
        raise ValueError("轨迹至少需要首尾两个时刻")

    start_turn = _turn_of(start_angle, points[0].mod_angle)
    end_turn = _turn_of(end_angle, points[-1].mod_angle)

    fwd_lk, fwd_hk, break_fwd = _forward(points, start_turn, speed_limit)

    # 前向不断裂时，末端点整圈数为固定值，成员判断即可。
    if break_fwd == n and fwd_lk[-1] <= end_turn <= fwd_hk[-1]:
        return {
            "feasible": True,
            "status": STATUS_CONSISTENT,
            "message": "整段有解，与实测相符",
            "candidates": [],
        }

    bwd_lk, bwd_hk, break_bwd = _backward(points, end_turn, speed_limit)

    candidates: list[int] = []
    # 仅中间时刻可被忽略。前向在 break_fwd 处断裂 ⇒ 候选 i 必须 i ≤ break_fwd；
    # 后向在 break_bwd 处断裂 ⇒ 候选 i 必须 i ≥ break_bwd。其余位置忽略后
    # 断裂边仍然存在，不可能使整段有解，直接跳过。
    first = max(1, break_bwd)
    last = min(n - 2, break_fwd)
    for i in range(first, last + 1):
        prefix_lk = fwd_lk[i - 1]
        prefix_hk = fwd_hk[i - 1]
        suffix_lk = bwd_lk[i + 1]
        suffix_hk = bwd_hk[i + 1]
        if prefix_lk is None or suffix_lk is None:
            continue
        # 忽略 i：i-1 经合并间隔直接传播到 i+1。
        merged_budget = edge_bounds(
            speed_limit, points[i + 1].t - points[i - 1].t)
        shifts = turn_shifts(points[i - 1].mod_angle,
                             points[i + 1].mod_angle, merged_budget)
        if shifts is None:
            continue
        s_min, s_max = shifts
        reach_lk = prefix_lk + s_min
        reach_hk = prefix_hk + s_max
        # 两个整圈数整数区间非空交集即存在可行绝对角。
        if max(reach_lk, suffix_lk) <= min(reach_hk, suffix_hk):
            candidates.append(points[i].t)

    if candidates:
        return {
            "feasible": False,
            "status": STATUS_SINGLE_POINT,
            "message": "整段无解；单独忽略以下中间时刻后整段有解",
            "candidates": candidates,
        }
    return {
        "feasible": False,
        "status": STATUS_NO_SINGLE_POINT,
        "message": "整段无解，且不存在可解释的单点（无单点解释）",
        "candidates": [],
    }


def solve_segment(t0: int, t1: int, angle0: int, angle1: int,
                  speed_limit: int,
                  readings: list[tuple[int, int]]) -> dict:
    """业务入口：readings 为 (时刻, 模角) 中间读数列表，无需预排序。"""
    ordered = sorted(readings, key=lambda item: item[0])
    points = [Point(t0, angle0 % FULL_TURN)]
    points.extend(Point(t, m) for t, m in ordered)
    points.append(Point(t1, angle1 % FULL_TURN))
    return diagnose(points, angle0, angle1, speed_limit)
