"""Technical analysis from daily OHLCV bars (pure python, no pandas).

Input bars: list of dicts with date (datetime.date), open/high/low/close/volume,
oldest first. Output: compact summary + last-N-days series for charting.
Series uses short keys to keep data/latest.json small for GitHub Pages/mobile:
  s.d = [yyyymmdd, ...], s.o/h/l/c = prices rounded to 2dp,
  s.v = volume in thousands (int), s.m240 = MA240 (年線) aligned to the
  series (precomputed from the full 2y bars, since 180 bars alone cannot
  yield a 240-day average; null where history is too short).
"""
import math

SERIES_DAYS = 180


def _sma(values, period):
    out = [None] * len(values)
    total = 0.0
    for i, v in enumerate(values):
        total += v
        if i >= period:
            total -= values[i - period]
        if i >= period - 1:
            out[i] = total / period
    return out


def _ema(values, period):
    out = [None] * len(values)
    if len(values) < period:
        return out
    k = 2.0 / (period + 1)
    prev = sum(values[:period]) / period
    out[period - 1] = prev
    for i in range(period, len(values)):
        prev = values[i] * k + prev * (1 - k)
        out[i] = prev
    return out


def _rsi(closes, period=14):
    out = [None] * len(closes)
    if len(closes) <= period:
        return out
    gains = losses = 0.0
    for i in range(1, period + 1):
        diff = closes[i] - closes[i - 1]
        gains += max(diff, 0.0)
        losses += max(-diff, 0.0)
    avg_gain, avg_loss = gains / period, losses / period
    out[period] = 100.0 if avg_loss == 0 else 100 - 100 / (1 + avg_gain / avg_loss)
    for i in range(period + 1, len(closes)):
        diff = closes[i] - closes[i - 1]
        avg_gain = (avg_gain * (period - 1) + max(diff, 0.0)) / period
        avg_loss = (avg_loss * (period - 1) + max(-diff, 0.0)) / period
        out[i] = 100.0 if avg_loss == 0 else 100 - 100 / (1 + avg_gain / avg_loss)
    return out


def _macd(closes, fast=12, slow=26, signal=9):
    ema_fast, ema_slow = _ema(closes, fast), _ema(closes, slow)
    dif = [None if f is None or s is None else f - s
           for f, s in zip(ema_fast, ema_slow)]
    dea = [None] * len(closes)
    valid = [d for d in dif if d is not None]
    if len(valid) >= signal:
        dea_valid = _ema(valid, signal)
        start = len(closes) - len(valid)
        for i, v in enumerate(dea_valid):
            dea[start + i] = v
    hist = [None if d is None or e is None else (d - e) * 2
            for d, e in zip(dif, dea)]
    return dif, dea, hist


def _kd(bars, period=9):
    k_out = [None] * len(bars)
    d_out = [None] * len(bars)
    k = d = 50.0
    for i, bar in enumerate(bars):
        if i < period - 1:
            continue
        window = bars[i - period + 1:i + 1]
        hi = max(b["high"] for b in window)
        lo = min(b["low"] for b in window)
        rsv = 50.0 if hi == lo else (bar["close"] - lo) / (hi - lo) * 100
        k = k * 2 / 3 + rsv / 3
        d = d * 2 / 3 + k / 3
        k_out[i], d_out[i] = k, d
    return k_out, d_out


def _round(value, digits=2):
    if value is None or not math.isfinite(value):
        return None
    return round(value, digits)


def _cross_recent(fast, slow, lookback=5):
    """Return 'golden'/'death' if fast crossed slow within lookback bars."""
    n = len(fast)
    for i in range(max(1, n - lookback), n):
        if None in (fast[i], slow[i], fast[i - 1], slow[i - 1]):
            continue
        if fast[i - 1] <= slow[i - 1] and fast[i] > slow[i]:
            return "golden"
        if fast[i - 1] >= slow[i - 1] and fast[i] < slow[i]:
            return "death"
    return None


def _cross_at(fast, slow, i, lookback=3):
    """'golden'/'death' if fast crossed slow within lookback bars ending i."""
    for j in range(max(1, i - lookback + 1), i + 1):
        if None in (fast[j], slow[j], fast[j - 1], slow[j - 1]):
            continue
        if fast[j - 1] <= slow[j - 1] and fast[j] > slow[j]:
            return "golden"
        if fast[j - 1] >= slow[j - 1] and fast[j] < slow[j]:
            return "death"
    return None


def composite_markers(bars):
    """Composite buy/sell markers: >=3 of 6 components same direction.

    Components: volume, MACD cross, KD cross (low/high zone), RSI
    oversold/overbought turn or divergence, MA20 cross, support/resistance.
    Returns [{i, type: 'buy'|'sell', score, triggers:[...]}] with a
    10-bar cooldown per type. Educational observation markers, not orders.
    """
    closes = [b["close"] for b in bars]
    volumes = [float(b.get("volume") or 0) for b in bars]
    ma20 = _sma(closes, 20)
    rsi = _rsi(closes)
    dif, dea, hist = _macd(closes)
    k_line, d_line = _kd(bars)
    vol_ma20 = _sma(volumes, 20)
    markers = []
    last_at = {"buy": -99, "sell": -99}
    for i in range(60, len(bars)):
        bar, prev = bars[i], bars[i - 1]
        close, vol_ratio = closes[i], (
            volumes[i] / vol_ma20[i] if vol_ma20[i] else None)
        buy, sell = [], []
        # 1. Volume: surge on up day / dry-up stabilisation (mirror sell).
        if vol_ratio:
            if vol_ratio >= 1.3 and close > bar["open"] and close > prev["close"]:
                buy.append("量增價漲")
            elif vol_ratio <= 0.6 and close >= prev["close"] * 0.995 \
                    and closes[i - 5] > close:
                buy.append("量縮止跌")
            if vol_ratio >= 1.3 and close < bar["open"] and close < prev["close"]:
                sell.append("量增價跌")
            elif vol_ratio <= 0.6 and close <= prev["close"] * 1.005 \
                    and closes[i - 5] < close:
                sell.append("量縮滯漲")
        # 2. MACD cross (within 3 bars).
        mc = _cross_at(dif, dea, i)
        if mc == "golden":
            buy.append("MACD 黃金交叉")
        elif mc == "death":
            sell.append("MACD 死亡交叉")
        # 3. KD cross in low/high zone.
        kc = _cross_at(k_line, d_line, i)
        if kc == "golden" and k_line[i] is not None and k_line[i] < 50:
            buy.append("KD 低檔黃金交叉")
        elif kc == "death" and k_line[i] is not None and k_line[i] > 50:
            sell.append("KD 高檔死亡交叉")
        # 4. RSI oversold/overbought turn or divergence vs 20 bars ago.
        if rsi[i] is not None and rsi[i - 1] is not None:
            if rsi[i - 1] < 35 and rsi[i] > rsi[i - 1]:
                buy.append("RSI 超賣回升")
            elif rsi[i - 1] > 70 and rsi[i] < rsi[i - 1]:
                sell.append("RSI 超買回落")
            elif rsi[i - 20] is not None:
                if close < closes[i - 20] and rsi[i] > rsi[i - 20] + 3:
                    buy.append("RSI 底背離")
                elif close > closes[i - 20] and rsi[i] < rsi[i - 20] - 3:
                    sell.append("RSI 頂背離")
        # 5. MA20 cross (within 3 bars).
        mac = _cross_at(closes, ma20, i)
        if mac == "golden":
            buy.append("站上 MA20")
        elif mac == "death":
            sell.append("跌破 MA20")
        # 6. Breakout / support hold (mirror breakdown / resistance reject).
        prior = bars[i - 60:i]
        resistance = max(b["high"] for b in prior)
        support = min(b["low"] for b in prior)
        if close > resistance:
            buy.append("突破 60 日壓力")
        elif bar["low"] <= support * 1.02 and close > prev["close"] \
                and close > bar["open"]:
            buy.append("支撐守住反彈")
        if close < support:
            sell.append("跌破 60 日支撐")
        elif bar["high"] >= resistance * 0.98 and close < prev["close"] \
                and close < bar["open"]:
            sell.append("壓力區遇賣壓")
        for kind, triggers, other in (("buy", buy, sell), ("sell", sell, buy)):
            if len(triggers) >= 3 and len(triggers) > len(other) \
                    and i - last_at[kind] >= 10:
                markers.append({"i": i, "type": kind,
                                "score": len(triggers), "triggers": triggers})
                last_at[kind] = i
    return markers


def compute_technicals(bars):
    """bars: oldest-first OHLCV dicts. Returns None if too little data."""
    bars = [b for b in bars
            if all(isinstance(b.get(k), (int, float)) and math.isfinite(b[k])
                   and b[k] > 0 for k in ("open", "high", "low", "close"))]
    if len(bars) < 30:
        return None
    closes = [b["close"] for b in bars]
    volumes = [float(b.get("volume") or 0) for b in bars]
    ma5, ma20 = _sma(closes, 5), _sma(closes, 20)
    ma60, ma120 = _sma(closes, 60), _sma(closes, 120)
    ma240 = _sma(closes, 240)
    rsi = _rsi(closes)
    dif, dea, hist = _macd(closes)
    k_line, d_line = _kd(bars)
    vol_ma20 = _sma(volumes, 20)

    close = closes[-1]
    last = lambda series: series[-1]  # noqa: E731
    m5, m20, m60, m120 = last(ma5), last(ma20), last(ma60), last(ma120)
    m240 = last(ma240)
    bias60 = (close / m60 - 1) * 100 if m60 else None
    rsi_now = last(rsi)

    # Trend state from MA alignment.
    if m20 and m60 and close > m20 > m60 and (m5 or 0) >= m20:
        trend = "bullish"
    elif m20 and m60 and close < m20 < m60 and (m5 or 9e18) <= m20:
        trend = "bearish"
    else:
        trend = "neutral"
    cross = _cross_recent(ma5, ma20)
    macd_cross = _cross_recent(dif, dea)

    window60 = bars[-60:]
    support = min(b["low"] for b in window60)
    resistance = max(b["high"] for b in window60)
    prev_window = bars[-61:-1] if len(bars) > 60 else bars[:-1]
    prev_resistance = max(b["high"] for b in prev_window)
    prev_support = min(b["low"] for b in prev_window)
    breakout = close > prev_resistance
    breakdown = close < prev_support

    vol_ratio = (volumes[-1] / vol_ma20[-1]
                 if vol_ma20[-1] else None)

    # 0-100 strength score used by the 低估＋技術轉強 filter.
    score = 0
    if m20 and close > m20:
        score += 25
    if m20 and m60 and m20 > m60:
        score += 25
    if m5 and m20 and m5 > m20:
        score += 20
    if rsi_now is not None and rsi_now >= 50:
        score += 15
    if m60 and close > m60:
        score += 15

    signals = []
    if trend == "bullish":
        signals.append("多頭排列")
    elif trend == "bearish":
        signals.append("空頭排列")
    else:
        signals.append("均線糾結／整理")
    if cross == "golden":
        signals.append("MA5 黃金交叉 MA20（近5日）")
    elif cross == "death":
        signals.append("MA5 死亡交叉 MA20（近5日）")
    if macd_cross == "golden":
        signals.append("MACD 黃金交叉（近5日）")
    elif macd_cross == "death":
        signals.append("MACD 死亡交叉（近5日）")
    # RSI is still computed (strength-score component, rsi14 field) but not
    # displayed; KD high/low signals cover overbought/oversold in the UI.
    k_now, d_now = last(k_line), last(d_line)
    if k_now is not None and d_now is not None:
        if k_now >= 80:
            signals.append(f"KD 高檔（K {k_now:.0f}）")
        elif k_now <= 20:
            signals.append(f"KD 低檔（K {k_now:.0f}）")
    if breakout:
        signals.append("突破近60日壓力")
    if breakdown:
        signals.append("跌破近60日支撐")
    if m240:
        signals.append("站上年線（MA240）" if close > m240 else "跌破年線（MA240）")
    if bias60 is not None and bias60 >= 15:
        signals.append(f"60日乖離過大（{bias60:+.1f}%，過熱）")
    elif bias60 is not None and bias60 <= -15:
        signals.append(f"60日負乖離過大（{bias60:+.1f}%，超跌）")
    if vol_ratio and vol_ratio >= 1.8:
        signals.append(f"量增（{vol_ratio:.1f}× 20日均量）")
    elif vol_ratio and vol_ratio <= 0.5:
        signals.append("量縮（低於20日均量一半）")

    # Composite markers aligned to the chart series (daily bars only).
    offset = len(bars) - min(SERIES_DAYS, len(bars))
    markers = [{"d": int(bars[m["i"]]["date"].strftime("%Y%m%d")),
                "type": m["type"], "score": m["score"],
                "triggers": m["triggers"]}
               for m in composite_markers(bars) if m["i"] >= offset]
    latest_marker = markers[-1] if markers and \
        markers[-1]["d"] == int(bars[-1]["date"].strftime("%Y%m%d")) else None
    series_bars = bars[-SERIES_DAYS:]
    series = {
        "d": [int(b["date"].strftime("%Y%m%d")) for b in series_bars],
        "o": [_round(b["open"]) for b in series_bars],
        "h": [_round(b["high"]) for b in series_bars],
        "l": [_round(b["low"]) for b in series_bars],
        "c": [_round(b["close"]) for b in series_bars],
        "v": [int(round(float(b.get("volume") or 0) / 1000)) for b in series_bars],
        "m240": [_round(v) for v in ma240[-SERIES_DAYS:]],
    }
    return {
        "trend": trend,
        "score": score,
        "ma5": _round(m5), "ma20": _round(m20),
        "ma60": _round(m60), "ma120": _round(m120), "ma240": _round(m240),
        "bias60_pct": _round(bias60, 1),
        "rsi14": _round(rsi_now, 1),
        "macd_dif": _round(last(dif), 3), "macd_dea": _round(last(dea), 3),
        "macd_hist": _round(last(hist), 3),
        "k": _round(k_now, 1), "d": _round(d_now, 1),
        "support": _round(support), "resistance": _round(resistance),
        "support_dist_pct": _round((close / support - 1) * 100, 1) if support else None,
        "resistance_dist_pct": _round((resistance / close - 1) * 100, 1) if close else None,
        "vol_ratio": _round(vol_ratio, 2),
        "cross": cross, "macd_cross": macd_cross,
        "breakout": breakout, "breakdown": breakdown,
        "signals": signals,
        "markers": markers,
        "marker_now": latest_marker,
        "bars": len(bars),
        "s": series,
    }
