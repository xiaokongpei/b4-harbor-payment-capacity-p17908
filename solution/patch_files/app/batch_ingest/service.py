from __future__ import annotations

import pathlib
from typing import Any

from app.common.db import VirtualClock, compute_fee_cents, connect_db, immediate_tx


class BatchClearingIngestor:
    """M1 O(1)-SQL multi-row transactional batch clearing ingestor with composite covering indexes."""

    def __init__(self, db_path: str | pathlib.Path, clock: VirtualClock) -> None:
        self.db_path = pathlib.Path(db_path)
        self.clock = clock

    def ensure_indexes(self) -> None:
        conn = connect_db(self.db_path)
        try:
            conn.executescript(
                """
                CREATE INDEX IF NOT EXISTS idx_entries_merch_day_chan
                    ON clearing_entries (merchant_id, cutoff_day, channel);
                CREATE INDEX IF NOT EXISTS idx_entries_cutoff_chan
                    ON clearing_entries (cutoff_day, channel);
                CREATE INDEX IF NOT EXISTS idx_postings_day_acct
                    ON ledger_postings (cutoff_day, account_code, direction);
                """
            )
        finally:
            conn.close()

    def ingest_batch(self, batch_id: str, cutoff_day: str, items: list[dict[str, Any]]) -> dict[str, Any]:
        if not batch_id.strip() or not cutoff_day.strip():
            raise ValueError("batch_id and cutoff_day required")
        if not items:
            raise ValueError("Batch items cannot be empty")

        # Validate & deduplicate intra-payload idempotency keys in memory first
        unique_candidates: list[dict[str, Any]] = []
        seen_in_payload: set[str] = set()
        intra_dups = 0
        merchant_ids: set[str] = set()

        for raw in items:
            ikey = str(raw["idempotency_key"]).strip()
            mid = str(raw["merchant_id"]).strip()
            chan = str(raw["channel"]).strip()
            cday = str(raw.get("cutoff_day") or cutoff_day).strip()
            etype = str(raw.get("entry_type", "PAYMENT")).strip()
            amt = int(raw["amount_cents"])
            if not ikey or not mid or not chan or not cday:
                raise ValueError("Missing required clearing fields in batch item")
            if etype not in ("PAYMENT", "REFUND"):
                raise ValueError(f"Invalid entry_type: {etype}")
            if amt <= 0:
                raise ValueError("amount_cents must be > 0")
            if ikey in seen_in_payload:
                intra_dups += 1
                continue
            seen_in_payload.add(ikey)
            merchant_ids.add(mid)
            unique_candidates.append(
                {
                    "idempotency_key": ikey,
                    "merchant_id": mid,
                    "channel": chan,
                    "cutoff_day": cday,
                    "entry_type": etype,
                    "amount_cents": amt,
                }
            )

        ts = self.clock.tick_ms()
        conn = connect_db(self.db_path)
        try:
            with immediate_tx(conn):
                # 1) Single SQL batch fetch of all referenced merchants
                m_placeholders = ",".join("?" for _ in merchant_ids)
                m_rows = conn.execute(
                    f"SELECT merchant_id, fee_bps, is_active FROM merchants WHERE merchant_id IN ({m_placeholders})",
                    tuple(merchant_ids),
                ).fetchall()
                merch_map = {str(r["merchant_id"]): (int(r["fee_bps"]), int(r["is_active"])) for r in m_rows}

                for mid in merchant_ids:
                    if mid not in merch_map:
                        raise KeyError(f"Merchant {mid} not found")
                    if merch_map[mid][1] != 1:
                        raise PermissionError(f"Merchant {mid} is inactive")

                # 2) Single SQL batch check of existing idempotency keys
                all_keys = [c["idempotency_key"] for c in unique_candidates]
                existing_keys: set[str] = set()
                for start in range(0, len(all_keys), 450):
                    chunk_keys = all_keys[start : start + 450]
                    kp = ",".join("?" for _ in chunk_keys)
                    found = conn.execute(
                        f"SELECT idempotency_key FROM clearing_entries WHERE idempotency_key IN ({kp})",
                        tuple(chunk_keys),
                    ).fetchall()
                    existing_keys.update(str(r["idempotency_key"]) for r in found)

                to_insert: list[dict[str, Any]] = []
                db_dups = 0
                for c in unique_candidates:
                    if c["idempotency_key"] in existing_keys:
                        db_dups += 1
                        continue
                    fee_bps = merch_map[c["merchant_id"]][0]
                    abs_gross = c["amount_cents"]
                    abs_fee = compute_fee_cents(abs_gross, fee_bps)
                    abs_net = abs_gross - abs_fee
                    if c["entry_type"] == "PAYMENT":
                        sg, sf, sn = abs_gross, abs_fee, abs_net
                    else:
                        sg, sf, sn = -abs_gross, -abs_fee, -abs_net
                    to_insert.append(
                        {
                            **c,
                            "abs_gross": abs_gross,
                            "abs_fee": abs_fee,
                            "abs_net": abs_net,
                            "signed_gross": sg,
                            "signed_fee": sf,
                            "signed_net": sn,
                        }
                    )

                total_dups = intra_dups + db_dups
                gross_delta = sum(x["signed_gross"] for x in to_insert)
                fee_delta = sum(x["signed_fee"] for x in to_insert)
                net_delta = sum(x["signed_net"] for x in to_insert)

                if to_insert:
                    # 3) Multi-row INSERT INTO clearing_entries ... RETURNING entry_id, idempotency_key (1 SQL per 400 rows!)
                    entry_id_by_key: dict[str, int] = {}
                    for start in range(0, len(to_insert), 400):
                        chunk = to_insert[start : start + 400]
                        vals_sql = ",".join("(?,?,?,?,?,?,?,?,?,?)" for _ in chunk)
                        flat_params: list[Any] = []
                        for x in chunk:
                            flat_params.extend(
                                [
                                    x["idempotency_key"],
                                    batch_id,
                                    x["merchant_id"],
                                    x["channel"],
                                    x["cutoff_day"],
                                    x["entry_type"],
                                    x["signed_gross"],
                                    x["signed_fee"],
                                    x["signed_net"],
                                    ts,
                                ]
                            )
                        ret_rows = conn.execute(
                            f"""
                            INSERT INTO clearing_entries
                                (idempotency_key, batch_id, merchant_id, channel, cutoff_day,
                                 entry_type, gross_cents, fee_cents, net_cents, created_ts)
                            VALUES {vals_sql}
                            RETURNING entry_id, idempotency_key
                            """,
                            tuple(flat_params),
                        ).fetchall()
                        for rr in ret_rows:
                            entry_id_by_key[str(rr["idempotency_key"])] = int(rr["entry_id"])

                    # 4) Multi-row INSERT INTO ledger_postings (1 SQL per 400 postings!)
                    postings_tuples: list[tuple[Any, ...]] = []
                    rollup_agg: dict[tuple[str, str, str], list[int]] = {}

                    for x in to_insert:
                        eid = entry_id_by_key[x["idempotency_key"]]
                        cday = x["cutoff_day"]
                        if x["entry_type"] == "PAYMENT":
                            postings_tuples.append((eid, "CHANNEL_RECEIVABLE", "DEBIT", x["abs_gross"], cday, ts))
                            postings_tuples.append((eid, "MERCHANT_PAYABLE", "CREDIT", x["abs_net"], cday, ts))
                            if x["abs_fee"] > 0:
                                postings_tuples.append((eid, "PLATFORM_FEE_REVENUE", "CREDIT", x["abs_fee"], cday, ts))
                        else:
                            postings_tuples.append((eid, "MERCHANT_PAYABLE", "DEBIT", x["abs_net"], cday, ts))
                            postings_tuples.append((eid, "CHANNEL_RECEIVABLE", "CREDIT", x["abs_gross"], cday, ts))
                            if x["abs_fee"] > 0:
                                postings_tuples.append((eid, "PLATFORM_FEE_REVENUE", "DEBIT", x["abs_fee"], cday, ts))

                        rkey = (x["merchant_id"], cday, x["channel"])
                        acc = rollup_agg.setdefault(rkey, [0, 0, 0, 0, 0])
                        if x["entry_type"] == "PAYMENT":
                            acc[0] += 1
                        else:
                            acc[1] += 1
                        acc[2] += x["signed_gross"]
                        acc[3] += x["signed_fee"]
                        acc[4] += x["signed_net"]

                    for start in range(0, len(postings_tuples), 450):
                        pchunk = postings_tuples[start : start + 450]
                        pvals = ",".join("(?,?,?,?,?,?)" for _ in pchunk)
                        pflat: list[Any] = []
                        for pt in pchunk:
                            pflat.extend(pt)
                        conn.execute(
                            f"""
                            INSERT INTO ledger_postings
                                (entry_id, account_code, direction, amount_cents, cutoff_day, created_ts)
                            VALUES {pvals}
                            """,
                            tuple(pflat),
                        )

                    # 5) Single multi-row UPSERT into settlement_rollups!
                    r_items = list(rollup_agg.items())
                    for start in range(0, len(r_items), 300):
                        rchunk = r_items[start : start + 300]
                        rvals = ",".join("(?,?,?,?,?,?,?,?,?)" for _ in rchunk)
                        rflat: list[Any] = []
                        for (mid, cday, chan), vals in rchunk:
                            rflat.extend([mid, cday, chan, vals[0], vals[1], vals[2], vals[3], vals[4], ts])
                        conn.execute(
                            f"""
                            INSERT INTO settlement_rollups
                                (merchant_id, cutoff_day, channel, tx_count, refund_count,
                                 gross_cents, fee_cents, net_payable_cents, updated_ts)
                            VALUES {rvals}
                            ON CONFLICT(merchant_id, cutoff_day, channel) DO UPDATE SET
                                tx_count = settlement_rollups.tx_count + excluded.tx_count,
                                refund_count = settlement_rollups.refund_count + excluded.refund_count,
                                gross_cents = settlement_rollups.gross_cents + excluded.gross_cents,
                                fee_cents = settlement_rollups.fee_cents + excluded.fee_cents,
                                net_payable_cents = settlement_rollups.net_payable_cents + excluded.net_payable_cents,
                                updated_ts = excluded.updated_ts
                            """,
                            tuple(rflat),
                        )

                # 6) Record batch metadata idempotently
                conn.execute(
                    """
                    INSERT INTO clearing_batches
                        (batch_id, cutoff_day, accepted_count, duplicate_count,
                         gross_delta_cents, fee_delta_cents, net_delta_cents, created_ts)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(batch_id) DO UPDATE SET
                        accepted_count = clearing_batches.accepted_count + excluded.accepted_count,
                        duplicate_count = clearing_batches.duplicate_count + excluded.duplicate_count,
                        gross_delta_cents = clearing_batches.gross_delta_cents + excluded.gross_delta_cents,
                        fee_delta_cents = clearing_batches.fee_delta_cents + excluded.fee_delta_cents,
                        net_delta_cents = clearing_batches.net_delta_cents + excluded.net_delta_cents
                    """,
                    (batch_id, cutoff_day, len(to_insert), total_dups, gross_delta, fee_delta, net_delta, ts),
                )

                return {
                    "batch_id": batch_id,
                    "cutoff_day": cutoff_day,
                    "accepted_count": len(to_insert),
                    "duplicate_count": total_dups,
                    "gross_delta_cents": gross_delta,
                    "fee_delta_cents": fee_delta,
                    "net_delta_cents": net_delta,
                    "mode": "bulk_single_tx",
                }
        finally:
            conn.close()
