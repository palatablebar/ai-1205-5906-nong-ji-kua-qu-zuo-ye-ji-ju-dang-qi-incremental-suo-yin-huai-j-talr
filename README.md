> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 农机跨区作业机具档期增量索引与坏机撤单回滚 (`harvester_slot_index`)

面向跨区收割机机具档期增量索引发布、多路检索校准排序及脱粒离合/液压坏机撤单回滚的零第三方依赖 Python 3.11 工程。

## 核心能力

- **纯 Python 3.11 标准库运行**：零第三方依赖，构建与运行仅使用 `sqlite3` (WAL)、`http.server`、`dataclasses`、`json`、`hashlib`、`tempfile` 等标准库。
- **跨区作业档期增量解析 (`combine_feed_parser`)**：校验半开作业时间窗 `[start, end)`、过滤经纬度越界与负值脏事件、按 `seq_no` 去重并拦截单机时间窗冲突。
- **割台幅宽与农艺规则倒排索引 (`header_width_index`)**：构建割台幅宽档位、喂入量分档、履带/轮式机型、作物与县域倒排段，并以显式规则优先级裁决消除低优规则覆盖高优安全规则的隐患。
- **县域网格分片与 Tombstone 压缩 (`county_grid_shard`)**：按县域与经纬度网格划分分片，支持永久删标记压缩与 `config_hash` 强校验。
- **SQLite WAL 乐观锁世代切换 (`harvest_epoch_swap`)**：通过 `BEGIN IMMEDIATE` 与 `revision` 乐观锁原子切换活跃世代指针，并将最新 `config_hash` 广播刷新至 `county_grid_shard`、`fleet_avail_retriever` 与 `harvest_sync_audit`。
- **坏机撤单回滚 (`clutch_fault_revert`)**：针对脱粒离合打滑、液压泵失压等故障生成撤单回滚单，写入不可复活 Tombstone 并回滚至健康世代。
- **多路检索校准排序 (`fleet_avail_retriever`)**：对空间邻近度、农艺匹配度与档期可靠度执行 Z-Score / RRF 多路校准融合、局部极值平移 Softmax、空候选安全返回及 `batch=1` 与 `batch=N` 一致性保障。
- **跨县抢收调度与公路转场核验 (`road_transfer` + M6 县域策略)**：半径检索默认纳入半径内合规邻县机具且距离一律从地块量算；邻县机具按地块所在县裁决农艺限制；同机相邻班次跨县时先用公路里程/时速（支持县对实测路线覆盖）核对转场耗时，赶不到的后续班次在发布前隔离且不会进入检索；排序采用县域分 scope 校准 + 显式邻机超越阈值（ETA 优势/到点可行性），既避免本县优先压住更快邻机，又保证扩圈时本县机具排序不随候选池波动。
- **审计凭证与原子快照导出 (`harvest_sync_audit`)**：基于 SHA-256 生成不可篡改凭证，并通过 `tempfile` + `os.fsync` + `os.replace` 原子导出 JSON 快照。

## 快速运行

### 运行单元测试（67 项）

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 运行 CLI 演示与降级校验

```bash
PYTHONPATH=src python3 -m harvester_slot_index.cli demo
PYTHONPATH=src python3 -m harvester_slot_index.cli degraded
PYTHONPATH=src python3 -m harvester_slot_index.cli urgent-dispatch
```

`urgent-dispatch` 以 `sample_data/urgent_cross_county_dispatch.json` 为夹具，端到端演示：发布时拦截跨县转场赶不到的 `HV-TRANSFER-BAD` 班次、半径 30km 仅命中邻县合规机、半径 180km 时更快邻机（ETA 15 分钟 vs 本县 78 分钟）按策略超越本县机，以及把超越阈值调高到 120 分钟后恢复本县优先；输出含 `self_checks` 全部断言结果。

### 启动 HTTP 服务或 Docker Compose

```bash
PYTHONPATH=src python3 -m harvester_slot_index.server --host 127.0.0.1 --port 18706
```

或使用 Docker Compose：

```bash
docker compose up --build
```

默认宿主机映射端口 `18706 -> 8000`，数据库路径环境变量为 `HARVEST_DB_PATH=/app/var/harvester_index.db`。

## HTTP 接口清单

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/healthz` | 服务健康状态与当前活跃世代 / `config_hash` |
| `GET` | `/routes` | 已注册 HTTP 路由清单 |
| `POST` | `/api/v1/harvester/feed/publish` | 增量档期流解析、分片构建与 WAL 世代切换 |
| `POST` | `/api/v1/harvester/fault/revert` | 坏机故障分级、永久 Tombstone 写入与世代回滚 |
| `POST` | `/api/v1/harvester/fleet/search` | 单条或批量跨区机具档期检索与多路校准排序 |
| `GET` | `/api/v1/harvester/audit/recent` | 查询近期世代切换与坏机撤单回滚凭证 |
