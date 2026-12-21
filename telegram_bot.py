from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, time as dt_time, timedelta, timezone
from email.utils import parsedate_to_datetime
import html
import json
import os
import time
import urllib.parse
import xml.etree.ElementTree as ET

from logger_config import get_logger
import requests
from stock_fetcher import get_all_nse_symbols
import yfinance as yf

logger = get_logger(__name__)

TG_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

IST = timezone(timedelta(hours=5, minutes=30))

# Price & 5% - 7% Gain Thresholds
MIN_PRICE = 100.0
MAX_PRICE = 1000.0
MIN_ALERT_PCT = 5.0
MAX_ALERT_PCT = 7.0

# Core Technical Thresholds
MAX_HIGH_DIST_PCT = 1.0
MAX_VWAP_STRETCH = 2.5
MIN_BUY_VOL_PCT = 65  # High Buy Volume (>=65%), Low Sell Volume (<=35%)
MIN_RSI = 52.0
MAX_RSI = 78.0
MAX_52W_HIGH_DIST_PCT = 12.0
MIN_SCORE_TO_ALERT = 7

# Full 1-Cycle Per Minute Settings (scans all ~2,458 NSE stocks inside 1 cron hit)
FAST_BATCH_SIZE = 500      # 25 parallel Spark calls x 20 symbols = 500 stocks in ~0.35s
MAX_RUNTIME_SEC = 8.5      # Safety guard for Vercel Hobby (10s); increase to 45.0 if Pro
STATE_FILE = "/tmp/nse_continuous_queue.json"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        " (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/plain,*/*",
}


def _load_local_state():
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if data.get("date") == today_str:
                    return data
        except Exception:
            pass
    return {
        "date": today_str,
        "offset": 0,
        "total_checked_today": 0,
        "cycle": 1,
        "queue": [],
    }


def _save_local_state(state):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f)
    except Exception as e:
        logger.error(f"State save error: {e}")


def _tg_api(method, payload=None):
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        return None
    try:
        base_url = "https://" + "api." + "telegram.org" + "/bot"
        url = f"{base_url}{TG_BOT_TOKEN}/{method}"
        res = requests.post(url, json=payload or {}, timeout=4)
        if res.status_code == 200:
            return res.json().get("result")
    except Exception as e:
        logger.error(f"Telegram {method} error: {e}")
    return None


def _get_state_from_telegram():
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    symbols = []
    seen = set()
    pinned_offset = None
    pinned_total_checked = None
    pinned_cycle = None

    chat_info = _tg_api("getChat", {"chat_id": TG_CHAT_ID})
    if chat_info is None:
        return None, None, None, None, None

    pinned = chat_info.get("pinned_message") or {}
    pinned_text = pinned.get("text") or ""
    pinned_id = pinned.get("message_id") if "ALERTED_" in pinned_text else None

    if f"ALERTED_{today_str}:" in pinned_text:
        after_tag = pinned_text.split(f"ALERTED_{today_str}:", 1)[1].strip()
        sym_part = after_tag
        if "| CURSOR:" in after_tag:
            sym_part, rest = after_tag.split("| CURSOR:", 1)
            try:
                pinned_offset = int(rest.strip().split()[0])
            except Exception:
                pinned_offset = None
            if "| CHECKED:" in rest:
                try:
                    pinned_total_checked = int(rest.split("| CHECKED:", 1)[1].strip().split()[0])
                except Exception:
                    pinned_total_checked = None
            if "| CYCLE:" in rest:
                try:
                    pinned_cycle = int(rest.split("| CYCLE:", 1)[1].strip().split()[0])
                except Exception:
                    pinned_cycle = None

        sym_part = sym_part.strip()
        if sym_part and sym_part != "None":
            for tok in sym_part.split(","):
                clean = tok.strip().upper()
                if clean and clean not in seen:
                    seen.add(clean)
                    symbols.append(clean)

    return symbols, pinned_id, pinned_offset, pinned_total_checked, pinned_cycle


def _sync_state_to_telegram(symbols_list, offset, total_checked_today, cycle, pinned_id=None):
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    ordered_syms = list(dict.fromkeys(symbols_list))
    joined = ", ".join(ordered_syms) if ordered_syms else "None"
    tracker_text = (
        f"📋 ALERTED_{today_str}: {joined} | CURSOR: {offset} | CHECKED: {total_checked_today} | CYCLE: {cycle}"
    )

    if pinned_id:
        _tg_api(
            "editMessageText",
            {
                "chat_id": TG_CHAT_ID,
                "message_id": pinned_id,
                "text": tracker_text[:4096],
            },
        )
    else:
        sent = _tg_api(
            "sendMessage",
            {
                "chat_id": TG_CHAT_ID,
                "text": tracker_text[:4096],
                "disable_notification": True,
            },
        )
        if sent and sent.get("message_id"):
            _tg_api(
                "pinChatMessage",
                {
                    "chat_id": TG_CHAT_ID,
                    "message_id": sent["message_id"],
                    "disable_notification": True,
                },
            )


def send_telegram_alert(message):
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        logger.error("Telegram credentials missing")
        return False
    res = _tg_api(
        "sendMessage",
        {
            "chat_id": TG_CHAT_ID,
            "text": message[:4096],
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
    )
    return bool(res)


def _flush_queue_one_by_one(queue, alerted_list, nifty_banner, start_time):
    sent_items = []
    remaining = list(queue)

    while remaining:
        if (time.time() - start_time) > (MAX_RUNTIME_SEC + 1.0):
            break

        item = remaining[0]
        rem_after_this = len(remaining) - 1
        alert_num = item.get("alert_num") or len(alerted_list)

        header = (
            f"🎯 <b>All-NSE Live Alert (#{alert_num} Today | Remaining in Queue: {rem_after_this})</b>\n"
            f"{nifty_banner}\n\n"
        )
        full_msg = header + item["body"]

        ok = send_telegram_alert(full_msg)
        if ok:
            sent_items.append(
                {
                    "symbol": item["symbol"],
                    "price": item["price"],
                    "pct": item["pct"],
                    "score": item["score"],
                }
            )
            remaining.pop(0)
            time.sleep(0.2)
        else:
            break

    return sent_items, remaining


def _fast_fetch_batch_quotes(symbols):
    """
    High-speed Stage 1 quote fetcher: fetches 500 NSE stocks in ~0.35s
    so all ~2,458 NSE stocks finish a full cycle in a single 1-minute cron slot.
    """
    results = {}
    sub_groups = [symbols[i : i + 20] for i in range(0, len(symbols), 20)]

    def _fetch_spark_group(grp):
        local_map = {}
        joined = ",".join(f"{s}.NS" for s in grp)
        url = f"https://query1.finance.yahoo.com/v8/finance/spark?symbols={joined}&range=2d&interval=1d"
        try:
            r = requests.get(url, headers=HEADERS, timeout=2.0)
            if r.status_code == 200:
                payload = r.json()
                for s in grp:
                    tkr_key = f"{s}.NS"
                    node = payload.get(tkr_key) or {}
                    closes = [c for c in (node.get("close") or []) if c is not None]
                    if len(closes) >= 2:
                        prev_c = float(closes[-2])
                        curr_c = float(closes[-1])
                        if prev_c > 0:
                            pct = round(((curr_c - prev_c) / prev_c) * 100, 2)
                            local_map[s] = {"price": curr_c, "prev": prev_c, "pct": pct}
                    elif len(closes) == 1 and node.get("chartPreviousClose"):
                        prev_c = float(node["chartPreviousClose"])
                        curr_c = float(closes[-1])
                        if prev_c > 0:
                            pct = round(((curr_c - prev_c) / prev_c) * 100, 2)
                            local_map[s] = {"price": curr_c, "prev": prev_c, "pct": pct}
        except Exception:
            pass
        return local_map

    with ThreadPoolExecutor(max_workers=20) as pool:
        futures = [pool.submit(_fetch_spark_group, g) for g in sub_groups]
        for fut in as_completed(futures, timeout=3.0):
            try:
                results.update(fut.result())
            except Exception:
                pass

    return results


def _get_nifty_regime():
    try:
        url = "https://query1.finance.yahoo.com/v8/finance/chart/%5ENSEI?range=2d&interval=1d"
        r = requests.get(url, headers=HEADERS, timeout=2.0)
        if r.status_code == 200:
            res = r.json()["chart"]["result"][0]
            closes = [c for c in res["indicators"]["quote"][0]["close"] if c is not None]
            if len(closes) >= 2:
                prev_c = float(closes[-2])
                curr_c = float(closes[-1])
                pct = round(((curr_c - prev_c) / prev_c) * 100, 2) if prev_c else 0.0
                is_healthy = pct >= -0.50
                tag = (
                    f"🟢 Nifty 50: {curr_c:,.1f} ({pct:+.2f}%)"
                    if is_healthy
                    else f"🔴 Nifty 50 Weak: {curr_c:,.1f} ({pct:+.2f}%)"
                )
                return is_healthy, tag
    except Exception:
        pass
    return True, "🟡 Nifty 50: Neutral"


def _get_nse_listing_summary(tkr, current_price):
    try:
        max_hist = tkr.history(period="max", interval="1mo")
        valid_hist = max_hist[(max_hist["Open"] > 0) | (max_hist["Close"] > 0)]
        if not valid_hist.empty:
            first_row = valid_hist.iloc[0]
            list_date = valid_hist.index[0].strftime("%b %Y")
            init_price = (
                float(first_row["Open"])
                if first_row["Open"] > 0
                else float(first_row["Close"])
            )
            init_price = round(init_price, 2)

            all_time_top = round(
                max(float(valid_hist["High"].max()), float(current_price)), 2
            )
            rise_pct = (
                round(((all_time_top - init_price) / init_price) * 100, 1)
                if init_price > 0
                else 0.0
            )

            down_rs = round(all_time_top - current_price, 2)
            down_pct = (
                round((down_rs / all_time_top) * 100, 1)
                if all_time_top > 0
                else 0.0
            )

            if down_rs > 0:
                down_str = f"📉 Down ₹{down_rs:,.2f} (-{down_pct}%) from Top"
            else:
                down_str = "🔥 At All-Time Top!"

            return (
                f"🏛️ NSE Listed ({list_date}): ₹{init_price:,.2f} | "
                f"All-Time Top: ₹{all_time_top:,.2f} (+{rise_pct}%)\n"
                f"  📍 Live: ₹{current_price:,.2f} | {down_str}"
            )
    except Exception:
        pass
    return f"🏛️ NSE Listed: N/A | 📍 Live: ₹{current_price:,.2f}"


def _fetch_latest_company_event(sym):
    query = urllib.parse.quote(
        f'"{sym}" NSE share OR stock OR results OR order when:7d'
    )
    rss_host = "https://news." + "google.com" + "/rss/search?q="
    url = f"{rss_host}{query}&hl=en-IN&gl=IN&ceid=IN:en"
    nse_host = "https://www." + "nseindia.com" + "/get-quotes/equity?symbol="
    nse_url = f"{nse_host}{urllib.parse.quote(sym)}"
    try:
        res = requests.get(url, headers=HEADERS, timeout=2.0)
        if res.status_code == 200:
            root = ET.fromstring(res.text)
            for item in root.findall("./channel/item")[:4]:
                raw_title = (item.findtext("title") or "").strip()
                raw_link = (item.findtext("link") or "").strip()
                pub_str = (item.findtext("pubDate") or "").strip()

                low_title = raw_title.lower()
                if any(
                    junk in low_title
                    for junk in [
                        "interactive stock chart",
                        "quote - yahoo",
                        "stock price, news, quote",
                        "stock splits history",
                    ]
                ):
                    continue

                title = raw_title
                if " - " in raw_title:
                    parts = raw_title.rsplit(" - ", 1)
                    title = f"{parts[0]} ({parts[1]})"

                ts_ist = ""
                if pub_str:
                    dt_utc = parsedate_to_datetime(pub_str)
                    dt_ist = datetime.fromtimestamp(
                        dt_utc.timestamp() + 19800, tz=timezone.utc
                    )
                    ts_ist = dt_ist.strftime("%d-%b-%Y %I:%M %p IST")

                if title:
                    safe_title = html.escape(title)
                    target_url = raw_link if raw_link.startswith("http") else nse_url
                    safe_link = html.escape(target_url, quote=True)
                    linked = f'<a href="{safe_link}">{safe_title}</a>'
                    if ts_ist:
                        formatted = f'{linked} [{ts_ist}] • <a href="{nse_url}">NSE Quote</a>'
                    else:
                        formatted = f'{linked} • <a href="{nse_url}">NSE Quote</a>'
                    return True, formatted
    except Exception:
        pass

    return False, f'<a href="{nse_url}">View {html.escape(sym)} Corporate Filings on NSE</a>'


def _calc_wilder_rsi(closes, period=14):
    delta = closes.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    rs = avg_gain / avg_loss
    return round(float((100 - (100 / (1 + rs))).iloc[-1]), 1)


def _analyze_candidate_full(
    sym, nifty_healthy, is_opening_window
):
    """Stage 2 deep check on a 5%-7% mover: fetches 1m intraday + 1y daily only for candidate stocks."""
    tkr = yf.Ticker(f"{sym}.NS")
    sub = tkr.history(period="2d", interval="1m")
    if sub.empty or "Close" not in sub:
        return None
    sub = sub.dropna(subset=["Close"])
    if sub.empty:
        return None

    if sub.index.tz is None:
        sub.index = sub.index.tz_localize("UTC").tz_convert("Asia/Kolkata")
    else:
        sub.index = sub.index.tz_convert("Asia/Kolkata")

    dates = sorted(list(set(sub.index.date)))
    if len(dates) < 2:
        return None

    latest_day = sub[sub.index.date == dates[-1]]
    prev_day = sub[sub.index.date == dates[-2]]

    price = round(float(latest_day["Close"].iloc[-1]), 2)
    if not (MIN_PRICE <= price <= MAX_PRICE):
        return None

    prev_close = float(prev_day["Close"].iloc[-1])
    pct_today = round(((price - prev_close) / prev_close) * 100, 2) if prev_close else 0.0
    if not (MIN_ALERT_PCT <= pct_today <= MAX_ALERT_PCT):
        return None

    day_high = round(float(latest_day["High"].max()), 2)
    day_low = round(float(latest_day["Low"].min()), 2)

    score = 0
    checks = []

    # 1. MANDATORY: Near Day High (within 1.0%)
    diff_rs = round(price - day_high, 2)
    diff_pct = round(((price - day_high) / day_high) * 100, 2) if day_high else 0.0
    if abs(diff_pct) > MAX_HIGH_DIST_PCT:
        return None
    score += 1
    checks.append(f"    ✅ Near Day High ({diff_pct}%)")

    day_range = day_high - day_low
    pos_in_range = ((price - day_low) / day_range * 100) if day_range > 0 else 100.0
    high_hint = "🟢 HIGH" if pos_in_range >= 75 else "🟢"
    low_hint = "🔴 LOW" if pos_in_range <= 25 else "🔴"

    # 2. MANDATORY: VWAP Support (Price >= VWAP)
    typical = (latest_day["High"] + latest_day["Low"] + latest_day["Close"]) / 3.0
    tot_vol = float(latest_day["Volume"].sum())
    vwap = (
        round(float((typical * latest_day["Volume"]).sum() / tot_vol), 2)
        if tot_vol > 0
        else price
    )
    vwap_stretch = round(((price - vwap) / vwap) * 100, 2) if vwap > 0 else 0.0

    if vwap_stretch < 0:
        return None
    if vwap_stretch <= MAX_VWAP_STRETCH:
        score += 1
        checks.append(f"    ✅ Healthy VWAP Support (₹{vwap} | +{vwap_stretch}%)")
    else:
        checks.append(f"    ⚠️ Above VWAP (+{vwap_stretch}% | ₹{vwap})")

    # 3. MANDATORY: Strong Buy Volume (HIGH) & Low Sell Volume (LOW)
    green_candles = latest_day[latest_day["Close"] >= latest_day["Open"]]
    red_candles = latest_day[latest_day["Close"] < latest_day["Open"]]

    green_vol = float(green_candles["Volume"].sum())
    red_vol = float(red_candles["Volume"].sum())
    buy_val_cr = round(
        float((green_candles["Close"] * green_candles["Volume"]).sum()) / 1e7, 2
    )
    sell_val_cr = round(
        float((red_candles["Close"] * red_candles["Volume"]).sum()) / 1e7, 2
    )
    total_turnover_cr = round(buy_val_cr + sell_val_cr, 2)

    combined_vol = green_vol + red_vol
    buy_pct = int(round((green_vol / combined_vol) * 100)) if combined_vol > 0 else 50
    sell_pct = 100 - buy_pct

    if buy_pct < MIN_BUY_VOL_PCT or green_vol <= red_vol:
        return None

    buy_hint = "🟢 HIGH"
    sell_hint = "🔴 LOW"

    if total_turnover_cr >= 1.0:
        score += 1
        checks.append(f"    ✅ Strong Buy Vol ({buy_pct}% Buy | ₹{buy_val_cr} Cr)")
    else:
        checks.append(
            f"    ⚠️ Vol/Liquidity ({buy_pct}% Buy | Total ₹{total_turnover_cr} Cr)"
        )

    # 4. Volume Breakout + Opening Noise Guard
    prev_vols = [
        float(sub[sub.index.date == d]["Volume"].sum()) for d in dates[:-1]
    ]
    avg_prev_vol = (sum(prev_vols) / len(prev_vols)) if prev_vols else 0
    rvol = round(tot_vol / avg_prev_vol, 1) if avg_prev_vol > 0 else 1.0
    req_rvol = 2.5 if is_opening_window else 1.5

    if rvol >= req_rvol:
        score += 1
        checks.append(f"    ✅ Volume Breakout ({rvol}x Avg | Min {req_rvol}x)")
    else:
        checks.append(f"    ⚠️ Low/Opening Vol ({rvol}x Avg | Need {req_rvol}x)")

    hist = tkr.history(period="1y", interval="1d")
    closes = hist["Close"].dropna() if not hist.empty else None

    # 5. MANDATORY: Above 50 & 200 DMA
    if closes is None or len(closes) < 50:
        return None
    dma50 = float(closes.tail(50).mean())
    dma200 = float(closes.tail(200).mean()) if len(closes) >= 200 else dma50
    if not (price > dma50 and price > dma200):
        return None
    score += 1
    checks.append("    ✅ Above 50 & 200 DMA")

    # 6. 14-Day Wilder RSI Momentum
    if len(closes) >= 15:
        rsi = _calc_wilder_rsi(closes, 14)
        if MIN_RSI <= rsi <= MAX_RSI:
            score += 1
            checks.append(f"    ✅ Healthy RSI ({rsi})")
        elif rsi > MAX_RSI:
            return None
        else:
            checks.append(f"    ⚠️ Weak RSI ({rsi})")
    else:
        checks.append("    ⚠️ RSI Unavailable")

    # 7. Market Cap Check (>= ₹500 Cr)
    try:
        mcap_raw = getattr(tkr.fast_info, "market_cap", 0) or 0
        mcap_cr = round(mcap_raw / 1e7, 1)
    except Exception:
        mcap_cr = 0
    if mcap_cr >= 500:
        score += 1
        checks.append(f"    ✅ MCap ₹{mcap_cr:,.1f} Cr")
    else:
        checks.append(f"    ⚠️ Small MCap (₹{mcap_cr:,.1f} Cr)")

    # 8. 52-Week High Proximity
    if not hist.empty and "High" in hist:
        high_52w = float(hist["High"].max())
        dist_52w = (
            round(((high_52w - price) / high_52w) * 100, 1)
            if high_52w > 0
            else 99.0
        )
        if dist_52w <= MAX_52W_HIGH_DIST_PCT:
            score += 1
            checks.append(f"    ✅ Near 52W High (₹{high_52w:,.1f} | -{dist_52w}%)")
        else:
            checks.append(f"    ⚠️ Below 52W High (-{dist_52w}% resistance)")
    else:
        checks.append("    ⚠️ 52W High Unavailable")

    # 9. Multi-Day Accumulation & Nifty 50 Regime
    multi_day_ok = False
    if not hist.empty and len(hist) >= 3:
        prev_day_high = float(hist["High"].iloc[-2])
        if price > prev_day_high:
            multi_day_ok = True
    if multi_day_ok and nifty_healthy:
        score += 1
        checks.append("    ✅ Prev-Day High Breakout + Healthy Nifty")
    elif multi_day_ok:
        checks.append("    ⚠️ Prev-Day High Breakout (Nifty Weak)")
    else:
        checks.append("    ⚠️ Inside Prior Day Range")

    # 10. Real Corporate Event / News Catalyst
    has_real_news, event_str = _fetch_latest_company_event(sym)
    if has_real_news:
        score += 1
        checks.append("    ✅ Real News Catalyst Found")
    else:
        checks.append("    ⚠️ No Recent News Headline")

    if score < MIN_SCORE_TO_ALERT:
        return None

    listing_summary = _get_nse_listing_summary(tkr, price)
    verdict = f"🟢 STRONG EARLY BREAKOUT (Score: {score}/10)"
    sl_price = round(vwap * 0.995, 2)
    sl_risk_pct = round(((price - sl_price) / price) * 100, 2)

    body = (
        f"• <b>{sym}</b> (+{pct_today}% today) | Current: ₹{price}\n"
        f"  {listing_summary}\n"
        f"  Chart Fit: {verdict}\n"
        f"  {high_hint} Today High: ₹{day_high} | {low_hint} Today Low: ₹{day_low}\n"
        f"  High to Current: ₹{diff_rs} ({diff_pct}%) | 🛡️ SL Ref: ₹{sl_price} (-{sl_risk_pct}%)\n"
        f"  {buy_hint} Buy Vol: {int(green_vol):,} ({buy_pct}%) | Val: ₹{buy_val_cr} Cr\n"
        f"  {sell_hint} Sell Vol: {int(red_vol):,} ({sell_pct}%) | Val: ₹{sell_val_cr} Cr\n"
        "  Chart Analysis:\n"
        + "\n".join(checks)
        + f"\n  📅 Latest Event: {event_str}"
    )
    return score, price, pct_today, body


def run_price_gain_scanner():
    start_time = time.time()
    now_ist = datetime.now(IST)

    all_syms = get_all_nse_symbols()
    total_stocks = len(all_syms)
    if total_stocks == 0:
        return {"status": "error", "reason": "No NSE symbols fetched."}

    state = _load_local_state()
    alerted_list, pinned_id, pinned_offset, pinned_checked, pinned_cycle = _get_state_from_telegram()
    if alerted_list is None:
        alerted_list = []

    current_idx = state.get("offset", 0)
    if (
        pinned_offset is not None
        and pinned_offset > current_idx
        and pinned_offset < total_stocks
    ):
        current_idx = pinned_offset
    if current_idx >= total_stocks:
        current_idx = 0

    cycle_num = max(state.get("cycle", 1), pinned_cycle or 1)
    total_checked_today = max(
        state.get("total_checked_today", 0),
        pinned_checked or 0,
        current_idx,
    )

    scan_started_at = current_idx
    already_alerted = set(alerted_list)

    is_opening_window = dt_time(9, 15) <= now_ist.time() < dt_time(9, 30)
    nifty_healthy, nifty_banner = _get_nifty_regime()

    # Step 1: Flush any pending queued matches to Telegram ONE BY ONE first
    sent_now, state["queue"] = _flush_queue_one_by_one(
        state.get("queue", []), alerted_list, nifty_banner, start_time
    )

    newly_matched = []

    # Step 2: High-speed parallel Spark scan (500 stocks/batch in ~0.35s) to complete 1 full cycle inside 1 minute
    while current_idx < total_stocks and (time.time() - start_time) < MAX_RUNTIME_SEC:
        chunk_end = min(current_idx + FAST_BATCH_SIZE, total_stocks)
        symbols = all_syms[current_idx:chunk_end]

        quotes_map = _fast_fetch_batch_quotes(symbols)

        for sym in symbols:
            if (time.time() - start_time) >= MAX_RUNTIME_SEC:
                break

            current_idx += 1

            if sym in already_alerted:
                continue

            q = quotes_map.get(sym)
            if not q:
                continue

            curr_c = q["price"]
            pct = q["pct"]
            if not (MIN_PRICE <= curr_c <= MAX_PRICE):
                continue
            if not (MIN_ALERT_PCT <= pct <= MAX_ALERT_PCT):
                continue

            # Stage 2: Deep 1-minute + 10-point technical check ONLY on 5%-7% movers
            try:
                res = _analyze_candidate_full(sym, nifty_healthy, is_opening_window)
                if res:
                    score, exact_price, exact_pct, body = res
                    already_alerted.add(sym)
                    alerted_list.append(sym)
                    alert_num = len(alerted_list)

                    match_entry = {
                        "alert_num": alert_num,
                        "symbol": sym,
                        "price": exact_price,
                        "pct": exact_pct,
                        "score": score,
                        "body": body,
                    }
                    state["queue"].append(match_entry)
                    newly_matched.append(
                        {
                            "alert_num": alert_num,
                            "symbol": sym,
                            "price": exact_price,
                            "pct": exact_pct,
                            "score": score,
                        }
                    )

                    # Immediately send ONE BY ONE to Telegram
                    just_sent, state["queue"] = _flush_queue_one_by_one(
                        state["queue"], alerted_list, nifty_banner, start_time
                    )
                    sent_now.extend(just_sent)
            except Exception:
                continue

    # Step 3: Wrap around to 0 when all 2,458 NSE stocks finish a full cycle
    cycle_completed = False
    if current_idx >= total_stocks:
        next_offset = 0
        remaining_to_fetch = 0
        cycle_completed = True
        cycle_num += 1
    else:
        next_offset = current_idx
        remaining_to_fetch = total_stocks - current_idx

    checked_this_run = current_idx - scan_started_at
    total_checked_today += checked_this_run
    elapsed_sec = round(time.time() - start_time, 2)
    last_checked_symbol = all_syms[current_idx - 1] if current_idx > 0 else None

    state["offset"] = next_offset
    state["total_checked_today"] = total_checked_today
    state["cycle"] = cycle_num
    _save_local_state(state)
    _sync_state_to_telegram(
        alerted_list, next_offset, total_checked_today, cycle_num, pinned_id=pinned_id
    )

    return {
        "status": "ok",
        "time_ist": now_ist.strftime("%H:%M:%S"),
        "elapsed_seconds": elapsed_sec,
        "nifty": nifty_banner,
        "cycle": cycle_num,
        "cycle_completed": cycle_completed,
        "scanned_range": f"{scan_started_at} -> {current_idx} of {total_stocks}",
        "checked_this_run": checked_this_run,
        "last_check": current_idx,
        "last_checked_symbol": last_checked_symbol,
        "remaining_to_fetch": remaining_to_fetch,
        "total_nse_stocks": total_stocks,
        "total_checked_today": total_checked_today,
        "next_cron_start_index": next_offset,
        "matched_in_this_run": newly_matched,
        "telegram_sent_one_by_one": sent_now,
        "pending_queue": [
            {"symbol": q["symbol"], "price": q["price"], "pct": q["pct"]}
            for q in state["queue"]
        ],
        "total_alerted_today": len(alerted_list),
    }
