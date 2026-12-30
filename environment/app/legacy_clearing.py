from __future__ import annotations

import pathlib
from typing import Any

from app.common.db import VirtualClock, compute_fee_cents, connect_db, immediate_tx


class LegacyClearingService:
    """Baseline single-item clearing & full-table query implementation."""

    def __init__(self, db_path: str | pathlib.Path, clock: VirtualClock) -> None:
        self.db_path = pathlib.Path(db_path)
        self.clock = clock

    def register_merchant(self, merchant_id: str, name: str, fee_bps: int, is_active: bool = True) -> dict[str, Any]:
        if not merchant_id.strip() or not name.strip():
            raise ValueError("merchant_id and name required")
        if fee_bps < 0 or fee_bps > 5000:
            raise ValueError("fee_bps must be between 0 and 5000")
        ts = self.clock.tick_ms()
        conn = connect_db(self.db_path)
        try:
            with immediate_tx(conn):
                conn.execute(
                    """
                    INSERT INTO merchants (merchant_id, name, fee_bps, is_active, created_ts)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(merchant_id) DO UPDATE SET
                        name = excluded.name,
                        fee_bps = excluded.fee_bps,
                        is_active = excluded.is_active
                    """,
                    (merchant_id, name, int(fee_bps), 1 if is_active else 0, ts),
                )
        finally:
            conn.close()
        return {"merchant_id": merchant_id, "name": name, "fee_bps": int(fee_bps), "is_active": is_active}

    def clear_single(
        self,
        idempotency_key: str,
        merchant_id: str,
        channel: str,
        cutoff_day: str,
        entry_type: str,
        amount_cents: int,
        batch_id: str | None = None,
    ) -> dict[str, Any]:
        if entry_type not in ("PAYMENT", "REFUND"):
            raise ValueError(f"Unsupported entry_type: {entry_type}")
        if int(amount_cents) <= 0:
            raise ValueError("amount_cents must be > 0")
        if not idempotency_key.strip() or not channel.strip() or not cutoff_day.strip():
            raise ValueError("idempotency_key, channel, cutoff_day required")

        ts = self.clock.tick_ms()
        conn = connect_db(self.db_path)
        try:
            with immediate_tx(conn):
                dup = conn.execute(
                    """
                    SELECT entry_id, idempotency_key, merchant_id, channel, cutoff_day,
                           entry_type, gross_cents, fee_cents, net_cents
                    FROM clearing_entries
                    WHERE idempotency_key = ?
                    """,
                    (idempotency_key,),
                ).fetchone()
                if dup is not None:
                    res = dict(dup)
                    res["duplicate"] = True
                    return res

                m = conn.execute(
                    "SELECT fee_bps, is_active FROM merchants WHERE merchant_id = ?",
                    (merchant_id,),
                ).fetchone()
                if m is None:
                    raise KeyError(f"Merchant {merchant_id} not found")
                if int(m["is_active"]) != 1:
                    raise PermissionError(f"Merchant {merchant_id} is inactive")

                abs_gross = int(amount_cents)
                abs_fee = compute_fee_cents(abs_gross, int(m["fee_bps"]))
                abs_net = abs_gross - abs_fee

                if entry_type == "PAYMENT":
                    signed_gross, signed_fee, signed_net = abs_gross, abs_fee, abs_net
                else:
                    signed_gross, signed_fee, signed_net = -abs_gross, -abs_fee, -abs_net

                cur = conn.execute(
                    """
                    INSERT INTO clearing_entries
                        (idempotency_key, batch_id, merchant_id, channel, cutoff_day,
                         entry_type, gross_cents, fee_cents, net_cents, created_ts)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        idempotency_key,
                        batch_id,
                        merchant_id,
                        channel,
                        cutoff_day,
                        entry_type,
                        signed_gross,
                        signed_fee,
                        signed_net,
                        ts,
                    ),
                )
                eid = int(cur.lastrowid)

                if entry_type == "PAYMENT":
                    postings = [
                        (eid, "CHANNEL_RECEIVABLE", "DEBIT", abs_gross, cutoff_day, ts),
                        (eid, "MERCHANT_PAYABLE", "CREDIT", abs_net, cutoff_day, ts),
                    ]
                    if abs_fee > 0:
                        postings.append((eid, "PLATFORM_FEE_REVENUE", "CREDIT", abs_fee, cutoff_day, ts))
                else:
                    postings = [
                        (eid, "MERCHANT_PAYABLE", "DEBIT", abs_net, cutoff_day, ts),
                        (eid, "CHANNEL_RECEIVABLE", "CREDIT", abs_gross, cutoff_day, ts),
                    ]
                    if abs_fee > 0:
                        postings.append((eid, "PLATFORM_FEE_REVENUE", "DEBIT", abs_fee, cutoff_day, ts))

                for p in postings:
                    conn.execute(
                        """
                        INSERT INTO ledger_postings
                            (entry_id, account_code, direction, amount_cents, cutoff_day, created_ts)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        p,
                    )

                # Keep settlement_rollups aligned if rollup table is already populated or active
                has_rollup = conn.execute(
                    "SELECT 1 FROM settlement_rollups WHERE merchant_id = ? AND cutoff_day = ? AND channel = ?",
                    (merchant_id, cutoff_day, channel),
                ).fetchone()
                if has_rollup is not None:
                    tx_inc = 1 if entry_type == "PAYMENT" else 0
                    rf_inc = 1 if entry_type == "REFUND" else 0
                    conn.execute(
                        """
                        UPDATE settlement_rollups
                        SET tx_count = tx_count + ?,
                            refund_count = refund_count + ?,
                            gross_cents = gross_cents + ?,
                            fee_cents = fee_cents + ?,
                            net_payable_cents = net_payable_cents + ?,
                            updated_ts = ?
                        WHERE merchant_id = ? AND cutoff_day = ? AND channel = ?
                        """,
                        (tx_inc, rf_inc, signed_gross, signed_fee, signed_net, ts, merchant_id, cutoff_day, channel),
                    )

                return {
                    "entry_id": eid,
                    "idempotency_key": idempotency_key,
                    "merchant_id": merchant_id,
                    "channel": channel,
                    "cutoff_day": cutoff_day,
                    "entry_type": entry_type,
                    "gross_cents": signed_gross,
                    "fee_cents": signed_fee,
                    "net_cents": signed_net,
                    "duplicate": False,
                }
        finally:
            conn.close()

    def query_merchant_balance_slow(self, merchant_id: str, cutoff_day: str | None = None) -> dict[str, Any]:
        conn = connect_db(self.db_path)
        try:
            m = conn.execute("SELECT merchant_id FROM merchants WHERE merchant_id = ?", (merchant_id,)).fetchone()
            if m is None:
                raise KeyError(f"Merchant {merchant_id} not found")
            if cutoff_day:
                row = conn.execute(
                    """
                    SELECT COUNT(CASE WHEN entry_type='PAYMENT' THEN 1 END) AS tx_count,
                           COUNT(CASE WHEN entry_type='REFUND' THEN 1 END) AS refund_count,
                           COALESCE(SUM(gross_cents), 0) AS gross_cents,
                           COALESCE(SUM(fee_cents), 0) AS fee_cents,
                           COALESCE(SUM(net_cents), 0) AS net_payable_cents
                    FROM clearing_entries
                    WHERE merchant_id = ? AND cutoff_day = ?
                    """,
                    (merchant_id, cutoff_day),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT COUNT(CASE WHEN entry_type='PAYMENT' THEN 1 END) AS tx_count,
                           COUNT(CASE WHEN entry_type='REFUND' THEN 1 END) AS refund_count,
                           COALESCE(SUM(gross_cents), 0) AS gross_cents,
                           COALESCE(SUM(fee_cents), 0) AS fee_cents,
                           COALESCE(SUM(net_cents), 0) AS net_payable_cents
                    FROM clearing_entries
                    WHERE merchant_id = ?
                    """,
                    (merchant_id,),
                ).fetchone()
            d = dict(row)
            d["merchant_id"] = merchant_id
            d["cutoff_day"] = cutoff_day
            d["source"] = "full_scan_legacy"
            return d
        finally:
            conn.close()

    def query_cutoff_netting_slow(self, cutoff_day: str) -> dict[str, Any]:
        conn = connect_db(self.db_path)
        try:
            rows = conn.execute(
                """
                SELECT channel,
                       COUNT(CASE WHEN entry_type='PAYMENT' THEN 1 END) AS tx_count,
                       COUNT(CASE WHEN entry_type='REFUND' THEN 1 END) AS refund_count,
                       COALESCE(SUM(gross_cents), 0) AS gross_cents,
                       COALESCE(SUM(fee_cents), 0) AS fee_cents,
                       COALESCE(SUM(net_cents), 0) AS net_payable_cents
                FROM clearing_entries
                WHERE cutoff_day = ?
                GROUP BY channel
                ORDER BY channel ASC
                """,
                (cutoff_day,),
            ).fetchall()
            channels = [dict(r) for r in rows]
            return {
                "cutoff_day": cutoff_day,
                "channels": channels,
                "total_net_payable_cents": sum(int(c["net_payable_cents"]) for c in channels),
                "source": "full_scan_legacy",
            }
        finally:
            conn.close()

    def export_statements(self, merchant_id: str | None = None, cutoff_day: str | None = None, limit: int = 500) -> dict[str, Any]:
        conn = connect_db(self.db_path)
        try:
            clauses = []
            params: list[Any] = []
            if merchant_id:
                clauses.append("merchant_id = ?")
                params.append(merchant_id)
            if cutoff_day:
                clauses.append("cutoff_day = ?")
                params.append(cutoff_day)
            where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            params.append(int(limit))
            rows = conn.execute(
                f"""
                SELECT entry_id, idempotency_key, batch_id, merchant_id, channel, cutoff_day,
                       entry_type, gross_cents, fee_cents, net_cents, created_ts
                FROM clearing_entries
                {where_sql}
                ORDER BY entry_id ASC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
            return {"count": len(rows), "items": [dict(r) for r in rows]}
        finally:
            conn.close()
