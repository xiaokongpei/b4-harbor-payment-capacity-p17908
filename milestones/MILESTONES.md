# 里程碑拆解与依赖拓扑（#17908 支付清结算性能与容量工程）

```mermaid
flowchart LR
    M1["M1: 覆盖索引与单事务批量入账 (消除 N+1)"] --> M2["M2: 增量物化预聚合与复式分币守恒"]
    M1 --> M3["M3: VirtualClock 分级令牌桶准入控制"]
    M2 --> M4["M4: 16 线程并发压测探针与 SQL 预算遥测"]
    M3 --> M4
```

| 里程碑 | 核心目标 | 前置依赖 | 检查点脚本 | 对应判分用例 |
|---|---|---|---|---|
| `M1` | 复合覆盖索引、单事务多值批量入账（100 笔批次 SQL `<= 12`）、批次内外幂等去重与原子回滚 | 无 | `milestones/checkpoints/check_m1.py` | `test_13` – `test_18`（6 项） |
| `M2` | `settlement_rollups` 原子增量更新、历史幂等重建、`O(1)` 余额/日切轧差与全局分币守恒审计 | `M1` | `milestones/checkpoints/check_m2.py` | `test_19` – `test_24`（6 项） |
| `M3` | `VirtualClock` 双层令牌桶、重型导出 HTTP 429 + 精确 `Retry-After`、核心清算零误杀隔离 | `M1` | `milestones/checkpoints/check_m3.py` | `test_25` – `test_30`（6 项） |
| `M4` | 16 线程高并发混合压测探针、并发幂等风暴防双花、分位数容量遥测 `/v1/capacity/stats` | `M2`, `M3` | `milestones/checkpoints/check_m4.py` | `test_31` – `test_36`（6 项） |
