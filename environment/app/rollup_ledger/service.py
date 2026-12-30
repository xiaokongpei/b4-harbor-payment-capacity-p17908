from __future__ import annotations

import pathlib
from typing import Any

from app.common.db import VirtualClock
from app.legacy_clearing import LegacyClearingService


class IncrementalRollupLedger:
    """Baseline defect: scans full clearing_entries table on every query; settlement_rollups unmaintained."""

    def __init__(self, db_path: str | pathlib.Path, clock: VirtualClock) -> None:
        self.db_path = pathlib.Path(db_path)
        self.clock = clock
        self.legacy = LegacyClearingService(self.db_path, self.clock)

    def record_single_clearing(
        self,
        idempotency_key: str,
        merchant_id: str,
        channel: str,
        cutoff_day: str,
        entry_type: str,
        amount_cents: int,
    ) -> dict[str, Any]:
        return self.legacy.clear_single(idempotency_key, merchant_id, channel, cutoff_day, entry_type, amount_cents)

    def rebuild_rollups(self) -> dict[str, Any]:
        raise NotImplementedError("Materialized settlement_rollups rebuild not implemented in baseline")

    def get_merchant_balance(self, merchant_id: str, cutoff_day: str | None = None) -> dict[str, Any]:
        return self.legacy.query_merchant_balance_slow(merchant_id, cutoff_day)

    def get_cutoff_netting(self, cutoff_day: str) -> dict[str, Any]:
        return self.legacy.query_cutoff_netting_slow(cutoff_day)

    def audit_ledger_conservation(self) -> dict[str, Any]:
        raise NotImplementedError("Ledger conservation & rollup zero-drift audit not implemented in baseline")
