# 变异测试报告（Order #17908 支付清结算性能与容量工程）

- **变异体总数**：18
- **成功检出拦截数**：18
- **检出率（Detection Rate）**：100.0%（验收门槛 >= 90.0%）
- **总耗时**：10.74s

| 编号 | 里程碑 | 注入文件 | 故障描述 | 验证用例 | 状态 |
|---|---|---|---|---|---|
| `MUT-01` | `M1` | `app/batch_ingest/service.py` | Batch ingest chunks multi-row INSERT by 1 row causing O(N) SQL regression (> 100 queries) | `test_13` | 检出拦截 (DETECTED) |
| `MUT-02` | `M1` | `app/batch_ingest/service.py` | Missing composite covering index idx_entries_merch_day_chan causes full table scan | `test_14 or test_31` | 检出拦截 (DETECTED) |
| `MUT-03` | `M1` | `app/batch_ingest/service.py` | Intra-batch duplicate idempotency_key filter disabled causing UNIQUE constraint failure or double insert | `test_15` | 检出拦截 (DETECTED) |
| `MUT-04` | `M1` | `app/batch_ingest/service.py` | Batch ingest skips inactive merchant check permitting cleared funds on frozen merchant | `test_16` | 检出拦截 (DETECTED) |
| `MUT-05` | `M1` | `app/batch_ingest/service.py` | Batch refund postings omit PLATFORM_FEE_REVENUE debit causing double-entry imbalance | `test_17` | 检出拦截 (DETECTED) |
| `MUT-06` | `M1` | `app/common/db.py` | Fee rounding truncates instead of half-up basis point integer cent formula | `test_04 or test_12` | 检出拦截 (DETECTED) |
| `MUT-07` | `M2` | `app/batch_ingest/service.py` | Batch ingest fails to update settlement_rollups table leaving materialized balances stale | `test_19 or test_21` | 检出拦截 (DETECTED) |
| `MUT-08` | `M2` | `app/rollup_ledger/service.py` | Single refund adds positive net_cents instead of subtracting in settlement_rollups | `test_06 or test_21` | 检出拦截 (DETECTED) |
| `MUT-09` | `M2` | `app/rollup_ledger/service.py` | rebuild_rollups omits DELETE before re-aggregating causing failure or duplicate sums | `test_22` | 检出拦截 (DETECTED) |
| `MUT-10` | `M2` | `app/rollup_ledger/service.py` | Conservation audit ignores debit-vs-credit imbalance in ledger_postings | `test_23` | 检出拦截 (DETECTED) |
| `MUT-11` | `M2` | `app/rollup_ledger/service.py` | Conservation audit ignores drift between clearing_entries and settlement_rollups | `test_22` | 检出拦截 (DETECTED) |
| `MUT-12` | `M3` | `app/admission/service.py` | Admission controller applies HEAVY_EXPORT token bucket to CORE_CLEARING dropping live payments | `test_27` | 检出拦截 (DETECTED) |
| `MUT-13` | `M3` | `app/admission/service.py` | Token bucket fails to cap refilled tokens at burst_capacity after idle period | `test_29` | 检出拦截 (DETECTED) |
| `MUT-14` | `M3` | `app/admission/service.py` | Retry-After header hardcodes 99s instead of exact deficit/refill ceiling | `test_25 or test_26` | 检出拦截 (DETECTED) |
| `MUT-15` | `M3` | `app/admission/service.py` | Token refill ignores VirtualClock advancement leaving bucket permanently empty | `test_26` | 检出拦截 (DETECTED) |
| `MUT-16` | `M4` | `app/capacity_probe/service.py` | Capacity stats omits 429 rejections from heavy_export_429 counter | `test_31` | 检出拦截 (DETECTED) |
| `MUT-17` | `M4` | `app/batch_ingest/service.py` | Batch ingest skips existing DB idempotency lookup allowing duplicate replay under concurrency | `test_15 or test_34` | 检出拦截 (DETECTED) |
| `MUT-18` | `M4` | `app/capacity_probe/service.py` | Capacity stats reports 0 for p95_sql_count_batch hiding SQL budget regressions | `test_31` | 检出拦截 (DETECTED) |
