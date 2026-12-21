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

MIN_PRICE = 100.0
MAX_PRICE = 1000.0
MIN_ALERT_PCT = -4.5
MAX_ALERT_PCT = -2.5
MAX_HIGH_DIST_PCT = 1.0
MAX_VWAP_STRETCH = 2.0
MIN_BUY_VOL_PCT = 55
MIN_RSI = 52.0
MAX_RSI = 72.0
MAX_52W_HIGH_DIST_PCT = 12.0
MIN_SCORE_TO_ALERT = 7

BATCH_SIZE = 400
_LAST_RUN_SLOT = None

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
        res = requests.post(url, json=payload or {}, timeout=8)
        if res.status_code == 200:
            return res.json().get("result")
    except Exception as e:
        logger.error(f"Telegram {method} error: {e}")
    return None


def _get_alerted_from_telegram():
    """Reads today's already-hit stocks from the pinned Telegram message."""
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    symbols = []
    seen = set()

    chat_info = None
    for _ in range(2):
        chat_info = _tg_api("getChat", {"chat_id": TG_CHAT_ID})
        if chat_info is not None:
            break
        time.sleep(0.3)

    if chat_info is None:
        return None, None

    pinned = chat_info.get("pinned_message") or {}
    pinned_text = pinned.get("text") or ""
    pinned_id = pinned.get("message_id") if "ALERTED_" in pinned_text else None

    if f"ALERTED_{today_str}:" in pinned_text:
        raw_list = pinned_text.split(f"ALERTED_{today_str}:", 1)[1].strip()
        if raw_list and raw_list != "None":
            for tok in raw_list.split(","):
                clean = tok.strip().upper()
                if clean and clean not in seen:
                    seen.add(clean)
                    symbols.append(clean)

    return symbols, pinned_id


def _sync_alerted_to_telegram(symbols_list, pinned_id=None):
    """Updates the single pinned Telegram message in-place so hit stocks never repeat."""
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    ordered_syms = list(dict.fromkeys(symbols_list))
    joined = ", ".join(ordered_syms) if ordered_syms else "None"
    tracker_text = f"📋 ALERTED_{today_str}: {joined}"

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
        res = requests.get(url, headers=HEADERS, timeout=5)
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


def _analyze_chart_10_points(
    sym, sub, dates, price, day_high, day_low, nifty_healthy, is_opening_window
):
    score = 0
    checks = []
    latest_day = sub[sub.index.date == dates[-1]]

    # 1. Near Today's High (within 1.0%)
    diff_rs = round(price - day_high, 2)
    diff_pct = round(((price - day_high) / day_high) * 100, 2) if day_high else 0.0
    if abs(diff_pct) <= MAX_HIGH_DIST_PCT:
        score += 1
        checks.append(f"    ✅ Near Day High ({diff_pct}%)")
    else:
        checks.append(f"    ⚠️ Faded {abs(diff_pct)}% from High")

    day_range = day_high - day_low
    pos_in_range = ((price - day_low) / day_range * 100) if day_range > 0 else 100.0
    high_hint = "🟢 HIGH" if pos_in_range >= 75 else "🟢"
    low_hint = "🔴 LOW" if pos_in_range <= 25 else "🔴"

    # 2. Intraday VWAP Support & Stretch Cap (0% to +2.0%)
    # 2. Intraday VWAP Support & Stretch Cap (0% to +2.0%)
    typical = (latest_day["High"] + latest_day["Low"] + latest_day["Close"]) / 3.0
    tot_vol = float(latest_day["Volume"].sum())
    vwap = (
        round(float((typical * latest_day["Volume"]).sum() / tot_vol), 2)
        if tot_vol > 0
        else price
    )
    vwap_stretch = round(((price - vwap) / vwap) * 100, 2) if vwap > 0 else 0.0

    if 0 <= vwap_stretch <= MAX_VWAP_STRETCH:
        score += 1
        checks.append(f"    ✅ Healthy VWAP Support (₹{vwap} | +{vwap_stretch}%)")
    elif vwap_stretch > MAX_VWAP_STRETCH:
        checks.append(f"    ⚠️ Over-stretched +{vwap_stretch}% above VWAP (₹{vwap})")
    else:
        checks.append(f"    ⚠️ Below VWAP (₹{vwap})")

    # 3. Buy vs. Sell Volume & Minimum ₹1 Cr Turnover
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

    if buy_pct < MIN_BUY_VOL_PCT:
        return None

    buy_hint = "🟢 HIGH" if buy_pct >= sell_pct else "🔴 LOW"
    sell_hint = "🟢 HIGH" if sell_pct > buy_pct else "🔴 LOW"

    if buy_pct >= 65 and total_turnover_cr >= 1.0:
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

    tkr = yf.Ticker(f"{sym}.NS")
    hist = tkr.history(period="1y", interval="1d")
    closes = hist["Close"].dropna() if not hist.empty else None

    # 5. 50 & 200 DMA Alignment
    if closes is not None and len(closes) >= 50:
        dma50 = float(closes.tail(50).mean())
        dma200 = float(closes.tail(200).mean()) if len(closes) >= 200 else dma50
        if price > dma50 and price > dma200:
            score += 1
            checks.append("    ✅ Above 50 & 200 DMA")
        else:
            checks.append("    ⚠️ Below 50/200 DMA")
    else:
        checks.append("    ⚠️ DMA Data Limited")

    # 6. 14-Day Wilder RSI Momentum
    if closes is not None and len(closes) >= 15:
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
    prev_close = float(sub[sub.index.date == dates[-2]]["Close"].iloc[-1])
    pct_today = (
        round(((price - prev_close) / prev_close) * 100, 2) if prev_close else 0.0
    )

    sl_price = round(vwap * 0.995, 2)
    sl_risk_pct = round(((price - sl_price) / price) * 100, 2)

    block = (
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
    return score, block


def run_price_gain_scanner():
    global _LAST_RUN_SLOT

    now_ist = datetime.now(IST)
    current_slot = now_ist.strftime("%Y-%m-%d %H:%M")

    # Rule 3: Prevent duplicate execution if triggered twice in the same 1-minute slot
    if _LAST_RUN_SLOT == current_slot:
        return {
            "status": "skipped",
            "reason": f"Already processed 1-minute slot {current_slot} IST.",
        }
    _LAST_RUN_SLOT = current_slot

    # Rule 1: 400 stocks per batch, advancing every 1 minute
    all_syms = get_all_nse_symbols()
    total_batches = (len(all_syms) + BATCH_SIZE - 1) // BATCH_SIZE
    current_batch = now_ist.minute % total_batches

    start = current_batch * BATCH_SIZE
    symbols = all_syms[start : start + BATCH_SIZE]

    # Rule 4: Load already-hit stocks from Telegram pinned log
    alerted_list, pinned_id = _get_alerted_from_telegram()
    if alerted_list is None:
        return {
            "status": "skipped",
            "reason": "Telegram API unreachable; skipped to protect duplicate guard.",
        }

    already_alerted = set(alerted_list)
    is_opening_window = dt_time(9, 15) <= now_ist.time() < dt_time(9, 30)
    nifty_healthy, nifty_banner = _get_nifty_regime()

    tickers = [f"{s}.NS" for s in symbols]
    triggered = []
    alert_blocks = []

    df = yf.download(
        tickers,
        period="2d",
        interval="1m",
        group_by="ticker",
        threads=True,
        progress=False,
    )

    # Rule 2: Check all 400 stocks in batch and collect ALL qualifying stocks (1 to n)
    for sym in symbols:
        if sym in already_alerted:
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

            price = round(float(latest_day["Close"].iloc[-1]), 2)
            if not (MIN_PRICE <= price <= MAX_PRICE):
                continue

            prev = float(prev_day["Close"].iloc[-1])
            pct = round(((price - prev) / prev) * 100, 2) if prev else 0.0

            if MIN_ALERT_PCT <= pct <= MAX_ALERT_PCT:
                day_high = round(float(latest_day["High"].max()), 2)
                day_low = round(float(latest_day["Low"].min()), 2)
                res = _analyze_chart_10_points(
                    sym,
                    sub,
                    dates,
                    price,
                    day_high,
                    day_low,
                    nifty_healthy,
                    is_opening_window,
                )
                if res:
                    score, block = res
                    # Re-check pinned message right before locking to prevent duplicates
                    fresh_list, fresh_pinned_id = _get_alerted_from_telegram()
                    if fresh_list is not None:
                        pinned_id = fresh_pinned_id or pinned_id
                        if sym in fresh_list:
                            already_alerted.update(fresh_list)
                            continue
                        for s in fresh_list:
                            if s not in already_alerted:
                                already_alerted.afrom datetime import datetime, time as dt_time, timedelta, timezone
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

MIN_PRICE = 100.0
MAX_PRICE = 1000.0
MIN_ALERT_PCT = -4.5
MAX_ALERT_PCT = -2.5
MAX_HIGH_DIST_PCT = 1.0
MAX_VWAP_STRETCH = 2.0
MIN_BUY_VOL_PCT = 55
MIN_RSI = 52.0
MAX_RSI = 72.0
MAX_52W_HIGH_DIST_PCT = 12.0
MIN_SCORE_TO_ALERT = 7

BATCH_SIZE = 400
_LAST_RUN_SLOT = None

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
        res = requests.post(url, json=payload or {}, timeout=8)
        if res.status_code == 200:
            return res.json().get("result")
    except Exception as e:
        logger.error(f"Telegram {method} error: {e}")
    return None


def _get_alerted_from_telegram():
    """Reads today's already-hit stocks from the pinned Telegram message."""
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    symbols = []
    seen = set()

    chat_info = None
    for _ in range(2):
        chat_info = _tg_api("getChat", {"chat_id": TG_CHAT_ID})
        if chat_info is not None:
            break
        time.sleep(0.3)

    if chat_info is None:
        return None, None

    pinned = chat_info.get("pinned_message") or {}
    pinned_text = pinned.get("text") or ""
    pinned_id = pinned.get("message_id") if "ALERTED_" in pinned_text else None

    if f"ALERTED_{today_str}:" in pinned_text:
        raw_list = pinned_text.split(f"ALERTED_{today_str}:", 1)[1].strip()
        if raw_list and raw_list != "None":
            for tok in raw_list.split(","):
                clean = tok.strip().upper()
                if clean and clean not in seen:
                    seen.add(clean)
                    symbols.append(clean)

    return symbols, pinned_id


def _sync_alerted_to_telegram(symbols_list, pinned_id=None):
    """Updates the single pinned Telegram message in-place so hit stocks never repeat."""
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    ordered_syms = list(dict.fromkeys(symbols_list))
    joined = ", ".join(ordered_syms) if ordered_syms else "None"
    tracker_text = f"📋 ALERTED_{today_str}: {joined}"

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
        res = requests.get(url, headers=HEADERS, timeout=5)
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


def _analyze_chart_10_points(
    sym, sub, dates, price, day_high, day_low, nifty_healthy, is_opening_window
):
    score = 0
    checks = []
    latest_day = sub[sub.index.date == dates[-1]]

    # 1. Near Today's High (within 1.0%)
    diff_rs = round(price - day_high, 2)
    diff_pct = round(((price - day_high) / day_high) * 100, 2) if day_high else 0.0
    if abs(diff_pct) <= MAX_HIGH_DIST_PCT:
        score += 1
        checks.append(f"    ✅ Near Day High ({diff_pct}%)")
    else:
        checks.append(f"    ⚠️ Faded {abs(diff_pct)}% from High")

    day_range = day_high - day_low
    pos_in_range = ((price - day_low) / day_range * 100) if day_range > 0 else 100.0
    high_hint = "🟢 HIGH" if pos_in_range >= 75 else "🟢"
    low_hint = "🔴 LOW" if pos_in_range <= 25 else "🔴"

    # 2. Intraday VWAP Support & Stretch Cap (0% to +2.0%)
    # 2. Intraday VWAP Support & Stretch Cap (0% to +2.0%)
    typical = (latest_day["High"] + latest_day["Low"] + latest_day["Close"]) / 3.0
    tot_vol = float(latest_day["Volume"].sum())
    vwap = (
        round(float((typical * latest_day["Volume"]).sum() / tot_vol), 2)
        if tot_vol > 0
        else price
    )
    vwap_stretch = round(((price - vwap) / vwap) * 100, 2) if vwap > 0 else 0.0

    if 0 <= vwap_stretch <= MAX_VWAP_STRETCH:
        score += 1
        checks.append(f"    ✅ Healthy VWAP Support (₹{vwap} | +{vwap_stretch}%)")
    elif vwap_stretch > MAX_VWAP_STRETCH:
        checks.append(f"    ⚠️ Over-stretched +{vwap_stretch}% above VWAP (₹{vwap})")
    else:
        checks.append(f"    ⚠️ Below VWAP (₹{vwap})")

    # 3. Buy vs. Sell Volume & Minimum ₹1 Cr Turnover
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

    if buy_pct < MIN_BUY_VOL_PCT:
        return None

    buy_hint = "🟢 HIGH" if buy_pct >= sell_pct else "🔴 LOW"
    sell_hint = "🟢 HIGH" if sell_pct > buy_pct else "🔴 LOW"

    if buy_pct >= 65 and total_turnover_cr >= 1.0:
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

    tkr = yf.Ticker(f"{sym}.NS")
    hist = tkr.history(period="1y", interval="1d")
    closes = hist["Close"].dropna() if not hist.empty else None

    # 5. 50 & 200 DMA Alignment
    if closes is not None and len(closes) >= 50:
        dma50 = float(closes.tail(50).mean())
        dma200 = float(closes.tail(200).mean()) if len(closes) >= 200 else dma50
        if price > dma50 and price > dma200:
            score += 1
            checks.append("    ✅ Above 50 & 200 DMA")
        else:
            checks.append("    ⚠️ Below 50/200 DMA")
    else:
        checks.append("    ⚠️ DMA Data Limited")

    # 6. 14-Day Wilder RSI Momentum
    if closes is not None and len(closes) >= 15:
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
    prev_close = float(sub[sub.index.date == dates[-2]]["Close"].iloc[-1])
    pct_today = (
        round(((price - prev_close) / prev_close) * 100, 2) if prev_close else 0.0
    )

    sl_price = round(vwap * 0.995, 2)
    sl_risk_pct = round(((price - sl_price) / price) * 100, 2)

    block = (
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
    return score, block


def run_price_gain_scanner():
    global _LAST_RUN_SLOT

    now_ist = datetime.now(IST)
    current_slot = now_ist.strftime("%Y-%m-%d %H:%M")

    # Rule 3: Prevent duplicate execution if triggered twice in the same 1-minute slot
    if _LAST_RUN_SLOT == current_slot:
        return {
            "status": "skipped",
            "reason": f"Already processed 1-minute slot {current_slot} IST.",
        }
    _LAST_RUN_SLOT = current_slot

    # Rule 1: 400 stocks per batch, advancing every 1 minute
    all_syms = get_all_nse_symbols()
    total_batches = (len(all_syms) + BATCH_SIZE - 1) // BATCH_SIZE
    current_batch = now_ist.minute % total_batches

    start = current_batch * BATCH_SIZE
    symbols = all_syms[start : start + BATCH_SIZE]

    # Rule 4: Load already-hit stocks from Telegram pinned log
    alerted_list, pinned_id = _get_alerted_from_telegram()
    if alerted_list is None:
        return {
            "status": "skipped",
            "reason": "Telegram API unreachable; skipped to protect duplicate guard.",
        }

    already_alerted = set(alerted_list)
    is_opening_window = dt_time(9, 15) <= now_ist.time() < dt_time(9, 30)
    nifty_healthy, nifty_banner = _get_nifty_regime()

    tickers = [f"{s}.NS" for s in symbols]
    triggered = []
    alert_blocks = []

    df = yf.download(
        tickers,
        period="2d",
        interval="1m",
        group_by="ticker",
        threads=True,
        progress=False,
    )

    # Rule 2: Check all 400 stocks in batch and collect ALL qualifying stocks (1 to n)
    for sym in symbols:
        if sym in already_alerted:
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

            price = round(float(latest_day["Close"].iloc[-1]), 2)
            if not (MIN_PRICE <= price <= MAX_PRICE):
                continue

            prev = float(prev_day["Close"].iloc[-1])
            pct = round(((price - prev) / prev) * 100, 2) if prev else 0.0

            if MIN_ALERT_PCT <= pct <= MAX_ALERT_PCT:
                day_high = round(float(latest_day["High"].max()), 2)
                day_low = round(float(latest_day["Low"].min()), 2)
                res = _analyze_chart_10_points(
                    sym,
                    sub,
                    dates,
                    price,
                    day_high,
                    day_low,
                    nifty_healthy,
                    is_opening_window,
                )
                if res:
                    score, block = res
                    # Re-check pinned message right before locking to prevent duplicates
                    fresh_list, fresh_pinned_id = _get_alerted_from_telegram()
                    if fresh_list is not None:
                        pinned_id = fresh_pinned_id or pinned_id
                        if sym in fresh_list:
                            already_alerted.update(fresh_list)
                            continue
                        for s in fresh_list:
                            if s not in already_alerted:
                                already_alerted.add(s)
                                alerted_list.append(s)

                    already_alerted.add(sym)
                    alerted_list.append(sym)
                    _sync_alerted_to_telegram(alerted_list, pinned_id=pinned_id)

                    triggered.append(
                        {"symbol": sym, "score": score, "pct": pct, "price": price}
                    )
                    alert_blocks.append((score, pct, block))
        except Exception:
            continue

    # Burst send ALL matching stocks found in this 400-stock batch
    if alert_blocks:
        alert_blocks.sort(key=lambda x: (x[0], x[1]), reverse=True)
        triggered.sort(key=lambda x: (x["score"], x["pct"]), reverse=True)

        header = (
            f"🎯 <b>Batch {current_batch + 1}/{total_batches} Live Alerts "
            f"(+{len(alert_blocks)} New | Total Today: {len(alerted_list)})</b>\n"
            f"{nifty_banner}\n\n"
        )
        current_msg = header
        for _, _, block in alert_blocks:
            if len(current_msg) + len(block) + 2 > 3000:
                send_telegram_alert(current_msg.strip())
                time.sleep(0.4)
                current_msg = block + "\n\n"
            else:
                current_msg += block + "\n\n"
        if current_msg.strip():
            send_telegram_alert(current_msg.strip())

    return {
        "status": "ok",
        "time_ist": now_ist.strftime("%H:%M:%S"),
        "nifty": nifty_banner,
        "batch": f"{current_batch + 1} of {total_batches}",
        "range": f"{start + 1}-{start + len(symbols)} of {len(all_syms)}",
        "new_alerts_sent": triggered,
        "total_alerted_today": len(alerted_list),
    }
