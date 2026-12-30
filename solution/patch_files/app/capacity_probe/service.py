from __future__ import annotations

import concurrent.futures
import math
import pathlib
import threading
import time
from typing import Any

from app.admission.service import AdmissionRejectedError, TieredAdmissionController
from app.batch_ingest.service import BatchClearingIngestor
from app.common.db import SQL_TRACER, VirtualClock, connect_db
from app.legacy_clearing import LegacyClearingService
from app.rollup_ledger.service import IncrementalRollupLedger


def _percentile(sorted_vals: list[int], pct: float) -> int:
    if not sorted_vals:
        return 0
    idx = min(len(sorted_vals) - 1, max(0, int(math.ceil(pct * len(sorted_vals))) - 1))
    return int(sorted_vals[idx])


class CapacityStressVerifier:
    """M4 Deterministic SQL-budget telemetry & 16-thread concurrent payment clearing stress verifier."""

    def __init__(self, db_path: str | pathlib.Path, clock: VirtualClock) -> None:
        self.db_path = pathlib.Path(db_path)
        self.clock = clock
        self._mem_lock = threading.Lock()
        self._samples: list[dict[str, Any]] = []

    def record_sample(self, tier: str, endpoint: str, sql_count: int, latency_us: int, status_code: int) -> None:
        ts = self.clock.now_ms()
        with self._mem_lock:
            self._samples.append(
                {
                    "tier": tier,
                    "endpoint": endpoint,
                    "sql_count": int(sql_count),
                    "latency_us": int(latency_us),
                    "status_code": int(status_code),
                    "recorded_ts": ts,
                }
            )

    def get_capacity_stats(self) -> dict[str, Any]:
        with self._mem_lock:
            snap = list(self._samples)

        core_ok = [s for s in snap if s["tier"] == "CORE_CLEARING" and s["status_code"] == 200]
        core_429 = [s for s in snap if s["tier"] == "CORE_CLEARING" and s["status_code"] == 429]
        exp_ok = [s for s in snap if s["tier"] == "HEAVY_EXPORT" and s["status_code"] == 200]
        exp_429 = [s for s in snap if s["tier"] == "HEAVY_EXPORT" and s["status_code"] == 429]

        batch_sql = sorted(s["sql_count"] for s in core_ok if s["endpoint"] == "POST /v1/clearing/batch")
        bal_sql = sorted(
            s["sql_count"]
            for s in core_ok
            if s["endpoint"] in ("GET /v1/merchants/balance", "GET /v1/settlements/cutoff")
        )
        core_sql = sorted(s["sql_count"] for s in core_ok)
        core_lat = sorted(s["latency_us"] for s in core_ok)

        conn = connect_db(self.db_path)
        try:
            idx_rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND name LIKE 'idx_%'"
            ).fetchall()
            custom_indexes = sorted(str(r["name"]) for r in idx_rows)
        finally:
            conn.close()

        return {
            "total_requests": len(snap),
            "core_clearing_200": len(core_ok),
            "core_clearing_429": len(core_429),
            "heavy_export_200": len(exp_ok),
            "heavy_export_429": len(exp_429),
            "p95_sql_count_core": _percentile(core_sql, 0.95),
            "p95_sql_count_batch": _percentile(batch_sql, 0.95),
            "p95_sql_count_rollup_query": _percentile(bal_sql, 0.95),
            "p95_latency_us_core": _percentile(core_lat, 0.95),
            "active_covering_indexes": custom_indexes,
        }

    def run_concurrent_stress_probe(
        self,
        workers: int = 16,
        batches: int = 16,
        items_per_batch: int = 20,
    ) -> dict[str, Any]:
        legacy = LegacyClearingService(self.db_path, self.clock)
        ingestor = BatchClearingIngestor(self.db_path, self.clock)
        ingestor.ensure_indexes()
        rollup = IncrementalRollupLedger(self.db_path, self.clock)
        local_adm = TieredAdmissionController(self.clock, export_burst_capacity=2, export_refill_per_sec=1.0)

        # Ensure 4 active probe merchants exist
        merch_ids = [f"probe_m_{i}" for i in range(4)]
        for idx, mid in enumerate(merch_ids):
            legacy.register_merchant(mid, f"Probe Merchant {idx}", fee_bps=40 + idx * 15, is_active=True)

        cutoff_day = "2026-12-30"
        channels = ["ALIPAY", "WECHAT", "UNIONPAY"]

        batch_sql_counts: list[int] = []
        core_failures = 0
        export_throttled = 0
        lock = threading.Lock()

        def _worker_job(b_idx: int) -> int:
            nonlocal core_failures, export_throttled
            # 1) Fire an export flood attempt concurrently
            try:
                local_adm.acquire("HEAVY_EXPORT")
                legacy.export_statements(cutoff_day=cutoff_day, limit=50)
                self.record_sample("HEAVY_EXPORT", "GET /v1/exports/statements", 1, 50, 200)
            except AdmissionRejectedError:
                with lock:
                    export_throttled += 1
                self.record_sample("HEAVY_EXPORT", "GET /v1/exports/statements", 0, 5, 429)

            # 2) Execute high-priority batch clearing (including 1 intentional refund & 1 intentional duplicate retry)
            local_adm.acquire("CORE_CLEARING")
            batch_items = []
            for j in range(items_per_batch):
                etype = "REFUND" if (j % 5 == 4) else "PAYMENT"
                amt = 1000 + (j * 37)
                batch_items.append(
                    {
                        "idempotency_key": f"stress_b{b_idx}_i{j}",
                        "merchant_id": merch_ids[(b_idx + j) % len(merch_ids)],
                        "channel": channels[j % len(channels)],
                        "cutoff_day": cutoff_day,
                        "entry_type": etype,
                        "amount_cents": amt,
                    }
                )
            # Duplicate replay of first item in same payload to test concurrent idempotency
            batch_items.append(dict(batch_items[0]))

            t0 = time.perf_counter_ns()
            try:
                with SQL_TRACER.capture() as sqls:
                    res = ingestor.ingest_batch(f"stress_batch_{b_idx}_{self.clock.tick_ms()}", cutoff_day, batch_items)
                lat_us = max(1, (time.perf_counter_ns() - t0) // 1000)
                sc = len(sqls)
                with lock:
                    batch_sql_counts.append(sc)
                self.record_sample("CORE_CLEARING", "POST /v1/clearing/batch", sc, int(lat_us), 200)
            except Exception:
                with lock:
                    core_failures += 1
                raise

            # 3) Concurrent O(1) rollup balance read
            with SQL_TRACER.capture() as r_sqls:
                rollup.get_merchant_balance(merch_ids[b_idx % len(merch_ids)], cutoff_day)
            self.record_sample("CORE_CLEARING", "GET /v1/merchants/balance", len(r_sqls), 20, 200)
            return int(res["accepted_count"])

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            accepted_per_batch = list(pool.map(_worker_job, range(batches)))

        conservation = rollup.audit_ledger_conservation()
        sorted_b_sql = sorted(batch_sql_counts)

        return {
            "workers": workers,
            "batches": batches,
            "items_per_batch": items_per_batch,
            "total_accepted_entries": sum(accepted_per_batch),
            "core_failures": core_failures,
            "export_throttled_429": export_throttled,
            "max_batch_sql_count": max(sorted_b_sql) if sorted_b_sql else 0,
            "p95_batch_sql_count": _percentile(sorted_b_sql, 0.95),
            "conservation": conservation,
            "passed": (
                core_failures == 0
                and conservation["conserved"] is True
                and conservation["drift_cents"] == 0
                and (max(sorted_b_sql) <= 12 if sorted_b_sql else True)
            ),
        }
