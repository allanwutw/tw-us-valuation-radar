"""chips.py 離線測試（不連網）：python3 test_chips.py

涵蓋：官方 payload 解析（上市/上櫃）、抓取失敗保留舊值、歷史不足
不冒充20日、歷史斷裂不跨缺口拼接、往前找最近可用日、TPEx 未來日
不併入、回補上限/間隔/429停止、標籤與籌碼確認/背離定義。
"""
import unittest
from datetime import date, timedelta

import chips


def twse_t86(day, rows):
    fields = ["證券代號", "證券名稱", "外陸資買進股數(不含外資自營商)",
              "外陸資賣出股數(不含外資自營商)",
              "外陸資買賣超股數(不含外資自營商)", "外資自營商買進股數",
              "外資自營商賣出股數", "外資自營商買賣超股數", "投信買進股數",
              "投信賣出股數", "投信買賣超股數", "自營商買賣超股數",
              "自營商買進股數(自行買賣)", "自營商賣出股數(自行買賣)",
              "自營商買賣超股數(自行買賣)", "自營商買進股數(避險)",
              "自營商賣出股數(避險)", "自營商買賣超股數(避險)",
              "三大法人買賣超股數"]
    data = []
    for code, foreign, fdealer, trust, dealer, dself, dhedge in rows:
        total = foreign + fdealer + trust + dealer
        data.append([code, "x", "0", "0", f"{foreign:,}", "0", "0",
                     f"{fdealer:,}", "0", "0", f"{trust:,}", f"{dealer:,}",
                     "0", "0", f"{dself:,}", "0", "0", f"{dhedge:,}",
                     f"{total:,}"])
    return {"stat": "OK", "date": day.strftime("%Y%m%d"),
            "fields": fields, "data": data}


def twse_margin(day, rows):
    fields = ["代號", "名稱", "買進", "賣出", "現金償還", "前日餘額",
              "今日餘額", "次一營業日限額", "買進", "賣出", "現券償還",
              "前日餘額", "今日餘額", "次一營業日限額", "資券互抵", "註記"]
    data = [[code, "x", "0", "0", "0", f"{mprev:,}", f"{mbal:,}", "0",
             "0", "0", "0", f"{sprev:,}", f"{sbal:,}", "0", "0", " "]
            for code, mbal, mprev, sbal, sprev in rows]
    return {"stat": "OK", "date": day.strftime("%Y%m%d"),
            "tables": [{"title": "信用交易統計", "fields": ["項目"],
                        "data": [["融資"]]},
                       {"title": "融資融券彙總 (全部)", "fields": fields,
                        "data": data}]}


def tpex_inst(day, rows):
    roc = f"{day.year - 1911}{day.month:02d}{day.day:02d}"
    return [{"Date": roc, "SecuritiesCompanyCode": code,
             "ForeignInvestorsInclude MainlandAreaInvestors-Difference":
                 str(foreign),
             "SecuritiesInvestmentTrustCompanies-Difference": str(trust),
             "Dealers-Difference": str(dealer),
             "TotalDifference": str(foreign + trust + dealer)}
            for code, foreign, trust, dealer in rows]


def tpex_margin(day, rows):
    roc = f"{day.year - 1911}{day.month:02d}{day.day:02d}"
    return [{"Date": roc, "SecuritiesCompanyCode": code,
             "MarginPurchaseBalance": str(mbal),
             "MarginPurchaseBalancePreviousDay": str(mprev),
             "ShortSaleBalance": str(sbal),
             "ShortSaleBalancePreviousDay": str(sprev)}
            for code, mbal, mprev, sbal, sprev in rows]


DAY = date(2026, 12, 24)


def fake_fetcher(day=DAY, fail=()):
    def fetch(url):
        for token in fail:
            if token in url:
                raise RuntimeError(f"boom {token}")
        if "T86" in url:
            if day.strftime("%Y%m%d") not in url:
                return {"stat": "很抱歉，沒有符合條件的資料!"}
            return twse_t86(day, [("2330", 1000, 200, 300, -100, 50, -150),
                                  ("0050", -5000, 0, 1000, 2000, 500, 1500),
                                  ("9999", 1, 0, 0, 0, 0, 0)])
        if "MI_MARGN" in url:
            if day.strftime("%Y%m%d") not in url:
                return {"stat": "很抱歉，沒有符合條件的資料!"}
            return twse_margin(day, [("2330", 30970, 29764, 53, 59),
                                     ("0050", 71654, 59403, 484, 415)])
        if "tpex_3insti" in url:
            return tpex_inst(day, [("8299", 700, -100, 50),
                                   ("00888", 10, 20, 30),
                                   ("00679B", -40, 0, 5)])
        if "tpex_mainboard" in url:
            return tpex_margin(day, [("8299", 8000, 8100, 400, 380),
                                     ("00888", 100, 100, 0, 0),
                                     ("00679B", 5000, 4900, 10, 10)])
        raise AssertionError(url)
    return fetch


def make_history(code, inst_rows, margin_rows, end=DAY):
    """inst_rows/margin_rows: 由舊到新，每筆一交易日（跳週末往回排）。"""
    history = chips.empty_history()
    for section, rows in (("inst", inst_rows), ("margin", margin_rows)):
        day, placed = end, []
        while len(placed) < len(rows):
            if day.weekday() < 5:
                placed.append(day)
            day -= timedelta(days=1)
        for day, values in zip(reversed(placed), rows):
            history[section][day.isoformat()] = {code: list(values)}
    return history


def make_row(code="2330", marker=None, close_step=0.0, bars=30):
    closes = [100.0 + close_step * i for i in range(bars)]
    return {"ticker": f"{code}.TW", "code": code,
            "tech": {"marker_now": marker,
                     "s": {"d": [20261224] * bars, "c": closes,
                           "v": [10000] * bars}}}


class ParseTest(unittest.TestCase):
    def test_universe_split(self):
        self.assertEqual(len(chips.ALL_CODES), 70)
        self.assertEqual(len(chips.LISTED_CODES), 60)
        self.assertEqual(len(chips.OTC_CODES), 10)
        self.assertIn("8299", chips.OTC_CODES)
        self.assertIn("00679B", chips.OTC_CODES)
        self.assertIn("2330", chips.LISTED_CODES)

    def test_parse_twse(self):
        day, out = chips.parse_twse_t86(fake_fetcher()(
            chips.TWSE_T86_URL.format(yyyymmdd="20261224")))
        self.assertEqual(day, DAY)
        # 外資含外資自營商：1000+200；非70檔的9999被濾掉
        self.assertEqual(out["2330"], [1200, 300, -100, 50, -150, 1400])
        self.assertNotIn("9999", out)
        day, out = chips.parse_twse_margin(fake_fetcher()(
            chips.TWSE_MARGIN_URL.format(yyyymmdd="20261224")))
        self.assertEqual(out["2330"], [30970, 29764, 53, 59])

    def test_parse_tpex_no_dealer_split(self):
        day, out = chips.parse_tpex_inst(fake_fetcher()(chips.TPEX_INST_URL))
        self.assertEqual(day, DAY)
        self.assertEqual(out["8299"], [700, -100, 50, None, None, 650])
        day, out = chips.parse_tpex_margin(
            fake_fetcher()(chips.TPEX_MARGIN_URL))
        self.assertEqual(out["8299"], [8000, 8100, 400, 380])

    def test_holiday_payload(self):
        self.assertEqual(chips.parse_twse_t86({"stat": "no data"}),
                         (None, {}))
        self.assertEqual(chips.parse_twse_margin({"stat": "OK", "tables": []}),
                         (None, {}))


class UpdateTest(unittest.TestCase):
    def test_update_and_walk_back(self):
        # 目標日為假日（12/25 週五假設無資料）：往前找到 12/24，不冒充當日
        history, status = chips.update_history(
            None, target_date=date(2026, 12, 25), fetcher=fake_fetcher())
        self.assertEqual(status["inst_as_of"]["twse_inst"], "2026-12-24")
        self.assertTrue(status["stale"])
        self.assertIn("2330", history["inst"]["2026-12-24"])
        self.assertIn("8299", history["inst"]["2026-12-24"])

    def test_failure_keeps_old_history(self):
        old, _ = chips.update_history(None, target_date=DAY,
                                      fetcher=fake_fetcher())
        history, status = chips.update_history(
            old, target_date=date(2026, 12, 28),
            fetcher=fake_fetcher(fail=("T86", "MI_MARGN", "tpex")))
        self.assertEqual(history["inst"], old["inst"])
        self.assertEqual(history["margin"], old["margin"])
        self.assertTrue(status["stale"])
        self.assertIn("boom", status["error"])
        self.assertEqual(status["inst_as_of"]["twse_inst"], "2026-12-24")

    def test_tpex_future_not_merged(self):
        history, status = chips.update_history(
            None, target_date=date(2026, 12, 23), fetcher=fake_fetcher())
        self.assertNotIn("2026-12-24", history["inst"])
        self.assertIn("after target", status["errors"]["tpex_inst"])

    def test_dedup_and_trim(self):
        history, _ = chips.update_history(None, target_date=DAY,
                                          fetcher=fake_fetcher())
        again, _ = chips.update_history(history, target_date=DAY,
                                        fetcher=fake_fetcher())
        self.assertEqual(len(again["inst"]), 1)
        big = chips.empty_history()
        day = DAY
        for _ in range(150):
            big["inst"][day.isoformat()] = {"2330": [0] * 6}
            day -= timedelta(days=1)
        chips.trim_history(big)
        self.assertEqual(len(big["inst"]), chips.RETAIN_DAYS)
        self.assertGreaterEqual(chips.RETAIN_DAYS, 90)

    def test_embed_roundtrip(self):
        history, _ = chips.update_history(None, target_date=DAY,
                                          fetcher=fake_fetcher())
        latest = chips.embed_history({}, history)
        self.assertEqual(chips.history_from_latest(latest)["inst"],
                         history["inst"])


class BackfillTest(unittest.TestCase):
    def test_cap_interval_and_gap_only(self):
        sleeps, calls = [], []

        def fetch(url):
            calls.append(url)
            day = chips._parse_day(url.split("date=")[1][:8])
            if "T86" in url:
                return twse_t86(day, [("2330", 1, 0, 0, 0, 0, 0)])
            return twse_margin(day, [("2330", 100, 99, 1, 1)])

        history, status = chips.backfill_twse(
            None, end_date=DAY, max_days=3, interval_sec=1.5,
            fetcher=fetch, sleep=sleeps.append)
        self.assertEqual(len(status["attempted_days"]), 3)
        self.assertEqual(len(calls), 6)          # 每日法人+融資各一
        self.assertEqual(sleeps, [1.5] * 6)      # 每次請求前節流
        self.assertEqual(len(history["inst"]), 3)
        # 已有資料的日期不再抓
        calls.clear()
        _, status = chips.backfill_twse(
            history, end_date=DAY, max_days=3, interval_sec=0,
            fetcher=fetch, sleep=lambda s: None)
        self.assertNotIn("2026-12-24", status["attempted_days"])

    def test_rate_limit_stops(self):
        def fetch(url):
            raise RuntimeError("HTTP Error 429: Too Many Requests")
        _, status = chips.backfill_twse(
            None, end_date=DAY, max_days=10, interval_sec=0,
            fetcher=fetch, sleep=lambda s: None)
        self.assertEqual(len(status["attempted_days"]), 1)
        self.assertIn("rate limited", status["error"])


class ComputeTest(unittest.TestCase):
    def test_insufficient_history_no_fake_20d(self):
        # 只有 6 天法人歷史：d5 可算、d20 必須 None
        inst = [[100000, 0, 0, 0, 0, 100000]] * 6
        margin = [[1000, 1000, 50, 50]] * 6
        history = make_history("2330", inst, margin)
        result = chips.compute_chips(make_row(), history, target_date=DAY)
        self.assertEqual(result["available_days"], 6)
        self.assertIsNotNone(result["foreign"]["d5_pct"])
        self.assertIsNone(result["foreign"]["d20_pct"])
        self.assertIsNone(result["margin_chg_20_pct"])
        self.assertEqual(result["foreign"]["streak"], 6)

    def test_gap_break_not_spliced(self):
        # 25 天歷史但中間斷裂 >10 曆日：available 只算斷裂後 3 天
        history = make_history("2330", [[1, 0, 0, 0, 0, 1]] * 22, [])
        recent = make_history("2330", [[1, 0, 0, 0, 0, 1]] * 3, [])
        history = chips.merge_histories(
            {**history, "inst": {d: v for d, v in history["inst"].items()
                                 if d < "2026-12-01"}}, recent)
        result = chips.compute_chips(make_row(), history, target_date=DAY)
        self.assertEqual(result["available_days"], 3)
        self.assertIsNone(result["total"]["d5_pct"])

    def test_pct_definition_and_streak_sign(self):
        # 均量 10000 張=10,000,000 股；外資連賣 3 天、合計5日偏空
        inst = [[-600000, -100000, 0, 0, 0, -700000]] * 5
        margin = [[1000, 1000, 100, 100]] * 21
        history = make_history("2330", inst, margin)
        result = chips.compute_chips(make_row(), history, target_date=DAY)
        # -600000*5/(10,000,000*5)*100 = -6%
        self.assertEqual(result["foreign"]["d5_pct"], -6.0)
        self.assertEqual(result["foreign"]["streak"], -5)
        self.assertIn("法人偏空", result["labels"])
        self.assertEqual(result["short_margin_ratio_pct"], 10.0)
        self.assertIsNone(result["confirm"])  # 無 marker

    def test_confirm_and_divergence(self):
        inst = [[600000, 100000, 0, 0, 0, 700000]] * 5
        history = make_history("2330", inst, [[1000, 1000, 0, 0]] * 6)
        buy = chips.compute_chips(
            make_row(marker={"type": "buy"}), history, target_date=DAY)
        self.assertEqual(buy["confirm"], "籌碼確認")
        self.assertIn("法人偏多", buy["labels"])
        sell = chips.compute_chips(
            make_row(marker={"type": "sell"}), history, target_date=DAY)
        self.assertEqual(sell["confirm"], "籌碼背離")

    def test_margin_labels(self):
        # 融資5日 +4%、股價5日 +4% -> 追高過熱
        margin = [[1000, 1000, 0, 0]] * 5 + [[1040, 1000, 0, 0]]
        history = make_history("2330", [[0] * 6] * 6, margin)
        row = make_row(close_step=0.8)  # 5 根約 +3.8%
        result = chips.compute_chips(row, history, target_date=DAY)
        self.assertEqual(result["margin_chg_5_pct"], 4.0)
        self.assertIn("追高過熱", result["labels"])
        # 融資20日 -6% -> 融資退潮（不需股價條件）
        margin = [[1000, 1000, 0, 0]] + [[940, 940, 0, 0]] * 20
        history = make_history("2330", [[0] * 6] * 21, margin)
        result = chips.compute_chips(make_row(), history, target_date=DAY)
        self.assertIn("融資退潮", result["labels"])

    def test_otc_dealer_split_none_and_stale(self):
        history = make_history("8299", [[700, -100, 50, None, None, 650]] * 3,
                               [[8000, 8100, 400, 380]] * 3)
        row = {"ticker": "8299.TW", "tech": {}}
        result = chips.compute_chips(row, history,
                                     target_date=date(2026, 12, 28))
        self.assertEqual(result["board"], "上櫃")
        self.assertIsNone(result["dealer_self"]["streak"])
        self.assertIsNone(result["dealer_self"]["d1_pct"])  # 無均量亦 None
        self.assertTrue(result["stale"])
        self.assertEqual(result["margin_balance_lots"], 8000)

    def test_non_universe_row(self):
        self.assertIsNone(chips.compute_chips(
            {"ticker": "NVDA"}, chips.empty_history()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
