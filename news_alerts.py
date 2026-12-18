import json
import os
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import requests
from logger_config import get_logger

logger = get_logger(__name__)

CACHE_FILE = "/tmp/sent_news.json"
MAX_AGE_MINUTES = 60

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/rss+xml, application/xml, text/xml, */*",
    "Referer": "https://nseindia.com",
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


def _fetch_nse_announcements(symbol="", max_age_mins=MAX_AGE_MINUTES):
    nse_url = "https://nsearchives." + "nseindia.com" + "/content/RSS/Online_announcements.xml"
    articles = []
    now_utc = datetime.now(timezone.utc)

    try:
        res = requests.get(nse_url, headers=HEADERS, timeout=8)
        if res.status_code != 200:
            return []
        root = ET.fromstring(res.text)

        for item in root.findall("./channel/item"):
            title = (item.findtext("title") or "").strip()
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

            if -10 <= age_mins <= max_age_mins:
                articles.append({
                    "source": "NSE Filing",
                    "title": title,
                    "mins_ago": max(0, int(round(age_mins))),
                })
    except Exception:
        pass

    return articles


def _fetch_google_news(symbol="", max_age_mins=MAX_AGE_MINUTES):
    query = f"{symbol} share NSE when:1h" if symbol else "NSE stock market when:1h"
    encoded_q = urllib.parse.quote(query)
    rss_url = "https://news." + "google.com" + "/rss/search?q=" + encoded_q + "&hl=en-IN&gl=IN&ceid=IN:en"

    articles = []
    now_utc = datetime.now(timezone.utc)

    try:
        res = requests.get(rss_url, headers=HEADERS, timeout=8)
        if res.status_code != 200:
            return []
        root = ET.fromstring(res.text)

        for item in root.findall("./channel/item"):
            title = (item.findtext("title") or "").strip()
            pub_date_str = (item.findtext("pubDate") or "").strip()
            if not title or not pub_date_str:
                continue

            try:
                pub_dt = parsedate_to_datetime(pub_date_str)
                age_mins = (now_utc - pub_dt).total_seconds() / 60.0
            except Exception:
                continue

            if -10 <= age_mins <= max_age_mins:
                articles.append({
                    "source": "Market News",
                    "title": title,
                    "mins_ago": max(0, int(round(age_mins))),
                })
    except Exception:
        pass

    return articles


def get_all_new_updates_messages(symbol="", max_age_mins=MAX_AGE_MINUTES):
    clean_sym = symbol.strip().upper()

    nse_items = _fetch_nse_announcements(symbol=clean_sym, max_age_mins=max_age_mins)
    news_items = _fetch_google_news(symbol=clean_sym, max_age_mins=max_age_mins)

    combined = nse_items + news_items
    combined.sort(key=lambda x: x["mins_ago"])

    sent_today = _load_sent_cache()
    new_lines = []

    for art in combined:
        if art["title"] not in sent_today:
            sent_today.add(art["title"])
            tag = "\U0001F3DB\uFE0F [NSE]" if art["source"] == "NSE Filing" else "\U0001F4F0 [News]"
            new_lines.append(f"\u2022 {tag} {art['title']} ({art['mins_ago']}m ago)")

    debug = {
        "nse_filings_matched": len(nse_items),
        "google_news_matched": len(news_items),
        "new_unsent": len(new_lines),
    }

    if not new_lines:
        return [], [], debug

    _save_sent_cache(sent_today)

    header = f"\u26A1 All New {clean_sym or 'NSE'} Updates (Last {max_age_mins}m):\n"
    single_msg = header + "\n".join(new_lines[:25])
    if len(new_lines) > 25:
        single_msg += f"\n...and {len(new_lines) - 25} more updates."

    return [single_msg], new_lines, debug
