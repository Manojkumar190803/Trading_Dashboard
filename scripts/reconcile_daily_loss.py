"""Confirm a reviewed legacy daily loss count after a strategy-wide cutover."""

import argparse
import fcntl
import json
import os
from datetime import date
from pathlib import Path

from strategy_daemon import _daily_loss_base


def reconcile_legacy_loss_count(path: Path, trading_day: date, expected_count: int, confirmed_count: int) -> None:
    if expected_count < 0 or confirmed_count < 0:
        raise ValueError("loss counts must not be negative")
    with path.open("r+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        payload = json.load(handle)
        if not isinstance(payload, dict) or payload.get("trading_day") != trading_day.isoformat():
            raise ValueError("daily loss state date does not match")
        if int(payload.get("losing_trades", -1)) != expected_count:
            raise ValueError("daily loss count changed; review it again")
        pending = payload.get("pending_reconciliation")
        if not isinstance(pending, dict) or "legacy-import" not in pending:
            raise ValueError("no legacy-import review is pending")
        payload["losing_trades"] = confirmed_count
        del pending["legacy-import"]
        content = json.dumps(payload)
        handle.seek(0)
        handle.write(content)
        handle.truncate()
        handle.flush()
        os.fsync(handle.fileno())


def main() -> None:
    parser = argparse.ArgumentParser(description="Confirm a reviewed strategy-wide daily loss count")
    parser.add_argument("--strategy", required=True)
    parser.add_argument("--mode", required=True, choices=("LIVE", "TEST"))
    parser.add_argument("--date", required=True, type=date.fromisoformat)
    parser.add_argument("--expected-count", required=True, type=int)
    parser.add_argument("--confirmed-count", required=True, type=int)
    parser.add_argument("--confirm-broker-history-reviewed", action="store_true", required=True)
    args = parser.parse_args()
    base = _daily_loss_base(args.strategy, args.mode)
    path = base.with_name(f"{base.stem}_{args.date:%Y%m%d}{base.suffix}")
    reconcile_legacy_loss_count(path, args.date, args.expected_count, args.confirmed_count)
    print(f"Reviewed {args.strategy} {args.mode} loss count for {args.date}: {args.confirmed_count}")


if __name__ == "__main__":
    main()