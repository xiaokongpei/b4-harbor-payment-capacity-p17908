#!/usr/bin/env python3
"""Run 18 targeted domain mutants against tests/test_outputs.py for Order #17908."""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]

MUTANTS: list[dict[str, str]] = [
    {
        "id": "MUT-01",
        "milestone": "M1",
        "file": "app/batch_ingest/service.py",
        "description": "Batch ingest chunks multi-row INSERT by 1 row causing O(N) SQL regression (> 100 queries)",
        "target": "for start in range(0, len(to_insert), 400):",
        "replacement": "for start in range(0, len(to_insert), 1):",
        "tests": "test_13",
    },
    {
        "id": "MUT-02",
        "milestone": "M1",
        "file": "app/batch_ingest/service.py",
        "description": "Missing composite covering index idx_entries_merch_day_chan causes full table scan",
        "target": "CREATE INDEX IF NOT EXISTS idx_entries_merch_day_chan",
        "replacement": "CREATE INDEX IF NOT EXISTS idx_unused_dummy_1",
        "tests": "test_14 or test_31",
    },
    {
        "id": "MUT-03",
        "milestone": "M1",
        "file": "app/batch_ingest/service.py",
        "description": "Intra-batch duplicate idempotency_key filter disabled causing UNIQUE constraint failure or double insert",
        "target": "if ikey in seen_in_payload:",
        "replacement": "if False and ikey in seen_in_payload:",
        "tests": "test_15",
    },
    {
        "id": "MUT-04",
        "milestone": "M1",
        "file": "app/batch_ingest/service.py",
        "description": "Batch ingest skips inactive merchant check permitting cleared funds on frozen merchant",
        "target": "if merch_map[mid][1] != 1:",
        "replacement": "if False and merch_map[mid][1] != 1:",
        "tests": "test_16",
    },
    {
        "id": "MUT-05",
        "milestone": "M1",
        "file": "app/batch_ingest/service.py",
        "description": "Batch refund postings omit PLATFORM_FEE_REVENUE debit causing double-entry imbalance",
        "target": 'postings_tuples.append((eid, "PLATFORM_FEE_REVENUE", "DEBIT", x["abs_fee"], cday, ts))',
        "replacement": "pass",
        "tests": "test_17",
    },
    {
        "id": "MUT-06",
        "milestone": "M1",
        "file": "app/common/db.py",
        "description": "Fee rounding truncates instead of half-up basis point integer cent formula",
        "target": "return (int(gross_cents) * int(fee_bps) + 5000) // 10000",
        "replacement": "return (int(gross_cents) * int(fee_bps)) // 10000 + 1",
        "tests": "test_04 or test_12",
    },
    {
        "id": "MUT-07",
        "milestone": "M2",
        "file": "app/batch_ingest/service.py",
        "description": "Batch ingest fails to update settlement_rollups table leaving materialized balances stale",
        "target": "r_items = list(rollup_agg.items())",
        "replacement": "r_items = []",
        "tests": "test_19 or test_21",
    },
    {
        "id": "MUT-08",
        "milestone": "M2",
        "file": "app/rollup_ledger/service.py",
        "description": "Single refund adds positive net_cents instead of subtracting in settlement_rollups",
        "target": "signed_gross, signed_fee, signed_net = -abs_gross, -abs_fee, -abs_net",
        "replacement": "signed_gross, signed_fee, signed_net = -abs_gross, -abs_fee, abs_net",
        "tests": "test_06 or test_21",
    },
    {
        "id": "MUT-09",
        "milestone": "M2",
        "file": "app/rollup_ledger/service.py",
        "description": "rebuild_rollups omits DELETE before re-aggregating causing failure or duplicate sums",
        "target": 'conn.execute("DELETE FROM settlement_rollups")',
        "replacement": "pass",
        "tests": "test_22",
    },
    {
        "id": "MUT-10",
        "milestone": "M2",
        "file": "app/rollup_ledger/service.py",
        "description": "Conservation audit ignores debit-vs-credit imbalance in ledger_postings",
        "target": "double_entry_diff = abs(debits - credits)",
        "replacement": "double_entry_diff = 0",
        "tests": "test_23",
    },
    {
        "id": "MUT-11",
        "milestone": "M2",
        "file": "app/rollup_ledger/service.py",
        "description": "Conservation audit ignores drift between clearing_entries and settlement_rollups",
        "target": 'rollup_net_diff = abs(int(e_row["net_cents"]) - int(r_row["net_cents"]))',
        "replacement": "rollup_net_diff = 0; per_merch_drifts = []",
        "tests": "test_22",
    },
    {
        "id": "MUT-12",
        "milestone": "M3",
        "file": "app/admission/service.py",
        "description": "Admission controller applies HEAVY_EXPORT token bucket to CORE_CLEARING dropping live payments",
        "target": 'if tier == "CORE_CLEARING":',
        "replacement": 'if tier == "NEVER_MATCH_CORE":',
        "tests": "test_27",
    },
    {
        "id": "MUT-13",
        "milestone": "M3",
        "file": "app/admission/service.py",
        "description": "Token bucket fails to cap refilled tokens at burst_capacity after idle period",
        "target": "self._tokens = min(float(self._burst), self._tokens + elapsed * self._refill_per_sec)",
        "replacement": "self._tokens = self._tokens + elapsed * self._refill_per_sec",
        "tests": "test_29",
    },
    {
        "id": "MUT-14",
        "milestone": "M3",
        "file": "app/admission/service.py",
        "description": "Retry-After header hardcodes 99s instead of exact deficit/refill ceiling",
        "target": "retry_after = max(1, int(math.ceil((deficit - 1e-9) / self._refill_per_sec)))",
        "replacement": "retry_after = 99",
        "tests": "test_25 or test_26",
    },
    {
        "id": "MUT-15",
        "milestone": "M3",
        "file": "app/admission/service.py",
        "description": "Token refill ignores VirtualClock advancement leaving bucket permanently empty",
        "target": "elapsed = max(0.0, now_s - self._last_refill_sec)",
        "replacement": "elapsed = 0.0",
        "tests": "test_26",
    },
    {
        "id": "MUT-16",
        "milestone": "M4",
        "file": "app/capacity_probe/service.py",
        "description": "Capacity stats omits 429 rejections from heavy_export_429 counter",
        "target": 'exp_429 = [s for s in snap if s["tier"] == "HEAVY_EXPORT" and s["status_code"] == 429]',
        "replacement": "exp_429 = []",
        "tests": "test_31",
    },
    {
        "id": "MUT-17",
        "milestone": "M4",
        "file": "app/batch_ingest/service.py",
        "description": "Batch ingest skips existing DB idempotency lookup allowing duplicate replay under concurrency",
        "target": 'existing_keys.update(str(r["idempotency_key"]) for r in found)',
        "replacement": "pass",
        "tests": "test_15 or test_34",
    },
    {
        "id": "MUT-18",
        "milestone": "M4",
        "file": "app/capacity_probe/service.py",
        "description": "Capacity stats reports 0 for p95_sql_count_batch hiding SQL budget regressions",
        "target": '"p95_sql_count_batch": _percentile(batch_sql, 0.95),',
        "replacement": '"p95_sql_count_batch": 0,',
        "tests": "test_31",
    },
]


def main() -> int:
    verif_dir = ROOT / "verification"
    verif_dir.mkdir(parents=True, exist_ok=True)
    results = []
    detected_count = 0
    t0 = time.monotonic()

    with tempfile.TemporaryDirectory(prefix="harbor_pay_mut_") as tmpdir:
        base_ws = pathlib.Path(tmpdir) / "oracle_base"
        shutil.copytree(ROOT / "environment", base_ws)
        env_solve = dict(os.environ, WORKSPACE_DIR=str(base_ws))
        subprocess.check_call(["bash", str(ROOT / "solution/solve.sh")], env=env_solve, stdout=subprocess.DEVNULL)

        for m in MUTANTS:
            m_ws = pathlib.Path(tmpdir) / m["id"]
            shutil.copytree(base_ws, m_ws)
            target_file = m_ws / m["file"]
            src = target_file.read_text(encoding="utf-8")
            if m["target"] not in src:
                raise RuntimeError(f"Mutant {m['id']} target snippet not found in {m['file']}")
            target_file.write_text(src.replace(m["target"], m["replacement"], 1), encoding="utf-8")

            env_run = dict(os.environ, PYTHONPATH=str(m_ws), WORKSPACE_DIR=str(m_ws))
            proc = subprocess.run(
                [sys.executable, "-m", "pytest", "-q", str(ROOT / "tests/test_outputs.py"), "-k", m["tests"]],
                env=env_run,
                capture_output=True,
                text=True,
            )
            detected = proc.returncode != 0
            if detected:
                detected_count += 1
            results.append(
                {
                    "id": m["id"],
                    "milestone": m["milestone"],
                    "file": m["file"],
                    "description": m["description"],
                    "targeted_tests": m["tests"],
                    "exit_code": proc.returncode,
                    "detected": detected,
                }
            )
            label = "DETECTED" if detected else "MISSED"
            print(f"[{label}] {m['id']} ({m['milestone']} | {m['file']}): {m['description']}")

    elapsed = round(time.monotonic() - t0, 3)
    total = len(MUTANTS)
    rate = round(detected_count / total, 4)
    report = {
        "task_id": "b4-harbor-payment-capacity-p17908",
        "order_id": 17908,
        "total_mutants": total,
        "detected_mutants": detected_count,
        "missed_mutants": total - detected_count,
        "detection_rate": rate,
        "threshold": 0.90,
        "passed": rate >= 0.90,
        "elapsed_seconds": elapsed,
        "mutants": results,
    }
    (verif_dir / "mutation_report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    md_lines = [
        "# 变异测试报告（Order #17908 支付清结算性能与容量工程）",
        "",
        f"- **变异体总数**：{total}",
        f"- **成功检出拦截数**：{detected_count}",
        f"- **检出率（Detection Rate）**：{rate * 100:.1f}%（验收门槛 >= 90.0%）",
        f"- **总耗时**：{elapsed:.2f}s",
        "",
        "| 编号 | 里程碑 | 注入文件 | 故障描述 | 验证用例 | 状态 |",
        "|---|---|---|---|---|---|",
    ]
    for r in results:
        st_txt = "检出拦截 (DETECTED)" if r["detected"] else "未检出 (MISSED)"
        md_lines.append(f"| `{r['id']}` | `{r['milestone']}` | `{r['file']}` | {r['description']} | `{r['targeted_tests']}` | {st_txt} |")
    (verif_dir / "MUTATION_SUMMARY.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    if rate < 0.90:
        print(f"FAIL: detection_rate {rate} < 0.90", file=sys.stderr)
        return 1
    print(f"MUTATION SUITE PASSED: {detected_count}/{total} ({rate*100:.1f}%) detected in {elapsed:.2f}s.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
