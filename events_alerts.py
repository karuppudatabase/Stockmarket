import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import requests
from watchlist import ALERT_WATCHLIST
from logger_config import get_logger

logger = get_logger(__name__)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/rss+xml, application/xml, text/xml, text/html, */*",
    "Accept-Language": "en-US,en;q=0.9",
}

EVENT_KEYWORDS = (
    "RESULT", "EARNING", "Q1", "Q2", "Q3", "Q4", "PROFIT", "LOSS",
    "DIVIDEND", "BONUS", "SPLIT", "BUYBACK", "BOARD MEETING",
    "ORDER", "CONTRACT", "ACQUISITION", "MERGER", "DEMERGER",
    "RIGHTS ISSUE", "FUND RAISE", "QIP", "AGM", "EGM", "RECORD DATE", "EX-DATE"
)


def is_corporate_event(title_upper: str) -> bool:
    return any(kw in title_upper for kw in EVENT_KEYWORDS)


def fetch_corporate_events_and_filings(symbol="", max_age_mins=120):
    """Fetches quarterly results, dividends, bonus, splits & exchange announcements."""
    feeds = [
        "https://www." + "moneycontrol.com" + "/rss/announcements.xml",
        "https://economictimes." + "indiatimes.com" + "/markets/stocks/announcements/rssfeeds/2146843.cms",
        "https://economictimes." + "indiatimes.com" + "/markets/stocks/earnings/rssfeeds/2146846.cms",
    ]
    watchlist_set = {s.strip().upper() for s in ALERT_WATCHLIST if s.strip()}
    articles = []
    now_utc = datetime.now(timezone.utc)
    raw_count = 0

    for feed_url in feeds:
        try:
            res = requests.get(feed_url, headers=HEADERS, timeout=8)
            if res.status_code != 200:
                continue
            root = ET.fromstring(res.text)
            items = root.findall("./channel/item")
            raw_count += len(items)

            for item in items:
                title = (item.findtext("title") or "").strip()
                link = (item.findtext("link") or "").strip()
                pub_date_str = (item.findtext("pubDate") or "").strip()
                if not title or not pub_date_str:
                    continue

                upper_title = title.upper()
                is_event = is_corporate_event(upper_title)

                if symbol:
                    if symbol not in upper_title:
                        continue
                else:
                    matches_watchlist = any(sym in upper_title for sym in watchlist_set) if watchlist_set else False
                    if not (is_event or matches_watchlist):
                        continue

                try:
                    pub_dt = parsedate_to_datetime(pub_date_str)
                    age_mins = (now_utc - pub_dt).total_seconds() / 60.0
                except Exception:
                    continue

                if -15 <= age_mins <= max_age_mins:
                    articles.append({
                        "source": "EVENT" if is_event else "FILING",
                        "title": title,
                        "link": link,
                        "mins_ago": max(0, int(round(age_mins))),
                    })
        except Exception:
            continue

    return articles, raw_count
