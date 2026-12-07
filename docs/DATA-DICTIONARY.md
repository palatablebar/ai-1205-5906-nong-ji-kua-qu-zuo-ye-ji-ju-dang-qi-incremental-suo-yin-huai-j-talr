# 数据字典（DATA-DICTIONARY）

## 1. 农机档期变更事件 (`HarvestSlotDelta`)

| 字段名 | 类型 | 约束 / 取值范围 | 说明 |
| --- | --- | --- | --- |
| `machine_id` | `string` | 非空唯一编号 | 收割机设备编号，如 `HV-3709-001` |
| `model` | `string` | 非空字符串 | 农机型号，如 `Lovol-GM100`、`Kubota-PRO988Q` |
| `operator_team` | `string` | 非空字符串 | 跨区作业合作社或机手班组名称 |
| `drive_type` | `string` | `crawler` / `wheeled` | 行走底盘类型（履带式 / 轮式） |
| `header_width_m` | `float` | `(0.8, 15.0]` 有限实数 | 割台幅宽（米） |
| `feed_rate_kg_s` | `float` | `[1.0, 35.0]` 有限实数 | 额定喂入量（千克/秒） |
| `crops` | `list[str]` | 非空，`wheat`/`corn`/`rice`/`rapeseed`/`soybean` | 适配作业作物列表 |
| `county_code` | `string` | 6 位数字区划代码 | 目标作业县域代码，如 `320924`、`370983` |
| `lat` / `lon` | `float` | `lat ∈ [18, 54]`, `lon ∈ [73, 136]` | 作业集结地经纬度 |
| `reliability_score` | `float` | `[0.0, 1.0]` | 机具历史履约可靠度 |
| `seq_no` | `int` | `>= 0` | 增量事件单调序号，同窗去重取大值 |
| `window_start` | `string` | UTC ISO-8601 | 半开作业时间窗起点（包含） |
| `window_end` | `string` | UTC ISO-8601，`> window_start` | 半开作业时间窗终点（不包含） |

## 2. SQLite WAL 持久化表结构 (`harvest_wal_db.py`)

### 2.1 `harvest_epoch_state`（单例世代指针表）

| 列名 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `id` | `INTEGER` | `PRIMARY KEY CHECK (id = 1)` | 单例行约束键 |
| `active_epoch` | `TEXT` | `NOT NULL` | 当前对外提供检索的活跃世代 ID |
| `healthy_epoch` | `TEXT` | `NOT NULL` | 最近一次健康验证通过的世代 ID |
| `config_hash` | `TEXT` | `NOT NULL` | 当前策略与世代绑定的 16 位十六进制摘要 |
| `revision` | `INTEGER` | `NOT NULL` | `BEGIN IMMEDIATE` 乐观锁版本号 |
| `circuit_open` | `INTEGER` | `0` 或 `1` | 熔断状态标记 |
| `updated_at` | `TEXT` | `NOT NULL` | 最近切换 UTC 时间 |

### 2.2 `harvester_tombstones`（坏机永久删标记表）

| 列名 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `machine_id` | `TEXT` | `PRIMARY KEY` | 故障机具编号 |
| `fault_code` | `TEXT` | `NOT NULL` | 故障编码（如 `CLUTCH_SLIP_CRITICAL`） |
| `reason` | `TEXT` | `NOT NULL` | 故障描述与传感器超限说明 |
| `reverted_epoch` | `TEXT` | `NOT NULL` | 触发撤单时所处世代 |
| `permanent` | `INTEGER` | `0` 或 `1` | 永久不可复活标记 |
| `created_at` | `TEXT` | `NOT NULL` | 写入 UTC 时间 |

### 2.3 `harvest_sync_ledger`（同步与回滚凭证表）

| 列名 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `event_id` | `TEXT` | `PRIMARY KEY` | 凭证唯一 ID |
| `event_type` | `TEXT` | `NOT NULL` | `EPOCH_PUBLISH` / `EPOCH_ROLLBACK` / `FAULT_REVERT` / `CIRCUIT_BREAK` |
| `epoch_id` | `TEXT` | `NOT NULL` | 目标世代 ID |
| `previous_epoch` | `TEXT` | `NOT NULL` | 变更前世代 ID |
| `config_hash` | `TEXT` | `NOT NULL` | 变更时活跃配置哈希 |
| `machine_id` | `TEXT` | `NOT NULL` | 关联故障机具编号或 `-` |
| `voucher_digest` | `TEXT` | `NOT NULL` | 64 位 SHA-256 防篡改摘要 |
| `detail_json` | `TEXT` | `NOT NULL` | 详细上下文 JSON |
| `created_at` | `TEXT` | `NOT NULL` | 凭证生成 UTC 时间 |

## 3. 跨县抢收调度扩展（`cross_county_dispatch` 配置与检索字段）

### 3.1 `configs/harvester_defaults.json` → `cross_county_dispatch`

| 字段 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `ranking_mode` | `string` | `county_aware` | `county_aware`（分县 scope + ETA 超越裁决）或 `legacy_mixed`（旧单池混排） |
| `include_neighbor_counties` | `bool` | `true` | 半径检索是否纳入异县机具（M3 原语仍默认严格单县，由 M6 显式开启） |
| `road_speed_kmh` | `float` | `40.0` | 公路转场平均时速 |
| `road_detour_factor` | `float` | `1.3` | 公路里程相对 Haversine 直线的绕行系数（≥1） |
| `transfer_buffer_minutes` | `float` | `0.0` | 相邻班次转场核验附加安全余量 |
| `arrival_buffer_minutes` | `float` | `0.0` | 地块到点 ETA 核验附加余量 |
| `enforce_cross_county_only` | `bool` | `true` | 仅对跨县相邻腿强制执行转场闸门 |
| `neighbor_overtake_eta_advantage_minutes` | `float` | `0.0` | 邻县最快 ETA 比本县最快 ETA 少至少该分钟数才让邻 scope 领先（滞后阈值） |
| `prefer_on_time_neighbor` | `bool` | `true` | 提供 `dispatch_at/arrive_by` 时，邻机可到点而本县机均不可到点则邻机领先 |
| `county_neighbors` | `object<county, string[]>` | `{}` | 地块县 → 显式邻县白名单；缺省按半径覆盖 |
| `county_pair_routes` | `list<object>` | `[]` | 县对实测路线覆盖：`from_county/to_county/road_distance_km?/travel_minutes?`，双向匹配 |

### 3.2 `FleetSearchRequest` 新增可选字段

`include_neighbor_counties: bool | null`、`ranking_mode: str | null`、`neighbor_overtake_eta_advantage_minutes: float | null`、`road_speed_kmh: float | null`、`road_detour_factor: float | null`、`arrive_by: ISO-8601 | null`（默认取 `window_start` 为到点截止）、`dispatch_at: ISO-8601 | null`（提供后才计算 `arrival_on_time`）。

### 3.3 `FleetCandidate` / `FleetSearchResponse` 新增输出

| 位置 | 字段 | 说明 |
| --- | --- | --- |
| candidate | `county_scope` | `local`（与地块同县）/ `neighbor`（异县） |
| candidate | `is_local_county` | 是否地块所在县机具 |
| candidate | `straight_distance_km` | 地块到机具集结地的 Haversine 直线距离 |
| candidate | `road_distance_km` | 公路估算里程（绕行系数或县对覆盖） |
| candidate | `eta_minutes` | 公路到地块预计分钟数（从地块量算，与距离同源） |
| candidate | `arrival_on_time` | 给定 `dispatch_at` 时的到点判定；否则 `null` |
| candidate | `transfer_feasible` | 是否通过同机相邻班次转场闸门（检索路径恒为 true，阻断项已被剔除） |
| response | `county_order_decision` | `LOCAL_FIRST` / `NEIGHBOR_FIRST` / `LOCAL_ONLY` / `NEIGHBOR_ONLY` / `LEGACY_MIXED` |
| response | `dispatch_summary` | 两 scope 候选数、最优 ETA、ETA 优势分钟、阈值与命中规则 |
| response | `transfer_audit` | 活跃快照全部相邻腿的转场审计（含 `blocked_slots`、`reason_code`、gap/required） |

发布响应另含 `published_count`、`transfer_blocked_count`、`transfer_check`（完整 `TransferAudit`）与 `transfer_blocked_slots` 明细；错误码 `ERR_CROSS_COUNTY_TRANSFER_UNFEASIBLE` 表示后续班次无法在相邻间隔内完成跨县公路转场。
