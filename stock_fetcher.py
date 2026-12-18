import csv
import io
import os
import time

import requests
from watchlist import FALLBACK_SYMBOLS
import yfinance as yf

os.makedirs("/tmp/py-yfinance", exist_ok=True)
yf.set_tz_cache_location("/tmp/py-yfinance")

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        " (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/csv,application/json,text/plain,*/*",
    "Referer": "https://nseindia.com",
})

ALL_SYMBOLS = []
SYM_TIME = 0
PRICE_CACHE = {}
MIN_PRICE = 100.0
MAX_PRICE = 1000.0

EXCLUDED_SERIES = {"ST", "BE", "SM", "RR", "BZ", "IT", "GC"}
EXCLUDED_SUFFIXES = ("-ST", "-BE", "-SM", "-RR", "-BZ")

def get_all_nse_symbols():
  global ALL_SYMBOLS, SYM_TIME
  if ALL_SYMBOLS and time.time() - SYM_TIME < 86400:
    return ALL_SYMBOLS

  url = (
      "https://nsearchives." + "nseindia.com" + "/content/equities/EQUITY_L.csv"
  )
  try:
    r = SESSION.get(url, timeout=8)
    if r.status_code == 200 and "SYMBOL" in r.text[:200]:
      reader = csv.DictReader(io.StringIO(r.text))
      syms = []
      for row in reader:
        sym = (row.get("SYMBOL") or "").strip().upper()
        ser = (row.get(" SERIES") or row.get("SERIES") or "").strip().upper()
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

  clean_fallback = [
      s.strip().upper()
      for s in FALLBACK_SYMBOLS
      if not s.strip().upper().endswith(EXCLUDED_SUFFIXES)
  ]
  return ALL_SYMBOLS or sorted(list(set(clean_fallback)))

def fetch_batch_prices(symbols):
  clean_syms = [
      s.strip().upper().replace(".NS", "") for s in symbols if s.strip()
  ]
  if not clean_syms:
    return []

  now = time.time()
  results_map = {}
  to_fetch = []

  for sym in clean_syms:
    if sym in PRICE_CACHE and now - PRICE_CACHE[sym]["t"] < 8:
      results_map[sym] = PRICE_CACHE[sym]["d"]
    else:
      to_fetch.append(sym)

  if to_fetch:
    tickers = [f"{s}.NS" for s in to_fetch]
    try:
      df = yf.download(
          tickers,
          period="2d",
          interval="1m",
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

          price = round(float(latest_day["Close"].iloc[-1]), 2)
          if not (MIN_PRICE <= price <= MAX_PRICE):
            raise ValueError("Outside ₹100–₹1,000 range")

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
              "price": price,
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

  return [results_map[s] for s in clean_syms]
