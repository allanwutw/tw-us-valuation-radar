"""Fetch market data and produce data/latest.json for the static dashboard."""
import json
import math
from datetime import datetime, timezone, date, timedelta
from pathlib import Path

import yfinance as yf

from universe import get_universe, get_etf_universe, ETF_FALLBACK_HOLDINGS
from valuation_engine import run_valuation, assumptions_for, classify_company_type
from technicals import compute_technicals

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(exist_ok=True)
OUTPUT = DATA_DIR / "latest.json"
HISTORY = DATA_DIR / "history.json"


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


def fetch_one(row, market, defer_valuation=False):
    ticker = row["ticker"]
    curated_name = row.get("display_name") or row.get("name") or ticker
    stock = {
        **row,
        "name": curated_name,
        "price": None,
        "currency": "TWD" if market == "TW" else "USD",
        "price_as_of": None,
        "market_cap": None,
        "sector": None,
        "industry": None,
        "forward_eps": None,
        "trailing_eps": None,
        "forward_ebitda": None,  # legacy compatibility alias; not a forward estimate
        "forward_fcf": None,     # legacy compatibility alias; not a forward estimate
        "revenue": None,         # legacy compatibility alias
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
    }

    try:
        instrument = yf.Ticker(ticker)
        try:
            info = instrument.get_info() or {}
        except Exception as exc:
            info = {}
            stock["notes"] = f"基本資料取得失敗：{str(exc)[:120]}"

        try:
            # 1y adjusted bars drive both the latest price and technicals;
            # adjusted prices avoid ex-dividend/split jumps distorting MA/RSI.
            history = instrument.history(period="1y", auto_adjust=True)
            if history is not None and not history.empty:
                closes = history["Close"].dropna()
                if not closes.empty:
                    stock["price"] = number_or_none(closes.iloc[-1])
                    stock["price_as_of"] = str(closes.index[-1].date())
                bars = []
                for stamp, row_ in history.iterrows():
                    bar = {"date": stamp.date(),
                           "open": number_or_none(row_.get("Open")),
                           "high": number_or_none(row_.get("High")),
                           "low": number_or_none(row_.get("Low")),
                           "close": number_or_none(row_.get("Close")),
                           "volume": number_or_none(row_.get("Volume")) or 0}
                    if None not in (bar["open"], bar["high"], bar["low"], bar["close"]):
                        bars.append(bar)
                try:
                    stock["tech"] = compute_technicals(bars)
                except Exception as exc:
                    stock["notes"] = (stock["notes"] + "；" if stock["notes"] else "") + f"技術指標計算失敗：{str(exc)[:120]}"
        except Exception as exc:
            stock["notes"] = (stock["notes"] + "；" if stock["notes"] else "") + f"行情取得失敗：{str(exc)[:120]}"

        yahoo_name = info.get("longName") or info.get("shortName")
        stock["name"] = (yahoo_name or curated_name or ticker) if market == "US" else curated_name
        stock["sector"] = info.get("sector") or info.get("industry")
        stock["industry"] = info.get("industry")
        stock["market_cap"] = number_or_none(info.get("marketCap"))
        stock["currency"] = info.get("currency") or stock["currency"]
        stock["forward_eps"] = number_or_none(info.get("forwardEps"))
        stock["trailing_eps"] = number_or_none(info.get("trailingEps"))
        stock["bvps"] = number_or_none(info.get("bookValue"))
        stock["roe"] = number_or_none(info.get("returnOnEquity"))

        # Yahoo's generic EBITDA and freeCashflow fields are trailing/current
        # reported values, not necessarily analyst forward estimates. Keep the
        # legacy field names for compatibility, but disclose the data definition.
        stock["trailing_ebitda"] = number_or_none(info.get("ebitda"))
        stock["trailing_fcf"] = number_or_none(info.get("freeCashflow"))
        stock["trailing_revenue"] = number_or_none(info.get("totalRevenue"))
        # Backward-compatible aliases; the engine now prefers explicit TTM names.
        stock["forward_ebitda"] = stock["trailing_ebitda"]
        stock["forward_fcf"] = stock["trailing_fcf"]
        stock["revenue"] = stock["trailing_revenue"]
        # Yahoo Finance's EBIT may be absent; operatingIncome is used as a
        # clearly disclosed proxy when available.
        ebit_raw = info.get("ebit")
        if ebit_raw is None:
            ebit_raw = info.get("operatingIncome")
            if ebit_raw is not None:
                stock["notes"] = (stock["notes"] + "；" if stock["notes"] else "") + "EBIT 採 operatingIncome 作為近似值。"
        stock["trailing_ebit"] = number_or_none(ebit_raw)
        stock["ebit"] = stock["trailing_ebit"]
        dividend_raw = info.get("dividendRate")
        if dividend_raw is None:
            dividend_raw = info.get("trailingAnnualDividendRate")
        stock["dividend_rate"] = number_or_none(dividend_raw)
        shares = info.get("impliedSharesOutstanding") or info.get("sharesOutstanding")
        stock["diluted_shares"] = number_or_none(shares)

        cash_raw, debt_raw = info.get("totalCash"), info.get("totalDebt")
        cash, debt = number_or_none(cash_raw), number_or_none(debt_raw)
        # Do not silently turn a missing balance-sheet value into zero.
        if cash is not None and debt is not None:
            stock["net_debt"] = debt - cash
        elif cash is not None and debt_raw is None:
            stock["notes"] = (stock["notes"] + "；" if stock["notes"] else "") + "總負債資料缺失，未計算淨負債"
        elif debt is not None and cash_raw is None:
            stock["notes"] = (stock["notes"] + "；" if stock["notes"] else "") + "現金資料缺失，未計算淨負債"

        revenue = stock["trailing_revenue"]
        if stock["trailing_fcf"] is not None and revenue is not None and revenue > 0:
            stock["fcf_margin_ttm"] = stock["trailing_fcf"] / revenue
            stock["fcf_margin"] = stock["fcf_margin_ttm"]
        ebitda = stock["trailing_ebitda"]
        if ebitda is not None and ebitda != 0 and stock["net_debt"] is not None:
            stock["net_debt_to_ebitda"] = stock["net_debt"] / ebitda

        stock["universe_verified"] = is_verified(ticker, info, market)
        stock["verification_detail"] = (
            "Yahoo Finance 回傳代號及股票類型相符"
            if stock["universe_verified"] else
            "未能確認回傳代號／股票類型；不代表股票代號必然錯誤"
        )

        if not defer_valuation:
            apply_valuation(stock)

        stock["notes"] = (stock["notes"] + "；" if stock["notes"] else "") + (
            "EBITDA／自由現金流／營收／EBIT 採 Yahoo Finance trailing/current 欄位，非分析師 Forward 預估；DCF 僅將其作為最近可得基期，結果須視為粗略情境估值；股利採年化或近年股利欄位。"
        )
        if shares is not None and info.get("impliedSharesOutstanding") is None:
            stock["notes"] += "股數採 sharesOutstanding 作為估值分母近似值，非明確稀釋後股數。"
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

    return clean_value(stock)



def fetch_etf(row):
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
    }
    try:
        instrument = yf.Ticker(ticker)
        try:
            info = instrument.get_info() or {}
        except Exception as exc:
            info = {}
            etf["notes"] = f"基本資料取得失敗：{str(exc)[:120]}"
        try:
            history = instrument.history(period="1y", auto_adjust=True)
            if history is not None and not history.empty:
                closes = history["Close"].dropna()
                if not closes.empty:
                    etf["price"] = number_or_none(closes.iloc[-1])
                    etf["price_as_of"] = str(closes.index[-1].date())
                bars = []
                for stamp, row_ in history.iterrows():
                    bar = {"date": stamp.date(),
                           "open": number_or_none(row_.get("Open")),
                           "high": number_or_none(row_.get("High")),
                           "low": number_or_none(row_.get("Low")),
                           "close": number_or_none(row_.get("Close")),
                           "volume": number_or_none(row_.get("Volume")) or 0}
                    if None not in (bar["open"], bar["high"], bar["low"], bar["close"]):
                        bars.append(bar)
                try:
                    etf["tech"] = compute_technicals(bars)
                except Exception as exc:
                    etf["notes"] = (etf["notes"] + "；" if etf["notes"] else "") + f"技術指標計算失敗：{str(exc)[:120]}"
        except Exception as exc:
            etf["notes"] = (etf["notes"] + "；" if etf["notes"] else "") + f"行情取得失敗：{str(exc)[:120]}"

        etf["nav"] = number_or_none(info.get("navPrice"))
        if etf["price"] and etf["nav"]:
            etf["premium_pct"] = round((etf["price"] / etf["nav"] - 1) * 100, 2)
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

        # Expense ratio + top holdings via funds_data (best effort).
        try:
            funds = instrument.funds_data
            ops = funds.fund_operations
            if ops is not None and "Annual Report Expense Ratio" in ops.index:
                ratio = number_or_none(ops.loc["Annual Report Expense Ratio"].iloc[0])
                if ratio is not None:
                    etf["expense_ratio_pct"] = round(ratio * 100, 3)
            holdings = funds.top_holdings
            if holdings is not None and not holdings.empty:
                for symbol, hrow in holdings.iterrows():
                    weight = number_or_none(hrow.get("Holding Percent"))
                    if weight:
                        etf["top_holdings"].append({
                            "ticker": str(symbol),
                            "name": str(hrow.get("Name") or symbol),
                            "weight_pct": round(weight * 100, 2),
                        })
        except Exception:
            pass  # NAV/yield/tech still usable without funds_data
        if not etf["top_holdings"] and ticker in ETF_FALLBACK_HOLDINGS:
            etf["top_holdings"] = [
                {"ticker": sym, "name": sym, "weight_pct": w}
                for sym, w in ETF_FALLBACK_HOLDINGS[ticker]
            ]
            etf["holdings_fallback"] = True
            etf["notes"] = (etf["notes"] + "；" if etf["notes"] else "") + (
                "Yahoo 無此 ETF 成分股資料，權重採舊站設定備援，可能過時")

        etf["notes"] = (etf["notes"] + "；" if etf["notes"] else "") + (
            "ETF 不適用個股 DCF/PE 合理價；NAV 為 Yahoo Finance navPrice，"
            "可能落後市價一日，大漲跌日折溢價會失真，請以發行商公告淨值為準。")
    except Exception as exc:
        etf["valuation_status"] = "ETF 資料取得失敗"
        etf["notes"] = (etf["notes"] + "；" if etf["notes"] else "") + "資料取得失敗：" + str(exc)[:180]
        etf["valuation_anomalies"] = ["資料取得程序發生例外"]
    return clean_value(etf)


def apply_etf_valuation(etfs, stock_markets):
    """Constituent-weighted implied upside for equity ETFs: live top-
    holding weights x radar fair-value upside of matched constituents.
    Bond/commodity ETFs get no fair value (NAV premium is the signal)."""
    upside_by_ticker = {}
    for rows in stock_markets.values():
        for stock in rows:
            if stock.get("upside_pct") is not None:
                upside_by_ticker[stock["ticker"].upper()] = stock["upside_pct"]
    for etf in etfs:
        if etf["asset_class"] in ("債券", "商品（黃金）"):
            etf["valuation_status"] = "ETF（債券／商品）：以 NAV 折溢價與殖利率評估，不給成分股估值"
            etf["confidence"] = 70 if etf.get("nav") else 40
            continue
        matched_weight = 0.0
        weighted = 0.0
        matched = 0
        for holding in etf.get("top_holdings") or []:
            upside = upside_by_ticker.get(holding["ticker"].upper())
            if upside is None:
                continue
            matched_weight += holding["weight_pct"]
            weighted += holding["weight_pct"] * upside
            matched += 1
        etf["constituent_coverage_pct"] = round(matched_weight, 1) if matched else None
        if matched and matched_weight >= 20 and etf.get("price"):
            implied = weighted / matched_weight
            etf["constituent_upside_pct"] = round(implied, 2)
            etf["upside_pct"] = round(implied, 2)
            etf["fair_value"] = round(etf["price"] * (1 + implied / 100), 4)
            etf["methods_used"] = 1
            etf["confidence"] = 75 if matched_weight >= 50 else 60 if matched_weight >= 35 else 45
            if etf.get("holdings_fallback"):
                etf["confidence"] = min(etf["confidence"], 45)
            etf["valuation_status"] = (
                f"ETF 成分股加權估值（{matched} 檔成分股在雷達內，"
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
                        company_type=classify_company_type(stock)))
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
                "by_model": _split_accuracy(by_date, days, "model"),
                "by_sector": _split_accuracy(by_date, days, "sector"),
            }
    return {"tracked_days": len(history),
            "first_date": history[0]["date"] if history else today,
            "horizons": horizons}


def main():
    universe = get_universe()
    markets = {"TW": [], "US": []}
    for market, rows in universe.items():
        for row in rows:
            stock = fetch_one(row, market, defer_valuation=True)
            markets[market].append(stock)
    peers = peer_medians(markets)
    for market, rows in markets.items():
        for stock in rows:
            if stock.get("valuation_status") != "資料取得失敗，暫不提供合理價":
                apply_valuation(stock, peer_for(stock, peers))
            print(f"{market} {stock['ticker']}: {stock['valuation_status']}")

    etfs = [fetch_etf(row) for row in get_etf_universe()]
    apply_etf_valuation(etfs, markets)
    for etf in etfs:
        print(f"ETF {etf['ticker']}: {etf['valuation_status']}")
    markets["ETF"] = etfs

    accuracy = update_history(markets)
    payload = {
        "schema_version": 6,
        "accuracy": accuracy,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "warning": (
            "股票池為候選觀察清單，非每日即時市值排名；行情可能延遲或缺漏。"
            "估值為模型推算；trailing_* 為近四季/目前回報值，非 Forward 預估。legacy forward_ebitda/forward_fcf 欄位僅為相容別名，請勿解讀為預估值；需自行核對，不構成投資建議。"
            "技術分析（tech）以近一年還原日 K 計算（MA/MACD/KD/支撐壓力），僅供參考。"
            "ETF（markets.ETF）股票型以即時成分股權重×成分股估值漲跌空間計算加權估值，債券／商品型僅看 NAV 折溢價（Yahoo navPrice 可能落後一日）。"
        ),
        "markets": markets,
    }
    temporary = OUTPUT.with_suffix(".json.tmp")
    # Compact separators: tech series for 150 tickers would otherwise
    # bloat latest.json for mobile/GitHub Pages.
    temporary.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False), encoding="utf-8")
    temporary.replace(OUTPUT)
    print("updated", {market: len(rows) for market, rows in markets.items()})


if __name__ == "__main__":
    main()
