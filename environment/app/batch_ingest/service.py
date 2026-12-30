from __future__ import annotations

import pathlib
from typing import Any

from app.common.db import VirtualClock
from app.legacy_clearing import LegacyClearingService


class BatchClearingIngestor:
    """Baseline bottleneck: naive loop causing N+1 SQL round-trips and missing composite covering indexes."""

    def __init__(self, db_path: str | pathlib.Path, clock: VirtualClock) -> None:
        self.db_path = pathlib.Path(db_path)
        self.clock = clock
        self.legacy = LegacyClearingService(self.db_path, self.clock)

    def ensure_indexes(self) -> None:
        # Baseline defect: composite covering indexes not created
        return None

    def ingest_batch(self, batch_id: str, cutoff_day: str, items: list[dict[str, Any]]) -> dict[str, Any]:
        if not items:
            raise ValueError("Batch items cannot be empty")
        accepted = 0
        duplicates = 0
        gross_delta = 0
        fee_delta = 0
        net_delta = 0
        for item in items:
            res = self.legacy.clear_single(
                idempotency_key=str(item["idempotency_key"]),
                merchant_id=str(item["merchant_id"]),
                channel=str(item["channel"]),
                cutoff_day=str(item.get("cutoff_day") or cutoff_day),
                entry_type=str(item.get("entry_type", "PAYMENT")),
                amount_cents=int(item["amount_cents"]),
                batch_id=batch_id,
            )
            if res["duplicate"]:
                duplicates += 1
            else:
                accepted += 1
                gross_delta += int(res["gross_cents"])
                fee_delta += int(res["fee_cents"])
                net_delta += int(res["net_cents"])
        return {
            "batch_id": batch_id,
            "cutoff_day": cutoff_day,
            "accepted_count": accepted,
            "duplicate_count": duplicates,
            "gross_delta_cents": gross_delta,
            "fee_delta_cents": fee_delta,
            "net_delta_cents": net_delta,
            "mode": "naive_n_plus_1",
        }
