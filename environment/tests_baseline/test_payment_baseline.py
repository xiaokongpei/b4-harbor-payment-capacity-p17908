from __future__ import annotations

import pathlib
import sqlite3

from fastapi.testclient import TestClient

from app.api.main import create_app
from app.common.db import VirtualClock


def _client(tmp_path: pathlib.Path) -> tuple[TestClient, pathlib.Path]:
    db_file = tmp_path / "pay_base.sqlite3"
    app = create_app(db_file, VirtualClock())
    return TestClient(app), db_file


def test_b01_healthz(tmp_path: pathlib.Path) -> None:
    c, _ = _client(tmp_path)
    r = c.get("/healthz")
    assert r.status_code == 200 and r.json()["status"] == "ok"


def test_b02_register_and_update_merchant(tmp_path: pathlib.Path) -> None:
    c, _ = _client(tmp_path)
    r = c.post("/v1/merchants", json={"merchant_id": "m_01", "name": "Acme Shop", "fee_bps": 60})
    assert r.status_code == 200 and r.json()["fee_bps"] == 60


def test_b03_invalid_fee_bps_rejected(tmp_path: pathlib.Path) -> None:
    c, _ = _client(tmp_path)
    assert c.post("/v1/merchants", json={"merchant_id": "m_bad", "name": "Bad", "fee_bps": 9000}).status_code == 422


def test_b04_single_payment_integer_cent_fee_rounding(tmp_path: pathlib.Path) -> None:
    c, _ = _client(tmp_path)
    c.post("/v1/merchants", json={"merchant_id": "m_fee", "name": "FeeTest", "fee_bps": 55})
    # 10000 cents * 55 bps = 55 cents fee, 9945 net
    r = c.post("/v1/clearing/single", json={
        "idempotency_key": "k_1", "merchant_id": "m_fee", "channel": "ALIPAY",
        "cutoff_day": "2026-12-30", "entry_type": "PAYMENT", "amount_cents": 10000,
    })
    assert r.status_code == 200
    body = r.json()
    assert body["gross_cents"] == 10000 and body["fee_cents"] == 55 and body["net_cents"] == 9945


def test_b05_double_entry_postings_balanced(tmp_path: pathlib.Path) -> None:
    c, db_file = _client(tmp_path)
    c.post("/v1/merchants", json={"merchant_id": "m_de", "name": "DE", "fee_bps": 125})
    c.post("/v1/clearing/single", json={
        "idempotency_key": "k_de", "merchant_id": "m_de", "channel": "WECHAT",
        "cutoff_day": "2026-12-30", "entry_type": "PAYMENT", "amount_cents": 3333,
    })
    conn = sqlite3.connect(str(db_file))
    try:
        d = conn.execute("SELECT SUM(amount_cents) FROM ledger_postings WHERE direction='DEBIT'").fetchone()[0]
        cr = conn.execute("SELECT SUM(amount_cents) FROM ledger_postings WHERE direction='CREDIT'").fetchone()[0]
        assert d == cr == 3333
    finally:
        conn.close()


def test_b06_refund_clearing_reverses_net_and_fee(tmp_path: pathlib.Path) -> None:
    c, _ = _client(tmp_path)
    c.post("/v1/merchants", json={"merchant_id": "m_rf", "name": "RF", "fee_bps": 100})
    c.post("/v1/clearing/single", json={
        "idempotency_key": "p_1", "merchant_id": "m_rf", "channel": "CARD",
        "cutoff_day": "2026-12-30", "entry_type": "PAYMENT", "amount_cents": 10000,
    })
    rf = c.post("/v1/clearing/single", json={
        "idempotency_key": "r_1", "merchant_id": "m_rf", "channel": "CARD",
        "cutoff_day": "2026-12-30", "entry_type": "REFUND", "amount_cents": 4000,
    }).json()
    assert rf["gross_cents"] == -4000 and rf["fee_cents"] == -40 and rf["net_cents"] == -3960
    bal = c.get("/v1/merchants/m_rf/balance", params={"cutoff_day": "2026-12-30"}).json()
    assert bal["net_payable_cents"] == 9900 - 3960


def test_b07_idempotency_deduplication(tmp_path: pathlib.Path) -> None:
    c, _ = _client(tmp_path)
    c.post("/v1/merchants", json={"merchant_id": "m_id", "name": "ID", "fee_bps": 50})
    p1 = c.post("/v1/clearing/single", json={
        "idempotency_key": "dup_k", "merchant_id": "m_id", "channel": "CARD",
        "cutoff_day": "2026-12-30", "entry_type": "PAYMENT", "amount_cents": 5000,
    }).json()
    p2 = c.post("/v1/clearing/single", json={
        "idempotency_key": "dup_k", "merchant_id": "m_id", "channel": "CARD",
        "cutoff_day": "2026-12-30", "entry_type": "PAYMENT", "amount_cents": 5000,
    }).json()
    assert p1["duplicate"] is False and p2["duplicate"] is True
    assert c.get("/v1/merchants/m_id/balance").json()["tx_count"] == 1


def test_b08_cutoff_day_channel_netting_summary(tmp_path: pathlib.Path) -> None:
    c, _ = _client(tmp_path)
    c.post("/v1/merchants", json={"merchant_id": "m_c1", "name": "C1", "fee_bps": 100})
    c.post("/v1/clearing/single", json={"idempotency_key": "c_1", "merchant_id": "m_c1", "channel": "ALIPAY", "cutoff_day": "2026-12-30", "amount_cents": 2000})
    c.post("/v1/clearing/single", json={"idempotency_key": "c_2", "merchant_id": "m_c1", "channel": "WECHAT", "cutoff_day": "2026-12-30", "amount_cents": 3000})
    net = c.get("/v1/settlements/cutoff/2026-12-30").json()
    assert len(net["channels"]) == 2 and net["total_net_payable_cents"] == 1980 + 2970


def test_b09_statement_export_filtering(tmp_path: pathlib.Path) -> None:
    c, _ = _client(tmp_path)
    c.post("/v1/merchants", json={"merchant_id": "m_ex", "name": "EX", "fee_bps": 0})
    c.post("/v1/clearing/single", json={"idempotency_key": "e_1", "merchant_id": "m_ex", "channel": "CARD", "cutoff_day": "2026-12-30", "amount_cents": 1200})
    ex = c.get("/v1/exports/statements", params={"merchant_id": "m_ex"}).json()
    assert ex["count"] == 1 and ex["items"][0]["gross_cents"] == 1200


def test_b10_inactive_merchant_blocked(tmp_path: pathlib.Path) -> None:
    c, _ = _client(tmp_path)
    c.post("/v1/merchants", json={"merchant_id": "m_off", "name": "Off", "fee_bps": 50, "is_active": False})
    r = c.post("/v1/clearing/single", json={"idempotency_key": "off_1", "merchant_id": "m_off", "channel": "CARD", "cutoff_day": "2026-12-30", "amount_cents": 1000})
    assert r.status_code == 403


def test_b11_unknown_merchant_returns_404(tmp_path: pathlib.Path) -> None:
    c, _ = _client(tmp_path)
    r = c.post("/v1/clearing/single", json={"idempotency_key": "nf_1", "merchant_id": "no_merch", "channel": "CARD", "cutoff_day": "2026-12-30", "amount_cents": 1000})
    assert r.status_code == 404
    assert c.get("/v1/merchants/no_merch/balance").status_code == 404


def test_b12_zero_fee_bps_merchant_keeps_full_gross(tmp_path: pathlib.Path) -> None:
    c, _ = _client(tmp_path)
    c.post("/v1/merchants", json={"merchant_id": "m_zero", "name": "Zero", "fee_bps": 0})
    r = c.post("/v1/clearing/single", json={"idempotency_key": "z_1", "merchant_id": "m_zero", "channel": "BANK", "cutoff_day": "2026-12-30", "amount_cents": 8888}).json()
    assert r["fee_cents"] == 0 and r["net_cents"] == 8888
