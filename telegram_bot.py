from datetime import datetime, time as dt_time, timedelta, timezone
from email.utils import parsedate_to_datetime
import html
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

# Price & 5% - 20% Gain Thresholds
MIN_PRICE = 100.0
MAX_PRICE = 1000.0
MIN_ALERT_PCT = 5.0
MAX_ALERT_PCT = 20.0

# Core Technical Thresholds
MAX_HIGH_DIST_PCT = 1.0
MAX_VWAP_STRETCH = 2.0
MIN_BUY_VOL_PCT = 65
MIN_RSI = 52.0
MAX_RSI = 78.0
MAX_52W_HIGH_DIST_PCT = 12.0
MIN_SCORE_TO_ALERT = 7

# Vercel Hobby 10s Timeout Protection
CHUNK_SIZE = 350
MAX_RUNTIME_SEC = 6.5

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        " (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
}


def _tg_api(method, payload=None):
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        return None
    try:
        base_url = "https://" + "api." + "telegram.org" + "/bot"
        url = f"{base_url}{TG_BOT_TOKEN}/{method}"
        res = requests.post(url, json=payload or {}, timeout=6)
        if res.status_code == 200:
            return res.json().get("result")
    except Exception as e:
        logger.error(f"Telegram {method} error: {e}")
    return None


def _get_scanner_state_from_telegram():
    """Reads today's ALERTED list, pending QUEUE, and scan CURSOR from the pinned Telegram message."""
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    alerted = []
    queue = []
    cursor = 0

    chat_info = _tg_api("getChat", {"chat_id": TG_CHAT_ID})
    if chat_info is None:
        return None, None, 0, None

    pinned = chat_info.get("pinned_message") or {}
    pinned_text = pinned.get("text") or ""
    pinned_id = pinned.get("message_id") if "ALERTED_" in pinned_text else None

    if f"ALERTED_{today_str}:" in pinned_text:
        body = pinned_text.split(f"ALERTED_{today_str}:", 1)[1]
        if "CURSOR:" in body:
            body, cursor_part = body.split("CURSOR:", 1)
            try:
                cursor = int(cursor_part.strip().split()[0])
            except Exception:
                cursor = 0

        if "QUEUE:" in body:
            alerted_part, queue_part = body.split("QUEUE:", 1)
        else:
            alerted_part, queue_part = body, ""

        for tok in alerted_part.strip().split(","):
            clean = tok.strip().upper()
            if clean and clean != "NONE" and clean not in alerted:
                alerted.append(clean)

        for tok in queue_part.strip().split(","):
            clean = tok.strip().upper()
            if clean and clean != "NONE" and clean not in alerted and clean not in queue:
                queue.append(clean)

    return alerted, queue, cursor, pinned_id


def _sync_scanner_state_to_telegram(alerted_list, queue_list, cursor, pinned_id=None):
    """Saves ALERTED stocks, remaining QUEUE, and scan CURSOR to the pinned Telegram message."""
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    ordered_alerted = list(dict.fromkeys(alerted_list))
    ordered_queue = [s for s in dict.fromkeys(queue_list) if s not in ordered_alerted]

    alerted_str = ", ".join(ordered_alerted) if ordered_alerted else "None"
    queue_str = ", ".join(ordered_queue) if ordered_queue else "None"
    tracker_text = f"📋 ALERTED_{today_str}: {alerted_str}\nQUEUE: {queue_str}\nCURSOR: {cursor}"

    if pinned_id:
        res = _tg_api(
            "editMessageText",
            {"chat_id": TG_CHAT_ID, "message_id": pinned_id, "text": tracker_text[:4096]},
        )
        if res:
            return

    sent = _tg_api(
        "sendMessage",
        {"chat_id": TG_CHAT_ID, "text": tracker_text[:4096], "disable_notification": True},
    )
    if sent and sent.get("message_id"):
        _tg_api(
            "pinChatMessage",
            {"chat_id": TG_CHAT_ID, "message_id": sent["message_id"], "disable_notification": True},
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


def _get_nifty_regime():
    try:
        nifty = yf.Ticker("^NSEI").history(period="2d", interval="1d")
        if len(nifty) >= 2:
            prev_c = float(nifty["Close"].iloc[-2])
            curr_c = float(nifty["Close"].iloc[-1])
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
            init_price = round(
                float(first_row["Open"]) if first_row["Open"] > 0 else float(first_row["Close"]), 2
            )
            all_time_top = round(max(float(valid_hist["High"].max()), float(current_price)), 2)
            rise_pct = round(((all_time_top - init_price) / init_price) * 100, 1) if init_price > 0 else 0.0
            down_rs = round(all_time_top - current_price, 2)
            down_pct = round((down_rs / all_time_top) * 100, 1) if all_time_top > 0 else 0.0
            down_str = (
                f"📉 Down ₹{down_rs:,.2f} (-{down_pct}%) from Top"
                if down_rs > 0
                else "🔥 At All-Time Top!"
            )
            return (
                f"🏛️ NSE Listed ({list_date}): ₹{init_price:,.2f} | All-Time Top: ₹{all_time_top:,.2f} (+{rise_pct}%)\n"
                f"  📍 Live: ₹{current_price:,.2f} | {down_str}"
            )
    except Exception:
        pass
    return f"🏛️ NSE Listed: N/A | 📍 Live: ₹{current_price:,.2f}"


def _fetch_latest_company_event(sym):
    query = urllib.parse.quote(f'"{sym}" NSE share OR stock OR results OR order when:7d')
    rss_host = "https://news." + "google.com" + "/rss/search?q="
    url = f"{rss_host}{query}&hl=en-IN&gl=IN&ceid=IN:en"
    nse_host = "https://www." + "nseindia.com" + "/get-quotes/equity?symbol="
    nse_url = f"{nse_host}{urllib.parse.quote(sym)}"
    try:
        res = requests.get(url, headers=HEADERS, timeout=4)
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
                    dt_ist = datetime.fromtimestamp(dt_utc.timestamp() + 19800, tz=timezone.utc)
                    ts_ist = dt_ist.strftime("%d-%b-%Y %I:%M %p IST")

                if title:
                    safe_title = html.escape(title)
                    target_url = raw_link if raw_link.startswith("http") else nse_url
                    safe_link = html.escape(target_url, quote=True)
                    linked = f'<a href="{safe_link}">{safe_title}</a>'
                    formatted = (
                        f'{linked} [{ts_ist}] • <a href="{nse_url}">NSE Quote</a>'
                        if ts_ist
                        else f'{linked} • <a href="{nse_url}">NSE Quote</a>'
                    )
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


def _analyze_chart_10_points(sym, sub, dates, price, day_high, day_low, nifty_healthy, is_opening_window):
    score = 0
    checks = []
    latest_day = sub[sub.index.date == dates[-1]]

    # 1. MANDATORY: Near Today's High (within 1.0%)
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

    # 2. MANDATORY: Intraday VWAP Support (Price >= VWAP)
    typical = (latest_day["High"] + latest_day["Low"] + latest_day["Close"]) / 3.0
    tot_vol = float(latest_day["Volume"].sum())
    vwap = round(float((typical * latest_day["Volume"]).sum() / tot_vol), 2) if tot_vol > 0 else price
    vwap_stretch = round(((price - vwap) / vwap) * 100, 2) if vwap > 0 else 0.0

    if vwap_stretch < 0:
        return None
    if vwap_stretch <= MAX_VWAP_STRETCH:
        score += 1
        checks.append(f"    ✅ Healthy VWAP Support (₹{vwap} | +{vwap_stretch}%)")
    else:
        checks.append(f"    ⚠️ Above VWAP (+{vwap_stretch}% | ₹{vwap})")

    # 3. MANDATORY: Strong Buy Volume (>= 65%) & Low Sell Volume (<= 35%)
    green_candles = latest_day[latest_day["Close"] >= latest_day["Open"]]
    red_candles = latest_day[latest_day["Close"] < latest_day["Open"]]

    green_vol = float(green_candles["Volume"].sum())
    red_vol = float(red_candles["Volume"].sum())
    buy_val_cr = round(float((green_candles["Close"] * green_candles["Volume"]).sum()) / 1e7, 2)
    sell_val_cr = round(float((red_candles["Close"] * red_candles["Volume"]).sum()) / 1e7, 2)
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
        checks.append(f"    ⚠️ Vol/Liquidity ({buy_pct}% Buy | Total ₹{total_turnover_cr} Cr)")

    # 4. Volume Breakout + Opening Noise Guard
    prev_vols = [float(sub[sub.index.date == d]["Volume"].sum()) for d in dates[:-1]]
    avg_prev_vol = (sum(prev_vols) / len(prev_vols)) if prev_vols else 0
    rvol = round(tot_vol / avg_prev_vol, 1) if avg_prev_vol > 0 else 1.0
    req_rvol = 2.5 if is_opening_window else 1.5

    if rvol >= req_rvol:
        score += 1
        checks.append(f"    ✅ Volume Breakout ({rvol}x Avg | Min {req_rvol}x)")
    else:
        checks.append(f"    ⚠️ Low/Opening Vol ({rvol}x Avg | Need {req_rvol}x)")

    tkr = yf.Ticker(f"{sym}.NS")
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
        dist_52w = round(((high_52w - price) / high_52w) * 100, 1) if high_52w > 0 else 99.0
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
    prev_close = float(sub[sub.index.date == dates[-2]]["Close"].iloc[-1])
    pct_today = round(((price - prev_close) / prev_close) * 100, 2) if prev_close else 0.0

    sl_price = round(vwap * 0.995, 2)
    sl_risk_pct = round(((price - sl_price) / price) * 100, 2)

    block = (
        f"• <b>{sym}</b> ({pct_today:+.2f}% today) | Current: ₹{price}\n"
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
    return score, block


def _build_single_stock_alert(sym, nifty_healthy, is_opening_window):
    """Fetches fresh 1m data for a single symbol and builds its 10-point alert block."""
    df = yf.Ticker(f"{sym}.NS").history(period="2d", interval="1m")
    if df is None or df.empty:
        return None
    sub = df.dropna(subset=["Close"])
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
    prev = float(prev_day["Close"].iloc[-1])
    pct = round(((price - prev) / prev) * 100, 2) if prev else 0.0
    day_high = round(float(latest_day["High"].max()), 2)
    day_low = round(float(latest_day["Low"].min()), 2)

    res = _analyze_chart_10_points(sym, sub, dates, price, day_high, day_low, nifty_healthy, is_opening_window)
    if not res:
        return None
    score, block = res
    return {"symbol": sym, "score": score, "pct": pct, "price": price, "block": block}


def run_price_gain_scanner():
    start_time = time.time()
    now_ist = datetime.now(IST)
    all_syms = get_all_nse_symbols()
    total_stocks = len(all_syms)

    if total_stocks == 0:
        return {
            "status": "error",
            "reason": "No NSE symbols fetched.",
            "total_nse_stocks": 0,
            "scanned_count": 0,
            "in_price_range_count": 0,
            "candidates_count": 0,
            "matched_count": 0,
            "queued_count": 0,
            "alerted_today_count": 0,
        }

    alerted_list, queue_list, cursor, pinned_id = _get_scanner_state_from_telegram()
    if alerted_list is None:
        return {
            "status": "error",
            "reason": "Telegram API unreachable; check TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID.",
            "total_nse_stocks": total_stocks,
            "scanned_count": 0,
            "in_price_range_count": 0,
            "candidates_count": 0,
            "matched_count": 0,
            "queued_count": 0,
            "alerted_today_count": 0,
        }

    if cursor < 0 or cursor >= total_stocks:
        cursor = 0

    is_opening_window = dt_time(9, 15) <= now_ist.time() < dt_time(9, 30)
    nifty_healthy, nifty_banner = _get_nifty_regime()

    # STEP 1: Pop & send 1 stock at a time if QUEUE already has waiting stocks
    while queue_list and (time.time() - start_time) < MAX_RUNTIME_SEC:
        next_sym = queue_list.pop(0)
        if next_sym in alerted_list:
            continue

        item = _build_single_stock_alert(next_sym, nifty_healthy, is_opening_window)
        alerted_list.append(next_sym)
        _sync_scanner_state_to_telegram(alerted_list, queue_list, cursor, pinned_id=pinned_id)

        if item:
            msg = (
                f"🎯 <b>All-NSE Live Alert (#{len(alerted_list)} Today | Remaining in Queue: {len(queue_list)})</b>\n"
                f"{nifty_banner}\n\n"
                f"{item['block']}"
            )
            send_telegram_alert(msg)
            return {
                "status": "ok",
                "mode": "queue_pop",
                "time_ist": now_ist.strftime("%H:%M:%S"),
                "nifty": nifty_banner,
                "total_nse_stocks": total_stocks,
                "scanned_count": 1,
                "in_price_range_count": 1,
                "candidates_count": 1,
                "matched_count": 1,
                "alert_sent": item["symbol"],
                "queued_count": len(queue_list),
                "remaining_in_queue": queue_list,
                "alerted_today_count": len(alerted_list),
                "next_cursor": cursor,
            }

    # STEP 2: Fast timeout-safe batch scan using CURSOR so Vercel never aborts at 10s
    already_alerted = set(alerted_list)
    scan_start_idx = cursor
    scanned_count = 0
    in_price_range_count = 0
    candidates = []

    while cursor < total_stocks and (time.time() - start_time) < (MAX_RUNTIME_SEC - 2.0):
        chunk_end = min(cursor + CHUNK_SIZE, total_stocks)
        chunk_syms = all_syms[cursor:chunk_end]
        tickers = [f"{s}.NS" for s in chunk_syms]

        try:
            df_daily = yf.download(
                tickers,
                period="2d",
                interval="1d",
                group_by="ticker",
                threads=True,
                progress=False,
            )
        except Exception:
            cursor = chunk_end
            continue

        for sym in chunk_syms:
            cursor += 1
            if sym in already_alerted:
                continue
            ticker = f"{sym}.NS"
            try:
                sub = df_daily[ticker] if len(chunk_syms) > 1 else df_daily
                closes = sub["Close"].dropna()
                if len(closes) < 2:
                    continue

                scanned_count += 1
                prev = float(closes.iloc[-2])
                price = round(float(closes.iloc[-1]), 2)
                if not (MIN_PRICE <= price <= MAX_PRICE):
                    continue

                in_price_range_count += 1
                pct = round(((price - prev) / prev) * 100, 2) if prev else 0.0
                if MIN_ALERT_PCT <= pct <= MAX_ALERT_PCT:
                    candidates.append((pct, sym))
            except Exception:
                continue

    next_cursor = 0 if cursor >= total_stocks else cursor

    candidates.sort(reverse=True)
    matched_items = []

    for pct, sym in candidates:
        if (time.time() - start_time) > MAX_RUNTIME_SEC:
            break
        item = _build_single_stock_alert(sym, nifty_healthy, is_opening_window)
        if item:
            matched_items.append(item)

    if matched_items:
        matched_items.sort(key=lambda x: (x["score"], x["pct"]), reverse=True)
        first_hit = matched_items.pop(0)
        remaining_syms = [m["symbol"] for m in matched_items]

        alerted_list.append(first_hit["symbol"])
        queue_list.extend(remaining_syms)
        _sync_scanner_state_to_telegram(alerted_list, queue_list, next_cursor, pinned_id=pinned_id)

        msg = (
            f"🎯 <b>All-NSE Live Alert (#{len(alerted_list)} Today | Remaining in Queue: {len(queue_list)})</b>\n"
            f"{nifty_banner}\n\n"
            f"{first_hit['block']}"
        )
        send_telegram_alert(msg)

        return {
            "status": "ok",
            "mode": "batch_scan_and_queue",
            "time_ist": now_ist.strftime("%H:%M:%S"),
            "nifty": nifty_banner,
            "scan_range": f"{scan_start_idx}->{cursor} of {total_stocks}",
            "next_cursor": next_cursor,
            "total_nse_stocks": total_stocks,
            "scanned_count": scanned_count,
            "in_price_range_count": in_price_range_count,
            "candidates_count": len(candidates),
            "matched_count": len(matched_items) + 1,
            "alert_sent": first_hit["symbol"],
            "queued_count": len(queue_list),
            "queued_for_next_hits": remaining_syms,
            "alerted_today_count": len(alerted_list),
        }

    _sync_scanner_state_to_telegram(alerted_list, queue_list, next_cursor, pinned_id=pinned_id)

    return {
        "status": "ok",
        "mode": "batch_scan_empty",
        "time_ist": now_ist.strftime("%H:%M:%S"),
        "nifty": nifty_banner,
        "scan_range": f"{scan_start_idx}->{cursor} of {total_stocks}",
        "next_cursor": next_cursor,
        "total_nse_stocks": total_stocks,
        "scanned_count": scanned_count,
        "in_price_range_count": in_price_range_count,
        "candidates_count": len(candidates),
        "matched_count": 0,
        "queued_count": len(queue_list),
        "remaining_in_queue": queue_list,
        "alerted_today_count": len(alerted_list),
    }
