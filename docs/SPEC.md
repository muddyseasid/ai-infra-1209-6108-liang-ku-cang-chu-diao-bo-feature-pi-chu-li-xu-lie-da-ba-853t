# 契约与接口规范

## 1. 数据模型与特征契约

### 1.1 规范化内部特征字段

所有外部版本在进入标准化与兜底计算前均统一到规范内部单位：

| 内部字段名 | 含义 | 规范单位 | 合法物理区间 |
| --- | --- | --- | --- |
| `grain_temp_c` | 仓内平均粮温 | 摄氏度 (`°C`) | `[-25.0, 65.0]` |
| `moisture_pct` | 粮食含水率 | 百分数 (`%`) | `[5.0, 32.0]` |
| `pest_per_kg` | 储粮虫口密度 | 头/公斤 (`head/kg`) | `[0.0, 200.0]` |
| `stock_tons` | 当前在仓粮重 | 公吨 (`ton`) | `[0.0, 50000.0]` |

### 1.2 `v1` 与 `v2` 契约对照

| 内部字段 | `v1` 字段与单位 | `v2` 字段与单位 | 换算公式（`v1 -> v2`） |
| --- | --- | --- | --- |
| `grain_temp_c` | `temp_celsius` (`°C`) | `core_temp_c` (`°C`) | `1:1` |
| `moisture_pct` | `moisture_pct` (`%`) | `moisture_permille` (`‰`) | `v2 = v1 * 10.0` |
| `pest_per_kg` | `pest_per_kg` (`head/kg`) | `pest_density_idx` (`head/kg`) | `1:1` |
| `stock_tons` | `stock_tons` (`ton`) | `stock_kg` (`kg`) | `v2 = v1 * 1000.0` |
| 温度分箱 | `temp_grade_v1` (`[15, 25]`) | `thermal_band_v2` (`[10, 18, 24, 30]`) | 按半开右边界重分箱 |
| 水分分箱 | `moisture_grade_v1` (`[12.5, 14.5]`) | `humidity_band_v2` (`[11.5, 13.0, 14.0, 15.5]`) | 按半开右边界重分箱 |

## 2. 时间窗与时间点截断规则

1. **半开时间窗**：每个聚合分桶定义为 `[win_start, win_end)`，事件时间戳满足 `win_start <= event_epoch < win_end` 时归入该窗。当 `event_epoch == win_end` 时严格归属下一个相邻时间窗，绝不重复计入。
2. **时间点截断**：给定调拨决策时刻 `decision_epoch`：
   - 遥测分桶仅保留 `window_end_epoch <= decision_epoch` 且最晚可用时刻不超界的记录；
   - 质检化验单必须同时满足 `sampled_at_epoch <= decision_epoch` 与 `available_at_epoch <= decision_epoch`，且剔除标记为 `outbound_label=true` 或晚于 `decision_epoch` 签发的记录。

## 3. 分级断流兜底优先级

### 3.1 残缺读数可信边界（断流标记）

每个决策时间窗 `[decision_epoch-window_sec, decision_epoch)` 内，以通过解析与时间点（PIT）守卫的有效读数条数 `event_count` 作为可信边界，整窗满在线基准为 `FULL_WINDOW_EVENT_THRESHOLD = 3`：

| 窗内有效读数 `event_count` | `stream_state` | `stream_cutoff` | 处理路径 |
| --- | --- | --- | --- |
| `>= 3` | `online` | `false` | 在线传感器聚合值，走 `live_sensor` |
| `1 <= n < 3` | `intermittent` | `true` | 残缺收缩路径 `partial_shrinkage_*`，并从库区健康均值中剔除 |
| `0`（无观测桶） | `offline` | `true` | 全量断流级联兜底 |

- 残缺仓的数值按凸组合向**本仓**基线收缩，保证结果严格落在本仓观测与基线之间：
  `value = w·本仓观测 + (1-w)·基线`，其中观测权重 `w = event_count / 3`（1 条→1/3，2 条→2/3），基线权重 `1-w` 随结果一并返回。
- 基线只取**本仓所属气候片区基线**（`partial_shrinkage_climate`），片区基线缺失时退到**全局安全先验**（`partial_shrinkage_global`）；收缩路径不引用同库区其他仓，因此同库其他仓断流或恢复时本仓等级与数值仍可逐帧复现。
- 统计型高能量离群（`z_energy_exceeded`）但未越物理界的残缺读数仍按收缩处理并保留 `ood_flagged` 告警；仅当出现硬性物理界越界（`physical_bound_breach`，如粮温 190°C）时才丢弃读数、走全量替换级联。
- 探头在下一帧恢复到 `>= 3` 条读数即回到 `online` 在线路径；已落盘的历史帧保持原样不可变。

### 3.2 全量断流兜底优先级

当目标粮仓在当前决策时间窗内缺失传感器读数（`offline`）或触发硬性物理界越界替换时，按以下顺序逐级回填：

1. `live_sensor`：当前窗内有效在线传感器聚合值（优先级最高）；
2. `depot_mean`：同库区 (`depot_id`) 内其他**满在线、非离群健康**粮仓均值（残缺仓不参与均值）；
3. `climate_baseline`：同气候片区 (`climate_zone`) 历史基线；
4. `global_prior`：当前活跃契约声明的全局安全先验。

## 4. HTTP 接口协议

- `GET /healthz`：返回 `status`、`active_version`、`revision`、`schema_digest`、`degraded_storage`。
- `GET /routes`：返回所有受支持的 HTTP 方法与路径列表。
- `POST /api/features/frame`：请求体包含 `decision_epoch`、`window_sec`、`silos`、`telemetry_events`、`lab_inspections`、`regional_baselines`（可选 `source_version`、`target_version`、`historical_series`）；返回完整调拨特征帧、覆盖率指标、离群标记、降级明细与审计 ID。
- `POST /api/contract/upgrade`：请求体包含 `target_version`、`expected_revision`、`operator`、`reason`；若 `expected_revision` 过期返回 `409 Conflict` 与 `OPTIMISTIC_LOCK_CONFLICT` 错误码，否则返回更新后的契约快照及失效模块列表。
- `POST /api/contract/rollback`：请求体包含 `target_version`、`expected_revision`、`operator`、`reason`；原子回滚版本并触发下游缓存失效。
- `GET /api/features/audit?limit=10`：查询最近的调拨特征帧审计记录与契约摘要绑定信息。

## 5. CLI 子命令

- `demo`：执行正常调拨特征帧生成、`v1 -> v2` 升版传播及 `v2 -> v1` 回滚验证。
- `degraded`：执行脏传感器离群拒识、断流分层兜底、空活跃集安全指标与只读路径降级演练。
- `build-frame`：从指定 JSON 文件构建调拨推荐特征帧并落盘审计快照。
- `upgrade-contract` / `rollback-contract`：命令行触发带乐观锁检查的契约升版与回滚。
- `inspect-audit`：查看 SQLite WAL 审计台账记录。
