from __future__ import annotations

import os
import pathlib
import time
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.admission.service import AdmissionRejectedError, TieredAdmissionController
from app.batch_ingest.service import BatchClearingIngestor
from app.capacity_probe.service import CapacityStressVerifier
from app.common.db import SQL_TRACER, VirtualClock, init_db
from app.legacy_clearing import LegacyClearingService
from app.rollup_ledger.service import IncrementalRollupLedger


class MerchantReq(BaseModel):
    merchant_id: str
    name: str
    fee_bps: int = Field(ge=0, le=5000)
    is_active: bool = True


class SingleClearingReq(BaseModel):
    idempotency_key: str
    merchant_id: str
    channel: str
    cutoff_day: str
    entry_type: str = "PAYMENT"
    amount_cents: int = Field(gt=0)


class BatchItemModel(BaseModel):
    idempotency_key: str
    merchant_id: str
    channel: str
    cutoff_day: str | None = None
    entry_type: str = "PAYMENT"
    amount_cents: int = Field(gt=0)


class BatchClearingReq(BaseModel):
    batch_id: str
    cutoff_day: str
    items: list[BatchItemModel]


class ClockAdvanceReq(BaseModel):
    delta_ms: int = Field(ge=0)


class ExportLimitReq(BaseModel):
    burst_capacity: int = Field(ge=1)
    refill_per_sec: float = Field(gt=0.0)


class StressProbeReq(BaseModel):
    workers: int = Field(default=16, ge=1, le=64)
    batches: int = Field(default=16, ge=1, le=200)
    items_per_batch: int = Field(default=20, ge=1, le=500)


def create_app(
    db_path: str | pathlib.Path | None = None,
    clock: VirtualClock | None = None,
    export_burst_capacity: int = 3,
    export_refill_per_sec: float = 1.0,
) -> FastAPI:
    resolved_db = pathlib.Path(db_path or os.environ.get("PAYMENT_DB_PATH", "/tmp/payment_capacity.sqlite3"))
    init_db(resolved_db)
    clk = clock or VirtualClock()

    legacy = LegacyClearingService(resolved_db, clk)
    ingestor = BatchClearingIngestor(resolved_db, clk)
    ingestor.ensure_indexes()
    rollup = IncrementalRollupLedger(resolved_db, clk)
    admission = TieredAdmissionController(
        clk,
        export_burst_capacity=export_burst_capacity,
        export_refill_per_sec=export_refill_per_sec,
    )
    probe = CapacityStressVerifier(resolved_db, clk)

    app = FastAPI(title="Harbor B4 Payment Clearing Capacity Service", version="1.0.0")
    app.state.db_path = resolved_db
    app.state.clock = clk
    app.state.admission = admission

    def _exec(tier: str, endpoint: str, response: Response, fn, *args, **kwargs) -> Any:
        t0 = time.perf_counter_ns()
        try:
            admission.acquire(tier)
        except AdmissionRejectedError as exc:
            lat_us = max(1, (time.perf_counter_ns() - t0) // 1000)
            probe.record_sample(tier, endpoint, 0, int(lat_us), 429)
            return JSONResponse(
                status_code=429,
                content={"detail": exc.detail, "tier": exc.tier, "retry_after_sec": exc.retry_after_sec},
                headers={"Retry-After": str(exc.retry_after_sec)},
            )

        with SQL_TRACER.capture() as sql_list:
            try:
                result = fn(*args, **kwargs)
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except PermissionError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            except NotImplementedError as exc:
                raise HTTPException(status_code=501, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        sql_cnt = len(sql_list)
        lat_us = max(1, (time.perf_counter_ns() - t0) // 1000)
        response.headers["X-SQL-Count"] = str(sql_cnt)
        probe.record_sample(tier, endpoint, sql_cnt, int(lat_us), 200)
        if isinstance(result, dict) and "sql_count" not in result:
            result = dict(result)
            result["sql_count"] = sql_cnt
        return result

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {"status": "ok", "now_ms": clk.now_ms()}

    @app.post("/v1/clock/advance")
    def api_advance_clock(req: ClockAdvanceReq) -> dict[str, Any]:
        return {"now_ms": clk.advance_ms(req.delta_ms)}

    @app.post("/v1/merchants")
    def api_register_merchant(req: MerchantReq, response: Response) -> Any:
        return _exec("CORE_CLEARING", "POST /v1/merchants", response, legacy.register_merchant, req.merchant_id, req.name, req.fee_bps, req.is_active)

    @app.post("/v1/clearing/single")
    def api_clear_single(req: SingleClearingReq, response: Response) -> Any:
        return _exec(
            "CORE_CLEARING",
            "POST /v1/clearing/single",
            response,
            rollup.record_single_clearing,
            req.idempotency_key,
            req.merchant_id,
            req.channel,
            req.cutoff_day,
            req.entry_type,
            req.amount_cents,
        )

    @app.post("/v1/clearing/batch")
    def api_clear_batch(req: BatchClearingReq, response: Response) -> Any:
        raw_items = [it.model_dump() for it in req.items]
        return _exec(
            "CORE_CLEARING",
            "POST /v1/clearing/batch",
            response,
            ingestor.ingest_batch,
            req.batch_id,
            req.cutoff_day,
            raw_items,
        )

    @app.post("/v1/rollups/rebuild")
    def api_rebuild_rollups(response: Response) -> Any:
        return _exec("CORE_CLEARING", "POST /v1/rollups/rebuild", response, rollup.rebuild_rollups)

    @app.get("/v1/merchants/{merchant_id}/balance")
    def api_merchant_balance(merchant_id: str, response: Response, cutoff_day: str | None = Query(None)) -> Any:
        return _exec("CORE_CLEARING", "GET /v1/merchants/balance", response, rollup.get_merchant_balance, merchant_id, cutoff_day)

    @app.get("/v1/settlements/cutoff/{cutoff_day}")
    def api_cutoff_netting(cutoff_day: str, response: Response) -> Any:
        return _exec("CORE_CLEARING", "GET /v1/settlements/cutoff", response, rollup.get_cutoff_netting, cutoff_day)

    @app.get("/v1/ledger/conservation")
    def api_ledger_conservation(response: Response) -> Any:
        return _exec("CORE_CLEARING", "GET /v1/ledger/conservation", response, rollup.audit_ledger_conservation)

    @app.get("/v1/exports/statements")
    def api_export_statements(
        response: Response,
        merchant_id: str | None = Query(None),
        cutoff_day: str | None = Query(None),
        limit: int = Query(500, ge=1, le=5000),
    ) -> Any:
        return _exec("HEAVY_EXPORT", "GET /v1/exports/statements", response, legacy.export_statements, merchant_id, cutoff_day, limit)

    @app.post("/v1/admission/export-limits")
    def api_configure_export_limits(req: ExportLimitReq) -> dict[str, Any]:
        try:
            return admission.configure_export_limits(req.burst_capacity, req.refill_per_sec)
        except NotImplementedError as exc:
            raise HTTPException(status_code=501, detail=str(exc)) from exc

    @app.get("/v1/capacity/stats")
    def api_capacity_stats() -> dict[str, Any]:
        try:
            stats = probe.get_capacity_stats()
            stats["admission"] = admission.snapshot()
            return stats
        except NotImplementedError as exc:
            raise HTTPException(status_code=501, detail=str(exc)) from exc

    @app.post("/v1/capacity/stress-probe")
    def api_stress_probe(req: StressProbeReq) -> dict[str, Any]:
        try:
            return probe.run_concurrent_stress_probe(
                workers=req.workers,
                batches=req.batches,
                items_per_batch=req.items_per_batch,
            )
        except NotImplementedError as exc:
            raise HTTPException(status_code=501, detail=str(exc)) from exc

    return app
