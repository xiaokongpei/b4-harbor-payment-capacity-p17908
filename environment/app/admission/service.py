from __future__ import annotations

from typing import Any

from app.common.db import VirtualClock


class AdmissionRejectedError(Exception):
    def __init__(self, tier: str, retry_after_sec: int, detail: str) -> None:
        super().__init__(detail)
        self.tier = tier
        self.retry_after_sec = int(retry_after_sec)
        self.detail = detail


class TieredAdmissionController:
    """Baseline defect: no rate limiting on heavy exports; allows export floods unthrottled."""

    def __init__(
        self,
        clock: VirtualClock,
        export_burst_capacity: int = 3,
        export_refill_per_sec: float = 1.0,
    ) -> None:
        self.clock = clock
        self.export_burst_capacity = export_burst_capacity
        self.export_refill_per_sec = export_refill_per_sec

    def acquire(self, tier: str) -> dict[str, Any]:
        return {"allowed": True, "tier": tier, "mode": "unthrottled_baseline"}

    def configure_export_limits(self, burst_capacity: int, refill_per_sec: float) -> dict[str, Any]:
        raise NotImplementedError("Tiered token-bucket configuration not implemented in baseline")

    def snapshot(self) -> dict[str, Any]:
        return {"mode": "unthrottled_baseline"}
