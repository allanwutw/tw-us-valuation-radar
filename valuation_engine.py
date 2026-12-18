"""Transparent multi-method valuation engine.

Supports 5-year DCF (Gordon growth, revenue exit, EBITDA exit), DDM,
and selected trading multiples. Models are grouped to avoid double-counting
highly correlated valuation methods. Financial companies use a separate set.
"""
import math


def clamp(x, lo, hi):
    return max(lo, min(hi, x))


def finite_number(x):
    return x is not None and isinstance(x, (int, float)) and math.isfinite(x)


def safe_positive(x):
    return finite_number(x) and x > 0


def pv_factor(rate, year):
    if not finite_number(rate) or rate <= -1 or year <= 0:
        return None
    return (1 + rate) ** year


def dcf_forecast_pv(fcf0, growth, wacc, years=5):
    """PV of explicit annual FCFs only; terminal value is handled separately."""
    if not all(finite_number(v) for v in (fcf0, growth, wacc, years)):
        return None
    if fcf0 <= 0 or years != 5 or growth <= -1 or growth > 0.50 or wacc <= 0:
        return None
    pv = 0.0
    fcf = fcf0
    for year in range(1, 6):
        fcf *= 1 + growth
        factor = pv_factor(wacc, year)
        if factor is None:
            return None
        pv += fcf / factor
    return pv, fcf


def dcf_gordon_per_share(fcf0, growth, wacc, terminal_growth, net_debt, shares):
    """5-year DCF with Gordon-growth terminal value."""
    if not all(finite_number(v) for v in (net_debt, shares, terminal_growth)):
        return None
    if shares <= 0 or wacc <= terminal_growth or terminal_growth < -0.02 or terminal_growth > 0.04:
        return None
    result = dcf_forecast_pv(fcf0, growth, wacc, 5)
    if result is None:
        return None
    pv_explicit, fcf5 = result
    terminal = fcf5 * (1 + terminal_growth) / (wacc - terminal_growth)
    value = (pv_explicit + terminal / pv_factor(wacc, 5) - net_debt) / shares
    return value if safe_positive(value) else None


def dcf_revenue_exit_per_share(revenue, growth, fcf_margin, wacc,
                               exit_ev_sales, net_debt, shares):
    """5-year DCF: project revenue and FCF margin, then apply terminal EV/Sales."""
    vals = (revenue, growth, fcf_margin, wacc, exit_ev_sales, net_debt, shares)
    if not all(finite_number(v) for v in vals):
        return None
    if revenue <= 0 or fcf_margin <= 0 or exit_ev_sales <= 0 or shares <= 0:
        return None
    if growth <= -1 or growth > 0.50 or wacc <= 0:
        return None
    pv_explicit = 0.0
    revenue_t = revenue
    for year in range(1, 6):
        revenue_t *= 1 + growth
        projected_fcf = revenue_t * fcf_margin
        pv_explicit += projected_fcf / pv_factor(wacc, year)
    revenue5 = revenue * (1 + growth) ** 5
    terminal_ev = revenue5 * exit_ev_sales
    value = (pv_explicit + terminal_ev / pv_factor(wacc, 5) - net_debt) / shares
    return value if safe_positive(value) else None


def dcf_ebitda_exit_per_share(fcf0, ebitda, growth, wacc,
                              exit_ev_ebitda, net_debt, shares):
    """5-year DCF: explicit FCF plus terminal EBITDA x EV/EBITDA exit multiple."""
    vals = (fcf0, ebitda, growth, wacc, exit_ev_ebitda, net_debt, shares)
    if not all(finite_number(v) for v in vals):
        return None
    if fcf0 <= 0 or ebitda <= 0 or exit_ev_ebitda <= 0 or shares <= 0:
        return None
    if growth <= -1 or growth > 0.50 or wacc <= 0:
        return None
    result = dcf_forecast_pv(fcf0, growth, wacc, 5)
    if result is None:
        return None
    pv_explicit, _ = result
    ebitda5 = ebitda * (1 + growth) ** 5
    terminal_ev = ebitda5 * exit_ev_ebitda
    value = (pv_explicit + terminal_ev / pv_factor(wacc, 5) - net_debt) / shares
    return value if safe_positive(value) else None


# Backward-compatible alias: legacy callers now receive the requested 5-year DCF.
def dcf_per_share(fcf0, growth, wacc, terminal_growth, years, net_debt, shares):
    if years != 5:
        return None
    return dcf_gordon_per_share(fcf0, growth, wacc, terminal_growth, net_debt, shares)


def pe_value(eps, multiple):
    if not safe_positive(eps) or not safe_positive(multiple):
        return None
    value = eps * multiple
    return value if safe_positive(value) else None


def pb_value(bvps, multiple):
    if not safe_positive(bvps) or not safe_positive(multiple):
        return None
    value = bvps * multiple
    return value if safe_positive(value) else None


def ps_value(revenue, market_cap, shares, multiple):
    if not all(safe_positive(v) for v in (revenue, market_cap, shares, multiple)):
        return None
    value = (revenue * multiple) / shares
    return value if safe_positive(value) else None


def ev_sales_value(revenue, multiple, net_debt, shares):
    if not all(finite_number(v) for v in (revenue, multiple, net_debt, shares)):
        return None
    if revenue <= 0 or multiple <= 0 or shares <= 0:
        return None
    value = (revenue * multiple - net_debt) / shares
    return value if safe_positive(value) else None


def ev_ebit_value(ebit, multiple, net_debt, shares):
    if not all(finite_number(v) for v in (ebit, multiple, net_debt, shares)):
        return None
    if ebit <= 0 or multiple <= 0 or shares <= 0:
        return None
    value = (ebit * multiple - net_debt) / shares
    return value if safe_positive(value) else None


def ev_ebitda_value(ebitda, multiple, net_debt, shares):
    if not all(finite_number(v) for v in (ebitda, multiple, net_debt, shares)):
        return None
    if ebitda <= 0 or multiple <= 0 or shares <= 0:
        return None
    value = (ebitda * multiple - net_debt) / shares
    return value if safe_positive(value) else None


def ddm_stable(dividend, cost_of_equity, growth):
    """Gordon DDM; dividend is the latest annual dividend per share."""
    if not all(finite_number(v) for v in (dividend, cost_of_equity, growth)):
        return None
    if dividend <= 0 or cost_of_equity <= growth or growth < 0 or growth > 0.06:
        return None
    value = dividend * (1 + growth) / (cost_of_equity - growth)
    return value if safe_positive(value) else None


def ddm_multistage(dividend, cost_of_equity, high_growth, stable_growth, years=5):
    """5-year high-growth dividend stage followed by Gordon terminal value."""
    vals = (dividend, cost_of_equity, high_growth, stable_growth, years)
    if not all(finite_number(v) for v in vals):
        return None
    if dividend <= 0 or years != 5 or cost_of_equity <= stable_growth:
        return None
    if high_growth < -0.20 or high_growth > 0.30 or stable_growth < 0 or stable_growth > 0.05:
        return None
    pv = 0.0
    d = dividend
    for year in range(1, 6):
        d *= 1 + high_growth
        pv += d / pv_factor(cost_of_equity, year)
    terminal = d * (1 + stable_growth) / (cost_of_equity - stable_growth)
    value = pv + terminal / pv_factor(cost_of_equity, 5)
    return value if safe_positive(value) else None


def weighted(values, weights):
    pairs = [(v, w) for v, w in zip(values, weights)
             if safe_positive(v) and finite_number(w) and w > 0]
    if not pairs:
        return None
    total_weight = sum(w for _, w in pairs)
    return sum(v * w for v, w in pairs) / total_weight if total_weight > 0 else None


def robust_weighted(values, weights, max_ratio=3.0):
    pairs = [(float(v), float(w)) for v, w in zip(values, weights)
             if safe_positive(v) and finite_number(w) and w > 0]
    if not pairs:
        return None, [], False
    if len(pairs) == 1:
        return pairs[0][0], pairs, False
    ordered = sorted(v for v, _ in pairs)
    n = len(ordered)
    median = ordered[n // 2] if n % 2 else (ordered[n // 2 - 1] + ordered[n // 2]) / 2
    adjusted, had_outlier = [], False
    for value, weight in pairs:
        ratio = max(value, median) / max(min(value, median), 1e-12)
        if ratio > max_ratio:
            adjusted.append((value, weight * max_ratio / ratio))
            had_outlier = True
        else:
            adjusted.append((value, weight))
    total_weight = sum(w for _, w in adjusted)
    if total_weight <= 0:
        return None, pairs, had_outlier
    return sum(v * w for v, w in adjusted) / total_weight, pairs, had_outlier


def estimate_quality(f):
    score = 50.0
    roe = f.get("roe")
    if finite_number(roe):
        score += clamp((roe - 0.10) * 80, -10, 10)
    fcf_margin = f.get("fcf_margin_ttm", f.get("fcf_margin"))
    if finite_number(fcf_margin):
        score += clamp((fcf_margin - 0.08) * 50, -8, 8)
    nde = f.get("net_debt_to_ebitda")
    if finite_number(nde):
        score += clamp(-nde * 4, -12, 8)
    return round(clamp(score, 0, 100), 1)


def is_financial_sector(f):
    """Identify banks and insurers from BOTH sector and industry fields.

    Broad 'Financial Services' alone is not enough: payment networks, brokers,
    exchanges and financial-data companies may be operating businesses.
    """
    industry = str(f.get("industry") or "").lower()
    sector = str(f.get("sector") or "").lower()
    text = f"{sector} {industry}"
    bank_terms = ("bank", "banks", "銀行", "金控")
    insurance_terms = ("insurance", "insurer", "保險")
    return any(k in text for k in bank_terms + insurance_terms)


def sanitize_financial_inputs(f):
    """Copy inputs and exclude industrial cash-flow metrics for banks/insurers.

    No ticker-specific unit conversion is performed. Suspected per-share unit
    problems are flagged for review instead of silently changing source data.
    """
    f = dict(f)
    if is_financial_sector(f):
        for key in ("forward_ebitda", "forward_fcf", "revenue", "ebit",
                    "fcf_margin", "trailing_ebitda", "trailing_fcf",
                    "trailing_revenue", "fcf_margin_ttm"):
            f[key] = None
    return f


def data_quality_check(f):
    issues = []
    keys = ("forward_eps", "bvps", "forward_ebitda", "forward_fcf", "revenue",
            "ebit", "dividend_rate", "net_debt", "diluted_shares", "price", "market_cap")
    fields = {key: f.get(key) for key in keys}
    for key, value in fields.items():
        if value is not None and not finite_number(value):
            issues.append(f"{key} 非有效數字")
    price, shares, market_cap = fields["price"], fields["diluted_shares"], fields["market_cap"]
    if safe_positive(price) and safe_positive(shares) and safe_positive(market_cap):
        ratio = market_cap / (price * shares)
        if ratio < 0.50 or ratio > 2.00:
            issues.append("股價×股數與市值差異異常，可能存在股數/單位問題")
    eps = fields["forward_eps"]
    trailing_eps = f.get("trailing_eps")
    if safe_positive(eps) and safe_positive(trailing_eps):
        eps_ratio = eps / trailing_eps
        if eps_ratio > 1.6 or eps_ratio < 0.6:
            issues.append("Forward EPS 與 Trailing EPS 差異過大，預估可能異常或處於景氣高峰")
    if safe_positive(eps) and safe_positive(price):
        pe = price / eps
        if pe > 250:
            issues.append("Forward PE 極端偏高")
        elif pe < 3:
            issues.append("Forward PE 極端偏低，可能是景氣循環股高峰期或一次性獲利")
    bvps = fields["bvps"]
    if safe_positive(bvps) and safe_positive(price) and price / bvps > 100:
        issues.append("PB 極端偏高，需驗證 BVPS 單位")
    ebitda = fields["forward_ebitda"]
    if safe_positive(ebitda) and safe_positive(market_cap) and market_cap / ebitda > 150:
        issues.append("市值/EBITDA 極端偏高")
    if safe_positive(ebitda) and finite_number(fields["net_debt"]) and fields["net_debt"] / ebitda > 15:
        issues.append("淨負債/EBITDA 過高")
    if safe_positive(fields["revenue"]) and safe_positive(market_cap):
        if market_cap / fields["revenue"] > 100:
            issues.append("市值/營收極端偏高，需確認營收及幣別單位")
    return issues


CYCLICAL_TICKERS = {
    # memory / panel names whose peak-cycle EPS must not be capitalised
    "MU", "6770.TW", "2408.TW", "2344.TW", "2337.TW", "2409.TW",
    "3481.TW", "6116.TW", "2603.TW", "2609.TW", "2615.TW", "2618.TW",
    "2002.TW", "2014.TW", "2027.TW", "3231.TW", "2382.TW",
}
CYCLICAL_TERMS = ("marine shipping", "airlines", "steel", "aluminum",
                  "copper", "coal", "oil & gas", "航運", "航空", "鋼鐵", "面板")


def classify_company_type(f):
    """Model-eligibility class: financial / cyclical / utility_dividend /
    growth / general. Also treats an extreme forward/trailing EPS spike as
    cyclical-like, since peak forecasts are the main optimism source."""
    if is_financial_sector(f):
        return "financial"
    ticker = str(f.get("ticker") or "").upper()
    text = f"{f.get('sector') or ''} {f.get('industry') or ''}".lower()
    if ticker in CYCLICAL_TICKERS or any(k in text for k in CYCLICAL_TERMS):
        return "cyclical"
    forward, trailing = f.get("forward_eps"), f.get("trailing_eps")
    if safe_positive(forward) and safe_positive(trailing) and forward / trailing > 2.2:
        return "cyclical"
    price, dividend = f.get("price"), f.get("dividend_rate")
    div_yield = dividend / price if safe_positive(dividend) and safe_positive(price) else 0
    if "utilit" in text or "telecom" in text or div_yield >= 0.035:
        return "utility_dividend"
    if any(k in text for k in ("semiconductor", "software", "technology",
                                "internet", "biotechnology")):
        return "growth"
    return "general"


def _is_growth_quality(f, company_type=None):
    """Growth type, or a general company with durable high ROE. These are
    the names for which dividend/no-growth cash anchors systematically
    understate value and own-history/peer multiples deserve more weight."""
    company_type = company_type or classify_company_type(f)
    if company_type == "growth":
        return True
    roe = f.get("roe")
    return company_type == "general" and finite_number(roe) and roe >= 0.15


def _normalized_eps(f):
    """Tiered EPS normalisation. Cyclicals keep the strict through-cycle
    haircut. Non-cyclical growth gets a gentler forward-EPS cap (x1.6),
    general x1.45, financial/utility x1.3: a single x1.3 cap (x1.1 on a
    spike) systematically compressed legitimate growth earnings."""
    forward, trailing = f.get("forward_eps"), f.get("trailing_eps")
    company_type = classify_company_type(f)
    if company_type == "cyclical":
        vals = [v for v in (forward, trailing) if safe_positive(v)]
        return min(vals) * 0.75 if vals else None
    if safe_positive(forward) and safe_positive(trailing):
        if _is_growth_quality(f, company_type):
            cap, blend = 1.6, 0.75
        elif company_type == "general":
            cap, blend = 1.45, 0.85
        else:
            cap, blend = 1.3, 1.0
        # Move part-way from trailing toward capped forward EPS, rather
        # than capitalising the full forecast jump at once.
        capped = min(forward, trailing * cap)
        if capped > trailing:
            return trailing + (capped - trailing) * blend
        return capped
    return forward if safe_positive(forward) else trailing


def residual_income_value(bvps, roe, cost_of_equity, growth=0.02):
    """Residual-income (excess-return) value for financials:
    BVPS x [1 + (ROE-CoE)/(CoE-g)], bounded to a sane PB range."""
    if not all(finite_number(v) for v in (bvps, roe, cost_of_equity)):
        return None
    if bvps <= 0 or cost_of_equity <= growth:
        return None
    ratio = clamp(1 + (roe - cost_of_equity) / (cost_of_equity - growth), 0.4, 3.5)
    return bvps * ratio


def fcf_yield_value(fcf, shares, required_yield):
    if not all(safe_positive(v) for v in (fcf, shares, required_yield)):
        return None
    return (fcf / shares) / required_yield


def implied_growth_rate(price, fcf0, wacc, terminal_growth, net_debt, shares):
    """Reverse DCF: 5-year FCF growth rate that makes DCF value = price.
    Bisection on [-20%, +60%]; None when FCF data cannot support it."""
    if not all(finite_number(v) for v in (price, fcf0, wacc, terminal_growth, net_debt, shares)):
        return None
    if price <= 0 or fcf0 <= 0 or shares <= 0:
        return None
    lo, hi = -0.20, 0.50
    def value(g):
        return dcf_gordon_per_share(fcf0, g, wacc, terminal_growth, net_debt, shares)
    v_lo, v_hi = value(lo), value(hi)
    if v_lo is None or v_hi is None:
        return None
    if price <= v_lo:
        return lo
    if price >= v_hi:
        return hi
    for _ in range(60):
        mid = (lo + hi) / 2
        v = value(mid)
        if v is None:
            return None
        if v < price:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def _scenario_values(f, a, scenario):
    growth = a.get(f"growth_{scenario}", a.get("growth_base", 0.05))
    wacc = a.get(f"wacc_{scenario}", a.get("wacc", 0.10))
    eps = _normalized_eps(f)
    bvps = f.get("bvps")
    ebitda = f.get("trailing_ebitda", f.get("forward_ebitda"))
    fcf = f.get("trailing_fcf", f.get("forward_fcf"))
    company_type = classify_company_type(f)
    if company_type == "cyclical":
        # Normalise peak-cycle cash earnings too, and cap DCF growth.
        if finite_number(ebitda):
            ebitda = ebitda * 0.75
        if finite_number(fcf):
            fcf = fcf * 0.70
        growth = min(growth, 0.02)
    revenue = f.get("trailing_revenue", f.get("revenue"))
    ebit = f.get("trailing_ebit", f.get("ebit"))
    dividend = f.get("dividend_rate")
    net_debt, shares, market_cap = f.get("net_debt"), f.get("diluted_shares"), f.get("market_cap")
    fcf_margin = f.get("fcf_margin_ttm", f.get("fcf_margin"))
    # Model set kept deliberately small. Sales-based models (P/S, EV/Sales,
    # revenue-exit DCF) were removed: a fixed sales multiple is invalid across
    # companies whose net margins range from ~1% (assemblers) to >50%, and was
    # the main source of extreme fair values (e.g. >10x price for low-margin
    # high-revenue companies). Exit-multiple DCFs double-count growth.
    v = {}
    # DCF only when FCF conversion is meaningful; single-year FCF of
    # low-margin companies is too volatile to anchor a valuation.
    if finite_number(fcf_margin) and fcf_margin >= 0.05:
        v["DCF_Growth_Exit_5Y"] = dcf_gordon_per_share(
            fcf, growth, wacc, a.get("terminal_growth", 0.025), net_debt, shares)
    else:
        v["DCF_Growth_Exit_5Y"] = None
    v["DCF_Revenue_Exit_5Y"] = None
    v["DCF_EBITDA_Exit_5Y"] = None
    coe = a.get(f"cost_of_equity_{scenario}", a.get("cost_of_equity", 0.10))
    stable_growth = a.get(f"ddm_stable_growth_{scenario}",
                          a.get("ddm_stable_growth", 0.02))
    high_growth = a.get(f"ddm_high_growth_{scenario}",
                        a.get("ddm_high_growth", 0.06))
    # DDM only for meaningful dividend payers; for low-yield growth stocks it
    # mechanically produces a tiny value that distorts the aggregate.
    price = f.get("price")
    dividend_yield = (dividend / price) if safe_positive(dividend) and safe_positive(price) else 0
    v["DDM_Stable"] = None
    v["DDM_Multistage"] = (
        ddm_multistage(dividend, coe, high_growth, stable_growth, 5)
        if dividend_yield >= 0.015 else None
    )
    v["PE"] = pe_value(eps, a.get(f"pe_{scenario}"))
    v["EV_Sales"] = None
    v["EV_EBIT"] = None
    v["EV_EBITDA"] = ev_ebitda_value(
        ebitda, a.get(f"ev_ebitda_{scenario}", a.get("ev_ebitda_base")), net_debt, shares)
    v["PS"] = None
    # Book value only anchors financial companies; for high-ROE operating
    # companies PB mechanically understates value.
    v["PB"] = pb_value(bvps, a.get(f"pb_{scenario}")) if is_financial_sector(f) else None
    # Residual income anchors financials alongside PB/DDM.
    v["Residual_Income"] = (
        residual_income_value(bvps, f.get("roe"), coe, stable_growth)
        if is_financial_sector(f) else None
    )
    # FCF-yield value: cash earnings capitalised at a required yield.
    # Only with a meaningful FCF margin; excluded for cyclicals (volatile FCF).
    req_yield = {"bear": 0.105, "base": 0.09, "bull": 0.08}.get(scenario, 0.09)
    v["FCF_Yield"] = (
        fcf_yield_value(fcf, shares, req_yield)
        if company_type != "cyclical" and finite_number(fcf_margin)
        and fcf_margin >= 0.03 else None
    )
    # Earnings-power value: after-tax EBIT capitalised at WACC (no growth).
    # Gives a third, conservative anchor when DCF/DDM do not apply.
    if not safe_positive(ebit) and safe_positive(ebitda):
        ebit = ebitda * 0.85  # D&A proxy when EBIT is not reported
    ebit_adj = ebit * 0.75 if company_type == "cyclical" and finite_number(ebit) else ebit
    v["EPV"] = (
        (ebit_adj * 0.8 / wacc - net_debt) / shares
        if safe_positive(ebit_adj) and finite_number(net_debt)
        and safe_positive(shares) and wacc > 0 else None
    )
    if v["EPV"] is not None and not safe_positive(v["EPV"]):
        v["EPV"] = None
    # Own-history multiples: this company's own historical median PE/PB
    # (annual financials x monthly prices, cached in refresh_data). Captures
    # durable quality premia (e.g. payment networks) that fixed/peer
    # multiples miss, without anchoring fair value to today's price: the
    # multiple comes from past years, applied to normalized current EPS/BVPS.
    # Excluded for cyclicals, where historical PE inverts through the cycle.
    hist_factor = {"bear": 0.85, "base": 1.0, "bull": 1.15}.get(scenario, 1.0)
    hist_pe = f.get("hist_pe_median")
    v["Hist_PE"] = (
        pe_value(eps, clamp(hist_pe, 5, 60) * hist_factor)
        if company_type != "cyclical" and safe_positive(hist_pe) else None)
    hist_pb = f.get("hist_pb_median")
    v["Hist_PB"] = (
        pb_value(bvps, clamp(hist_pb, 0.5, 30) * hist_factor)
        if company_type in ("financial", "utility_dividend", "general")
        and safe_positive(hist_pb) else None)
    return v


def _aggregate_models(model_values, f, a, forced_names=None):
    # Weighted median of the eligible models. A weighted mean let one
    # extreme model drag fair value; the median cannot be moved by a
    # single outlier. Growth/quality names give own-history PE and peer-
    # calibrated PE/EV-EBITDA more representativeness, and exclude
    # DDM/EPV/FCF-yield/Hist-PB anchors that mechanically understate
    # low-dividend, high-ROE compounders.
    company_type = classify_company_type(f)
    growth_quality = _is_growth_quality(f, company_type)
    if company_type == "financial":
        names = ("PE", "PB", "DDM_Multistage", "Residual_Income",
                 "Hist_PE", "Hist_PB")
    elif company_type == "cyclical":
        names = ("PE", "EV_EBITDA", "DCF_Growth_Exit_5Y", "DDM_Multistage")
    elif company_type == "utility_dividend":
        names = ("DDM_Multistage", "PE", "EV_EBITDA", "DCF_Growth_Exit_5Y",
                 "Hist_PE", "Hist_PB")
    elif growth_quality:
        names = ("PE", "EV_EBITDA", "DCF_Growth_Exit_5Y", "Hist_PE")
    else:  # general
        names = ("PE", "EV_EBITDA", "DCF_Growth_Exit_5Y", "DDM_Multistage",
                 "Hist_PE", "Hist_PB")
    price = f.get("price")
    def _usable(name):
        value = model_values.get(name)
        if not safe_positive(value):
            return False
        # Model-level suppression: a single model landing far from price
        # must not shift the median. Own-history PE for growth/quality
        # gets a wider upper bound (its whole point is capturing a
        # durable premium); the final fair-value suppression still guards
        # the aggregate.
        hi = 3.0 if (name == "Hist_PE" and growth_quality) else 2.5
        if safe_positive(price) and not (0.4 <= value / price <= hi):
            return False
        return True
    if forced_names is not None:
        # Scenario consistency: bear/bull reuse the exact base model set.
        used = [name for name in forced_names
                if safe_positive(model_values.get(name))]
    else:
        used = [name for name in names if _usable(name)]
        if len(used) < 3:
            # Conservative cash anchors only supplement names lacking
            # three primary models; for growth/quality they carry half
            # weight (see _weight) so they cannot drag the median.
            for extra in ("EPV", "FCF_Yield"):
                if extra not in used and _usable(extra):
                    used.append(extra)
                if len(used) >= 3:
                    break
    if not used:
        return None, None, [], False, []
    def _weight(name):
        if growth_quality:
            return {"Hist_PE": 2.0, "PE": 1.5, "EV_EBITDA": 1.5,
                    "EPV": 0.5, "FCF_Yield": 0.5}.get(name, 1.0)
        if company_type == "general":
            return {"Hist_PE": 1.5, "PE": 1.25, "EV_EBITDA": 1.25}.get(name, 1.0)
        return 1.0
    pairs = sorted((model_values[name], _weight(name)) for name in used)
    total_weight = sum(w for _, w in pairs)
    cumulative = 0.0
    median = pairs[-1][0]
    for value, weight in pairs:
        cumulative += weight
        if cumulative >= total_weight / 2:
            median = value
            break
    vals = [v for v, _ in pairs]
    raw = sum(vals) / len(vals)
    outlier = len(vals) >= 2 and vals[-1] / vals[0] > 3.0
    return median, raw, pairs, outlier, used

def run_valuation(f, assumptions):
    f = sanitize_financial_inputs(f)
    base_values = _scenario_values(f, assumptions, "base")
    bear_values = _scenario_values(f, assumptions, "bear")
    bull_values = _scenario_values(f, assumptions, "bull")
    base, raw_base, used_pairs, had_outlier, used_names = _aggregate_models(base_values, f, assumptions)
    bear, _, _, bear_outlier, _ = _aggregate_models(
        bear_values, f, assumptions, forced_names=used_names)
    bull, _, _, bull_outlier, _ = _aggregate_models(
        bull_values, f, assumptions, forced_names=used_names)
    # Enforce scenario monotonicity on the same model set.
    if safe_positive(base):
        if safe_positive(bear):
            bear = min(bear, base)
        if safe_positive(bull):
            bull = max(bull, base)

    issues = data_quality_check(f)
    if had_outlier:
        issues.append("不同估值模型差距過大，合理價採模型中位數")
    if bear_outlier or bull_outlier:
        issues.append("Bear/Bull 情境模型差距過大，採中位數")

    price = f.get("price")
    fair_value_extreme = False
    if safe_positive(base) and safe_positive(price):
        ratio = base / price
        if ratio > 2.0 or ratio < 0.50:
            issues.append(f"推估合理價與現價差距較大 ({ratio:.2f}x)，需檢查獲利正常化及估值倍數")
        if ratio > 2.5 or ratio < 0.40:
            fair_value_extreme = True
            issues.append(f"推估合理價與現價偏離過大 ({ratio:.2f}x)，觸發估值保護機制")

    quality = estimate_quality(f)
    if is_financial_sector(f):
        input_keys = ("forward_eps", "bvps")
    else:
        input_keys = ("forward_eps", "trailing_ebitda", "trailing_fcf",
                      "trailing_revenue", "trailing_ebit", "net_debt",
                      "diluted_shares")
    completeness = sum(f.get(k) is not None for k in input_keys) / len(input_keys)
    breakdown = {"base": 45, "completeness": round(completeness * 30, 1),
                 "quality": round(quality * 0.25, 1), "penalties": []}
    confidence = 45 + completeness * 30 + quality * 0.25
    def penalize(points, label):
        nonlocal confidence
        confidence -= points
        breakdown["penalties"].append({"label": label, "points": -points})
    if had_outlier:
        penalize(12, "模型差距過大（採中位數）")
    used_vals = [v for v, _ in used_pairs]
    if len(used_vals) >= 2:
        dispersion = max(used_vals) / min(used_vals)
        if dispersion > 5:
            penalize(10, "模型估值分散 >5 倍")
        elif dispersion > 2:
            penalize(5, "模型估值分散 >2 倍")
    if len(used_pairs) < 3:
        penalize(15, "適用模型不足三種")
    if len(issues) >= 2:
        penalize(8, "資料異常訊息多項")
    if any("Forward EPS 與 Trailing EPS" in issue for issue in issues):
        penalize(10, "Forward/Trailing EPS 差異過大")
    if fair_value_extreme:
        penalize(20, "合理價偏離現價過大（已抑制）")
    confidence = round(clamp(confidence, 0, 100), 1)

    severe = any(k in issue for issue in issues for k in (
        "股價×股數與市值差異異常", "BVPS 單位", "市值/EBITDA 極端"))
    if severe or fair_value_extreme:
        fair_value, status = None, "資料或估值結果偏離過大，暫不提供合理價"
    elif base is None:
        fair_value, status = None, "資料不足，暫不提供合理價"
    elif len(used_pairs) < 3:
        fair_value, status = None, "適用估值模型不足三種，暫不提供合理價"
    else:
        fair_value = base
        status = "模型計算（模型差距大，採中位數）" if had_outlier else "模型計算"

    return {
        "bear_value": bear if not fair_value_extreme else None,
        "fair_value": fair_value,
        "bull_value": bull if not fair_value_extreme else None,
        "raw_fair_value": raw_base,
        "quality_score": quality,
        "confidence": confidence,
        "confidence_breakdown": breakdown,
        "discount_rate_pct": round(assumptions.get("cost_of_equity_base", 0.10) * 100, 2),
        "beta": f.get("beta"),
        "methods_used": len(used_pairs),
        "methods_used_names": used_names,
        "model_values_base": base_values,
        "model_values_bear": bear_values,
        "model_values_bull": bull_values,
        "valuation_status": status,
        "valuation_anomalies": issues,
        "outlier_adjusted": had_outlier,
        "company_type": classify_company_type(f),
        "normalized_eps": _normalized_eps(f),
        "peer_pe_multiple": assumptions.get("peer_pe_multiple"),
        "peer_ev_ebitda_multiple": assumptions.get("peer_ev_ebitda_multiple"),
        "implied_growth_pct": (
            round(ig * 100, 1) if (ig := implied_growth_rate(
                price,
                (f.get("trailing_fcf") or 0) * (0.70 if classify_company_type(f) == "cyclical" else 1.0)
                if finite_number(f.get("trailing_fcf")) else None,
                assumptions.get("wacc", 0.10),
                assumptions.get("terminal_growth", 0.025),
                f.get("net_debt"), f.get("diluted_shares"))) is not None else None
        ),
    }


def assumptions_for(industry, sector=None, peer=None, company_type=None, beta=None, market=None):
    i = str(industry or "").lower()
    common = dict(
        growth_base=0.04, growth_bear=0.01, growth_bull=0.07,
        wacc=0.10, wacc_bear=0.11, wacc_bull=0.09,
        terminal_growth=0.025,
        cost_of_equity=0.10, cost_of_equity_bear=0.115,
        cost_of_equity_base=0.10, cost_of_equity_bull=0.095,
        ddm_stable_growth=0.02, ddm_stable_growth_bear=0.01,
        ddm_stable_growth_base=0.02, ddm_stable_growth_bull=0.025,
        ddm_high_growth=0.06, ddm_high_growth_bear=0.02,
        ddm_high_growth_base=0.06, ddm_high_growth_bull=0.08,
        pe_base=15, pe_bear=12, pe_bull=18,
        pb_base=2.5, pb_bear=1.7, pb_bull=3.2,
        ev_sales_base=3.0, ev_sales_bear=2.0, ev_sales_bull=4.0,
        ps_base=3.0, ps_bear=2.0, ps_bull=4.0,
        ev_ebit_base=15, ev_ebit_bear=11, ev_ebit_bull=19,
        ev_ebitda_base=11, ev_ebitda_bear=9, ev_ebitda_bull=13,
    )
    if any(k in i for k in ("financial", "bank", "insurance", "金融", "銀行", "保險")):
        common.update(pe_base=11, pe_bear=9, pe_bull=13,
                      pb_base=1.2, pb_bear=0.8, pb_bull=1.6,
                      cost_of_equity=0.11,
                      cost_of_equity_bear=0.125, cost_of_equity_base=0.11,
                      cost_of_equity_bull=0.105,
                      ddm_stable_growth=0.02, ddm_stable_growth_bear=0.01,
                      ddm_stable_growth_base=0.02, ddm_stable_growth_bull=0.025,
                      ddm_high_growth=0.04, ddm_high_growth_bear=0.01,
                      ddm_high_growth_base=0.04, ddm_high_growth_bull=0.06)
    elif any(k in i for k in ("semiconductor", "technology", "software", "半導體", "科技")):
        common.update(growth_base=0.07, growth_bear=0.03, growth_bull=0.12,
                      pe_base=20, pe_bear=16, pe_bull=24,
                      pb_base=4, pb_bear=2.5, pb_bull=6,
                      ev_sales_base=5, ev_sales_bear=3, ev_sales_bull=7,
                      ps_base=5, ps_bear=3, ps_bull=7,
                      ev_ebit_base=20, ev_ebit_bear=15, ev_ebit_bull=25,
                      ev_ebitda_base=15, ev_ebitda_bear=12, ev_ebitda_bull=18)
    if company_type == "cyclical":
        # Peak-cycle earnings get trough multiples, not normal ones.
        common.update(pe_base=min(common["pe_base"], 10),
                      ev_ebitda_base=min(common["ev_ebitda_base"], 7),
                      growth_base=min(common["growth_base"], 0.02))
    # Bounded peer calibration: blend the default multiple 50/50 with the
    # sector/industry peer median, hard-capped so calibration can never
    # reintroduce extremes (an earlier unbounded peer simulation was
    # unreliable). Bear/bull keep a fixed spread around the blended base.
    # Beta-based discount rate (CAPM), clamped: TW CoE 9-12%, US 8-11%.
    # WACC = CoE - 1pp (debt is cheaper than equity), same clamp shifted.
    if finite_number(beta) and 0 < beta < 3:
        if str(market or "").upper() == "TW":
            coe = clamp(0.02 + beta * 0.065, 0.09, 0.12)
        else:
            coe = clamp(0.043 + beta * 0.05, 0.08, 0.11)
        wacc = clamp(coe - 0.01, 0.07, 0.11)
        common.update(cost_of_equity=round(coe, 4),
                      cost_of_equity_base=round(coe, 4),
                      cost_of_equity_bear=round(coe + 0.015, 4),
                      cost_of_equity_bull=round(max(coe - 0.005, 0.06), 4),
                      wacc=round(wacc, 4), wacc_bear=round(wacc + 0.01, 4),
                      wacc_bull=round(max(wacc - 0.01, 0.06), 4))
    peer = peer or {}
    # Peer calibration: growth names lean more on peer medians and may
    # rise further above the default (quality premium), still inside
    # absolute caps so calibration cannot reintroduce extremes. This is
    # peer-market calibration, not anchoring to the stock's own price.
    if company_type == "financial":
        pe_floor, pe_cap, ev_floor, ev_cap = 7, 16, 6, 14
        peer_weight, rel_cap = 0.5, 1.45
    elif company_type == "cyclical":
        pe_floor, pe_cap, ev_floor, ev_cap = 6, 12, 5, 10
        peer_weight, rel_cap = 0.5, 1.45
    elif company_type == "growth":
        pe_floor, pe_cap, ev_floor, ev_cap = 8, 36, 6, 24
        peer_weight, rel_cap = 0.65, 1.8
    else:
        pe_floor, pe_cap, ev_floor, ev_cap = 8, 30, 6, 22
        peer_weight, rel_cap = 0.6, 1.65
    if safe_positive(peer.get("pe_median")):
        blended = clamp((1 - peer_weight) * common["pe_base"]
                        + peer_weight * peer["pe_median"],
                        max(pe_floor, common["pe_base"] * 0.85),
                        min(pe_cap, common["pe_base"] * rel_cap))
        common.update(pe_base=round(blended, 2),
                      pe_bear=round(blended * 0.8, 2),
                      pe_bull=round(blended * 1.2, 2),
                      peer_pe_multiple=round(peer["pe_median"], 2))
    if safe_positive(peer.get("ev_ebitda_median")) and company_type != "financial":
        blended = clamp((1 - peer_weight) * common["ev_ebitda_base"]
                        + peer_weight * peer["ev_ebitda_median"],
                        max(ev_floor, common["ev_ebitda_base"] * 0.85),
                        min(ev_cap, common["ev_ebitda_base"] * rel_cap))
        common.update(ev_ebitda_base=round(blended, 2),
                      ev_ebitda_bear=round(blended * 0.82, 2),
                      ev_ebitda_bull=round(blended * 1.18, 2),
                      peer_ev_ebitda_multiple=round(peer["ev_ebitda_median"], 2))
    return common
