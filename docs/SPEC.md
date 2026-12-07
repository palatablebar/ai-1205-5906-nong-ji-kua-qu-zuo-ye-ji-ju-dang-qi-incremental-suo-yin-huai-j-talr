# 技术规格说明（SPEC）

## 1. 系统定位与模块拓扑

`harvester_slot_index` 聚焦跨区收割机档期增量索引发布与坏机撤单回滚场景，采用 7 个物理隔离的功能子包构建严格有向无环图（DAG）：

```
combine_feed_parser (M1) ──▶ header_width_index (M2) ──▶ county_grid_shard (M3)
                                                               │
harvest_sync_audit (M7) ◀── harvest_epoch_swap (M4) ◀──────────┼── fleet_avail_retriever (M6)
                                    ▲                            │
                                    │                            └── road_transfer (M8) ── 公路转场核对/ETA 模型
                            clutch_fault_revert (M5)
```

`road_transfer` (M8) 为零依赖叶子子包，仅依赖 M1 时间契约与 M3 的 `haversine_km` 公共契约；由 CLI 组合根 `HarvesterIndexRuntime` 在发布流水线调用，并由 M6 检索门面在检索侧复用同一审计服务。

- 跨模块访问仅经 `__init__.py`、`contracts.py` 或 `service.py` 暴露的公开契约完成，禁止穿透其他子包的私有实现文件。
- 所有状态持久化由 `core/harvest_wal_db.py` 统一封装 SQLite WAL (`PRAGMA journal_mode=WAL`) 与原子文件替换逻辑。

## 2. 索引发布与世代切换协议

1. **流式解析与半开区间校验**：`combine_feed_parser` 强制要求 `[window_start, window_end)` 满足 `start < end`，统一转换为 UTC ISO-8601，按 `(machine_id, window_start, window_end)` 保留最大 `seq_no`，并拒绝同机重叠区间。
2. **倒排段与显式优先级裁决**：`header_width_index` 按 `(-priority, rule_id)` 排序农艺规则，高优先级安全约束（如水田履带锁、丘陵县幅宽上限）不可被低优先级促销规则覆盖。
3. **网格分片与配置哈希绑定**：`county_grid_shard` 按 `county_code:g{lat_cell}_{lon_cell}` 分片并剔除所有已登记 Tombstone；查询分片前强制比对活跃 `config_hash`。
4. **乐观锁切换与三模块广播**：`harvest_epoch_swap` 在 `BEGIN IMMEDIATE` 事务内校验 `WHERE id = 1 AND revision = ?` 推进世代指针，并在提交后向 `county_grid_shard`、`fleet_avail_retriever`、`harvest_sync_audit` 广播新 `config_hash`。

## 3. 坏机撤单回滚与熔断策略

- 当 `clutch_fault_revert` 接收到 `CLUTCH_SLIP_CRITICAL`、`HYDRAULIC_PUMP_FAIL`、`HEADER_GEARBOX_JAM` 或传感器越限遥测时，立即向 `harvester_tombstones` 写入 `permanent=1` 不可复活删标记。
- 若启用回滚且存在先前健康世代，则执行世代回退并刷新 `config_hash`，随后对恢复后的分片执行一次 Tombstone 压缩以防止坏机在健康世代复活。
- 若尚无可用健康世代，则触发熔断器 (`circuit_open=1`)，检索服务返回带 `CIRCUIT_OPEN_FALLBACK` 标识的安全空结果集。

## 4. 检索校准与批处理一致性

- 多路通道（空间邻近度、农艺匹配度、档期可靠度）采用每请求独立的 Z-Score 标准化或倒数秩融合（RRF），避免量纲差异导致单一通道支配总分。
- Softmax 置信度计算采用局部极值平移 `exp((s - max_s) / T)`，防止极端 logit 引发浮点溢出。
- `search_batch(requests)` 对每条请求独立计算特征校准与确定性平局序 `(-fused_score, distance_km, machine_id, window_start)`，确保 `batch=1` 与 `batch=N` 返回完全一致。

## 5. 跨县抢收调度与公路转场协议（`road_transfer` M8 + M6 县域策略）

1. **半径扩圈纳入邻县**：`CountyGridShardService.query_candidates(..., include_cross_county=True)` 不再按 `county_code` 硬过滤异县分片；所有命中仍以请求地块 `(lat, lon)` 为原点做 Haversine 半径过滤，候选 `distance_km` 与 ETA 均从地块量算。`neighbor_county_codes` / 配置 `county_neighbors` 可提供显式邻县白名单，缺省即“半径内皆邻县”。M3 原默认严格单县语义保持不变，供原语级调用与回归测试使用。
2. **地块县农艺裁决**：M6 构造 `WidthQuerySpec(county_code=request.county_code)`，`_rule_applies` 优先使用查询（地块）县而非机具 `delta.county_code`；因此邻县宽幅机同样受地块县 `R-TERRACE-WIDTH-CAP`、水田履带锁等高优先级安全规则约束，`applied_rules` 与 `rejection_reason` 可审计。
3. **相邻班次公路转场闸门**：对同一 `machine_id` 的班次按 `window_start` 排序成链，逐对计算 `gap_minutes = next.window_start - prev.window_end` 与公路耗时 `road_travel_minutes = road_distance_km / road_speed_kmh * 60`（公路距离默认 `haversine × road_detour_factor`，可由 `cross_county_dispatch.county_pair_routes` 按县对覆盖实测里程/耗时）。跨县相邻腿要求 `gap >= road_time + transfer_buffer_minutes`，否则判定 `ERR_CROSS_COUNTY_TRANSFER_UNFEASIBLE`，阻断的是**后续班次**：
   - 发布侧：`HarvesterIndexRuntime.publish_feed_payload` 在建段前调用 `RoadTransferService.split_feasible`，被隔离班次不进入分片/世代索引，发布结果返回 `transfer_check` 与 `transfer_blocked_slots`；
   - 检索侧：`FleetAvailRetrieverService.search` 对活跃快照全量条目再做一次链审计，命中 `blocked_slot_keys` 的候选直接跳过，保证任何路径下赶不到的班次都不出现在检索结果与响应中（响应 `transfer_audit` 给出完整审计）。
4. **本县/邻机排序决策**：默认 `ranking_mode=county_aware`。候选按 `county_scope` 分为 `local`（与地块同县）与 `neighbor`（异县）两个 scope，各自独立执行 Z/RRF 校准、融合与 Softmax——扩圈仅改变邻县 scope（或新增本县候选），不改变已存在本县 scope 的内部校准序。scope 合并由 `decide_scope_leadership` 确定性裁决：
   - 仅一个 scope 非空 → `LOCAL_ONLY` / `NEIGHBOR_ONLY`；
   - 最快邻机公路 ETA 比最快本县机少至少 `neighbor_overtake_eta_advantage_minutes`（默认 0，即严格更快即超越，阈值带滞后余量）→ `NEIGHBOR_FIRST`，邻县 scope 整体在前；
   - 或启用 `prefer_on_time_neighbor` 且提供 `dispatch_at/arrive_by` 时，邻机满足到点截止而本县机均不满足 → `NEIGHBOR_FIRST`；
   - 否则 `LOCAL_FIRST`（本县优先基线）。
   决策标签与 `dispatch_summary`（各 scope 最优 ETA、优势分钟、命中规则）随响应返回；请求级可覆盖 `ranking_mode=legacy_mixed`、`include_neighbor_counties`、超越阈值与公路参数，`legacy_mixed` 完整保留旧单池校准与空间通道县加成行为。
5. **接口字段**：`FleetCandidate` 新增 `county_scope / is_local_county / straight_distance_km / road_distance_km / eta_minutes / arrival_on_time / transfer_feasible`；`FleetSearchResponse` 新增 `county_order_decision / dispatch_summary / transfer_audit`；HTTP `/api/v1/harvester/fleet/search` 与 CLI `search_fleet_payload` 透传全部请求覆盖字段；`python -m harvester_slot_index.cli urgent-dispatch` 运行自校验跨县场景。
