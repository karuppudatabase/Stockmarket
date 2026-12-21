import base64
import csv
import io
import os
import time
import requests
import struct
import zlib
import tempfile
import openpyxl
import yfinance as yf
import json
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import timedelta
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from flask import Flask, render_template, jsonify, request, send_file, Response

from watchlist import FALLBACK_SYMBOLS
from watchlist import ALERT_WATCHLIST
from news_alerts import get_all_new_updates_messages
from nse_alerts import build_news_and_filings_alert
from logger_config import get_logger, LOG_BUFFER
from events_alerts import fetch_corporate_events_and_filings

os.makedirs("/tmp/py-yfinance", exist_ok=True)
yf.set_tz_cache_location("/tmp/py-yfinance")
logger = get_logger(__name__)
app = Flask(__name__)

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "text/csv,application/json,text/plain,*/*",
    "Referer": "https://nseindia.com",
})

ALL_SYMBOLS = []
SYM_TIME = 0
PRICE_CACHE = {}

EXCLUDED_SERIES = {"ST", "BE", "SM", "RR", "BZ", "IT", "GC"}
EXCLUDED_SUFFIXES = ("-ST", "-BE", "-SM", "-RR", "-BZ")


def get_all_nse_symbols():
    global ALL_SYMBOLS, SYM_TIME
    if ALL_SYMBOLS and time.time() - SYM_TIME < 86400:
        return ALL_SYMBOLS

    # Only fetch Mainboard Equities CSV (do NOT fetch SME_EQUITY_L.csv)
    url = "https://nsearchives." + "nseindia.com" + "/content/equities/EQUITY_L.csv"
    try:
        r = SESSION.get(url, timeout=8)
        if r.status_code == 200 and "SYMBOL" in r.text[:200]:
            reader = csv.DictReader(io.StringIO(r.text))
            syms = []
            for row in reader:
                sym = (row.get("SYMBOL") or "").strip().upper()
                ser = (row.get(" SERIES") or row.get("SERIES") or "").strip().upper()

                # Keep ONLY regular EQ stocks; block ST, BE, SM, RR
                if (
                    sym
                    and ser == "EQ"
                    and ser not in EXCLUDED_SERIES
                    and not sym.endswith(EXCLUDED_SUFFIXES)
                ):
                    syms.append(sym)

            if len(syms) > 100:
                ALL_SYMBOLS = sorted(list(set(syms)))
                SYM_TIME = time.time()
                return ALL_SYMBOLS
    except Exception:
        pass

    # Filter fallback list too just in case
    clean_fallback = [
        s.strip().upper()
        for s in FALLBACK_SYMBOLS
        if not s.strip().upper().endswith(EXCLUDED_SUFFIXES)
    ]
    return ALL_SYMBOLS or sorted(list(set(clean_fallback)))


@app.route("/")
def index():
    logger.info("Home page (index.html) loaded")
    return render_template("index.html")


@app.route("/api/logs")
def api_logs():
    return jsonify({"logs": list(reversed(LOG_BUFFER))})


@app.route("/api/symbols")
def api_symbols():
    return jsonify(get_all_nse_symbols())


@app.route("/api/prices", methods=["POST"])
def api_prices():
    symbols = [
        s.strip().upper().replace(".NS", "")
        for s in (request.json or {}).get("symbols", [])
        if s.strip()
    ]
    if not symbols:
        return jsonify([])

    now = time.time()
    results_map = {}
    to_fetch = []

    for sym in symbols:
        if sym in PRICE_CACHE and now - PRICE_CACHE[sym]["t"] < 20:
            results_map[sym] = PRICE_CACHE[sym]["d"]
        else:
            to_fetch.append(sym)

    if to_fetch:
        tickers = [f"{s}.NS" for s in to_fetch]
        try:
            # 5m intraday candles over 5d ensures latest session price & exact previous close
            df = yf.download(
                tickers,
                period="5d",
                interval="5m",
                group_by="ticker",
                threads=True,
                progress=False,
            )
            for sym in to_fetch:
                ticker = f"{sym}.NS"
                try:
                    sub = df[ticker] if len(to_fetch) > 1 else df
                    sub = sub.dropna(subset=["Close"])
                    if sub.empty:
                        raise ValueError("Empty data")

                    if sub.index.tz is None:
                        sub.index = sub.index.tz_localize("UTC").tz_convert("Asia/Kolkata")
                    else:
                        sub.index = sub.index.tz_convert("Asia/Kolkata")

                    dates = sorted(list(set(sub.index.date)))
                    latest_day = sub[sub.index.date == dates[-1]]

                    price = float(latest_day["Close"].iloc[-1])
                    day_high = float(latest_day["High"].max())
                    day_low = float(latest_day["Low"].min())

                    if len(dates) >= 2:
                        prev_day = sub[sub.index.date == dates[-2]]
                        prev = float(prev_day["Close"].iloc[-1])
                    else:
                        prev = price

                    chg = round(price - prev, 2)
                    pct = round((chg / prev) * 100, 2) if prev else 0.0

                    row = {
                        "symbol": sym,
                        "price": round(price, 2),
                        "change": chg,
                        "pct": pct,
                        "day_high": round(day_high, 2),
                        "day_low": round(day_low, 2),
                        "from_high": round(day_high - price, 2),
                        "from_low": round(price - day_low, 2),
                    }
                    PRICE_CACHE[sym] = {"t": now, "d": row}
                    results_map[sym] = row
                    continue
                except Exception:
                    pass
                results_map[sym] = {
                    "symbol": sym,
                    "price": "N/A",
                    "change": 0,
                    "pct": 0,
                    "day_high": 0,
                    "day_low": 0,
                    "from_high": 0,
                    "from_low": 0,
                }
        except Exception:
            for sym in to_fetch:
                results_map[sym] = {
                    "symbol": sym,
                    "price": "N/A",
                    "change": 0,
                    "pct": 0,
                    "day_high": 0,
                    "day_low": 0,
                    "from_high": 0,
                    "from_low": 0,
                }

    return jsonify([results_map[s] for s in symbols])


@app.route("/api/export", methods=["POST"])
def api_export():
    payload = request.get_json(silent=True) or {}
    rows = payload.get("stocks", [])

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "NSE Screener"
    ws.append(["Symbol", "Live Price (INR)", "Value Diff", "Change (%)", "Day High", "Day Low"])

    for item in rows:
        ws.append([
            item.get("symbol", ""),
            item.get("price", ""),
            item.get("change", ""),
            item.get("pct_change", ""),
            item.get("high", ""),
            item.get("low", ""),
        ])

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    return send_file(
        buf,
        as_attachment=True,
        download_name="NSE_Live_Screener.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


def make_png(size):
    # Generates a solid #0f172a dark-slate PNG with a #38bdf8 sky-blue inner square
    bg = b"\x0f\x17\x2a\xff"
    fg = b"\x38\xbd\xf8\xff"
    margin = size // 4
    rows = []
    for y in range(size):
        row = bytearray(b"\x00")
        for x in range(size):
            if margin <= x < size - margin and margin <= y < size - margin:
                row.extend(fg)
            else:
                row.extend(bg)
        rows.append(bytes(row))
    raw = b"".join(rows)

    def chunk(tag, data):
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack("!IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b"")


@app.route("/icon-192.png")
def icon_192():
    return Response(make_png(192), mimetype="image/png")


@app.route("/icon-512.png")
def icon_512():
    return Response(make_png(512), mimetype="image/png")


@app.route("/manifest.json")
def manifest():
    return jsonify({
        "id": "/",
        "name": "NSE Live Watchlist",
        "short_name": "NSE Watchlist",
        "description": "Real-time NSE & BSE stock watchlist and portfolio tracker",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#0f172a",
        "theme_color": "#0f172a",
        "orientation": "portrait",
        "icons": [
            {
                "src": "/icon-192.png",
                "sizes": "192x192",
                "type": "image/png",
                "purpose": "any"
            },
            {
                "src": "/icon-512.png",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "any maskable"
            }
        ]
    })
# ==========================================
# LIFETIME FREE TELEGRAM BOT CONFIGURATION
# ==========================================
TG_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
TELEGRAM_BOT_TOKEN = TG_BOT_TOKEN

MIN_ALERT_PCT = 5.0  # Current price must be at least +5.0%
MAX_ALERT_PCT = 7.0  # Current price must not exceed +7.0%
STOCK_CACHE_FILE = "/tmp/alerted_stocks.json"
BAD_SYMBOLS = set()


def _load_alerted_stocks():
    today_str = time.strftime("%Y-%m-%d")
    try:
        if os.path.exists(STOCK_CACHE_FILE):
            with open(STOCK_CACHE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if data.get("date") == today_str:
                    return set(data.get("symbols", []))
    except Exception:
        pass
    return set()


def _save_alerted_stocks(alerted_set):
    today_str = time.strftime("%Y-%m-%d")
    try:
        with open(STOCK_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump({"date": today_str, "symbols": list(alerted_set)}, f)
    except Exception:
        pass


def send_telegram_alert(message):
    try:
        base_url = "https://" + "api." + "telegram.org" + "/bot"
        url = f"{base_url}{TG_BOT_TOKEN}/sendMessage"
        payload = {
            "chat_id": TG_CHAT_ID,
            "text": message[:4096],
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        res = requests.post(url, data=payload, timeout=12)
        return res.json()
    except Exception as e:
        logger.error(f"Telegram alert failed: {e}")
        return {"ok": False, "error": str(e)}


# Alias so any existing calls continue to work seamlessly
send_whatsapp_alert = send_telegram_alert


@app.route("/api/test-tg", methods=["GET"])
@app.route("/api/test-wa", methods=["GET"])
def api_test_tg():
    reply = send_telegram_alert("\u2705 <b>Test Alert:</b> Python + Vercel + Telegram Bot connected!")
    return jsonify({"status": "ok", "telegram_reply": reply})

def get_latest_stock_event(sym):
    """Finds the latest corporate event/news (bonus, dividend, results, etc.) with IST date & time."""
    # 1. Check live RSS announcements first (last 24 hours)
    try:
        events, _ = fetch_corporate_events_and_filings(symbol=sym, max_age_mins=1440)
        if events:
            top = events[0]
            return True, f"{top['title']} ({top['mins_ago']}m ago)"
    except Exception:
        pass

    # 2. Fallback to Google News RSS for recent bonus, dividend, quarterly results, orders, etc.
    try:
        query = urllib.parse.quote(f"{sym} NSE (bonus OR dividend OR results OR quarter OR order OR filing)")
        rss_url = f"https://google.com{query}&hl=en-IN&gl=IN&ceid=IN:en"
        res = requests.get(rss_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=6)
        if res.status_code == 200:
            root = ET.fromstring(res.text)
            items = root.findall("./channel/item")
            parsed_items = []
            for item in items[:10]:
                title = (item.findtext("title") or "").strip()
                pub_str = (item.findtext("pubDate") or "").strip()
                if not title or not pub_str:
                    continue
                try:
                    dt_utc = parsedate_to_datetime(pub_str)
                    dt_ist = dt_utc.astimezone(timezone(timedelta(hours=5, minutes=30)))
                    parsed_items.append((dt_ist, title))
                except Exception:
                    continue

            if parsed_items:
                parsed_items.sort(key=lambda x: x[0], reverse=True)
                latest_dt, latest_title = parsed_items[0]
                formatted_time = latest_dt.strftime("%d-%b-%Y %I:%M %p IST")
                return True, f"{latest_title} [{formatted_time}]"
    except Exception:
        pass

    return False, "No recent bonus/dividend/results found"


def analyze_stock_setup(sym, latest_day_df, hist_df, current, day_high, pct_from_high):
    """Runs technical, volume, fundamental, and corporate event checks with timestamp."""
    score = 0
    checks = []

    # 1. Near Today's High Check (within 1.5% of Day High)
    if pct_from_high >= -1.5:
        score += 1
        checks.append("\u2705 Near Day High")
    else:
        checks.append(f"\u26A0\uFE0F Faded {abs(pct_from_high)}% from High")

    # 2. Intraday Buy vs Sell Volume Pressure (>= 60% Buy Vol)
    try:
        green = latest_day_df[latest_day_df["Close"] >= latest_day_df["Open"]]
        red = latest_day_df[latest_day_df["Close"] < latest_day_df["Open"]]
        buy_vol = int(green["Volume"].sum())
        sell_vol = int(red["Volume"].sum())
        total_vol = buy_vol + sell_vol
        buy_pct = round((buy_vol / total_vol) * 100) if total_vol > 0 else 0
        sell_pct = 100 - buy_pct if total_vol > 0 else 0
    except Exception:
        buy_vol, sell_vol, buy_pct, sell_pct = 0, 0, 0, 0

    if buy_pct >= 60:
        score += 1
        checks.append(f"\u2705 Strong Buy Vol ({buy_pct}%)")
    else:
        checks.append(f"\u26A0\uFE0F Mixed Vol ({buy_pct}% Buy)")

    # 3. Volume Spike vs Previous Days Average
    try:
        today_vol = float(latest_day_df["Volume"].sum())
        prev_days_vol = float(hist_df["Volume"].sum()) - today_vol
        avg_prev_vol = prev_days_vol / 4.0 if prev_days_vol > 0 else 0
        if avg_prev_vol > 0 and today_vol >= (avg_prev_vol * 1.2):
            score += 1
            checks.append("\u2705 High Volume Breakout")
        else:
            checks.append("\u26A0\uFE0F Normal Volume")
    except Exception:
        checks.append("\u26A0\uFE0F Vol N/A")

    # 4. Fundamental Size Check (Market Cap >= 500 Cr)
    try:
        info = yf.Ticker(f"{sym}.NS").fast_info
        mcap_cr = round((info.get("marketCap") or 0) / 1e7, 1)
        if mcap_cr >= 500:
            score += 1
            checks.append(f"\u2705 MCap \u20b9{mcap_cr:,} Cr")
        else:
            checks.append(f"\u26A0\uFE0F Small MCap (\u20b9{mcap_cr:,} Cr)")
    except Exception:
        checks.append("\u26A0\uFE0F MCap N/A")

    # 5. Corporate Event / Bonus / Dividend / Quarterly Results Check
    has_event, event_summary = get_latest_stock_event(sym)
    if has_event:
        score += 1
        checks.append("\u2705 Event/News Found")
    else:
        checks.append("\u2796 No Recent Event")

    if score >= 4:
        verdict = f"\U0001F7E2 <b>STRONG SETUP</b> (Score: {score}/5)"
    elif score >= 2:
        verdict = f"\U0001F7E1 <b>MODERATE SETUP</b> (Score: {score}/5)"
    else:
        verdict = f"\U0001F534 <b>WEAK / RISKY SETUP</b> (Score: {score}/5)"

    return verdict, score, checks, buy_vol, sell_vol, buy_pct, sell_pct, event_summary


BATCH_INDEX = 0
BATCH_SIZE = 100


@app.route("/api/check-alerts", methods=["GET"])
def api_check_alerts():
    try:
        all_syms = [
            s.strip().upper()
            for s in ALERT_WATCHLIST
            if not s.strip().upper().endswith(("-ST", "-BE", "-SM", "-RR", "-BZ"))
        ]

        total_batches = (len(all_syms) + BATCH_SIZE - 1) // BATCH_SIZE
        current_batch = int(time.time() // 60) % total_batches
        start = current_batch * BATCH_SIZE
        symbols = all_syms[start : start + BATCH_SIZE]

        alerted_today = _load_alerted_stocks()
        tickers = [f"{s}.NS" for s in symbols]
        triggered = []
        alert_lines = []

        df = yf.download(
            tickers,
            period="5d",
            interval="5m",
            group_by="ticker",
            threads=True,
            progress=False,
        )

        for sym in symbols:
            if sym in alerted_today:
                continue

            ticker = f"{sym}.NS"
            try:
                sub = df[ticker] if len(symbols) > 1 else df
                sub = sub.dropna(subset=["Close"])
                if sub.empty:
                    continue

                if sub.index.tz is None:
                    sub.index = sub.index.tz_localize("UTC").tz_convert("Asia/Kolkata")
                else:
                    sub.index = sub.index.tz_convert("Asia/Kolkata")

                dates = sorted(list(set(sub.index.date)))
                if len(dates) < 2:
                    continue

                latest_day = sub[sub.index.date == dates[-1]]
                prev_day = sub[sub.index.date == dates[-2]]

                prev_close = round(float(prev_day["Close"].iloc[-1]), 2)
                day_high = round(float(latest_day["High"].max()), 2)
                day_low = round(float(latest_day["Low"].min()), 2)
                current = round(float(latest_day["Close"].iloc[-1]), 2)

                if prev_close <= 0 or day_high <= 0:
                    continue

                curr_gain_pct = round(((current - prev_close) / prev_close) * 100, 2)

                if MIN_ALERT_PCT <= curr_gain_pct <= MAX_ALERT_PCT:
                    diff_from_high = round(current - day_high, 2)
                    pct_from_high = round((diff_from_high / day_high) * 100, 2)
                    sign = "+" if diff_from_high > 0 else ""

                    verdict, score, checks, buy_vol, sell_vol, buy_pct, sell_pct, event_summary = analyze_stock_setup(
                        sym, latest_day, sub, current, day_high, pct_from_high
                    )

                    alerted_today.add(sym)
                    triggered.append({
                        "symbol": sym,
                        "score": score,
                        "curr_gain_pct": curr_gain_pct,
                        "day_high": day_high,
                        "day_low": day_low,
                        "current": current,
                        "diff_from_high": diff_from_high,
                        "pct_from_high": pct_from_high,
                        "buy_vol": buy_vol,
                        "sell_vol": sell_vol,
                        "latest_event": event_summary,
                    })

                    checklist_str = " | ".join(checks)
                    alert_lines.append(
                        f"\u2022 <b>{sym}</b> (+{curr_gain_pct}% today) | Current: \u20b9{current}\n"
                        f"  Status: {verdict}\n"
                        f"  Today High: \u20b9{day_high} | Low: \u20b9{day_low}\n"
                        f"  High to Current: {sign}\u20b9{diff_from_high} ({sign}{pct_from_high}%)\n"
                        f"  Buy Vol: {buy_vol:,} ({buy_pct}%) | Sell Vol: {sell_vol:,} ({sell_pct}%)\n"
                        f"  Checks: {checklist_str}\n"
                        f"  \U0001F4C5 <b>Latest Event:</b> {event_summary}"
                    )
            except Exception:
                continue

        if alert_lines:
            _save_alerted_stocks(alerted_today)
            msg = "\U0001F6A8 <b>NSE 5%\u20137% Screener Alerts:</b>\n\n" + "\n\n".join(alert_lines)
            send_telegram_alert(msg)

        return jsonify({
            "status": "ok",
            "batch": f"{start + 1}-{start + len(symbols)} of {len(all_syms)}",
            "checked": len(symbols),
            "alerts_sent": triggered,
        })
    except Exception as err:
        return jsonify({"status": "error", "details": str(err)}), 200



@app.route("/api/check-news", methods=["GET"])
def api_check_news():
    try:
        symbol = request.args.get("symbol", "").strip().upper()
        mins = int(request.args.get("mins", 60))
        messages, updates, debug = build_news_and_filings_alert(symbol=symbol, max_age_mins=mins)

        for msg in messages:
            send_telegram_alert(msg)

        return jsonify({
            "status": "ok",
            "symbol": symbol or "NSE_MARKET",
            "window_mins": mins,
            "messages_sent": len(messages),
            "new_updates_sent": len(updates),
            "updates": updates,
            "debug": debug,
        })
    except Exception as err:
        return jsonify({"status": "error", "details": str(err)}), 200


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
