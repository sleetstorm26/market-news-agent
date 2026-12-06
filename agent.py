"""Morning market news agent (free version, no search feature needed).

1. Reads public finance news feeds (RSS) for the last ~30 hours.
2. Asks Gemini to pick the most market-moving items and summarize them.
3. Sends the summary to Telegram.
Secrets come from environment variables, never from this file.
"""
import os
import re
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo

import requests
from google import genai

NY = ZoneInfo("America/New_York")

# Tried in order; if one is unavailable or rate-limited, the next is used.
MODELS = [
    m.strip()
    for m in os.environ.get(
        "GEMINI_MODELS", "gemini-3.5-flash-lite,gemini-3.5-flash"
    ).split(",")
    if m.strip()
]

GOOGLE_NEWS = "https://news.google.com/rss/search?hl=en-US&gl=US&ceid=US:en&q="
SEARCHES = [
    "stock market when:1d",
    "stock futures premarket when:1d",
    "Federal Reserve interest rates when:1d",
    "earnings reported when:1d stocks",
    "oil gold prices when:1d",
    "economic data inflation jobs when:1d",
    "Asia Europe markets overnight when:1d",
]
FEEDS = [GOOGLE_NEWS + quote_plus(q) for q in SEARCHES] + [
    "https://www.cnbc.com/id/100003114/device/rss/rss.html",
    "https://feeds.content.dowjones.io/public/rss/mw_topstories",
    "https://finance.yahoo.com/news/rssindex",
]

MAX_AGE_HOURS = 30
MAX_HEADLINES = 90


def send_time_ok() -> bool:
    """Runs at two UTC hours; only continue when it is really 8 AM in New York
    (handles daylight saving). FORCE_RUN=1 skips the check."""
    if os.environ.get("FORCE_RUN") == "1":
        return True
    return datetime.now(NY).hour == 8


def parse_feed(xml_text: str, default_source: str = ""):
    """Return a list of (title, source, published_datetime_or_None)."""
    items = []
    root = ET.fromstring(xml_text)
    channel_title = (root.findtext("./channel/title") or default_source).strip()
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        if not title:
            continue
        source = (it.findtext("source") or "").strip() or channel_title
        published = None
        raw = it.findtext("pubDate")
        if raw:
            try:
                published = parsedate_to_datetime(raw)
                if published.tzinfo is None:
                    published = published.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                published = None
        items.append((title, source, published))
    return items


def collect_headlines():
    cutoff = datetime.now(timezone.utc) - timedelta(hours=MAX_AGE_HOURS)
    seen, found, ok_feeds = set(), [], 0
    for url in FEEDS:
        try:
            r = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
            r.raise_for_status()
            items = parse_feed(r.text)
            ok_feeds += 1
        except Exception as e:  # skip any feed that fails
            print(f"Feed skipped ({type(e).__name__})", file=sys.stderr)
            continue
        for title, source, published in items:
            if published is not None and published < cutoff:
                continue
            key = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()[:80]
            if key in seen:
                continue
            seen.add(key)
            found.append((title, source, published))
    if ok_feeds == 0 or not found:
        raise RuntimeError("NoHeadlines")
    far_past = datetime(1970, 1, 1, tzinfo=timezone.utc)
    found.sort(key=lambda x: x[2] or far_past, reverse=True)
    return found[:MAX_HEADLINES]


def build_prompt(headlines) -> str:
    today = datetime.now(NY).strftime("%A, %B %d, %Y")
    lines = "\n".join(f"- {t} ({s})" for t, s, _ in headlines)
    return f"""Today is {today} (New York time). Below are news headlines from the last
~30 hours. Pick the ones most likely to move the US stock market today and summarize them.

HEADLINES:
{lines}

Rules:
- Use ONLY the headlines above. Do not invent numbers, quotes or details that are
  not in a headline. If a headline lacks detail, say so briefly.
- Plain text only, no markdown symbols like ** or #.
- Start with one line: the overall tone (bullish, bearish, mixed) and why.
- Then 5 to 8 bullet lines starting with "-", most market-moving first.
- Each bullet: what happened, which part of the market it may affect, and the
  source name in parentheses.
- End with one line listing scheduled events/times today (ET) ONLY if the headlines
  mention them; otherwise skip that line.
- Under 3000 characters.
- Information only, not investment advice. Never tell me to buy or sell."""


def summarize(headlines) -> str:
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    prompt = build_prompt(headlines)
    last_error = None
    for model in MODELS:
        try:
            response = client.models.generate_content(model=model, contents=prompt)
            text = (response.text or "").strip()
            if text:
                print(f"Used model: {model}")
                return text
        except Exception as e:
            code = getattr(e, "code", None)
            print(f"Model {model} failed: {type(e).__name__} {code}", file=sys.stderr)
            last_error = e
            if code in (404, 429, 500, 503):
                continue  # try the next model
            raise
    raise last_error or RuntimeError("NoText")


def send_telegram(text: str) -> None:
    url = f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/sendMessage"
    # Telegram messages max out at 4096 characters, so split if needed.
    for i in range(0, len(text), 4000):
        r = requests.post(
            url,
            json={"chat_id": os.environ["TELEGRAM_CHAT_ID"], "text": text[i : i + 4000]},
            timeout=30,
        )
        r.raise_for_status()


def main() -> None:
    if not send_time_ok():
        print("Not 8 AM in New York yet. Exiting.")
        return
    try:
        today = datetime.now(NY).strftime("%A, %B %d, %Y")
        digest = summarize(collect_headlines())
        send_telegram(f"Market news - {today}\n\n{digest}")
        print("Sent.")
    except Exception as e:
        detail = (
            f"{type(e).__name__} code={getattr(e, 'code', '')} "
            f"status={getattr(e, 'status', '')} "
            f"{str(getattr(e, 'message', ''))[:250]}"
        )
        print(f"Error: {detail}", file=sys.stderr)  # never prints keys or tokens
        try:
            send_telegram(f"Market news agent failed today: {detail}")
        except Exception:
            pass
        sys.exit(1)


if __name__ == "__main__":
    main()
