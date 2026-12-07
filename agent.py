"""24/7 market watcher + market-open briefings (free version).

Every run (about every 30 minutes, started by GitHub Actions):
  * WATCHER: looks for new high-impact news and for high-impact scheduled events
    that start within the next 60 minutes, and sends a short alert for each.
  * BRIEFING: 15 minutes before the Asia / London / US open it sends a short
    briefing plus that session's economic calendar picture.
A small file (state.json) remembers what was already sent, so nothing repeats.
Secrets come from environment variables, never from this file.
"""
import hashlib
import html
import io
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, time as dtime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo

import requests
from google import genai
from google.genai import types
from PIL import Image, ImageDraw, ImageFont

NY = ZoneInfo("America/New_York")
STATE_FILE = os.environ.get("STATE_FILE", "state.json")
MODELS = [m.strip() for m in os.environ.get(
    "GEMINI_MODELS", "gemini-3.5-flash-lite,gemini-3.5-flash").split(",") if m.strip()]

ALERT_MINUTES = 15          # briefing goes out this long before the open
EARLY_START_MINUTES = 12    # ...but a run may send it up to this much earlier
LATE_GRACE_MINUTES = 60     # ...or this much after the open (GitHub's free scheduler can run an hour late)
UPCOMING_MINUTES = 60       # pre-alert for scheduled high-impact events
FRESH_MINUTES = 100         # how far back the watcher looks for new headlines
CALENDAR_REFRESH_HOURS = 4  # re-download the calendar at most this often
MAX_ALERTS_PER_RUN = 4
AI_MIN_INTERVAL = 0         # seconds between news-analysis AI calls (worker sets this)

# ---------------------------------------------------------------- sessions
SESSIONS = {
    "asia": {"name": "ASIA (Tokyo)", "icon": "🌏", "tz": "Asia/Tokyo", "open": (9, 0),
             "currencies": ["JPY", "AUD", "NZD", "CNY"], "cal_title": "Asia-Pacific Economic Calendar",
             "searches": ["Nikkei Tokyo stocks when:1d", "China stocks Hang Seng when:1d",
                          "Bank of Japan yen when:1d", "Australia RBA markets when:1d"]},
    "london": {"name": "LONDON", "icon": "🇬🇧", "tz": "Europe/London", "open": (8, 0),
               "currencies": ["GBP", "EUR"], "cal_title": "London / Europe Economic Calendar",
               "searches": ["FTSE 100 London stocks when:1d", "Bank of England UK economy when:1d",
                            "European stocks ECB euro when:1d", "pound sterling gilts when:1d"]},
    "us": {"name": "US (New York)", "icon": "🇺🇸", "tz": "America/New_York", "open": (9, 30),
           "currencies": ["USD"], "cal_title": "US Economic Calendar",
           "searches": ["stock futures premarket when:1d", "earnings reported when:1d stocks",
                        "economic data inflation jobs when:1d"]},
}
BASE_SEARCHES = ["stock market when:1d", "Federal Reserve interest rates when:1d",
                 "oil gold prices when:1d", "global markets overnight when:1d"]
WATCH_SEARCHES = [
    "breaking news markets when:6h", "Trump speech OR press conference OR remarks when:6h",
    "White House announcement tariffs when:6h", "Federal Reserve Powell speaks when:6h",
    "stock futures plunge OR surge when:6h", "oil OR gold prices jump OR plunge when:6h",
    "war OR attack OR strike OR sanctions markets when:6h",
    "trading halt OR bank failure OR downgrade OR bankruptcy when:6h",
    "Nvidia OR Apple OR Microsoft OR Amazon OR Tesla OR Meta OR Google news when:6h",
    "ECB OR Bank of England OR Bank of Japan decision when:6h",
    # Social-media posts by market movers (outlets headline them within minutes)
    "Trump Truth Social post when:3h", "Trump posts on Truth Social tariffs OR Fed OR China when:3h",
    "Powell OR Fed chair says OR warns when:3h", "Bessent OR Treasury Secretary says when:3h",
    "Lagarde OR Ueda OR Bailey says when:3h",
]
GOOGLE_NEWS = "https://news.google.com/rss/search?hl=en-US&gl=US&ceid=US:en&q="
STATIC_FEEDS = ["https://www.cnbc.com/id/100003114/device/rss/rss.html",
                "https://feeds.content.dowjones.io/public/rss/mw_topstories",
                "https://finance.yahoo.com/news/rssindex"]
MAX_AGE_HOURS = 30
MAX_HEADLINES = 110

# Cheap pre-filter so the AI is only called when something might matter.
KEYWORDS = [
    "trump", "president", "white house", "biden", "xi jinping", "putin", "speech", "speaks",
    "press conference", "executive order", "tariff", "trade deal", "sanction", "fed ", "powell",
    "fomc", "rate cut", "rate hike", "interest rate", "inflation", "cpi", "ppi", "pce", "payroll",
    "jobs report", "unemployment", "gdp", "recession", "treasury", "yield", "shutdown",
    "debt ceiling", "ecb", "bank of england", "bank of japan", "boj", "rba", "opec", "oil",
    "crude", "hormuz", "gold", "war", "attack", "missile", "strike", "invasion", "ceasefire",
    "explosion", "troops", "halt", "circuit breaker", "crash", "plunge", "plummet", "surge",
    "soar", "tumble", "selloff", "sell-off", "rally", "bank fail", "collapse", "bankrupt",
    "default", "downgrade", "earnings", "guidance", "merger", "acquire", "acquisition",
    "nvidia", "apple", "microsoft", "amazon", "alphabet", "google", "meta ", "tesla", "broadcom",
    "truth social", "bessent", "lagarde", "ueda", "cyberattack", "hack", "hacker", "outage", "bitcoin", "crypto", "election", "emergency", "breaking",
]


def _kw_regex():
    parts = []
    for k in KEYWORDS + ["federal reserve", "white house"]:
        k = k.strip()
        if len(k) >= 6:
            parts.append(r"\b" + re.escape(k))                     # prefix match: tariff -> tariffs
        else:
            parts.append(r"\b" + re.escape(k) + r"(?:s|es|ed)?\b")  # short words: whole word only
    return re.compile("|".join(parts), re.I)


KEYWORD_RE = _kw_regex()


# ------------------------------------------------------------------- state
def load_state():
    try:
        with open(STATE_FILE) as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    for k in ("sent", "seen", "alerted"):
        st.setdefault(k, {} if k != "alerted" else [])
    return st


def prune_state(st, now):
    def keep(ts, hours):
        try:
            return now - datetime.fromisoformat(ts) < timedelta(hours=hours)
        except ValueError:
            return False
    st["sent"] = {k: v for k, v in st["sent"].items() if keep(v, 72)}
    st["seen"] = {k: v for k, v in st["seen"].items() if keep(v, 48)}
    st["alerted"] = [a for a in st["alerted"] if keep(a.get("at", ""), 24)]


def save_state(st):
    with open(STATE_FILE, "w") as f:
        json.dump(st, f, separators=(",", ":"))


def h(text):
    return hashlib.sha1(re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()[:120].encode()).hexdigest()[:12]


# ---------------------------------------------------------------- headlines
def parse_feed(xml_text, default_source=""):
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


def collect_headlines(urls, max_age_hours=MAX_AGE_HOURS, limit=MAX_HEADLINES):
    cutoff = datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
    seen, found, ok = set(), [], 0
    for url in urls:
        try:
            r = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
            r.raise_for_status()
            items = parse_feed(r.text)
            ok += 1
        except Exception as e:
            print(f"Feed skipped ({type(e).__name__})", file=sys.stderr)
            continue
        for title, source, published in items:
            if published is not None and published < cutoff:
                continue
            k = h(title)
            if k in seen:
                continue
            seen.add(k)
            found.append((title, source, published))
    if ok == 0:
        raise RuntimeError("NoFeeds")
    far = datetime(1970, 1, 1, tzinfo=timezone.utc)
    found.sort(key=lambda x: x[2] or far, reverse=True)
    return found[:limit]


def session_feeds(key):
    qs = SESSIONS[key]["searches"] + BASE_SEARCHES
    return [GOOGLE_NEWS + quote_plus(q) for q in qs] + STATIC_FEEDS


def watch_feeds():
    return [GOOGLE_NEWS + quote_plus(q) for q in WATCH_SEARCHES + BASE_SEARCHES] + STATIC_FEEDS


# ----------------------------------------------------------------- calendar
CALENDAR_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
IMPACT_RANK = {"High": 0, "Medium": 1, "Low": 2, "Holiday": 3}
IMPACT_COLORS = {"High": (214, 48, 40), "Medium": (240, 190, 30),
                 "Low": (60, 168, 90), "Holiday": (150, 150, 150)}


def get_calendar(st, now):
    """Calendar events (raw dicts). Cached so we call the feed only every few hours."""
    cal = st.get("calendar") or {}
    try:
        fresh = now - datetime.fromisoformat(cal["fetched"]) < timedelta(hours=CALENDAR_REFRESH_HOURS)
    except (KeyError, ValueError):
        fresh = False
    if fresh and cal.get("events"):
        return cal["events"]
    try:
        r = requests.get(CALENDAR_URL, timeout=30, headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        try:
            events = r.json()
        except ValueError:
            raise RuntimeError("CalendarRateLimited")
        st["calendar"] = {"fetched": now.isoformat(), "events": events}
        return events
    except Exception:
        if cal.get("events"):   # use the older copy rather than nothing
            return cal["events"]
        raise


def events_in_window(raw, currencies, start, end):
    cur = set(currencies) if currencies else None
    out = []
    for e in raw:
        if cur is not None and e.get("country") not in cur:
            continue
        try:
            dt = datetime.fromisoformat(e["date"])
        except (KeyError, ValueError):
            continue
        if start <= dt <= end:
            out.append((dt.astimezone(NY), e))
    out.sort(key=lambda x: x[0])
    return out


def _font(size, bold=False):
    name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    for base in ("/usr/share/fonts/truetype/dejavu/", ""):
        try:
            return ImageFont.truetype(base + name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _fit(draw, text, font, max_w):
    if draw.textlength(text, font=font) <= max_w:
        return text
    while text and draw.textlength(text + "…", font=font) > max_w:
        text = text[:-1]
    return text + "…"


def render_calendar_png(events, title, subtitle, now_ny, max_rows=20) -> bytes:
    W, PAD, ROW, HEAD = 1200, 24, 44, 40
    cols = {"time": PAD, "cur": 150, "impact": 230, "event": 380, "fc": 930, "prev": 1060}
    total = len(events)
    if total > max_rows:
        keep = sorted(events, key=lambda x: (IMPACT_RANK.get(x[1].get("impact"), 9), x[0]))[:max_rows]
        rows = sorted(keep, key=lambda x: x[0])
    else:
        rows = events
    extra = total - len(rows)
    H = 84 + HEAD + ROW * max(len(rows), 1) + (30 if extra > 0 else 0) + 70
    img = Image.new("RGB", (W, H), (245, 247, 250))
    d = ImageDraw.Draw(img)
    f_title, f_head, f_txt, f_bold, f_small = (_font(26, True), _font(16, True), _font(18),
                                               _font(18, True), _font(14))
    d.rectangle([0, 0, W, 70], fill=(30, 45, 80))
    d.text((PAD, 18), title, font=f_title, fill="white")
    d.text((W - PAD, 26), subtitle, font=f_small, fill=(200, 210, 230), anchor="ra")
    y = 84
    d.rectangle([0, y, W, y + HEAD], fill=(108, 126, 168))
    for k, label in (("time", "Time (ET)"), ("cur", "Cur"), ("impact", "Impact"),
                     ("event", "Event"), ("fc", "Forecast"), ("prev", "Previous")):
        d.text((cols[k], y + 10), label, font=f_head, fill="white")
    y += HEAD
    if not rows:
        d.text((PAD, y + 12), "No scheduled events for this session.", font=f_txt, fill=(60, 60, 60))
        y += ROW
    for i, (dt, e) in enumerate(rows):
        past = dt < now_ny
        d.rectangle([0, y, W, y + ROW], fill=(255, 255, 255) if i % 2 == 0 else (238, 241, 246))
        impact = e.get("impact", "Low")
        if impact == "Holiday":
            tlabel = "All Day"
        elif dt.hour == 0 and dt.minute == 0:
            tlabel = "Tentative"
        else:
            tlabel = dt.strftime("%I:%M%p").lstrip("0").lower()
        ink = (150, 150, 150) if past else (20, 20, 20)
        d.text((cols["time"], y + 11), tlabel, font=f_bold, fill=ink)
        d.text((cols["cur"], y + 11), e.get("country", ""), font=f_bold, fill=ink)
        d.rounded_rectangle([cols["impact"], y + 10, cols["impact"] + 24, y + 34], radius=4,
                            fill=IMPACT_COLORS.get(impact, (150, 150, 150)))
        d.text((cols["impact"] + 32, y + 14), impact, font=f_small, fill=(70, 70, 70))
        t = _fit(d, e.get("title", ""), f_txt, cols["fc"] - cols["event"] - 16)
        d.text((cols["event"], y + 11), t, font=f_txt, fill=ink)
        d.text((cols["fc"], y + 11), e.get("forecast") or "–", font=f_txt, fill=ink)
        d.text((cols["prev"], y + 11), e.get("previous") or "–", font=f_txt, fill=ink)
        y += ROW
    if extra > 0:
        d.text((PAD, y + 6), f"+ {extra} lower-impact events not shown", font=f_small, fill=(90, 90, 90))
        y += 30
    d.text((PAD, y + 14), "Impact:  red = high   yellow = medium   green = low      grey text = already released",
           font=f_small, fill=(90, 90, 90))
    d.text((PAD, y + 36), "Data: Forex Factory calendar feed", font=f_small, fill=(120, 120, 120))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# ----------------------------------------------------------------------- AI
def generate_json(prompt):
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    last_error = None
    for model in MODELS:
        try:
            resp = client.models.generate_content(
                model=model, contents=prompt,
                config=types.GenerateContentConfig(response_mime_type="application/json"))
            text = (resp.text or "").strip()
            if not text:
                continue
            print(f"Used model: {model}")
            try:
                data = json.loads(text)
                return (data if isinstance(data, dict) else None), text
            except ValueError:
                return None, text
        except Exception as e:
            code = getattr(e, "code", None)
            print(f"Model {model} failed: {type(e).__name__} {code}", file=sys.stderr)
            last_error = e
            if code in (404, 429, 500, 503):
                continue
            raise
    raise last_error or RuntimeError("NoText")


def briefing_prompt(key, headlines, events, open_dt):
    s = SESSIONS[key]
    lines = "\n".join(f"- {t} ({src})" for t, src, _ in headlines)
    cal = "\n".join(
        f"- {dt.strftime('%a %I:%M%p ET').replace(' 0', ' ')} | {e.get('country')} | {e.get('impact')} | "
        f"{e.get('title')} | forecast: {e.get('forecast') or 'n/a'} | previous: {e.get('previous') or 'n/a'}"
        for dt, e in events if e.get("impact") in ("High", "Medium")) or "(none)"
    return f"""Pre-market briefing for a trader of Nasdaq/S&P futures and gold. The {s['name']} market opens in
15 minutes ({open_dt.strftime('%A %B %d, %Y %I:%M %p')} local).

HEADLINES (last ~30 hours):
{lines}

SCHEDULED HIGH/MEDIUM RELEASES FOR THIS SESSION:
{cal}

Reply with JSON only, exactly this shape:
{{"tone":"Bullish|Bearish|Mixed","tone_reason":"max 15 words","session_focus":"max 25 words",
 "news":[{{"impact":"high|medium|low","headline":"max 12 words","why":"max 18 words: why it has this impact level",
   "effect":"max 22 words: how it may move markets","stocks":"bullish|bearish|mixed|neutral",
   "gold":"bullish|bearish|mixed|neutral","source":"publication name, not a web address"}}],
 "calendar_notes":[{{"event":"name","time_et":"8:30 AM","above":"max 12 words: likely reaction if above forecast",
   "below":"max 12 words: likely reaction if below forecast"}}]}}

Rules: up to 4 high, 3 medium, 3 low news items, most important first. High = could move major indices,
rates, currencies, oil or gold right away. Prefer items relevant to the {s['name']} session. calendar_notes only
for the HIGH releases listed above (max 4); never invent figures. Use ONLY the information above. Plain text,
no markdown. Be brief. Sentiment is market sentiment, not advice."""


def alerts_prompt(upcoming, fresh, recent_alerted, now_ny):
    up = "\n".join(
        f"[{i}] {dt.strftime('%a %I:%M %p ET').replace(' 0', ' ')} (in {mins} min) | {e.get('country')} | "
        f"{e.get('title')} | forecast: {e.get('forecast') or 'n/a'} | previous: {e.get('previous') or 'n/a'}"
        for i, (dt, mins, e) in enumerate(upcoming)) or "(none)"
    fr = "\n".join(f"- {t} ({s})" for t, s, _ in fresh) or "(none)"
    ra = "\n".join(f"- {a['title']}" for a in recent_alerted) or "(none)"
    return f"""You watch markets 24/7 for a trader of Nasdaq/S&P futures and gold. Now: {now_ny.strftime('%A %B %d %I:%M %p')} ET.

SCHEDULED HIGH-IMPACT EVENTS STARTING WITHIN 60 MINUTES:
{up}

NEW HEADLINES (last ~100 minutes):
{fr}

ALREADY ALERTED IN THE LAST 24H (do NOT repeat unless there is a materially new development):
{ra}

Reply with JSON only, exactly this shape:
{{"scheduled":[{{"ref":0,"topic":"what will be discussed, or null","where":"location, or null",
   "why":"max 18 words","effect":"max 22 words","stocks":"bullish|bearish|mixed|neutral",
   "gold":"bullish|bearish|mixed|neutral","dollar":"bullish|bearish|mixed|neutral"}}],
 "breaking":[{{"title":"max 12 words","when":"when it happens, e.g. 'Today 2:00 PM ET', or null",
   "where":"location or null","topic":"what it is about or null","why":"max 18 words: why it is high impact",
   "effect":"max 22 words: how it may move markets","stocks":"bullish|bearish|mixed|neutral",
   "gold":"bullish|bearish|mixed|neutral","dollar":"bullish|bearish|mixed|neutral",
   "source":"publication name, not a web address","event_key":"short-slug"}}]}}

Rules:
- "scheduled": one entry for every scheduled event listed above, using its [ref] number. Use topic/where ONLY
  if the headlines say so; otherwise null.
- "breaking": ONLY genuinely HIGH-impact items, i.e. things that can move S&P/Nasdaq futures by about 0.5%+,
  gold by about 1%+, or oil by about 2%+ within hours, or are leader/central-bank appearances, tariff or trade
  actions, military/geopolitical escalation, market-structure stress (halts, bank failures, downgrades),
  mega-cap earnings/guidance/big M&A, or major cyber/crypto/disaster shocks. Merge duplicate stories into one.
  Most runs should return an empty list. Max {MAX_ALERTS_PER_RUN}.
- SOCIAL POSTS AND STATEMENTS (Truth Social, X, remarks, interviews): alert ONLY if the post itself announces or
  threatens a CONCRETE new market-relevant action: a tariff or trade measure, sanctions, a rate or policy
  decision, a military move, a firing/appointment at a central bank or Treasury, a named company or sector
  action, or a deal/ceasefire. It must name a target, number or date. Do NOT alert on opinions, praise,
  insults, attacks on media or rivals, rally talk, reposts, vague hints, or repeats of known positions.
- Use ONLY the information above. Never invent facts, times or places; use null when unknown.
- Plain text, no markdown. Be brief. Sentiment is market sentiment, not advice."""


def checker_prompt(proposed, candidates, recent):
    pr = "\n".join(
        f"[{i}] {b.get('title')} | when: {b.get('when')} | where: {b.get('where')} | topic: {b.get('topic')} | "
        f"why: {b.get('why')} | effect: {b.get('effect')} | stocks: {b.get('stocks')} gold: {b.get('gold')} | "
        f"source: {b.get('source')}" for i, b in enumerate(proposed))
    ev = "\n".join(f"- {t} ({s})" for t, s, _ in candidates) or "(none)"
    ra = "\n".join(f"- {a['title']}" for a in recent) or "(none)"
    return f"""You are the SKEPTICAL CHECKER for a market-alert system. An analyst proposed the alerts below for
a trader of Nasdaq/S&P futures and gold. Your job is to stop false alarms and invented details.

PROPOSED ALERTS:
{pr}

EVIDENCE (the only headlines available):
{ev}

ALREADY ALERTED IN THE LAST 24H:
{ra}

For each alert decide:
- keep=false if it is NOT truly high impact (would not move S&P/Nasdaq futures ~0.5%+, gold ~1%+, oil ~2%+, and
  is not a leader/central-bank appearance, tariff/trade action, major escalation, market-structure stress or a
  mega-cap shock), if it repeats an item already alerted without a material new development, or if it rests only
  on an unverified rumour or a very weak source.
- keep=false if the alert is based on a social post or statement that does not announce or threaten a concrete
  new action (named tariff, sanction, policy/rate decision, military move, appointment, deal) with a target,
  number or date. Opinions, praise, insults, vague hints and repeated positions are NOT high impact.
- Otherwise keep=true. If "when", "where" or "topic" is NOT supported by the evidence, list it in "clear".
- If the market effect or direction is clearly inconsistent with the evidence, give a corrected short "effect".

Reply with JSON only:
{{"reviews":[{{"index":0,"keep":true,"reason":"max 12 words","clear":["where"],"effect":null}}]}}
Be strict but fair. Plain text, no markdown."""


def review_alerts(proposed, candidates, st, now_utc):
    """Second AI pass. Returns (kept, dropped). If the checker itself fails, nothing is dropped."""
    try:
        data, _ = generate_json(checker_prompt(proposed, candidates, st["alerted"]))
        reviews = {}
        for r in (data or {}).get("reviews", []):
            try:
                reviews[int(r.get("index"))] = r
            except (TypeError, ValueError):
                pass
    except Exception as e:
        print(f"Checker error (alerts sent unchecked): {describe(e)}", file=sys.stderr)
        if getattr(e, "code", None) == 429:
            st["ai_block_until"] = (now_utc + timedelta(minutes=15)).isoformat()
        return proposed, []
    kept, dropped = [], []
    for i, b in enumerate(proposed):
        r = reviews.get(i, {})
        if r.get("keep") is False:
            dropped.append((b, r.get("reason")))
            print(f"Checker dropped: {b.get('title')} ({r.get('reason')})")
            continue
        for f in r.get("clear") or []:
            if f in ("when", "where", "topic"):
                b[f] = None
        if r.get("effect"):
            b["effect"] = r["effect"]
        kept.append(b)
    return kept, dropped


# --------------------------------------------------------------- formatting
esc = lambda x: html.escape(str(x or "").strip())
BIAS = {"bullish": "📈 Bullish", "bearish": "📉 Bearish", "mixed": "↔️ Mixed", "neutral": "➖ Neutral"}
LIMIT = 3800


def bias(x):
    return BIAS.get(str(x or "").strip().lower(), BIAS["mixed"])


def bias_line(a, with_dollar=True):
    parts = [f"Stocks {bias(a.get('stocks'))}", f"Gold {bias(a.get('gold'))}"]
    if with_dollar and a.get("dollar"):
        parts.append(f"USD {bias(a.get('dollar'))}")
    return " · ".join(parts)


def alert_message(kind, title, when, where, topic, why, effect, a, source):
    head = "⏰ <b>UPCOMING · HIGH IMPACT</b> 🔴" if kind == "scheduled" else "🚨 <b>BREAKING · HIGH IMPACT</b> 🔴"
    lines = [head, f"<b>{esc(title)}</b>"]
    meta = []
    if when:
        meta.append(f"🕘 {esc(when)}")
    if where:
        meta.append(f"📍 {esc(where)}")
    if meta:
        lines.append("  ".join(meta))
    if topic:
        lines.append(f"🎤 {esc(topic)}")
    if why:
        lines.append(f"❓ <b>Why:</b> {esc(why)}")
    if effect:
        lines.append(f"🎯 <b>Effect:</b> {esc(effect)}")
    if a.get("stocks") or a.get("gold"):
        lines.append(f"📊 {bias_line(a)}")
    if source:
        lines.append(f"<i>{esc(source)}</i>")
    return "\n".join(lines)


def pack(blocks):
    msgs, cur = [], ""
    for b in blocks:
        if cur and len(cur) + len(b) + 2 > LIMIT:
            msgs.append(cur)
            cur = b
        else:
            cur = f"{cur}\n\n{b}" if cur else b
    if cur:
        msgs.append(cur)
    return msgs


def header_message(key, data, open_dt):
    s = SESSIONS[key]
    local = open_dt.strftime("%I:%M %p").lstrip("0")
    ny = open_dt.astimezone(NY).strftime("%I:%M %p").lstrip("0")
    when = f"{local} {open_dt.tzname()}" + ("" if key == "us" else f" ({ny} ET)")
    left = round((open_dt - datetime.now(timezone.utc)).total_seconds() / 60)
    if left >= 2:
        label = f"OPEN IN {left} MIN"
    elif left >= -1:
        label = "OPENING NOW"
    else:
        label = f"OPENED {-left} MIN AGO"
    out = [f"{s['icon']} <b>{esc(s['name'])} {label}</b>", f"🕘 Opens {esc(when)}"]
    if data:
        tone = str(data.get("tone", "Mixed")).strip().title()
        icon = {"Bullish": "📈", "Bearish": "📉"}.get(tone, "↔️")
        out.append(f"{icon} <b>Tone: {esc(tone)}</b> — {esc(data.get('tone_reason'))}")
        if data.get("session_focus"):
            out.append(f"🎯 {esc(data.get('session_focus'))}")
    return "\n".join(out)


def briefing_messages(data, raw):
    if not data:
        return [esc(raw)[:3800]]
    groups = {"high": [], "medium": [], "low": []}
    for it in data.get("news", []):
        lvl = str(it.get("impact", "")).lower()
        if lvl in groups:
            groups[lvl].append(it)
    blocks = []
    hi = ["🔴 <b>HIGH IMPACT</b>"]
    if groups["high"]:
        for it in groups["high"]:
            hi.append(f"\n<b>{esc(it.get('headline'))}</b>\n❓ {esc(it.get('why'))}\n🎯 {esc(it.get('effect'))}\n"
                      f"📊 {bias_line(it, with_dollar=False)}")
    else:
        hi.append("None found in the latest headlines.")
    blocks.append("\n".join(hi))
    if groups["medium"]:
        md = ["🟡 <b>MEDIUM</b>"]
        for it in groups["medium"]:
            md.append(f"• <b>{esc(it.get('headline'))}</b> — {esc(it.get('effect'))} "
                      f"({bias(it.get('stocks'))})")
        blocks.append("\n".join(md))
    if groups["low"]:
        lo = ["🟢 <b>LOW</b>"] + [f"• {esc(it.get('headline'))}" for it in groups["low"]]
        blocks.append("\n".join(lo))
    notes = data.get("calendar_notes") or []
    if notes:
        nb = ["📅 <b>KEY RELEASES</b>"]
        for n in notes[:4]:
            nb.append(f"• <b>{esc(n.get('event'))}</b> {esc(n.get('time_et'))} ET\n"
                      f"   ⬆️ {esc(n.get('above'))}\n   ⬇️ {esc(n.get('below'))}")
        blocks.append("\n".join(nb))
    blocks[-1] += "\n\n<i>Market sentiment only, not investment advice.</i>"
    return pack(blocks)


# ----------------------------------------------------------------- telegram
def _tg(method):
    return f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/{method}"


def send_telegram(text, html_mode=False, silent=False):
    for i in range(0, len(text), 4000):
        payload = {"chat_id": os.environ["TELEGRAM_CHAT_ID"], "text": text[i:i + 4000]}
        if html_mode:
            payload["parse_mode"] = "HTML"
            payload["disable_web_page_preview"] = True
        if silent:
            payload["disable_notification"] = True
        requests.post(_tg("sendMessage"), json=payload, timeout=30).raise_for_status()


def send_photo(png, caption):
    requests.post(_tg("sendPhoto"),
                  data={"chat_id": os.environ["TELEGRAM_CHAT_ID"], "caption": caption},
                  files={"photo": ("calendar.png", png, "image/png")}, timeout=60).raise_for_status()


def describe(e):
    return (f"{type(e).__name__} code={getattr(e, 'code', '')} status={getattr(e, 'status', '')} "
            f"{str(getattr(e, 'message', ''))[:250]}")


# ---------------------------------------------------------------- briefings
def session_window(key, now_utc, early=EARLY_START_MINUTES):
    s = SESSIONS[key]
    tz = ZoneInfo(s["tz"])
    local_now = now_utc.astimezone(tz)
    open_dt = datetime.combine(local_now.date(), dtime(*s["open"]), tzinfo=tz)
    if open_dt.weekday() >= 5:
        return None
    alert_dt = open_dt - timedelta(minutes=ALERT_MINUTES)
    if alert_dt - timedelta(minutes=early) <= local_now <= open_dt + timedelta(minutes=LATE_GRACE_MINUTES):
        return alert_dt, open_dt
    return None


def force_open(key, now_utc):
    return now_utc.astimezone(ZoneInfo(SESSIONS[key]["tz"])) + timedelta(minutes=ALERT_MINUTES)


def run_briefing(key, open_dt, st, now_utc):
    s = SESSIONS[key]
    now_ny = now_utc.astimezone(NY)
    failed, png, cal_err, events = False, None, None, []
    try:
        raw = get_calendar(st, now_utc)
        events = events_in_window(raw, s["currencies"], open_dt - timedelta(hours=3), open_dt + timedelta(hours=9))
        png = render_calendar_png(events, s["cal_title"], f"{s['name']} open · {', '.join(s['currencies'])}", now_ny)
    except Exception as e:
        failed, cal_err = True, describe(e)
        print(f"Calendar error: {cal_err}", file=sys.stderr)
    header, messages, news_err, data = None, [], None, None
    try:
        data, rawtxt = generate_json(briefing_prompt(key, collect_headlines(session_feeds(key)), events, open_dt))
        header, messages = header_message(key, data, open_dt), briefing_messages(data, rawtxt)
        for it in (data or {}).get("news", []):       # so the watcher won't alert the same story again
            if str(it.get("impact", "")).lower() == "high" and it.get("headline"):
                st["alerted"].append({"key": "brief-" + h(it["headline"]), "title": it["headline"],
                                      "at": now_utc.isoformat()})
    except Exception as e:
        failed, news_err = True, describe(e)
        print(f"Briefing error: {news_err}", file=sys.stderr)
    send_telegram(header or header_message(key, None, open_dt), html_mode=True)
    if png:
        send_photo(png, f"{s['cal_title']} (times in ET)")
    elif cal_err:
        send_telegram(f"Calendar unavailable: {cal_err}")
    if news_err:
        send_telegram(f"News briefing failed: {news_err}")
    for m in messages:
        send_telegram(m, html_mode=True)
    print(f"{key}: briefing sent.")
    return failed


# ------------------------------------------------------------------ watcher
_STOP = {"the", "and", "for", "with", "from", "amid", "after", "over", "into", "that", "this", "its",
         "has", "have", "will", "may", "says", "say", "new"}


def _words(t):
    out = set()
    for w in re.findall(r"[a-z0-9.%$]+", str(t).lower()):
        if len(w) <= 2 or w in _STOP:
            continue
        if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]                       # rates -> rate, cuts -> cut, renews -> renew
        out.add(w)
    return out


def already_alerted(title, alerted):
    """True if (almost) the same story was already alerted in the last 24h."""
    a = _words(title)
    if not a:
        return False
    for x in alerted:
        b = _words(x.get("title"))
        if not b:
            continue
        inter = len(a & b)
        if inter / len(a | b) >= 0.6 or (inter >= 4 and inter / min(len(a), len(b)) >= 0.8):
            return True
    return False


def run_watcher(st, now_utc, verbose=False, feeds=None):
    now_ny = now_utc.astimezone(NY)
    failed = False

    # 1) scheduled high-impact events starting within the next hour
    upcoming = []
    try:
        raw = get_calendar(st, now_utc)
        for dt, e in events_in_window(raw, None, now_utc, now_utc + timedelta(minutes=UPCOMING_MINUTES)):
            if e.get("impact") != "High":
                continue
            key = f"cal|{e.get('country')}|{e.get('title')}|{e.get('date')}"
            if key in st["sent"]:
                continue
            mins = max(1, int((dt - now_ny).total_seconds() // 60))
            upcoming.append((dt, mins, e, key))
    except Exception as e:
        failed = True
        print(f"Calendar error: {describe(e)}", file=sys.stderr)

    # 2) new headlines since the last runs
    fresh_all, candidates = [], []
    try:
        cutoff = now_utc - timedelta(minutes=FRESH_MINUTES)
        for t, src, pub in collect_headlines(feeds or watch_feeds(), max_age_hours=3, limit=200):
            if h(t) in st["seen"]:
                continue
            if pub is not None and pub < cutoff:
                continue
            fresh_all.append((t, src, pub))
            if KEYWORD_RE.search(t):
                candidates.append((t, src, pub))
    except Exception as e:
        failed = True
        print(f"Headlines error: {describe(e)}", file=sys.stderr)
    candidates = candidates[:60]

    sent_count = 0
    data = None
    ai_ok = True
    if upcoming or candidates:
        # Throttle: scheduled events always get analysed; news candidates wait if the AI
        # was called very recently or told us to slow down (they are kept for the next check).
        def _ts(key):
            try:
                return datetime.fromisoformat(st.get(key, ""))
            except ValueError:
                return None
        blocked = _ts("ai_block_until")
        last_ai = _ts("last_ai")
        throttled = bool(blocked and now_utc < blocked) or bool(
            last_ai and (now_utc - last_ai).total_seconds() < AI_MIN_INTERVAL)
        if throttled and not upcoming:
            ai_ok = False
        else:
            try:
                st["last_ai"] = now_utc.isoformat()
                data, _ = generate_json(alerts_prompt(
                    [(dt, m, e) for dt, m, e, _ in upcoming], candidates, st["alerted"], now_ny))
            except Exception as e:
                ai_ok, failed = False, True
                print(f"AI error: {describe(e)}", file=sys.stderr)
                if getattr(e, "code", None) == 429:
                    st["ai_block_until"] = (now_utc + timedelta(minutes=15)).isoformat()
    data = data or {}

    # scheduled alerts (sent even if the AI failed, just without analysis)
    by_ref = {}
    for it in data.get("scheduled") or []:
        try:
            by_ref[int(it.get("ref"))] = it
        except (TypeError, ValueError):
            pass
    for i, (dt, mins, e, key) in enumerate(upcoming):
        a = by_ref.get(i, {})
        when = f"{dt.strftime('%a %I:%M %p ET').replace(' 0', ' ')} (in {mins} min)"
        title = f"{e.get('country')} · {e.get('title')}"
        extra = ", ".join(x for x in (f"forecast {e.get('forecast')}" if e.get("forecast") else "",
                                      f"previous {e.get('previous')}" if e.get("previous") else "") if x)
        why = a.get("why") or ("High-impact scheduled release" + (f" ({extra})" if extra else ""))
        msg = alert_message("scheduled", title, when, a.get("where"), a.get("topic"), why,
                            a.get("effect"), a, None)
        send_telegram(msg, html_mode=True)
        st["sent"][key] = now_utc.isoformat()
        st["alerted"].append({"key": key, "title": title, "at": now_utc.isoformat()})
        sent_count += 1

    # breaking alerts: analyst proposes, checker reviews, only the survivors are sent
    dropped = []
    if ai_ok:
        proposed = [b for b in (data.get("breaking") or [])[:MAX_ALERTS_PER_RUN] if b.get("title")]
        if proposed:
            proposed, dropped = review_alerts(proposed, candidates, st, now_utc)
        for b in proposed:
            ek = str(b.get("event_key") or b.get("title") or "")
            if not b.get("title") or any(a.get("key") == ek for a in st["alerted"]) \
                    or already_alerted(b.get("title"), st["alerted"]):
                continue
            msg = alert_message("breaking", b.get("title"), b.get("when"), b.get("where"), b.get("topic"),
                                b.get("why"), b.get("effect"), b, b.get("source"))
            send_telegram(msg, html_mode=True)
            st["alerted"].append({"key": ek, "title": b.get("title"), "at": now_utc.isoformat()})
            sent_count += 1
        for t, _, _ in fresh_all:      # only mark as seen when the AI really looked
            st["seen"][h(t)] = now_utc.isoformat()
    print(f"Watcher: {len(fresh_all)} new headlines, {len(candidates)} checked, {sent_count} alerts sent, "
          f"{len(dropped)} removed by the checker.")
    if verbose and sent_count == 0:
        send_telegram(f"✅ Watcher ran: {len(fresh_all)} new headlines, {len(candidates)} checked, "
                      f"no new high-impact alerts. ({len(dropped)} removed by the checker.)")
    return failed


def test_alert():
    a = {"stocks": "bearish", "gold": "bullish", "dollar": "bullish"}
    send_telegram(alert_message(
        "breaking", "SAMPLE: President to speak on new tariffs", "Today 2:00 PM ET (in 28 min)",
        "White House, Washington", "Possible new tariffs on imports",
        "Tariff news can shift inflation and rate expectations fast",
        "Risk-off: pressure on Nasdaq futures; safe-haven demand lifts gold and the dollar", a,
        "Sample alert - not real news"), html_mode=True)


# --------------------------------------------------------------------- main
def main():
    now_utc = datetime.now(timezone.utc)
    mode = os.environ.get("FORCE_MODE", "").strip().lower()
    if mode == "test":
        test_alert()
        return
    st = load_state()
    prune_state(st, now_utc)
    failed = False
    try:
        if mode in SESSIONS:
            failed |= run_briefing(mode, force_open(mode, now_utc), st, now_utc)
        else:
            for key in SESSIONS:
                w = session_window(key, now_utc)
                if not w:
                    continue
                bkey = f"brief|{key}|{w[1].date().isoformat()}"
                if bkey in st["sent"]:
                    continue
                failed |= run_briefing(key, w[1], st, now_utc)
                st["sent"][bkey] = now_utc.isoformat()
            failed |= run_watcher(st, now_utc, verbose=(mode == "watch"))
    except Exception as e:
        failed = True
        print(f"Error: {describe(e)}", file=sys.stderr)
        try:
            send_telegram(f"Market agent error: {describe(e)}")
        except Exception:
            pass
    finally:
        save_state(st)
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
