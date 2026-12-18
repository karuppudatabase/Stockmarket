# 📈 NSE Live Watchlist & Alert App (`karuppu`)

A lightweight, mobile-friendly Python Flask progressive web application (PWA) deployed on **Vercel** for tracking live stock prices, intraday highs/lows, daily percentage changes, corporate filings, and breaking market news for stocks listed on the **National Stock Exchange (NSE) of India**.

🌐 **Live App:** [https://vercel.app](https://vercel.app)

---

## 🎯 Why This Project Was Built
Retail investors and traders often maintain custom stock watchlists across large Excel spreadsheets (100 to 1,500+ NSE tickers) and need a fast, clutter-free dashboard to check live prices and get instant alerts on mobile or desktop without heavy brokerage terminals.

This project solves three practical challenges:
1. **Bulk Excel-to-Watchlist Tracking:** Automatically scans multi-sheet `.xlsx` / `.xls` files across any column to extract valid NSE symbols without manual entry.
2. **Serverless Speed & Scalability:** Uses `requests.Session` connection pooling, multi-threading (`ThreadPoolExecutor`), in-memory TTL caching (`PRICE_CACHE`), and chunked fetching so large watchlists load smoothly on Vercel without timeouts.
3. **Zero-Database Persistence:** Stores custom watchlists directly in the user's browser via `localStorage` (`nse_custom_syms`) for instant loading and privacy.

---

## ✨ Key Features
- **Live Auto-Refresh:** Automatically updates NSE stock prices (`₹`), Day High, Day Low, Net Change, and Percentage Change with a live countdown.
- **Unlimited Excel Import & Export:** Upload `.xlsx` or `.xls` spreadsheets to import hundreds of NSE symbols at once, or export your filtered table to `NSE_Live_Screener.xlsx`.
- **Interactive Filtering & Sorting:** Instant search bar, one-tap filters (**All**, **▲ Gainers**, **▼ Losers**), and sorting by **Symbol (A–Z)**, **Percentage Change (%)**, or **Price (₹)**.
- **24/7 WhatsApp Alerts:** Sends instant WhatsApp notifications via TextMeBot for price spikes and breaking NSE/BSE corporate events, filings, and market news.
- **PWA Installable:** Generates app icons dynamically so you can install the tracker directly on Android or desktop.
- **Built-in API Diagnostics:** Clean server-side logging accessible anytime via `/api/logs`.

---

## 🛠️ Tech Stack Summary

| Layer | Technology / Library | Purpose in Your Project |
| :--- | :--- | :--- |
| **Frontend UI** | HTML, CSS, JavaScript (`index.html`), `localStorage` | Displays live NSE stock table, filters, search, and auto-refresh countdown. |
| **PWA Support** | `manifest.json` + Python `zlib`/`struct` | Generates dark-slate & sky-blue app icons on the fly so you can install the app on mobile. |
| **Backend API** | Python 3 + Flask (`app.py`) | Routes requests, caches prices (`PRICE_CACHE`), and handles exports and alerts. |
| **Stock Data** | `yfinance` + `requests` + `csv` + `concurrent.futures` | Fetches live NSE equity prices, day high/low, and percentage gainers/losers. |
| **News & Filings** | NSE RSS + Economic Times + Moneycontrol + Livemint + Google News RSS | Pulls real-time stock-specific headlines, corporate events, and exchange filings 24/7. |
| **Excel Import/Export** | `openpyxl` | Parses uploaded `.xlsx`/`.xls` watchlists and generates `NSE_Live_Screener.xlsx`. |
| **WhatsApp Alerts** | TextMeBot REST API | Sends instant WhatsApp messages for price spikes and 24/7 breaking stock news. |
| **Logging** | Python `logging` (`logger_config.py`) | Streams clean application logs to Vercel stdout and exposes the last 100 entries via `/api/logs`. |
| **Hosting** | GitHub + Vercel | Auto-deploys `app.py` to `karuppu-peach.vercel.app` whenever code is pushed to `main`. |

---

## 📁 Project Structure
```text
karuppu/
├── app.py                 # Main Flask backend, NSE price fetcher, Excel handler & /api/logs
├── logger_config.py       # Centralized logging setup (mutes yfinance noise & buffers last 100 logs)
├── nse_alerts.py          # Fetches NSE RSS announcements & Google News RSS updates
├── news_alerts.py         # Fetches Economic Times, Moneycontrol & Livemint market news
├── events_alerts.py       # Fetches corporate events and exchange filings
├── watchlist.py           # Default watchlist symbols and symbol management helpers
├── requirements.txt       # Python dependencies (flask, yfinance, requests, openpyxl)
├── vercel.json            # Vercel Python serverless deployment configuration
├── README.md              # Project documentation
└── templates/
    └── index.html         # Responsive frontend UI & localStorage watchlist manager
```

---

## 🔍 Viewing Logs

1. **Live API Endpoint (JSON):**
   Open [https://vercel.app](https://vercel.app) in your browser to view the last 100 clean application logs (`[app]`, `[nse_alerts]`, `[news_alerts]`, etc.).

2. **Vercel Dashboard:**
   Open your project on [Vercel](https://vercel.com) → **Logs** (or **Deployments** → **Runtime Logs**) to inspect live runtime stdout logs.

### Adding Logging to Any `.py` File
```python
from logger_config import get_logger

logger = get_logger(__name__)

logger.info("Info message")
logger.warning("Warning message")
logger.error("Error message", exc_info=True)
```

---

## 🚀 How to Run Locally

1. **Clone the repository:**
   ```bash
   git clone https://github.com
   cd karuppu
   ```

2. **Install dependencies:**
   ```bash
   pip install -r requirements.txt
   ```

3. **Start the Flask server:**
   ```bash
   python app.py
   ```

4. **Open in your browser:**
   Visit `http://127.0.0.1:5000`

   # 📈 NSE Live Screener & Telegram Alert Engine (`karuppu`)

A serverless Python Flask progressive web application (PWA) deployed on **Vercel** that scans all ~2,444 active mainboard equities on the **National Stock Exchange (NSE) of India**, tracks live prices between **₹100 and ₹1,000**, runs an **8-point technical & fundamental chart analysis**, and sends real-time formatted alerts directly to **Telegram**.

🌐 **Live Production App:** [https://vercel.app](https://vercel.app)

---

## ✨ Core Features

### 1. Full NSE Mainboard Coverage (`₹100 – ₹1,000` Filter)
* **Automatic Equity Master Sync:** Downloads NSE's official `EQUITY_L.csv` daily (~2,444 active `EQ` stocks) and automatically blocks restricted/SME segments (`-ST`, `-BE`, `-SM`, `-RR`, `-BZ`, `IT`, `GC`).
* **Smart Price Filtering:** Both the web dashboard (`/api/prices`) and Telegram alert scanner (`/api/check-alerts`) filter strictly for stocks trading between **₹100.00 and ₹1,000.00**.
* **Fast Serverless Batching:** Scans **200 stocks per minute** (`BATCH_SIZE = 200`), cycling through all 2,444 NSE mainboard equities every ~13 minutes without hitting Vercel's execution timeout.

### 2. Automated 5%–7% Gain Alerts & 8-Point Chart Scorer
Whenever a stock priced between ₹100 and ₹1,000 reaches a **+5.0% to +7.0%** intraday gain, the backend evaluates **8 technical, volume, fundamental, and event conditions** before sending a Telegram alert:
1. **Near Today's High:** Checks if the current price is within `1.5%` of the session's intraday high (`High to Current` rupee & percentage difference).
2. **Intraday VWAP Support:** Verifies whether the stock is holding above its Volume-Weighted Average Price.
3. **Buy vs. Sell Volume Pressure:** Calculates green vs. red 5-minute candle volume (`Buy Vol %` vs. `Sell Vol %`).
4. **Volume Breakout:** Compares today's cumulative volume against the 4-day average session volume (`>= 1.2x`).
5. **50 & 200 DMA Trend:** Checks daily closing alignment above the 50-day and 200-day moving averages.
6. **14-Day RSI Momentum:** Flags healthy momentum (`50–72`) versus overbought (`>72`) or weak (`<50`) readings.
7. **Market Cap Check:** Verifies company size (`>= ₹500 Cr`).
8. **Clickable Corporate Event & Timestamp:** Searches company news and `yfinance` corporate actions for the latest **bonus, dividend, quarterly result, or order win**, attaching a clickable link and **IST date & time** (or Ex-Date).

* **Verdict Badges:** Automatically classifies each alert as `🟢 STRONG CHART FIT (6–8/8)`, `🟡 MODERATE CHART FIT (3–5/8)`, or `🔴 WEAK / RISKY CHART FIT (0–2/8)`.
* **Daily Deduplication:** Stores alerted symbols in `/tmp/alerted_stocks.json` so each qualifying stock alerts once per trading day.

### 3. Breaking News & Corporate Filings Feed (`/api/check-news`)
* Aggregates real-time RSS announcements from **Moneycontrol**, **Economic Times**, **Livemint**, and **Google News RSS**.
* Delivers clickable HTML headlines to Telegram and the frontend news drawer while caching sent titles in `/tmp/sent_news.json`.

### 4. Web Screener, Excel Import/Export & PWA Support
* **Bulk Excel Upload & Export:** Import custom watchlists from `.xlsx` / `.xls` spreadsheets or export live filtered results to `NSE_Live_Screener.xlsx`.
* **Installable PWA:** Dynamically generates `/icon-192.png`, `/icon-512.png`, and `/manifest.json` for mobile home-screen installation.

---

## 🛠️ Tech Stack

* **Backend:** Python 3, Flask, `yfinance`, `requests`, `openpyxl`
* **Messaging:** Telegram Bot API (`HTML` parse mode, lifetime free)
* **Frontend:** Vanilla HTML/CSS/JavaScript (`templates/index.html`) with `localStorage` persistence
* **Hosting & Scheduling:** GitHub + Vercel (`karuppu-peach.vercel.app`) + `cron-job.org`

---

## 🔑 Environment Variables (Vercel)

Configure these keys under **Vercel Project Settings → Environment Variables**:

* `TELEGRAM_BOT_TOKEN` — Your Telegram bot HTTP API token from `@BotFather`
* `TELEGRAM_CHAT_ID` — Your numeric Telegram user or group chat ID

---

## 📡 API Endpoints

* `GET /` — Live NSE ₹100–₹1,000 web screener dashboard
* `GET /api/symbols` — Returns all ~2,444 filtered NSE mainboard `EQ` tickers
* `POST /api/prices` — Fetches live 5m session quotes and filters to `₹100–₹1,000`
* `GET /api/check-alerts` — Scans the next 200-stock batch for `+5% to +7%` movers, runs the 8-point chart & event analysis, and sends Telegram alerts
* `GET /api/check-news?mins=60` — Fetches new corporate filings and market headlines and pushes clickable links to Telegram
* `GET /api/test-tg` — Sends a test message to verify Telegram Bot connectivity
* `POST /api/export` — Downloads the active screener table as `NSE_Live_Screener.xlsx`
* `GET /api/logs` — Displays the last 100 buffered runtime log entries

---

## ⏱️ Recommended Cron Schedule (`cron-job.org`)

* **Stock Breakout Scanner:** `GET https://vercel.app` — Every **1 minute** (Mon–Fri, 9:15 AM – 3:30 PM IST)
* **News & Filings Scanner:** `GET https://vercel.app` — Every **15 minutes** (Mon–Fri, 8:30 AM – 6:00 PM IST)

