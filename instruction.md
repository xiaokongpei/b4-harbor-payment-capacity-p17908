# Harbor 任务说明：支付清结算核心账本批量入账、增量预聚合与分级准入容量工程（#17908）

## 1. 业务背景与工程瓶颈
现有支付清结算后端在低并发单笔场景下功能完备（100% 通过 12 项历史支付入账、复式记账、退款冲正与对账单导出回归基线），但在日切高峰期面临四大相互耦合的性能与容量瓶颈：
1. **批量入账 N+1 数据库往返与缺失复合索引（`app/batch_ingest/service.py`）**：批量清算接口逐笔查询商户费率、逐笔查重并逐条插入 `clearing_entries` 与 `ledger_postings`，100 笔批次触发 500+ 条 SQL 语句且伴随全表扫描。
2. **全表聚合扫描导致商户余额与日切轧差退化（`app/rollup_ledger/service.py`）**：每次查询商户可结算净额与渠道日切汇总均对 `clearing_entries` 做 `O(N)` 全表 `SUM` 扫描，`settlement_rollups` 物化预聚合表未维护。
3. **重型历史流水导出挤占核心清算通道（`app/admission/service.py`）**：大跨度历史账单导出无分级限流保护，高峰突发导出洪峰与核心清算争抢资源。
4. **16 线程并发入账写锁竞争与容量遥测缺失（`app/capacity_probe/service.py`）**：缺乏高并发压测探针、SQL 复杂度预算遥测及「复式分录 `ledger_postings` vs 明细 `clearing_entries` vs 物化汇总 `settlement_rollups`」全局分币（integer cents）零漂移核验。

## 2. 会计与分币精度铁律
- 金额一律以**整数分（integer cents）**存储与运算，严禁浮点金额运算。
- 手续费计算公式（基点 `fee_bps`，`10000 bps = 100%`）：
  - 正向支付（`PAYMENT`）：`fee_cents = (gross_cents * fee_bps + 5000) // 10000`（四舍五入至整数分），`net_cents = gross_cents - fee_cents`；复式分录为 `DEBIT CHANNEL_RECEIVABLE = gross_cents`，`CREDIT MERCHANT_PAYABLE = net_cents` + `CREDIT PLATFORM_FEE_REVENUE = fee_cents`（当 `fee_cents > 0`）。
  - 退款冲正（`REFUND`）：按传入的正数退款金额 `gross_cents` 计算退还手续费 `fee_cents = (gross_cents * fee_bps + 5000) // 10000`，商户净扣减 `net_cents = -(gross_cents - fee_cents)`（在 `clearing_entries` 中以带符号净影响落盘：`gross_cents` 记负数 `-gross_cents`、`fee_cents` 记负数 `-fee_cents`、`net_cents` 记负数 `-(gross_cents - fee_cents)`），复式分录反向记 `DEBIT MERCHANT_PAYABLE` + `DEBIT PLATFORM_FEE_REVENUE` == `CREDIT CHANNEL_RECEIVABLE`，严格维持全局 `SUM(DEBIT) == SUM(CREDIT)`。

## 3. 四阶段耦合里程碑要求（M1 → M4）

### M1：覆盖索引与单事务多值批量清算消除 N+1（`app/batch_ingest/service.py`）
- 建立复合覆盖索引 `idx_entries_merch_day_chan ON clearing_entries(merchant_id, cutoff_day, channel)` 与 `idx_postings_day_acct ON ledger_postings(cutoff_day, account_code)`，确保按商户+日切日+渠道查询时 `EXPLAIN QUERY PLAN` 命中索引（`USING INDEX`），消除全表扫描。
- 将批量清算重构为单次 `BEGIN IMMEDIATE` 事务内的集合化处理：批量预取关联商户状态/费率、批量预取已存在 `idempotency_key`（同时去重同批次内重复 `idempotency_key`），采用多行 `VALUES` 批量写入 `clearing_entries`、`ledger_postings` 并同步增量更新 `settlement_rollups`。
- **确定性 SQL 复杂度预算**：通过 SQLite `set_trace_callback` 实测，单批 100 笔新交易入账执行的总 SQL 语句数必须严格 `<= 12`（`O(1)` 常数级 SQL 往返，相较基线 500+ 条降低 40 倍以上）。

### M2：增量物化预聚合账本与分币守恒对账（`app/rollup_ledger/service.py`）
- 在单笔入账与批量入账同一事务内原子增量 `UPSERT` 更新 `settlement_rollups`（维度：`(merchant_id, cutoff_day, channel)`，维护 `tx_count, refund_count, gross_cents, fee_cents, net_payable_cents`）。
- 支持 `rebuild_rollups()` 从历史明细幂等全量重建预聚合表（重跑多次结果完全一致）。
- 商户余额查询（`GET /v1/merchants/{merchant_id}/balance`）与日切渠道轧差查询（`GET /v1/settlements/cutoff/{cutoff_day}`）直接走 `settlement_rollups` 索引读取，无论历史累积多少千笔交易，单次查询 SQL 数严格 `<= 4`。
- 对账审计接口（`GET /v1/ledger/conservation`）核验全局复式借贷平衡（`total_debit_cents == total_credit_cents`）及 `clearing_entries` 与 `settlement_rollups` 逐商户分币零误差（`drift_cents == 0`）。

### M3：基于 `VirtualClock` 的分级令牌桶准入控制（`app/admission/service.py`）
- 基于可注入确定性时钟 `VirtualClock` 实现双层准入控制器：
  - `CORE_CLEARING` 核心通道（单笔/批量入账、商户余额、日切轧差）：享有独立高优保底配额，即使在历史导出洪峰打满的情况下也**绝不误杀（0 笔 HTTP 429）**。
  - `HEAVY_EXPORT` 重型报表通道（`GET /v1/exports/statements`）：采用确定性令牌桶限流（默认桶容量 `burst_capacity = 3`，补充速率 `refill_rate_per_sec = 1.0`）。当令牌不足 `1.0` 时立即拒绝并返回 HTTP `429`，响应头必须携带精确计算的整数秒 `Retry-After`（`ceil((1.0 - tokens) / refill_rate_per_sec)`，最小为 `1`）；当 `VirtualClock` 推进 `Retry-After` 秒后请求必须立即恢复放行。

### M4：16 线程并发容量压测探针与 SLA 遥测（`app/capacity_probe/service.py`）
- 记录各分级接口请求计数、429 拦截计数、SQL 语句数分位数（`p95_sql_count_core`）与耗时微秒分位数（`p95_latency_us_core`），通过 `GET /v1/capacity/stats` 暴露确定性容量指标。
- 实现 `POST /v1/capacity/stress-probe`：在服务内或客户端驱动 16 线程并发混合负载（批量支付、退款冲正、重复幂等键重试、重型导出洪峰与实时余额查询），要求并发执行零锁死、核心清算成功率 100%、幂等重放零双花、全局复式借贷与预聚合汇总 `0` 分币漂移。

## 4. 验收判分命令
- 空提交校验：`bash tests/test.sh`（预期退出码非 0，`/logs/verifier/reward.txt` 为 `0`）
- 参考解校验：`bash solution/solve.sh && bash tests/test.sh`（预期退出码 0，`/logs/verifier/reward.txt` 为 `1`，36 项测试全通过）
