"""Is Tim's YouTube channel live right now? Writes live.json for the FCWXTH website's LIVE NOW banner.

Runs beside post.py, never inside it: any failure here is printed and swallowed, so it can
never count as a posting failure, delay an alert or raise a phone alarm.
Three answers: live, not live, or unknown. Unknown leaves live.json alone, and the website
hides the banner once "checked" is 15 minutes old.
"""
import json
import re
import sys
import time
from pathlib import Path

import requests

OUT = Path(__file__).resolve().parent / "live.json"
CHANNEL = "@timhaithcockweather"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; weather-page live check)",
           "Accept-Language": "en-US,en;q=0.9"}


def read_page(html: str):
    """True = live, False = not live, None = can't tell (blocked or changed page).

    Reads the channel's Live tab. The /live address looks simpler, but YouTube shows GitHub's
    servers a sign-in page there whenever a channel IS live (tested 2026-12-30)."""
    if not re.search(r'<link rel="canonical" href="https://www\.youtube\.com/channel/UC', html):
        return None
    return "THUMBNAIL_OVERLAY_BADGE_STYLE_LIVE" in html     # scheduled streams carry a different badge


def check(channel: str = CHANNEL):
    r = requests.get(f"https://www.youtube.com/{channel}/streams", headers=HEADERS, timeout=(8, 12))
    r.raise_for_status()
    return read_page(r.text)


def main() -> int:
    try:
        live = check()
        if live is None:
            print("[live_check] could not tell - live.json left alone")
            return 0
        OUT.write_text(json.dumps({"live": live, "checked": int(time.time())}) + "\n", encoding="utf-8")
        print(f"[live_check] live={live}")
    except Exception as exc:  # noqa: BLE001 - must never disturb the poster
        print(f"[live_check] skipped ({type(exc).__name__})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
