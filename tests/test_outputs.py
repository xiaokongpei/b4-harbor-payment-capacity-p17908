from __future__ import annotations

import concurrent.futures
import pathlib
import sqlite3

from fastapi.testclient import TestClient

from app.api.main import create_app
from app.common.db import VirtualClock


def _setup(
    tmp_path: pathlib.Path,
    name: str = "pay_test.sqlite3",
    burst: int = 3,
    refill: float = 1.0,
) -> tuple[TestClient, pathlib.Path, VirtualClock]:
    db_file = tmp_path / name
    clk = VirtualClock()
    app = create_app(db_file, clk, export_burst_capacity=burst, export_refill_per_sec=refill)
    return TestClient(app), db_file, clk


def _db(db_file: pathlib.Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_file))
    conn.row_factory = sqlite3.Row
    return conn


# ==================== 01..12: Legacy Baseline Regression ====================

def test_01_baseline_healthz(tmp_path: pathlib.Path) -> None:
    c, _, _ = _setup(tmp_path)
    r = c.get("/healthz")
    assert r.status_code == 200 and r.json()["status"] == "ok"


def test_02_baseline_register_merchant(tmp_path: pathlib.Path) -> None:
    c, _, _ = _setup(tmp_path)
    r = c.post("/v1/merchants", json={"merchant_id": "m1", "name": "Shop1", "fee_bps": 75})
    assert r.status_code == 200 and r.json()["fee_bps"] == 75


def test_03_baseline_fee_bps_validation(tmp_path: pathlib.Path) -> None:
    c, _, _ = _setup(tmp_path)
    assert c.post("/v1/merchants", json={"merchant_id": "mb", "name": "Bad", "fee_bps": 7500}).status_code == 422


def test_04_baseline_single_payment_fee_and_net(tmp_path: pathlib.Path) -> None:
    c, _, _ = _setup(tmp_path)
    c.post("/v1/merchants", json={"merchant_id": "mf", "name": "Fee", "fee_bps": 65})
    r = c.post("/v1/clearing/single", json={
        "idempotency_key": "s1", "merchant_id": "mf", "channel": "ALIPAY",
        "cutoff_day": "2026-12-30", "entry_type": "PAYMENT", "amount_cents": 10000,
    }).json()
    assert r["gross_cents"] == 10000 and r["fee_cents"] == 65 and r["net_cents"] == 9935


def test_05_baseline_double_entry_debit_equals_credit(tmp_path: pathlib.Path) -> None:
    c, db_file, _ = _setup(tmp_path)
    c.post("/v1/merchants", json={"merchant_id": "md", "name": "DE", "fee_bps": 115})
    c.post("/v1/clearing/single", json={
        "idempotency_key": "s_de", "merchant_id": "md", "channel": "WECHAT",
        "cutoff_day": "2026-12-30", "entry_type": "PAYMENT", "amount_cents": 7777,
    })
    conn = _db(db_file)
    try:
        d = conn.execute("SELECT SUM(amount_cents) FROM ledger_postings WHERE direction='DEBIT'").fetchone()[0]
        cr = conn.execute("SELECT SUM(amount_cents) FROM ledger_postings WHERE direction='CREDIT'").fetchone()[0]
        assert d == cr == 7777
    finally:
        conn.close()


def test_06_baseline_refund_reverses_net_and_fee(tmp_path: pathlib.Path) -> None:
    c, _, _ = _setup(tmp_path)
    c.post("/v1/merchants", json={"merchant_id": "mr", "name": "RF", "fee_bps": 100})
    c.post("/v1/clearing/single", json={"idempotency_key": "p1", "merchant_id": "mr", "channel": "CARD", "cutoff_day": "2026-12-30", "amount_cents": 10000})
    rf = c.post("/v1/clearing/single", json={"idempotency_key": "r1", "merchant_id": "mr", "channel": "CARD", "cutoff_day": "2026-12-30", "entry_type": "REFUND", "amount_cents": 2500}).json()
    assert rf["gross_cents"] == -2500 and rf["fee_cents"] == -25 and rf["net_cents"] == -2475
    bal = c.get("/v1/merchants/mr/balance", params={"cutoff_day": "2026-12-30"}).json()
    assert bal["net_payable_cents"] == 9900 - 2475


def test_07_baseline_idempotent_single_clearing(tmp_path: pathlib.Path) -> None:
    c, _, _ = _setup(tmp_path)
    c.post("/v1/merchants", json={"merchant_id": "mi", "name": "ID", "fee_bps": 50})
    r1 = c.post("/v1/clearing/single", json={"idempotency_key": "ik1", "merchant_id": "mi", "channel": "CARD", "cutoff_day": "2026-12-30", "amount_cents": 4000}).json()
    r2 = c.post("/v1/clearing/single", json={"idempotency_key": "ik1", "merchant_id": "mi", "channel": "CARD", "cutoff_day": "2026-12-30", "amount_cents": 4000}).json()
    assert r1["duplicate"] is False and r2["duplicate"] is True
    assert c.get("/v1/merchants/mi/balance").json()["tx_count"] == 1


def test_08_baseline_cutoff_channel_netting(tmp_path: pathlib.Path) -> None:
    c, _, _ = _setup(tmp_path)
    c.post("/v1/merchants", json={"merchant_id": "mc", "name": "MC", "fee_bps": 100})
    c.post("/v1/clearing/single", json={"idempotency_key": "c1", "merchant_id": "mc", "channel": "ALIPAY", "cutoff_day": "2026-12-30", "amount_cents": 2000})
    c.post("/v1/clearing/single", json={"idempotency_key": "c2", "merchant_id": "mc", "channel": "WECHAT", "cutoff_day": "2026-12-30", "amount_cents": 3000})
    net = c.get("/v1/settlements/cutoff/2026-12-30").json()
    assert len(net["channels"]) == 2 and net["total_net_payable_cents"] == 4950


def test_09_baseline_export_statements(tmp_path: pathlib.Path) -> None:
    c, _, _ = _setup(tmp_path)
    c.post("/v1/merchants", json={"merchant_id": "me", "name": "ME", "fee_bps": 0})
    c.post("/v1/clearing/single", json={"idempotency_key": "e1", "merchant_id": "me", "channel": "BANK", "cutoff_day": "2026-12-30", "amount_cents": 1500})
    ex = c.get("/v1/exports/statements", params={"merchant_id": "me"}).json()
    assert ex["count"] == 1 and ex["items"][0]["net_cents"] == 1500


def test_10_baseline_inactive_merchant_forbidden(tmp_path: pathlib.Path) -> None:
    c, _, _ = _setup(tmp_path)
    c.post("/v1/merchants", json={"merchant_id": "moff", "name": "Off", "fee_bps": 50, "is_active": False})
    assert c.post("/v1/clearing/single", json={"idempotency_key": "o1", "merchant_id": "moff", "channel": "CARD", "cutoff_day": "2026-12-30", "amount_cents": 1000}).status_code == 403


def test_11_baseline_missing_merchant_404(tmp_path: pathlib.Path) -> None:
    c, _, _ = _setup(tmp_path)
    assert c.post("/v1/clearing/single", json={"idempotency_key": "n1", "merchant_id": "ghost", "channel": "CARD", "cutoff_day": "2026-12-30", "amount_cents": 1000}).status_code == 404


def test_12_baseline_zero_fee_merchant(tmp_path: pathlib.Path) -> None:
    c, _, _ = _setup(tmp_path)
    c.post("/v1/merchants", json={"merchant_id": "mz", "name": "Zero", "fee_bps": 0})
    r = c.post("/v1/clearing/single", json={"idempotency_key": "z1", "merchant_id": "mz", "channel": "BANK", "cutoff_day": "2026-12-30", "amount_cents": 9999}).json()
    assert r["fee_cents"] == 0 and r["net_cents"] == 9999


# ==================== 13..18: M1 Composite Indexes & O(1)-SQL Bulk Batch Clearing ====================

def test_13_m1_100_item_batch_eliminates_n_plus_1_within_12_sql_statements(tmp_path: pathlib.Path) -> None:
    c, _, _ = _setup(tmp_path)
    for i in range(5):
        c.post("/v1/merchants", json={"merchant_id": f"bm_{i}", "name": f"BM{i}", "fee_bps": 50 + i * 10})

    items = [
        {
            "idempotency_key": f"b100_{idx}",
            "merchant_id": f"bm_{idx % 5}",
            "channel": "ALIPAY" if idx % 2 == 0 else "WECHAT",
            "entry_type": "PAYMENT",
            "amount_cents": 1000 + idx * 10,
        }
        for idx in range(100)
    ]
    r = c.post("/v1/clearing/batch", json={"batch_id": "batch_100", "cutoff_day": "2026-12-30", "items": items})
    assert r.status_code == 200
    body = r.json()
    assert body["accepted_count"] == 100 and body["duplicate_count"] == 0
    # Baseline runs ~500 SQL statements; M1 bulk single-transaction must run <= 12 SQL statements!
    sql_cnt = int(r.headers["X-SQL-Count"])
    assert sql_cnt <= 12, f"Expected <= 12 SQL statements for 100-item batch, got {sql_cnt}"


def test_14_m1_composite_covering_indexes_used_in_explain_query_plan(tmp_path: pathlib.Path) -> None:
    c, db_file, _ = _setup(tmp_path)
    conn = _db(db_file)
    try:
        plan_entries = " ".join(
            str(dict(r))
            for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT gross_cents, net_cents FROM clearing_entries WHERE merchant_id = 'm1' AND cutoff_day = '2026-12-30' AND channel = 'ALIPAY'"
            ).fetchall()
        )
        plan_postings = " ".join(
            str(dict(r))
            for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT SUM(amount_cents) FROM ledger_postings WHERE cutoff_day = '2026-12-30' AND account_code = 'MERCHANT_PAYABLE' AND direction = 'CREDIT'"
            ).fetchall()
        )
        assert "USING INDEX idx_entries_merch_day_chan" in plan_entries
        assert "USING INDEX idx_postings_day_acct" in plan_postings
    finally:
        conn.close()


def test_15_m1_batch_deduplicates_both_intra_payload_and_preexisting_keys(tmp_path: pathlib.Path) -> None:
    c, db_file, _ = _setup(tmp_path)
    c.post("/v1/merchants", json={"merchant_id": "m_dup", "name": "Dup", "fee_bps": 100})
    c.post("/v1/clearing/single", json={"idempotency_key": "already_db", "merchant_id": "m_dup", "channel": "CARD", "cutoff_day": "2026-12-30", "amount_cents": 5000})

    items = [
        {"idempotency_key": "already_db", "merchant_id": "m_dup", "channel": "CARD", "amount_cents": 5000},
        {"idempotency_key": "fresh_1", "merchant_id": "m_dup", "channel": "CARD", "amount_cents": 2000},
        {"idempotency_key": "fresh_1", "merchant_id": "m_dup", "channel": "CARD", "amount_cents": 2000},
        {"idempotency_key": "fresh_2", "merchant_id": "m_dup", "channel": "CARD", "amount_cents": 3000},
    ]
    r = c.post("/v1/clearing/batch", json={"batch_id": "b_dedup", "cutoff_day": "2026-12-30", "items": items})
    assert r.status_code == 200
    body = r.json()
    assert body["accepted_count"] == 2 and body["duplicate_count"] == 2
    assert int(r.headers["X-SQL-Count"]) <= 12

    conn = _db(db_file)
    try:
        assert conn.execute("SELECT COUNT(*) FROM clearing_entries WHERE merchant_id = 'm_dup'").fetchone()[0] == 3
    finally:
        conn.close()


def test_16_m1_batch_atomic_rollback_on_unknown_or_inactive_merchant(tmp_path: pathlib.Path) -> None:
    c, db_file, _ = _setup(tmp_path)
    c.post("/v1/merchants", json={"merchant_id": "m_ok", "name": "OK", "fee_bps": 50})
    c.post("/v1/merchants", json={"merchant_id": "m_disabled", "name": "Dis", "fee_bps": 50, "is_active": False})

    bad_batch = [
        {"idempotency_key": "at_1", "merchant_id": "m_ok", "channel": "ALIPAY", "amount_cents": 1000},
        {"idempotency_key": "at_2", "merchant_id": "m_disabled", "channel": "ALIPAY", "amount_cents": 2000},
    ]
    r = c.post("/v1/clearing/batch", json={"batch_id": "b_fail", "cutoff_day": "2026-12-30", "items": bad_batch})
    assert r.status_code == 403

    # Atomic transaction guarantee: at_1 must NOT have been partially committed!
    conn = _db(db_file)
    try:
        assert conn.execute("SELECT COUNT(*) FROM clearing_entries").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM settlement_rollups").fetchone()[0] == 0
    finally:
        conn.close()


def test_17_m1_batch_mixed_payments_and_refunds_double_entry_balanced(tmp_path: pathlib.Path) -> None:
    c, db_file, _ = _setup(tmp_path)
    c.post("/v1/merchants", json={"merchant_id": "m_mix", "name": "Mix", "fee_bps": 80})
    items = [
        {"idempotency_key": "mx_1", "merchant_id": "m_mix", "channel": "CARD", "entry_type": "PAYMENT", "amount_cents": 10000},
        {"idempotency_key": "mx_2", "merchant_id": "m_mix", "channel": "CARD", "entry_type": "PAYMENT", "amount_cents": 5000},
        {"idempotency_key": "mx_3", "merchant_id": "m_mix", "channel": "CARD", "entry_type": "REFUND", "amount_cents": 3000},
    ]
    r = c.post("/v1/clearing/batch", json={"batch_id": "b_mix", "cutoff_day": "2026-12-30", "items": items})
    assert r.status_code == 200
    assert int(r.headers["X-SQL-Count"]) <= 12
    body = r.json()
    # gross: 10000 + 5000 - 3000 = 12000; fees: 80 + 40 - 24 = 96; net: 11904
    assert body["gross_delta_cents"] == 12000 and body["fee_delta_cents"] == 96 and body["net_delta_cents"] == 11904

    conn = _db(db_file)
    try:
        d = conn.execute("SELECT SUM(amount_cents) FROM ledger_postings WHERE direction='DEBIT'").fetchone()[0]
        cr = conn.execute("SELECT SUM(amount_cents) FROM ledger_postings WHERE direction='CREDIT'").fetchone()[0]
        assert d == cr == 18000
    finally:
        conn.close()


def test_18_m1_clearing_batches_metadata_persisted_accurately(tmp_path: pathlib.Path) -> None:
    c, db_file, _ = _setup(tmp_path)
    c.post("/v1/merchants", json={"merchant_id": "m_meta", "name": "Meta", "fee_bps": 100})
    items = [{"idempotency_key": f"mt_{i}", "merchant_id": "m_meta", "channel": "WECHAT", "amount_cents": 1000} for i in range(10)]
    r = c.post("/v1/clearing/batch", json={"batch_id": "batch_meta_1", "cutoff_day": "2026-12-30", "items": items})
    assert r.status_code == 200
    conn = _db(db_file)
    try:
        row = conn.execute("SELECT accepted_count, net_delta_cents FROM clearing_batches WHERE batch_id = 'batch_meta_1'").fetchone()
        assert row is not None and int(row["accepted_count"]) == 10 and int(row["net_delta_cents"]) == 9900
    finally:
        conn.close()


# ==================== 19..24: M2 Incremental Materialized Rollup & Cent Conservation ====================

def test_19_m2_merchant_balance_served_from_materialized_rollup_in_constant_sql(tmp_path: pathlib.Path) -> None:
    c, db_file, _ = _setup(tmp_path)
    c.post("/v1/merchants", json={"merchant_id": "m_rol", "name": "Rollup", "fee_bps": 50})
    items = [
        {"idempotency_key": f"rl_{i}", "merchant_id": "m_rol", "channel": "ALIPAY" if i % 2 == 0 else "WECHAT", "amount_cents": 2000}
        for i in range(120)
    ]
    c.post("/v1/clearing/batch", json={"batch_id": "b_rol", "cutoff_day": "2026-12-30", "items": items})

    bal_resp = c.get("/v1/merchants/m_rol/balance", params={"cutoff_day": "2026-12-30"})
    assert bal_resp.status_code == 200
    bal = bal_resp.json()
    assert bal["source"] == "materialized_rollup"
    assert bal["tx_count"] == 120 and bal["net_payable_cents"] == 120 * 1990
    assert int(bal_resp.headers["X-SQL-Count"]) <= 4


def test_20_m2_cutoff_netting_served_from_materialized_rollup(tmp_path: pathlib.Path) -> None:
    c, _, _ = _setup(tmp_path)
    c.post("/v1/merchants", json={"merchant_id": "m_n1", "name": "N1", "fee_bps": 100})
    c.post("/v1/merchants", json={"merchant_id": "m_n2", "name": "N2", "fee_bps": 200})
    items = [
        {"idempotency_key": "cn_1", "merchant_id": "m_n1", "channel": "ALIPAY", "amount_cents": 10000},
        {"idempotency_key": "cn_2", "merchant_id": "m_n2", "channel": "ALIPAY", "amount_cents": 10000},
        {"idempotency_key": "cn_3", "merchant_id": "m_n1", "channel": "UNIONPAY", "entry_type": "REFUND", "amount_cents": 5000},
    ]
    c.post("/v1/clearing/batch", json={"batch_id": "b_cn", "cutoff_day": "2026-12-31", "items": items})
    resp = c.get("/v1/settlements/cutoff/2026-12-31")
    assert resp.status_code == 200
    body = resp.json()
    assert body["source"] == "materialized_rollup"
    assert int(resp.headers["X-SQL-Count"]) <= 3
    assert body["total_net_payable_cents"] == 9900 + 9800 - 4950


def test_21_m2_single_and_batch_interleaved_keep_rollup_exact(tmp_path: pathlib.Path) -> None:
    c, _, _ = _setup(tmp_path)
    c.post("/v1/merchants", json={"merchant_id": "m_int", "name": "Int", "fee_bps": 33})
    # Odd cent amounts testing exact rounding parity between single and batch paths
    c.post("/v1/clearing/single", json={"idempotency_key": "si_1", "merchant_id": "m_int", "channel": "CARD", "cutoff_day": "2026-12-30", "amount_cents": 1337})
    c.post("/v1/clearing/batch", json={
        "batch_id": "bi_1", "cutoff_day": "2026-12-30",
        "items": [
            {"idempotency_key": "bi_a", "merchant_id": "m_int", "channel": "CARD", "amount_cents": 2779},
            {"idempotency_key": "bi_b", "merchant_id": "m_int", "channel": "CARD", "entry_type": "REFUND", "amount_cents": 913},
        ],
    })
    c.post("/v1/clearing/single", json={"idempotency_key": "si_2", "merchant_id": "m_int", "channel": "CARD", "cutoff_day": "2026-12-30", "entry_type": "REFUND", "amount_cents": 401})

    cons = c.get("/v1/ledger/conservation")
    assert cons.status_code == 200
    cdata = cons.json()
    assert cdata["conserved"] is True and cdata["drift_cents"] == 0


def test_22_m2_rebuild_rollups_recovers_tampered_or_empty_rollup_table(tmp_path: pathlib.Path) -> None:
    c, db_file, _ = _setup(tmp_path)
    c.post("/v1/merchants", json={"merchant_id": "m_reb", "name": "Reb", "fee_bps": 75})
    c.post("/v1/clearing/single", json={"idempotency_key": "rb_1", "merchant_id": "m_reb", "channel": "WECHAT", "cutoff_day": "2026-12-30", "amount_cents": 8000})

    # Corrupt settlement_rollups deliberately -> conservation audit MUST detect drift!
    conn = _db(db_file)
    try:
        conn.execute("UPDATE settlement_rollups SET net_payable_cents = net_payable_cents + 999")
        conn.commit()
    finally:
        conn.close()

    bad_audit = c.get("/v1/ledger/conservation").json()
    assert bad_audit["conserved"] is False and bad_audit["drift_cents"] > 0

    # Rebuild rollups idempotently twice -> zero drift restored
    assert c.post("/v1/rollups/rebuild").status_code == 200
    assert c.post("/v1/rollups/rebuild").status_code == 200
    good_audit = c.get("/v1/ledger/conservation").json()
    assert good_audit["conserved"] is True and good_audit["drift_cents"] == 0


def test_23_m2_conservation_audit_detects_double_entry_imbalance(tmp_path: pathlib.Path) -> None:
    c, db_file, _ = _setup(tmp_path)
    c.post("/v1/merchants", json={"merchant_id": "m_imb", "name": "Imb", "fee_bps": 50})
    c.post("/v1/clearing/single", json={"idempotency_key": "im_1", "merchant_id": "m_imb", "channel": "ALIPAY", "cutoff_day": "2026-12-30", "amount_cents": 6000})

    conn = _db(db_file)
    try:
        conn.execute("UPDATE ledger_postings SET amount_cents = amount_cents + 1 WHERE direction = 'CREDIT'")
        conn.commit()
    finally:
        conn.close()

    audit = c.get("/v1/ledger/conservation").json()
    assert audit["conserved"] is False and audit["total_debit_cents"] != audit["total_credit_cents"]


def test_24_m2_multi_day_merchant_balance_aggregation(tmp_path: pathlib.Path) -> None:
    c, _, _ = _setup(tmp_path)
    c.post("/v1/merchants", json={"merchant_id": "m_days", "name": "Days", "fee_bps": 100})
    c.post("/v1/clearing/single", json={"idempotency_key": "d1", "merchant_id": "m_days", "channel": "ALIPAY", "cutoff_day": "2026-12-29", "amount_cents": 5000})
    c.post("/v1/clearing/single", json={"idempotency_key": "d2", "merchant_id": "m_days", "channel": "ALIPAY", "cutoff_day": "2026-12-30", "amount_cents": 7000})
    b_day1 = c.get("/v1/merchants/m_days/balance", params={"cutoff_day": "2026-12-29"}).json()
    b_all = c.get("/v1/merchants/m_days/balance").json()
    assert b_day1["source"] == "materialized_rollup" and b_day1["net_payable_cents"] == 4950
    assert b_all["source"] == "materialized_rollup" and b_all["net_payable_cents"] == 4950 + 6930


# ==================== 25..30: M3 VirtualClock Tiered Token-Bucket Admission Control ====================

def test_25_m3_heavy_export_throttled_with_429_and_retry_after_header(tmp_path: pathlib.Path) -> None:
    c, _, _ = _setup(tmp_path, burst=3, refill=0.5)  # 3 burst tokens, 1 token every 2 seconds
    c.post("/v1/merchants", json={"merchant_id": "m_adm", "name": "Adm", "fee_bps": 50})
    for _ in range(3):
        assert c.get("/v1/exports/statements").status_code == 200

    # 4th immediate export must be rejected with HTTP 429 and Retry-After = 2
    r4 = c.get("/v1/exports/statements")
    assert r4.status_code == 429
    assert int(r4.headers["Retry-After"]) == 2


def test_26_m3_virtual_clock_advance_replenishes_export_tokens_deterministically(tmp_path: pathlib.Path) -> None:
    c, _, _ = _setup(tmp_path, burst=2, refill=0.5)  # 0.5 tokens/sec => 2000ms per token
    assert c.get("/v1/exports/statements").status_code == 200
    assert c.get("/v1/exports/statements").status_code == 200
    blocked = c.get("/v1/exports/statements")
    assert blocked.status_code == 429 and int(blocked.headers["Retry-After"]) == 2

    # Advance VirtualClock by 1000ms -> only 0.5 tokens, still 429 with Retry-After = 1
    c.post("/v1/clock/advance", json={"delta_ms": 1000})
    still_blocked = c.get("/v1/exports/statements")
    assert still_blocked.status_code == 429 and int(still_blocked.headers["Retry-After"]) == 1

    # Advance another 1000ms -> 1.0 token available -> 200 OK!
    c.post("/v1/clock/advance", json={"delta_ms": 1000})
    assert c.get("/v1/exports/statements").status_code == 200


def test_27_m3_core_clearing_never_dropped_during_heavy_export_flood(tmp_path: pathlib.Path) -> None:
    c, _, _ = _setup(tmp_path, burst=2, refill=0.2)
    c.post("/v1/merchants", json={"merchant_id": "m_prio", "name": "Prio", "fee_bps": 50})

    # Exhaust export bucket completely with 15 export flood calls
    export_codes = [c.get("/v1/exports/statements").status_code for _ in range(15)]
    assert export_codes.count(200) == 2 and export_codes.count(429) == 13

    # Core single clearing, batch clearing, and balance queries MUST all succeed 100% (zero 429)!
    for i in range(10):
        rs = c.post("/v1/clearing/single", json={
            "idempotency_key": f"prio_s_{i}", "merchant_id": "m_prio", "channel": "ALIPAY",
            "cutoff_day": "2026-12-30", "amount_cents": 1000,
        })
        assert rs.status_code == 200
    rb = c.post("/v1/clearing/batch", json={
        "batch_id": "prio_b1", "cutoff_day": "2026-12-30",
        "items": [{"idempotency_key": f"prio_b_{i}", "merchant_id": "m_prio", "channel": "WECHAT", "amount_cents": 500} for i in range(10)],
    })
    assert rb.status_code == 200
    assert c.get("/v1/merchants/m_prio/balance").status_code == 200


def test_28_m3_dynamic_export_limit_reconfiguration(tmp_path: pathlib.Path) -> None:
    c, _, _ = _setup(tmp_path, burst=1, refill=1.0)
    assert c.get("/v1/exports/statements").status_code == 200
    assert c.get("/v1/exports/statements").status_code == 429

    cfg = c.post("/v1/admission/export-limits", json={"burst_capacity": 4, "refill_per_sec": 2.0})
    assert cfg.status_code == 200 and cfg.json()["export_burst_capacity"] == 4
    for _ in range(4):
        assert c.get("/v1/exports/statements").status_code == 200
    r5 = c.get("/v1/exports/statements")
    assert r5.status_code == 429 and int(r5.headers["Retry-After"]) == 1


def test_29_m3_burst_tokens_capped_at_capacity_after_long_idle_window(tmp_path: pathlib.Path) -> None:
    c, _, _ = _setup(tmp_path, burst=2, refill=5.0)
    # Advance clock by 1 hour; tokens must cap at burst=2, NOT accumulate 18,000 tokens!
    c.post("/v1/clock/advance", json={"delta_ms": 3_600_000})
    assert c.get("/v1/exports/statements").status_code == 200
    assert c.get("/v1/exports/statements").status_code == 200
    assert c.get("/v1/exports/statements").status_code == 429


def test_30_m3_concurrent_export_flood_strictly_respects_burst_cap(tmp_path: pathlib.Path) -> None:
    c, _, _ = _setup(tmp_path, burst=3, refill=0.01)

    def _hit(_: int) -> int:
        return c.get("/v1/exports/statements").status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        codes = list(pool.map(_hit, range(20)))

    assert codes.count(200) == 3
    assert codes.count(429) == 17


# ==================== 31..36: M4 16-Thread Capacity Probe & Global Telemetry ====================

def test_31_m4_capacity_stats_tracks_sql_budgets_and_tier_counters(tmp_path: pathlib.Path) -> None:
    c, _, _ = _setup(tmp_path, burst=1, refill=0.1)
    c.post("/v1/merchants", json={"merchant_id": "m_st", "name": "St", "fee_bps": 50})
    items = [{"idempotency_key": f"st_{i}", "merchant_id": "m_st", "channel": "ALIPAY", "amount_cents": 1000} for i in range(40)]
    assert c.post("/v1/clearing/batch", json={"batch_id": "b_st", "cutoff_day": "2026-12-30", "items": items}).status_code == 200
    assert c.get("/v1/merchants/m_st/balance").status_code == 200
    assert c.get("/v1/exports/statements").status_code == 200
    assert c.get("/v1/exports/statements").status_code == 429

    st = c.get("/v1/capacity/stats")
    assert st.status_code == 200
    body = st.json()
    assert body["core_clearing_200"] >= 3 and body["core_clearing_429"] == 0
    assert body["heavy_export_200"] == 1 and body["heavy_export_429"] == 1
    assert 1 <= body["p95_sql_count_batch"] <= 12
    assert 1 <= body["p95_sql_count_rollup_query"] <= 4
    assert "idx_entries_merch_day_chan" in body["active_covering_indexes"]


def test_32_m4_in_service_16_thread_stress_probe_zero_drift(tmp_path: pathlib.Path) -> None:
    c, _, _ = _setup(tmp_path)
    r = c.post("/v1/capacity/stress-probe", json={"workers": 16, "batches": 24, "items_per_batch": 25})
    assert r.status_code == 200
    body = r.json()
    assert body["passed"] is True
    assert body["core_failures"] == 0
    assert body["total_accepted_entries"] == 24 * 25
    assert body["max_batch_sql_count"] <= 12
    assert body["conservation"]["conserved"] is True and body["conservation"]["drift_cents"] == 0


def test_33_m4_external_16_thread_http_batch_and_refund_contention(tmp_path: pathlib.Path) -> None:
    c, _, _ = _setup(tmp_path, burst=2, refill=0.1)
    for m in range(4):
        c.post("/v1/merchants", json={"merchant_id": f"cm_{m}", "name": f"CM{m}", "fee_bps": 60})

    def _run_http_batch(b: int) -> int:
        # Interleave export attempt + batch clearing
        c.get("/v1/exports/statements")
        payload = {
            "batch_id": f"http_b_{b}",
            "cutoff_day": "2026-12-30",
            "items": [
                {
                    "idempotency_key": f"hb_{b}_{i}",
                    "merchant_id": f"cm_{i % 4}",
                    "channel": "ALIPAY" if i % 2 == 0 else "WECHAT",
                    "entry_type": "REFUND" if i % 4 == 3 else "PAYMENT",
                    "amount_cents": 2000 + i * 25,
                }
                for i in range(20)
            ],
        }
        resp = c.post("/v1/clearing/batch", json=payload)
        assert resp.status_code == 200
        assert int(resp.headers["X-SQL-Count"]) <= 12
        return int(resp.json()["accepted_count"])

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        counts = list(pool.map(_run_http_batch, range(16)))

    assert sum(counts) == 320
    cons = c.get("/v1/ledger/conservation").json()
    assert cons["conserved"] is True and cons["drift_cents"] == 0


def test_34_m4_concurrent_duplicate_idempotency_storm_zero_double_credit(tmp_path: pathlib.Path) -> None:
    c, _, _ = _setup(tmp_path)
    c.post("/v1/merchants", json={"merchant_id": "m_storm", "name": "Storm", "fee_bps": 100})

    shared_items = [
        {"idempotency_key": f"storm_key_{i}", "merchant_id": "m_storm", "channel": "CARD", "amount_cents": 5000}
        for i in range(15)
    ]

    def _replay(idx: int) -> int:
        r = c.post("/v1/clearing/batch", json={"batch_id": f"storm_b_{idx}", "cutoff_day": "2026-12-30", "items": shared_items})
        assert r.status_code == 200
        assert int(r.headers["X-SQL-Count"]) <= 12
        return int(r.json()["accepted_count"])

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        accepted_counts = list(pool.map(_replay, range(16)))

    # Across 16 concurrent threads submitting the exact same 15 keys, total accepted MUST be 15!
    assert sum(accepted_counts) == 15
    bal = c.get("/v1/merchants/m_storm/balance").json()
    assert bal["source"] == "materialized_rollup"
    assert bal["tx_count"] == 15 and bal["net_payable_cents"] == 15 * 4950


def test_35_m4_cli_rebuild_audit_and_stress_entrypoints(tmp_path: pathlib.Path) -> None:
    import subprocess
    import sys

    db_file = tmp_path / "cli_pay.sqlite3"
    app_root = pathlib.Path(__file__).resolve().parents[1] / "environment"
    import os
    ws = pathlib.Path(os.environ.get("WORKSPACE_DIR", str(app_root)))
    env = dict(os.environ, PYTHONPATH=str(ws))

    p1 = subprocess.run(
        [sys.executable, "-m", "app.cli", "--db", str(db_file), "stress-probe", "--workers", "8", "--batches", "8", "--items", "10"],
        env=env, capture_output=True, text=True,
    )
    assert p1.returncode == 0
    p2 = subprocess.run(
        [sys.executable, "-m", "app.cli", "--db", str(db_file), "audit-conservation"],
        env=env, capture_output=True, text=True,
    )
    assert p2.returncode == 0 and '"conserved": true' in p2.stdout


def test_36_m4_end_to_end_1000_tx_multi_cutoff_capacity_and_conservation(tmp_path: pathlib.Path) -> None:
    c, _, _ = _setup(tmp_path, burst=2, refill=0.5)
    for m in range(6):
        c.post("/v1/merchants", json={"merchant_id": f"em_{m}", "name": f"EM{m}", "fee_bps": 45 + m * 15})

    for b in range(10):
        cday = f"2026-12-{20 + (b % 5)}"
        items = [
            {
                "idempotency_key": f"e2e_{b}_{i}",
                "merchant_id": f"em_{i % 6}",
                "channel": ["ALIPAY", "WECHAT", "UNIONPAY"][i % 3],
                "entry_type": "REFUND" if i % 10 == 9 else "PAYMENT",
                "amount_cents": 1500 + i * 19,
            }
            for i in range(100)
        ]
        r = c.post("/v1/clearing/batch", json={"batch_id": f"e2e_b_{b}", "cutoff_day": cday, "items": items})
        assert r.status_code == 200 and int(r.headers["X-SQL-Count"]) <= 12

    cons = c.get("/v1/ledger/conservation").json()
    assert cons["conserved"] is True and cons["drift_cents"] == 0
    stats = c.get("/v1/capacity/stats").json()
    assert stats["p95_sql_count_batch"] <= 12 and stats["core_clearing_429"] == 0
