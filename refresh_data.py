"""Fetch market data and produce data/latest.json for the static dashboard.

Anti-rate-limit design (Yahoo/yfinance has no published quota and GitHub
Actions uses shared IPs):
- OHLCV via chunked yf.download instead of per-ticker history calls;
  per-ticker history only as fallback for tickers missing from the batch.
- Slow-changing stock fundamentals cached inside data/latest.json
  (fundamentals_cache; the workflow already commits/deploys that file, so
  no workflow change is needed) with a 5-day TTL and staggered refresh,
  so only ~1/5 of stocks need get_info on a given day. ETF expense ratio /
  top holdings cached 7 days; ETF NAV/yield still fetched daily (36 calls).
- Bounded retry with exponential backoff + jitter on 429/transient errors.
- A ticker that still fails keeps the previous run's values, marked
  stale with data_as_of, instead of failing the whole refresh.
"""
import base64
import copy
import hashlib
import json
import math
import os
import random
import re
import time
import urllib.request
from datetime import datetime, timezone, date, timedelta
from pathlib import Path

import yfinance as yf

from universe import (get_universe, get_etf_universe, ETF_FALLBACK_HOLDINGS,
                    ETF_FALLBACK_AS_OF)
from valuation_engine import run_valuation, assumptions_for, classify_company_type
from technicals import compute_technicals
import chips as chips_mod

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(exist_ok=True)
OUTPUT = DATA_DIR / "latest.json"
HISTORY = DATA_DIR / "history.json"

FUNDAMENTALS_TTL_DAYS = 5
ETF_FUNDS_TTL_DAYS = 7
HIST_TTL_DAYS = 90  # own-history multiples: annual data, refresh rarely
CAL_TTL_DAYS = 7  # ex-dividend / earnings calendar rotation
DOWNLOAD_CHUNK = 50
RETRY_ATTEMPTS = 3
RETRY_BASE_SEC = float(os.environ.get("REFRESH_RETRY_BASE_SEC", "2"))
TODAY = date.today()

STATS = {"download_calls": 0, "history_fallback_calls": 0, "info_calls": 0,
         "funds_calls": 0, "moneydj_calls": 0, "financials_calls": 0, "calendar_calls": 0, "twse_fallback_calls": 0, "retries": 0, "cache_hits": 0, "cache_refreshes": 0}
PREVIOUS = {}   # ticker -> previous run's row (stale fallback source)
CACHE = {}      # ticker -> fundamentals_cache entry persisted in latest.json

STOCK_FUND_FIELDS = (
    "name", "sector", "industry", "currency", "market_cap", "forward_eps",
    "trailing_eps", "bvps", "roe", "trailing_ebitda", "trailing_fcf",
    "trailing_revenue", "trailing_ebit", "forward_ebitda", "forward_fcf",
    "revenue", "ebit", "dividend_rate", "diluted_shares", "net_debt",
    "fcf_margin_ttm", "fcf_margin", "net_debt_to_ebitda",
    "beta", "analyst_target", "analyst_count",
    "universe_verified", "verification_detail",
)
ETF_FUNDS_FIELDS = ("expense_ratio_pct", "top_holdings", "constituent_weights",
                    "holdings_count", "holdings_total_weight_pct",
                    "holdings_fallback", "holdings_source", "holdings_as_of",
                    "holdings_pool_version")
# MoneyDJ basic0007b lists every holding (0050: 51 rows incl. the 50
# constituents; SPYM ~502; VTI >1,100). Parse all rows from the same
# single page request, but persist compactly: top-20 with names for
# display plus [ticker, weight] pairs for every TW/US-mappable
# constituent. Constituents outside the 150-stock radar universe feed
# a hidden valuation pool (below): valued internally only, never
# listed in the UI universe or accuracy history, purely to raise ETF
# constituent-weighted coverage.
MONEYDJ_MAX_HOLDINGS = 2000
ETF_DISPLAY_HOLDINGS = 20
HOLDINGS_POOL_VERSION = 2
# Hidden pool: per equity ETF, its top-30 non-radar constituents are
# candidates; candidates are ranked by aggregate weight across ETFs
# and capped globally. Measured 2026-12-17 (full-pool run): union is
# 316 tickers, 240 valued; average ETF coverage cap150 71.3% /
# cap200 72.4% / cap250 73.4% / cap316 73.9%. Cap 320 keeps the
# whole top-30 union (headroom for drift) at ~320/7 ≈ 46 info
# calls/day steady-state fundamentals rotation.
HIDDEN_POOL_CAP = 320
HIDDEN_PER_ETF = 30
HIDDEN_FUND_TTL_DAYS = 7
RADAR_TICKERS = {row["ticker"].upper()
                 for rows in get_universe().values() for row in rows}


def normalize_constituent(symbol):
    """MoneyDJ symbol -> Yahoo ticker, or None if not TW/US mappable.
    TW listings keep .TW/.TWO; US share classes arrive as BRK.B and
    become BRK-B; other markets (.KS/.HK/.JP futures .TF etc.) are
    skipped rather than valued with a wrong-market listing."""
    symbol = str(symbol or "").upper().strip()
    if re.fullmatch(r"\d{4,6}[A-Z]?\.(TW|TWO)", symbol):
        return symbol
    if re.fullmatch(r"[A-Z]{1,5}([.-][A-Z]{1,2})?", symbol):
        return symbol.replace(".", "-")
    return None


def number_or_none(value):
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def is_verified(ticker, info, market):
    """Verify identity conservatively; no successful lookup means unverified."""
    returned_symbol = str(info.get("symbol") or "").upper().strip()
    quote_type = str(info.get("quoteType") or "").upper().strip()
    expected = ticker.upper().strip()
    market_suffix_ok = (market == "TW" and expected.endswith(".TW")) or (
        market == "US" and not expected.endswith((".TW", ".TWO"))
    )
    return bool(returned_symbol == expected and quote_type == "EQUITY" and market_suffix_ok)


def clean_value(value):
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(k): clean_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean_value(v) for v in value]
    try:
        return clean_value(value.item())
    except (AttributeError, ValueError, TypeError):
        return str(value)


_TRANSIENT_HINTS = ("429", "rate limit", "ratelimit", "too many requests",
                    "timeout", "timed out", "connection", "temporarily",
                    "502", "503", "504", "empty info")


def with_retry(label, fn, counter, attempts=RETRY_ATTEMPTS):
    """Bounded retry with exponential backoff + jitter, transient errors only."""
    for attempt in range(attempts):
        STATS[counter] += 1
        try:
            return fn()
        except Exception as exc:
            message = str(exc).lower()
            transient = any(hint in message for hint in _TRANSIENT_HINTS)
            if not transient or attempt == attempts - 1:
                raise
            STATS["retries"] += 1
            delay = RETRY_BASE_SEC * (2 ** attempt) + random.uniform(0, 1)
            print(f"retry {label} in {delay:.1f}s after: {str(exc)[:100]}")
            time.sleep(delay)


def _stagger_days(ticker, ttl):
    return int(hashlib.md5(ticker.encode()).hexdigest(), 16) % ttl


def cache_due(ticker):
    entry = CACHE.get(ticker)
    if not entry:
        return True
    next_refresh = entry.get("next_refresh") or ""
    return next_refresh <= TODAY.isoformat()


def cache_store(ticker, kind, fields, ttl, initial=False):
    # Initial seeding staggers next_refresh over the TTL window so the
    # whole universe does not expire (and refetch) on the same day.
    offset = 1 + _stagger_days(ticker, ttl) if initial else ttl
    CACHE[ticker] = {
        "kind": kind,
        "fetched_at": TODAY.isoformat(),
        "next_refresh": (TODAY + timedelta(days=offset)).isoformat(),
        "fields": copy.deepcopy(fields),
    }
    STATS["cache_refreshes"] += 1


def load_previous():
    """Load previous latest.json: stale-fallback rows + fundamentals cache.
    First run after this change seeds the cache from previous rows (their
    fundamentals are at most one run old) with staggered expiry, avoiding
    a 186-ticker get_info burst on deploy day."""
    if not OUTPUT.exists():
        return
    try:
        payload = json.loads(OUTPUT.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    previous_date = str(payload.get("updated_at") or "")[:10] or TODAY.isoformat()
    for rows in (payload.get("markets") or {}).values():
        for row in rows or []:
            if row.get("ticker"):
                PREVIOUS[row["ticker"]] = row
    cached = payload.get("fundamentals_cache")
    if isinstance(cached, dict) and cached:
        CACHE.update(cached)
        return
    for ticker, row in PREVIOUS.items():
        if row.get("is_etf"):
            fields = {k: row[k] for k in ETF_FUNDS_FIELDS if k in row}
            if fields.get("top_holdings"):
                CACHE[ticker] = {
                    "kind": "etf_funds", "fetched_at": previous_date,
                    "next_refresh": (TODAY + timedelta(
                        days=1 + _stagger_days(ticker, ETF_FUNDS_TTL_DAYS))).isoformat(),
                    "fields": fields}
        else:
            fields = {k: row[k] for k in STOCK_FUND_FIELDS if k in row}
            if fields.get("sector") or fields.get("forward_eps") is not None:
                CACHE[ticker] = {
                    "kind": "stock", "fetched_at": previous_date,
                    "next_refresh": (TODAY + timedelta(
                        days=1 + _stagger_days(ticker, FUNDAMENTALS_TTL_DAYS))).isoformat(),
                    "fields": fields}


def bars_from_frame(frame):
    bars = []
    if frame is None:
        return bars
    try:
        frame = frame.dropna(subset=["Close"])
    except Exception:
        return bars
    for stamp, row_ in frame.iterrows():
        bar = {"date": stamp.date(),
               "open": number_or_none(row_.get("Open")),
               "high": number_or_none(row_.get("High")),
               "low": number_or_none(row_.get("Low")),
               "close": number_or_none(row_.get("Close")),
               "volume": number_or_none(row_.get("Volume")) or 0}
        if None not in (bar["open"], bar["high"], bar["low"], bar["close"]):
            bars.append(bar)
    return bars


def download_bars(tickers):
    """Chunked yf.download for all tickers; per-ticker history only for
    tickers missing from the batch (skipping known-dead tickers whose
    previous run also had no price, e.g. delisted symbols)."""
    result = {}
    for start in range(0, len(tickers), DOWNLOAD_CHUNK):
        chunk = tickers[start:start + DOWNLOAD_CHUNK]
        frame = None
        try:
            frame = with_retry(
                f"download[{start}]",
                lambda chunk=chunk: yf.download(
                    chunk, period="2y", auto_adjust=True, group_by="ticker",
                    threads=False, progress=False),
                "download_calls")
        except Exception as exc:
            print(f"batch download failed for chunk {start}: {str(exc)[:120]}")
        for ticker in chunk:
            bars = []
            if frame is not None and not getattr(frame, "empty", True):
                try:
                    sub = frame[ticker] if len(chunk) > 1 else frame
                    bars = bars_from_frame(sub)
                except Exception:
                    bars = []
            if bars:
                result[ticker] = bars
    for ticker in tickers:
        if ticker in result:
            continue
        previous = PREVIOUS.get(ticker) or {}
        if ticker in PREVIOUS and previous.get("price") is None:
            result[ticker] = []  # known missing last run; don't hammer Yahoo
            continue
        try:
            history = with_retry(
                f"history {ticker}",
                lambda ticker=ticker: yf.Ticker(ticker).history(
                    period="2y", auto_adjust=True),
                "history_fallback_calls")
            result[ticker] = bars_from_frame(history)
        except Exception as exc:
            print(f"history fallback failed {ticker}: {str(exc)[:120]}")
            result[ticker] = []
    return supplement_twse_lagging(result)


def _expected_last_date(last_dates):
    """Latest trading day evidenced by at least 5 tickers (guards against
    one spurious future bar dragging the whole group)."""
    counts = {}
    for day in last_dates:
        counts[day] = counts.get(day, 0) + 1
    evidenced = [day for day, n in counts.items() if n >= 5]
    return max(evidenced) if evidenced else (max(counts) if counts else None)


def _twse_month_bars(code, year, month):
    """Official TWSE daily bars for one listed (.TW) code/month.

    Yahoo intermittently returns a NaN close for TWSE-listed ETFs on the
    latest trading day (seen 2026-12-23: all 11 listed TW ETFs lagged a
    day while TW stocks and TPEx .TWO ETFs updated), so lagging .TW
    tickers are topped up from the exchange itself."""
    url = ("https://www.twse.com.tw/exchangeReport/STOCK_DAY"
           f"?response=json&date={year:04d}{month:02d}01&stockNo={code}")
    request = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=30) as response:
        payload = json.loads(response.read().decode("utf-8", "replace"))
    if payload.get("stat") != "OK":
        raise RuntimeError(f"TWSE stat={payload.get('stat')}")
    fields = payload.get("fields") or []
    idx = {name: fields.index(name) for name in
           ("日期", "成交股數", "開盤價", "最高價", "最低價", "收盤價")}

    def num(value):
        return number_or_none(str(value).replace(",", "").strip())

    bars = []
    for row_ in payload.get("data") or []:
        roc = str(row_[idx["日期"]]).split("/")
        if len(roc) != 3:
            continue
        bar = {"date": date(int(roc[0]) + 1911, int(roc[1]), int(roc[2])),
               "open": num(row_[idx["開盤價"]]),
               "high": num(row_[idx["最高價"]]),
               "low": num(row_[idx["最低價"]]),
               "close": num(row_[idx["收盤價"]]),
               "volume": num(row_[idx["成交股數"]]) or 0}
        if None not in (bar["open"], bar["high"], bar["low"], bar["close"]):
            bars.append(bar)
    return bars


def supplement_twse_lagging(result):
    """Append TWSE official bars to .TW tickers whose Yahoo series ends
    before the TW group's latest evidenced trading day. Failures leave
    the series lagging; mark_price_lagging then flags it stale instead
    of silently presenting the old close as current."""
    tw = {t: bars for t, bars in result.items()
          if t.endswith(".TW") and bars}
    if not tw:
        return result
    expected = _expected_last_date([bars[-1]["date"] for bars in tw.values()])
    lagging = [t for t, bars in tw.items() if bars[-1]["date"] < expected]
    for ticker in lagging:
        bars = result[ticker]
        last = bars[-1]["date"]
        months = []
        cursor = date(last.year, last.month, 1)
        while cursor <= expected:
            months.append((cursor.year, cursor.month))
            cursor = (date(cursor.year + 1, 1, 1) if cursor.month == 12
                      else date(cursor.year, cursor.month + 1, 1))
        try:
            added = []
            for year, month in months:
                STATS["twse_fallback_calls"] += 1
                added.extend(
                    bar for bar in _twse_month_bars(ticker[:-3], year, month)
                    if last < bar["date"] <= expected)
                time.sleep(0.35)  # be polite to the exchange endpoint
            if added:
                result[ticker] = bars + sorted(added, key=lambda b: b["date"])
                print(f"TWSE supplement {ticker}: +{len(added)} bar(s) "
                      f"to {result[ticker][-1]['date']}")
            else:
                print(f"TWSE supplement {ticker}: no newer bar "
                      f"(still {last}, expected {expected})")
        except Exception as exc:
            print(f"TWSE supplement failed {ticker}: {str(exc)[:120]}")
    return result


def mark_price_lagging(all_rows):
    """Flag every priced row whose price date lags its market group's
    latest evidenced trading day. Stale used to mean only 'fetch failed
    and fell back', so a source returning yesterday's close as a valid
    bar counted as fresh (stale=0 while 11 ETFs were a day behind).
    Returns (lagging tickers, {group: latest date})."""
    def group(row):
        return "TW" if row["ticker"].endswith((".TW", ".TWO")) else "US"

    latest = {}
    for name in ("TW", "US"):
        days = [date.fromisoformat(row["price_as_of"]) for row in all_rows
                if group(row) == name and row.get("price") is not None
                and row.get("price_as_of")]
        latest[name] = _expected_last_date(days)
    lagging = []
    for row in all_rows:
        expected = latest[group(row)]
        if (expected and row.get("price") is not None
                and row.get("price_as_of")
                and date.fromisoformat(row["price_as_of"]) < expected):
            row["stale"] = True
            row["price_lagging"] = True
            row["notes"] = (row.get("notes") + "；" if row.get("notes")
                            else "") + (
                f"價格日期 {row['price_as_of']} 落後最新交易日 "
                f"{expected.isoformat()}，估值與技術標記請謹慎判讀")
            lagging.append(row["ticker"])
    return lagging, {name: (day.isoformat() if day else None)
                      for name, day in latest.items()}


def apply_bars(row, bars):
    """Set price/price_as_of/tech from bars; return True if price present."""
    if not bars:
        return False
    last = bars[-1]
    row["price"] = last["close"]
    row["price_as_of"] = str(last["date"])
    row["data_as_of"] = row["price_as_of"]
    try:
        row["tech"] = compute_technicals(bars)
    except Exception as exc:
        row["notes"] = (row["notes"] + "；" if row["notes"] else "") + \
            f"技術指標計算失敗：{str(exc)[:120]}"
    return row["price"] is not None


def apply_stale_fallback(row):
    """Keep previous run's price/tech when this run could not fetch them.
    Marks stale + data_as_of so the UI can badge it; never raises."""
    previous = PREVIOUS.get(row["ticker"]) or {}
    if row.get("price") is None and previous.get("price") is not None:
        row["price"] = previous["price"]
        row["price_as_of"] = previous.get("price_as_of")
        row["data_as_of"] = previous.get("data_as_of") or previous.get("price_as_of")
        if row.get("tech") is None:
            row["tech"] = copy.deepcopy(previous.get("tech"))
        row["stale"] = True
        row["notes"] = (row["notes"] + "；" if row["notes"] else "") + \
            f"行情取得失敗，沿用 {row['data_as_of']} 舊資料"
    elif row.get("tech") is None and previous.get("tech") is not None:
        row["tech"] = copy.deepcopy(previous["tech"])
        row["stale"] = True
        row["notes"] = (row["notes"] + "；" if row["notes"] else "") + \
            "技術資料取得失敗，沿用上次技術指標"
    return row


def fetch_info(ticker):
    """get_info with retry; empty response treated as possibly rate-limited."""
    def _get():
        info = yf.Ticker(ticker).get_info() or {}
        if not info:
            raise RuntimeError("empty info response (possibly rate limited)")
        return info
    return with_retry(f"info {ticker}", _get, "info_calls", attempts=2)


def _ts_to_date(value):
    """Yahoo epoch seconds -> ISO date (UTC), or None."""
    n = number_or_none(value)
    if n is None or n <= 0:
        return None
    if n > 1e12:
        n /= 1000
    try:
        return datetime.fromtimestamp(n, tz=timezone.utc).date().isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def extract_calendar(info):
    """Ex-dividend / payment / earnings dates from a get_info dict.
    Yahoo leaves these empty for most TW ETFs; empty stays empty
    (labelled 未提供 in the UI) rather than being fabricated."""
    return {
        "ex_dividend_date": _ts_to_date(info.get("exDividendDate")),
        "dividend_pay_date": _ts_to_date(info.get("dividendDate")),
        "distribution_per_unit": number_or_none(
            info.get("lastDividendValue")),
        "earnings_date": _ts_to_date(
            info.get("earningsTimestampStart")
            or info.get("earningsTimestamp")),
        "source": "Yahoo Finance info",
        "as_of": TODAY.isoformat(),
    }


def attach_calendar(row, info=None):
    """Attach row['calendar'] with 7-day staggered cache rotation.
    Free when this run already fetched info; otherwise only the
    ~1/7 slice whose stagger day is today refetches, so first deploy
    fills coverage over a week instead of bursting 188 info calls."""
    ticker = row["ticker"]
    key = ticker + "#cal"
    if info:
        cal = extract_calendar(info)
        cache_store(key, "calendar", cal, CAL_TTL_DAYS,
                    initial=key not in CACHE)
        row["calendar"] = cal
        return
    entry = CACHE.get(key)
    if entry and not cache_due(key):
        row["calendar"] = copy.deepcopy(entry["fields"])
        return
    due_today = _stagger_days(ticker, CAL_TTL_DAYS) ==         TODAY.toordinal() % CAL_TTL_DAYS
    if entry and not due_today:
        row["calendar"] = copy.deepcopy(entry["fields"])
        return
    if not entry and not due_today:
        row["calendar"] = None
        return
    try:
        cal = extract_calendar(fetch_info(ticker))
        STATS["calendar_calls"] += 1
        cache_store(key, "calendar", cal, CAL_TTL_DAYS,
                    initial=entry is None)
        row["calendar"] = cal
    except Exception:
        row["calendar"] = copy.deepcopy(entry["fields"]) if entry else None


def extract_stock_fields(info, ticker, market, curated_name):
    """Fundamental fields from a get_info dict (the cacheable subset)."""
    fields = {}
    notes = []
    yahoo_name = info.get("longName") or info.get("shortName")
    fields["name"] = (yahoo_name or curated_name or ticker) if market == "US" else curated_name
    fields["sector"] = info.get("sector") or info.get("industry")
    fields["industry"] = info.get("industry")
    fields["market_cap"] = number_or_none(info.get("marketCap"))
    fields["currency"] = info.get("currency") or ("TWD" if market == "TW" else "USD")
    fields["forward_eps"] = number_or_none(info.get("forwardEps"))
    fields["trailing_eps"] = number_or_none(info.get("trailingEps"))
    fields["bvps"] = number_or_none(info.get("bookValue"))
    fields["roe"] = number_or_none(info.get("returnOnEquity"))
    # Yahoo EBITDA/freeCashflow/totalRevenue are trailing/current values,
    # not analyst forward estimates; legacy aliases kept for compatibility.
    fields["trailing_ebitda"] = number_or_none(info.get("ebitda"))
    fields["trailing_fcf"] = number_or_none(info.get("freeCashflow"))
    fields["trailing_revenue"] = number_or_none(info.get("totalRevenue"))
    fields["forward_ebitda"] = fields["trailing_ebitda"]
    fields["forward_fcf"] = fields["trailing_fcf"]
    fields["revenue"] = fields["trailing_revenue"]
    ebit_raw = info.get("ebit")
    if ebit_raw is None:
        ebit_raw = info.get("operatingIncome")
        if ebit_raw is not None:
            notes.append("EBIT 採 operatingIncome 作為近似值。")
    fields["trailing_ebit"] = number_or_none(ebit_raw)
    fields["ebit"] = fields["trailing_ebit"]
    dividend_raw = info.get("dividendRate")
    if dividend_raw is None:
        dividend_raw = info.get("trailingAnnualDividendRate")
    fields["dividend_rate"] = number_or_none(dividend_raw)
    shares = info.get("impliedSharesOutstanding") or info.get("sharesOutstanding")
    fields["diluted_shares"] = number_or_none(shares)
    if shares is not None and info.get("impliedSharesOutstanding") is None:
        notes.append("股數採 sharesOutstanding 作為估值分母近似值，非明確稀釋後股數。")
    cash_raw, debt_raw = info.get("totalCash"), info.get("totalDebt")
    cash, debt = number_or_none(cash_raw), number_or_none(debt_raw)
    fields["net_debt"] = debt - cash if (cash is not None and debt is not None) else None
    if cash is not None and debt_raw is None:
        notes.append("總負債資料缺失，未計算淨負債")
    elif debt is not None and cash_raw is None:
        notes.append("現金資料缺失，未計算淨負債")
    revenue = fields["trailing_revenue"]
    fields["fcf_margin_ttm"] = (fields["trailing_fcf"] / revenue
                                if fields["trailing_fcf"] is not None
                                and revenue and revenue > 0 else None)
    fields["fcf_margin"] = fields["fcf_margin_ttm"]
    ebitda = fields["trailing_ebitda"]
    fields["net_debt_to_ebitda"] = (fields["net_debt"] / ebitda
                                    if ebitda and fields["net_debt"] is not None else None)
    fields["beta"] = number_or_none(info.get("beta"))
    # Analyst target is display-only reference; never enters aggregation
    # (targets anchor to current price and are systematically optimistic).
    fields["analyst_target"] = number_or_none(info.get("targetMedianPrice"))
    fields["analyst_count"] = number_or_none(info.get("numberOfAnalystOpinions"))
    fields["universe_verified"] = is_verified(ticker, info, market)
    fields["verification_detail"] = (
        "Yahoo Finance 回傳代號及股票類型相符" if fields["universe_verified"]
        else "未能確認回傳代號／股票類型；不代表股票代號必然錯誤")
    fields["_notes"] = "；".join(notes)
    return fields


def _median_or_none(values):
    vals = sorted(v for v in values if v is not None and v > 0)
    if len(vals) < 2:
        return None
    n = len(vals)
    return round(vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2, 2)


def fetch_hist_multiples(ticker, monthly_closes):
    """Own-history median PE/PB: for each fiscal year, price near fiscal
    year-end / EPS (net income / shares) and / BVPS (equity / shares).
    Two statement calls; cached 90 days staggered, so steady state is
    ~2 tickers/day. Monthly closes come from one batch download."""
    instrument = yf.Ticker(ticker)
    income = with_retry(f"income {ticker}", lambda: instrument.income_stmt,
                        "financials_calls", attempts=2)
    balance = with_retry(f"balance {ticker}", lambda: instrument.balance_sheet,
                         "financials_calls", attempts=2)
    def row_values(frame, names):
        for name in names:
            if frame is not None and name in frame.index:
                return {str(col)[:10]: number_or_none(frame.loc[name, col])
                        for col in frame.columns}
        return {}
    net_income = row_values(income, ("Net Income Common Stockholders",
                                     "Net Income"))
    equity = row_values(balance, ("Common Stock Equity",
                                  "Stockholders Equity"))
    shares = row_values(balance, ("Ordinary Shares Number", "Share Issued"))
    pes, pbs = [], []
    for fy_end, ni in net_income.items():
        sh = shares.get(fy_end)
        price = monthly_closes.get(fy_end[:7])  # fiscal year-end month close
        if not price or not sh or sh <= 0:
            continue
        if ni and ni > 0:
            pe = price / (ni / sh)
            if 3 <= pe <= 80:
                pes.append(pe)
        eq = equity.get(fy_end)
        if eq and eq > 0:
            pb = price / (eq / sh)
            if 0.3 <= pb <= 40:
                pbs.append(pb)
    return {"hist_pe_median": _median_or_none(pes),
            "hist_pb_median": _median_or_none(pbs),
            "hist_years": max(len(pes), len(pbs))}


def monthly_closes_for(tickers):
    """Batch 5y monthly closes for tickers whose hist cache is due."""
    result = {t: {} for t in tickers}
    for start in range(0, len(tickers), DOWNLOAD_CHUNK):
        chunk = tickers[start:start + DOWNLOAD_CHUNK]
        try:
            frame = with_retry(
                f"monthly[{start}]",
                lambda chunk=chunk: yf.download(
                    chunk, period="5y", interval="1mo", auto_adjust=True,
                    group_by="ticker", threads=False, progress=False),
                "download_calls")
        except Exception as exc:
            print(f"monthly download failed chunk {start}: {str(exc)[:100]}")
            continue
        if frame is None or getattr(frame, "empty", True):
            continue
        for ticker in chunk:
            try:
                sub = frame[ticker] if len(chunk) > 1 else frame
                for stamp, row_ in sub.iterrows():
                    close = number_or_none(row_.get("Close"))
                    if close:
                        result[ticker][str(stamp)[:7]] = close
            except Exception:
                pass
    return result


def attach_hist_multiples(markets):
    stocks = [row for rows in markets.values() for row in rows]
    attach_hist_multiples_to(stocks)


def attach_hist_multiples_to(stocks):
    """Fill hist_pe/pb_median from 90-day staggered cache (persisted in
    latest.json fundamentals_cache under '<ticker>#hist'); fetch only due
    tickers. First deploy seeds the set once, then ~len/90 per day."""
    due = []
    for stock in stocks:
        entry = CACHE.get(stock["ticker"] + "#hist")
        if entry and entry.get("next_refresh", "") > TODAY.isoformat():
            stock.update(entry["fields"])
            STATS["cache_hits"] += 1
        else:
            due.append(stock)
    if not due:
        return
    closes = monthly_closes_for([s["ticker"] for s in due])
    for stock in due:
        ticker = stock["ticker"]
        try:
            fields = fetch_hist_multiples(ticker, closes.get(ticker) or {})
            cache_store(ticker + "#hist", "hist", fields, HIST_TTL_DAYS,
                        initial=CACHE.get(ticker + "#hist") is None)
            stock.update(fields)
        except Exception as exc:
            entry = CACHE.get(ticker + "#hist")
            if entry:
                stock.update(entry["fields"])
                stock["stale"] = True
            else:
                stock.update({"hist_pe_median": None, "hist_pb_median": None,
                              "hist_years": 0})
            print(f"hist multiples failed {ticker}: {str(exc)[:100]}")


def fetch_one(row, market, bars=None, defer_valuation=False,
              fund_ttl=FUNDAMENTALS_TTL_DAYS, calendar=True):
    ticker = row["ticker"]
    curated_name = row.get("display_name") or row.get("name") or ticker
    stock = {
        **row,
        "name": curated_name,
        "price": None,
        "currency": "TWD" if market == "TW" else "USD",
        "price_as_of": None,
        "data_as_of": None,
        "fundamentals_as_of": None,
        "stale": False,
        "market_cap": None,
        "sector": None,
        "industry": None,
        "forward_eps": None,
        "trailing_eps": None,
        "forward_ebitda": None,
        "forward_fcf": None,
        "revenue": None,
        "trailing_ebitda": None,
        "trailing_fcf": None,
        "trailing_revenue": None,
        "trailing_ebit": None,
        "fcf_margin_ttm": None,
        "ebit": None,
        "dividend_rate": None,
        "bvps": None,
        "net_debt": None,
        "diluted_shares": None,
        "roe": None,
        "fcf_margin": None,
        "net_debt_to_ebitda": None,
        "beta": None,
        "analyst_target": None,
        "analyst_count": None,
        "hist_pe_median": None,
        "hist_pb_median": None,
        "hist_years": 0,
        "fair_value": None,
        "bear_value": None,
        "bull_value": None,
        "upside_pct": None,
        "quality_score": None,
        "confidence": 0,
        "methods_used": 0,
        "valuation_status": "資料不足，尚未完成計算",
        "valuation_anomalies": [],
        "outlier_adjusted": False,
        "universe_verified": False,
        "verification_detail": "尚未取得可核對的 Yahoo Finance 股票識別資料",
        "source": "Yahoo Finance via yfinance",
        "notes": "",
        "tech": None,
        "calendar": None,
    }
    try:
        # Price/tech every run from the batch download.
        if not apply_bars(stock, bars or []):
            stock["notes"] = "行情取得失敗（批次下載無資料）"

        # Fundamentals: cache unless due; on fetch failure keep old cache.
        entry = CACHE.get(ticker)
        fields = None
        fetched_info = None
        if entry and not cache_due(ticker) and "analyst_target" in entry["fields"]:
            fields = copy.deepcopy(entry["fields"])
            stock["fundamentals_as_of"] = entry.get("fetched_at")
            STATS["cache_hits"] += 1
        else:
            try:
                info = fetch_info(ticker)
                fetched_info = info
                fields = extract_stock_fields(info, ticker, market, curated_name)
                cache_store(ticker, "stock", fields, fund_ttl,
                            initial=entry is None)
                stock["fundamentals_as_of"] = TODAY.isoformat()
            except Exception as exc:
                if entry:
                    fields = copy.deepcopy(entry["fields"])
                    stock["fundamentals_as_of"] = entry.get("fetched_at")
                    stock["stale"] = True
                    stock["notes"] = (stock["notes"] + "；" if stock["notes"] else "") + \
                        f"基本資料更新失敗，沿用 {stock['fundamentals_as_of']} 快取：{str(exc)[:80]}"
                else:
                    stock["notes"] = (stock["notes"] + "；" if stock["notes"] else "") + \
                        f"基本資料取得失敗：{str(exc)[:120]}"
        if fields:
            fund_notes = fields.pop("_notes", "")
            stock.update({k: fields.get(k) for k in STOCK_FUND_FIELDS})
            if fund_notes:
                stock["notes"] = (stock["notes"] + "；" if stock["notes"] else "") + fund_notes
            # Market cap moves with price even when fundamentals are cached.
            if stock["price"] and stock.get("diluted_shares"):
                stock["market_cap"] = stock["price"] * stock["diluted_shares"]

        if calendar:
            attach_calendar(stock, fetched_info)
        apply_stale_fallback(stock)
        if not defer_valuation:
            apply_valuation(stock)
        stock["notes"] = (stock["notes"] + "；" if stock["notes"] else "") + (
            "EBITDA／自由現金流／營收／EBIT 採 Yahoo Finance trailing/current 欄位，非分析師 Forward 預估；DCF 僅將其作為最近可得基期，結果須視為粗略情境估值；股利採年化或近年股利欄位。"
            f"基本面資料日期 {stock['fundamentals_as_of'] or '未提供'}（{fund_ttl} 天快取輪替更新）。")
        stock["data_period"] = {
            "trailing_ebitda": "Yahoo Finance info.ebitda (trailing/current; not guaranteed forward)",
            "trailing_fcf": "Yahoo Finance info.freeCashflow (trailing/current; not guaranteed forward)",
            "trailing_revenue": "Yahoo Finance info.totalRevenue (trailing/current)",
            "trailing_ebit": "Yahoo Finance info.ebit or operatingIncome proxy",
            "forward_eps": "Yahoo Finance info.forwardEps",
        }
    except Exception as exc:
        stock["valuation_status"] = "資料取得失敗，暫不提供合理價"
        stock["notes"] = (stock["notes"] + "；" if stock["notes"] else "") + "資料取得失敗：" + str(exc)[:180]
        stock["valuation_anomalies"] = ["資料取得程序發生例外"]
        apply_stale_fallback(stock)
    return clean_value(stock)


def compact_holdings(holdings):
    """Split a full holdings list into display + valuation storage.

    Returns dict with top-20 named holdings, compact [ticker, weight]
    pairs for every TW/US-mappable constituent (radar names plus
    hidden-pool candidates), the full constituent count and summed
    weight. Valuation therefore uses all mapped constituents (0050
    all 50, SPYM/VTI every mapped name), while latest.json stays
    small (pairs only, no names beyond the top 20)."""
    ordered = sorted(holdings, key=lambda h: -h["weight_pct"])
    pairs, seen = [], set()
    for h in ordered:
        symbol = normalize_constituent(h["ticker"])
        if symbol and symbol not in seen:
            seen.add(symbol)
            pairs.append([symbol, h["weight_pct"]])
    return {
        "top_holdings": ordered[:ETF_DISPLAY_HOLDINGS],
        "constituent_weights": pairs,
        "holdings_count": len(ordered),
        "holdings_total_weight_pct": round(
            sum(h["weight_pct"] for h in ordered), 2),
        "holdings_pool_version": HOLDINGS_POOL_VERSION,
    }


def fetch_009815_holdings():
    """009815 (UOB AM Taiwan): Yahoo has no funds_data. Fetch full
    holdings from etfinfo.tw (issuer-disclosed snapshot, top-10 cross-
    checked vs pocket.tw). Returns (holdings, as_of) or raises."""
    url = "https://www.etfinfo.tw/etf/009815/holdings"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        html = resp.read().decode("utf-8", "ignore")
    as_of = None
    m = re.search(r"快照\s*(20\d\d-\d\d-\d\d)", html)
    if m:
        as_of = m.group(1)
    holdings, seen = [], set()
    for row in re.findall(r'<tr class="holding-row".*?</tr>', html, re.S):
        code = re.search(r'<!--\[?-->([A-Z]{1,5})<!--', row)
        weight = re.search(r'(\d{1,2}\.\d{2})%', row)
        if not code or not weight or code.group(1) in seen:
            continue  # skips futures/cash/margin rows
        seen.add(code.group(1))
        holdings.append({"ticker": code.group(1), "name": code.group(1),
                         "weight_pct": float(weight.group(1))})
    total = sum(h["weight_pct"] for h in holdings)
    tickers = {h["ticker"] for h in holdings}
    if len(holdings) < 20 or not (85 <= total <= 102) or \
            not {"AAPL", "MSFT", "NVDA"} <= tickers:
        raise ValueError(f"009815 holdings parse invalid: n={len(holdings)} total={total:.1f}")
    holdings.sort(key=lambda h: -h["weight_pct"])
    return holdings, as_of or TODAY.isoformat()


MONEYDJ_EQUITY_EXCLUDE = {"00712.TW"}  # REIT ETF: Wu said leave alone


def fetch_moneydj_holdings(ticker, market):
    """Full constituent holdings from MoneyDJ (basic0007b = 全部持股).
    TW ETFs: etfid=<code>.tw; US ETFs: etfid=<code>. Constituent codes
    arrive as 2330.TW / AAPL.US / 005930.KS; map .US to bare US ticker,
    keep .TW/.TWO, leave other markets unmatched. The page lists all
    holdings, so parse every row (safety cap MONEYDJ_MAX_HOLDINGS);
    storage compaction happens in compact_holdings(). Returns
    (all holdings, as_of) or raises."""
    code = ticker.split(".")[0]
    etfid = f"{code}.tw" if market == "TW" else code
    url = ("https://www.moneydj.com/etf/x/basic/basic0007b.xdjhtm"
           f"?etfid={etfid}")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    STATS["moneydj_calls"] += 1
    with urllib.request.urlopen(req, timeout=25) as resp:
        html = resp.read().decode("utf-8", "ignore")
    if "查無此ETF" in html:
        raise ValueError(f"MoneyDJ 查無此ETF {etfid}")
    dates = re.findall(r"資料日期：(20\d\d)/(\d\d)/(\d\d)", html)
    as_of = "-".join(dates[-1]) if dates else TODAY.isoformat()
    holdings, seen = [], set()
    for raw, name, weight in re.findall(
            r"etfid=([A-Za-z0-9.\-]+)&back=[^']*'>([^<]+)</a></td>"
            r'<td class="col06">([\d.]+)</td>', html):
        w = float(weight)
        if w <= 0:
            continue
        if raw.upper().endswith(".US"):
            symbol = raw[:-3].upper()
        else:
            symbol = raw.upper()
        if symbol in seen:
            continue
        seen.add(symbol)
        clean_name = re.sub(r"\([^)]*\)$", "", name).strip() or symbol
        holdings.append({"ticker": symbol, "name": clean_name,
                         "weight_pct": w})
    total = sum(h["weight_pct"] for h in holdings)
    if len(holdings) < 5 or not (40 <= total <= 105):
        raise ValueError(
            f"MoneyDJ holdings parse invalid {ticker}: "
            f"n={len(holdings)} total={total:.1f}")
    holdings.sort(key=lambda h: -h["weight_pct"])
    return holdings[:MONEYDJ_MAX_HOLDINGS], as_of


def fetch_etf(row, bars=None):
    """ETF row: NAV premium/discount, yield, expense ratio, AUM, tech,
    plus top holdings for constituent-weighted valuation. No stock
    DCF/PE fair value is fabricated for an ETF."""
    ticker, market = row["ticker"], row["market"]
    etf = {
        **row,
        "name": row["display_name"],
        "price": None,
        "currency": "TWD" if market == "TW" else "USD",
        "price_as_of": None,
        "data_as_of": None,
        "fundamentals_as_of": None,
        "stale": False,
        "sector": f"ETF｜{row['asset_class']}",
        "industry": row["asset_class"],
        "company_type": "ETF",
        "nav": None,
        "premium_pct": None,
        "dividend_yield_pct": None,
        "expense_ratio_pct": None,
        "aum": None,
        "category": None,
        "top_holdings": [],
        "constituent_weights": [],
        "holdings_count": None,
        "holdings_total_weight_pct": None,
        "holdings_source": None,
        "holdings_as_of": None,
        "constituent_coverage_pct": None,
        "constituent_upside_pct": None,
        "fair_value": None,
        "bear_value": None,
        "bull_value": None,
        "upside_pct": None,
        "quality_score": None,
        "confidence": 0,
        "methods_used": 0,
        "valuation_status": "ETF：以 NAV 折溢價與成分股加權評估",
        "valuation_anomalies": [],
        "outlier_adjusted": False,
        "universe_verified": False,
        "verification_detail": "尚未取得可核對的 Yahoo Finance ETF 識別資料",
        "source": "Yahoo Finance via yfinance",
        "notes": "",
        "tech": None,
        "calendar": None,
    }
    try:
        if not apply_bars(etf, bars or []):
            etf["notes"] = "行情取得失敗（批次下載無資料）"

        # NAV/yield/AUM daily (36 tickers); failure keeps previous values.
        try:
            info = fetch_info(ticker)
        except Exception as exc:
            info = {}
            previous = PREVIOUS.get(ticker) or {}
            for key in ("nav", "dividend_yield_pct", "aum", "category",
                        "universe_verified", "verification_detail"):
                if previous.get(key) is not None:
                    etf[key] = previous[key]
            if previous.get("nav") is not None:
                etf["stale"] = True
                etf["notes"] = (etf["notes"] + "；" if etf["notes"] else "") + \
                    f"NAV 等資料更新失敗，沿用上次值：{str(exc)[:80]}"
        if info:
            etf["nav"] = number_or_none(info.get("navPrice"))
            yield_raw = number_or_none(info.get("yield"))
            if yield_raw is not None:
                etf["dividend_yield_pct"] = round(yield_raw * 100, 2)
            etf["aum"] = number_or_none(info.get("totalAssets"))
            etf["category"] = info.get("category")
            etf["currency"] = info.get("currency") or etf["currency"]
            verified = (str(info.get("symbol") or "").upper() == ticker.upper()
                        and str(info.get("quoteType") or "").upper() == "ETF")
            etf["universe_verified"] = bool(verified)
            etf["verification_detail"] = (
                "Yahoo Finance 回傳代號及 ETF 類型相符" if verified
                else "未能確認回傳代號／ETF 類型；不代表代號必然錯誤")

        # Expense ratio + top holdings: 7-day staggered cache.
        entry = CACHE.get(ticker)
        funds_fields = None
        # Equity-ETF caches predating the MoneyDJ source hold Yahoo
        # top-10 (or 009815 fallback) weights, and caches predating
        # full-holdings parsing hold only the top 50: refetch once.
        equity_etf = (row["asset_class"] not in ("債券", "商品（黃金）")
                      and ticker not in MONEYDJ_EQUITY_EXCLUDE)
        if equity_etf and entry and (
                not str(entry.get("fields", {}).get("holdings_source")
                        or "").startswith("MoneyDJ")
                or "constituent_weights" not in entry.get("fields", {})
                or "holdings_count" not in entry.get("fields", {})
                or entry.get("fields", {}).get("holdings_pool_version")
                != HOLDINGS_POOL_VERSION):
            entry = None
        if entry and entry.get("kind") == "etf_funds" and not cache_due(ticker):
            funds_fields = copy.deepcopy(entry["fields"])
            etf["fundamentals_as_of"] = entry.get("fetched_at")
            STATS["cache_hits"] += 1
        else:
            try:
                def _funds():
                    instrument = yf.Ticker(ticker)
                    funds = instrument.funds_data
                    result = {"expense_ratio_pct": None, "top_holdings": [],
                              "constituent_weights": [], "holdings_count": None,
                              "holdings_total_weight_pct": None,
                              "holdings_fallback": False,
                              "holdings_source": None, "holdings_as_of": None,
                              "holdings_pool_version": HOLDINGS_POOL_VERSION}
                    if equity_etf:
                        try:
                            holdings, as_of = fetch_moneydj_holdings(
                                ticker, market)
                            result.update(compact_holdings(holdings))
                            result["holdings_source"] = "MoneyDJ 持股明細"
                            result["holdings_as_of"] = as_of
                        except Exception:
                            if ticker == "009815.TWO":
                                holdings, as_of = fetch_009815_holdings()
                                result.update(compact_holdings(holdings))
                                result["holdings_source"] = \
                                    "etfinfo.tw（投信揭露，MoneyDJ 失敗備援）"
                                result["holdings_as_of"] = as_of
                                return result
                            # else fall through to Yahoo top-10 below
                    try:
                        ops = funds.fund_operations
                    except Exception:
                        ops = None
                    if ops is not None and "Annual Report Expense Ratio" in ops.index:
                        ratio = number_or_none(
                            ops.loc["Annual Report Expense Ratio"].iloc[0])
                        if ratio is not None:
                            result["expense_ratio_pct"] = round(ratio * 100, 3)
                    try:
                        holdings = funds.top_holdings
                    except Exception:
                        holdings = None
                    if not result["top_holdings"] and holdings is not None \
                            and not holdings.empty:
                        result["holdings_source"] = \
                            "Yahoo Finance 前十大（MoneyDJ 失敗備援）"
                        result["holdings_as_of"] = TODAY.isoformat()
                        for symbol, hrow in holdings.iterrows():
                            weight = number_or_none(hrow.get("Holding Percent"))
                            if weight:
                                result["top_holdings"].append({
                                    "ticker": str(symbol),
                                    "name": str(hrow.get("Name") or symbol),
                                    "weight_pct": round(weight * 100, 2),
                                })
                        if result["top_holdings"]:
                            result.update(compact_holdings(
                                result["top_holdings"]))
                    return result
                funds_fields = with_retry(f"funds {ticker}", _funds, "funds_calls",
                                          attempts=2)
                if funds_fields["top_holdings"] or funds_fields["expense_ratio_pct"] is not None:
                    cache_store(ticker, "etf_funds", funds_fields,
                                ETF_FUNDS_TTL_DAYS, initial=entry is None)
                    etf["fundamentals_as_of"] = TODAY.isoformat()
                elif not entry:
                    # Cache the empty result briefly so bond/commodity ETFs
                    # Yahoo has no funds_data for are not refetched every run.
                    cache_store(ticker, "etf_funds", funds_fields, 2)
                    etf["fundamentals_as_of"] = TODAY.isoformat()
                elif entry:
                    funds_fields = copy.deepcopy(entry["fields"])
                    etf["fundamentals_as_of"] = entry.get("fetched_at")
            except Exception:
                if entry:
                    funds_fields = copy.deepcopy(entry["fields"])
                    etf["fundamentals_as_of"] = entry.get("fetched_at")
                    etf["stale"] = True
        if funds_fields:
            etf["expense_ratio_pct"] = funds_fields.get("expense_ratio_pct")
            etf["top_holdings"] = funds_fields.get("top_holdings") or []
            etf["constituent_weights"] = \
                funds_fields.get("constituent_weights") or []
            etf["holdings_count"] = funds_fields.get("holdings_count")
            etf["holdings_total_weight_pct"] = \
                funds_fields.get("holdings_total_weight_pct")
            if funds_fields.get("holdings_fallback"):
                etf["holdings_fallback"] = True
            etf["holdings_source"] = funds_fields.get("holdings_source")
            etf["holdings_as_of"] = funds_fields.get("holdings_as_of")
        if not etf["top_holdings"] and ticker in ETF_FALLBACK_HOLDINGS:
            etf.update(compact_holdings([
                {"ticker": sym, "name": sym, "weight_pct": w}
                for sym, w in ETF_FALLBACK_HOLDINGS[ticker]
            ]))
            etf["holdings_fallback"] = True
            etf["holdings_source"] = "內建快照（etfinfo.tw）"
            etf["holdings_as_of"] = ETF_FALLBACK_AS_OF.get(ticker)
            etf["notes"] = (etf["notes"] + "；" if etf["notes"] else "") + (
                f"成分股自動抓取失敗，採 {etf['holdings_as_of']} 快照備援")

        attach_calendar(etf, info or None)
        apply_stale_fallback(etf)
        if etf["price"] and etf["nav"]:
            etf["premium_pct"] = round((etf["price"] / etf["nav"] - 1) * 100, 2)
        etf["notes"] = (etf["notes"] + "；" if etf["notes"] else "") + (
            "ETF 不適用個股 DCF/PE 合理價；NAV 為 Yahoo Finance navPrice，"
            "可能落後市價一日，大漲跌日折溢價會失真，請以發行商公告淨值為準。"
            f"費用率／成分股資料日期 {etf['fundamentals_as_of'] or '未提供'}（{ETF_FUNDS_TTL_DAYS} 天快取輪替更新）。")
    except Exception as exc:
        etf["valuation_status"] = "ETF 資料取得失敗"
        etf["notes"] = (etf["notes"] + "；" if etf["notes"] else "") + "資料取得失敗：" + str(exc)[:180]
        etf["valuation_anomalies"] = ["資料取得程序發生例外"]
        apply_stale_fallback(etf)
        if etf["price"] and etf["nav"]:
            etf["premium_pct"] = round((etf["price"] / etf["nav"] - 1) * 100, 2)
    return clean_value(etf)



def select_hidden_pool(etfs):
    """Hidden constituent candidates: each equity ETF's top
    HIDDEN_PER_ETF non-radar constituents, ranked by aggregate weight
    across ETFs, capped at HIDDEN_POOL_CAP. Returns ordered tickers."""
    aggregate = {}
    for etf in etfs:
        if etf["asset_class"] in ("債券", "商品（黃金）"):
            continue
        hidden = [(str(sym).upper(), w)
                  for sym, w in etf.get("constituent_weights") or []
                  if str(sym).upper() not in RADAR_TICKERS]
        for symbol, weight in hidden[:HIDDEN_PER_ETF]:
            aggregate[symbol] = aggregate.get(symbol, 0.0) + weight
    ranked = sorted(aggregate, key=lambda s: -aggregate[s])
    return ranked[:HIDDEN_POOL_CAP]


def download_prices(tickers):
    """Latest close only, chunked batch download (5d window). No
    per-ticker fallback: a missing hidden name reuses its cached
    pool result instead of hammering Yahoo."""
    prices = {}
    for start in range(0, len(tickers), DOWNLOAD_CHUNK):
        chunk = tickers[start:start + DOWNLOAD_CHUNK]
        try:
            frame = with_retry(
                f"pool-download[{start}]",
                lambda chunk=chunk: yf.download(
                    chunk, period="5d", auto_adjust=True, group_by="ticker",
                    threads=False, progress=False),
                "download_calls")
        except Exception as exc:
            print(f"pool batch download failed chunk {start}: {str(exc)[:100]}")
            continue
        if frame is None or getattr(frame, "empty", True):
            continue
        for ticker in chunk:
            try:
                sub = frame[ticker] if len(chunk) > 1 else frame
                bars = bars_from_frame(sub)
                if bars:
                    prices[ticker] = (bars[-1]["close"], str(bars[-1]["date"]))
            except Exception:
                pass
    return prices


def value_hidden_pool(etfs, peers):
    """Value hidden constituents internally (same engine, eligibility
    matrix, median aggregation and suppression as radar stocks; peer
    multiples from the radar universe). Results are NOT added to
    markets/UI/history -- only upside feeds ETF weighted valuation.
    Fundamentals use the shared cache (7-day TTL, staggered); prices
    refresh daily via batch download; own-history multiples use the
    same 90-day staggered cache as radar stocks (without them many
    hidden names fall below the 3-model minimum). MoneyDJ labels OTC
    constituents .TW, so a missing .TW price retries as .TWO.
    Returns (upside_by_ticker, summary)."""
    selected = select_hidden_pool(etfs)
    prices = download_prices(selected)
    # OTC fallback: .TW with no price may trade as .TWO on Yahoo.
    alt_of = {}
    missing_tw = [t for t in selected
                  if t.endswith(".TW") and t not in prices]
    if missing_tw:
        alt_prices = download_prices(
            [t[:-3] + ".TWO" for t in missing_tw])
        for ticker in missing_tw:
            alt = ticker[:-3] + ".TWO"
            if alt in alt_prices:
                alt_of[ticker] = alt
                prices[ticker] = alt_prices[alt]
    stocks = {}
    for ticker in selected:
        fetch_ticker = alt_of.get(ticker, ticker)
        market = "TW" if fetch_ticker.endswith((".TW", ".TWO")) else "US"
        row = {"ticker": fetch_ticker, "market": market,
               "display_name": fetch_ticker}
        stocks[ticker] = fetch_one(row, market, bars=None,
                                   defer_valuation=True,
                                   fund_ttl=HIDDEN_FUND_TTL_DAYS,
                                   calendar=False)  # hidden pool: no calendar
    attach_hist_multiples_to(list(stocks.values()))
    upside_by_ticker = {}
    valued = 0
    for ticker in selected:
        stock = stocks[ticker]
        price, price_as_of = prices.get(ticker, (None, None))
        if price:
            stock["price"] = price
            stock["price_as_of"] = price_as_of
            stock["data_as_of"] = price_as_of
            if stock.get("diluted_shares"):
                stock["market_cap"] = price * stock["diluted_shares"]
            apply_valuation(stock, peer_for(stock, peers))
        upside = stock.get("upside_pct")
        if upside is not None and price:
            def _scen(key):
                v = stock.get(key)
                return round((v / price - 1) * 100, 2) if v else None
            scen = {"upside_pct": round(upside, 2),
                    "bear_upside_pct": _scen("bear_value"),
                    "bull_upside_pct": _scen("bull_value")}
            CACHE[ticker + "#pool"] = {
                "kind": "pool", "fetched_at": TODAY.isoformat(),
                "next_refresh": (TODAY + timedelta(days=1)).isoformat(),
                "fields": {"price": price, "price_as_of": price_as_of,
                           "fair_value": stock.get("fair_value"),
                           **scen}}
            upside_by_ticker[ticker] = scen
            valued += 1
        else:
            # Reuse last pool result for up to 7 days (rate-limit /
            # transient failure must not drop ETF coverage overnight).
            entry = CACHE.get(ticker + "#pool") or {}
            fields = entry.get("fields") or {}
            try:
                age = (TODAY - date.fromisoformat(
                    entry.get("fetched_at") or "")).days
            except ValueError:
                age = 999
            if fields.get("upside_pct") is not None and age <= 7:
                upside_by_ticker[ticker] = {
                    k: fields.get(k) for k in
                    ("upside_pct", "bear_upside_pct", "bull_upside_pct")}
                valued += 1
                print(f"pool {ticker}: reuse cached upside (age {age}d)")
            else:
                print(f"pool {ticker}: no valuation "
                      f"(price={price}, status={stock.get('valuation_status')})")
    summary = {"cap": HIDDEN_POOL_CAP, "per_etf_top": HIDDEN_PER_ETF,
               "selected": len(selected), "valued": valued,
               "tickers": selected,
               "cache_tickers": selected + sorted(alt_of.values())}
    print(f"hidden pool: selected {len(selected)}, valued {valued}")
    return upside_by_ticker, summary


def apply_etf_valuation(etfs, stock_markets, hidden_upside=None):
    """Constituent-weighted implied upside for equity ETFs: full
    constituent weights x fair-value upside of matched names (radar
    universe plus hidden pool). Bond/commodity ETFs get no fair
    value (NAV premium is the signal)."""
    upside_by_ticker = {}
    for rows in stock_markets.values():
        for stock in rows:
            if stock.get("upside_pct") is not None and stock.get("price"):
                def _scen(key, s=stock):
                    v = s.get(key)
                    return (v / s["price"] - 1) * 100 if v else None
                upside_by_ticker[stock["ticker"].upper()] = {
                    "upside_pct": stock["upside_pct"],
                    "bear_upside_pct": _scen("bear_value"),
                    "bull_upside_pct": _scen("bull_value")}
    radar_tickers = set(upside_by_ticker)
    for ticker, upside in (hidden_upside or {}).items():
        upside_by_ticker.setdefault(ticker.upper(), upside)
    for etf in etfs:
        if etf["asset_class"] in ("債券", "商品（黃金）"):
            etf["valuation_status"] = "ETF（債券／商品）：以 NAV 折溢價與殖利率評估，不給成分股估值"
            etf["confidence"] = 70 if etf.get("nav") else 40
            continue
        matched_weight = 0.0
        weighted = 0.0
        bear_weight = bear_weighted = 0.0
        bull_weight = bull_weighted = 0.0
        matched = 0
        matched_hidden = 0
        # constituent_weights holds every mapped constituent (compact
        # pairs); top_holdings is only the top-20 display list.
        pairs = etf.get("constituent_weights") or [
            [h["ticker"], h["weight_pct"]]
            for h in etf.get("top_holdings") or []]
        for symbol, weight in pairs:
            entry = upside_by_ticker.get(str(symbol).upper())
            if entry is None:
                continue
            if not isinstance(entry, dict):  # legacy float upside
                entry = {"upside_pct": entry}
            upside = entry.get("upside_pct")
            if upside is None:
                continue
            matched_weight += weight
            weighted += weight * upside
            # Scenario consistency: bear/bull use the exact same
            # constituent set (names with base+bear+bull all present),
            # renormalised over that shared weight only.
            if (entry.get("bear_upside_pct") is not None
                    and entry.get("bull_upside_pct") is not None):
                bear_weight += weight
                bear_weighted += weight * entry["bear_upside_pct"]
                bull_weight += weight
                bull_weighted += weight * entry["bull_upside_pct"]
            matched += 1
            if str(symbol).upper() not in radar_tickers:
                matched_hidden += 1
        etf["constituent_coverage_pct"] = round(matched_weight, 1) if matched else None
        if matched and matched_weight >= 20 and etf.get("price"):
            implied = weighted / matched_weight
            etf["constituent_upside_pct"] = round(implied, 2)
            etf["upside_pct"] = round(implied, 2)
            etf["fair_value"] = round(etf["price"] * (1 + implied / 100), 4)
            # Scenario range over the shared constituent set; enforce
            # bear <= base <= bull instead of swapping inverted values.
            etf["bear_value"] = (round(etf["price"] * (1 + bear_weighted / bear_weight / 100), 4)
                                 if bear_weight >= 20 else None)
            etf["bull_value"] = (round(etf["price"] * (1 + bull_weighted / bull_weight / 100), 4)
                                 if bull_weight >= 20 else None)
            if etf["bear_value"] is not None:
                etf["bear_value"] = min(etf["bear_value"], etf["fair_value"])
            if etf["bull_value"] is not None:
                etf["bull_value"] = max(etf["bull_value"], etf["fair_value"])
            etf["methods_used"] = 1
            etf["confidence"] = 75 if matched_weight >= 50 else 60 if matched_weight >= 35 else 45
            if etf.get("holdings_fallback"):
                # Fresh snapshot (<=30d) caps at 60, older at 45.
                cap = 45
                try:
                    age = (TODAY - date.fromisoformat(
                        etf.get("holdings_as_of") or "")).days
                    cap = 60 if age <= 30 else 45
                except ValueError:
                    pass
                etf["confidence"] = min(etf["confidence"], cap)
            etf["valuation_status"] = (
                f"ETF 成分股加權估值（{matched} 檔成分股有估值"
                f"（雷達內 {matched - matched_hidden}＋隱藏池 {matched_hidden}），"
                f"權重覆蓋 {matched_weight:.1f}%）")
        else:
            etf["valuation_status"] = "ETF：成分股覆蓋不足，以 NAV 折溢價評估"
            etf["confidence"] = 50 if etf.get("nav") else 35


def _median(values):
    vals = sorted(values)
    if not vals:
        return None
    n = len(vals)
    return vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2


def peer_medians(markets):
    """Industry (fallback sector) peer medians of market PE and EV/EBITDA.
    Extreme observations are excluded; groups need enough members."""
    groups = {}
    for rows in markets.values():
        for stock in rows:
            for key in (stock.get("industry"), stock.get("sector")):
                if key:
                    groups.setdefault(key, []).append(stock)
    result = {}
    for key, rows in groups.items():
        pes, evs = [], []
        for stock in rows:
            price, eps = stock.get("price"), stock.get("forward_eps")
            if price and eps and eps > 0:
                pe = price / eps
                if 4 <= pe <= 60:
                    pes.append(pe)
            mcap, ebitda, nd = (stock.get("market_cap"),
                                stock.get("trailing_ebitda"),
                                stock.get("net_debt"))
            if mcap and ebitda and ebitda > 0 and nd is not None:
                ev = (mcap + nd) / ebitda
                if 3 <= ev <= 40:
                    evs.append(ev)
        result[key] = {
            "pe_median": _median(pes) if len(pes) >= 4 else None,
            "ev_ebitda_median": _median(evs) if len(evs) >= 4 else None,
            "pe_count": len(pes), "ev_count": len(evs),
        }
    return result


def peer_for(stock, peers):
    industry = peers.get(stock.get("industry")) or {}
    sector = peers.get(stock.get("sector")) or {}
    return {
        "pe_median": industry.get("pe_median") or sector.get("pe_median"),
        "ev_ebitda_median": (industry.get("ev_ebitda_median")
                             or sector.get("ev_ebitda_median")),
    }


def apply_valuation(stock, peer=None):
    valuation = run_valuation(
        stock,
        assumptions_for(stock.get("industry") or stock.get("sector"),
                        sector=stock.get("sector"), peer=peer,
                        company_type=classify_company_type(stock),
                        beta=stock.get("beta"),
                        market=stock.get("market") or (
                            "TW" if stock["ticker"].endswith((".TW", ".TWO"))
                            else "US")))
    stock.update(valuation)
    if stock["fair_value"] is not None and stock["price"] not in (None, 0):
        stock["upside_pct"] = (stock["fair_value"] / stock["price"] - 1) * 100
    elif stock["fair_value"] is None:
        stock["upside_pct"] = None



def _split_accuracy(by_date, days, kind):
    """Median error / direction hit rate split by model or sector.
    Old history records without model_values/sector are skipped."""
    buckets = {}
    for past_date, past_records in by_date.items():
        later = by_date.get((date.fromisoformat(past_date)
                             + timedelta(days=days)).isoformat())
        if not later:
            continue
        for ticker, past in past_records.items():
            now = later.get(ticker)
            if not now or not now.get("price"):
                continue
            if kind == "model":
                items = (past.get("model_values") or {}).items()
            else:
                items = [(past.get("sector"), past.get("fair_value"))] \
                    if past.get("sector") and past.get("fair_value") else []
            for name, value in items:
                if not value:
                    continue
                bucket = buckets.setdefault(name, {"errors": [], "hits": 0, "total": 0})
                bucket["errors"].append(abs(value - now["price"]) / now["price"] * 100)
                if past.get("price"):
                    bucket["total"] += 1
                    if (value > past["price"]) == (now["price"] > past["price"]):
                        bucket["hits"] += 1
    return {
        name: {"samples": len(b["errors"]),
               "median_error_pct": round(sorted(b["errors"])[len(b["errors"]) // 2], 1),
               "direction_hit_rate_pct": round(b["hits"] / b["total"] * 100, 1)
               if b["total"] else None}
        for name, b in sorted(buckets.items()) if len(b["errors"]) >= 5
    }


def spearman_ic(pairs):
    """Spearman rank correlation between past upside and later return.
    Measures whether valuation ranking predicts relative performance."""
    pairs = [(x, y) for x, y in pairs
             if isinstance(x, (int, float)) and isinstance(y, (int, float))]
    if len(pairs) < 10:
        return None
    def ranks(values):
        order = sorted(range(len(values)), key=lambda i: values[i])
        out = [0.0] * len(values)
        i = 0
        while i < len(order):
            j = i
            while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
                j += 1
            avg = (i + j) / 2 + 1
            for k in range(i, j + 1):
                out[order[k]] = avg
            i = j + 1
        return out
    rx, ry = ranks([p[0] for p in pairs]), ranks([p[1] for p in pairs])
    n = len(pairs)
    mx, my = sum(rx) / n, sum(ry) / n
    cov = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    vx = sum((a - mx) ** 2 for a in rx)
    vy = sum((b - my) ** 2 for b in ry)
    if vx <= 0 or vy <= 0:
        return None
    return round(cov / math.sqrt(vx * vy), 3)


def update_history(markets):
    """Append today's fair values to data/history.json (one record per day)
    and score past fair values against later prices, so valuation accuracy
    is measured instead of assumed."""
    today = date.today().isoformat()
    history = []
    if HISTORY.exists():
        try:
            history = json.loads(HISTORY.read_text(encoding="utf-8"))
            if not isinstance(history, list):
                history = []
        except (OSError, json.JSONDecodeError):
            history = []
    records = [
        {"ticker": stock["ticker"], "market": market, "price": stock.get("price"),
         "fair_value": stock.get("fair_value"), "upside_pct": stock.get("upside_pct"),
         "confidence": stock.get("confidence"),
         "sector": stock.get("sector"),
         "company_type": stock.get("company_type"),
         "implied_growth_pct": stock.get("implied_growth_pct"),
         "model_values": {k: round(v, 4) for k, v in
                          (stock.get("model_values_base") or {}).items()
                          if isinstance(v, (int, float)) and v > 0}}
        for market, rows in markets.items() for stock in rows
    ]
    history = [h for h in history if h.get("date") != today]
    history.append({"date": today, "records": records})
    cutoff = (date.today() - timedelta(days=800)).isoformat()
    history = sorted((h for h in history if h.get("date", "") >= cutoff),
                     key=lambda h: h["date"])
    HISTORY.write_text(json.dumps(history, ensure_ascii=False), encoding="utf-8")

    by_date = {h["date"]: {r["ticker"]: r for r in h["records"]} for h in history}
    horizons = {}
    for days in (30, 90, 180, 365):
        errors, hits, total = [], 0, 0
        ic_pairs = []
        for past_date, past_records in by_date.items():
            later_date = (date.fromisoformat(past_date) + timedelta(days=days)).isoformat()
            later = by_date.get(later_date)
            if not later:
                continue
            for ticker, past in past_records.items():
                now = later.get(ticker)
                if not now or not past.get("fair_value") or not now.get("price"):
                    continue
                errors.append(abs(past["fair_value"] - now["price"]) / now["price"] * 100)
                if past.get("price") and past.get("upside_pct") is not None:
                    ic_pairs.append((past["upside_pct"],
                                     (now["price"] / past["price"] - 1) * 100))
                if past.get("price") and past.get("upside_pct") is not None:
                    total += 1
                    moved_up = now["price"] > past["price"]
                    if (past["upside_pct"] > 0) == moved_up:
                        hits += 1
        if errors:
            errors.sort()
            horizons[str(days)] = {
                "samples": len(errors),
                "median_error_pct": round(errors[len(errors) // 2], 1),
                "direction_hit_rate_pct": round(hits / total * 100, 1) if total else None,
                "spearman_ic": spearman_ic(ic_pairs),
                "by_model": _split_accuracy(by_date, days, "model"),
                "by_sector": _split_accuracy(by_date, days, "sector"),
            }
    return {"tracked_days": len(history),
            "first_date": history[0]["date"] if history else today,
            "horizons": horizons}



def materialize_pwa_icons():
    """Decode PWA icons to real PNG bytes before Pages deploy.

    The icons are stored in the repo as base64 text (the GitHub
    connector snapshot push only carries UTF-8 files), so the
    deployed icon-*.png were text, not PNGs, and Chrome refused
    PWA installation. The workflow runs this script before copying
    icons into site/, and only commits data/*.json, so rewriting
    the icons here fixes the deployed files on every run while the
    repo keeps the base64 form.
    """
    for name in ("icon-192.png", "icon-512.png"):
        path = Path(__file__).with_name(name)
        try:
            raw = path.read_bytes()
            if raw.startswith(b"\x89PNG\r\n\x1a\n"):
                continue
            decoded = base64.b64decode(raw.strip(), validate=True)
            if decoded.startswith(b"\x89PNG\r\n\x1a\n"):
                path.write_bytes(decoded)
                print(f"materialized {name}: {len(decoded)} bytes PNG")
        except Exception as exc:
            print(f"icon materialize skipped for {name}: {exc}")


def main():
    started = time.time()
    materialize_pwa_icons()
    load_previous()
    universe = get_universe()
    etf_universe = get_etf_universe()
    all_tickers = ([row["ticker"] for rows in universe.values() for row in rows]
                   + [row["ticker"] for row in etf_universe])
    bars_by_ticker = download_bars(all_tickers)
    markets = {"TW": [], "US": []}
    for market, rows in universe.items():
        for row in rows:
            stock = fetch_one(row, market, bars=bars_by_ticker.get(row["ticker"]),
                              defer_valuation=True)
            markets[market].append(stock)
    attach_hist_multiples(markets)
    peers = peer_medians(markets)
    for market, rows in markets.items():
        for stock in rows:
            if stock.get("valuation_status") != "資料取得失敗，暫不提供合理價":
                apply_valuation(stock, peer_for(stock, peers))
            print(f"{market} {stock['ticker']}: {stock['valuation_status']}")

    etfs = [fetch_etf(row, bars=bars_by_ticker.get(row["ticker"]))
            for row in etf_universe]
    hidden_upside, hidden_pool = value_hidden_pool(etfs, peers)
    apply_etf_valuation(etfs, markets, hidden_upside)
    for etf in etfs:
        print(f"ETF {etf['ticker']}: {etf['valuation_status']}")
    markets["ETF"] = etfs

    all_rows = [row for rows in markets.values() for row in rows]
    lagging_tickers, latest_price_as_of = mark_price_lagging(all_rows)
    # Taiwan chips confirmation layer (TW 50 + TW ETF 20 only; US rows
    # get no chips field). Institutional data joins the 17:40 refresh;
    # margin usually publishes ~21:00, so at 17:40 it honestly falls
    # back to the previous trading day and update_chips.py refreshes it
    # at 21:40. Target = latest TW price date so the Tue-Sat 05:40 US
    # refresh never washes out Taiwan chips. History persists inside
    # latest.json (workflow commits it) plus data/chips_history.json.
    chips_status = {"coverage": {"inst": 0, "margin": 0, "total": 70},
                    "attached": 0, "error": None}
    chips_history = chips_mod.empty_history()
    try:
        previous_payload = {}
        if OUTPUT.exists():
            try:
                previous_payload = json.loads(
                    OUTPUT.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                previous_payload = {}
        chips_history = chips_mod.merge_histories(
            chips_mod.load_history(),
            chips_mod.history_from_latest(previous_payload))
        chips_target = latest_price_as_of.get("TW") or TODAY.isoformat()
        chips_history, chips_status = chips_mod.update_and_attach(
            markets, chips_history, target_date=chips_target)
        chips_mod.save_history(chips_history)
    except Exception as exc:  # chips must never fail the whole refresh
        chips_status["error"] = f"{type(exc).__name__}: {exc}"
        try:
            chips_status["attached"] = chips_mod.attach_chips_to_markets(
                markets, chips_history,
                target_date=latest_price_as_of.get("TW"),
                error=chips_status["error"])
        except Exception:
            pass
    print("chips", chips_status)
    accuracy = update_history(markets)
    if lagging_tickers:
        print(f"price lagging {len(lagging_tickers)}: {lagging_tickers} "
              f"(latest {latest_price_as_of})")
    refresh_stats = {
        **STATS,
        "tickers": len(all_rows),
        "priced": sum(1 for r in all_rows if r.get("price") is not None),
        "with_tech": sum(1 for r in all_rows if r.get("tech")),
        "stale": sum(1 for r in all_rows if r.get("stale")),
        "price_lagging": len(lagging_tickers),
        "lagging_tickers": lagging_tickers,
        "latest_price_as_of": latest_price_as_of,
        "hidden_pool_selected": hidden_pool["selected"],
        "hidden_pool_valued": hidden_pool["valued"],
        "chips_attached": chips_status.get("attached", 0),
        "chips_coverage": chips_status.get("coverage"),
        "chips_inst_as_of": chips_status.get("inst_as_of"),
        "chips_margin_as_of": chips_status.get("margin_as_of"),
        "chips_stale": chips_status.get("stale"),
        "chips_error": chips_status.get("error"),
        "with_calendar": sum(1 for r in all_rows if r.get("calendar")),
        "calendar_events_14d": sum(
            1 for r in all_rows for k in
            ("ex_dividend_date", "earnings_date")
            if (r.get("calendar") or {}).get(k)
            and TODAY.isoformat() <= r["calendar"][k]
            <= (TODAY + timedelta(days=14)).isoformat()),
        "runtime_sec": round(time.time() - started, 1),
    }
    payload = {
        "schema_version": 12,
        "accuracy": accuracy,
        "refresh_stats": refresh_stats,
        # Persisted cache: workflow already commits/deploys latest.json.
        "fundamentals_cache": {t: CACHE[t] for t in
                               all_tickers + [t + "#hist" for t in all_tickers]
                               + [t + "#cal" for t in all_tickers]
                               + hidden_pool["cache_tickers"]
                               + [t + "#hist"
                                  for t in hidden_pool["cache_tickers"]]
                               + [t + "#pool" for t in hidden_pool["tickers"]]
                               if t in CACHE},
        # Hidden constituent pool: valued internally for ETF coverage
        # only; not part of markets/UI/history universe.
        "hidden_pool": hidden_pool,
        # Taiwan chips history (70 codes, ~100 trading days) persisted
        # here because the backup workflow commits latest.json; the
        # local data/chips_history.json mirrors it on the main site.
        "chips_history": chips_history,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "warning": (
            "股票池為候選觀察清單，非每日即時市值排名；行情可能延遲或缺漏。"
            "估值為模型推算；trailing_* 為近四季/目前回報值，非 Forward 預估。legacy forward_ebitda/forward_fcf 欄位僅為相容別名，請勿解讀為預估值；需自行核對，不構成投資建議。"
            "技術分析（tech）以近一年還原日 K 計算（MA/MACD/KD/支撐壓力），僅供參考。"
            "ETF（markets.ETF）股票型以成分股權重×成分股估值漲跌空間計算加權估值，債券／商品型僅看 NAV 折溢價（Yahoo navPrice 可能落後一日）。"
            f"不在台股50／美股100名單內的 ETF 成分股另以隱藏池內部估值（每檔 ETF 取前 {HIDDEN_PER_ETF} 大非名單成分、總上限 {HIDDEN_POOL_CAP} 檔，不在介面表列）提高覆蓋率。"
            "防限流：K線批次下載、基本面5天快取輪替（fundamentals_as_of）、ETF費用率/成分股7天快取、自身歷史倍數90天快取；抓取失敗沿用舊值並標記 stale 與 data_as_of。"
            "分析師目標價（analyst_target）僅供參考顯示，不進估值聚合；折現率以 Beta CAPM 計算並夾範圍（台股9-12%、美股8-11%）。"
            "除息／財報日曆（calendar）來自 Yahoo Finance info，7天快取輪替；台股ETF多未提供除息日，以發行商公告為準，空缺不推估。"
            "台股籌碼（chips，僅台股50＋台股ETF20）來自 TWSE/TPEx 官方三大法人與融資融券，法人17:40、融資21:40更新，資料日期分開標示；籌碼只作確認層，不改六因子買賣點分數，美股無每日法人資料不顯示。"
        ),
        "markets": markets,
    }
    temporary = OUTPUT.with_suffix(".json.tmp")
    # Compact separators: tech series for 150 tickers would otherwise
    # bloat latest.json for mobile/GitHub Pages.
    temporary.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False), encoding="utf-8")
    temporary.replace(OUTPUT)
    print("updated", {market: len(rows) for market, rows in markets.items()})
    print("refresh_stats", refresh_stats)


if __name__ == "__main__":
    main()
