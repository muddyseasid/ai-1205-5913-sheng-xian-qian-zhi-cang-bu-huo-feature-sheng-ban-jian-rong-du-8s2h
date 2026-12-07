# 数据字典 (`DATA-DICTIONARY.md`)

## 1. 输入事件流 (`SkuVelocityEvent`)

| 字段 | 类型 | 说明 | 示例 |
| --- | --- | --- | --- |
| `event_id` | `str` | 幂等去重事件标识 | `EV-1001` |
| `darkstore_id` | `str` | 前置仓编码 | `DS-SH-PD-01` |
| `city_region` | `str` | 同城大区标识 | `east-shanghai` |
| `sku_id` | `str` | 生鲜商品编码 | `SKU-LEAF-901` |
| `sku_category` | `str` | 生鲜品类分组 | `leafy_veg` |
| `temp_zone` | `str` | 温层 (`chilled`, `frozen`, `ambient`) | `chilled` |
| `event_ts` | `ISO-8601 UTC` | 事件发生时间戳 | `2026-12-05T09:35:00Z` |
| `schema_version` | `str` | 事件源契约版本 (`v1`, `v2`, `v3`) | `v2` |
| `metrics` | `dict[str, float]` | 原始动销/库存/损耗/效期/价格指标 | `{"qty_sold_1h": 18.0}` |

## 2. 前置仓心跳与降级码 (`DarkstoreHeartbeat` & `FallbackDecision`)

| 降级码 | 触发条件 | 处理动作 |
| --- | --- | --- |
| `LIVE_STREAM` | 心跳滞后 `<= 180s` 且五项核心特征齐全 | 直接采用实时 Welford 规约结果 |
| `DEGR_HEARTBEAT_SILENT` | 心跳缺失、状态为 `silent`/`offline`/`stalled` 或决策时刻滞后 `> 180s` | 屏蔽过期门店信号，启用三级大区-温层基线兜底 |
| `DEGR_EMPTY_STREAM` | 目标 SKU 在当前半开窗内无有效事件 | 使用三级优先级基线补齐全部特征并置 `zscore = 0.0`、`stale_signal_trust = 0.0` |
| `DEGR_PARTIAL_IMPUTE` | 心跳正常但部分指标列缺失 | 仅缺失列从大区基线补齐，其余列保留实时值 |
| `DEGR_STALE_SIGNAL_BLEND` | 心跳断流但仍存在断流前残留动销 | 按 `stale_signal_trust` 信任权重将残留观测与大区先验逐列加权混合，保留刚出现的爆单同时抑制长期残缺信号 |
| `DEGR_CONTRACT_STALE` | 观测事件所带 `config_hash` 与当前活跃哈希不匹配 | 标记契约漂移，按现行契约重新分箱重算补货分，并在行上保留旧指纹 `observed_config_hash` |
| `DEGR_FUTURE_LEAK_DROPPED` | 存在 `event_ts >= decision_ts` 事件被 PIT 拦截 | 丢弃未来事件后使用合法历史事件或兜底基线 |

### 2.1 心跳断流信任权重 (`stale_signal_trust`)

- 心跳滞后 `<= heartbeat_max_silence_sec`（默认 180s）时信任权重为 `1.0`，完全采用实时动销。
- 滞后超过静默预算后，权重在 `stale_blend_window_sec`（默认 900s）内从 `1.0` 线性衰减至 `min_stale_signal_trust`（默认 0.15），并以该下限封顶。
- 心跳滞后严格以 Point-in-Time `decision_ts` 为参考时刻重算（`DarkstoreHeartbeat.lag_reference_ts`），晚于决策时刻的心跳将滞后钳制为 0，杜绝未来信息参与断流判断。
- 断流期间存在残留观测时，每个规范列按 `trust * 观测值 + (1 - trust) * 大区先验` 混合；缺失列完全由先验补齐。补货紧迫度中的需求驱动分量（速度 z-score、速度分箱加成）同步乘以信任权重，避免残缺动销把商品排得过于靠前。

### 2.2 审计告警原因 (`FrameAuditRecord.alert_reasons`)

| 告警原因 | 触发条件 |
| --- | --- |
| `ALERT_FALLBACK_RATIO` | 帧内兜底行占比超过 `max_fallback_ratio_alert`（默认 0.35） |
| `ALERT_CONFIG_HASH_MISMATCH` | 帧的 `config_hash` 与审计账本绑定的活跃哈希不一致 |
| `ALERT_REGION_TEMP_ZONE_FULL_OUTAGE` | 同一 `(city_region, temp_zone)` 组内所有前置仓心跳全部断流；即使全站兜底占比低于阈值也强制告警，详情写入 `lineage_summary.region_temp_zone_full_outages` |

## 3. SQLite WAL 持久化表结构

- `contract_revision_gate`：单行乐观锁门控表（`gate_id = 1`, `current_revision`, `active_contract_id`, `active_config_hash`）。
- `replen_contract_versions`：契约版本主表（`contract_id`, `schema_version`, `revision`, `effective_from`, `effective_to`, `config_hash`, `payload_json`, `status`）。
- `replen_contract_events`：契约升版/回退操作审计流水表。
- `replen_frame_audit_ledger`：特征帧血缘与兜底占比审计台账表（`frame_id`, `decision_ts`, `config_hash`, `total_rows`, `fallback_rows`, `fallback_ratio`, `degradation_counts_json`, `lineage_json`）。

## 4. 补货紧迫度分解 (`AssembledFeatureRow.urgency_factors`)

| 因子 | 含义 |
| --- | --- |
| `hours_of_cover` | 可售库存 / 净动销速度的库存覆盖小时数（速度下限 0.5） |
| `cover_pressure` | 覆盖小时数越低压力越大，截断至 `[0, 5]` |
| `velocity_zscore` | 该 SKU 自身历史（禁止跨门店/SKU）的 Welford 速度 z-score |
| `demand_pressure` | `1.2 * max(0, zscore) * stale_signal_trust`，爆单加速信号并随断流信任度衰减 |
| `spoilage_penalty` | 损耗率惩罚 `spoilage * 3.0` |
| `bin_boost` | 速度单调分箱加成，随信任权重收缩 |
| `shelf_urgency` | 保质小时数越短越紧迫，截断至 `[0, 2]` |
| `stale_signal_trust` | 残留意销信任权重，最终分截断在 `[0.0, 10.0]` |
