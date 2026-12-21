from datetime import datetime, timezone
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

MIN_PRICE = 100.0
MAX_PRICE = 1000.0
MIN_ALERT_PCT = 5.0
MAX_ALERT_PCT = 7.0
BATCH_SIZE = 400
ALERT_CACHE_FILE = "/tmp/alerted_stocks.json"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        " (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
}


def _load_alerted_today():
  today_str = time.strftime("%Y-%m-%d")
  try:
    if os.path.exists(ALERT_CACHE_FILE):
      with open(ALERT_CACHE_FILE, "r") as f:
        data = json.load(f)
        if data.get("date") == today_str:
          return set(data.get("symbols", []))
  except Exception:
    pass
  return set()


def _save_alerted_today(alerted_set):
  today_str = time.strftime("%Y-%m-%d")
  try:
    with open(ALERT_CACHE_FILE, "w") as f:
      json.dump({"date": today_str, "symbols": list(alerted_set)}, f)
  except Exception:
    pass


def send_telegram_alert(message):
  if not TG_BOT_TOKEN or not TG_CHAT_ID:
    logger.error("Telegram credentials missing")
    return False
  try:
    base_url = "https://" + "api." + "telegram.org" + "/bot"
    url = f"{base_url}{TG_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TG_CHAT_ID,
        "text": message[:4096],
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    response = requests.post(url, json=payload, timeout=10)
    if response.status_code == 200:
      logger.info("Telegram alert delivered successfully")
      return True
    logger.error(f"Telegram API error: {response.text}")
    return False
  except Exception as e:
    logger.error(f"Telegram alert failed: {e}")
    return False


def _fetch_latest_company_event(sym):
  query = urllib.parse.quote(f'"{sym}" NSE stock when:7d')
  rss_host = "https://news." + "google.com" + "/rss/search?q="
  url = f"{rss_host}{query}&hl=en-IN&gl=IN&ceid=IN:en"
  nse_host = "https://www." + "nseindia.com" + "/get-quotes/equity?symbol="
  nse_url = f"{nse_host}{urllib.parse.quote(sym)}"
  try:
    res = requests.get(url, headers=HEADERS, timeout=5)
    if res.status_code == 200:
      root = ET.fromstring(res.text)
      item = root.find("./channel/item")
      if item is not None:
        raw_title = (item.findtext("title") or "").strip()
        raw_link = (item.findtext("link") or "").strip()
        pub_str = (item.findtext("pubDate") or "").strip()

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
          return (
              f'{linked} [{ts_ist}] • <a href="{nse_url}">NSE Quote</a>'
              if ts_ist
              else f'{linked} • <a href="{nse_url}">NSE Quote</a>'
          )
  except Exception:
    pass
  return (
      f'<a href="{nse_url}">View {html.escape(sym)} Corporate Filings on NSE</a>'
  )


def _analyze_chart_8_points(sym, sub, dates, price, day_high, day_low):
  score = 0
  checks = []
  latest_day = sub[sub.index.date == dates[-1]]

  # 1. Near Today's High (within 1.5%)
  diff_rs = round(price - day_high, 2)
  diff_pct = (
      round(((price - day_high) / day_high) * 100, 2) if day_high else 0.0
  )
  if abs(diff_pct) <= 1.5:
    score += 1
    checks.append(f"    ✅ Near Day High ({diff_pct}%)")
  else:
    checks.append(f"    ⚠️ Faded {abs(diff_pct)}% from High")

  # High & Low Proximity Hints
  day_range = day_high - day_low
  pos_in_range = ((price - day_low) / day_range * 100) if day_range > 0 else 100.0
  high_hint = "🟢 HIGH" if pos_in_range >= 75 else "🟢"
  low_hint = "🔴 LOW" if pos_in_range <= 25 else "🔴"

  # 2. Intraday VWAP Support
  typical = (latest_day["High"] + latest_day["Low"] + latest_day["Close"]) / 3.0
  tot_vol = float(latest_day["Volume"].sum())
  vwap = (
      round(float((typical * latest_day["Volume"]).sum() / tot_vol), 2)
      if tot_vol > 0
      else price
  )
  if price >= vwap:
    score += 1
    checks.append(f"    ✅ Above VWAP (₹{vwap})")
  else:
    checks.append(f"    ⚠️ Below VWAP (₹{vwap})")

  # 3. Buy vs. Sell Volume & Rupee Turnover Pressure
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

  combined_vol = green_vol + red_vol
  buy_pct = (
      int(round((green_vol / combined_vol) * 100)) if combined_vol > 0 else 50
  )
  sell_pct = 100 - buy_pct

  buy_hint = "🟢 HIGH" if buy_pct >= sell_pct else "🔴 LOW"
  sell_hint = "🟢 HIGH" if sell_pct > buy_pct else "🔴 LOW"

  if buy_pct >= 60:
    score += 1
    checks.append(f"    ✅ Strong Buy Vol ({buy_pct}% Buy | ₹{buy_val_cr} Cr)")
  else:
    checks.append(f"    ⚠️ Mixed Vol ({buy_pct}% Buy vs {sell_pct}% Sell)")

  # 4. Volume Breakout vs Prior Days Average
  prev_vols = [
      float(sub[sub.index.date == d]["Volume"].sum()) for d in dates[:-1]
  ]
  avg_prev_vol = (sum(prev_vols) / len(prev_vols)) if prev_vols else 0
  if avg_prev_vol > 0 and tot_vol >= 1.2 * avg_prev_vol:
    score += 1
    checks.append("    ✅ High Volume Breakout")
  else:
    checks.append("    ⚠️ Normal Volume")

  # Fetch Daily History & Info for Points 5, 6, 7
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

  # 6. 14-Day RSI Momentum (50–72 ideal)
  if closes is not None and len(closes) >= 15:
    delta = closes.diff()
    gain = delta.clip(lower=0).rolling(14).mean().iloc[-1]
    loss = (-delta.clip(upper=0)).rolling(14).mean().iloc[-1]
    rs = (gain / loss) if loss and loss > 0 else 100
    rsi = round(100 - (100 / (1 + rs)), 1)
    if 50 <= rsi <= 72:
      score += 1
      checks.append(f"    ✅ Healthy RSI ({rsi})")
    elif rsi > 72:
      checks.append(f"    ⚠️ Overbought RSI ({rsi})")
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

  # 8. Latest Corporate Event / News Catalyst
  event_str = _fetch_latest_company_event(sym)
  if event_str:
    score += 1
    checks.append("    ✅ Event/News Found")
  else:
    checks.append("    ⚠️ No Recent News")

  if score >= 6:
    verdict = f"🟢 STRONG CHART FIT (Score: {score}/8)"
  elif score >= 3:
    verdict = f"🟡 MODERATE CHART FIT (Score: {score}/8)"
  else:
    verdict = f"🔴 WEAK / RISKY CHART FIT (Score: {score}/8)"

  prev_close = float(sub[sub.index.date == dates[-2]]["Close"].iloc[-1])
  pct_today = (
      round(((price - prev_close) / prev_close) * 100, 2) if prev_close else 0.0
  )

  block = (
      f"• <b>{sym}</b> (+{pct_today}% today) | Current: ₹{price}\n"
      f"  Chart Fit: {verdict}\n"
      f"  {high_hint} Today High: ₹{day_high} | {low_hint} Today Low:"
      f" ₹{day_low}\n"
      f"  High to Current: ₹{diff_rs} ({diff_pct}%)\n"
      f"  {buy_hint} Buy Vol: {int(green_vol):,} ({buy_pct}%) | Val:"
      f" ₹{buy_val_cr} Cr\n"
      f"  {sell_hint} Sell Vol: {int(red_vol):,} ({sell_pct}%) | Val:"
      f" ₹{sell_val_cr} Cr\n"
      "  Chart Analysis:\n"
      + "\n".join(checks)
      + f"\n  📅 Latest Event: {event_str}"
  )
  return block


def run_price_gain_scanner():
  all_syms = get_all_nse_symbols()
  total_batches = (len(all_syms) + BATCH_SIZE - 1) // BATCH_SIZE
  current_batch = int(time.time() // 60) % total_batches
  start = current_batch * BATCH_SIZE
  symbols = all_syms[start : start + BATCH_SIZE]

  alerted_today = _load_alerted_today()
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

      price = round(float(latest_day["Close"].iloc[-1]), 2)
      if not (MIN_PRICE <= price <= MAX_PRICE):
        continue

      prev = float(prev_day["Close"].iloc[-1])
      pct = round(((price - prev) / prev) * 100, 2) if prev else 0.0

      if MIN_ALERT_PCT <= pct <= MAX_ALERT_PCT:
        day_high = round(float(latest_day["High"].max()), 2)
        day_low = round(float(latest_day["Low"].min()), 2)
        block = _analyze_chart_8_points(
            sym, sub, dates, price, day_high, day_low
        )
        alerted_today.add(sym)
        triggered.append({"symbol": sym, "pct": pct, "price": price})
        alert_blocks.append(block)
    except Exception:
      continue

  if alert_blocks:
    _save_alerted_today(alerted_today)
    header = "🚨 <b>NSE 5%–7% Chart-Fitted Alerts (₹100–₹1,000):</b>\n\n"
    send_telegram_alert(header + "\n\n".join(alert_blocks))

  return {
      "status": "ok",
      "batch": f"{start + 1}-{start + len(symbols)} of {len(all_syms)}",
      "checked": len(symbols),
      "alerts_sent": triggered,
  }
