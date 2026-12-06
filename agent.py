"""Morning market news agent.
Runs once, searches the web for market-moving news, sends a summary to Telegram.
Secrets come from environment variables (set in Render), never from this file.
"""
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

import anthropic
import requests

MODEL = "claude-sonnet-5-5"
NY = ZoneInfo("America/New_York")

ANTHROPIC_API_KEY = os.environ["ANTHROPIC_API_KEY"]
TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]


def is_send_time() -> bool:
    """Render cron runs in UTC, so we schedule two UTC hours and only
    continue when it is really 8 AM in New York (handles daylight saving)."""
    if os.environ.get("FORCE_RUN") == "1":
        return True
    return datetime.now(NY).hour == 8


def get_news_digest() -> str:
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    today = datetime.now(NY).strftime("%A, %B %d, %Y")

    prompt = f"""Today is {today} (New York time). Search the web for the most important
news from the last 24 hours that could move the US stock market today.

Cover, if relevant: overnight futures and global markets, major economic data
releases scheduled today, Federal Reserve and interest-rate news, big earnings
(reported or due today), geopolitical events, oil and gold moves, and major
company or sector news.

Format rules (plain text only, no markdown symbols like ** or #):
- Start with one line: the overall tone (bullish, bearish, mixed) and why.
- Then 5 to 8 short bullet lines starting with "-", most important first.
- Each bullet: what happened, and which part of the market it may affect.
- End with a line listing key scheduled events/times today (ET).
- Keep it under 3000 characters.
- This is information only, not investment advice. Do not tell me to buy or sell."""

    messages = [{"role": "user", "content": prompt}]
    tools = [{"type": "web_search_20250305", "name": "web_search", "max_uses": 6}]

    # Web searches can pause long turns; keep going until Claude finishes.
    for _ in range(5):
        response = client.messages.create(
            model=MODEL, max_tokens=2000, tools=tools, messages=messages
        )
        if response.stop_reason != "pause_turn":
            break
        messages.append({"role": "assistant", "content": response.content})

    text = "".join(b.text for b in response.content if b.type == "text").strip()
    if not text:
        raise RuntimeError("Claude returned no text")
    return f"Market news - {today}\n\n{text}"


def send_telegram(text: str) -> None:
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    # Telegram messages max out at 4096 characters, so split if needed.
    for i in range(0, len(text), 4000):
        r = requests.post(
            url,
            json={"chat_id": TELEGRAM_CHAT_ID, "text": text[i : i + 4000]},
            timeout=30,
        )
        r.raise_for_status()


def main() -> None:
    if not is_send_time():
        print("Not 8 AM in New York yet. Exiting.")
        return
    try:
        send_telegram(get_news_digest())
        print("Sent.")
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        try:
            send_telegram(f"Market news agent failed today: {type(e).__name__}")
        except Exception:
            pass
        sys.exit(1)


if __name__ == "__main__":
    main()
