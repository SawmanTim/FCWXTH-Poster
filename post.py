#!/usr/bin/env python3
"""
FCWXTH Poster — self-hosted replacement for the IFTTT "RSS -> Facebook Page" applets.

Sources (all configured in feeds.yaml):
  A. RSS.app agency reposts
  B. Official direct feeds (NHC) + USGS significant earthquakes
  C. IEM office feeds (currently DISABLED in feeds.yaml)
  D. Per-county NWS watch/warning alerts  -> CONSOLIDATED into one post per event
  E. Weather-condition & sunset posts (NWS obs + astral)
  G. Community Service Alerts (state-wide non-weather emergencies)
  Station: personal WU station KALPHILC8 — conditions card, rain, heat/cold tiers
  Extras: NASA APOD, SWPC space weather, Drought Monitor, SPC mesoscale discussions

Improvements over IFTTT:
  * One post per alert event listing every affected county (no more 27-message floods)
  * Real photo/map attachment (IFTTT's "create status message" was text-only)

Run modes:
  python post.py            # normal: post new items
  python post.py --seed     # mark everything currently present as "seen" WITHOUT posting
                            #   (use this ONCE on first run so you don't blast the backlog)
  python post.py --dry-run  # show what WOULD be posted, but don't call Facebook

Facebook tokens come from env vars, one long-lived Page token per page:
  FB_TOKEN_FCWXTH , FB_TOKEN_PVFD   (named FB_TOKEN_<PAGEKEY> from feeds.yaml `pages`)
Other keys (also env vars / GitHub secrets): WU_API_KEY.
"""

from __future__ import annotations

import argparse
import calendar
import html
import json
import math
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import feedparser
import requests
import yaml
from astral import LocationInfo
from astral.sun import sun

import acurite

# Windows consoles default to cp1252 and crash on emoji/special chars in posts.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "feeds.yaml"
STATE_PATH = ROOT / "state.json"
GRAPH_VERSION = os.environ.get("GRAPH_VERSION", "v26.0")   # v21.0 is removed 2027-01-21
ALERTS_API = "https://api.weather.gov/alerts/active"
# NWS asks clients to say who they are. The repo page does that without putting
# a personal email address in public code.
USER_AGENT = "FCWXTH-Poster/1.0 (+https://github.com/SawmanTim/FCWXTH-Poster)"

# How many seen-IDs to keep per source before trimming (keeps state.json small).
MAX_SEEN_PER_SOURCE = 400


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


# Env vars whose VALUES must never reach the log. Redacting the literal value is
# the last line of defence: it catches a leak through a path no pattern anticipated.
_SECRET_ENV = ("WU_API_KEY", "NASA_API_KEY", "ACURITE_PASSWORD",
               "FB_TOKEN_FCWXTH", "FB_TOKEN_PVFD", "GH_TOKEN")


def scrub_secrets(s) -> str:
    """Mask credentials in text that gets logged. urllib3/requests exception
    messages can include the FULL request URL — query string and all — so a
    WU/NASA outage would otherwise print the key into the Actions log. The
    AcuRite client POSTs a password in a JSON body, which can likewise surface
    in an exception, so JSON credential fields are masked too."""
    out = re.sub(r"(apiKey|api_key|access_token)=[^&\s\"']+", r"\1=****",
                 str(s), flags=re.I)
    out = re.sub(r'("(?:password|token|token_id|access_token)"\s*:\s*")[^"]*(")',
                 r"\1****\2", out, flags=re.I)
    for name in _SECRET_ENV:
        val = os.environ.get(name)
        if val and len(val) >= 6:
            out = out.replace(val, "****")
    return out


def load_config() -> dict:
    with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def load_state() -> dict:
    if STATE_PATH.exists():
        with open(STATE_PATH, "r", encoding="utf-8") as fh:
            try:
                return json.load(fh)
            except json.JSONDecodeError as exc:
                # NEVER fall back to {} — an empty state would re-post every
                # feed's whole backlog. Refuse loudly instead; run.yml restores
                # the last committed copy and the next cycle recovers.
                log(f"FATAL: state.json is corrupted ({exc}). Refusing to run "
                    "with no memory — run.yml will restore the committed copy.")
                raise
    return {}


def save_state(state: dict) -> None:
    # trim each source's seen list to the most recent N
    for key, val in state.items():
        if isinstance(val, list) and len(val) > MAX_SEEN_PER_SOURCE:
            state[key] = val[-MAX_SEEN_PER_SOURCE:]
    tmp = STATE_PATH.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=1)
    tmp.replace(STATE_PATH)


def strip_html(text: str) -> str:
    if not text:
        return ""
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</p>", "\n\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    return re.sub(r"[ \t]+\n", "\n", text).strip()


def clean_nws_product(text: str) -> str:
    """Strip raw NWS transmission noise (WMO header, AWIPS id, 000, $$) from a
    product so it reads cleanly on Facebook."""
    out = []
    for i, ln in enumerate(text.split("\n")):
        s = ln.strip()
        if s == "000" or s == "$$":
            continue
        if re.match(r"^[A-Z]{4}\d{2} [A-Z]{4} \d{6}$", s):   # e.g. ABNT20 KNHC 212309
            continue
        if i < 4 and re.match(r"^[A-Z]{3,6}$", s):           # AWIPS id near top, e.g. TWOAT
            continue
        out.append(ln)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def entry_image(entry) -> str | None:
    """Best-effort extraction of an image URL from a feed entry."""
    url = None
    for enc in getattr(entry, "enclosures", []) or []:
        if str(enc.get("type", "")).startswith("image") and enc.get("href"):
            url = enc["href"]
            break
    if not url:
        for mc in getattr(entry, "media_content", []) or []:
            if mc.get("url") and (mc.get("medium") == "image"
                                  or str(mc.get("type", "")).startswith("image")):
                url = mc["url"]
                break
    if not url:
        for mt in getattr(entry, "media_thumbnail", []) or []:
            if mt.get("url"):
                url = mt["url"]
                break
    if not url:
        body = ""
        if getattr(entry, "content", None):
            body = entry.content[0].get("value", "")
        body = body or getattr(entry, "summary", "")
        m = re.search(r'<img[^>]+src="([^"]+)"', body or "", flags=re.I)
        url = m.group(1) if m else None
    # feeds HTML-encode the URL (&amp;); decode so the link actually works
    return html.unescape(url) if url else None


def render(template: str, *, title="", content="", url="", image="") -> str:
    # {image} renders empty — the image is ATTACHED, not printed as a URL
    out = (template
           .replace("{title}", title or "")
           .replace("{content}", content or "")
           .replace("{url}", url or "")
           .replace("{image}", ""))
    # collapse the runs of blank lines the old templates left behind
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()


def entry_uid(entry) -> str:
    return (getattr(entry, "id", "") or getattr(entry, "link", "")
            or getattr(entry, "title", "")).strip()


def append_seen(state: dict, key: str, new_ids: list) -> None:
    """Record newly-seen IDs by APPENDING them, keeping the list oldest-first.
    Order matters: save_state trims each list to its last N entries, so an
    ordered list guarantees the trim drops the OLDEST ids. (The old
    list(set.union(...)) approach shuffled the list, so the trim could evict a
    recent, still-active id — and that item would be re-posted as 'new'.)"""
    state[key] = state.get(key, []) + new_ids


# --------------------------------------------------------------------------- #
# Facebook Graph API
# --------------------------------------------------------------------------- #
FB_RETRIES = 3                 # total attempts for a TRANSIENT Graph failure
FB_RETRY_BACKOFF = (3, 8)      # seconds to wait before attempts 2 and 3
OUTBOX_KEY = "fb_outbox"       # state.json list of posts waiting for another try
OUTBOX_MAX = 150
OUTBOX_ROUTINE_PER_CYCLE = 10  # after an outage, don't dump a day of posts at once
# Problems with the PAGE (token, permission, rate limit), not with one post:
# every other post to that page would fail the same way, so stop and wait.
_FB_PAGE_CODES = {4, 10, 17, 32, 102, 190, 341, 368, 613}


def _fb_transient(resp) -> bool:
    """True only for errors worth retrying: any 5xx, plus Facebook's generic
    code 1 ("unknown error") and code 2 ("service temporarily unavailable"),
    which it hands back for momentary server-side hiccups on photo uploads —
    e.g. the 500 code-1 "reduce the amount of data" blip that lost a card on
    2026-07-19. Real 4xx problems (190 expired token, bad request) are NOT
    retried: retrying those just burns cycles and hides the true cause."""
    if resp.status_code >= 500:
        return True
    return _fb_code(resp) in (1, 2)


def _fb_code(resp) -> int | None:
    try:
        return (resp.json().get("error") or {}).get("code")
    except (ValueError, AttributeError):
        return None


def _never_sent(exc) -> bool:
    """True when the connection was never made, so Facebook cannot have the post."""
    return (isinstance(exc, requests.exceptions.ConnectTimeout)
            or any(w in str(exc) for w in ("NewConnectionError", "NameResolutionError",
                                           "getaddrinfo")))


def _same_text(a: str, b: str) -> bool:
    def norm(t):
        return re.sub(r"\W+", "", t or "")
    return bool(norm(a)) and norm(a) == norm(b)


class Facebook:
    def __init__(self, page_ids: dict, dry_run: bool = False,
                 state: dict | None = None, checkpoint=None):
        self.state = state if state is not None else {}
        self.checkpoint = checkpoint or (lambda: None)   # saves state.json
        self.down: set = set()   # pages Facebook is refusing THIS cycle
        self.page_ids = page_ids                 # {"FCWXTH": "4237...", ...}
        self.dry_run = dry_run
        self.tokens = {k: os.environ.get(f"FB_TOKEN_{k}") for k in page_ids}
        self.failures = 0   # posts that were LOST (bad/missing token, FB error);
                            # main() exits non-zero so the workflow can alert

    def _token(self, page_key: str) -> str | None:
        return self.tokens.get(page_key)

    def selftest(self, page_key: str) -> bool:
        """Post an UNPUBLISHED (draft) post to verify the token + permissions.
        Unpublished posts are visible only in Meta Business Suite, never public."""
        page_id = self.page_ids[page_key]
        token = self._token(page_key)
        if not token:
            log(f"  [{page_key}] NO TOKEN set — add secret FB_TOKEN_{page_key}")
            return False
        msg = ("✅ FCWXTH Poster self-test — UNPUBLISHED draft confirming PHOTO "
               "posting works (safe to delete).")
        test_img = ("https://mesonet.agron.iastate.edu/plotting/auto/plot/208/"
                    "network:WFO::wfo:MOB::year:2026::phenomenav:FL::"
                    "significancev:W::etn:0037::opt:single::_r:t::dpi:100.png")
        try:
            im = requests.get(test_img, timeout=30, headers={"User-Agent": USER_AGENT})
            if im.status_code != 200 or \
                    not im.headers.get("content-type", "").startswith("image"):
                log(f"  [{page_key}] test image fetch failed (HTTP {im.status_code}) "
                    "— can't run the photo test")
                return False
            r = requests.post(
                f"https://graph.facebook.com/{GRAPH_VERSION}/{page_id}/photos",
                data={"caption": msg, "published": "false", "access_token": token},
                files={"source": ("test.png", im.content, "image/png")},
                timeout=60)
            if r.status_code >= 400:
                log(f"  [{page_key}] PHOTO FAILED: {r.status_code} {r.text[:300]}")
                return False
            log(f"  [{page_key}] OK — unpublished PHOTO draft created "
                f"(id={r.json().get('id','?')}). Check Meta Business Suite drafts.")
            # The duplicate-post guard reads the page's recent posts back.
            readable = self._recent_posts(page_key) is not None
            log(f"  [{page_key}] duplicate guard: "
                + ("OK — can read recent posts" if readable else
                   "WARNING — cannot read recent posts (pages_read_engagement?)"))
            return True
        except requests.RequestException as exc:
            log(f"  [{page_key}] ERROR: {exc}")
            return False

    def _recent_posts(self, page_key: str) -> list | None:
        """The page's latest posts, or None if Facebook won't say."""
        try:
            r = requests.get(
                f"https://graph.facebook.com/{GRAPH_VERSION}/"
                f"{self.page_ids[page_key]}/published_posts",
                params={"fields": "message,created_time", "limit": 25,
                        "access_token": self._token(page_key)}, timeout=20)
            if r.status_code != 200:
                return None
            data = r.json().get("data")
            return data if isinstance(data, list) else None
        except (requests.RequestException, ValueError, AttributeError):
            return None    # never log the exception: its URL carries the token

    def _landed(self, page_key: str, message: str, since: float) -> bool | None:
        """Did this post reach the page after all? True / False / None (can't tell).

        WHY: when Facebook answers too slowly the post is often already up.
        Blindly sending it again is what put up to 3 copies on the page."""
        for wait in (3, 6):          # a new post can take a moment to be listed
            time.sleep(wait)
            posts = self._recent_posts(page_key)
            if posts is None:
                return None
            for p in posts:
                try:
                    made = datetime.strptime(p.get("created_time", ""),
                                             "%Y-%m-%dT%H:%M:%S%z").timestamp()
                except ValueError:
                    continue
                if made >= since - 120 and _same_text(p.get("message", ""), message):
                    return True
        return False

    def _graph_post(self, page_key: str, message: str, edge: str, attempts: int,
                    **kwargs) -> tuple:
        """POST to the page. Returns (result, response):
        "ok", "http" (Facebook refused it; see response), "unsent" (it certainly
        did not go out) or "unsure" (it may have; do NOT just send it again)."""
        url = f"https://graph.facebook.com/{GRAPH_VERSION}/{self.page_ids[page_key]}/{edge}"
        started = time.time()
        result, r = "unsent", None
        for attempt in range(1, attempts + 1):
            if attempt > 1:
                time.sleep(FB_RETRY_BACKOFF[min(attempt - 2, len(FB_RETRY_BACKOFF) - 1)])
                log(f"  retrying Facebook ({attempt}/{attempts})")
            try:
                r = requests.post(url, **kwargs)
            except requests.RequestException as exc:
                r = None
                log(f"  no answer from Facebook: {type(exc).__name__}")
                result = "unsent"
                if _never_sent(exc):
                    continue
                landed = self._landed(page_key, message, started)
                if landed:
                    log("  the post did go through — not sending it again")
                    return "ok", None
                if landed is None:
                    return "unsure", None
                continue
            if r.status_code < 400:
                return "ok", r
            result = "http"
            if _fb_code(r) == 506:      # "Duplicate status message": it's already up
                log("  Facebook says this is already posted")
                return "ok", None
            if not _fb_transient(r):
                return result, r
            log(f"  transient Graph error {r.status_code}")
            if self._landed(page_key, message, started):
                log("  the post did go through — not sending it again")
                return "ok", None
        return result, r

    @staticmethod
    def _fetch_image(image_url) -> tuple:
        """Download the first image that works. Returns (response or None,
        url worth handing to Facebook to try itself, or None)."""
        urls = [image_url] if isinstance(image_url, str) else list(image_url or [])
        leftover = None
        for u in urls:
            try:
                im = requests.get(u, timeout=30, headers={"User-Agent": USER_AGENT})
            except requests.RequestException:
                leftover = leftover or u
                continue
            if im.status_code == 200 and \
                    im.headers.get("content-type", "").startswith("image"):
                return im, None
            if im.status_code not in (400, 404, 410):   # those mean: no such image
                leftover = leftover or u
        return None, leftover

    def _send(self, page_key: str, message: str, image_url=None,
              image_bytes: bytes | None = None, attempts: int = FB_RETRIES) -> str:
        """One delivery. Returns "ok", "unsure", "retry" (page or network trouble)
        or "reject" (Facebook refused this particular post)."""
        token = self._token(page_key)
        if not token:
            log(f"  NO TOKEN for {page_key} — add secret FB_TOKEN_{page_key}")
            self.down.add(page_key)
            return "retry"
        photo = None
        if image_bytes is not None:
            photo = dict(data={"caption": message, "access_token": token},
                         files={"source": ("card.png", image_bytes, "image/png")},
                         timeout=60)
        elif image_url:
            # Upload the actual BYTES (multipart "source"). Far more reliable than
            # url= and hoping Facebook's scraper fetches it — dynamic images like
            # the IEM maps often fail via url=.
            im, leftover = self._fetch_image(image_url)
            if im is not None:
                photo = dict(data={"caption": message, "access_token": token},
                             files={"source": ("map.png", im.content,
                                               im.headers.get("content-type", "image/png"))},
                             timeout=60)
            elif leftover:
                photo = dict(data={"url": leftover, "caption": message,
                                   "access_token": token}, timeout=30)
            else:
                log("  no map/image available — posting as text")
        result, r = "http", None
        if photo:
            result, r = self._graph_post(page_key, message, "photos", attempts, **photo)
            if result == "http" and image_bytes is None and not self._page_trouble(r):
                log(f"  photo post failed ({r.status_code}); retrying as text")
                photo = None
        if not photo:
            result, r = self._graph_post(
                page_key, message, "feed", attempts,
                data={"message": message, "access_token": token}, timeout=30)
        if result == "ok":
            pid = "?"
            try:
                pid = r.json().get("id", "?") if r is not None else "?"
            except (ValueError, AttributeError):
                pass
            log(f"  posted to {page_key} (id={pid})")
            return "ok"
        if result == "http":
            log(f"  ERROR posting to {page_key}: {r.status_code} "
                f"{scrub_secrets(r.text[:200])}")
            if not self._page_trouble(r) and not _fb_transient(r):
                return "reject"
        else:
            log(f"  ERROR posting to {page_key}: "
                + ("Facebook could not be reached" if result == "unsent" else
                   "no answer, and could not check whether the post went up"))
        self.down.add(page_key)
        return "unsure" if result == "unsure" else "retry"

    @staticmethod
    def _page_trouble(resp) -> bool:
        code = _fb_code(resp)
        return (resp.status_code in (401, 429) or code in _FB_PAGE_CODES
                or (isinstance(code, int) and 200 <= code <= 299))

    def post(self, page_key: str, message: str, image_url=None, *,
             ttl: float = 86400, expires: float | None = None,
             urgent: bool = False, alert_id: str = "") -> bool:
        """Post, or on failure keep it in the outbox (state.json) for later cycles.

        Callers mark an item as seen whether or not this succeeds — before the
        outbox existed, a Facebook outage during a tornado warning therefore lost
        the warning for good. `ttl`/`expires` say when it is too old to be worth
        posting. `image_url` may be a list: the first one that works is used."""
        if self.dry_run:
            log(f"  [DRY-RUN] -> {page_key}: {message[:90]!r} "
                f"{'(+image)' if image_url else ''}")
            return True
        result = "retry" if page_key in self.down else \
            self._send(page_key, message, image_url)
        if result != "ok":
            self.failures += 1
            now = time.time()
            box = self.state.setdefault(OUTBOX_KEY, [])
            box.append({"page": page_key, "message": message, "image": image_url,
                        "created": int(now), "expires": int(expires or now + ttl),
                        "urgent": urgent, "alert_id": alert_id, "tries": 1,
                        "next": int(now + (0 if urgent else 120)),
                        "check": result == "unsure"})
            while len(box) > OUTBOX_MAX:      # drop the oldest routine post first
                box.remove(next((x for x in box if not x["urgent"]), box[0]))
            log(f"  saved for another try ({len(box)} waiting)")
        self.checkpoint()
        return result == "ok"

    def drop_inactive_alerts(self, prefix: str, active_ids: set) -> None:
        """A waiting alert that NWS has since cancelled, replaced or let expire
        must not go up late."""
        box = self.state.get(OUTBOX_KEY)
        if not box:
            return
        keep = [x for x in box if not x["alert_id"].startswith(prefix)
                or x["alert_id"][len(prefix):] in active_ids]
        if len(keep) != len(box):
            log(f"[outbox] {len(box) - len(keep)} waiting alert(s) no longer active — dropped")
            self.state[OUTBOX_KEY] = keep

    def flush_outbox(self) -> None:
        """Retry waiting posts, alerts first. Called once per cycle."""
        box = self.state.get(OUTBOX_KEY)
        if not box or self.dry_run:
            return
        routine = 0
        for x in sorted(box, key=lambda x: (not x["urgent"], x["created"])):
            now = time.time()
            page = x["page"]
            if now >= x["expires"] or page not in self.page_ids:
                log(f"[outbox] ERROR: gave up on a {page} post (too old now): "
                    f"{x['message'][:70]!r}")
                self.failures += 1
                box.remove(x)
                continue
            if page in self.down or now < x["next"]:
                continue
            if not x["urgent"]:
                if routine >= OUTBOX_ROUTINE_PER_CYCLE:
                    continue
                routine += 1
            log(f"[outbox] trying again on {page}: {x['message'][:70]!r}")
            result = None
            if x["check"]:
                landed = self._landed(page, x["message"], x["created"])
                if landed:
                    log("  it was already on the page")
                    result = "ok"
                elif landed is None and not x["urgent"]:
                    result = "unsure"    # a missing routine post beats a double one
            if result is None:           # a missing WARNING is the worse mistake
                result = self._send(page, x["message"], x["image"], attempts=1)
            if result == "ok":
                box.remove(x)
            else:
                self.failures += 1
                x["tries"] += 1
                x["check"] = x["check"] or result == "unsure"
                x["next"] = int(time.time() + (
                    0 if x["urgent"] else min(60 * 2 ** min(x["tries"], 6), 900)))
                if result == "reject" and x["tries"] >= 4:
                    log("[outbox] ERROR: Facebook keeps refusing this post — gave up")
                    box.remove(x)
            self.checkpoint()

    def post_bytes(self, page_key: str, message: str, image_bytes: bytes) -> bool:
        """Post a locally-generated image (raw PNG bytes) with a caption. Not kept
        in the outbox: the conditions card retries itself with FRESH numbers."""
        if self.dry_run:
            log(f"  [DRY-RUN] -> {page_key}: {message[:80]!r} (+generated image)")
            return True
        result = "retry" if page_key in self.down else \
            self._send(page_key, message, image_bytes=image_bytes)
        if result != "ok":
            self.failures += 1
        # "unsure" counts as done: the retry would carry a new time, so it could
        # not be recognised as the same card and would go up twice.
        return result in ("ok", "unsure")


# --------------------------------------------------------------------------- #
# Feed fetching
# --------------------------------------------------------------------------- #
class SourceHealth:
    """What each source did this cycle; check_sources() turns it into phone alarms."""
    def __init__(self):
        self.seen: dict = {}

    def report(self, name: str, ok, *, url: str = "", newest: float | None = None,
               quiet_days: float | None = None) -> None:
        """`newest` = when the source last published something (epoch seconds);
        `quiet_days` = how long without anything new is NOT normal for it."""
        host = re.sub(r"^https?://([^/]+).*$", r"\1", url)
        self.seen[name] = {"ok": bool(ok), "host": host, "newest": newest,
                           "quiet_days": quiet_days}


SOURCES = SourceHealth()


def _newest_entry(parsed) -> float | None:
    times = [calendar.timegm(e["published_parsed"]) for e in (parsed.entries if parsed else [])
             if e.get("published_parsed")]
    return max(times) if times else None


def fetch_feed(url: str):
    try:
        resp = requests.get(url, timeout=30, headers={"User-Agent": USER_AGENT})
        resp.raise_for_status()
        return feedparser.parse(resp.content)
    except requests.RequestException as exc:
        log(f"  fetch failed {url}: {exc}")
        return None


def process_simple_feed(item, fb, state, *, seed, attach_image,
                        match_any=None):
    """Groups A, B, C — one post per new entry (C also keyword-filters)."""
    key = item["url"]
    # A feed we have never read before: remember what's on it, post only what
    # comes next. Otherwise adding a feed would post its whole backlog.
    first_time = key not in state
    seen = set(state.get(key, []))
    parsed = fetch_feed(item["url"])
    # These feeds always list something, so an empty one is broken, not quiet.
    SOURCES.report(item["name"], parsed and parsed.entries, url=item["url"],
                   newest=_newest_entry(parsed), quiet_days=item.get("quiet_after_days"))
    if not parsed or (first_time and not parsed.entries):
        return
    for entry in reversed(parsed.entries):       # oldest first
        uid = entry_uid(entry)
        if not uid or uid in seen:
            continue
        # Remember it NOW: if a later entry crashes this loop, the ones already
        # posted must not come around again on the next cycle.
        seen.add(uid)
        append_seen(state, key, [uid])

        title = strip_html(getattr(entry, "title", ""))
        body = ""
        # `text: summary` = the feed's short summary, for blogs whose full entry is
        # a whole article.
        if getattr(entry, "content", None) and item.get("text") != "summary":
            body = entry.content[0].get("value", "")
        content = strip_html(body or getattr(entry, "summary", ""))
        if item.get("clean") == "nws":
            content = clean_nws_product(content)
        link = getattr(entry, "link", "")

        # optional skip (e.g. NHC's redundant "no tropical cyclones" status line)
        skip = item.get("skip_title_contains")
        if skip and skip.lower() in title.lower():
            continue

        # Group C keyword filter: only post if a watched county is mentioned
        if match_any:
            haystack = f"{title}\n{content}".lower()
            if not any(c.lower() in haystack for c in match_any):
                continue

        if seed or first_time:
            continue  # record as seen, don't post

        base = render(item["template"], title=title, content=content, url=link)
        # a feed may pin a fixed image (e.g. the NHC outlook graphic); else use the entry's
        img = item.get("image") or (entry_image(entry) if attach_image else None)
        log(f"[{item['name']}] new: {title[:70]!r}")
        for pk in item["pages"]:
            footer = FOOTERS.get(pk, "")
            msg = f"{base}\n\n{footer}" if footer else base
            fb.post(pk, msg, img)


def zone_from_url(u: str) -> str:
    # affectedZones look like ".../zones/county/ALC059" or ".../zones/forecast/ALZ001"
    m = re.search(r"([A-Z]{2}[CZ]\d{3})\s*$", u or "")
    return m.group(1) if m else ""


# GOLD-STANDARD footer appended to EVERY post, per target page:
#     <our sign-off>
#     (blank line)
#     <our hashtags>
# Any hashtags from an outside source stay in the post body, ABOVE this footer.
FOOTERS = {
    "FCWXTH": 'Provided by your local "Franklin County Weather Staff"\n#FCWXTH #THWX',
    "PVFD":   'Provided by your local "Paden Fire & Rescue Department Staff"\n#PVFRD #THWX',
}


def _param(props: dict, key: str) -> str | None:
    v = (props.get("parameters") or {}).get(key)
    if isinstance(v, list) and v:
        return str(v[0]).strip()
    return None


def ibw_tags(props: dict) -> list[str]:
    """Impact-Based Warning tags — the pro details NWS attaches to warnings."""
    tags: list[str] = []
    tdt = (_param(props, "tornadoDamageThreat") or "").upper()
    if tdt == "CATASTROPHIC":
        tags.append("*** TORNADO EMERGENCY ***")
    elif tdt == "CONSIDERABLE":
        tags.append("*** PARTICULARLY DANGEROUS SITUATION ***")
    fft = (_param(props, "flashFloodDamageThreat") or "").upper()
    if fft == "CATASTROPHIC":
        tags.append("*** FLASH FLOOD EMERGENCY ***")
    elif fft == "CONSIDERABLE":
        tags.append("*** CONSIDERABLE flash flood threat ***")
    det = _param(props, "tornadoDetection")
    if det:
        tags.append(f"Tornado: {det.title()}")
    dmg = _param(props, "thunderstormDamageThreat")
    if dmg:
        tags.append(f"Wind damage threat: {dmg.title()}")
    hail = _param(props, "maxHailSize")
    if hail and hail not in ("0.00", "0"):
        tags.append(f'Max hail: {hail}"')
    wind = _param(props, "maxWindGust")
    if wind and wind not in ("0", "0 MPH"):
        tags.append(f"Max wind gust: {wind}")
    return tags


def _iso_epoch(value) -> float | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def iem_map_url(props: dict) -> list | None:
    """IEM Autoplot #208 map image URL(s) from the alert's VTEC code, best first.

    IEM files an event under the year it was ISSUED. The start time in the code
    can't give that: an update to an event already under way carries
    000000T0000Z, which used to ask for the year 2000 and lost the map."""
    for v in (props.get("parameters") or {}).get("VTEC", []) or []:
        m = re.search(r"/[A-Z]\.[A-Z]{3}\.([A-Z]{4})\.([A-Z]{2})\.([A-Z])\.(\d{4})\."
                      r"(\d{2})(\d{4})T\d{4}Z-(\d{2})(\d{4})T", v)
        if not m:
            continue
        office, ph, sig, etn, y1, md1, y2, md2 = m.groups()
        wfo = office[1:]                        # KHUN -> HUN
        years = [2000 + int(y1)] if md1 != "0000" else []
        for field in ("sent", "onset"):
            ts = _iso_epoch(props.get(field))
            if ts:
                years.append(datetime.fromtimestamp(ts, timezone.utc).year)
        if not years:
            years = [2000 + int(y2) if md2 != "0000"
                     else datetime.now(timezone.utc).year]
        year = min(years)
        tries = [year]
        sent = datetime.fromtimestamp(_iso_epoch(props.get("sent")) or time.time(),
                                      timezone.utc)
        if sent.month == 1 and sent.year == year:
            tries.append(year - 1)              # still running from last year?
        return ["https://mesonet.agron.iastate.edu/plotting/auto/plot/208/"
                f"network:WFO::wfo:{wfo}::year:{y}::phenomenav:{ph}::"
                f"significancev:{sig}::etn:{etn}::opt:single::_r:t::dpi:100.png"
                for y in tries]
    return None


_COMPASS16 = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
              "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]


def storm_motion(props: dict) -> str | None:
    """Human-readable storm motion from NWS eventMotionDescription.
    The degrees are the direction the storm comes FROM, so movement is +180."""
    emd = _param(props, "eventMotionDescription")
    if not emd:
        return None
    m = re.search(r"(\d{1,3})DEG\.\.\.(\d{1,3})KT", emd)
    if not m:
        return None
    frm, kt = int(m.group(1)), int(m.group(2))
    toward = _COMPASS16[int(((frm + 180) % 360) / 22.5 + 0.5) % 16]
    return f"Storm motion: moving {toward} at {round(kt * 1.151)} mph"


def build_alert_message(props: dict, county_names: list[str], page_key: str) -> str:
    headline = (props.get("headline") or "").strip()
    desc = strip_html(props.get("description", ""))
    instruction = strip_html(props.get("instruction") or "")
    parts = ["***Affected Counties: " + "; ".join(county_names) + "***",
             "***NWS ALERT for Your LOCATION***"]
    if headline:
        parts.append(headline)
    tags = ibw_tags(props)
    if tags:
        parts.append("\n".join(tags))
    motion = storm_motion(props)
    if motion:
        parts.append(motion)
    if desc:
        parts.append(desc)
    if instruction:
        parts.append("PRECAUTIONARY/PREPAREDNESS ACTIONS:\n" + instruction)
    parts.append(FOOTERS.get(page_key, FOOTERS["FCWXTH"]))
    return re.sub(r"\n{3,}", "\n\n", "\n\n".join(p for p in parts if p)).strip()


_STATE_FIPS = {"AL": "01", "MS": "28", "TN": "47"}


def alert_counties(props: dict, counties: list) -> list:
    """Which of OUR counties does this alert cover?

    Warnings list counties (ALC059). Wind, fog, winter, heat and special weather
    statements list forecast ZONES (ALZ011) instead, so matching only on county
    codes silently dropped every one of them. Both kinds also carry SAME codes,
    which always name counties: portion digit + state + county, e.g. 001059."""
    zones = {zone_from_url(z) for z in props.get("affectedZones") or []}
    same = {str(c)[-5:] for c in (props.get("geocode") or {}).get("SAME") or []}
    return [c for c in counties if c["zone"] in zones
            or _STATE_FIPS.get(c["zone"][:2], "??") + c["zone"][3:] in same]


def is_test_alert(props: dict) -> bool:
    """NWS sends test and exercise messages through the live feed. They read like
    the real thing, so they must never reach the page."""
    if (props.get("status") or "Actual").lower() != "actual":
        return True
    if re.search(r"\btest\b", props.get("event") or "", re.I):
        return True
    vtec = (props.get("parameters") or {}).get("VTEC") or []
    # VTEC product class T = test
    return isinstance(vtec, list) and any(str(v).startswith("/T.") for v in vtec)


def alert_expiry(props: dict) -> float:
    """When a delayed alert is too old to post."""
    return (_iso_epoch(props.get("ends")) or _iso_epoch(props.get("expires"))
            or time.time() + 6 * 3600)


def fetch_alerts(params: dict) -> list:
    """Active alerts from NWS. Raises on ANY bad answer — an error page must not
    be mistaken for "no alerts right now"."""
    r = requests.get(ALERTS_API, params=params, timeout=40,
                     headers={"User-Agent": USER_AGENT,
                              "Accept": "application/geo+json"})
    r.raise_for_status()
    data = r.json()
    if not isinstance(data, dict) or not isinstance(data.get("features"), list):
        raise ValueError("NWS answer has no alert list")
    return [f for f in data["features"] if isinstance(f, dict)]


def _alert_source_watch(state: dict, key: str, ok: bool, what: str, label: str,
                        after_min: float, *, quiet: bool,
                        meaning: str = "") -> None:
    """Phone alarm when a source can't be read for `after_min` minutes.

    WHY: a failed fetch looks exactly like a quiet day. Without this, warnings
    would stop and nothing would say so — the heartbeat only proves the poller
    is running. Separate label per source; closes itself on recovery."""
    if quiet:
        return
    watch = state.setdefault("alert_source_watch", {})
    if ok:
        old = watch.pop(key, None)
        if old and old.get("alerted"):
            _resolve_alert(label, f"{what} can be read again. Posts have resumed.")
        return
    w = watch.setdefault(key, {"since": int(time.time()), "fails": 0})
    w["fails"] += 1
    mins = (time.time() - w["since"]) / 60
    # At least 3 misses too: one miss, a runner outage and another miss is not
    # a long NWS outage.
    if w.get("alerted") or mins < after_min or w["fails"] < 3:
        return
    if _raise_alert(
            f"\u26A0\uFE0F {what} can't be read",
            f"the poster has not been able to read **{what}** for "
            + (f"**{mins:.0f} minutes**. " if mins < 180 else f"**{mins / 60:.0f} hours**. ")
            + (meaning or "New alerts are NOT reaching Facebook.\n\n"
               "Watch weather.gov directly until this clears.")
            + "\n\nThe poster keeps trying, and this issue closes itself when it "
              "works again.", label):
        w["alerted"] = True
        log(f"[{key}] alarm raised: unreadable for {mins:.0f} min")


def process_county_alerts(cfg, fb, state, *, seed, skip_events=()):
    """Group D — pull all zones in ONE api.weather.gov call, consolidate by event."""
    counties = cfg["counties"]
    key = "county_alerts"
    seen = set(state.get(key, []))
    after = cfg.get("fetch_alarm_after_min", 10)
    skip_events = {e.lower() for e in skip_events}
    what, label = "The NWS county alert feed", "nws-alerts-unreachable"

    try:
        features = fetch_alerts({"zone": ",".join(c["zone"] for c in counties)})
    except (requests.RequestException, ValueError) as exc:
        log(f"[county_alerts] fetch failed: {exc}")
        _alert_source_watch(state, key, False, what, label, after,
                            quiet=seed or fb.dry_run)
        return
    _alert_source_watch(state, key, True, what, label, after,
                        quiet=seed or fb.dry_run)
    fb.drop_inactive_alerts("county:", {f.get("id") for f in features})

    for feat in features:
        alert_id = feat.get("id", "")
        if not alert_id or alert_id in seen:
            continue
        # Remembered one at a time and BEFORE posting: one malformed alert used to
        # abort the loop unsaved, so the good alert ahead of it re-posted forever.
        seen.add(alert_id)
        append_seen(state, key, [alert_id])
        if seed:
            continue
        try:
            _post_county_alert(feat, alert_id, counties, fb, skip_events)
        except Exception as exc:  # noqa: BLE001 — the next alert must still go out
            log(f"[county_alerts] UNEXPECTED ERROR in {alert_id} "
                f"({type(exc).__name__}): {scrub_secrets(exc)}")
            fb.failures += 1


def _post_county_alert(feat, alert_id, counties, fb, skip_events) -> None:
    props = feat.get("properties") or {}
    event = props.get("event") or "alert"
    matched = alert_counties(props, counties)
    if not matched:
        return
    if is_test_alert(props):
        log(f"[county_alerts] {event}: TEST message — not posted")
        return
    if event.lower() in skip_events:     # the Community Service Alerts post it
        return
    county_names = sorted({f"{c['county']}, {c['state']}" for c in matched})
    pages = sorted({p for c in matched for p in c["pages"]})
    try:
        img = iem_map_url(props)   # IEM Autoplot map of the warning polygon
    except Exception as exc:  # noqa: BLE001 — no map is no reason to lose a warning
        log(f"[county_alerts] map skipped: {exc}")
        img = None
    log(f"[county_alerts] {event} -> "
        f"{len(county_names)} counties, pages={pages}, map={'yes' if img else 'no'}")
    for pk in pages:
        try:
            msg = build_alert_message(props, county_names, pk)
        except Exception as exc:  # noqa: BLE001 — send the essentials instead
            log(f"[county_alerts] odd alert data, posting the short form: {exc}")
            msg = "\n\n".join([
                "***Affected Counties: " + "; ".join(county_names) + "***",
                "***NWS ALERT for Your LOCATION***",
                str(props.get("headline") or event),
                "Full details: https://www.weather.gov",
                FOOTERS.get(pk, FOOTERS["FCWXTH"])])
        fb.post(pk, msg, img, expires=alert_expiry(props), urgent=True,
                alert_id="county:" + alert_id)


# --------------------------------------------------------------------------- #
# Group G — Community Service Alerts (state-wide non-weather emergencies)
# --------------------------------------------------------------------------- #
EVENT_LABELS = {
    "child abduction emergency": "AMBER ALERT",
}


def build_community_message(props: dict, page_key: str) -> str:
    event = props.get("event", "Emergency Alert")
    label = EVENT_LABELS.get(event.lower(), event.upper())
    headline = (props.get("headline") or "").strip()
    desc = strip_html(props.get("description", ""))
    instruction = strip_html(props.get("instruction") or "")
    area = (props.get("areaDesc") or "").strip()
    parts = ["***COMMUNITY SERVICE ALERT***", f"*** {label} ***"]
    if headline:
        parts.append(headline)
    if area:
        parts.append("Area: " + area)
    if desc:
        parts.append(desc)
    if instruction:
        parts.append(instruction)
    parts.append(FOOTERS.get(page_key, FOOTERS["FCWXTH"]))
    return re.sub(r"\n{3,}", "\n\n", "\n\n".join(p for p in parts if p)).strip()


def process_community_alerts(cfg, fb, state, *, seed):
    csa = cfg.get("community_service_alerts")
    if not csa:
        return
    events = {e.lower() for e in csa.get("events", [])}
    pages = csa.get("pages", [])
    key = "community_alerts"
    seen = set(state.get(key, []))
    after = (cfg.get("county_alert_feeds") or {}).get("fetch_alarm_after_min", 10)
    features, ok = [], True
    for stt in csa.get("states", []):
        try:
            features += fetch_alerts({"area": stt})
        except (requests.RequestException, ValueError) as exc:
            log(f"[community_alerts] {stt} fetch failed: {exc}")
            ok = False
    _alert_source_watch(state, key, ok, "The NWS statewide emergency feed",
                        "nws-emergencies-unreachable", after,
                        quiet=seed or fb.dry_run)
    if ok:
        fb.drop_inactive_alerts("community:", {f.get("id") for f in features})

    for feat in features:
        aid = feat.get("id", "")
        props = feat.get("properties") or {}
        if (props.get("event") or "").lower() not in events:
            continue                      # weather / non-emergency -> skip
        if not aid or aid in seen:
            continue                      # dedupe (alerts can span states)
        seen.add(aid)
        append_seen(state, key, [aid])
        if seed:
            continue
        try:
            if is_test_alert(props):
                log(f"[community_alerts] {props.get('event')}: TEST message — not posted")
                continue
            log(f"[community_alerts] {props.get('event','alert')} -> pages={pages}")
            for pk in pages:
                fb.post(pk, build_community_message(props, pk), None,
                        expires=alert_expiry(props), urgent=True,
                        alert_id="community:" + aid)
        except Exception as exc:  # noqa: BLE001 — the next alert must still go out
            log(f"[community_alerts] UNEXPECTED ERROR in {aid} "
                f"({type(exc).__name__}): {scrub_secrets(exc)}")
            fb.failures += 1


# --------------------------------------------------------------------------- #
# Group E — weather-condition & sunrise/sunset posts (event-triggered)
# --------------------------------------------------------------------------- #
def _miles(lat1, lon1, lat2, lon2) -> float:
    y = (lat2 - lat1) * 69.0
    x = (lon2 - lon1) * 69.2 * math.cos(math.radians((lat1 + lat2) / 2))
    return math.hypot(x, y)


def _station_obs(sid: str) -> dict:
    """One NWS station's latest reading. Raises if it has none."""
    o = requests.get(f"https://api.weather.gov/stations/{sid}/observations/latest",
                     headers={"User-Agent": USER_AGENT, "Accept": "application/geo+json"},
                     timeout=30).json()["properties"]
    c = (o.get("temperature") or {}).get("value")
    return {"tempF": round(c * 9 / 5 + 32) if c is not None else None,
            "cond": o.get("textDescription") or "",
            "time": o.get("timestamp") or "",
            "station": sid}


def fetch_current_obs(lat, lon, station_id: str | None = None, *,
                      max_age_min: float = 120, max_miles: float = 30) -> dict | None:
    """Latest temperature (F) + condition text from the nearest WORKING NWS station.

    Pass a cached station_id to skip the station lookup — api.weather.gov asks
    clients to cache it. Without one, stations are tried nearest first and the
    first with a current reading wins. WHY: Franklin's nearest, K1M4 (Haleyville),
    dropped out of the NWS feed in December 2026, and with no second choice the
    snow post could never fire. `max_miles` keeps far-off weather out."""
    ua = {"User-Agent": USER_AGENT, "Accept": "application/geo+json"}
    errors = (requests.RequestException, KeyError, ValueError, IndexError,
              TypeError, AttributeError)
    if station_id:
        try:
            return _station_obs(station_id)
        except errors as exc:
            log(f"  obs fetch failed ({station_id}): {type(exc).__name__}")
            return None
    try:
        pts = requests.get(f"https://api.weather.gov/points/{lat},{lon}",
                           headers=ua, timeout=30).json()
        stations = requests.get(pts["properties"]["observationStations"],
                                headers=ua, timeout=30).json()["features"]
    except errors as exc:
        log(f"  station lookup failed ({lat},{lon}): {type(exc).__name__}")
        return None
    for f in stations[:6]:
        try:
            slon, slat = f["geometry"]["coordinates"][:2]
            sid = f["properties"]["stationIdentifier"]
            if _miles(lat, lon, slat, slon) > max_miles:
                continue
            o = _station_obs(sid)
        except errors:
            continue
        at = _iso_epoch(o["time"])
        if o["cond"] and at and time.time() - at <= max_age_min * 60:
            return o
    log(f"  no working NWS station within {max_miles:.0f} miles of {lat},{lon}")
    return None


def _fmt_dt(iso_utc: str, tzname: str) -> str:
    try:
        dt = datetime.fromisoformat(iso_utc.replace("Z", "+00:00")).astimezone(ZoneInfo(tzname))
        return f"{dt.strftime('%b')} {dt.day} at {dt.strftime('%I:%M %p').lstrip('0')} {dt.strftime('%Z')}"
    except (ValueError, AttributeError):
        return iso_utc or ""


def _clock(dt: datetime) -> str:
    return dt.strftime("%I:%M %p").lstrip("0")


_COMPASS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
            "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]


def _deg_to_compass(deg) -> str:
    try:
        return _COMPASS[int((float(deg) % 360) / 22.5 + 0.5) % 16]
    except (TypeError, ValueError):
        return ""


def _obs_age_seconds(obs: dict) -> float | None:
    """Age of a WU observation in seconds, or None if it cannot be determined.
    Unknown age fails OPEN (the caller proceeds): an upstream field rename must
    never silence the station — only a reading we can PROVE is stale should."""
    epoch = obs.get("epoch")
    if epoch is not None:
        try:
            return time.time() - float(epoch)
        except (TypeError, ValueError):
            pass
    ts = obs.get("obsTimeUtc")
    if ts:
        try:
            t = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            if t.tzinfo is None:
                t = t.replace(tzinfo=timezone.utc)
            return (datetime.now(timezone.utc) - t).total_seconds()
        except (TypeError, ValueError):
            pass
    return None


def fetch_wu_station(station_id: str, max_age_min: int = 30,
                     status: dict | None = None) -> dict | None:
    """Current observation from a Weather Underground PWS. Needs env WU_API_KEY.
    Returns a flat dict (imperial units) or None on any failure — including an
    observation older than max_age_min, which is treated as no data at all.

    `status`, if given, is filled in with why None came back ({"reason": ...,
    "age_min": ...}). A SILENT station (stale) is a different problem from a
    network blip or a bad key, and only the first should raise the alarm."""
    status = {} if status is None else status
    key = os.environ.get("WU_API_KEY")
    if not key:
        log("  [wu] WU_API_KEY not set — skipping station pull")
        return None
    url = "https://api.weather.com/v2/pws/observations/current"
    params = {"stationId": station_id, "format": "json", "units": "e",
              "numericPrecision": "decimal", "apiKey": key}
    try:
        r = requests.get(url, params=params, timeout=30,
                         headers={"User-Agent": USER_AGENT})
        # *** 204 IS THE STATION BEING OFFLINE, NOT AN HTTP ERROR ***
        # Learned the hard way 2026-09-05: KALPHILC8 went dark for 2h and this
        # function returned None with NO reason, so the offline alarm never
        # fired -- Tim found out from Alexa. WU does NOT keep serving a stale
        # 200 when a station stops uploading (the case this code was written
        # for); it answers 204 No Content. Both shapes mean the same thing to
        # us: the station is not reporting. Any OTHER non-200 (401 bad key,
        # 5xx WU outage) really is a poster/upstream problem and is left to
        # alert.py, which is why it stays reason-less.
        if r.status_code in (204, 404) or not (r.text or "").strip():
            log(f"  [wu] {station_id} HTTP {r.status_code} / empty body — "
                "station is NOT REPORTING to Weather Underground")
            status.update(reason="offline")
            return None
        if r.status_code != 200:
            log(f"  [wu] {station_id} HTTP {r.status_code}: {r.text[:120]}")
            return None
        obs = (r.json().get("observations") or [None])[0]
        if not obs:
            log(f"  [wu] {station_id} returned no observations — "
                "station is NOT REPORTING")
            status.update(reason="offline")
            return None
        # A dead sensor battery does NOT fail this call. The station just stops
        # uploading and WU keeps serving the LAST observation with a 200, so a
        # frozen reading looks perfectly healthy here. Everything downstream
        # stamps posts with the wall clock (`now`), not the observation time —
        # without this guard the hourly card would publish hours-old numbers as
        # current, and the heat/cold tiers would be judged on them. Treat a
        # stale reading as no reading: skip the cycle and say so in the log.
        age_s = _obs_age_seconds(obs)
        if age_s is not None and age_s > max_age_min * 60:
            log(f"  [wu] {station_id} observation is {age_s / 60:.0f} min old "
                f"(limit {max_age_min}) — station is not reporting "
                "(dead sensor battery?); skipping this cycle")
            status.update(reason="stale", age_min=age_s / 60)
            return None
        imp = obs.get("imperial", {})
        return {
            "tempF": imp.get("temp"),
            "heatIndexF": imp.get("heatIndex"),
            "windChillF": imp.get("windChill"),
            "dewF": imp.get("dewpt"),
            "humidity": obs.get("humidity"),
            "wind_dir": _deg_to_compass(obs.get("winddir")),
            "wind_mph": imp.get("windSpeed"),
            "gust_mph": imp.get("windGust"),
            "pressure_in": imp.get("pressure"),
            "precip_rate": imp.get("precipRate"),
            "precip_accum": imp.get("precipTotal"),
            "uv": obs.get("uv"),
            "obs_local": obs.get("obsTimeLocal") or "",
        }
    except (requests.RequestException, ValueError, KeyError) as exc:
        log(f"  [wu] {station_id} fetch failed: {scrub_secrets(exc)}")
        return None


def _temp_crossed(st: dict, trig: str, temp, limit, buf, *, above: bool) -> bool:
    """True once when temp passes `limit`; re-arms only after it comes back by
    `buf` degrees, so hovering at the line can't post over and over."""
    past = (lambda v: v > limit) if above else (lambda v: v < limit)
    held = st.setdefault("held", {})
    if trig not in held:                       # first run: carry over the old memory
        held[trig] = st.get("temp") is not None and past(st["temp"])
    if past(temp):
        fire, held[trig] = not held[trig], True
        return fire
    if (temp <= limit - buf) if above else (temp >= limit + buf):
        held[trig] = False
    return False


def process_weather_conditions(cfg, fb, state, *, seed):
    locs = cfg.get("weather_locations", {})
    posts = cfg.get("weather_condition_posts", [])
    if not posts:
        return
    rules = cfg.get("weather_condition_rules") or {}
    dry_s = float(rules.get("rearm_dry_hours", 6)) * 3600
    buf = float(rules.get("temp_rearm_f", 3))
    max_age_s = float(rules.get("max_obs_age_min", 120)) * 60
    wx = state.setdefault("wx", {})
    obs = {}
    for name, l in locs.items():
        st = wx.setdefault(name, {})
        # Start over from the nearest station twice a day, so a short outage there
        # doesn't leave us on a farther one for good.
        if time.time() - st.get("station_at", 0) > 12 * 3600:
            st.pop("station_id", None)
        cached = st.get("station_id")
        o = fetch_current_obs(l["lat"], l["lon"], station_id=cached,
                              max_age_min=max_age_s / 60,
                              max_miles=float(rules.get("max_station_miles", 30)))
        if o:
            st["station_id"] = o["station"]   # cache — skips the lookup next cycle
            if not cached:
                st["station_at"] = int(time.time())
        elif cached:
            st.pop("station_id", None)        # cached station may have died; re-resolve
        working = bool(o)
        if o:
            # NWS servers sometimes hand back an OLDER reading for a minute, then
            # the newer one again (Paden, 2026-12-29: rain, cloudy, rain inside 5
            # minutes). Only move forward in time, and never report a stale one.
            at = _iso_epoch(o["time"])
            stale = bool(at) and time.time() - at > max_age_s
            if stale:
                st.pop("station_id", None)    # gone quiet: try the others next cycle
                working = False
            if stale or (at and at < st.get("obs_at", 0)):
                o = None
            else:
                o["at"] = at or time.time()
        SOURCES.report(f"NWS weather station for {name}", working,
                       url="https://api.weather.gov/stations")
        obs[name] = o

    for p in posts:
        loc = locs.get(p["loc"])
        if not loc:
            log(f"[wx] unknown location {p['loc']!r} in weather_condition_posts "
                "— check feeds.yaml")
            continue
        tz = loc.get("tz", "America/Chicago")
        page = loc["page"]
        st = wx.setdefault(p["loc"], {})
        o = obs.get(p["loc"])
        trig = p["trigger"]
        fire, fields = False, {}

        if trig.startswith("condition:"):
            want = trig.split(":", 1)[1].lower()
            if o and o["cond"]:
                if want in o["cond"].lower():
                    # New only after `rearm_dry_hours` without it — showers come
                    # and go all day, and that is ONE rain event, not ten.
                    last = st.setdefault("last_seen", {}).get(want)
                    if last is None and want in st.get("cond", ""):
                        last = o["at"]        # already raining when this went live
                    fire = last is None or o["at"] - last >= dry_s
                    st["last_seen"][want] = int(o["at"])
                fields = {"time": _fmt_dt(o["time"], tz), "condition": o["cond"]}
        elif trig.startswith("temp_above:"):
            t = float(trig.split(":", 1)[1])
            if o and o["tempF"] is not None:
                fire = _temp_crossed(st, trig, o["tempF"], t, buf, above=True)
                fields = {"time": _fmt_dt(o["time"], tz), "tempF": o["tempF"]}
        elif trig.startswith("temp_below:"):
            t = float(trig.split(":", 1)[1])
            if o and o["tempF"] is not None:
                fire = _temp_crossed(st, trig, o["tempF"], t, buf, above=False)
                fields = {"time": _fmt_dt(o["time"], tz), "tempF": o["tempF"]}
        elif trig == "sunset":
            now = datetime.now(ZoneInfo(tz))
            today = now.date()
            s = sun(LocationInfo(latitude=loc["lat"], longitude=loc["lon"]).observer,
                    date=today, tzinfo=ZoneInfo(tz))
            if now >= s["sunset"] and st.get("sun_date") != today.isoformat():
                st["sun_date"] = today.isoformat()
                # Mark the day done either way, but only POST if we're within a
                # couple hours of sunset — if the runner was down all evening, a
                # late-night "the sun will set this evening" post reads wrong.
                if now - s["sunset"] <= timedelta(hours=2):
                    fire = True
                    s2 = sun(LocationInfo(latitude=loc["lat"], longitude=loc["lon"]).observer,
                             date=today + timedelta(days=1), tzinfo=ZoneInfo(tz))
                    fields = {"sunset": _clock(s["sunset"]), "sunrise": _clock(s2["sunrise"])}

        if fire and not seed:
            msg = p["template"]
            for k, v in fields.items():
                msg = msg.replace("{" + k + "}", str(v))
            footer = FOOTERS.get(page, "")
            if footer:
                msg = f"{msg}\n\n{footer}"
            log(f"[wx] {p['loc']} {trig} -> posting to {page}")
            fb.post(page, msg, None, ttl=3600)

    # update baselines AFTER all triggers are evaluated (so edges compare to prior)
    for name, o in obs.items():
        if o:
            st = wx.setdefault(name, {})
            st["obs_at"] = int(o["at"])
            # An empty condition CLEARS the baseline — otherwise a stale
            # "light rain" baseline would suppress the next real onset post.
            st["cond"] = (o["cond"] or "").lower()
            if o["tempF"] is not None:
                st["temp"] = o["tempF"]
    if seed:   # don't let the first live run dump a backlog sunset
        for name, loc in locs.items():
            tz = loc.get("tz", "America/Chicago")
            wx.setdefault(name, {})["sun_date"] = datetime.now(ZoneInfo(tz)).date().isoformat()


# --------------------------------------------------------------------------- #
# Personal weather station (Weather Underground PWS) — scheduled conditions
# card, rain, and NWS-Huntsville heat/cold reinforcing alerts. feeds.yaml `station`.
# --------------------------------------------------------------------------- #
def _num(v) -> str:
    if v is None:
        return "--"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def _station_post(fb, page, body, attribution, image_bytes=None, disclaimer="") -> bool:
    footer = FOOTERS.get(page, FOOTERS["FCWXTH"])
    msg = "\n\n".join(p for p in (body, attribution, disclaimer, footer) if p)
    if image_bytes is not None:
        return fb.post_bytes(page, msg, image_bytes)
    return fb.post(page, msg, None, ttl=1200)   # "now falling" is untrue after 20 min


def _heat_level(temp, hi) -> int:
    """0 none, 1 Heat Advisory, 2 Extreme Heat Warning (NWS Huntsville criteria;
    'Extreme' was renamed from 'Excessive' in the NWS national rename, Mar 2025)."""
    if temp is None:
        return 0
    h = hi if hi is not None else temp
    if temp >= 105 or h >= 110:
        return 2
    if temp >= 100 or h >= 105:
        return 1
    return 0


def _cold_level(temp, wc) -> int:
    """0 none, 1 Freezing(<=32), 2 Dangerous Cold(<=20), 3 Cold Weather
    Advisory(<=+5), 4 Extreme Cold Warning(<=-6). +5/-6 use apparent temp;
    32/20 use air temp. All boundaries INCLUSIVE — the post copy says
    "at 20° and below", so hitting exactly 20.0 must fire."""
    if temp is None:
        return 0
    feels = min(temp, wc) if wc is not None else temp
    if feels <= -6:
        return 4
    if feels <= 5:
        return 3
    if temp <= 20:
        return 2
    if temp <= 32:
        return 1
    return 0


def _heat_level_hyst(temp, hi, prev, buf):
    """Hysteresis (Schmitt trigger): a tier is ENTERED at the NWS threshold, but
    only DE-ARMS after the reading falls `buf`°F below that threshold. Brief dips
    and threshold flapping therefore never re-post the same category — only a real
    cooldown (out of the tier by more than buf) re-arms it for a genuine new event."""
    if temp is None:
        return prev   # "no data" is NOT "all clear" — a blank sample must never
                      # de-arm a tier, or the next good reading re-posts the alert
    raw = _heat_level(temp, hi)
    if raw >= prev:
        return raw
    # Falling below entry: hold the current tier until we clear entry-minus-buffer.
    h = hi if hi is not None else temp
    lvl = 0
    if temp >= 100 - buf or h >= 105 - buf:
        lvl = 1
    if temp >= 105 - buf or h >= 110 - buf:
        lvl = 2
    return min(prev, lvl)


def _cold_level_hyst(temp, wc, prev, buf):
    """Cold-side hysteresis: a tier de-arms only after the reading rises `buf`°F
    above its entry threshold, so a brief warm-up doesn't re-post the same tier."""
    if temp is None:
        return prev   # same rule as the heat side: no data leaves the latch alone
    raw = _cold_level(temp, wc)
    if raw >= prev:
        return raw
    feels = min(temp, wc) if wc is not None else temp
    lvl = 0
    if temp <= 32 + buf:
        lvl = 1
    if temp <= 20 + buf:
        lvl = 2
    if feels <= 5 + buf:
        lvl = 3
    if feels <= -6 + buf:
        lvl = 4
    return min(prev, lvl)


_HEAT_MSG = {1: "heat_advisory", 2: "heat_warning"}
_COLD_MSG = {1: "freezing", 2: "dangerous_cold", 3: "cold_advisory", 4: "extreme_cold"}


def _card_due(hour, sc):
    """Conditions card cadence: post every `card_every_hours` starting at
    card_start, up through card_end, and NOT at all outside that window. With the
    defaults (start 6, end 21, every 3) that's 6a, 9a, noon, 3p, 6p, 9p — no
    overnight posts. Event posts (heat/cold/rain/alerts) are unaffected; they still
    fire whenever they happen."""
    start = sc.get("card_start", 6)
    end = sc.get("card_end", 21)
    every = sc.get("card_every_hours", 3)
    if not (start <= hour <= end):
        return False
    return every > 0 and (hour - start) % every == 0


def _raise_alert(title: str, body: str, label: str) -> bool:
    """Open the @mention alarm issue via alert.py (GitHub Mobile pushes it to
    the phone). No-ops outside Actions, where the token isn't available."""
    if not (os.environ.get("GH_TOKEN") and os.environ.get("GITHUB_REPOSITORY")):
        log("  [station] no GH_TOKEN/GITHUB_REPOSITORY — phone alarm skipped")
        return False
    try:
        subprocess.run([sys.executable, str(Path(__file__).with_name("alert.py")),
                        "--title", title, "--body", body, "--label", label],
                       check=True, timeout=60)
        return True
    except (subprocess.SubprocessError, OSError) as exc:
        log(f"  [station] phone alarm failed: {scrub_secrets(exc)}")
        return False


def _resolve_alert(label: str, comment: str) -> None:
    """Close the label's open alarm issue once the problem has cleared.

    WHY: an open issue dedupes every later alarm of its label. On 2026-11-30
    the station came back but issue #7 stayed open, so the next 12 days of
    station alarms would have been swallowed. Closing it ourselves re-arms
    the alarm, and the closing @mention tells Tim it's fixed. Never fatal."""
    if not (os.environ.get("GH_TOKEN") and os.environ.get("GITHUB_REPOSITORY")):
        return
    try:
        subprocess.run([sys.executable, str(Path(__file__).with_name("alert.py")),
                        "--resolve", "--label", label, "--comment", comment],
                       check=True, timeout=60)
    except (subprocess.SubprocessError, OSError) as exc:
        log(f"  [station] closing the {label} issue failed: {scrub_secrets(exc)}")


def _station_flap_watch(stt: dict, sc: dict) -> None:
    """Warn when the station keeps dropping out and coming back.

    WHY THIS EXISTS: nothing can tell Tim his batteries are going any more. WU's
    API carries no battery field, AcuRite NOW dropped its low-battery alert (it
    reports only active/offline), and our own AcuRite reader died with the
    2026-09-05 platform migration. So the battery has to be inferred from
    BEHAVIOUR instead of read.

    A healthy station does not flap. A dying one does, and 2026-09-05 was the
    textbook case: frozen repeated values overnight, a good stretch late morning,
    two hours dark, alive for 35 minutes after a battery change, then dark again.
    Any ONE of those dropouts looks like a blip; the PATTERN is the signal.

    So: count separate outages in a rolling window and alarm on the count. Only
    the START of an outage counts -- `was_offline` latches, so a six-hour silence
    is one event rather than 360 cycles of one.
    """
    now = time.time()
    if stt.get("was_offline"):
        return                      # already counted; still the same outage
    stt["was_offline"] = True
    window_h = sc.get("flap_window_hours", 24)
    starts = [t for t in stt.get("outage_starts", []) if now - t < window_h * 3600]
    starts.append(now)
    stt["outage_starts"] = starts[-50:]   # cap: state.json is committed every cycle
    after = sc.get("flap_alert_after", 3)
    log(f"[station] dropout #{len(starts)} in the last {window_h}h")
    if len(starts) < after or stt.get("flap_alerted"):
        return
    hours = (now - starts[0]) / 3600
    if _raise_alert(
            "\U0001f50c Weather station keeps dropping out",
            f"the weather station has gone quiet and come back **{len(starts)} "
            f"separate times** in the last {hours:.1f} hours.\n\n"
            "Each dropout on its own looks like a blip, but the PATTERN is the "
            "classic signature of a **failing sensor battery** -- it holds voltage "
            "at rest, then browns out under the load of transmitting.\n\n"
            "This is worth acting on because nothing warns you about batteries any "
            "more: Weather Underground's API carries no battery reading, and "
            "AcuRite NOW dropped its low-battery alert. This pattern is the only "
            "warning left, and it comes BEFORE the station quits for good.\n\n"
            "**Change the 4 AA batteries in the Iris sensor -- use lithium.** They "
            "hold voltage through heat and cold far better than alkaline, which is "
            "what fails on a 98F afternoon or in a January cold snap. If fresh "
            "batteries do not settle it, check the Access hub's power and network "
            "next -- a flapping hub looks identical from here.\n\n"
            "Close this issue once you have dealt with it; it re-arms after "
            f"{window_h}h with no dropouts.",
            "station-flapping"):
        stt["flap_alerted"] = True
        log(f"[station] FLAPPING alarm raised ({len(starts)} dropouts)")


def _station_offline_watch(stt: dict, status: dict, sc: dict, *, seed: bool) -> None:
    """Raise ONE phone alarm once the station has been silent long enough that a
    dead sensor battery or a dropped WiFi link is the likely cause.

    Only fires on a STALE reading — a missing API key, an HTTP error or a network
    blip is a poster problem, and alert.py's existing cycle-failure alarm already
    covers those. Alarming on them here would just double-notify."""
    # Two shapes of the same problem: "stale" = WU served a frozen reading,
    # "offline" = WU served 204/no observations at all. The second one is what
    # actually happens (2026-09-05), and only checking the first is what let a
    # real 2-hour outage pass unannounced.
    if seed or status.get("reason") not in ("stale", "offline"):
        return
    after = sc.get("offline_alert_after_min", 60)
    age_min = status.get("age_min")
    if age_min is None:
        # A 204 carries no timestamp, so the outage is timed from the last
        # reading we actually saw. First time through (no state yet) we can
        # only start the clock -- alarming immediately would fire on every
        # cold start, including a deploy during a healthy night.
        last = stt.get("last_obs_at")
        if not last:
            stt["last_obs_at"] = time.time()
            log("[station] no observation and no last-seen time yet — "
                "starting the outage clock now")
            return
        age_min = (time.time() - last) / 60
    # Count this as ONE outage the moment it starts, BEFORE the grace window --
    # a flapping station's dropouts are mostly short, so waiting for the 60-minute
    # alarm would miss exactly the pattern we are trying to see.
    _station_flap_watch(stt, sc)
    if age_min < after:
        return          # inside the grace window: a short dropout is not an outage
    if stt.get("offline_alerted"):
        return          # one alarm per outage, not one per 60-second cycle
    sid = sc.get("station_id", "")
    hours = age_min / 60
    if _raise_alert(
            f"\U0001F4E1 Weather station {sid} is not reporting",
            f"the weather station **{sid}** has sent no observation for "
            f"**{hours:.1f} hours** (last reading is {age_min:.0f} minutes old).\n\n"
            "Weather Underground still answers, so this is the station itself, not "
            "the poster: the usual causes are a **dead outdoor sensor battery**, a "
            "**dropped WiFi link**, or the console losing power.\n\n"
            "Station posts (the conditions card and the heat/cold/rain alerts) are "
            "PAUSED until it reports again — they are not being published with stale "
            "numbers. Everything else keeps posting normally.\n\n"
            f"Dashboard: {sc.get('station_url', '')}\n\n"
            "Close this issue once the station is back; a new one opens "
            "automatically if it goes quiet again.",
            "station-offline"):
        stt["offline_alerted"] = True
        log(f"[station] OFFLINE alarm raised ({age_min:.0f} min without data)")


def _aggregate(values) -> bool | None:
    """Fold per-sensor verdicts into one, keeping THREE states.

    Sensors we cannot interpret are ignored as long as at least one sensor gave
    a usable reading; if none did, the answer is None (unknown), NOT False.
    Collapsing unknown to False would log a bogus "recovered", clear the alarm
    flag while the battery is still flat, and then re-alarm on the next real
    reading."""
    known = [v for v in values if v is not None]
    if not known:
        return None
    return any(known)


def _health_alarm(stt: dict, key: str, fired: bool | None, title: str, body: str,
                  label: str) -> None:
    """Raise a health alarm once per episode, and re-arm it on recovery so the
    next episode notifies too. `fired` is None when the value could not be
    interpreted — that is NOT an all-clear, so leave the flag alone."""
    if fired is None:
        return
    flag = f"{key}_alerted"
    if fired and not stt.get(flag):
        if _raise_alert(title, body, label):
            stt[flag] = True
            log(f"[acurite] {key} alarm raised")
    elif not fired and stt.pop(flag, None):
        log(f"[acurite] {key} recovered")


def process_station_health(cfg, state, *, seed) -> None:
    """Battery + RF signal for the 5-in-1, from My AcuRite.

    WU cannot answer this — its PWS API has no battery or signal fields — so a
    dead sensor battery is invisible there until the station goes silent
    entirely. This catches it while the batteries are merely LOW, which is the
    warning that actually prevents an outage.

    Best-effort throughout: any failure just skips. Station health must never
    be able to break weather posting."""
    try:
        _station_health(cfg, state, seed=seed)
    except Exception as exc:  # noqa: BLE001
        # Swallowed deliberately. step() would otherwise count this as a POSTING
        # failure, failing the job and firing the Facebook alarm — a wrong and
        # alarming diagnosis for an unofficial nice-to-have endpoint misbehaving.
        log(f"  [acurite] health check error ({type(exc).__name__}): "
            f"{scrub_secrets(exc)}")


def _station_health(cfg, state, *, seed) -> None:
    sc = cfg.get("station") or {}
    hc = sc.get("health") or {}
    if not hc.get("enabled") or seed:
        return
    stt = state.setdefault("station", {})
    # The My AcuRite dashboard only refreshes every ~5 minutes, so polling it on
    # every 60-second cycle would be pure waste against an unofficial endpoint.
    every = max(int(hc.get("poll_every_min", 15)), 5)
    now_s = time.time()
    if now_s - stt.get("health_checked_at", 0) < every * 60:
        return
    stt["health_checked_at"] = now_s

    health = acurite.fetch_health(os.environ.get("ACURITE_EMAIL", ""),
                                  os.environ.get("ACURITE_PASSWORD", ""),
                                  log=lambda m: log(scrub_secrets(m)))
    if not health or not health["sensors"]:
        # Back off hard on failure: bad credentials retried every cycle are how
        # an account gets locked out, and the endpoint is not ours to hammer.
        stt["health_checked_at"] = now_s + max(every * 60, 1800)
        return

    lows, weaks = [], []
    for sensor in health["sensors"]:
        lows.append(acurite.is_low_battery(sensor["battery"]))
        weaks.append(acurite.is_weak_signal(sensor["signal"]))
        log(f"  [acurite] {sensor['name']}: battery={sensor['battery']} "
            f"signal={sensor['signal']} last_check_in={sensor['last_check_in']}")
    low_any, weak_any = _aggregate(lows), _aggregate(weaks)

    url = sc.get("station_url", "")
    _health_alarm(
        stt, "battery", low_any,
        "\U0001F50B Weather station battery is LOW",
        "the AcuRite 5-in-1 is reporting a **LOW battery** (under 25% remaining).\n\n"
        "Replace the 4 AA batteries in the sensor before it stops transmitting — "
        "once it goes silent the conditions card and the heat/cold alerts stop "
        "posting. Lithium AAs hold up far better than alkaline through a cold "
        "snap.\n\n"
        "Per-sensor detail is in the poll log; the My AcuRite dashboard shows the "
        "same reading.\n\n"
        "Close this issue once the batteries are changed — a new one opens if it "
        "goes low again.",
        "station-battery")
    _health_alarm(
        stt, "signal", weak_any,
        "\U0001F4F6 Weather station RF signal is WEAK",
        "the AcuRite 5-in-1's radio link to the Access/smartHUB is **weak or "
        "lost**.\n\n"
        "The sensor may still be fine — this is the link between it and the hub, "
        "not your internet. Common causes: the hub was moved, something metal is "
        "now in the path, or the sensor batteries are too low to transmit at full "
        "power (check the battery reading too).\n\n"
        f"Dashboard: {url}\n\n"
        "Close this issue once the signal recovers.",
        "station-signal")


def process_station(cfg, fb, state, *, seed):
    sc = cfg.get("station")
    if not sc:
        return
    stt = state.setdefault("station", {})
    status: dict = {}
    data = fetch_wu_station(sc["station_id"], sc.get("max_obs_age_min", 30), status)
    # A silent station has its own faster alarm below. This one is for Weather
    # Underground itself: an outage, or our key being refused.
    SOURCES.report("Weather Underground (your station's data)",
                   data or status.get("reason") in ("stale", "offline"),
                   url="https://api.weather.com")
    if not data:
        _station_offline_watch(stt, status, sc, seed=seed)
        return
    # Zero point for the outage clock in _station_offline_watch: the last time
    # we saw a reading we trusted. Set on every fresh cycle, so a 204 an hour
    # from now can say HOW LONG the station has been quiet.
    stt["last_obs_at"] = time.time()
    stt["was_offline"] = False      # the next dropout counts as a NEW one
    # Re-arm the flap alarm only after a full QUIET window. Re-arming the moment
    # data returns would re-alarm on every bounce of the same failing battery.
    if stt.get("flap_alerted"):
        window_h = sc.get("flap_window_hours", 24)
        if not [ts for ts in stt.get("outage_starts", [])
                if time.time() - ts < window_h * 3600]:
            stt["flap_alerted"] = False
            log("[station] steady again — flap alarm re-armed")
            _resolve_alert("station-flapping",
                           f"The weather station has been steady for {window_h} "
                           "hours with no dropouts.")
    # Fresh data again — re-arm the alarm so the NEXT outage also notifies.
    tz = ZoneInfo(sc.get("tz", "America/Chicago"))
    now = datetime.now(tz)
    if stt.pop("offline_alerted", None):
        log("[station] back online — observations are fresh again")
        _resolve_alert("station-offline",
                       "The weather station is back online — fresh reading at "
                       f"{now.strftime('%I:%M %p').lstrip('0')} "
                       f"{now.strftime('%m/%d')}. Station posts have resumed.")
    page = sc.get("page", "FCWXTH")
    loc = sc.get("location", "")
    attribution = sc.get("attribution", "")
    disc = sc.get("disclaimer", "")
    msgs = sc.get("messages", {})

    temp = data["tempF"]
    feels_hot, feels_cold = data["heatIndexF"], data["windChillF"]
    feels_label = "Feels Like"
    if temp is not None and feels_hot is not None and feels_hot - temp >= 1:
        feelsF = feels_hot
    elif temp is not None and feels_cold is not None and temp - feels_cold >= 1:
        feelsF, feels_label = feels_cold, "Wind Chill"
    else:
        feelsF = temp

    def fmt(key):
        return (msgs.get(key, "")
                .replace("{tempF}", _num(temp))
                .replace("{feelsF}", _num(feelsF))
                .replace("{location}", loc)
                .replace("{time}", _clock(now)))

    heat = _heat_level(temp, feels_hot)
    cold = _cold_level(temp, feels_cold)
    raining = (data["precip_rate"] or 0) > 0

    # Track today's high/low from the 60s polling — no extra API calls, and it
    # survives runner restarts because state.json is committed. Resets at local midnight.
    today = now.strftime("%Y-%m-%d")
    if temp is not None:
        # Whole degrees only: the card displays rounded values anyway, and this
        # stops state.json (which gets committed) changing on every 0.1° wiggle.
        t = round(temp)
        if stt.get("hilo_date") != today:
            stt.update({"hilo_date": today, "hi": t, "lo": t})
        else:
            stt["hi"] = max(stt.get("hi", t), t)
            stt["lo"] = min(stt.get("lo", t), t)

    # Live feed for the DESKTOP-4 wall display (2026-11-18). That old PC could not
    # keep the Weather Underground dashboard up (heavy page, constant freezes), so it
    # now draws this same conditions card itself from the reading saved here. It
    # must NOT call WU on its own: this 60 s loop already uses nearly the key's whole
    # daily quota. state.json is committed every cycle anyway (last_obs_at changes
    # each time), so this adds no commits. Only FRESH readings reach this point
    # (fetch_wu_station drops stale ones), and the display shows the observation
    # time and flags it when `saved` gets old — so it can never pass off old data.
    # Display-only: any failure here is logged and posting carries on.
    try:
        stt["live"] = {
            "tempF": temp, "feelsF": feelsF, "feels_label": feels_label,
            "dewF": data.get("dewF"), "humidity": data.get("humidity"),
            "pressure_in": data.get("pressure_in"),
            "wind_dir": data.get("wind_dir"), "wind_mph": data.get("wind_mph"),
            "gust_mph": data.get("gust_mph"),
            "precip_rate": data.get("precip_rate"),
            "precip_accum": data.get("precip_accum"),
            "high_today": stt.get("hi"), "low_today": stt.get("lo"),
            "obs_local": data.get("obs_local") or "",
            "tz": now.strftime("%Z"),
            "saved": int(time.time()),
        }
    except Exception as exc:  # noqa: BLE001 — the display feed must never break posting
        log(f"  [station] live display feed not saved: {exc}")

    if seed:
        stt.update({"heat": heat, "cold": cold, "raining": raining,
                    "card_hour": now.strftime("%Y-%m-%dT%H")})
        return

    # First run after deploy (no prior baselines): establish them WITHOUT firing,
    # so an in-progress heat/cold event isn't back-posted. The card still posts.
    first = "heat" not in stt

    # Conditions card — near the top of the hour (5-min window, so one slow poll
    # cycle can't miss the slot), on the cadence set by _card_due (every
    # card_every_hours from card_start through card_end; nothing outside that).
    if sc.get("hourly_card") and now.minute < 5 and _card_due(now.hour, sc):
        hour_key = now.strftime("%Y-%m-%dT%H")
        if stt.get("card_hour") != hour_key:
            try:
                import wx_card
                cd = dict(data)
                cd["feelsF"], cd["feels_label"] = feelsF, feels_label
                cd["as_of"] = (f"As of {_clock(now)} {now.strftime('%Z')} · "
                               f"{now.strftime('%b')} {now.day}, {now.year}")
                if cd.get("humidity") is not None:
                    cd["humidity"] = int(round(float(cd["humidity"])))
                cd["high_today"] = round(stt["hi"]) if stt.get("hi") is not None else None
                cd["low_today"] = round(stt["lo"]) if stt.get("lo") is not None else None
                for k in ("precip_rate", "precip_accum"):
                    if isinstance(cd.get(k), (int, float)):
                        cd[k] = f"{cd[k]:.2f}"
                png = wx_card.render_conditions_card(cd)
                # Caption = card_caption template (leads with the observation time)
                # + footer. Placeholders: {time} {tz} {location} {url}.
                url = sc.get("station_url", "")
                cap = (sc.get("card_caption", attribution)
                       .replace("{time}", _clock(now))
                       .replace("{tz}", now.strftime("%Z"))
                       .replace("{location}", loc)
                       .replace("{url}", url))
                if _station_post(fb, page, "", cap, image_bytes=png):
                    # Mark done only on SUCCESS — a failed render/post retries on
                    # the next cycle while we're still inside the 5-min window.
                    stt["card_hour"] = hour_key
                    log(f"[station] conditions card posted ({hour_key})")
            except Exception as exc:  # noqa: BLE001 — never let the card break the loop
                log(f"  [station] card render/post failed: {exc}")

    # Rain onset. "New" rain means none for rain_rearm_dry_hours: showers stop and
    # start, and posting every restart put "RAIN is now falling" up 5 times in 18
    # hours (2026-12-22). A null precipRate means "no data", not "dry", and
    # doesn't touch the clock.
    if sc.get("rain") and data["precip_rate"] is not None:
        if raining:
            last_wet = stt.get("rain_last_wet")
            if last_wet is None and stt.get("raining"):
                last_wet = time.time()          # already raining when this went live
            dry_s = float(sc.get("rain_rearm_dry_hours", 6)) * 3600
            if not first and (last_wet is None or time.time() - last_wet >= dry_s):
                _station_post(fb, page, fmt("rain"), attribution, disclaimer=disc)
                log("[station] rain onset posted")
            stt["rain_last_wet"] = int(time.time())
        stt["raining"] = raining

    # Buffer (°F) a reading must clear past a threshold before that tier re-arms.
    buf = float(sc.get("hysteresis_f", 2.0))

    # Heat tiers — fire only on entering a higher level; hysteresis on de-arm so a
    # brief dip (pop-up storm, threshold flapping) can't re-post the same category.
    new_heat = _heat_level_hyst(temp, feels_hot, stt.get("heat", 0), buf)
    if not first and new_heat > stt.get("heat", 0):
        key = _HEAT_MSG.get(new_heat)
        if key and msgs.get(key):
            _station_post(fb, page, fmt(key), attribution, disclaimer=disc)
            log(f"[station] heat level {new_heat} ({key}) posted")
    stt["heat"] = new_heat

    # Cold tiers — same rule on the cold side.
    new_cold = _cold_level_hyst(temp, feels_cold, stt.get("cold", 0), buf)
    if not first and new_cold > stt.get("cold", 0):
        key = _COLD_MSG.get(new_cold)
        if key and msgs.get(key):
            _station_post(fb, page, fmt(key), attribution, disclaimer=disc)
            log(f"[station] cold level {new_cold} ({key}) posted")
    stt["cold"] = new_cold


# --------------------------------------------------------------------------- #
# USGS earthquakes — official feed + ShakeMap map image
# --------------------------------------------------------------------------- #
def _fmt_epoch_ms(ms, tzname: str) -> str:
    try:
        dt = datetime.fromtimestamp(ms / 1000, ZoneInfo(tzname))
        return f"{dt.strftime('%b')} {dt.day}, {dt.year} at {dt.strftime('%I:%M %p').lstrip('0')} {dt.strftime('%Z')}"
    except (TypeError, ValueError, OSError):
        return ""


def usgs_shakemap_image(detail_url: str) -> str | None:
    """The USGS ShakeMap intensity map (a real map of the quake), if available."""
    if not detail_url:
        return None
    try:
        det = requests.get(detail_url, headers={"User-Agent": USER_AGENT}, timeout=30).json()
        sm = det.get("properties", {}).get("products", {}).get("shakemap")
        if sm:
            c = sm[0].get("contents", {}).get("download/intensity.jpg")
            if c and c.get("url"):
                return c["url"]
    except (requests.RequestException, ValueError, KeyError, IndexError):
        pass
    return None


def usgs_map_image(props: dict, coords: list) -> str | None:
    """Prefer the USGS ShakeMap; if it isn't generated yet (fresh quakes), fall
    back to a location map of the epicenter so the post always has a map."""
    img = usgs_shakemap_image(props.get("detail"))
    if img:
        return img
    if len(coords) >= 2:
        lon, lat = coords[0], coords[1]
        return f"https://maps.wikimedia.org/img/osm-intl,5,{lat},{lon},600x400.png"
    return None


def process_usgs_quakes(cfg, fb, state, *, seed):
    uq = cfg.get("usgs_quakes")
    if not uq:
        return
    pages = uq.get("pages", [])
    prefix = uq.get("prefix", "")
    key = "usgs_quakes"
    first_time = key not in state   # auto-seed first run so we don't dump the week's backlog
    seen = set(state.get(key, []))
    try:
        data = requests.get(uq["feed"], headers={"User-Agent": USER_AGENT},
                            timeout=40).json()
        feats = data["features"]
        made = (data.get("metadata") or {}).get("generated")
        # Big quakes can be weeks apart, so judge by when USGS last rebuilt the file.
        SOURCES.report("USGS earthquakes", True, url=uq["feed"],
                       newest=made / 1000 if made else None,
                       quiet_days=uq.get("quiet_after_days"))
    except (requests.RequestException, ValueError, KeyError, TypeError,
            AttributeError) as exc:
        SOURCES.report("USGS earthquakes", False, url=uq["feed"])
        log(f"[usgs] fetch failed: {exc}")
        return

    if first_time:
        state[key] = []
    for f in feats:
        eid = f.get("id", "")
        if not eid or eid in seen:
            continue
        p = f.get("properties") or {}
        # USGS can rename a quake when another network takes it over. `ids` lists
        # every name it has had, so a renamed quake isn't posted a second time.
        known = bool(seen & set((p.get("ids") or "").split(",")))
        seen.add(eid)
        append_seen(state, key, [eid])
        if seed or first_time or known:
            continue
        coords = (f.get("geometry") or {}).get("coordinates") or []
        depth = coords[2] if len(coords) > 2 else None
        info = ["Notable earthquake — preliminary info:",
                f"M {p.get('mag')} — {p.get('place', '')}"]
        if depth is not None:
            info.append(f"Depth: {round(depth)} km")
        t = _fmt_epoch_ms(p.get("time"), "America/Chicago")
        if t:
            info.append(f"Time: {t}")
        if p.get("tsunami"):
            info.append("Tsunami: possible — see tsunami.gov")
        if p.get("url"):
            info.append(f"Details: {p['url']}")
        body = (f"{prefix}\n\n" + "\n".join(info)) if prefix else "\n".join(info)
        img = usgs_map_image(p, coords)
        log(f"[usgs] M{p.get('mag')} {p.get('place', '')[:40]} -> map={'yes' if img else 'no'}")
        for pk in pages:
            fb.post(pk, f"{body}\n\n{FOOTERS.get(pk, FOOTERS['FCWXTH'])}", img)


# --------------------------------------------------------------------------- #
# Extras — NASA APOD, space weather, drought monitor, SPC mesoscale discussions
# --------------------------------------------------------------------------- #
def _apod_text(s: str) -> str:
    return re.sub(r"\s+([,;)])", r"\1", re.sub(r"\s+", " ", strip_html(s or ""))).strip()


def process_nasa_apod(cfg, fb, state, *, seed):
    """NASA Astronomy Picture of the Day — posts once per day.

    Reads NASA's own APOD RSS feed. The old api.nasa.gov/planetary/apod service
    started failing after 2026-11-30, when NASA moved APOD to science.nasa.gov,
    and nothing said the daily picture had stopped — hence the watch below."""
    c = cfg.get("nasa_apod")
    if not c:
        return
    if time.time() - state.get("apod_fetch_ts", 0) < 3000:   # throttle ~50 min
        return
    parsed = fetch_feed(c["feed"])
    dated = []
    for e in (parsed.entries if parsed else []):
        ts = e.get("published_parsed")
        if ts and e.get("title"):
            dated.append((f"{ts.tm_year:04d}-{ts.tm_mon:02d}-{ts.tm_mday:02d}", e))
    now = datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")
    oldest = (now - timedelta(days=2)).strftime("%Y-%m-%d")
    fresh = [d for d in dated if oldest <= d[0] <= today]
    _alert_source_watch(
        state, "nasa_apod", bool(fresh), "NASA's Picture of the Day feed",
        "nasa-picture-down", 24 * 60, quiet=seed or fb.dry_run,
        meaning="The daily NASA picture has stopped posting. Weather alerts are "
                "NOT affected.")
    if not fresh:
        state["apod_fetch_ts"] = time.time() - 2700     # try again in ~5 min
        log("[apod] no current picture in the feed")
        return
    state["apod_fetch_ts"] = time.time()   # full throttle only after a good fetch
    date, e = max(fresh, key=lambda d: d[0])
    if date <= state.get("apod_date", ""):
        return
    state["apod_date"] = date
    if seed:
        return
    text = re.sub(r"^Explanation:\s*", "", _apod_text(e.get("apod_explanation")))
    if not text:
        text = _apod_text(e.get("summary"))
    body = f"{c.get('prefix', 'NASA Astronomy Picture of the Day')}\n\n" \
           f"{_apod_text(e.get('title'))}\n\n{text}"
    credit = _apod_text(e.get("apod_credit") or e.get("apod_copyright"))
    if credit:
        body += f"\n\nImage credit: {credit}"
    raw = " ".join(x.get("value", "") for x in e.get("content") or [])
    if re.search(r"<(?:video|iframe)\b", raw) and e.get("link"):
        body += f"\n\nWatch: {e['link']}"
    # Full-size files can be too large for Facebook: ask for the web size first.
    img = []
    full = e.get("apod_hdurl") or ""
    if full.startswith("https://"):
        if "/content/dam/science/" in full:
            img.append(full.replace("/content/dam/science/", "/dynamicimage/assets/science/")
                       + "?w=1536&h=1536&fit=clip")
        img.append(full)
    log(f"[apod] {date}: {_apod_text(e.get('title'))[:40]}")
    for pk in c["pages"]:
        fb.post(pk, f"{body}\n\n{FOOTERS.get(pk, FOOTERS['FCWXTH'])}", img or None)


def _clean_swpc(msg: str) -> str:
    lines = [ln.rstrip() for ln in msg.replace("\r", "").split("\n")]
    keep = [ln for ln in lines
            if not re.match(r"^(Space Weather Message Code|Serial Number|Issue Time):", ln.strip())]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(keep)).strip()


def process_swpc(cfg, fb, state, *, seed):
    """NOAA SWPC space-weather alerts: geomagnetic storms (aurora) + strong blackouts."""
    c = cfg.get("swpc_space_weather")
    if not c:
        return
    key = "swpc"
    first_time = key not in state
    seen = set(state.get(key, []))
    try:
        alerts = requests.get("https://services.swpc.noaa.gov/products/alerts.json",
                              headers={"User-Agent": USER_AGENT}, timeout=30).json()
    except (requests.RequestException, ValueError) as exc:
        SOURCES.report("NOAA space weather", False, url="https://services.swpc.noaa.gov")
        log(f"[swpc] fetch failed: {exc}")
        return
    if not isinstance(alerts, list):   # an error object here would crash the loop
        log(f"[swpc] unexpected response type ({type(alerts).__name__}) — skipping")
        SOURCES.report("NOAA space weather", False, url="https://services.swpc.noaa.gov")
        return
    issued = [_iso_epoch(str(a.get("issue_datetime", "")).replace(" ", "T") + "+00:00")
              for a in alerts]
    SOURCES.report("NOAA space weather", alerts, url="https://services.swpc.noaa.gov",
                   newest=max((t for t in issued if t), default=None),
                   quiet_days=c.get("quiet_after_days"))
    if first_time:
        state[key] = []
    for a in alerts:
        sid = f"{a.get('issue_datetime', '')}|{a.get('product_id', '')}"
        if sid in seen:
            continue
        low = (a.get("message") or "").lower()
        geo = ("geomagnetic storm category g" in low                       # predicted (watch/warning)
               or bool(re.search(r"geomagnetic k-index of [789]", low)))   # sudden strong storm (G3+)
        radio = bool(re.search(r"radio blackout.*?r[345]", low, re.S))
        solar = bool(re.search(r"solar radiation storm.*?s[345]", low, re.S))
        if not (geo or radio or solar):
            continue
        seen.add(sid)
        append_seen(state, key, [sid])
        if seed or first_time:
            continue
        body = "***SPACE WEATHER ALERT***\n\n" + _clean_swpc(a.get("message", ""))
        img = c.get("aurora_image") if geo else None
        log(f"[swpc] {a.get('product_id')} -> posting (aurora={'y' if geo else 'n'})")
        for pk in c["pages"]:
            fb.post(pk, f"{body}\n\n{FOOTERS.get(pk, FOOTERS['FCWXTH'])}", img)


def check_usdm_source(cfg, state) -> None:
    """The drought maps are only fetched on Thursdays, so look in on them hourly —
    otherwise a dead link would go unnoticed until the weekly post had no map."""
    c = cfg.get("usdm_drought")
    if not c or time.time() - state.get("usdm_checked", 0) < 3600:
        return
    state["usdm_checked"] = int(time.time())
    urls = [s["image"] for s in c.get("states", []) if s.get("image")]
    ok, dates = bool(urls), []
    for u in urls:
        try:
            r = requests.head(u, headers={"User-Agent": USER_AGENT}, timeout=20,
                              allow_redirects=True)
            ok = ok and r.status_code == 200 and \
                r.headers.get("content-type", "").startswith("image")
            dates.append(parsedate_to_datetime(r.headers["last-modified"]).timestamp())
        except requests.RequestException:
            ok = False
        except (KeyError, TypeError, ValueError):
            pass                       # no date given: can't judge its age
    SOURCES.report("U.S. Drought Monitor maps", ok, url=urls[0] if urls else "",
                   newest=min(dates) if dates else None,
                   quiet_days=c.get("quiet_after_days"))


def process_usdm(cfg, fb, state, *, seed):
    """U.S. Drought Monitor — once a week (released Thursdays)."""
    c = cfg.get("usdm_drought")
    if not c:
        return
    now = datetime.now(ZoneInfo("America/Chicago"))
    yw = now.strftime("%G-W%V")
    if state.get("usdm_week") == yw:
        return
    if seed:
        state["usdm_week"] = yw
        return
    # USDM publishes Thursday ~7:30 AM Central. Waiting until 9 AM Thursday keeps
    # the 12:01 AM cycle from posting LAST week's map as "this week's update";
    # Fri-Sun still catch up if the runner was down all Thursday. (Mon=0..Sun=6)
    if now.weekday() < 3 or (now.weekday() == 3 and now.hour < 9):
        return
    state["usdm_week"] = yw
    # Each state gets its own post + map. Falls back to the old single-image form.
    states = c.get("states") or [{"name": "Alabama", "image": c.get("image")}]
    text_tmpl = c.get("text", "U.S. Drought Monitor — this week's update for {state}.")
    log(f"[usdm] weekly drought update {yw} ({len(states)} states)")
    for st in states:
        body = text_tmpl.format(state=st["name"])
        for pk in c["pages"]:
            fb.post(pk, f"{body}\n\n{FOOTERS.get(pk, FOOTERS['FCWXTH'])}", st.get("image"))


def _truncate(text: str, limit: int) -> str:
    """Cut long text at the last paragraph/sentence break before `limit`
    instead of mid-word."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    for sep in ("\n\n", "\n", ". ", " "):
        i = cut.rfind(sep)
        if i > limit // 2:
            return cut[:i].rstrip() + " …"
    return cut.rstrip() + " …"


def _mentions_area(text: str, terms: list) -> bool:
    low = text.lower()
    return any(re.search(r"\b" + re.escape(t.lower()) + r"\b", low) for t in terms)


def _md_polygon(text: str) -> list:
    """[(lon, lat), ...] from a discussion's LAT...LON block: each 8-digit group is
    lat then lon in hundredths, with the leading 1 dropped west of 100W."""
    m = re.search(r"LAT\.\.\.LON\s+((?:\d{8}\s*)+)", text)
    pts = []
    for g in re.findall(r"\d{8}", m.group(1)) if m else []:
        lon = int(g[4:]) / 100
        pts.append((-(lon + 100 if lon < 50 else lon), int(g[:4]) / 100))
    return pts if len(pts) >= 3 else []


def _inside(pt, poly) -> bool:
    x, y = pt
    hit = False
    for (x1, y1), (x2, y2) in zip(poly, poly[1:] + poly[:1]):
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            hit = not hit
    return hit


def _areas_overlap(a: list, b: list) -> bool:
    def side(o, p, q):
        return (p[0] - o[0]) * (q[1] - o[1]) - (p[1] - o[1]) * (q[0] - o[0])

    def cross(p, q, r, s):
        return (side(p, q, r) > 0) != (side(p, q, s) > 0) and \
               (side(r, s, p) > 0) != (side(r, s, q) > 0)
    return (any(_inside(p, b) for p in a) or any(_inside(p, a) for p in b)
            or any(cross(p, q, r, s) for p, q in zip(a, a[1:] + a[:1])
                   for r, s in zip(b, b[1:] + b[:1])))


def _md_seen_before(num: str, day: str, seen) -> bool:
    """Was this discussion already handled? The feed puts TODAY's date in the id,
    so the same discussion gets a second id at midnight UTC. Same number within 2
    days = same discussion (numbers only repeat a year later)."""
    for uid in seen:
        m = re.search(r"md0*(\d+)\.html/(\d{8})$", uid)
        if m and int(m.group(1)) == int(num):
            try:
                gap = datetime.strptime(day, "%Y%m%d") - datetime.strptime(m.group(2), "%Y%m%d")
            except ValueError:
                continue
            if abs(gap.days) <= 2:
                return True
    return False


def process_spc_md(cfg, fb, state, *, seed):
    """SPC Mesoscale Discussions that touch our counties (pre-watch heads-up)."""
    c = cfg.get("spc_mesoscale")
    if not c:
        return
    key = "spc_md"
    first_time = key not in state
    seen = set(state.get(key, []))
    parsed = fetch_feed(c["feed"])
    # Always lists something, if only "No MDs are in effect". Quiet = the file
    # itself has stopped being rebuilt.
    built = (parsed.get("feed") or {}).get("updated_parsed") if parsed else None
    SOURCES.report("SPC mesoscale discussions", parsed and parsed.entries, url=c["feed"],
                   newest=calendar.timegm(built) if built else None,
                   quiet_days=c.get("quiet_after_days"))
    if not parsed:
        return
    if first_time:
        state[key] = []
    area = [tuple(p) for p in c.get("area", [])]
    for e in reversed(parsed.entries):
        uid = entry_uid(e)
        m = re.search(r"md0*(\d+)\.html/(\d{8})$", uid)
        if not m or uid in seen:          # no number = the "No MDs in effect" line
            continue
        num, day = m.group(1).zfill(4), m.group(2)
        if seed or first_time or _md_seen_before(num, day, seen):
            seen.add(uid)
            append_seen(state, key, [uid])
            continue
        title = strip_html(getattr(e, "title", ""))
        try:
            r = requests.get(f"https://www.spc.noaa.gov/products/md/md{num}.html",
                             headers={"User-Agent": USER_AGENT}, timeout=20)
            pm = re.search(r"<pre[^>]*>(.*?)</pre>", r.text, re.S | re.I) \
                if r.status_code == 200 else None
        except requests.RequestException:
            pm = None
        if not pm:       # can't tell where it is: not marked seen, so try next cycle
            log(f"[spc_md] {num}: text not available yet — will try again")
            continue
        seen.add(uid)
        append_seen(state, key, [uid])
        disc = strip_html(pm.group(1))
        shape = _md_polygon(disc)
        if shape and area:
            ours = _areas_overlap(shape, area)
        else:            # no usable outline: go by the "Areas affected" line
            am = re.search(r"Areas affected\.*(.*?)(?:Concerning|Valid|\n\s*\n)", disc, re.S)
            ours = _mentions_area(am.group(1) if am else disc, c.get("match", []))
        if not ours:
            log(f"[spc_md] {num}: outside our counties — not posted")
            continue
        img = f"https://www.spc.noaa.gov/products/md/mcd{num}.png"
        body = f"{c.get('prefix', '***SPC MESOSCALE DISCUSSION***')}\n\n{_truncate(disc, 1800)}"
        log(f"[spc_md] {title} -> posting (our area)")
        for pk in c["pages"]:
            fb.post(pk, f"{body}\n\n{FOOTERS.get(pk, FOOTERS['FCWXTH'])}", img, ttl=7200)


# --------------------------------------------------------------------------- #
# Source alarms — "can't be reached" and "gone quiet"
# --------------------------------------------------------------------------- #
def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40].strip("-")


def check_sources(cfg, state) -> None:
    """Phone alarm when a source fails for hours, or stops publishing.

    WHY: a dead source looks exactly like one with no news. The NASA picture was
    gone a month and two pages for longer before anyone knew (Dec 2026 audit).
    The NWS alert feeds, the NASA picture and a silent home station have their own,
    faster alarms; this covers everything else.

    One alarm per problem, closed again when it clears. If half or more of the
    sources on one website fail together, that is ONE problem with that website."""
    rules = cfg.get("source_alarms") or {}
    if not rules:
        return
    after_s = float(rules.get("unreachable_after_hours", 6)) * 3600
    now = time.time()
    box = state.setdefault("source_health", {})
    failing, alarms = box.setdefault("failing", {}), box.setdefault("alarms", {})

    for name, r in SOURCES.seen.items():
        if r["ok"]:
            failing.pop(name, None)
            continue
        f = failing.get(name)
        if not f or now - f["last"] > 3 * 3600:    # we weren't looking in between
            f = failing[name] = {"since": int(now), "fails": 0, "host": r["host"]}
        f["last"] = int(now)
        f["fails"] += 1
    for name in [n for n, f in failing.items() if now - f["last"] > 3 * 86400]:
        failing.pop(name)                          # no longer in feeds.yaml

    down = {n: f for n, f in failing.items()
            if now - f["since"] >= after_s and f["fails"] >= 3}
    wanted, grouped = {}, set()
    for host in {f["host"] for f in down.values()}:
        ours = {n for n, r in SOURCES.seen.items() if r["host"] == host}
        bad = sorted(n for n, f in down.items() if f["host"] == host)
        if len(ours) >= 2 and len(bad) >= 2 and len(bad) * 2 >= len(ours):
            grouped.update(bad)
            wanted["down-" + _slug(host)] = (
                host, f"\u26A0\uFE0F {host} can't be reached",
                f"**{len(bad)} sources on {host}** have failed for over "
                f"{after_s / 3600:.0f} hours:\n\n" + "\n".join("- " + n for n in bad)
                + "\n\nThey fail together, so the trouble is most likely that website.")
    for name, f in down.items():
        if name not in grouped:
            wanted["down-" + _slug(name)] = (
                name, f"\u26A0\uFE0F Can't reach: {name}",
                f"the poster has not been able to read **{name}** for over "
                f"**{(now - f['since']) / 3600:.0f} hours**.")

    hour = datetime.fromtimestamp(now, ZoneInfo("America/Chicago")).hour
    for name, r in SOURCES.seen.items():
        label = "quiet-" + _slug(name)
        if not r["ok"] or not r["newest"] or not r["quiet_days"]:
            if label in alarms:
                wanted[label] = None               # can't tell: leave it as it is
            continue
        days = (now - r["newest"]) / 86400
        if days > r["quiet_days"]:
            # Not urgent, so never a buzz in the middle of the night.
            if label in alarms or 8 <= hour < 20:
                wanted[label] = (
                    name, f"\U0001F507 Gone quiet: {name}",
                    f"**{name}** has published nothing new for **{days:.0f} days**. "
                    f"More than {r['quiet_days']:g} is not normal for it.\n\n"
                    "The poster can still read it, so it has probably closed, moved or "
                    "just stopped posting. Have a look at the source itself.")

    for label, w in wanted.items():
        if w and label not in alarms:
            name, title, body = w
            if _raise_alert(title, body + "\n\nOther posts are not affected. This issue "
                            "closes itself when the source is back.", label):
                alarms[label] = name
                log(f"[sources] alarm raised: {title}")
    for label in [x for x in alarms if x not in wanted]:
        name = alarms[label]
        if name in failing and label.startswith("down-"):
            continue                               # now part of a website alarm
        if label.startswith("quiet-") and name not in SOURCES.seen:
            continue                               # not checked this cycle
        alarms.pop(label)
        _resolve_alert(label, f"{name} is working again.")
        log(f"[sources] cleared: {label}")


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", action="store_true",
                    help="mark current items as seen without posting (first run)")
    ap.add_argument("--dry-run", action="store_true",
                    help="show what would be posted; do not call Facebook")
    ap.add_argument("--selftest", action="store_true",
                    help="post one UNPUBLISHED draft to each page to verify tokens")
    args = ap.parse_args()

    cfg = load_config()
    state = load_state()
    attach_image = bool(cfg.get("defaults", {}).get("attach_image", True))
    fb = Facebook(cfg["pages"], dry_run=args.dry_run, state=state,
                  checkpoint=lambda: save_state(state))

    if args.selftest:
        log("SELF-TEST — creating one unpublished draft post per page.")
        all_ok = True
        for pk in cfg["pages"]:
            if not fb.selftest(pk):
                all_ok = False
        log("Self-test PASSED." if all_ok else "Self-test had FAILURES (see above).")
        return 0 if all_ok else 1

    if args.seed:
        log("SEED MODE — recording current items as seen, NOT posting.")

    def step(label, fn, *a, **kw):
        """Run one source in isolation, then persist state immediately.
        Isolation: one broken source must not abort the rest. Persistence:
        a crash or runner shutdown can then never rewind posts already made —
        without this, a crash mid-run meant every post since startup was
        re-posted on the next 60-second cycle."""
        try:
            fn(*a, **kw)
        except Exception as exc:  # noqa: BLE001 — log, count, keep going
            log(f"[{label}] UNEXPECTED ERROR ({type(exc).__name__}): "
                f"{scrub_secrets(exc)}")
            fb.failures += 1
        if not args.dry_run:
            save_state(state)

    # Groups A + B
    for item in cfg.get("rss_app_feeds", []) + cfg.get("official_feeds", []):
        step(item["name"], process_simple_feed, item, fb, state,
             seed=args.seed, attach_image=attach_image)
    # Group C (currently disabled in feeds.yaml)
    for item in cfg.get("iem_office_feeds", []):
        step(item["name"], process_simple_feed, item, fb, state,
             seed=args.seed, attach_image=attach_image,
             match_any=item.get("match_any"))
    # Group D
    county_cfg = cfg.get("county_alert_feeds")
    if county_cfg:
        # Emergencies the Community Service Alerts already cover are skipped here,
        # or one in our own counties would go up twice on FCWXTH.
        csa = cfg.get("community_service_alerts") or {}
        step("county_alerts", process_county_alerts, county_cfg, fb, state,
             seed=args.seed, skip_events=csa.get("events", []) if csa.get("pages") else ())

    # USGS earthquakes (official feed + ShakeMap image)
    step("usgs_quakes", process_usgs_quakes, cfg, fb, state, seed=args.seed)

    # Group G — Community Service Alerts (state-wide non-weather emergencies)
    step("community_alerts", process_community_alerts, cfg, fb, state, seed=args.seed)

    # Posts Facebook refused earlier. After the two alert sources, which first
    # clear out any waiting alert NWS has cancelled or replaced.
    if not args.seed:
        step("outbox", fb.flush_outbox)

    # Group E — weather-condition & sunrise/sunset posts
    step("weather_conditions", process_weather_conditions, cfg, fb, state, seed=args.seed)

    # Personal weather station (KALPHILC8) — conditions card + rain + heat/cold alerts
    step("station", process_station, cfg, fb, state, seed=args.seed)
    # Station HEALTH (battery/signal via My AcuRite) — separate step so a
    # failure here can never take the weather posting down with it.
    step("station_health", process_station_health, cfg, state, seed=args.seed)

    # Extras — NASA APOD, space weather, drought monitor, SPC mesoscale discussions
    step("nasa_apod", process_nasa_apod, cfg, fb, state, seed=args.seed)
    step("swpc", process_swpc, cfg, fb, state, seed=args.seed)
    step("usdm", process_usdm, cfg, fb, state, seed=args.seed)
    step("spc_md", process_spc_md, cfg, fb, state, seed=args.seed)

    # Last: every source has reported in by now.
    if not args.seed and not args.dry_run:
        # Not step(): a fault in a health check must not count as a posting failure.
        for check in (check_usdm_source, check_sources):
            try:
                check(cfg, state)
            except Exception as exc:  # noqa: BLE001
                log(f"[sources] {check.__name__} failed: {type(exc).__name__}: "
                    f"{scrub_secrets(exc)}")
        # step() normally does this. Without it the 6-hour clock restarts every cycle.
        save_state(state)

    if args.dry_run:
        log("Done (dry-run — state NOT saved).")
    else:
        log("Done.")
    if fb.failures:
        log(f"WARNING: {fb.failures} failure(s) this run — see errors above.")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
