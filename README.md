# 风机偏航日志排查服务（FastAPI + SQLite）

分段接收风机偏航日志并落库；当检修实测的绝对角与日志中间读数对不上时，
直接告诉检修员**先查哪几条中间读数**：

- 整段有解 → 报“与实测相符”；
- 整段无解 → 列出**所有**“单独忽略该中间时刻后整段即有解”的时刻；
- 不存在这样的时刻 → 报“无单点解释”。

## 业务规则

- 每段报送：首尾时刻（整数秒）、首尾实测**绝对角**（整度，含整圈、可为负）、
  限速（**正整数，度/分钟**）、若干中间读数。
- 中间读数是绝对角对 360° 取模后的 `0～359°`；时刻必须严格位于首尾时刻之间。
- 相邻时刻约束（角度、时刻均为整数，预算向下取整）：

  ```
  |绝对角之差| ≤ floor(限速[°/min] × 间隔[s] / 60)
  ```

- 支持成批补报/更正中间读数：同一 `(分段, 时刻)` 只保留一条（UPSERT）；
  批内同一时刻出现不同值（或重复）→ **整批退回**，原档与诊断不变。
- 轨迹无解也留档；无效批次沿用原档和诊断，并在审计表留 `reject` 记录。
- **每次首报都至少留一条 `initial` 流水**：即使 `readings` 为空（只带首尾
  实测），也写一条 `t/mod_angle` 为 `null` 的 `initial`，其 `payload` 是包含
  全部首报字段的 JSON 字符串（`readings` 为 `[]`）。首报流水与主档、诊断、
  读数在同一事务内写入，流水写失败则整笔回滚，不会留下没有流水的主档。
- **不提供任何删除接口**；所有报送/更正/拒收写入只追加的审计表。

## 诊断算法（精确，O(n)，不为每个候选重验全段）

把每个绝对角写成 `a_i = m_i + 360·k_i`（`m_i` 为模角，`k_i` 为整圈数）。
对一条边，设 `d = m_{i+1} − m_i`、预算 `C`，则限速等价于整圈数位移

```
k_{i+1} − k_i ∈ [ ceil((−C−d)/360) , floor((C−d)/360) ]
```

该位移集合至多两个整数。于是每个点的可行整圈数始终是一个连续整数区间，
从首端前向、从末端后向各传播一次即可判定整段是否有解；无解时对每个中间
时刻用**合并后的单条边**做一次 O(1) 区间相交判定，得到全部单点候选。
查询直接返回持久化的诊断结果，**不重算、不重扫原始日志**。

> 注意：不能把同余整数集合当成普通连续区间做“角度加减预算”传播——当边预算
> 小于 180° 时相邻整圈的邻域并不相连，会产生假可行解。本实现始终在整圈数
> 的整数区间上传播，已用独立暴力枚举器（穷举整圈数）做 400 例随机交叉验证。

## 启动（Docker Compose）

```bash
docker compose up --build -d
docker compose ps          # 健康检查通过后
curl http://localhost:8000/health
# 交互式文档：http://localhost:8000/docs
```

SQLite 文件位于容器内 `/data/yaw.db`，由命名卷 `yaw-data` 持久化；
可用环境变量 `YAW_DB_PATH` 覆盖路径。

本地（无 Docker）：

```bash
pip install -r requirements.txt
YAW_DB_PATH=./yaw.db uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## API 示例（报送 / 排查 / 更正）

### 1) 报送分段（无解也会留档）

```bash
curl -X POST http://localhost:8000/segments \
  -H 'Content-Type: application/json' \
  -d '{
    "segment_id": "seg-demo-1",
    "t_start": 0, "t_end": 180,
    "angle_start": 0, "angle_end": 270,
    "speed_limit": 90,
    "readings": [
      {"t": 60,  "mod_angle": 90},
      {"t": 120, "mod_angle": 30}
    ]
  }'
```

只带首尾实测、暂不报中间读数（`readings` 为空）也可以报送，同样返回 201，
并在审计流水里留一条 `initial`（`t`/`mod_angle` 为 `null`，payload 的
`readings` 为 `[]`）：

```bash
curl -X POST http://localhost:8000/segments \
  -H 'Content-Type: application/json' \
  -d '{
    "segment_id": "seg-demo-empty",
    "t_start": 0, "t_end": 60,
    "angle_start": 0, "angle_end": 10,
    "speed_limit": 60,
    "readings": []
  }'
```


响应中 `diagnosis.status` 为 `single_point`，`candidates: [120]`——
检修员应先查 120 秒那条读数。状态取值：

| status            | 含义                                       |
|-------------------|--------------------------------------------|
| `consistent`      | 整段有解，与实测相符                       |
| `single_point`    | 无解；`candidates` 为可解释的中间时刻列表  |
| `no_single_point` | 无解，且没有任何单点可解释                 |

### 2) 排查（查询持久化诊断，不重扫日志）

```bash
curl http://localhost:8000/segments/seg-demo-1/diagnosis
# {"segment_id":"seg-demo-1",
#  "diagnosis":{"feasible":false,"status":"single_point",
#               "candidates":[120], ...}}

curl http://localhost:8000/segments                 # 全部分段及当前读数
```

### 3) 成批补报 / 更正（同刻只留一条；诊断随读数一起更新）

```bash
curl -X POST http://localhost:8000/segments/seg-demo-1/readings \
  -H 'Content-Type: application/json' \
  -d '{"readings":[{"t":120,"mod_angle":180},{"t":150,"mod_angle":225}]}'
# 120 被更正、150 为补报；重算后 diagnosis.feasible = true
```

### 4) 无效批次退回（原档与诊断不变，审计留痕）

```bash
# 批内同一时刻不同值 → 422，整批退回
curl -i -X POST http://localhost:8000/segments/seg-demo-1/readings \
  -H 'Content-Type: application/json' \
  -d '{"readings":[{"t":60,"mod_angle":11},{"t":60,"mod_angle":22}]}'

# 时刻越出分段窗口 → 400，整批退回
curl -i -X POST http://localhost:8000/segments/seg-demo-1/readings \
  -H 'Content-Type: application/json' \
  -d '{"readings":[{"t":0,"mod_angle":5}]}'
```

### 5) 审计流水（只追加，不删除）

```bash
curl http://localhost:8000/segments/seg-demo-1/audit
# 动作：initial（首次报送）/ upsert（补报更正）/ reject（无效批次退回）
```

空读数首报的分段，流水首条即为该次首报；后续补报的 `upsert` 排在其后：

```bash
curl http://localhost:8000/segments/seg-demo-empty/audit
# {"segment_id":"seg-demo-empty","entries":[
#   {"id":1,"t":null,"mod_angle":null,"action":"initial","reason":null,
#    "payload":"{\"segment_id\": \"seg-demo-empty\", ..., \"readings\": []}",
#    "created_at":"..."},
#   {"id":2,"t":30,"mod_angle":5,"action":"upsert", ...}]}
```

> 历史库兼容：旧版本在 `readings=[]` 时不写 `initial`。服务启动时会自动迁移——
> 为缺少 `initial` 流水的旧分段补录一条（payload 的 `readings` 为 `[]`，
> `created_at` 取建段时间），并通过表内显式排序号 `seq` 让补录条排在该分段
> 既有流水之前；既有流水的 `id`、内容与相对顺序完全不变。迁移幂等，重启不会
> 补出多条；原本带逐点首报（每点一条 `initial`）的分段不受影响。

## 数据模型（SQLite）

| 表               | 作用                                                         |
|------------------|--------------------------------------------------------------|
| `segments`       | 分段主档 + 持久化 `diagnosis`（随每次读数变更重算并更新）    |
| `readings`       | 当前生效中间读数，主键 `(segment_id, t)`，同刻天然只留一条   |
| `readings_audit` | 只追加流水：报送/更正/拒收，含原因与原始 payload，不删除；`seq` 为稳定排序号，空读数首报与旧库补录的 `initial` 都排在该分段流水最前 |

## 测试

```bash
pip install -r requirements.txt pytest httpx
PYTHONPATH=. python -m pytest tests/ -q
```

测试包含：求解器单元测试、窄边（预算 <180°）回归、负角度/多圈场景、
与独立暴力枚举器的随机交叉验证，以及 API 端到端（留档、UPSERT、
整批退回、审计、无删除路由）。另含 `tests/test_initial_audit.py`：
空读数首报的 `initial` 留档与 JSON 字符串 payload、流水写入失败的同事务
回滚（不留主档）、反复查档/重启的编号稳定与不重复补录，以及旧 SQLite 库
（无 `seq` 列、缺 `initial`、已补报读数）的启动迁移回归。
