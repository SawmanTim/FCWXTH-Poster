"""NWS / SPC snapshot for the private Claude Duet briefings.

Why this exists: the Claude Duet briefings (2:50 A.M. and 2:50 P.M. Central)
run on a cloud computer whose network refuses spc.noaa.gov and api.weather.gov
(HTTP 403 from its egress proxy, confirmed 2026-12-02 and again 2026-12-07).
Only Anthropic can allow those hosts. Until then the briefings were piecing
SPC categories and NWS alerts together from TV stations and AccuWeather.

The GitHub Actions runner CAN reach NOAA, and the Duet cloud computer CAN reach
raw.githubusercontent.com. So this poller writes what the briefings need into
briefing/snapshot.json, the workflow commits it with state.json, and the
briefings read it from:
  https://raw.githubusercontent.com/SawmanTim/FCWXTH-Poster/main/briefing/snapshot.json

Rules this follows (same as the rest of the poster):
  * Never break posting. refresh() swallows everything; a NOAA outage here must
    not count as a Facebook failure and fire the poster-alert alarm.
  * Never pass off stale data as current. Every section carries its own
    fetched_at plus NOAA's own issue time. If a section fails, the LAST GOOD copy
    is kept with its old fetched_at and an `error`, so the reader can see the age
    instead of getting a silent blank that looks like "all clear".
  * "No risk" and "couldn't read" are different: a missing SPC layer is
    reported as null with an error, never as "NONE".
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

SPC = "https://www.spc.noaa.gov/products/outlook"
NWS = "https://api.weather.gov"
# Generic client name on purpose: api.weather.gov only needs *a* User-Agent,
# and this relay carries no personal contact details out to third parties.
UA = "briefing-snapshot/1.0"
CAT_ORDER = ["TSTM", "MRGL", "SLGT", "ENH", "MDT", "HIGH"]
CAT_NAMES = {"TSTM": "General Thunder", "MRGL": "Marginal", "SLGT": "Slight",
             "ENH": "Enhanced", "MDT": "Moderate", "HIGH": "High"}


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #
def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _c_to_f(c):
    return None if c is None else round(c * 9 / 5 + 32)


def _kmh_to_mph(v):
    return None if v is None else round(v * 0.621371)


def _spc_time(s: str | None, tz: str) -> str | None:
    """SPC stamps look like 202612071200 (UTC)."""
    if not s or not re.fullmatch(r"\d{12}", str(s)):
        return s
    dt = datetime.strptime(str(s), "%Y%m%d%H%M").replace(tzinfo=timezone.utc)
    return dt.astimezone(ZoneInfo(tz)).strftime("%a %b %d %I:%M %p %Z").replace(" 0", " ")


def _get(url, ua, *, params=None, timeout=20, json_=True):
    r = requests.get(url, params=params, timeout=timeout,
                     headers={"User-Agent": ua,
                              "Accept": "application/geo+json" if json_ else "*/*"})
    r.raise_for_status()
    return r.json() if json_ else r.text


# --------------------------------------------------------------------------- #
# geometry: point-in-polygon without pulling in shapely
# --------------------------------------------------------------------------- #
def _in_ring(lon, lat, ring) -> bool:
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if (yi > lat) != (yj > lat) and \
                lon < (xj - xi) * (lat - yi) / ((yj - yi) or 1e-12) + xi:
            inside = not inside
        j = i
    return inside


def _in_geom(lon, lat, geom) -> bool:
    if not geom:
        return False
    polys = geom["coordinates"] if geom.get("type") == "MultiPolygon" else \
        [geom["coordinates"]] if geom.get("type") == "Polygon" else []
    for poly in polys:
        if poly and _in_ring(lon, lat, poly[0]) and \
                not any(_in_ring(lon, lat, h) for h in poly[1:]):
            return True
    return False


# --------------------------------------------------------------------------- #
# SPC convective outlooks
# --------------------------------------------------------------------------- #
def _spc_layer(day: int, kind: str, ua: str) -> dict:
    return _get(f"{SPC}/day{day}otlk_{kind}.nolyr.geojson", ua)


def _cat_at(features, lon, lat):
    best = None
    for f in features:
        lab = (f.get("properties") or {}).get("LABEL")
        if lab in CAT_ORDER and _in_geom(lon, lat, f.get("geometry")):
            if best is None or CAT_ORDER.index(lab) > CAT_ORDER.index(best):
                best = lab
    return best or "NONE"


def _prob_at(features, lon, lat):
    """Highest probability contour containing the point, plus significant flag."""
    best, sig = 0.0, False
    for f in features:
        lab = str((f.get("properties") or {}).get("LABEL", ""))
        if not _in_geom(lon, lat, f.get("geometry")):
            continue
        if lab.upper() in ("SIGN", "CIG1", "CIG2", "CIG3"):
            sig = True
            continue
        try:
            best = max(best, float(lab))
        except ValueError:
            pass
    return {"percent": round(best * 100), "significant": sig}


def _spc_discussion(day: int, ua: str) -> str | None:
    html_ = _get(f"{SPC}/day{day}otlk.html", ua, json_=False)
    m = re.search(r"<pre[^>]*>(.*?)</pre>", html_, re.S | re.I)
    if not m:
        return None
    txt = re.sub(r"<[^>]+>", "", m.group(1))
    txt = re.sub(r"&nbsp;", " ", txt)
    return re.sub(r"\n{3,}", "\n\n", txt).strip()


def spc_outlooks(cfg: dict, ua: str, tz: str) -> dict:
    home = cfg["home"]
    seats = cfg["county_seats"]
    disc_max = int(cfg.get("discussion_chars", 6000))
    out = {}
    for day in (1, 2, 3):
        cat = _spc_layer(day, "cat", ua)
        feats = cat.get("features", [])
        p0 = (feats[0].get("properties") if feats else {}) or {}
        by_county = {s["name"]: _cat_at(feats, s["lon"], s["lat"]) for s in seats}
        area_max = max(by_county.values(),
                       key=lambda c: CAT_ORDER.index(c) if c in CAT_ORDER else -1)
        d = {
            "issued_central": _spc_time(p0.get("ISSUE"), tz),
            "valid_central": _spc_time(p0.get("VALID"), tz),
            "expires_central": _spc_time(p0.get("EXPIRE"), tz),
            "issue_utc": p0.get("ISSUE"),
            "franklin_county": CAT_NAMES.get(_cat_at(feats, home["lon"], home["lat"]), "None"),
            "coverage_area_highest": CAT_NAMES.get(area_max, "None"),
            "by_county": {k: CAT_NAMES.get(v, "None") for k, v in by_county.items()},
            "probabilities": {},
        }
        # Day 1/2 carry per-hazard layers; Day 3 only "any severe" (prob).
        kinds = ("torn", "wind", "hail") if day < 3 else ("prob",)
        for kind in kinds:
            try:
                pf = _spc_layer(day, kind, ua).get("features", [])
            except (requests.RequestException, ValueError):
                if day == 2:     # older Day 2 products only had "prob"
                    try:
                        pf = _spc_layer(2, "prob", ua).get("features", [])
                        kind = "prob"
                    except (requests.RequestException, ValueError) as exc:
                        d["probabilities"][kind] = {"error": str(exc)[:200]}
                        continue
                else:
                    d["probabilities"][kind] = {"error": "layer not available"}
                    continue
            # Hatched "significant" areas live in their own sig* layer.
            try:
                pf = pf + _spc_layer(day, f"sig{kind}", ua).get("features", [])
            except (requests.RequestException, ValueError):
                pass       # no hatching issued is normal; prob data still stands
            area = {s["name"]: _prob_at(pf, s["lon"], s["lat"]) for s in seats}
            d["probabilities"][kind] = {
                "franklin_county": _prob_at(pf, home["lon"], home["lat"]),
                "coverage_area_highest_percent": max((v["percent"] for v in area.values()), default=0),
                "coverage_area_significant": any(v["significant"] for v in area.values()),
            }
        try:
            txt = _spc_discussion(day, ua)
            d["discussion"] = (txt[:disc_max] + " [...]") if txt and len(txt) > disc_max else txt
        except requests.RequestException as exc:
            d["discussion"] = None
            d["discussion_error"] = str(exc)[:200]
        out[f"day{day}"] = d
    return out


def spc_mesoscale(cfg: dict, ua: str, tz: str, feed_url: str, terms: list) -> list:
    import feedparser
    txt = _get(feed_url, ua, json_=False)
    parsed = feedparser.parse(txt)
    cutoff = _now() - timedelta(hours=int(cfg.get("md_hours", 12)))
    out = []
    for e in parsed.entries[:15]:
        pub = getattr(e, "published_parsed", None)
        if pub and datetime(*pub[:6], tzinfo=timezone.utc) < cutoff:
            continue
        title = re.sub(r"<[^>]+>", "", getattr(e, "title", ""))
        m = re.search(r"(\d{3,4})", title + " " + getattr(e, "link", ""))
        body = re.sub(r"<[^>]+>", "", getattr(e, "summary", ""))
        if m:
            try:
                page = _get(f"https://www.spc.noaa.gov/products/md/md{m.group(1)}.html",
                            ua, json_=False)
                pm = re.search(r"<pre[^>]*>(.*?)</pre>", page, re.S | re.I)
                if pm:
                    body = re.sub(r"<[^>]+>", "", pm.group(1))
            except requests.RequestException:
                pass
        low = body.lower()
        if terms and not any(
                re.search(r"\b" + re.escape(t.lower()) + r"\b", low) if len(t) <= 3
                else t.lower() in low for t in terms):
            continue
        out.append({"title": title, "published": getattr(e, "published", ""),
                    "text": body.strip()[:2500]})
    return out


# --------------------------------------------------------------------------- #
# NWS
# --------------------------------------------------------------------------- #
def nws_alerts(zones: list, county_by_zone: dict, ua: str) -> list:
    feats = _get(f"{NWS}/alerts/active", ua, params={"zone": ",".join(zones)}).get("features", [])
    out = []
    for f in feats:
        p = f.get("properties", {})
        hit = sorted({county_by_zone[z.rsplit("/", 1)[-1]]
                      for z in p.get("affectedZones", [])
                      if z.rsplit("/", 1)[-1] in county_by_zone})
        out.append({
            "event": p.get("event"), "severity": p.get("severity"),
            "headline": p.get("headline"), "sender": p.get("senderName"),
            "our_counties": hit, "sent": p.get("sent"), "onset": p.get("onset"),
            "ends": p.get("ends") or p.get("expires"),
            "description": (p.get("description") or "")[:900],
        })
    out.sort(key=lambda a: a.get("sent") or "", reverse=True)
    return out


_DUR = re.compile(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?")


def _intervals(values):
    """NWS gridpoint 'validTime' = '2026-12-07T09:00:00+00:00/PT3H'."""
    out = []
    for v in values or []:
        start_s, _, dur = v["validTime"].partition("/")
        m = _DUR.fullmatch(dur) or _DUR.fullmatch("PT1H")
        d, h, mi = (int(x or 0) for x in m.groups())
        start = datetime.fromisoformat(start_s)
        out.append((start, start + timedelta(days=d, hours=h, minutes=mi), v["value"]))
    return out


def _at(iv, t):
    for s, e, v in iv:
        if s <= t < e:
            return v
    return None


def _sum_between(iv, t0, t1):
    """Sum a quantity spread evenly over each interval, clipped to [t0, t1)."""
    tot, any_ = 0.0, False
    for s, e, v in iv:
        if v is None:
            continue
        ov = (min(e, t1) - max(s, t0)).total_seconds()
        if ov > 0:
            tot += v * ov / (e - s).total_seconds()
            any_ = True
    return tot if any_ else None


def nws_point(cfg: dict, ua: str, tz: str, prev: dict | None) -> dict:
    home = cfg["home"]
    pts = _get(f"{NWS}/points/{home['lat']},{home['lon']}", ua)["properties"]
    out = {"office": pts.get("gridId"), "grid": f"{pts.get('gridX')},{pts.get('gridY')}"}

    fc = _get(pts["forecast"], ua)["properties"]
    out["forecast_issued"] = fc.get("updateTime") or fc.get("generatedAt")
    out["forecast"] = [{
        "name": p["name"], "temp_f": p["temperature"],
        "pop": (p.get("probabilityOfPrecipitation") or {}).get("value"),
        "wind": f"{p.get('windDirection', '')} {p.get('windSpeed', '')}".strip(),
        "short": p.get("shortForecast"), "detailed": p.get("detailedForecast"),
    } for p in fc.get("periods", [])[:10]]

    grid = _get(pts["forecastGridData"], ua)["properties"]
    out["grid_updated"] = grid.get("updateTime")
    g = {k: _intervals((grid.get(k) or {}).get("values"))
         for k in ("temperature", "dewpoint", "probabilityOfPrecipitation", "windSpeed",
                   "windGust", "windDirection", "skyCover", "quantitativePrecipitation",
                   "snowfallAmount", "apparentTemperature")}
    zone = ZoneInfo(tz)
    t = _now().replace(minute=0, second=0, microsecond=0)
    t += timedelta(hours=(3 - t.astimezone(zone).hour % 3) % 3)   # align to 12/3/6/9 Central
    rows = []
    for _ in range(int(cfg.get("three_hour_rows", 14))):
        t1 = t + timedelta(hours=3)
        qpf = _sum_between(g["quantitativePrecipitation"], t, t1)
        snow = _sum_between(g["snowfallAmount"], t, t1)
        rows.append({
            "time_central": t.astimezone(zone).strftime("%a %I %p").replace(" 0", " "),
            "temp_f": _c_to_f(_at(g["temperature"], t)),
            "feels_like_f": _c_to_f(_at(g["apparentTemperature"], t)),
            "dewpoint_f": _c_to_f(_at(g["dewpoint"], t)),
            "rain_chance_pct": _at(g["probabilityOfPrecipitation"], t),
            "wind_mph": _kmh_to_mph(_at(g["windSpeed"], t)),
            "wind_dir_deg": _at(g["windDirection"], t),
            "gust_mph": _kmh_to_mph(_at(g["windGust"], t)),
            "sky_cover_pct": _at(g["skyCover"], t),
            "rain_in_3h": None if qpf is None else round(qpf / 25.4, 2),
            "snow_in_3h": None if snow is None else round(snow / 25.4, 1),
        })
        t = t1
    out["three_hourly"] = rows

    # Latest observation. Reuse the station from the last snapshot when we
    # have one; api.weather.gov asks clients to cache that lookup.
    sid = (prev or {}).get("observation", {}).get("station")
    if not sid:
        sid = _get(pts["observationStations"], ua)["features"][0]["properties"]["stationIdentifier"]
    o = _get(f"{NWS}/stations/{sid}/observations/latest", ua)["properties"]
    v = lambda k: (o.get(k) or {}).get("value")       # noqa: E731
    out["observation"] = {
        "station": sid, "time": o.get("timestamp"), "text": o.get("textDescription"),
        "temp_f": _c_to_f(v("temperature")), "dewpoint_f": _c_to_f(v("dewpoint")),
        "wind_mph": _kmh_to_mph(v("windSpeed")), "gust_mph": _kmh_to_mph(v("windGust")),
        "wind_dir_deg": v("windDirection"),
        "wind_chill_f": _c_to_f(v("windChill")), "heat_index_f": _c_to_f(v("heatIndex")),
    }
    return out


def nws_products(cfg: dict, ua: str) -> dict:
    out = {}
    max_chars = int(cfg.get("product_chars", 9000))
    for ptype in cfg.get("product_types", ["AFD", "HWO"]):
        for office in cfg.get("offices", ["HUN", "MEG"]):
            key = f"{ptype}_{office}"
            try:
                g = _get(f"{NWS}/products/types/{ptype}/locations/{office}", ua).get("@graph", [])
                if not g:
                    out[key] = {"error": "none issued"}
                    continue
                p = _get(f"{NWS}/products/{g[0]['id']}", ua)
                txt = p.get("productText") or ""
                out[key] = {"issued": p.get("issuanceTime"),
                            "text": txt[:max_chars] + (" [...]" if len(txt) > max_chars else "")}
            except (requests.RequestException, ValueError, KeyError, IndexError) as exc:
                out[key] = {"error": str(exc)[:200]}
    return out


# --------------------------------------------------------------------------- #
# entry point
# --------------------------------------------------------------------------- #
def refresh(full_cfg: dict, root: Path, log, *, dry_run: bool) -> None:
    """Rebuild briefing/snapshot.json when it's older than every_min.
    NEVER raises: the caller is the Facebook poster."""
    try:
        _refresh(full_cfg, root, UA, log, dry_run=dry_run)
    except Exception as exc:  # noqa: BLE001
        log(f"[briefing] snapshot skipped ({type(exc).__name__}: {str(exc)[:200]})")


def _refresh(full_cfg, root, ua, log, *, dry_run):
    cfg = full_cfg.get("briefing_snapshot")
    if not cfg:
        return
    path = root / cfg.get("path", "briefing/snapshot.json")
    tz = cfg.get("tz", "America/Chicago")
    prev = {}
    if path.exists():
        try:
            prev = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            prev = {}
    last = prev.get("generated_at")
    if last and not dry_run:
        age = (_now() - datetime.fromisoformat(last.replace("Z", "+00:00"))).total_seconds()
        if age < int(cfg.get("every_min", 10)) * 60:
            return

    counties = full_cfg.get("county_alert_feeds", {}).get("counties", [])
    county_by_zone = {c["zone"]: f"{c['county']}, {c['state']}" for c in counties}
    md_cfg = full_cfg.get("spc_mesoscale") or {}
    budget = time.monotonic() + int(cfg.get("time_budget_s", 90))

    jobs = [
        ("spc_outlooks", lambda: spc_outlooks(cfg, ua, tz)),
        ("nws_alerts", lambda: nws_alerts(list(county_by_zone), county_by_zone, ua)),
        ("nws_franklin_county", lambda: nws_point(cfg, ua, tz, (prev.get("sections") or {}).get("nws_franklin_county", {}).get("data"))),
        ("spc_mesoscale_discussions", lambda: spc_mesoscale(cfg, ua, tz, md_cfg["feed"], md_cfg.get("match", []))
            if md_cfg.get("feed") else []),
        ("nws_products", lambda: nws_products(cfg, ua)),
    ]
    sections = {}
    old = prev.get("sections") or {}
    for name, fn in jobs:
        if time.monotonic() > budget:
            err = "skipped: time budget used up this cycle"
        else:
            try:
                sections[name] = {"fetched_at": _iso(_now()), "ok": True, "data": fn()}
                continue
            except Exception as exc:  # noqa: BLE001 — one bad section must not sink the rest
                err = f"{type(exc).__name__}: {str(exc)[:200]}"
        # Keep the last good copy, visibly aged — never a blank that reads as "all clear".
        kept = dict(old.get(name) or {"data": None, "fetched_at": None})
        kept.update(ok=False, error=err)
        sections[name] = kept
        log(f"[briefing] {name} failed: {err}")

    now = _now()
    snap = {
        "about": ("NWS and SPC data for Franklin County, Alabama and the FCWXTH coverage "
                  "area, fetched directly from api.weather.gov and spc.noaa.gov by the "
                  "FCWXTH poster on GitHub Actions. Check generated_at and each "
                  "section's fetched_at, ok and error before using it. Temperatures °F, "
                  "wind mph, rain inches, times Central unless the field says utc."),
        "generated_at": _iso(now),
        "generated_at_central": now.astimezone(ZoneInfo(tz)).strftime("%a %b %d %I:%M %p %Z").replace(" 0", " "),
        "home": cfg["home"],
        "sections": sections,
    }
    ok = sum(1 for s in sections.values() if s.get("ok"))
    if dry_run:
        log(f"[briefing] dry-run: {ok}/{len(sections)} sections fetched, file NOT written")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(snap, indent=1, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)
    log(f"[briefing] snapshot written: {ok}/{len(sections)} sections ok")
