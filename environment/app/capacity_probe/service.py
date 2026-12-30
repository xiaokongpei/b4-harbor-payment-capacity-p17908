from __future__ import annotations

import pathlib
from typing import Any

from app.common.db import VirtualClock


class CapacityStressVerifier:
    """Baseline stub: capacity telemetry & 16-thread concurrent stress probe not implemented."""

    def __init__(self, db_path: str | pathlib.Path, clock: VirtualClock) -> None:
        self.db_path = pathlib.Path(db_path)
        self.clock = clock

    def record_sample(self, tier: str, endpoint: str, sql_count: int, latency_us: int, status_code: int) -> None:
        return None

    def get_capacity_stats(self) -> dict[str, Any]:
        raise NotImplementedError("Capacity telemetry stats not implemented in baseline")

    def run_concurrent_stress_probe(
        self,
        workers: int = 16,
        batches: int = 16,
        items_per_batch: int = 20,
    ) -> dict[str, Any]:
        raise NotImplementedError("16-thread concurrent capacity stress probe not implemented in baseline")
