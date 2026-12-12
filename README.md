# 台美大型股估值雷達

台股 50 檔 + 美股 100 檔候選大型股的估值儀表板，部署於 GitHub Pages：
https://allanwutw.github.io/tw-us-valuation-radar/

## 運作方式

- GitHub Actions 每週一至五台灣時間 17:30 自動執行 `refresh_data.py`，
  以 yfinance 抓取行情與財務欄位，產生 `data/latest.json`，
  經 `validate_data.py` 驗證後 commit 並部署 GitHub Pages。
- 前端為單一靜態頁 `index.html`，直接讀取 `data/latest.json`，手機友善。
- 不再使用 Render / Flask 後端。

## 估值模型

合理價為下列適用模型的中位數（Bear / Base / Bull 三情境）：

- PE：正規化 EPS（Forward EPS 上限為 Trailing EPS × 1.3，避免單年預估尖峰）
  × 產業 PE 倍數（一般 15、科技/半導體 20、金融 11）
- EV/EBITDA：一般 11、科技/半導體 15（金融股不適用）
- DCF（5 年 + Gordon 終值）：僅在 FCF Margin ≥ 5% 時適用
- DDM（多階段）：僅在股利率 ≥ 1.5% 時適用
- PB：僅金融股適用

已移除 P/S、EV/Sales、營收退出 DCF 等營收倍數模型：固定營收倍數無法跨越
淨利率 1%（組裝廠）到 50% 以上的公司，是過去極端合理價的主要來源。

合理價與現價比值 > 2.5 或 < 0.4 時不提供合理價；資料不足或僅單一模型時亦然。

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
