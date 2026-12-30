from __future__ import annotations

import argparse
import json
import pathlib

from app.batch_ingest.service import BatchClearingIngestor
from app.capacity_probe.service import CapacityStressVerifier
from app.common.db import VirtualClock, init_db
from app.rollup_ledger.service import IncrementalRollupLedger


def main() -> int:
    ap = argparse.ArgumentParser(description="Payment Clearing Capacity Engineering CLI")
    ap.add_argument("--db", required=True, help="SQLite DB file")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("rebuild-rollups")
    sub.add_parser("audit-conservation")
    p_stress = sub.add_parser("stress-probe")
    p_stress.add_argument("--workers", type=int, default=16)
    p_stress.add_argument("--batches", type=int, default=16)
    p_stress.add_argument("--items", type=int, default=20)

    args = ap.parse_args()
    db_path = pathlib.Path(args.db)
    init_db(db_path)
    clk = VirtualClock()
    BatchClearingIngestor(db_path, clk).ensure_indexes()

    if args.cmd == "rebuild-rollups":
        res = IncrementalRollupLedger(db_path, clk).rebuild_rollups()
    elif args.cmd == "audit-conservation":
        res = IncrementalRollupLedger(db_path, clk).audit_ledger_conservation()
    elif args.cmd == "stress-probe":
        res = CapacityStressVerifier(db_path, clk).run_concurrent_stress_probe(args.workers, args.batches, args.items)
    else:
        raise ValueError(args.cmd)

    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
