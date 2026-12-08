# 系统设计说明

## 1. 背景与目标

粮食储备库在跨库调拨推荐线上推理阶段，需要实时聚合各仓廒的粮温、水分、虫情传感器遥测流与历史化验信息。生产环境中经常面临四类核心挑战：

1. **特征契约演进兼容**：推荐模型从 `v1` 升级到 `v2` 时，存在字段改名、单位变更（水分百分数与千分比、储量公吨与公斤）以及分箱边界调整，必须支持平滑升级与即时回滚。
2. **历史时间点一致性**：离线回放与线上准实时特征组装必须严格遵守时间点截断规则，任何晚于决策时刻才入库或才签发的出库质检标签与水分化验记录都不能参与历史特征计算。
3. **数值稳定性与异常传感防护**：粮库传感器存在大偏置微波动读数、停滞常数列与故障尖峰，需要在线稳健标准化、离群能量标记以及单仓与批处理输出一致。
4. **传感器断流与冷启动降级**：遇到通讯中断或新入网粮仓缺失遥测数据时，需按库区、气候片区、全局先验逐级回填，并在极端空活跃集场景下保证覆盖率与风险指标计算安全。

## 2. 分层模块与无环依赖图

项目在 `src/grain_silo_feats/` 下划分 7 个物理隔离的领域子包与 1 个底层存储模块 `core/silo_wal_store.py`。跨模块仅允许导入公开门面（`__init__.py`、`contracts.py`、`service.py`），禁止穿透私有实现文件。

```text
silo_event_reader              contract_registry (SQLite WAL)
        │                               │
        ▼                               ├──► schema_bridge_v1v2
moisture_pit_guard ─────────────────────┤         │
                                        ├──► welford_scaler_ops
                                        │         │
                                        └──► regional_fallback
                                                  │
                                                  ▼
                                         feature_frame_audit
```

### 各子包职责边界

- `silo_event_reader`：解析仓廒遥测事件，校验基础字段，执行严格半开时间窗 `[win_start, win_end)` 聚合分桶，保证处于边界时刻的事件仅归属下一个时间窗。
- `moisture_pit_guard`：依据决策时刻 `decision_epoch` 对遥测桶与质检化验记录执行时间点截断，仅采纳 `available_at_epoch <= decision_epoch` 的观测值，完全隔离未来出库质检标签与延迟化验单。
- `contract_registry`：通过 SQLite WAL 的 `BEGIN IMMEDIATE` 事务与 `expected_revision` 乐观锁管理 `v1`/`v2` 契约切换与回滚，基于规范化 JSON 生成确定性 `schema_digest`，并向已订阅的下游服务推送失效通知。
- `schema_bridge_v1v2`：按当前活跃契约执行 `v1` 与 `v2` 字段改名、单位换算及分箱边界映射；内部缓存以 `schema_digest` 为键，契约变更即失效重建。
- `welford_scaler_ops`：采用 Welford 在线算法估计均值与方差，防止大偏置序列数值相消及零方差除零；通过逐仓固定顺序掩码规约保证单仓推理与混合填充批推理结果完全一致；对越界或高能量离群传感器读数进行标记与安全裁剪。
- `regional_fallback`：按「同库区均值 → 同气候片区基线 → 全局安全先验」三级级联回填断流粮仓与冷启动粮仓特征，同时在空活跃传感集或零正样本分桶下输出有界安全指标。
- `feature_frame_audit`：将最终调拨推荐特征帧、降级明细、离群告警及契约摘要写入 SQLite WAL 审计表，并以临时文件 `fsync + os.replace` 方式原子落盘为 JSON 快照。

## 3. 契约版本失效传播机制

当 `contract_registry` 完成版本升级（`v1 -> v2`）或回滚（`v2 -> v1`）并提交 SQLite WAL 事务后：

1. 重新计算目标版本契约的 SHA-256 摘要 `schema_digest`。
2. 沿订阅列表依次通知 `schema_bridge_v1v2`、`welford_scaler_ops`、`regional_fallback` 清理本地缓存并记录失效回执。
3. 下游服务在每次执行特征计算时也会主动核对入参中的 `schema_digest` 与本地缓存摘要，即使未经过主动推送也会自动触发缓存失效与重建，杜绝陈旧状态残留。

## 4. 存储降级与容错策略

- **SQLite WAL 与并发安全**：所有写操作通过 `BEGIN IMMEDIATE` 获取写锁并校验 `revision == expected_revision`，冲突时抛出明确错误码而不覆盖其他提交。
- **只读路径自动退避**：当配置的数据库路径所在目录不可写或被普通文件阻断时，`SiloWalStore` 自动回退至系统临时目录中的可写副本，并在健康检查与 CLI 输出中显式标注 `degraded_storage=true`。
- **原子 JSON 写入**：审计快照先写入同目录临时文件并调用 `os.fsync`，再通过 `os.replace` 原子替换目标文件；若目标审计目录不可写则回退至临时目录，确保不产生半截文件。
