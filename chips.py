"""台股籌碼資料模組：三大法人買賣超 + 融資融券（台股50 + 台股ETF20，共70檔）。

資料來源（全部 bulk 抓取，不逐檔）：
- 上市60檔：TWSE T86 三大法人買賣超日報、TWSE MI_MARGN 融資融券彙總。
- 上櫃10檔：TPEx OpenAPI tpex_3insti_daily_trading、
  tpex_mainboard_margin_balance。注意 8299 群聯在 universe.py 寫 8299.TW，
  但實際上櫃；台股ETF中 .TWO 的 9 檔亦為上櫃，其餘 60 檔上市。
- TPEx OpenAPI 只提供最新一個交易日（無日期參數），上櫃歷史靠每日累積；
  TPEx 法人資料無自營商自行/避險拆分，該兩欄誠實記 None，不推估。

歷史儲存（只存70檔必要欄位，依日期去重，保留最近 RETAIN_DAYS 個交易日）：
    {
      "version": 1,
      "updated_at": ISO8601,
      "inst":   {"2026-12-24": {"2330": [foreign, trust, dealer,
                                          dealer_self, dealer_hedge, total]}},
      "margin": {"2026-12-24": {"2330": [margin_balance_lots,
                                          margin_prev_lots,
                                          short_balance_lots,
                                          short_prev_lots]}},
    }
法人數字單位為「股」（官方原始值）；融資/融券餘額單位為「張」。
法人日與融資日分開存放：兩者公布時間/可用日期可能不同，絕不互相冒充。
GitHub workflow 只 commit data/latest.json 與 history.json，因此歷史同時
支援由 latest.json 內嵌的 "chips_history" 播種/回寫（見
history_from_latest / embed_history / merge_histories），
data/chips_history.json 只是本機檔。

指標定義（透明、固定，不依感覺調整）：
- foreign/trust/dealer/dealer_self/dealer_hedge/total 各有
  d1_pct/d5_pct/d20_pct：最近 N 個交易日淨買超股數合計 /
  (20日均量股數 * N) * 100，即「占該期間成交量的百分比」。
  20日均量取 row tech.s.v（單位千股）最近至多20根換算為股。
  歷史不足 N 日（available_days < N）或無均量時該窗口為 None，
  不以較短窗口冒充。歷史日期間隔 >10 個曆日視為斷裂，窗口只用
  斷裂之後的連續段（available_days 亦然），避免跨缺口拼接。
- streak：自最新法人日起連續同方向天數，正=連買、負=連賣、0=最新日為0
  或無資料（無資料時 None）。自營拆分無資料（上櫃）時 streak 為 None。
- margin_chg_5_pct / margin_chg_20_pct：融資餘額相對 5 / 20 個交易日前
  餘額的增減 %；需要 6 / 21 筆餘額，不足為 None。
- short_margin_ratio_pct（券資比）= 融券餘額 / 融資餘額 * 100。
- labels：
  * 法人偏多：total d5_pct >= +5 且 (foreign d5_pct + trust d5_pct) > 0；
    法人偏空為鏡像：total d5_pct <= -5 且 (foreign + trust) d5_pct < 0。
  * 融資退潮：(margin_chg_5_pct <= -3 且股價5日漲跌 >= -1%)
    或 margin_chg_20_pct <= -5。
  * 追高過熱：margin_chg_5_pct >= +3 且股價5日漲跌 >= +3%。
    股價5日漲跌取 tech.s.c 最後一根相對 5 根前。
  * 籌碼確認/籌碼背離（confirm 欄位，亦列入 labels）：依
    tech.marker_now.type（'buy'/'sell'）判斷——buy 標記遇法人偏多、
    sell 標記遇法人偏空為「籌碼確認」；buy 遇法人偏空、sell 遇法人偏多
    為「籌碼背離」；無 marker、或法人既不偏多也不偏空時 confirm=None，
    不硬湊結論。
- stale：inst_as_of 或 margin_as_of 早於目標交易日（target_date；
  未傳入時以該 row tech.s 最後一根日期為準，再退回歷史最新日）。
  抓取失敗保留舊歷史，status/error 帶錯誤訊息與實際資料日期，不捏造。

日期選擇：update_history 以 target_date 為目標交易日，上市法人/融資
各自往前找最近可用日（假日/未公布時 TWSE 回 stat != OK 或空資料，
往前一天再試，上限 max_lookback 個曆日；已在歷史中的日期不重抓）。
上櫃只抓 OpenAPI 最新日，若其日期晚於 target_date 則不併入（避免
歷史查詢被未來資料污染），早於 target_date 則照存並標 stale。

上市歷史回補（backfill_twse）：逐日往前補缺口，預設只補最近
DEFAULT_BACKFILL_MAX_DAYS 個缺口日、每次請求間隔
DEFAULT_BACKFILL_INTERVAL_SEC 秒以避開 TWSE anti-bot；遇 403/429 立即停。
可先以 seed_from_cache() 利用 /tmp/chips 既有官方快取
（t86-YYYYMMDD.json / m-YYYYMMDD.json）播種，但模組不依賴它運作。

不計算總市值，不碰成本/持股。
"""
import copy
import json
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from universe import ETF_TW, TW

ROOT = Path(__file__).resolve().parent
DEFAULT_HISTORY_PATH = ROOT / "data" / "chips_history.json"
DEFAULT_CACHE_DIR = Path("/tmp/chips")

RETAIN_DAYS = 100            # 每節保留交易日數（>= 90）
GAP_BREAK_DAYS = 10          # 歷史間隔超過此曆日數視為斷裂
DEFAULT_MAX_LOOKBACK = 10    # 往前找最近可用日的曆日上限
DEFAULT_BACKFILL_MAX_DAYS = 25
DEFAULT_BACKFILL_INTERVAL_SEC = 1.5
HTTP_TIMEOUT_SEC = 30
USER_AGENT = "Mozilla/5.0"

TWSE_T86_URL = ("https://www.twse.com.tw/rwd/zh/fund/T86"
                "?date={yyyymmdd}&selectType=ALL&response=json")
TWSE_MARGIN_URL = ("https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN"
                   "?date={yyyymmdd}&selectType=ALL&response=json")
TPEX_INST_URL = "https://www.tpex.org.tw/openapi/v1/tpex_3insti_daily_trading"
TPEX_MARGIN_URL = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_margin_balance"

INST_FIELDS = ("foreign", "trust", "dealer", "dealer_self", "dealer_hedge",
               "total")
MARGIN_FIELDS = ("margin_balance_lots", "margin_prev_lots",
                 "short_balance_lots", "short_prev_lots")


def _code_of(ticker):
    return str(ticker).split(".")[0].strip().upper()


# 70 檔清單：台股50 + 台股ETF20。上櫃 = 8299 群聯 + .TWO 的台股ETF。
TW_CODES = [_code_of(t) for t in TW]
ETF_TW_CODES = [code for _ticker, code, _name, _cls in ETF_TW]
ALL_CODES = TW_CODES + ETF_TW_CODES
OTC_CODES = frozenset(
    ["8299"] + [code for ticker, code, _n, _c in ETF_TW
                if ticker.endswith(".TWO")])
LISTED_CODES = frozenset(c for c in ALL_CODES if c not in OTC_CODES)
CODE_SET = frozenset(ALL_CODES)
assert len(ALL_CODES) == 70 and len(CODE_SET) == 70
assert len(LISTED_CODES) == 60 and len(OTC_CODES) == 10


def board_of(code):
    """'上市' / '上櫃' / None（不在70檔內）。"""
    code = _code_of(code)
    if code in OTC_CODES:
        return "上櫃"
    if code in LISTED_CODES:
        return "上市"
    return None


# --------------------------------------------------------------------------
# 基礎工具
# --------------------------------------------------------------------------

def _num(value):
    """官方數字字串 -> int/float/None。'--'、''、None 皆為 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    text = str(value).replace(",", "").strip()
    if text in ("", "--", "-", "—"):
        return None
    try:
        return int(text)
    except ValueError:
        try:
            return float(text)
        except ValueError:
            return None


def _iso(day):
    return day.isoformat() if isinstance(day, date) else str(day)


def _parse_day(text):
    """'2026-12-24' / '20261224' / date -> date。"""
    if isinstance(text, date):
        return text
    text = str(text).strip().replace("-", "")
    return date(int(text[:4]), int(text[4:6]), int(text[6:8]))


def _roc_to_date(text):
    """TPEx 民國日期 '1151224' -> date(2026,12,24)。"""
    text = str(text).strip()
    return date(int(text[:-4]) + 1911, int(text[-4:-2]), int(text[-2:]))


def empty_history():
    return {"version": 1, "updated_at": None, "inst": {}, "margin": {}}


def _clean_history(history):
    """正規化傳入的 history dict（容忍 None / 缺節 / 多餘欄位）。"""
    out = empty_history()
    if not isinstance(history, dict):
        return out
    out["updated_at"] = history.get("updated_at")
    for section, width in (("inst", len(INST_FIELDS)),
                           ("margin", len(MARGIN_FIELDS))):
        raw = history.get(section)
        if not isinstance(raw, dict):
            continue
        for day_text, per_code in raw.items():
            if not isinstance(per_code, dict):
                continue
            try:
                day = _parse_day(day_text)
            except (ValueError, IndexError):
                continue
            cleaned = {}
            for code, values in per_code.items():
                code = _code_of(code)
                if code not in CODE_SET or not isinstance(values, (list, tuple)):
                    continue
                row = [_num(v) for v in list(values)[:width]]
                row += [None] * (width - len(row))
                cleaned[code] = row
            if cleaned:
                out[section][day.isoformat()] = cleaned
    return out


def trim_history(history, retain_days=RETAIN_DAYS):
    """每節只保留最近 retain_days 個交易日（原地修改並回傳）。"""
    for section in ("inst", "margin"):
        days = sorted(history.get(section) or {})
        for day in days[:-retain_days] if len(days) > retain_days else []:
            del history[section][day]
    return history


def merge_histories(base, overlay):
    """合併兩份 history（overlay 同日期同代號優先），回傳新 dict。"""
    out = _clean_history(base)
    over = _clean_history(overlay)
    for section in ("inst", "margin"):
        for day, per_code in over[section].items():
            out[section].setdefault(day, {}).update(per_code)
    out["updated_at"] = over.get("updated_at") or out.get("updated_at")
    return trim_history(out)


def load_history(path=DEFAULT_HISTORY_PATH):
    """讀本機歷史檔；不存在/損壞回傳空歷史（不捏造）。"""
    try:
        with open(path, encoding="utf-8") as handle:
            return trim_history(_clean_history(json.load(handle)))
    except (OSError, ValueError):
        return empty_history()


def save_history(history, path=DEFAULT_HISTORY_PATH):
    """原子寫入本機歷史檔（先寫 .tmp 再 replace）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    history = trim_history(_clean_history(history))
    history["updated_at"] = datetime.now(timezone.utc).isoformat()
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(history, handle, ensure_ascii=False, separators=(",", ":"))
    tmp.replace(path)
    return history


def history_from_latest(latest):
    """由 latest.json dict 取內嵌 chips_history（播種用），無則空歷史。"""
    if isinstance(latest, dict):
        return trim_history(_clean_history(latest.get("chips_history")))
    return empty_history()


def embed_history(latest, history):
    """把 history 內嵌回 latest dict 的 chips_history（原地修改並回傳）。"""
    latest["chips_history"] = trim_history(_clean_history(history))
    return latest


# --------------------------------------------------------------------------
# 官方 payload 解析（純函式，可離線測試）
# --------------------------------------------------------------------------

def _field_index(fields, *names):
    for name in names:
        if name in fields:
            return fields.index(name)
    raise ValueError(f"missing field {names} in {fields}")


def parse_twse_t86(payload, codes=LISTED_CODES):
    """TWSE T86 -> (date, {code: [foreign, trust, dealer, self, hedge, total]})。

    外資 = 外陸資買賣超（不含外資自營商）+ 外資自營商買賣超，
    與三大法人合計口徑一致（total = foreign + trust + dealer）。
    stat != OK 或無資料（假日/未公布）回傳 (None, {})。
    """
    if not isinstance(payload, dict) or payload.get("stat") != "OK":
        return None, {}
    fields = payload.get("fields") or []
    rows = payload.get("data") or []
    if not fields or not rows:
        return None, {}
    idx = {
        "code": _field_index(fields, "證券代號"),
        "foreign": _field_index(fields, "外陸資買賣超股數(不含外資自營商)"),
        "foreign_dealer": _field_index(fields, "外資自營商買賣超股數"),
        "trust": _field_index(fields, "投信買賣超股數"),
        "dealer": _field_index(fields, "自營商買賣超股數"),
        "dealer_self": _field_index(fields, "自營商買賣超股數(自行買賣)"),
        "dealer_hedge": _field_index(fields, "自營商買賣超股數(避險)"),
        "total": _field_index(fields, "三大法人買賣超股數"),
    }
    out = {}
    for row in rows:
        code = str(row[idx["code"]]).strip().upper()
        if code not in codes or code in out:
            continue
        foreign_main = _num(row[idx["foreign"]])
        foreign_dealer = _num(row[idx["foreign_dealer"]])
        foreign = (foreign_main + foreign_dealer
                   if foreign_main is not None and foreign_dealer is not None
                   else foreign_main)
        out[code] = [foreign, _num(row[idx["trust"]]),
                     _num(row[idx["dealer"]]), _num(row[idx["dealer_self"]]),
                     _num(row[idx["dealer_hedge"]]), _num(row[idx["total"]])]
    if not out:
        return None, {}
    return _parse_day(payload["date"]), out


def parse_twse_margin(payload, codes=LISTED_CODES):
    """TWSE MI_MARGN -> (date, {code: [融資餘額, 融資前日, 融券餘額, 融券前日]})。

    取「融資融券彙總」表（fields 含重複的買進/賣出/前日餘額/今日餘額，
    前半為融資、後半為融券，依欄位出現順序定位）。單位：張。
    """
    if not isinstance(payload, dict) or payload.get("stat") != "OK":
        return None, {}
    table = None
    for candidate in payload.get("tables") or []:
        fields = candidate.get("fields") or []
        if fields[:2] == ["代號", "名稱"] and candidate.get("data"):
            table = candidate
            break
    if table is None:
        return None, {}
    fields = table["fields"]
    prev_idx = [i for i, f in enumerate(fields) if f == "前日餘額"]
    today_idx = [i for i, f in enumerate(fields) if f == "今日餘額"]
    if len(prev_idx) < 2 or len(today_idx) < 2:
        raise ValueError(f"unexpected MI_MARGN fields {fields}")
    out = {}
    for row in table["data"]:
        code = str(row[0]).strip().upper()
        if code not in codes or code in out:
            continue
        out[code] = [_num(row[today_idx[0]]), _num(row[prev_idx[0]]),
                     _num(row[today_idx[1]]), _num(row[prev_idx[1]])]
    if not out:
        return None, {}
    return _parse_day(payload["date"]), out


def _tpex_rows(payload, codes):
    if not isinstance(payload, list) or not payload:
        return None, {}
    day = _roc_to_date(payload[0]["Date"])
    rows = {}
    for row in payload:
        code = str(row.get("SecuritiesCompanyCode", "")).strip().upper()
        if code in codes and code not in rows:
            rows[code] = row
    return (day, rows) if rows else (None, {})


def parse_tpex_inst(payload, codes=OTC_CODES):
    """TPEx 三大法人 -> (date, {code: [foreign, trust, dealer, None, None, total]})。

    外資含外資自營商（與 TWSE 口徑一致）：優先取
    "ForeignInvestorsInclude MainlandAreaInvestors-Difference"
    （官方鍵名含空格，實測 2026-12-24），缺失時以
    外陸資（不含外資自營商）差額 + ForeignDealers-Difference 合成；
    TPEx 無自營自行/避險拆分，
    該兩欄為 None。單位：股。
    """
    day, rows = _tpex_rows(payload, codes)
    out = {}
    for code, row in rows.items():
        foreign = _num(row.get(
            "ForeignInvestorsInclude MainlandAreaInvestors-Difference"))
        if foreign is None:
            main = _num(row.get(
                "Foreign Investors include Mainland Area Investors "
                "(Foreign Dealers excluded)-Difference"))
            dealer = _num(row.get("ForeignDealers-Difference"))
            foreign = (main + dealer if main is not None
                       and dealer is not None else main)
        out[code] = [
            foreign,
            _num(row.get("SecuritiesInvestmentTrustCompanies-Difference")),
            _num(row.get("Dealers-Difference")),
            None, None,
            _num(row.get("TotalDifference")),
        ]
    return day, out


def parse_tpex_margin(payload, codes=OTC_CODES):
    """TPEx 融資融券餘額 -> (date, {code: [融資餘額, 融資前日, 融券餘額, 融券前日]})。單位：張。"""
    day, rows = _tpex_rows(payload, codes)
    out = {}
    for code, row in rows.items():
        out[code] = [
            _num(row.get("MarginPurchaseBalance")),
            _num(row.get("MarginPurchaseBalancePreviousDay")),
            _num(row.get("ShortSaleBalance")),
            _num(row.get("ShortSaleBalancePreviousDay")),
        ]
    return day, out


# --------------------------------------------------------------------------
# 抓取（fetcher 可注入以便測試；預設 urllib）
# --------------------------------------------------------------------------

def _http_json(url, timeout=HTTP_TIMEOUT_SEC):
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8", "replace"))


def _is_rate_limited(exc):
    if isinstance(exc, urllib.error.HTTPError) and exc.code in (403, 429):
        return True
    text = str(exc).lower()
    return "403" in text or "429" in text or "too many" in text


def _merge_day(history, section, day, per_code):
    if day is None or not per_code:
        return False
    history[section].setdefault(day.isoformat(), {}).update(per_code)
    return True


def _latest_day(history, section, codes, on_or_before=None):
    """歷史中該節、該批代號的最新日期（可限定 <= on_or_before）。"""
    best = None
    for day_text, per_code in (history.get(section) or {}).items():
        if on_or_before is not None and day_text > on_or_before.isoformat():
            continue
        if any(code in per_code for code in codes):
            if best is None or day_text > best:
                best = day_text
    return _parse_day(best) if best else None


def _fetch_twse_section(history, section, target, max_lookback, fetcher,
                        errors):
    """上市單節：由 target 往前找最近可用日併入歷史，回傳該節資料日期。

    已在歷史中的日期直接視為可用（不重抓）；抓取例外記錄後停止往前找
    （避免 anti-bot 時連續打），保留舊歷史。
    """
    url_template, parser = (
        (TWSE_T86_URL, parse_twse_t86) if section == "inst"
        else (TWSE_MARGIN_URL, parse_twse_margin))
    for offset in range(max_lookback + 1):
        day = target - timedelta(days=offset)
        existing = (history[section].get(day.isoformat()) or {})
        if any(code in existing for code in LISTED_CODES):
            return day
        try:
            payload = fetcher(url_template.format(
                yyyymmdd=day.strftime("%Y%m%d")))
            found_day, per_code = parser(payload)
        except Exception as exc:  # 抓取失敗保留舊值，誠實回報
            errors[f"twse_{section}"] = f"{type(exc).__name__}: {exc}"
            break
        if found_day is not None and per_code:
            # 官方回傳日期可能與請求日不同（假日回最近交易日），以官方為準，
            # 但不接受晚於 target 的日期冒充。
            if found_day <= target:
                _merge_day(history, section, found_day, per_code)
                return found_day
            errors[f"twse_{section}"] = (
                f"official date {found_day} after target {target}")
            break
        # stat != OK / 空資料：假日或未公布，往前一天再找
    return _latest_day(history, section, LISTED_CODES, on_or_before=target)


def _fetch_tpex_section(history, section, target, fetcher, errors):
    """上櫃單節：OpenAPI 只有最新日；晚於 target 不併入。"""
    url, parser = ((TPEX_INST_URL, parse_tpex_inst) if section == "inst"
                   else (TPEX_MARGIN_URL, parse_tpex_margin))
    try:
        day, per_code = parser(fetcher(url))
    except Exception as exc:
        errors[f"tpex_{section}"] = f"{type(exc).__name__}: {exc}"
        return _latest_day(history, section, OTC_CODES, on_or_before=target)
    if day is None or not per_code:
        errors[f"tpex_{section}"] = "empty TPEx payload"
    elif day > target:
        errors[f"tpex_{section}"] = (
            f"TPEx latest {day} after target {target}; not merged")
    else:
        _merge_day(history, section, day, per_code)
    return _latest_day(history, section, OTC_CODES, on_or_before=target)


def update_history(history=None, target_date=None,
                   max_lookback=DEFAULT_MAX_LOOKBACK, fetcher=None):
    """抓最新法人/融資併入歷史（法人/融資、上市/上櫃各自找最近可用日）。

    history 可傳入既有 dict（latest.json 內嵌播種或本機檔），回傳
    (history, status)；不修改傳入的 dict。抓取失敗保留舊歷史，
    status 帶 stale / errors / 各來源實際資料日期 / 覆蓋檔數。
    target_date 應為目標交易日（例如最新 K 線日期），預設今天。
    """
    fetcher = fetcher or _http_json
    target = _parse_day(target_date) if target_date else date.today()
    history = _clean_history(copy.deepcopy(history))
    errors = {}
    as_of = {}
    for section in ("inst", "margin"):
        as_of[f"twse_{section}"] = _fetch_twse_section(
            history, section, target, max_lookback, fetcher, errors)
        as_of[f"tpex_{section}"] = _fetch_tpex_section(
            history, section, target, fetcher, errors)
    trim_history(history)
    history["updated_at"] = datetime.now(timezone.utc).isoformat()

    def coverage(section, codes):
        day = _latest_day(history, section, codes, on_or_before=target)
        if day is None:
            return 0
        per_code = history[section].get(day.isoformat()) or {}
        return sum(1 for code in codes if code in per_code)

    inst_cov = coverage("inst", LISTED_CODES) + coverage("inst", OTC_CODES)
    margin_cov = (coverage("margin", LISTED_CODES)
                  + coverage("margin", OTC_CODES))
    stale = any(day is None or day < target for day in as_of.values())
    status = {
        "target_date": target.isoformat(),
        "inst_as_of": {k: _iso(v) if v else None for k, v in as_of.items()
                       if k.endswith("_inst")},
        "margin_as_of": {k: _iso(v) if v else None for k, v in as_of.items()
                         if k.endswith("_margin")},
        "stale": stale,
        "errors": errors,
        "error": "; ".join(f"{k}: {v}" for k, v in errors.items()) or None,
        "coverage": {"inst": inst_cov, "margin": margin_cov, "total": 70},
        "history_days": {s: len(history[s]) for s in ("inst", "margin")},
    }
    return history, status


def seed_from_cache(history=None, cache_dir=DEFAULT_CACHE_DIR):
    """以 /tmp/chips 既有官方快取播種上市歷史（t86-*.json / m-*.json）。

    快取不存在或單檔損壞時略過；回傳 (history, seeded_days)。
    """
    history = _clean_history(copy.deepcopy(history))
    seeded = {"inst": 0, "margin": 0}
    cache_dir = Path(cache_dir)
    if not cache_dir.is_dir():
        return history, seeded
    for pattern, section, parser in (
            ("t86-*.json", "inst", parse_twse_t86),
            ("m-*.json", "margin", parse_twse_margin)):
        for path in sorted(cache_dir.glob(pattern)):
            try:
                with open(path, encoding="utf-8") as handle:
                    day, per_code = parser(json.load(handle))
            except (OSError, ValueError):
                continue
            if _merge_day(history, section, day, per_code):
                seeded[section] += 1
    return trim_history(history), seeded


def backfill_twse(history=None, end_date=None,
                  max_days=DEFAULT_BACKFILL_MAX_DAYS,
                  interval_sec=DEFAULT_BACKFILL_INTERVAL_SEC,
                  max_lookback_calendar=120, fetcher=None, sleep=time.sleep):
    """上市歷史回補：由 end_date 往前補最近的缺口日（節流）。

    只補法人或融資任一節缺漏的平日（假日官方回空資料，記為 attempted
    但不存）；最多抓 max_days 個日期、每次請求間隔 interval_sec 秒，
    遇 403/429 立即停止。上櫃 OpenAPI 無歷史，靠每日累積，不在此回補。
    回傳 (history, status)。
    """
    fetcher = fetcher or _http_json
    end = _parse_day(end_date) if end_date else date.today()
    history = _clean_history(copy.deepcopy(history))
    errors = {}
    fetched, attempted = [], []
    day = end
    while len(attempted) < max_days and (end - day).days <= max_lookback_calendar:
        if day.weekday() < 5:
            missing = [section for section in ("inst", "margin")
                       if not any(code in (history[section].get(
                           day.isoformat()) or {}) for code in LISTED_CODES)]
            if missing:
                attempted.append(day.isoformat())
                stop = False
                for section in missing:
                    url_template, parser = (
                        (TWSE_T86_URL, parse_twse_t86) if section == "inst"
                        else (TWSE_MARGIN_URL, parse_twse_margin))
                    if interval_sec:
                        sleep(interval_sec)
                    try:
                        found_day, per_code = parser(fetcher(
                            url_template.format(
                                yyyymmdd=day.strftime("%Y%m%d"))))
                    except Exception as exc:
                        errors[f"twse_{section}_{day}"] = (
                            f"{type(exc).__name__}: {exc}")
                        if _is_rate_limited(exc):
                            stop = True
                        continue
                    if found_day == day and per_code:
                        _merge_day(history, section, found_day, per_code)
                        fetched.append(f"{section}:{day}")
                if stop:
                    errors["backfill"] = "stopped: rate limited / anti-bot"
                    break
        day -= timedelta(days=1)
    trim_history(history)
    history["updated_at"] = datetime.now(timezone.utc).isoformat()
    status = {
        "end_date": end.isoformat(), "attempted_days": attempted,
        "fetched": fetched, "errors": errors,
        "error": "; ".join(f"{k}: {v}" for k, v in errors.items()) or None,
        "history_days": {s: len(history[s]) for s in ("inst", "margin")},
    }
    return history, status


# --------------------------------------------------------------------------
# 指標計算
# --------------------------------------------------------------------------

def _series(history, section, code, on_or_before=None):
    """[(date, values)] 依日期升冪；只取斷裂（間隔>GAP_BREAK_DAYS）後連續段。"""
    entries = []
    for day_text in sorted(history.get(section) or {}):
        if on_or_before is not None and day_text > on_or_before.isoformat():
            continue
        per_code = history[section][day_text]
        if code in per_code:
            entries.append((_parse_day(day_text), per_code[code]))
    start = 0
    for i in range(1, len(entries)):
        if (entries[i][0] - entries[i - 1][0]).days > GAP_BREAK_DAYS:
            start = i
    return entries[start:]


def _round(value, digits=2):
    return round(value, digits) if isinstance(value, (int, float)) else None


def _streak(values):
    """最新值往回連續同方向天數；含 None 視為無資料回 None。"""
    if not values or values[-1] is None:
        return None
    latest = values[-1]
    if latest == 0:
        return 0
    sign = 1 if latest > 0 else -1
    count = 0
    for value in reversed(values):
        if value is None or value == 0 or (value > 0) != (sign > 0):
            break
        count += 1
    return sign * count


def _window_pct(values, window, avg_vol_shares):
    if (len(values) < window or not avg_vol_shares
            or any(v is None for v in values[-window:])):
        return None
    return _round(sum(values[-window:]) / (avg_vol_shares * window) * 100)


def compute_chips(row, history, target_date=None, error=None):
    """單檔 row -> chips dict；不在70檔內回傳 None。

    row 需有 ticker 或 code；成交量/價格取 row['tech']['s'] 的 v（千股）
    與 c，marker 取 row['tech']['marker_now']。target_date 為目標交易日
    （stale 判斷與歷史截斷用），未傳入時用 tech.s 最後一根日期，
    再退回歷史最新日。
    """
    code = _code_of(row.get("code") or row.get("ticker") or "")
    if code not in CODE_SET:
        return None
    history = _clean_history(history)
    tech = row.get("tech") or {}
    series = tech.get("s") or {}
    bar_dates = series.get("d") or []
    closes = [c for c in (series.get("c") or []) if isinstance(c, (int, float))]
    volumes_lots = [v for v in (series.get("v") or [])
                    if isinstance(v, (int, float)) and v > 0]
    if target_date:
        target = _parse_day(target_date)
    elif bar_dates:
        target = _parse_day(str(bar_dates[-1]))
    else:
        latest = [_latest_day(history, s, {code}) for s in ("inst", "margin")]
        latest = [d for d in latest if d]
        target = max(latest) if latest else None

    inst = _series(history, "inst", code, on_or_before=target)
    margin = _series(history, "margin", code, on_or_before=target)
    inst_as_of = inst[-1][0] if inst else None
    margin_as_of = margin[-1][0] if margin else None

    vol_window = volumes_lots[-20:]
    avg_vol_shares = (sum(vol_window) / len(vol_window) * 1000
                      if vol_window else None)
    price_chg_5 = (_round((closes[-1] / closes[-6] - 1) * 100)
                   if len(closes) >= 6 and closes[-6] else None)

    chips = {
        "code": code,
        "board": board_of(code),
        "inst_as_of": _iso(inst_as_of) if inst_as_of else None,
        "margin_as_of": _iso(margin_as_of) if margin_as_of else None,
        "available_days": len(inst),
        "margin_available_days": len(margin),
        "stale": bool(target and (inst_as_of is None or inst_as_of < target
                                  or margin_as_of is None
                                  or margin_as_of < target)),
        "error": error,
        "avg_vol20_lots": _round(avg_vol_shares / 1000, 1)
        if avg_vol_shares else None,
        "vol_days": len(vol_window),
        "price_chg_5_pct": price_chg_5,
    }
    for pos, field in enumerate(INST_FIELDS):
        values = [entry[1][pos] for entry in inst]
        chips[field] = {
            "d1_pct": _window_pct(values, 1, avg_vol_shares),
            "d5_pct": _window_pct(values, 5, avg_vol_shares),
            "d20_pct": _window_pct(values, 20, avg_vol_shares),
            "streak": _streak(values),
            "net_lots": _round(values[-1] / 1000, 1)
            if values and values[-1] is not None else None,
        }

    margin_balances = [entry[1][0] for entry in margin]
    short_balances = [entry[1][2] for entry in margin]

    def margin_chg(window):
        if len(margin_balances) < window + 1:
            return None
        base, latest = margin_balances[-window - 1], margin_balances[-1]
        if not base or latest is None:
            return None
        return _round((latest / base - 1) * 100)

    chips["margin_chg_5_pct"] = margin_chg(5)
    chips["margin_chg_20_pct"] = margin_chg(20)
    chips["margin_balance_lots"] = margin_balances[-1] if margin_balances else None
    chips["margin_prev_lots"] = margin[-1][1][1] if margin else None
    chips["short_balance_lots"] = short_balances[-1] if short_balances else None
    chips["short_margin_ratio_pct"] = (
        _round(short_balances[-1] / margin_balances[-1] * 100)
        if margin_balances and margin_balances[-1]
        and short_balances[-1] is not None else None)

    labels = []
    total5 = chips["total"]["d5_pct"]
    foreign5 = chips["foreign"]["d5_pct"]
    trust5 = chips["trust"]["d5_pct"]
    inst_bias = None
    if None not in (total5, foreign5, trust5):
        if total5 >= 5 and foreign5 + trust5 > 0:
            inst_bias = "法人偏多"
        elif total5 <= -5 and foreign5 + trust5 < 0:
            inst_bias = "法人偏空"
    if inst_bias:
        labels.append(inst_bias)
    m5, m20 = chips["margin_chg_5_pct"], chips["margin_chg_20_pct"]
    if ((m5 is not None and m5 <= -3 and price_chg_5 is not None
            and price_chg_5 >= -1)
            or (m20 is not None and m20 <= -5)):
        labels.append("融資退潮")
    if (m5 is not None and m5 >= 3 and price_chg_5 is not None
            and price_chg_5 >= 3):
        labels.append("追高過熱")

    marker = tech.get("marker_now") or {}
    marker_type = marker.get("type") if isinstance(marker, dict) else None
    confirm = None
    if marker_type in ("buy", "sell") and inst_bias:
        aligned = ((marker_type == "buy") == (inst_bias == "法人偏多"))
        confirm = "籌碼確認" if aligned else "籌碼背離"
        labels.append(confirm)
    chips["labels"] = labels
    chips["confirm"] = confirm
    if not inst and not margin and not chips["error"]:
        chips["error"] = "no chips history for code"
    return chips


def attach_chips(rows, history, target_date=None, error=None):
    """為 rows 中70檔台股掛上 row['chips']（原地修改），回傳覆蓋檔數。"""
    history = _clean_history(history)
    covered = 0
    for row in rows or []:
        chips = compute_chips(row, history, target_date=target_date,
                              error=error)
        if chips is not None:
            row["chips"] = chips
            covered += 1
    return covered


def attach_chips_to_markets(markets, history, target_date=None, error=None):
    """markets dict（latest.json 的 markets）版 attach_chips，回傳覆蓋檔數。"""
    covered = 0
    for rows in (markets or {}).values():
        if isinstance(rows, list):
            covered += attach_chips(rows, history, target_date=target_date,
                                    error=error)
    return covered


def update_and_attach(rows, history=None, target_date=None, fetcher=None,
                      max_lookback=DEFAULT_MAX_LOOKBACK):
    """輕量更新入口：抓最新籌碼 -> 掛到 rows -> 回傳 (history, status)。

    rows 可為 list 或 markets dict。呼叫端負責把回傳 history 內嵌回
    latest.json（embed_history）或存本機檔（save_history）。
    """
    history, status = update_history(
        history, target_date=target_date, max_lookback=max_lookback,
        fetcher=fetcher)
    if isinstance(rows, dict):
        status["attached"] = attach_chips_to_markets(
            rows, history, target_date=status["target_date"],
            error=status["error"])
    else:
        status["attached"] = attach_chips(
            rows, history, target_date=status["target_date"],
            error=status["error"])
    return history, status


# --------------------------------------------------------------------------
# CLI：實測/驗證用（不寫 latest.json）
# --------------------------------------------------------------------------

def _main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(description="台股籌碼資料更新/驗證")
    parser.add_argument("--target", help="目標交易日 YYYY-MM-DD（預設今天）")
    parser.add_argument("--history", default=str(DEFAULT_HISTORY_PATH),
                        help="本機歷史檔路徑")
    parser.add_argument("--latest", default=str(ROOT / "data" / "latest.json"),
                        help="讀 rows 與內嵌 chips_history 用（不寫入）")
    parser.add_argument("--seed-cache", nargs="?", const=str(DEFAULT_CACHE_DIR),
                        help="以官方快取目錄播種上市歷史")
    parser.add_argument("--backfill", type=int, default=0, metavar="N",
                        help="回補上市最近 N 個缺口日（節流）")
    parser.add_argument("--interval", type=float,
                        default=DEFAULT_BACKFILL_INTERVAL_SEC,
                        help="回補請求間隔秒數")
    parser.add_argument("--no-fetch", action="store_true",
                        help="只用既有歷史計算，不抓最新")
    parser.add_argument("--sample", default="2330,0050,8299,00888,00679B",
                        help="印出範例代號（逗號分隔）")
    args = parser.parse_args(argv)

    history = load_history(args.history)
    latest = {}
    try:
        with open(args.latest, encoding="utf-8") as handle:
            latest = json.load(handle)
    except (OSError, ValueError):
        pass
    history = merge_histories(history, history_from_latest(latest))
    if args.seed_cache:
        history, seeded = seed_from_cache(history, args.seed_cache)
        print(f"seeded from cache: {seeded}")
    if args.backfill:
        history, status = backfill_twse(
            history, end_date=args.target, max_days=args.backfill,
            interval_sec=args.interval)
        print(f"backfill: attempted={len(status['attempted_days'])} "
              f"fetched={len(status['fetched'])} error={status['error']}")
    if args.no_fetch:
        status = {"target_date": args.target, "error": None}
    else:
        history, status = update_history(history, target_date=args.target)
        print(json.dumps(status, ensure_ascii=False, indent=1))
    save_history(history, args.history)
    print(f"history saved: {args.history} "
          f"days={ {s: len(history[s]) for s in ('inst', 'margin')} }")

    markets = latest.get("markets") or {}
    covered = attach_chips_to_markets(
        markets, history, target_date=status.get("target_date"),
        error=status.get("error"))
    print(f"coverage: {covered}/70 rows with chips")
    wanted = {c.strip() for c in args.sample.split(",") if c.strip()}
    for rows in markets.values():
        for row in rows if isinstance(rows, list) else []:
            chips = row.get("chips")
            if chips and chips["code"] in wanted:
                print(json.dumps({row.get("ticker"): chips},
                                 ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
