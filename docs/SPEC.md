# 技术规范与契约协议 (`SPEC.md`)

## 1. 运行约束

- 运行时：Python 3.11+ 纯标准库，禁止任何第三方包导入。
- 持久化：SQLite WAL 模式（`PRAGMA journal_mode=WAL`、`PRAGMA busy_timeout=5000`），写事务采用 `BEGIN IMMEDIATE`。
- 快照输出：先写入同目录临时文件并 `os.fsync`，随后通过 `os.replace` 原子替换目标文件。

## 2. 跨版本特征契约映射

`binning_schema_bridge` 将 `v1`、`v2`、`v3` 事件流统一映射至规范特征列：

| 规范列 (`v3`) | `v1` 历史列名 | `v2` 历史列名 | 物理含义与取值边界 |
| --- | --- | --- | --- |
| `net_velocity_units_hr` | `qty_sold_1h` | `rolling_unit_velocity` | 小时净动销件数，非负截断 `>= 0.0` |
| `sellable_stock_qty` | `on_hand` | `avail_stock` | 前置仓可售库存件数，非负截断 `>= 0.0` |
| `spoilage_loss_rate` | `waste_ratio` | `shrink_rate` | 损耗率，截断至 `[0.0, 1.0]` |
| `remaining_shelf_hours` | `shelf_life_h` | `ttl_hours` | 剩余可售保质小时数 |
| `price_cents_offset` | `unit_price_fen` | `tag_price_cents` | 含 `1e5` 量级偏移基准的标价（分） |

## 3. 契约哈希广播与失效规则

1. `replen_contract_store` 在 `BEGIN IMMEDIATE` 事务中检查 `expected_revision == current_revision` 与半开区间 `[effective_from, effective_to)` 无重叠。
2. 事务提交后生成 16 位十六进制 `config_hash`，立即同步推送至：
   - `binning_schema_bridge.apply_contract_binding(...)`
   - `outage_baseline_fallback.notify_contract_hash_changed(...)`
   - `replen_frame_audit.bind_active_config_hash(...)`
3. 任何携带过期 `config_hash` 调用分箱桥接的行为直接抛出 `ContractBindingError`；审计账本对 `frame.config_hash != active_config_hash` 的帧自动置位 `alert_triggered = true`。

## 4. Point-in-Time 与拼批不变性规则

- 所有输入事件必须先经 `event_ts < decision_ts` 严格过滤，等于或晚于 `decision_ts` 的事件归入 `quarantined_event_ids` 并附加 `DEGR_FUTURE_LEAK_DROPPED`。
- 单行特征规约严格限定在该 `(darkstore_id, sku_id)` 自身截止前历史事件集合内计算，禁止跨门店或跨 SKU 计算批内均值方差。

## 5. 心跳断流判定与残留意销混合规则

1. 心跳静默滞后必须以 Point-in-Time `decision_ts` 为唯一参考时刻计算（`reanchor_heartbeat_to_decision`），晚于决策时刻的心跳时间戳将滞后钳制为 `0`；禁止以 `window_end` 或墙钟“当前时刻”作为断流判据，防止未来信息混入。
2. 滞后不超过 `heartbeat_max_silence_sec` 时 `stale_signal_trust = 1.0`；超过静默预算后在 `stale_blend_window_sec` 内线性衰减到 `min_stale_signal_trust` 并封顶。心跳缺失时信任权重取下限。
3. 断流但存在截止前残留动销时，禁止整列回退大区先验；每个规范列按 `trust * 观测 + (1-trust) * 先验` 加权混合并附加 `DEGR_STALE_SIGNAL_BLEND`，使刚停跳的爆单信号得以保留，而长期残缺信号被先验主导。
4. 补货紧迫度的需求驱动分量（速度 z-score 与速度分箱加成）必须乘以 `stale_signal_trust`，最终分仍截断在 `[0.0, 10.0]`；断流期间被混合/补齐的速度列其 z-score 归零。

## 6. 契约指纹漂移与大区-温层全断审计

1. 观测事件携带的指纹与活跃 `config_hash` 不一致时，行特征一律按现行契约重新分箱与重算补货分，同时在 `AssembledFeatureRow.observed_config_hash` 保留旧指纹并置位 `DEGR_CONTRACT_STALE`；旧指纹下缓存的兜底结果在哈希变更时整体失效（`notify_contract_hash_changed` 清空决策缓存）。
2. 审计 `alert_triggered` 由可枚举的 `alert_reasons` 支撑：`ALERT_FALLBACK_RATIO`、`ALERT_CONFIG_HASH_MISMATCH`、`ALERT_REGION_TEMP_ZONE_FULL_OUTAGE`。
3. 只要某 `(city_region, temp_zone)` 组内出现过的所有前置仓均带 `DEGR_HEARTBEAT_SILENT`，无论该帧全站兜底占比是否低于 `max_fallback_ratio_alert`，都必须置位 `ALERT_REGION_TEMP_ZONE_FULL_OUTAGE`，受影响仓清单写入 `lineage_summary.region_temp_zone_full_outages`。
