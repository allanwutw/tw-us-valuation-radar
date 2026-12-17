# 台美大型股估值雷達

台股 50 檔 + 美股 100 檔候選大型股 + 36 檔 ETF（台股 ETF 20、美股 ETF 16）的估值儀表板，部署於 GitHub Pages：
https://allanwutw.github.io/tw-us-valuation-radar/

## 運作方式

- GitHub Actions 每週一至五台灣時間 17:37 自動執行 `refresh_data.py`（19:07 備援觸發），
  以 yfinance 抓取行情與財務欄位，產生 `data/latest.json`，
  經 `validate_data.py` 驗證後 commit 並部署 GitHub Pages。
- 前端為單一靜態頁 `index.html`，直接讀取 `data/latest.json`，手機友善。
- 不再使用 Render / Flask 後端。

## 估值模型

合理價為適用模型的中位數（Bear / Base / Bull 三情境），依公司類型選模型
（金融／週期／公用事業與高股息／成長／一般），至少三種適用模型才提供合理價；
EPV（獲利能力價值）與 FCF 殖利率模型僅在模型不足三種時補位，不拖累成長股中位數。

- PE：正規化 EPS × 倍數。週期股（航運、航空、鋼鐵、記憶體、面板、AI 伺服器組裝等）
  用 through-cycle EPS（forward/trailing 較低者 × 0.75）與較低倍數，避免高峰獲利資本化；
  一般公司 Forward EPS 上限為 Trailing × 1.3（預估尖峰 >1.6 倍時上限 × 1.1）
- 倍數同業校準：PE 與 EV/EBITDA 以產業（不足時用 sector）同業中位數與預設倍數
  50/50 混合，並設絕對上下限與相對預設 ±15%~+45% 的界線，避免校準製造極端值
- EV/EBITDA：週期股 EBITDA 先 × 0.75 正規化（金融股不適用）
- DCF（5 年 + Gordon 終值）：僅在 FCF Margin ≥ 5% 時適用；週期股 FCF × 0.70、成長上限 2%
- DDM（多階段）：僅在股利率 ≥ 1.5% 時適用
- PB 與剩餘收益（Residual Income）：僅金融股適用
- 反推 DCF：個股詳情顯示現價隱含的 5 年 FCF 成長率，與合理價對照
- 準確度追蹤：`data/history.json` 每日記錄合理價與各模型估值、sector、公司類型，
  滿 30 天後顯示整體及分模型／分 sector 的方向命中率與中位誤差

已移除 P/S、EV/Sales、營收退出 DCF 等營收倍數模型：固定營收倍數無法跨越
淨利率 1%（組裝廠）到 50% 以上的公司，是過去極端合理價的主要來源。

合理價與現價比值 > 2.5 或 < 0.4 時不提供合理價；資料不足或適用模型不足三種時亦然。模型分歧越大，信心度扣分越多。

## 技術分析

`refresh_data.py` 以 yfinance 抓近一年還原日 K（`technicals.py` 計算），
結果併入 `data/latest.json` 每檔的 `tech` 欄位（不需額外資料檔或 workflow 變更）：

- MA5/20/60/120、MACD(12,26,9)、KD(9,3,3)（RSI14 僅內部計算供技術強度分數使用，介面不顯示）、量比（對 20 日均量）
- 支撐／壓力：近 60 日低／高與距離；突破／跌破旗標
- 趨勢狀態（多頭／空頭排列／整理）、MA 與 MACD 黃金／死亡交叉（近 5 日）、
  KD 高低檔等中文訊號，及 0–100 技術強度分數
- 近 180 個交易日 OHLCV 精簡序列（短鍵 `s.d/o/h/l/c/v`，量為千股）供前端繪圖

前端個股詳情顯示日 K／週 K（前端聚合）蠟燭圖＋MA5/20/60＋成交量，
MACD／KD 指標面板與支撐壓力線；列表可依技術面篩選
（低估＋技術轉強＝漲跌空間 ≥10% 且強度 ≥60、多頭排列、黃金交叉等），
並顯示趨勢徽章。使用者可在個股詳情輸入自己的成本價畫成本線，
成本只存於本機瀏覽器 localStorage，不寫入公開 repo 或資料檔。

## ETF 追蹤

ETF 分頁涵蓋台股 ETF 20 檔（0050、009816、009802、00692、0056、00713、00878、
00919、00888、00712、00830、00916、009815 與 7 檔債券 ETF）與美股 ETF 16 檔
（SPYM、QQQM、VTI、VXUS、SCHD、XLC/XLK/XLF/XLE/XLV、SOXX、SMH、BNDW、BND、TLT、GLDM）。
上櫃 ETF 在 Yahoo Finance 為 `.TWO` 代號。

ETF 不適用個股 DCF/PE 合理價，評估方式依資產類別：

- 股票型：成分股加權估值＝即時前十大成分股權重（yfinance funds_data）
  × 雷達內成分股估值漲跌空間，權重覆蓋 ≥20% 才提供，信心度依覆蓋率分級。
  概念源自舊站 stock-valuation-dashboard，但權重即時抓取、不再寫死；
  僅 009815 因 Yahoo 無成分股資料，採舊站權重備援並標明、信心度上限 45。
- 債券／商品（黃金）型：不給成分股估值，看 NAV 折溢價與殖利率。
- 折溢價＝市價／NAV−1，NAV 為 Yahoo `navPrice`，可能落後市價一日，
  大漲跌日折溢價會失真，請以發行商公告淨值為準；抓不到的欄位顯示「未提供」，不造假。
- 列表顯示 NAV、折溢價、加權估值、殖利率、費用率，可依資產類別篩選、
  依折溢價／殖利率／費用率排序；詳情含 K 線技術分析、前十大成分股與本機成本線。
- 任意股票／ETF 可勾選「＋比較」並排比較最多 4 檔（價格、估值、折溢價、
  殖利率、費用率、趨勢、支撐壓力）。

## 注意

- 股票池為候選觀察清單，非每日即時市值排名。
- EBITDA / FCF / 營收為 Yahoo Finance trailing 欄位，非分析師 Forward 預估。
- 估值為模型推算，不構成投資建議。

## 本機執行

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python refresh_data.py
python validate_data.py
python -m http.server 8000
```
