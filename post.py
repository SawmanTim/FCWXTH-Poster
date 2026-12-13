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
Other keys (also env vars / GitHub secrets): NASA_API_KEY, WU_API_KEY.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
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
GRAPH_VERSION = os.environ.get("GRAPH_VERSION", "v21.0")
ALERTS_API = "https://api.weather.gov/alerts/active"
USER_AGENT = "FCWXTH-Poster (contact: sawmantim@hotmail.com)"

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


def _fb_transient(resp) -> bool:
    """True only for errors worth retrying: any 5xx, plus Facebook's generic
    code 1 ("unknown error") and code 2 ("service temporarily unavailable"),
    which it hands back for momentary server-side hiccups on photo uploads —
    e.g. the 500 code-1 "reduce the amount of data" blip that lost a card on
    2026-07-19. Real 4xx problems (190 expired token, bad request) are NOT
    retried: retrying those just burns cycles and hides the true cause."""
    if resp.status_code >= 500:
        return True
    try:
        return resp.json().get("error", {}).get("code") in (1, 2)
    except ValueError:
        return False


class Facebook:
    def __init__(self, page_ids: dict, dry_run: bool = False):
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
            return True
        except requests.RequestException as exc:
            log(f"  [{page_key}] ERROR: {exc}")
            return False

    def _graph_post(self, url: str, **kwargs):
        """POST to the Graph API, retrying transient server-side failures with
        backoff. Returns the final Response for the caller to inspect; a network
        exception on the last attempt propagates to the caller's handler."""
        for attempt in range(1, FB_RETRIES + 1):
            last = attempt == FB_RETRIES
            try:
                r = requests.post(url, **kwargs)
            except requests.RequestException:
                if last:
                    raise
            else:
                if last or r.status_code < 400 or not _fb_transient(r):
                    return r
                log(f"  transient Graph error {r.status_code} — "
                    f"retrying ({attempt + 1}/{FB_RETRIES})")
            time.sleep(FB_RETRY_BACKOFF[min(attempt - 1, len(FB_RETRY_BACKOFF) - 1)])

    def post(self, page_key: str, message: str, image_url: str | None) -> bool:
        page_id = self.page_ids[page_key]
        token = self._token(page_key)
        if self.dry_run or not token:
            tag = "DRY-RUN" if self.dry_run else "NO-TOKEN(skipped)"
            log(f"  [{tag}] -> {page_key}: {message[:90]!r} "
                f"{'(+image)' if image_url else ''}")
            if not self.dry_run:
                self.failures += 1   # missing token = post silently dropped
            return self.dry_run  # in dry-run we count it as 'handled'
        try:
            if image_url:
                endpoint = f"https://graph.facebook.com/{GRAPH_VERSION}/{page_id}/photos"
                # Download the image and upload the actual BYTES (multipart "source").
                # Far more reliable than passing url= and hoping Facebook's scraper
                # fetches it — dynamic images like the IEM maps often fail via url=.
                im = None
                try:
                    im = requests.get(image_url, timeout=30,
                                      headers={"User-Agent": USER_AGENT})
                except requests.RequestException:
                    im = None
                if im is not None and im.status_code == 200 and \
                        im.headers.get("content-type", "").startswith("image"):
                    r = self._graph_post(
                        endpoint,
                        data={"caption": message, "access_token": token},
                        files={"source": ("map.png", im.content,
                                          im.headers.get("content-type", "image/png"))},
                        timeout=60)
                else:
                    r = self._graph_post(
                        endpoint,
                        data={"url": image_url, "caption": message, "access_token": token},
                        timeout=30)
            else:
                endpoint = f"https://graph.facebook.com/{GRAPH_VERSION}/{page_id}/feed"
                r = self._graph_post(
                    endpoint,
                    data={"message": message, "access_token": token}, timeout=30)
            if r.status_code >= 400:
                # if a photo post fails (e.g. bad image), retry as plain text
                if image_url:
                    log(f"  photo post failed ({r.status_code}); retrying as text")
                    return self.post(page_key, message, None)
                self.failures += 1
                log(f"  ERROR posting to {page_key}: {r.status_code} {r.text[:200]}")
                return False
            log(f"  posted to {page_key} (id={r.json().get('id', '?')})")
            return True
        except requests.RequestException as exc:
            self.failures += 1
            log(f"  ERROR posting to {page_key}: {exc}")
            return False

    def post_bytes(self, page_key: str, message: str, image_bytes: bytes,
                   filename: str = "card.png") -> bool:
        """Post a locally-generated image (raw PNG bytes) with a caption."""
        page_id = self.page_ids[page_key]
        token = self._token(page_key)
        if self.dry_run or not token:
            tag = "DRY-RUN" if self.dry_run else "NO-TOKEN(skipped)"
            log(f"  [{tag}] -> {page_key}: {message[:80]!r} (+generated image)")
            if not self.dry_run:
                self.failures += 1
            return self.dry_run
        try:
            r = self._graph_post(
                f"https://graph.facebook.com/{GRAPH_VERSION}/{page_id}/photos",
                data={"caption": message, "access_token": token},
                files={"source": (filename, image_bytes, "image/png")},
                timeout=60)
            if r.status_code >= 400:
                self.failures += 1
                log(f"  ERROR posting image to {page_key}: {r.status_code} {r.text[:200]}")
                return False
            log(f"  posted image to {page_key} (id={r.json().get('id', '?')})")
            return True
        except requests.RequestException as exc:
            self.failures += 1
            log(f"  ERROR posting image to {page_key}: {exc}")
            return False


# --------------------------------------------------------------------------- #
# Feed fetching
# --------------------------------------------------------------------------- #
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
    seen = set(state.get(key, []))
    parsed = fetch_feed(item["url"])
    if not parsed:
        return
    new_ids = []
    for entry in reversed(parsed.entries):       # oldest first
        uid = entry_uid(entry)
        if not uid or uid in seen:
            continue
        new_ids.append(uid)

        title = strip_html(getattr(entry, "title", ""))
        body = ""
        if getattr(entry, "content", None):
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

        if seed:
            continue  # record as seen, don't post

        base = render(item["template"], title=title, content=content, url=link)
        # a feed may pin a fixed image (e.g. the NHC outlook graphic); else use the entry's
        img = item.get("image") or (entry_image(entry) if attach_image else None)
        log(f"[{item['name']}] new: {title[:70]!r}")
        for pk in item["pages"]:
            footer = FOOTERS.get(pk, "")
            msg = f"{base}\n\n{footer}" if footer else base
            fb.post(pk, msg, img)

    if new_ids:
        append_seen(state, key, new_ids)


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


def iem_map_url(props: dict) -> str | None:
    """Build the IEM Autoplot #208 map image URL from the alert's VTEC code."""
    for v in (props.get("parameters") or {}).get("VTEC", []) or []:
        m = re.search(r"/[A-Z]\.[A-Z]{3}\.([A-Z]{4})\.([A-Z]{2})\.([A-Z])\.(\d{4})\.(\d{2})\d{4}T", v)
        if m:
            office, ph, sig, etn, yy = m.groups()
            wfo = office[1:] if len(office) == 4 else office   # KHUN -> HUN
            year = 2000 + int(yy)
            return ("https://mesonet.agron.iastate.edu/plotting/auto/plot/208/"
                    f"network:WFO::wfo:{wfo}::year:{year}::phenomenav:{ph}::"
                    f"significancev:{sig}::etn:{etn}::opt:single::_r:t::dpi:100.png")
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


def process_county_alerts(cfg, fb, state, *, seed):
    """Group D — pull all zones in ONE api.weather.gov call, consolidate by event."""
    counties = cfg["counties"]
    by_zone = {c["zone"]: c for c in counties}
    zones = ",".join(by_zone)
    key = "county_alerts"
    seen = set(state.get(key, []))

    try:
        r = requests.get(ALERTS_API, params={"zone": zones}, timeout=40,
                         headers={"User-Agent": USER_AGENT,
                                  "Accept": "application/geo+json"})
        r.raise_for_status()
        features = r.json().get("features", [])
    except (requests.RequestException, ValueError) as exc:
        log(f"[county_alerts] fetch failed: {exc}")
        return

    new_ids = []
    for feat in features:
        alert_id = feat.get("id", "")
        if not alert_id or alert_id in seen:
            continue
        new_ids.append(alert_id)
        if seed:
            continue

        props = feat.get("properties", {})
        # which of OUR counties does this alert touch?
        hit_zones = {zone_from_url(z) for z in props.get("affectedZones", [])}
        matched = [by_zone[z] for z in hit_zones if z in by_zone]
        if not matched:
            continue

        county_names = sorted({f"{c['county']}, {c['state']}" for c in matched})
        pages = sorted({p for c in matched for p in c["pages"]})
        img = iem_map_url(props)   # IEM Autoplot map of the warning polygon
        log(f"[county_alerts] {props.get('event','alert')} -> "
            f"{len(county_names)} counties, pages={pages}, map={'yes' if img else 'no'}")
        for pk in pages:
            fb.post(pk, build_alert_message(props, county_names, pk), img)

    if new_ids:
        append_seen(state, key, new_ids)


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
    ua = {"User-Agent": USER_AGENT, "Accept": "application/geo+json"}

    features = []
    for stt in csa.get("states", []):
        try:
            r = requests.get(ALERTS_API, params={"area": stt}, headers=ua, timeout=40)
            r.raise_for_status()
            features += r.json().get("features", [])
        except (requests.RequestException, ValueError) as exc:
            log(f"[community_alerts] {stt} fetch failed: {exc}")

    new_ids, handled = [], set()
    for feat in features:
        aid = feat.get("id", "")
        props = feat.get("properties", {})
        if (props.get("event") or "").lower() not in events:
            continue                      # weather / non-emergency -> skip
        if not aid or aid in seen or aid in handled:
            continue                      # dedupe (alerts can span states)
        new_ids.append(aid)
        handled.add(aid)
        if seed:
            continue
        log(f"[community_alerts] {props.get('event','alert')} -> pages={pages}")
        for pk in pages:
            fb.post(pk, build_community_message(props, pk), None)

    if new_ids:
        append_seen(state, key, new_ids)


# --------------------------------------------------------------------------- #
# Group E — weather-condition & sunrise/sunset posts (event-triggered)
# --------------------------------------------------------------------------- #
def fetch_current_obs(lat, lon, station_id: str | None = None) -> dict | None:
    """Latest temperature (F) + condition text from the nearest NWS station.
    Pass a cached station_id to skip the two nearest-station lookup calls —
    the answer never changes, and api.weather.gov asks clients to cache it."""
    ua = {"User-Agent": USER_AGENT, "Accept": "application/geo+json"}
    try:
        sid = station_id
        if not sid:
            pts = requests.get(f"https://api.weather.gov/points/{lat},{lon}",
                               headers=ua, timeout=30).json()
            st_url = pts["properties"]["observationStations"]
            sid = requests.get(st_url, headers=ua, timeout=30).json() \
                ["features"][0]["properties"]["stationIdentifier"]
        o = requests.get(f"https://api.weather.gov/stations/{sid}/observations/latest",
                         headers=ua, timeout=30).json()["properties"]
        c = (o.get("temperature") or {}).get("value")
        return {"tempF": round(c * 9 / 5 + 32) if c is not None else None,
                "cond": o.get("textDescription") or "",
                "time": o.get("timestamp") or "",
                "station": sid}
    except (requests.RequestException, KeyError, ValueError, IndexError) as exc:
        log(f"  obs fetch failed ({lat},{lon}): {exc}")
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


def process_weather_conditions(cfg, fb, state, *, seed):
    locs = cfg.get("weather_locations", {})
    posts = cfg.get("weather_condition_posts", [])
    if not posts:
        return
    wx = state.setdefault("wx", {})
    obs = {}
    for name, l in locs.items():
        st = wx.setdefault(name, {})
        o = fetch_current_obs(l["lat"], l["lon"], station_id=st.get("station_id"))
        if o:
            st["station_id"] = o["station"]   # cache — skips 2 of 3 API calls next cycle
        elif st.get("station_id"):
            st.pop("station_id", None)        # cached station may have died; re-resolve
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
                if want in o["cond"].lower() and want not in st.get("cond", ""):
                    fire = True
                fields = {"time": _fmt_dt(o["time"], tz), "condition": o["cond"]}
        elif trig.startswith("temp_above:"):
            t = float(trig.split(":", 1)[1])
            if o and o["tempF"] is not None:
                prev = st.get("temp")
                if o["tempF"] > t and (prev is None or prev <= t):
                    fire = True
                fields = {"time": _fmt_dt(o["time"], tz), "tempF": o["tempF"]}
        elif trig.startswith("temp_below:"):
            t = float(trig.split(":", 1)[1])
            if o and o["tempF"] is not None:
                prev = st.get("temp")
                if o["tempF"] < t and (prev is None or prev >= t):
                    fire = True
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
            fb.post(page, msg, None)

    # update baselines AFTER all triggers are evaluated (so edges compare to prior)
    for name, o in obs.items():
        if o:
            st = wx.setdefault(name, {})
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
    return fb.post(page, msg, None)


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

    # Rain onset (edge: not raining -> raining). A null precipRate means "no
    # data", not "dry" — leave the latch untouched so one blank sample can't
    # re-fire the onset post in the middle of the same storm.
    if sc.get("rain") and data["precip_rate"] is not None:
        if not first and raining and not stt.get("raining"):
            _station_post(fb, page, fmt("rain"), attribution, disclaimer=disc)
            log("[station] rain onset posted")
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
        feats = requests.get(uq["feed"], headers={"User-Agent": USER_AGENT},
                             timeout=40).json().get("features", [])
    except (requests.RequestException, ValueError) as exc:
        log(f"[usgs] fetch failed: {exc}")
        return

    new_ids = []
    for f in feats:
        eid = f.get("id", "")
        if not eid or eid in seen:
            continue
        new_ids.append(eid)
        if seed or first_time:
            continue
        p = f.get("properties", {})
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

    if new_ids or first_time:
        append_seen(state, key, new_ids)


# --------------------------------------------------------------------------- #
# Extras — NASA APOD, space weather, drought monitor, SPC mesoscale discussions
# --------------------------------------------------------------------------- #
def process_nasa_apod(cfg, fb, state, *, seed):
    """NASA Astronomy Picture of the Day — posts once per day."""
    c = cfg.get("nasa_apod")
    if not c:
        return
    if time.time() - state.get("apod_fetch_ts", 0) < 3000:   # throttle ~50 min (DEMO_KEY safe)
        return
    try:
        d = requests.get("https://api.nasa.gov/planetary/apod",
                         params={"api_key": os.environ.get("NASA_API_KEY", "DEMO_KEY"),
                                 "thumbs": "true"},
                         headers={"User-Agent": USER_AGENT}, timeout=30).json()
    except (requests.RequestException, ValueError) as exc:
        # failed fetch: retry in ~5 min instead of waiting out the full 50
        state["apod_fetch_ts"] = time.time() - 2700
        log(f"[apod] fetch failed: {scrub_secrets(exc)}")
        return
    state["apod_fetch_ts"] = time.time()   # full throttle only after a good fetch
    date = d.get("date", "")
    if not date or state.get("apod_date") == date:
        return
    if seed:
        state["apod_date"] = date
        return
    body = f"{c.get('prefix', 'NASA Astronomy Picture of the Day')}\n\n{d.get('title', '')}\n\n{d.get('explanation', '')}"
    if d.get("copyright"):
        body += f"\n\nImage credit: {d['copyright'].strip()}"
    if d.get("media_type") == "video" and d.get("url"):
        body += f"\n\nWatch: {d['url']}"
        img = d.get("thumbnail_url")
    else:
        img = d.get("url")   # standard size (hdurl can be too large for FB)
    state["apod_date"] = date
    log(f"[apod] {date}: {d.get('title', '')[:40]}")
    for pk in c["pages"]:
        fb.post(pk, f"{body}\n\n{FOOTERS.get(pk, FOOTERS['FCWXTH'])}", img)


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
        log(f"[swpc] fetch failed: {exc}")
        return
    if not isinstance(alerts, list):   # an error object here would crash the loop
        log(f"[swpc] unexpected response type ({type(alerts).__name__}) — skipping")
        return
    new_ids = []
    for a in alerts:
        sid = f"{a.get('issue_datetime', '')}|{a.get('product_id', '')}"
        if sid in seen:
            continue
        low = a.get("message", "").lower()
        geo = ("geomagnetic storm category g" in low                       # predicted (watch/warning)
               or bool(re.search(r"geomagnetic k-index of [789]", low)))   # sudden strong storm (G3+)
        radio = bool(re.search(r"radio blackout.*?r[345]", low, re.S))
        solar = bool(re.search(r"solar radiation storm.*?s[345]", low, re.S))
        if not (geo or radio or solar):
            continue
        new_ids.append(sid)
        if seed or first_time:
            continue
        body = "***SPACE WEATHER ALERT***\n\n" + _clean_swpc(a.get("message", ""))
        img = c.get("aurora_image") if geo else None
        log(f"[swpc] {a.get('product_id')} -> posting (aurora={'y' if geo else 'n'})")
        for pk in c["pages"]:
            fb.post(pk, f"{body}\n\n{FOOTERS.get(pk, FOOTERS['FCWXTH'])}", img)
    if new_ids or first_time:
        append_seen(state, key, new_ids)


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
    for t in terms:
        t = t.lower()
        if len(t) <= 3:
            if re.search(r"\b" + re.escape(t) + r"\b", low):
                return True
        elif t in low:
            return True
    return False


def process_spc_md(cfg, fb, state, *, seed):
    """SPC Mesoscale Discussions that mention our area (pre-watch heads-up)."""
    c = cfg.get("spc_mesoscale")
    if not c:
        return
    key = "spc_md"
    first_time = key not in state
    seen = set(state.get(key, []))
    parsed = fetch_feed(c["feed"])
    if not parsed:
        return
    terms = c.get("match", [])
    new_ids = []
    for e in reversed(parsed.entries):
        uid = entry_uid(e)
        if not uid or uid in seen:
            continue
        new_ids.append(uid)
        if seed or first_time:
            continue
        title = strip_html(getattr(e, "title", ""))
        m = re.search(r"(\d{3,4})", title + " " + getattr(e, "link", ""))
        num = m.group(1) if m else None
        disc, page_html = strip_html(getattr(e, "summary", "")), ""
        if num:
            try:
                page_html = requests.get(f"https://www.spc.noaa.gov/products/md/md{num}.html",
                                         headers={"User-Agent": USER_AGENT}, timeout=20).text
                pm = re.search(r"<pre[^>]*>(.*?)</pre>", page_html, re.S | re.I)
                if pm:
                    disc = strip_html(pm.group(1))
            except requests.RequestException:
                pass
        if terms and not _mentions_area(disc, terms):
            continue        # not our area
        img = f"https://www.spc.noaa.gov/products/md/mcd{num}.png" if num else None
        body = f"{c.get('prefix', '***SPC MESOSCALE DISCUSSION***')}\n\n{_truncate(disc, 1800)}"
        log(f"[spc_md] {title} -> posting (our area)")
        for pk in c["pages"]:
            fb.post(pk, f"{body}\n\n{FOOTERS.get(pk, FOOTERS['FCWXTH'])}", img)
    if new_ids or first_time:
        append_seen(state, key, new_ids)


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
    fb = Facebook(cfg["pages"], dry_run=args.dry_run)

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
        step("county_alerts", process_county_alerts, county_cfg, fb, state,
             seed=args.seed)

    # USGS earthquakes (official feed + ShakeMap image)
    step("usgs_quakes", process_usgs_quakes, cfg, fb, state, seed=args.seed)

    # Group G — Community Service Alerts (state-wide non-weather emergencies)
    step("community_alerts", process_community_alerts, cfg, fb, state, seed=args.seed)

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
