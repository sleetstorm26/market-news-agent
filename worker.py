"""Always-on version of the market agent.

Runs forever on a small server (for example a Render "Background Worker").
Every couple of minutes it checks the news and the calendar and sends alerts;
it also sends the Asia / London / US open briefings 15 minutes before each open.
Uses the same code as agent.py. Secrets come from environment variables.
"""
import os
import sys
import time
from datetime import datetime, timezone, timedelta
from urllib.parse import quote_plus

import agent

POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "120"))
MAX_LOOPS = int(os.environ.get("WORKER_MAX_LOOPS", "0"))   # 0 = run forever (tests use a number)
agent.AI_MIN_INTERVAL = int(os.environ.get("AI_MIN_INTERVAL", "180"))

# Google News gets half of its searches each round, so no site is asked too often.
GOOGLE_WATCH = [agent.GOOGLE_NEWS + quote_plus(q) for q in agent.WATCH_SEARCHES + agent.BASE_SEARCHES]
GROUPS = [GOOGLE_WATCH[0::2], GOOGLE_WATCH[1::2]]


def feeds_for_round(n):
    return agent.STATIC_FEEDS + GROUPS[n % 2]


def log(msg):
    print(f"[{datetime.now(timezone.utc).strftime('%H:%M:%S')}] {msg}", flush=True)


def warm_up(st, now):
    """On start, mark everything currently in the feeds as already seen (no alerts)."""
    try:
        for t, _, _ in agent.collect_headlines(agent.watch_feeds(), max_age_hours=3, limit=400):
            st["seen"][agent.h(t)] = now.isoformat()
        log(f"Warm-up done: {len(st['seen'])} headlines marked as seen.")
    except Exception as e:
        log(f"Warm-up problem: {agent.describe(e)}")


def main():
    now = datetime.now(timezone.utc)
    st = {"sent": {}, "seen": {}, "alerted": []}
    warm_up(st, now)
    try:
        agent.send_telegram("✅ Always-on market watcher started. Checking every "
                            f"{POLL_SECONDS // 60 or 1} min.", silent=True)
    except Exception as e:
        log(f"Could not send start message: {agent.describe(e)}")

    loops, last_error_sent = 0, None
    while True:
        now = datetime.now(timezone.utc)
        try:
            agent.prune_state(st, now)
            for key in agent.SESSIONS:
                w = agent.session_window(key, now, early=0)   # exactly 15 min before the open
                if not w:
                    continue
                bkey = f"brief|{key}|{w[1].date().isoformat()}"
                if bkey in st["sent"]:
                    continue
                st["sent"][bkey] = now.isoformat()            # mark first: never send twice
                agent.run_briefing(key, w[1], st, now)
            agent.run_watcher(st, now, feeds=feeds_for_round(loops))
        except Exception as e:
            log(f"Error: {agent.describe(e)}")
            if last_error_sent is None or now - last_error_sent > timedelta(hours=1):
                last_error_sent = now
                try:
                    agent.send_telegram(f"⚠️ Market watcher error: {agent.describe(e)}", silent=True)
                except Exception:
                    pass
        loops += 1
        if MAX_LOOPS and loops >= MAX_LOOPS:
            return
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
