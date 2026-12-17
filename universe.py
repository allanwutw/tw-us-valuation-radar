# 台美大型股估值雷達股票池
# 台股 50 檔 + 美股 100 檔候選池
#
# 注意：
# 這裡的清單是候選股票池，不代表每日即時市值排名。
# universe_verified 應由資料更新程序依可靠來源進一步驗證。

TW = [
    "2330.TW","2454.TW","2317.TW","2382.TW","2308.TW",
    "2881.TW","2882.TW","2891.TW","2412.TW","3711.TW",
    "2303.TW","1301.TW","1303.TW","2002.TW","2886.TW",
    "2884.TW","2892.TW","2885.TW","2880.TW","1216.TW",
    "2207.TW","3045.TW","4904.TW","3008.TW","2395.TW",
    "2357.TW","2353.TW","2379.TW","3034.TW","6669.TW",
    "3231.TW","4938.TW","2327.TW","2603.TW","2609.TW",
    "2615.TW","2618.TW","2912.TW","5871.TW","5876.TW",
    "2890.TW","2887.TW","2883.TW","3037.TW","2345.TW",
    "3661.TW","5269.TW","8299.TW","2408.TW","6770.TW"
]

US = [
    "NVDA","MSFT","AAPL","AMZN","GOOGL","UNP","META","AVGO","BRK-B","TSLA",
    "LLY","WMT","JPM","V","XOM","UNH","ORCL","MA","COST","JNJ",
    "HD","PG","ABBV","BAC","NFLX","CVX","KO","CRM","MRK","AMD",
    "PEP","ADBE","TMO","LIN","ACN","CSCO","MCD","WFC","IBM","GE",
    "ABT","CAT","DHR","QCOM","INTU","TXN","AMGN","NOW","PM","AXP",
    "ISRG","VZ","GS","RTX","SPGI","BLK","DIS","LOW","PLTR","SYK",
    "UBER","PFE","BKNG","TJX","ADP","BSX","C","AMAT","GILD","DE",
    "MDT","LRCX","ADI","MMC","VRTX","MU","PANW","HON","ETN","COP",
    "CB","REGN","KLAC","CMCSA","SO","BMY","NKE","SBUX","PGR","CI",
    "LMT","MO","ICE","DUK","UPS","CME","SNPS","CDNS","CRWD","MAR"
]

TW_NAMES = {
    "2330.TW": "台積電",
    "2454.TW": "聯發科",
    "2317.TW": "鴻海",
    "2382.TW": "廣達",
    "2308.TW": "台達電",
    "2881.TW": "富邦金",
    "2882.TW": "國泰金",
    "2891.TW": "中信金",
    "2412.TW": "中華電",
    "3711.TW": "日月光投控",
    "2303.TW": "聯電",
    "1301.TW": "台塑",
    "1303.TW": "南亞",
    "2002.TW": "中鋼",
    "2886.TW": "兆豐金",
    "2884.TW": "玉山金",
    "2892.TW": "第一金",
    "2885.TW": "元大金",
    "2880.TW": "華南金",
    "1216.TW": "統一",
    "2207.TW": "和泰車",
    "3045.TW": "台灣大",
    "4904.TW": "遠傳",
    "3008.TW": "大立光",
    "2395.TW": "研華",
    "2357.TW": "華碩",
    "2353.TW": "宏碁",
    "2379.TW": "瑞昱",
    "3034.TW": "聯詠",
    "6669.TW": "緯穎",
    "3231.TW": "緯創",
    "4938.TW": "和碩",
    "2327.TW": "國巨",
    "2603.TW": "長榮",
    "2609.TW": "陽明",
    "2615.TW": "萬海",
    "2618.TW": "長榮航",
    "2912.TW": "統一超",
    "5871.TW": "中租-KY",
    "5876.TW": "上海商銀",
    "2890.TW": "永豐金",
    "2887.TW": "台新新光金",
    "2883.TW": "凱基金",
    "3037.TW": "欣興",
    "2345.TW": "智邦",
    "3661.TW": "世芯-KY",
    "5269.TW": "祥碩",
    "8299.TW": "群聯",
    "2408.TW": "南亞科技",
    "6770.TW": "力積電",
}


def get_universe():
    return {
        "TW": [
            {
                "ticker": ticker,
                "market": "TW",
                "display_name": TW_NAMES.get(ticker, ticker),
            }
            for ticker in TW
        ],
        "US": [
            {
                "ticker": ticker,
                "market": "US",
                "display_name": ticker,
            }
            for ticker in US
        ],
    }

# ETF 追蹤池：台股 ETF 20 檔（含 Wu 持股）+ 美股 ETF 18 檔。
# ticker 為 Yahoo Finance 代號（上櫃 ETF 為 .TWO）；code 為顯示代號。
# asset_class 決定估值方式：股票型用成分股加權估值，債券／商品型看 NAV 折溢價。
ETF_TW = [
    ("0050.TW", "0050", "元大台灣50", "台股大盤"),
    ("009816.TW", "009816", "凱基台灣TOP50", "台股大盤"),
    ("009802.TW", "009802", "富邦旗艦50", "台股大盤"),
    ("00692.TW", "00692", "富邦公司治理", "台股大盤"),
    ("0056.TW", "0056", "元大高股息", "台股高股息"),
    ("00713.TW", "00713", "元大台灣高息低波", "台股高股息"),
    ("00878.TW", "00878", "國泰永續高股息", "台股高股息"),
    ("00919.TW", "00919", "群益台灣精選高息", "台股高股息"),
    ("00888.TWO", "00888", "永豐台灣ESG", "台股高股息"),
    ("00712.TW", "00712", "復華富時不動產", "不動產"),
    ("00830.TW", "00830", "國泰費城半導體", "海外股票"),
    ("00916.TW", "00916", "國泰全球品牌50", "海外股票"),
    ("009815.TWO", "009815", "大華美國MAG7+", "海外股票"),
    ("00679B.TWO", "00679B", "元大美債20年", "債券"),
    ("00687B.TWO", "00687B", "國泰20年美債", "債券"),
    ("00772B.TWO", "00772B", "中信高評級公司債", "債券"),
    ("00773B.TWO", "00773B", "中信優先金融債", "債券"),
    ("00933B.TWO", "00933B", "國泰10Y+金融債", "債券"),
    ("00937B.TWO", "00937B", "群益ESG投等債20+", "債券"),
    ("00948B.TWO", "00948B", "中信優息投資級債", "債券"),
]

ETF_US = [
    ("SPYM", "SPYM", "SPDR S&P 500 Mini", "美股大盤"),
    ("QQQM", "QQQM", "Invesco NASDAQ 100", "美股科技"),
    ("VTI", "VTI", "Vanguard 全美股市", "美股大盤"),
    ("VXUS", "VXUS", "Vanguard 美國以外全球", "全球股票"),
    ("SCHD", "SCHD", "Schwab 美股高股息", "美股高股息"),
    ("XLC", "XLC", "通訊服務類股", "美股類股"),
    ("XLK", "XLK", "科技類股", "美股類股"),
    ("XLF", "XLF", "金融類股", "美股類股"),
    ("XLE", "XLE", "能源類股", "美股類股"),
    ("XLV", "XLV", "醫療保健類股", "美股類股"),
    ("XLU", "XLU", "公用事業類股", "美股類股"),
    ("XLP", "XLP", "民生消費類股", "美股類股"),
    ("SOXX", "SOXX", "iShares 半導體", "半導體"),
    ("SMH", "SMH", "VanEck 半導體", "半導體"),
    ("BNDW", "BNDW", "Vanguard 全球債券", "債券"),
    ("BND", "BND", "Vanguard 美國綜合債券", "債券"),
    ("TLT", "TLT", "iShares 20年期美債", "債券"),
    ("GLDM", "GLDM", "SPDR 黃金迷你", "商品（黃金）"),
]


def get_etf_universe():
    rows = []
    for market, table in (("TW", ETF_TW), ("US", ETF_US)):
        for ticker, code, name, asset_class in table:
            rows.append({
                "ticker": ticker,
                "code": code,
                "market": market,
                "display_name": name,
                "asset_class": asset_class,
                "is_etf": True,
            })
    return rows

# Yahoo 無 funds_data 時的備援成分股（目前僅 009815，大華銀投信）。
# refresh 會先抓 etfinfo.tw 持股明細（來源為投信公開揭露，
# 前十大已與口袋證券交叉核對一致）；抓不到才用下方快照。
# 快照日期 2026-12-15，全 30 檔股票（不含期貨/現金），
# 來源 https://www.etfinfo.tw/etf/009815/holdings 。
ETF_FALLBACK_AS_OF = {"009815.TWO": "2026-12-15"}
ETF_FALLBACK_HOLDINGS = {
    "009815.TWO": [
        ("AAPL", 16.77), ("MSFT", 11.14), ("NVDA", 9.87), ("GOOGL", 9.83),
        ("AMZN", 8.80), ("META", 5.57), ("AVGO", 5.53), ("TSM", 5.13),
        ("TSLA", 4.99), ("MU", 2.83), ("AMD", 2.29), ("ASML", 1.63),
        ("CSCO", 1.43), ("PLTR", 1.33), ("PANW", 1.20), ("IBM", 0.84),
        ("NFLX", 0.82), ("TXN", 0.80), ("AMAT", 0.78), ("CRWD", 0.78),
        ("DIS", 0.76), ("INTC", 0.72), ("LRCX", 0.72), ("SAP", 0.64),
        ("ORCL", 0.63), ("KLAC", 0.59), ("ADI", 0.53), ("QCOM", 0.53),
        ("CRM", 0.43), ("BKNG", 0.38),
    ],
}
