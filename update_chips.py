"""Lightweight Taiwan chips refresh (Mon-Fri ~21:40 Asia/Taipei).

Updates only the chips confirmation layer in data/latest.json from
TWSE/TPEx official bulk tables; valuation, prices and technicals are
untouched. Margin balances publish in the evening (~21:00), after the
17:40 full refresh, hence this separate run. On fetch failure the old
chips values stay, labelled stale with their data dates; exit code is
non-zero only when coverage collapses, so the schedule shows failure.
"""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import chips as chips_mod

ROOT = Path(__file__).resolve().parent
LATEST = ROOT / "data" / "latest.json"


def main():
    payload = json.loads(LATEST.read_text(encoding="utf-8"))
    markets = payload.get("markets") or {}
    # Target = latest Taiwan price date in the snapshot, so holidays
    # and the US-session refresh never move the chips date backwards.
    tw_dates = [row.get("price_as_of") for rows in markets.values()
                for row in rows
                if str(row.get("ticker", "")).endswith((".TW", ".TWO"))
                and row.get("price_as_of")]
    target = max(tw_dates) if tw_dates else None
    history = chips_mod.merge_histories(
        chips_mod.load_history(), chips_mod.history_from_latest(payload))
    history, status = chips_mod.update_and_attach(
        markets, history, target_date=target)
    chips_mod.save_history(history)
    chips_mod.embed_history(payload, history)
    stats = payload.setdefault("refresh_stats", {})
    stats.update({
        "chips_attached": status.get("attached", 0),
        "chips_coverage": status.get("coverage"),
        "chips_inst_as_of": status.get("inst_as_of"),
        "chips_margin_as_of": status.get("margin_as_of"),
        "chips_stale": status.get("stale"),
        "chips_error": status.get("error"),
        "chips_updated_at": datetime.now(timezone.utc).isoformat(),
    })
    payload["updated_at"] = datetime.now(timezone.utc).isoformat()
    temporary = LATEST.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":"),
                   allow_nan=False), encoding="utf-8")
    temporary.replace(LATEST)
    print("chips update", status)
    coverage = status.get("coverage") or {}
    if status.get("attached", 0) < 63 or coverage.get("inst", 0) < 63:
        print("ERROR: chips coverage collapsed; old values preserved")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
