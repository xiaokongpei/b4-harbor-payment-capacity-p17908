from __future__ import annotations

import math
import threading
from typing import Any

from app.common.db import VirtualClock


class AdmissionRejectedError(Exception):
    def __init__(self, tier: str, retry_after_sec: int, detail: str) -> None:
        super().__init__(detail)
        self.tier = tier
        self.retry_after_sec = int(retry_after_sec)
        self.detail = detail


class TieredAdmissionController:
    """M3 VirtualClock-driven two-tier token bucket protecting CORE_CLEARING from HEAVY_EXPORT floods."""

    def __init__(
        self,
        clock: VirtualClock,
        export_burst_capacity: int = 3,
        export_refill_per_sec: float = 1.0,
    ) -> None:
        self.clock = clock
        self._lock = threading.Lock()
        self._burst = int(export_burst_capacity)
        self._refill_per_sec = float(export_refill_per_sec)
        self._tokens = float(self._burst)
        self._last_refill_sec = self.clock.now_sec()
        self._core_admitted = 0
        self._export_admitted = 0
        self._export_rejected_429 = 0

    def _refill_locked(self) -> None:
        now_s = self.clock.now_sec()
        elapsed = max(0.0, now_s - self._last_refill_sec)
        if elapsed > 0.0:
            self._tokens = min(float(self._burst), self._tokens + elapsed * self._refill_per_sec)
            self._last_refill_sec = now_s

    def acquire(self, tier: str) -> dict[str, Any]:
        if tier == "CORE_CLEARING":
            with self._lock:
                self._core_admitted += 1
                return {"allowed": True, "tier": tier, "core_admitted": self._core_admitted}

        if tier == "HEAVY_EXPORT":
            with self._lock:
                self._refill_locked()
                if self._tokens >= 1.0 - 1e-9:
                    self._tokens = max(0.0, self._tokens - 1.0)
                    self._export_admitted += 1
                    return {
                        "allowed": True,
                        "tier": tier,
                        "remaining_tokens": round(self._tokens, 4),
                    }
                deficit = max(0.0, 1.0 - self._tokens)
                retry_after = max(1, int(math.ceil((deficit - 1e-9) / self._refill_per_sec)))
                self._export_rejected_429 += 1
                raise AdmissionRejectedError(
                    tier=tier,
                    retry_after_sec=retry_after,
                    detail=f"HEAVY_EXPORT rate limit exceeded; retry after {retry_after}s",
                )

        raise ValueError(f"Unknown admission tier: {tier}")

    def configure_export_limits(self, burst_capacity: int, refill_per_sec: float) -> dict[str, Any]:
        if burst_capacity < 1 or refill_per_sec <= 0.0:
            raise ValueError("Invalid token bucket parameters")
        with self._lock:
            self._burst = int(burst_capacity)
            self._refill_per_sec = float(refill_per_sec)
            self._tokens = float(self._burst)
            self._last_refill_sec = self.clock.now_sec()
            return self.snapshot_locked()

    def snapshot_locked(self) -> dict[str, Any]:
        return {
            "mode": "tiered_token_bucket",
            "export_burst_capacity": self._burst,
            "export_refill_per_sec": self._refill_per_sec,
            "available_export_tokens": round(self._tokens, 4),
            "core_admitted": self._core_admitted,
            "export_admitted": self._export_admitted,
            "export_rejected_429": self._export_rejected_429,
        }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            self._refill_locked()
            return self.snapshot_locked()
