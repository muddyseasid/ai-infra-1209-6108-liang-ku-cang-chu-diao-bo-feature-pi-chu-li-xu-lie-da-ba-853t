> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# grain_silo_feats — 粮库仓储调拨推荐线上特征升版兼容与断流兜底系统

面向粮食储备库跨库调拨推荐场景的纯 Python 3.11 标准库特征服务。系统接收仓廒粮温、水分、虫情遥测流与历史化验记录，在严格时间点截断下完成 `v1`/`v2` 特征契约升版适配、在线稳健标准化、传感器离群拒识与分级气候片区兜底，并将调拨推荐特征帧连同契约摘要写入 SQLite WAL 持久化台账与原子 JSON 快照。

## 核心能力

- **半开时间窗遥测分桶 (`silo_event_reader`)**：按严格半开区间 `[win_start, win_end)` 聚合多源粮库传感器事件，防止窗边界重复计入或遗漏。
- **时间点防穿越守卫 (`moisture_pit_guard`)**：基于 `available_at_epoch <= decision_epoch` 阻断未来出库质检标签与延迟到达的水分化验结果泄露到历史调拨特征帧。
- **契约版本注册与失效传播 (`contract_registry`)**：通过 SQLite WAL `BEGIN IMMEDIATE` 乐观锁执行 `v1` 与 `v2` 契约升级或回滚，计算确定性 `schema_digest` 并向转换桥、标准化器与片区兜底层同步失效缓存。
- **双版本特征契约桥 (`schema_bridge_v1v2`)**：完成字段改名、单位换算（含水率百分数与千分比、储量吨与公斤）及分箱边界双向兼容映射。
- **稳健在线标准化与离群拒识 (`welford_scaler_ops`)**：采用 Welford 在线方差算法避免大偏置序列相消及常数列除零，保证单仓与混合填充批处理特征输出一致，并对损坏传感器尖峰打标离群能量值。
- **分层断流兜底与残缺窗收缩 (`regional_fallback`)**：传感器断流或新仓入网冷启动时按「同库区均值 → 同气候片区基线 → 全局安全先验」顺序回填；对整窗仅 1–2 条有效读数的残缺仓先降级为 `intermittent` 并打 `stream_cutoff` 断流标记，再把本仓观测按 `event_count/3` 权重向本仓片区基线凸收缩（`partial_shrinkage_*`），单条偏高读数无法顶高急调优先级，又不抹掉真实发热；并在空活跃集或零正样本分桶下安全计算覆盖率指标。
- **审计台账与原子落盘 (`feature_frame_audit`)**：绑定当前 `schema_digest` 缓存审计记录并以 `fsync + os.replace` 原子写入 JSON 快照。

## 快速开始

### 本地运行（仅需 Python 3.11+，无第三方依赖）

```bash
# 运行完整端到端演示（正常流与版本升版回滚）
PYTHONPATH=src python3 -m grain_silo_feats.cli demo

# 运行断流与只读存储降级演示
PYTHONPATH=src python3 -m grain_silo_feats.cli degraded

# 构建指定粮仓在决策时刻的调拨推荐特征帧
PYTHONPATH=src python3 -m grain_silo_feats.cli build-frame \
  --telemetry sample_data/silo_telemetry.json \
  --baselines sample_data/regional_baselines.json \
  --decision-epoch 1733457600 \
  --window-sec 3600

# 升级与回滚特征契约版本
PYTHONPATH=src python3 -m grain_silo_feats.cli upgrade-contract --target-version v2 --expected-revision 1
PYTHONPATH=src python3 -m grain_silo_feats.cli rollback-contract --target-version v1 --expected-revision 2

# 查询已落盘的特征帧审计摘要
PYTHONPATH=src python3 -m grain_silo_feats.cli inspect-audit --limit 10
```

### 启动 HTTP 服务

```bash
PYTHONPATH=src python3 -m grain_silo_feats.server --host 0.0.0.0 --port 8000
```

### Docker Compose 启动

```bash
docker compose up --build -d
curl -s http://127.0.0.1:18808/healthz
curl -s http://127.0.0.1:18808/routes
```

### 运行全部单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

## HTTP 接口概览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/healthz` | 服务健康状态、活跃契约版本与存储模式检查 |
| `GET` | `/routes` | 返回当前可用接口清单 |
| `POST` | `/api/features/frame` | 输入遥测、化验记录与片区基线，输出标准化调拨特征帧 |
| `POST` | `/api/contract/upgrade` | 携带乐观锁版本号升级契约并触发下游缓存失效 |
| `POST` | `/api/contract/rollback` | 回滚特征契约版本并同步更新 `schema_digest` |
| `GET` | `/api/features/audit` | 查询近期特征帧审计记录与降级汇总 |

## 目录结构

- `configs/silo_feature_contracts.json`：`v1` / `v2` 特征契约、单位换算与分箱边界定义
- `docs/DESIGN.md`：模块边界、依赖拓扑与失效传播设计说明
- `docs/SPEC.md`：数据结构、契约版本规则与 HTTP/CLI 接口规范
- `src/grain_silo_feats/`：核心存储、7 个独立领域子包、CLI 与 HTTP 服务
- `sample_data/`：正常遥测流、片区基线与脏传感器样本数据
- `tests/`：7 个模块级单元测试套件与端到端集成测试
