import html
import json
import os
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import requests
from events_alerts import fetch_corporate_events_and_filings
from logger_config import get_logger

logger = get_logger(__name__)

CACHE_FILE = "/tmp/sent_news.json"
MAX_AGE_MINUTES = 120

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/json, application/rss+xml, application/xml, text/xml, */*",
    "Referer": "https://bseindia.com",
}

def _load_sent_cache():
    today_str = time.strftime("%Y-%m-%d")
    try:
        if os.path.exists(CACHE_FILE):
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if data.get("date") == today_str:
                    return set(data.get("titles", []))
    except Exception:
        pass
    return set()

def _save_sent_cache(sent_set):
    today_str = time.strftime("%Y-%m-%d")
    try:
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump({"date": today_str, "titles": list(sent_set)}, f)
    except Exception:
        pass

def _fetch_market_news(symbol="", max_age_mins=MAX_AGE_MINUTES):
    feeds = [
        "https://economictimes." + "indiatimes.com" + "/markets/stocks/rssfeeds/2146842.cms",
        "https://www." + "moneycontrol.com" + "/rss/marketreports.xml",
        "https://www." + "livemint.com" + "/rss/markets",
    ]
    articles = []
    now_utc = datetime.now(timezone.utc)

    for feed_url in feeds:
        try:
            res = requests.get(feed_url, headers=HEADERS, timeout=8)
            if res.status_code != 200:
                continue
            root = ET.fromstring(res.text)

            for item in root.findall("./channel/item"):
                title = (item.findtext("title") or "").strip()
                link = (item.findtext("link") or "").strip()
                pub_date_str = (item.findtext("pubDate") or "").strip()
                if not title or not pub_date_str:
                    continue

                if symbol and symbol not in title.upper():
                    continue

                try:
                    pub_dt = parsedate_to_datetime(pub_date_str)
                    age_mins = (now_utc - pub_dt).total_seconds() / 60.0
                except Exception:
                    continue

                if -15 <= age_mins <= max_age_mins:
                    articles.append({
                        "source": "NEWS",
                        "title": title,
                        "link": link,
                        "mins_ago": max(0, int(round(age_mins))),
                    })
        except Exception:
            continue

    return articles

def build_news_and_filings_alert(symbol="", max_age_mins=MAX_AGE_MINUTES):
    clean_sym = symbol.strip().upper()

    event_items, raw_filings = fetch_corporate_events_and_filings(symbol=clean_sym, max_age_mins=max_age_mins)
    news_items = _fetch_market_news(symbol=clean_sym, max_age_mins=max_age_mins)

    combined = event_items + news_items
    combined.sort(key=lambda x: x["mins_ago"])

    sent_today = _load_sent_cache()
    new_lines = []
    structured_updates = []
    seen_now = set()

    for art in combined:
        if art["title"] not in sent_today and art["title"] not in seen_now:
            sent_today.add(art["title"])
            seen_now.add(art["title"])

            if art["source"] == "EVENT":
                tag = "\U0001F4CA [Event]"
            elif art["source"] == "FILING":
                tag = "\U0001F3DB\uFE0F [Filing]"
            else:
                tag = "\U0001F4F0 [News]"

            safe_title = html.escape(art["title"])
            if art.get("link"):
                safe_link = html.escape(art["link"], quote=True)
                headline_html = f'<a href="{safe_link}">{safe_title}</a>'
            else:
                headline_html = safe_title

            new_lines.append(f"\u2022 {tag} {headline_html} ({art['mins_ago']}m)")
            structured_updates.append(art)

    debug = {
        "filing_raw_count": raw_filings,
        "events_and_filings_matched": len(event_items),
        "news_matched": len(news_items),
        "new_unsent": len(new_lines),
    }

    if not new_lines:
        return [], [], debug

    _save_sent_cache(sent_today)

    header = f"\u26A1 <b>All {len(new_lines)} New {html.escape(clean_sym or 'NSE/BSE')} Events, Filings &amp; News (Last {max_age_mins}m):</b>\n"
    messages = []
    current_chunk = header

    for line in new_lines:
        if len(current_chunk) + len(line) + 1 > 3800:
            messages.append(current_chunk.strip())
            current_chunk = line + "\n"
        else:
            current_chunk += line + "\n"

    if current_chunk.strip():
        messages.append(current_chunk.strip())

    return messages, structured_updates, debug
