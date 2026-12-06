"""Morning market news agent (free version).
Uses Gemini + Google Search to find market-moving news, then sends a summary
to Telegram. Secrets come from environment variables, never from this file.
"""
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
from google import genai
from google.genai import types

MODEL = "gemini-2.5-flash"
NY = ZoneInfo("America/New_York")

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]


def is_send_time() -> bool:
    """The schedule runs at two UTC hours; only continue when it is really
    8 AM in New York (handles daylight saving). FORCE_RUN=1 skips the check."""
    if os.environ.get("FORCE_RUN") == "1":
        return True
    return datetime.now(NY).hour == 8


def get_news_digest() -> str:
    client = genai.Client(api_key=GEMINI_API_KEY)
    today = datetime.now(NY).strftime("%A, %B %d, %Y")

    prompt = f"""Today is {today} (New York time). Search the web for the most important
news from the last 24 hours, including overnight Asia and Europe, that could move the
US stock market today.

Cover, if relevant: overnight futures and global markets, major economic data
releases scheduled today, Federal Reserve and interest-rate news, big earnings
(reported or due today), geopolitical events, oil and gold moves, and major
company or sector news.

Format rules (plain text only, no markdown symbols like ** or #):
- Start with one line: the overall tone (bullish, bearish, mixed) and why.
- Then 5 to 8 short bullet lines starting with "-", most market-moving first.
- Each bullet: what happened, and which part of the market it may affect.
- End with a line listing key scheduled events/times today (ET).
- Keep it under 3000 characters.
- This is information only, not investment advice. Do not tell me to buy or sell."""

    response = client.models.generate_content(
        model=MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(
            tools=[types.Tool(google_search=types.GoogleSearch())],
        ),
    )
    text = (response.text or "").strip()
    if not text:
        raise RuntimeError("Gemini returned no text")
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
        # Print the error type, Google's status code and a short message.
        # (Never print keys or tokens.)
        detail = (
            f"{type(e).__name__} code={getattr(e, 'code', '')} "
            f"status={getattr(e, 'status', '')} "
            f"{str(getattr(e, 'message', ''))[:250]}"
        )
        print(f"Error: {detail}", file=sys.stderr)
        try:
            send_telegram(f"Market news agent failed today: {detail}")
        except Exception:
            pass
        sys.exit(1)


if __name__ == "__main__":
    main()
