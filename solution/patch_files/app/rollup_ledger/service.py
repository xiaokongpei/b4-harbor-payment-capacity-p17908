from __future__ import annotations

import pathlib
from typing import Any

from app.common.db import VirtualClock, compute_fee_cents, connect_db, immediate_tx


class IncrementalRollupLedger:
    """M2 O(1) Materialized settlement_rollups ledger with atomic single-tx updates & cent-conservation audit."""

    def __init__(self, db_path: str | pathlib.Path, clock: VirtualClock) -> None:
        self.db_path = pathlib.Path(db_path)
        self.clock = clock

    def record_single_clearing(
        self,
        idempotency_key: str,
        merchant_id: str,
        channel: str,
        cutoff_day: str,
        entry_type: str,
        amount_cents: int,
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
                    tx_inc, rf_inc = 1, 0
                    postings = [
                        ("CHANNEL_RECEIVABLE", "DEBIT", abs_gross),
                        ("MERCHANT_PAYABLE", "CREDIT", abs_net),
                    ]
                    if abs_fee > 0:
                        postings.append(("PLATFORM_FEE_REVENUE", "CREDIT", abs_fee))
                else:
                    signed_gross, signed_fee, signed_net = -abs_gross, -abs_fee, -abs_net
                    tx_inc, rf_inc = 0, 1
                    postings = [
                        ("MERCHANT_PAYABLE", "DEBIT", abs_net),
                        ("CHANNEL_RECEIVABLE", "CREDIT", abs_gross),
                    ]
                    if abs_fee > 0:
                        postings.append(("PLATFORM_FEE_REVENUE", "DEBIT", abs_fee))

                cur = conn.execute(
                    """
                    INSERT INTO clearing_entries
                        (idempotency_key, batch_id, merchant_id, channel, cutoff_day,
                         entry_type, gross_cents, fee_cents, net_cents, created_ts)
                    VALUES (?, NULL, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (idempotency_key, merchant_id, channel, cutoff_day, entry_type, signed_gross, signed_fee, signed_net, ts),
                )
                eid = int(cur.lastrowid)

                pvals = ",".join("(?,?,?,?,?,?)" for _ in postings)
                pflat: list[Any] = []
                for acct, direction, amt in postings:
                    pflat.extend([eid, acct, direction, amt, cutoff_day, ts])
                conn.execute(
                    f"""
                    INSERT INTO ledger_postings
                        (entry_id, account_code, direction, amount_cents, cutoff_day, created_ts)
                    VALUES {pvals}
                    """,
                    tuple(pflat),
                )

                conn.execute(
                    """
                    INSERT INTO settlement_rollups
                        (merchant_id, cutoff_day, channel, tx_count, refund_count,
                         gross_cents, fee_cents, net_payable_cents, updated_ts)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(merchant_id, cutoff_day, channel) DO UPDATE SET
                        tx_count = settlement_rollups.tx_count + excluded.tx_count,
                        refund_count = settlement_rollups.refund_count + excluded.refund_count,
                        gross_cents = settlement_rollups.gross_cents + excluded.gross_cents,
                        fee_cents = settlement_rollups.fee_cents + excluded.fee_cents,
                        net_payable_cents = settlement_rollups.net_payable_cents + excluded.net_payable_cents,
                        updated_ts = excluded.updated_ts
                    """,
                    (merchant_id, cutoff_day, channel, tx_inc, rf_inc, signed_gross, signed_fee, signed_net, ts),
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

    def rebuild_rollups(self) -> dict[str, Any]:
        ts = self.clock.tick_ms()
        conn = connect_db(self.db_path)
        try:
            with immediate_tx(conn):
                conn.execute("DELETE FROM settlement_rollups")
                conn.execute(
                    """
                    INSERT INTO settlement_rollups
                        (merchant_id, cutoff_day, channel, tx_count, refund_count,
                         gross_cents, fee_cents, net_payable_cents, updated_ts)
                    SELECT merchant_id,
                           cutoff_day,
                           channel,
                           COUNT(CASE WHEN entry_type = 'PAYMENT' THEN 1 END),
                           COUNT(CASE WHEN entry_type = 'REFUND' THEN 1 END),
                           COALESCE(SUM(gross_cents), 0),
                           COALESCE(SUM(fee_cents), 0),
                           COALESCE(SUM(net_cents), 0),
                           ?
                    FROM clearing_entries
                    GROUP BY merchant_id, cutoff_day, channel
                    """,
                    (ts,),
                )
                cnt = int(conn.execute("SELECT COUNT(*) FROM settlement_rollups").fetchone()[0])
                return {"rebuilt_buckets": cnt, "updated_ts": ts}
        finally:
            conn.close()

    def get_merchant_balance(self, merchant_id: str, cutoff_day: str | None = None) -> dict[str, Any]:
        conn = connect_db(self.db_path)
        try:
            m = conn.execute("SELECT merchant_id FROM merchants WHERE merchant_id = ?", (merchant_id,)).fetchone()
            if m is None:
                raise KeyError(f"Merchant {merchant_id} not found")
            if cutoff_day:
                row = conn.execute(
                    """
                    SELECT COALESCE(SUM(tx_count), 0) AS tx_count,
                           COALESCE(SUM(refund_count), 0) AS refund_count,
                           COALESCE(SUM(gross_cents), 0) AS gross_cents,
                           COALESCE(SUM(fee_cents), 0) AS fee_cents,
                           COALESCE(SUM(net_payable_cents), 0) AS net_payable_cents
                    FROM settlement_rollups
                    WHERE merchant_id = ? AND cutoff_day = ?
                    """,
                    (merchant_id, cutoff_day),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT COALESCE(SUM(tx_count), 0) AS tx_count,
                           COALESCE(SUM(refund_count), 0) AS refund_count,
                           COALESCE(SUM(gross_cents), 0) AS gross_cents,
                           COALESCE(SUM(fee_cents), 0) AS fee_cents,
                           COALESCE(SUM(net_payable_cents), 0) AS net_payable_cents
                    FROM settlement_rollups
                    WHERE merchant_id = ?
                    """,
                    (merchant_id,),
                ).fetchone()
            d = dict(row)
            d["merchant_id"] = merchant_id
            d["cutoff_day"] = cutoff_day
            d["source"] = "materialized_rollup"
            return d
        finally:
            conn.close()

    def get_cutoff_netting(self, cutoff_day: str) -> dict[str, Any]:
        conn = connect_db(self.db_path)
        try:
            rows = conn.execute(
                """
                SELECT channel,
                       COALESCE(SUM(tx_count), 0) AS tx_count,
                       COALESCE(SUM(refund_count), 0) AS refund_count,
                       COALESCE(SUM(gross_cents), 0) AS gross_cents,
                       COALESCE(SUM(fee_cents), 0) AS fee_cents,
                       COALESCE(SUM(net_payable_cents), 0) AS net_payable_cents
                FROM settlement_rollups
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
                "source": "materialized_rollup",
            }
        finally:
            conn.close()

    def audit_ledger_conservation(self) -> dict[str, Any]:
        conn = connect_db(self.db_path)
        try:
            debits = int(
                conn.execute("SELECT COALESCE(SUM(amount_cents), 0) FROM ledger_postings WHERE direction = 'DEBIT'").fetchone()[0]
            )
            credits = int(
                conn.execute("SELECT COALESCE(SUM(amount_cents), 0) FROM ledger_postings WHERE direction = 'CREDIT'").fetchone()[0]
            )
            e_row = conn.execute(
                """
                SELECT COUNT(*) AS entry_count,
                       COALESCE(SUM(gross_cents), 0) AS gross_cents,
                       COALESCE(SUM(fee_cents), 0) AS fee_cents,
                       COALESCE(SUM(net_cents), 0) AS net_cents
                FROM clearing_entries
                """
            ).fetchone()
            r_row = conn.execute(
                """
                SELECT COALESCE(SUM(tx_count + refund_count), 0) AS rollup_count,
                       COALESCE(SUM(gross_cents), 0) AS gross_cents,
                       COALESCE(SUM(fee_cents), 0) AS fee_cents,
                       COALESCE(SUM(net_payable_cents), 0) AS net_cents
                FROM settlement_rollups
                """
            ).fetchone()

            # Check per-merchant net drift
            per_merch_drifts = conn.execute(
                """
                SELECT e.merchant_id,
                       e.e_net,
                       COALESCE(r.r_net, 0) AS r_net,
                       (e.e_net - COALESCE(r.r_net, 0)) AS diff
                FROM (
                    SELECT merchant_id, COALESCE(SUM(net_cents), 0) AS e_net
                    FROM clearing_entries
                    GROUP BY merchant_id
                ) e
                LEFT JOIN (
                    SELECT merchant_id, COALESCE(SUM(net_payable_cents), 0) AS r_net
                    FROM settlement_rollups
                    GROUP BY merchant_id
                ) r ON e.merchant_id = r.merchant_id
                WHERE e.e_net != COALESCE(r.r_net, 0)
                """
            ).fetchall()

            double_entry_diff = abs(debits - credits)
            gross_minus_fee_diff = abs((int(e_row["gross_cents"]) - int(e_row["fee_cents"])) - int(e_row["net_cents"]))
            rollup_net_diff = abs(int(e_row["net_cents"]) - int(r_row["net_cents"]))
            rollup_fee_diff = abs(int(e_row["fee_cents"]) - int(r_row["fee_cents"]))
            rollup_count_diff = abs(int(e_row["entry_count"]) - int(r_row["rollup_count"]))
            merch_drift_count = len(per_merch_drifts)

            drift_cents = double_entry_diff + gross_minus_fee_diff + rollup_net_diff + rollup_fee_diff
            conserved = (drift_cents == 0 and rollup_count_diff == 0 and merch_drift_count == 0)

            return {
                "conserved": conserved,
                "total_debit_cents": debits,
                "total_credit_cents": credits,
                "entries_net_cents": int(e_row["net_cents"]),
                "rollups_net_cents": int(r_row["net_cents"]),
                "entries_fee_cents": int(e_row["fee_cents"]),
                "rollups_fee_cents": int(r_row["fee_cents"]),
                "drift_cents": drift_cents,
                "merchant_drift_count": merch_drift_count,
            }
        finally:
            conn.close()
