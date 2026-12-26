"""Fail the deployment if the generated valuation dataset is structurally unsafe."""
import json
import math
from pathlib import Path

path = Path(__file__).resolve().parent / "data" / "latest.json"
if not path.exists():
    raise SystemExit("ERROR: data/latest.json does not exist")

with path.open(encoding="utf-8") as handle:
    data = json.load(handle)

if not isinstance(data, dict) or not isinstance(data.get("markets"), dict):
    raise SystemExit("ERROR: invalid top-level JSON structure")
markets = data["markets"]
expected = {"TW": 50, "US": 100, "ETF": 38}
for market, count in expected.items():
    rows = markets.get(market)
    if not isinstance(rows, list) or len(rows) != count:
        raise SystemExit(f"ERROR: {market} expected {count} stocks; got {len(rows) if isinstance(rows, list) else 'invalid'}")
    tickers = [row.get("ticker") for row in rows]
    if any(not ticker for ticker in tickers) or len(set(tickers)) != len(tickers):
        raise SystemExit(f"ERROR: {market} has missing or duplicate tickers")
    for row in rows:
        for field in ("valuation_status", "universe_verified", "valuation_anomalies", "methods_used"):
            if field not in row:
                raise SystemExit(f"ERROR: {row.get('ticker')} missing required field {field}")
        if not isinstance(row["universe_verified"], bool):
            raise SystemExit(f"ERROR: {row['ticker']} universe_verified must be boolean")
        if not isinstance(row["valuation_anomalies"], list):
            raise SystemExit(f"ERROR: {row['ticker']} valuation_anomalies must be a list")
        for key, value in row.items():
            if isinstance(value, float) and not math.isfinite(value):
                raise SystemExit(f"ERROR: {row['ticker']} has non-finite {key}")
        tech = row.get("tech")
        if tech is not None:
            series = tech.get("s") or {}
            lengths = {len(series.get(k) or []) for k in ("d", "o", "h", "l", "c", "v")}
            if len(lengths) != 1 or lengths == {0}:
                raise SystemExit(f"ERROR: {row['ticker']} tech series malformed")
            _m240 = series.get("m240")
            if _m240 is not None and (not isinstance(_m240, list)
                    or len(_m240) != len(series.get("d") or [])
                    or any(v is not None and not isinstance(v, (int, float))
                           for v in _m240)):
                raise SystemExit(f"ERROR: {row['ticker']} tech.s.m240 malformed")
            for _f in ("ma240", "bias60_pct"):
                if tech.get(_f) is not None and not isinstance(tech.get(_f), (int, float)):
                    raise SystemExit(f"ERROR: {row['ticker']} tech.{_f} not numeric")
            if tech.get("trend") not in ("bullish", "bearish", "neutral"):
                raise SystemExit(f"ERROR: {row['ticker']} tech trend invalid")

for market in ("TW", "US"):
    for row in markets[market]:
        for field in ("beta", "analyst_target", "analyst_count",
                      "hist_pe_median", "hist_pb_median",
                      "confidence_breakdown"):
            if field not in row:
                raise SystemExit(f"ERROR: {row.get('ticker')} missing {field}")
        # Analyst target is display-only: it must never be a model input.
        if "Analyst" in str(row.get("methods_used_names") or ""):
            raise SystemExit(f"ERROR: {row['ticker']} analyst target in models")

for row in markets.get("ETF", []):
    for field in ("code", "asset_class", "nav", "premium_pct",
                  "dividend_yield_pct", "expense_ratio_pct", "top_holdings",
                  "constituent_weights", "holdings_count"):
        if field not in row:
            raise SystemExit(f"ERROR: ETF {row.get('ticker')} missing field {field}")
    if not isinstance(row["constituent_weights"], list) or any(
            not isinstance(pair, list) or len(pair) != 2
            or not isinstance(pair[0], str)
            or not isinstance(pair[1], (int, float))
            for pair in row["constituent_weights"]):
        raise SystemExit(f"ERROR: ETF {row['ticker']} constituent_weights malformed")
    if len(row["top_holdings"] or []) > 20:
        raise SystemExit(f"ERROR: ETF {row['ticker']} top_holdings exceeds display cap 20")
    if row["asset_class"] in ("債券", "商品（黃金）") and row.get("fair_value") is not None:
        raise SystemExit(f"ERROR: bond/commodity ETF {row['ticker']} must not carry a fair value")

# Coverage thresholds instead of all-or-nothing: a few tickers failing
# (Yahoo rate limit / delisted) must not block deployment, since refresh
# keeps their previous values marked stale. Fail only on broad breakage.
all_rows = [row for rows in markets.values() for row in rows]
total = len(all_rows)
priced = sum(1 for row in all_rows if row.get("price") is not None)
with_tech = sum(1 for row in all_rows if row.get("tech"))
stale = sum(1 for row in all_rows if row.get("stale"))
for row in all_rows:
    if "stale" in row and not isinstance(row["stale"], bool):
        raise SystemExit(f"ERROR: {row['ticker']} stale must be boolean")
    if row.get("stale") and not row.get("data_as_of"):
        raise SystemExit(f"ERROR: {row['ticker']} stale without data_as_of")

# A priced row behind its market group's latest evidenced trading day
# must be flagged stale; otherwise a source quietly returning
# yesterday's close passes as fresh (2026-12-23 TW ETFs, stale=0).
for group_name, suffixes in (("TW", (".TW", ".TWO")), ("US", ())):
    group_rows = [row for row in all_rows
                  if (row["ticker"].endswith((".TW", ".TWO"))
                      if group_name == "TW"
                      else not row["ticker"].endswith((".TW", ".TWO")))
                  and row.get("price") is not None and row.get("price_as_of")]
    counts = {}
    for row in group_rows:
        counts[row["price_as_of"]] = counts.get(row["price_as_of"], 0) + 1
    evidenced = [day for day, n in counts.items() if n >= 5]
    latest = max(evidenced) if evidenced else (max(counts) if counts else None)
    for row in group_rows:
        if latest and row["price_as_of"] < latest and not row.get("stale"):
            raise SystemExit(
                f"ERROR: {row['ticker']} price_as_of {row['price_as_of']} "
                f"lags {group_name} latest {latest} but is not marked stale")
print(f"coverage: priced {priced}/{total} ({priced / total:.1%}), "
      f"tech {with_tech}/{total} ({with_tech / total:.1%}), stale {stale}")
if priced / total < 0.90:
    raise SystemExit(f"ERROR: priced coverage {priced}/{total} below 90%")
if with_tech / total < 0.85:
    raise SystemExit(f"ERROR: tech coverage {with_tech}/{total} below 85%")

# Hidden constituent pool: internal valuation only, must not leak into
# the listed universe, and must respect its cap.
hidden = data.get("hidden_pool") or {}
if hidden:
    tickers = hidden.get("tickers") or []
    listed = {row["ticker"] for rows in markets.values() for row in rows}
    if len(tickers) > (hidden.get("cap") or 0):
        raise SystemExit("ERROR: hidden pool exceeds cap")
    if len(set(tickers)) != len(tickers):
        raise SystemExit("ERROR: hidden pool duplicate tickers")
    overlap = listed.intersection(tickers)
    if overlap:
        raise SystemExit(f"ERROR: hidden pool overlaps listed universe {overlap}")
    if not (0 <= (hidden.get("valued") or 0) <= len(tickers)):
        raise SystemExit("ERROR: hidden pool valued count invalid")
    print(f"hidden pool: selected {len(tickers)}, valued {hidden.get('valued')}")
for row in markets.get("ETF", []):
    cov = row.get("constituent_coverage_pct")
    total = row.get("holdings_total_weight_pct")
    if cov is not None and total is not None and cov > total + 0.5:
        raise SystemExit(f"ERROR: ETF {row['ticker']} coverage exceeds holdings weight")

# Calendar: optional per row, but when present dates must be ISO and
# sourced; never fabricated placeholders.
import re as _re
_cal = 0
for row in all_rows:
    cal = row.get("calendar")
    if cal is None:
        continue
    _cal += 1
    if not isinstance(cal, dict) or not cal.get("source"):
        raise SystemExit(f"ERROR: {row['ticker']} calendar missing source")
    for _k in ("ex_dividend_date", "dividend_pay_date", "earnings_date"):
        _v = cal.get(_k)
        if _v is not None and not _re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(_v)):
            raise SystemExit(f"ERROR: {row['ticker']} calendar {_k} not ISO date")
print(f"calendar coverage: {_cal}/{len(all_rows)} rows")

# Scenario monotonicity: bear <= base <= bull whenever present.
for row in all_rows:
    base, bear, bull = row.get("fair_value"), row.get("bear_value"), row.get("bull_value")
    if base is not None and bear is not None and bear > base + 1e-9:
        raise SystemExit(f"ERROR: {row['ticker']} bear {bear} > base {base}")
    if base is not None and bull is not None and bull < base - 1e-9:
        raise SystemExit(f"ERROR: {row['ticker']} bull {bull} < base {base}")
    if bear is not None and bull is not None and bear > bull + 1e-9:
        raise SystemExit(f"ERROR: {row['ticker']} bear {bear} > bull {bull}")

# Taiwan chips confirmation layer: TW 50 + TW ETF 20 carry chips,
# US rows must not carry fake chips. Coverage threshold, not all-or-
# nothing, because a source outage keeps old values labelled stale.
_tw_rows = [r for r in markets["TW"]] + [
    r for r in markets["ETF"] if r.get("market") == "TW"]
_us_rows = [r for r in markets["US"]] + [
    r for r in markets["ETF"] if r.get("market") == "US"]
_chips = [r for r in _tw_rows if isinstance(r.get("chips"), dict)]
for row in _us_rows:
    if row.get("chips") is not None:
        raise SystemExit(f"ERROR: US row {row['ticker']} carries chips")
for row in _chips:
    c = row["chips"]
    for _k in ("inst_as_of", "margin_as_of"):
        if c.get(_k) is not None and not _re.fullmatch(
                r"\d{4}-\d{2}-\d{2}", str(c[_k])):
            raise SystemExit(f"ERROR: {row['ticker']} chips.{_k} not ISO")
    if not isinstance(c.get("labels"), list):
        raise SystemExit(f"ERROR: {row['ticker']} chips.labels not list")
    if c.get("confirm") not in (None, "籌碼確認", "籌碼背離"):
        raise SystemExit(f"ERROR: {row['ticker']} chips.confirm invalid")
print(f"chips coverage: {len(_chips)}/{len(_tw_rows)} Taiwan rows")
if len(_chips) < 63:
    raise SystemExit(f"ERROR: chips coverage {len(_chips)}/70 below 90%")

print("DATA VALIDATION PASSED: TW 50 + US 100 stocks + 38 ETFs")
