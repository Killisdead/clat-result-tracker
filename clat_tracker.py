#!/usr/bin/env python3
"""
CLAT 2027 notification tracker.

Watches ONLY the "Notifications" box on https://consortiumofnlus.ac.in/clat-2027/
and sends a Telegram message whenever a new item appears in it.
Items containing words like result / merit list / answer key get a 🚨 flag.

Setup:
    pip install requests beautifulsoup4 playwright
    playwright install chromium     (one-time download of the headless browser)
    set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID (see earlier steps)

Usage:
    python clat_tracker.py --dry-run --show   # print what it detects, send nothing
    python clat_tracker.py                    # check once
    python clat_tracker.py --loop 20          # check every 20 minutes
    python clat_tracker.py --notify-existing  # also alert for items present on first run

Optional env vars:
    CLAT_URL       page to watch (default: the CLAT 2027 page)
    CLAT_STATE     state file path (default: seen_notices.json)
    CLAT_KEYWORDS  regex for 🚨 flagged items
"""

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

URL = os.getenv("CLAT_URL", "https://consortiumofnlus.ac.in/clat-2027/")
STATE_FILE = Path(os.getenv("CLAT_STATE", "seen_notices.json"))
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; CLATNoticeTracker/1.0; personal use)"}
TIMEOUT = 30
FAIL_ALERT_AFTER = 3

IMPORTANT = re.compile(
    os.getenv("CLAT_KEYWORDS", r"result|merit\s*list|score\s*card|rank\s*list|answer\s*key|admit\s*card|counsel+ing"),
    re.I,
)


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def fetch(url):
    last = None
    for attempt in range(3):
        try:
            r = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
            r.raise_for_status()
            return r.text
        except requests.RequestException as e:
            last = e
            time.sleep(3 * (attempt + 1))
    raise last


USE_BROWSER = True


def fetch_rendered(url):
    """Load the page in a headless Chrome so JavaScript-filled lists are present."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        sys.exit("Playwright missing. Run:  pip install playwright   then   playwright install chromium")
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(user_agent=HEADERS["User-Agent"])
            page.goto(url, wait_until="networkidle", timeout=60000)
            page.wait_for_timeout(4000)  # let the notifications list finish loading
            return page.content()
        finally:
            browser.close()


def get_html(url):
    return fetch_rendered(url) if USE_BROWSER else fetch(url)


def clean(text):
    return " ".join(text.split())


def collect_items(node, base_url):
    """Return {key: (title, link)} for list entries inside node."""
    items = {}
    # 1) entries that are links
    for a in node.find_all("a"):
        title = clean(a.get_text(" ", strip=True))
        if len(title) < 4 or title.lower() == "notifications":
            continue
        href = (a.get("href") or "").strip()
        real = href and not href.startswith(("#", "javascript:", "mailto:", "tel:"))
        link = urljoin(base_url, href) if real else ""
        items.setdefault(f"{link}|{title}", (title, link))
    if len(items) >= 2:
        return items
    # 2) entries that are plain list items
    items = {}
    for li in node.find_all("li"):
        title = clean(li.get_text(" ", strip=True))
        if len(title) >= 4 and title.lower() != "notifications":
            items.setdefault(f"|{title}", (title, ""))
    return items


def extract_notifications(html, base_url):
    """Find the box headed 'Notifications' and return its entries."""
    soup = BeautifulSoup(html, "html.parser")
    for s in soup.find_all(string=re.compile(r"^\s*Notifications\s*$", re.I)):
        node = s.parent
        for _ in range(6):  # climb until the container holding the list
            node = node.parent
            if node is None:
                break
            items = collect_items(node, base_url)
            if len(items) >= 2:
                return items
    return {}


def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except json.JSONDecodeError:
            log("State file corrupted; starting fresh.")
    return {"seen": {}, "fails": 0, "fail_alerted": False}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False))


def send_telegram(text, dry_run=False):
    if dry_run or not (BOT_TOKEN and CHAT_ID):
        if not dry_run:
            log("Telegram not configured; printing instead.")
        print(text, "\n")
        return
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            json={"chat_id": CHAT_ID, "text": text},
            timeout=20,
        )
        if not r.ok:
            log(f"Telegram error {r.status_code}: {r.text[:200]}")
    except requests.RequestException as e:
        log(f"Telegram send failed: {e}")


def format_alert(title, link, total):
    flag = "🚨 IMPORTANT CLAT NOTIFICATION" if IMPORTANT.search(title) else "🆕 New CLAT notification"
    msg = f"{flag}\n\n{title}"
    if link:
        msg += f"\n{link}"
    msg += f"\n\nTotal notifications on site: {total}\n{URL}"
    return msg


def check_once(dry_run=False, notify_existing=False, show=False):
    state = load_state()
    first_run = not state["seen"]

    error = None
    current = {}
    try:
        current = extract_notifications(get_html(URL), URL)
        if not current:
            error = "Could not find the Notifications list on the page (layout changed, or it loads via JavaScript)."
    except Exception as e:  # noqa: BLE001
        error = str(e)

    if error:
        state["fails"] += 1
        log(f"Problem ({state['fails']}x): {error}")
        if state["fails"] >= FAIL_ALERT_AFTER and not state["fail_alerted"]:
            send_telegram(f"⚠️ CLAT tracker problem ({state['fails']} runs in a row):\n{error}", dry_run)
            state["fail_alerted"] = True
        if not dry_run:
            save_state(state)
        return

    if state["fail_alerted"]:
        send_telegram("✅ CLAT tracker is working again.", dry_run)
    state["fails"], state["fail_alerted"] = 0, False

    if show:
        log(f"Detected {len(current)} notifications:")
        for title, link in current.values():
            print(f"  - {title}  {link}")

    new = {k: v for k, v in current.items() if k not in state["seen"]}
    log(f"{len(current)} notifications on site, {len(new)} new.")

    if first_run and not notify_existing:
        log("First run: saving current list as baseline (no alerts).")
        if new:
            send_telegram(
                f"✅ CLAT tracker started. Currently {len(current)} notifications on the site. "
                "You'll be alerted when a new one appears.",
                dry_run,
            )
    else:
        for key, (title, link) in new.items():
            send_telegram(format_alert(title, link, len(current)), dry_run)
            time.sleep(1)

    if not dry_run:
        for key, (title, link) in new.items():
            state["seen"][key] = {"title": title, "first_seen": datetime.now().isoformat(timespec="seconds")}
        save_state(state)


def main():
    p = argparse.ArgumentParser(description="CLAT notification tracker")
    p.add_argument("--loop", type=int, metavar="MIN", help="repeat every MIN minutes (15 or more)")
    p.add_argument("--dry-run", action="store_true", help="print alerts, don't send or save")
    p.add_argument("--notify-existing", action="store_true", help="alert for everything on first run")
    p.add_argument("--show", action="store_true", help="print the notifications it detected")
    p.add_argument("--no-browser", action="store_true", help="plain download instead of headless Chrome")
    args = p.parse_args()
    global USE_BROWSER
    USE_BROWSER = not args.no_browser

    if not args.loop:
        check_once(args.dry_run, args.notify_existing, args.show)
        return
    if args.loop < 15:
        sys.exit("Please use an interval of 15 minutes or more to be polite to the server.")
    while True:
        check_once(args.dry_run, args.notify_existing, args.show)
        time.sleep(args.loop * 60)


if __name__ == "__main__":
    main()
