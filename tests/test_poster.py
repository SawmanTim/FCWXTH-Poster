"""Offline tests: a fake Facebook and fake NWS, so nothing can reach a real page.
Run:  python -m unittest discover -s tests"""
import copy
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import post  # noqa: E402
import requests  # noqa: E402

CFG = post.load_config()
COUNTY = CFG["county_alert_feeds"]
iso = lambda dt: dt.isoformat(timespec="seconds")  # noqa: E731


class Resp:
    def __init__(self, code=200, data=None, text="", ctype="application/json"):
        self.status_code, self._d, self.content = code, data, b"img"
        self.text = text or json.dumps(data)
        self.headers = {"content-type": ctype}

    def json(self):
        if self._d is None:
            raise ValueError("no json")
        return self._d

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))


class World:
    """Fake internet. `fb` decides how Facebook answers each send."""
    def __init__(self):
        self.now = time.time()
        self.page, self.sends = [], 0
        self.fb = lambda n: "ok"
        self.readable = True
        self.features, self.nws_down = [], False
        self.pages = {}                    # url -> Resp

    def post(self, url, data=None, files=None, timeout=None, **k):
        assert "graph.facebook.com/v26.0/" in url, url
        self.sends += 1
        how = self.fb(self.sends)
        msg = data.get("caption") or data.get("message")
        if how in ("ok", "slow", "500up"):
            self.page.append({"to": url.split("/")[4], "message": msg, "photo": bool(files),
                              "created_time": datetime.fromtimestamp(self.now, timezone.utc)
                              .strftime("%Y-%m-%dT%H:%M:%S+0000")})
        if how == "ok":
            return Resp(200, {"id": "1"})
        if how in ("slow", "lost"):
            raise requests.ReadTimeout("read timed out")
        if how == "offline":
            raise requests.ConnectionError("NewConnectionError: refused")
        if how == "500up":
            return Resp(500, {"error": {"code": 1}})
        return Resp(400 if how != 500 else 500, {"error": {"code": how if how != 500 else 2}})

    def get(self, url, params=None, **k):
        if "published_posts" in url:
            if not self.readable:
                return Resp(400, {"error": {"code": 10}})
            pid = url.split("/")[4]
            return Resp(200, {"data": [p for p in self.page if p["to"] == pid][::-1]})
        if url == post.ALERTS_API:
            if self.nws_down:
                raise requests.ConnectionError("down")
            return Resp(200, {"features": copy.deepcopy(self.features)})
        if url in self.pages:
            return self.pages[url]
        if "mesonet" in url:
            return Resp(200, {}, ctype="image/png")
        raise AssertionError("unexpected fetch " + url)


def alert(event="Tornado Warning", zones=("ALC059",), same=("001059",), id="a1", **p):
    now = datetime.now(timezone.utc)
    props = {"event": event, "status": "Actual", "headline": event + " issued",
             "description": "text " + id, "instruction": "", "areaDesc": "Franklin",
             "sent": iso(now), "onset": iso(now), "ends": iso(now + timedelta(hours=1)),
             "affectedZones": ["https://api.weather.gov/zones/x/" + z for z in zones],
             "geocode": {"SAME": list(same)}, "parameters": {}}
    props.update(p)
    return {"id": id, "properties": props}


class Base(unittest.TestCase):
    def setUp(self):
        self.w, self.state, self.raised, self.resolved = World(), {}, [], []
        post.SOURCES.seen.clear()
        self.log = []
        for tgt, val in (
                ("requests.post", self.w.post), ("requests.get", self.w.get),
                ("time.sleep", lambda s: None), ("time.time", lambda: self.w.now),
                ("_raise_alert", lambda t, b, l: self.raised.append(l) or True),
                ("_resolve_alert", lambda l, c: self.resolved.append(l)),
                ("log", self.log.append)):
            p = mock.patch.object(*((getattr(post, tgt.split(".")[0]), tgt.split(".")[1])
                                    if "." in tgt else (post, tgt)), val)
            p.start(); self.addCleanup(p.stop)
        p = mock.patch.dict(os.environ, {"FB_TOKEN_FCWXTH": "tok-one-x", "FB_TOKEN_PVFD": "tok-two-x"})
        p.start(); self.addCleanup(p.stop)

    def cycle(self, minutes=1, community=False):
        self.w.now += minutes * 60
        self.fbk = post.Facebook(CFG["pages"], state=self.state)
        ev = CFG["community_service_alerts"]["events"]
        post.process_county_alerts(COUNTY, self.fbk, self.state, seed=False, skip_events=ev)
        if community:
            post.process_community_alerts(CFG, self.fbk, self.state, seed=False)
        self.fbk.flush_outbox()
        json.dumps(self.state)              # must always be saveable
        return self.fbk

    @property
    def msgs(self):
        return [p["message"] for p in self.w.page]


class ZoneAlerts(Base):
    def test_wind_fog_winter_statement_post(self):
        for i, ev in enumerate(("Wind Advisory", "Dense Fog Advisory",
                                "Winter Storm Warning", "Special Weather Statement")):
            self.w.features = [alert(ev, ["ALZ011"], id=f"z{i}")]
            self.cycle(); self.cycle()
            self.assertEqual(len(self.w.page), i + 1, ev)
            self.assertIn("Franklin, Alabama", self.msgs[-1])

    def test_paden_page_gets_tishomingo_zone_alert(self):
        self.w.features = [alert("Wind Advisory", ["MSZ009"], ["028141"])]
        self.cycle()
        self.assertEqual({p["to"] for p in self.w.page}, set(CFG["pages"].values()))

    def test_every_county_has_a_matching_code(self):
        for c in COUNTY["counties"]:
            code = "0" + {"AL": "01", "MS": "28", "TN": "47"}[c["zone"][:2]] + c["zone"][3:]
            hit = post.alert_counties(alert(zones=(), same=(code,))["properties"], COUNTY["counties"])
            self.assertEqual([h["zone"] for h in hit], [c["zone"]])
        partial = post.alert_counties(alert(zones=(), same=("901059",))["properties"], COUNTY["counties"])
        self.assertEqual(len(partial), 1)

    def test_other_counties_ignored(self):
        self.w.features = [alert("Wind Advisory", ["ALZ050"], ["001101"])]
        self.cycle(); self.assertEqual(self.w.page, [])


class Outage(Base):
    def test_warning_posts_after_outage_exactly_once(self):
        for how in ("offline", 500, 190, 4, 368):
            with self.subTest(how=how):
                self.w.page.clear(); self.state.clear()
                self.w.features = [alert(zones=["MSC141"], same=["028141"])]
                self.w.fb = lambda n: how
                for _ in range(5):
                    self.assertGreater(self.cycle().failures, 0)
                self.assertEqual(self.w.page, [])
                self.w.fb = lambda n: "ok"
                for _ in range(4):
                    self.cycle()
                self.assertEqual(sorted(p["to"] for p in self.w.page),
                                 sorted(CFG["pages"].values()))
                self.assertEqual(self.state["fb_outbox"], [])

    def test_missing_token_kept(self):
        with mock.patch.dict(os.environ, {"FB_TOKEN_FCWXTH": ""}):
            self.w.features = [alert()]; self.cycle()
        self.assertEqual(self.w.page, [])
        self.cycle(); self.assertEqual(len(self.w.page), 1)

    def test_cancelled_warning_never_posts_late(self):
        self.w.features = [alert()]; self.w.fb = lambda n: "offline"; self.cycle()
        self.w.features = []; self.w.fb = lambda n: "ok"; self.cycle()
        self.assertEqual(self.w.page, [])

    def test_expired_warning_never_posts_late(self):
        self.w.features = [alert()]; self.w.fb = lambda n: "offline"; self.cycle()
        self.w.fb = lambda n: "ok"; self.cycle(minutes=90)
        self.assertEqual(self.w.page, []); self.assertEqual(self.state["fb_outbox"], [])

    def test_refused_post_gives_up(self):
        self.w.features = [alert()]; self.w.fb = lambda n: 100
        for _ in range(6): self.cycle()
        self.assertEqual(self.state["fb_outbox"], [])

    def test_bad_photo_falls_back_to_text(self):
        self.w.features = [alert(parameters={"VTEC": ["/O.NEW.KHUN.TO.W.0001.261230T1500Z-261230T1600Z/"]})]
        self.w.fb = lambda n: 100 if n == 1 else "ok"; self.cycle()
        self.assertEqual([p["photo"] for p in self.w.page], [False])

    def test_outbox_survives_a_save_and_stays_bounded(self):
        fb = post.Facebook(CFG["pages"], state=self.state); fb.down.add("FCWXTH")
        fb.post("FCWXTH", "warning", urgent=True)
        for i in range(200): fb.post("FCWXTH", f"routine {i}")
        box = self.state["fb_outbox"]
        self.assertEqual(len(box), 150); self.assertTrue(box[0]["urgent"])
        fb = post.Facebook(CFG["pages"], state=self.state); self.w.now += 200; fb.flush_outbox()
        self.assertEqual(len(self.w.page), 11); self.assertEqual(self.msgs[0], "warning")


class Duplicates(Base):
    def test_slow_facebook_one_copy(self):
        for how in ("slow", "500up"):
            with self.subTest(how=how):
                self.w.page.clear(); self.state.clear()
                self.w.features = [alert()]; self.w.fb = lambda n: how
                for _ in range(4): self.cycle()
                self.assertEqual(len(self.w.page), 1)

    def test_slow_and_unreadable_then_readable(self):
        self.w.features = [alert()]; self.w.fb = lambda n: "slow"; self.w.readable = False
        fb = post.Facebook(CFG["pages"], state=self.state); fb.post("FCWXTH", "routine")
        self.assertEqual(len(self.w.page), 1)
        for _ in range(4):
            self.w.now += 1000
            post.Facebook(CFG["pages"], state=self.state).flush_outbox()
        self.assertEqual(len(self.w.page), 1)       # a routine post waits
        self.w.readable = True; self.w.now += 1000
        post.Facebook(CFG["pages"], state=self.state).flush_outbox()
        self.assertEqual(len(self.w.page), 1); self.assertEqual(self.state["fb_outbox"], [])

    def test_lost_in_timeout_is_resent(self):
        self.w.features = [alert()]; self.w.fb = lambda n: "lost" if n == 1 else "ok"
        self.cycle(); self.assertEqual(len(self.w.page), 1)

    def test_card_not_doubled(self):
        self.w.fb = lambda n: "slow"; self.w.readable = False
        fb = post.Facebook(CFG["pages"], state=self.state)
        self.assertTrue(fb.post_bytes("FCWXTH", "card 6:00", b"x"))
        self.assertGreater(fb.failures, 0)

    def test_malformed_alert_does_not_repeat_the_good_one(self):
        bad = [{"id": "b1", "properties": {"affectedZones": 7}}, {"id": "b2", "properties": None},
               alert(id="b3", parameters={"VTEC": 5}, description=["x"])]
        self.w.features = [alert()] + bad + [alert(id="a2")]
        for _ in range(3): self.cycle()
        self.assertEqual(sum("text a1" in m for m in self.msgs), 1)
        self.assertEqual(sum("text a2" in m for m in self.msgs), 1)
        self.assertEqual(len(self.w.page), 3)       # b3 went out in short form

    def test_civil_emergency_once_per_page(self):
        self.w.features = [alert("Civil Emergency Message")]
        self.cycle(community=True); self.cycle(community=True)
        self.assertEqual(sorted(p["to"] for p in self.w.page), sorted(CFG["pages"].values()))


class TestAlerts(Base):
    def test_never_posted(self):
        self.w.features = [alert(id="t1", status="Test"), alert(id="t2", status="Exercise"),
                           alert("Test Message", id="t3"), alert("Civil Emergency Message", id="t4", status="Test"),
                           alert(id="t5", parameters={"VTEC": ["/T.NEW.KHUN.TO.W.0001.261230T1500Z-261230T1600Z/"]})]
        self.cycle(community=True); self.assertEqual(self.w.page, [])


class NwsDown(Base):
    def test_alarm_after_ten_minutes_once_and_clears(self):
        self.w.nws_down = True
        for _ in range(9): self.cycle(community=True)
        self.assertEqual(self.raised, [])
        for _ in range(10): self.cycle(community=True)
        self.assertEqual(sorted(self.raised), ["nws-alerts-unreachable", "nws-emergencies-unreachable"])
        self.w.nws_down = False; self.cycle(community=True)
        self.assertEqual(sorted(self.resolved), sorted(self.raised))
        self.assertEqual(self.state["alert_source_watch"], {})

    def test_error_page_counts_as_down(self):
        with mock.patch.object(post.requests, "get", lambda *a, **k: Resp(200, {"title": "oops"})):
            self.cycle()
        self.assertIn("county_alerts", self.state["alert_source_watch"])

    def test_short_blip_silent(self):
        self.w.nws_down = True; self.cycle(); self.w.nws_down = False; self.cycle()
        self.assertEqual((self.raised, self.resolved), ([], []))


class Maps(unittest.TestCase):
    def years(self, vtec, sent, onset):
        u = post.iem_map_url({"parameters": {"VTEC": [vtec]}, "sent": sent, "onset": onset})
        return [int(x.split("year:")[1][:4]) for x in u]

    def test_years(self):
        up = "/O.CON.KMEG.TO.A.0741.000000T0000Z-261224T0000Z/"
        self.assertEqual(self.years(up, "2026-12-23T16:16:00-06:00", "2026-12-23T16:16:00-06:00"), [2026])
        new = "/O.NEW.KHUN.WS.W.0009.270101T0600Z-270102T0000Z/"
        self.assertEqual(self.years(new, "2026-12-31T09:00:00-06:00", "2027-01-01T00:00:00-06:00"), [2026])
        con = "/O.CON.KHUN.WS.W.0009.000000T0000Z-270102T0000Z/"
        self.assertEqual(self.years(con, "2027-01-01T09:00:00-06:00", "2027-01-01T09:00:00-06:00"), [2027, 2026])


class Rain(Base):
    def station(self, rate, minutes):
        self.w.now += minutes * 60
        obs = {"tempF": 50.0, "heatIndexF": 50.0, "windChillF": 50.0, "precip_rate": rate, "humidity": 90}
        cfg = copy.deepcopy(CFG); cfg["station"]["hourly_card"] = False
        with mock.patch.object(post, "fetch_wu_station", lambda *a, **k: obs):
            post.process_station(cfg, post.Facebook(CFG["pages"], state=self.state), self.state, seed=False)

    def test_station_showers_are_one_event(self):
        self.station(0, 1)
        for rate, m in ((.1, 1), (0, 30), (.1, 60), (None, 5), (0, 5), (.1, 300)): self.station(rate, m)
        self.assertEqual(len(self.w.page), 1)
        self.station(0, 5); self.station(.1, 361); self.assertEqual(len(self.w.page), 2)

    def test_going_live_mid_rain_is_silent(self):
        self.state["station"] = {"heat": 0, "cold": 0, "raining": True}
        self.station(.1, 1); self.assertEqual(self.w.page, [])

    def paden(self, cond, temp, minutes, age=5):
        self.w.now += minutes * 60
        t = datetime.fromtimestamp(self.w.now - age * 60, timezone.utc)
        o = {"tempF": temp, "cond": cond, "time": iso(t), "station": "KCRX"}
        cfg = {"weather_locations": {"Paden": CFG["weather_locations"]["Paden"]},
               "weather_condition_rules": CFG["weather_condition_rules"],
               "weather_condition_posts": [p for p in CFG["weather_condition_posts"]
                                           if p["loc"] == "Paden" and p["trigger"] != "sunset"]}
        with mock.patch.object(post, "fetch_current_obs", lambda *a, **k: dict(o)):
            post.process_weather_conditions(cfg, post.Facebook(CFG["pages"], state=self.state), self.state, seed=False)

    def test_paden_rain(self):
        self.paden("Cloudy", 50, 1); self.paden("Light Rain", 50, 5)
        self.paden("Cloudy", 50, 3, age=60); self.paden("Light Rain", 50, 3); self.paden("Cloudy", 50, 60)
        self.paden("Rain", 50, 120); self.assertEqual(len(self.w.page), 1)
        self.paden("Cloudy", 50, 60); self.paden("Rain", 50, 400); self.assertEqual(len(self.w.page), 2)

    def test_paden_stale_reading_ignored(self):
        self.paden("Cloudy", 50, 1); self.paden("Rain", 50, 60, age=121); self.assertEqual(self.w.page, [])

    def test_paden_freezing_hover(self):
        for t in (35, 31, 33, 31, 34, 31): self.paden("Clear", t, 60)
        self.assertEqual(len(self.w.page), 1)
        for t in (35, 31): self.paden("Clear", t, 60)
        self.assertEqual(len(self.w.page), 2)
        self.paden("Clear", 19, 60); self.assertIn("EXTREME COLD", self.msgs[-1])

    def test_old_memory_carries_over(self):
        self.state["wx"] = {"Paden": {"cond": "light rain", "temp": 27, "station_id": "KCRX"}}
        self.paden("Light Rain", 27, 1); self.assertEqual(self.w.page, [])


class Spc(Base):
    def run_md(self, uid, shape=None, code=200):
        entry = post.feedparser.FeedParserDict(id=uid, title="MD", link=uid, summary="")
        num = uid.split("/md")[-1][:4]
        self.w.pages = {f"https://www.spc.noaa.gov/products/md/md{num}.html":
                        Resp(code, text=f"<pre>Areas affected...Alabama\nLAT...LON {shape}\n</pre>"),
                        f"https://www.spc.noaa.gov/products/md/mcd{num}.png": Resp(ctype="image/png")}
        with mock.patch.object(post, "fetch_feed", lambda u: post.feedparser.FeedParserDict(entries=[entry])):
            post.process_spc_md(CFG, post.Facebook(CFG["pages"], state=self.state), self.state, seed=False)

    HERE, GULF = "34008900 35008900 35008600 34008600", "30008900 31008900 31008600 30008600"
    U = "https://www.spc.noaa.gov/products/md/md%s.html/%s"

    def test_area_and_midnight(self):
        self.state["spc_md"] = []
        self.run_md(self.U % ("2590", "20261223"), self.GULF); self.assertEqual(self.w.page, [])
        self.run_md(self.U % ("2591", "20261231"), self.HERE)
        self.run_md(self.U % ("2591", "20270101"), self.HERE); self.assertEqual(len(self.w.page), 1)
        self.run_md(self.U % ("2591", "20271231"), self.HERE); self.assertEqual(len(self.w.page), 2)

    def test_page_not_ready_is_retried(self):
        self.state["spc_md"] = []
        self.run_md(self.U % ("2592", "20261223"), self.HERE, code=503); self.assertEqual(self.w.page, [])
        self.run_md(self.U % ("2592", "20261223"), self.HERE); self.assertEqual(len(self.w.page), 1)

    def test_big_area_around_us_counts(self):
        self.assertTrue(post._areas_overlap([(-95, 30), (-95, 40), (-80, 40), (-80, 30)],
                                            [tuple(p) for p in CFG["spc_mesoscale"]["area"]]))


class Quake(Base):
    def test_renamed_quake_once(self):
        self.state["usgs_quakes"] = ["us1"]
        f = {"id": "ci9", "properties": {"ids": ",us1,ci9,", "mag": 6}, "geometry": {"coordinates": [1, 2, 3]}}
        self.w.pages = {CFG["usgs_quakes"]["feed"]: Resp(200, {"features": [f]})}
        post.process_usgs_quakes(CFG, post.Facebook(CFG["pages"], state=self.state), self.state, seed=False)
        self.assertEqual(self.w.page, [])


class Secrets(Base):
    def test_token_never_logged_or_saved(self):
        self.w.features = [alert()]
        for how in ("slow", "offline", 190, 500, 100):
            self.w.fb = lambda n: how; self.cycle()
        self.assertNotIn("tok-", json.dumps(self.state) + "\n".join(map(str, self.log)))

    def test_state_file_round_trip(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(post, "STATE_PATH", Path(d) / "state.json"):
            fb = post.Facebook(CFG["pages"], state=self.state, checkpoint=lambda: post.save_state(self.state))
            self.w.fb = lambda n: "offline"; fb.post("FCWXTH", "é 🌧️", ["u1"] and None)
            self.assertEqual(post.load_state(), self.state)


class NwsStation(Base):
    """Franklin: the nearest station (K1M4) dropped out of the NWS feed."""
    def serve(self, readings):
        where = {"K1M4": (-87.60, 34.28), "KMSL": (-87.60, 34.74), "KFAR": (-86.0, 34.7)}
        self.w.pages = {
            "https://api.weather.gov/points/34.51,-87.73":
                Resp(200, {"properties": {"observationStations": "https://st"}}),
            "https://st": Resp(200, {"features": [
                {"geometry": {"coordinates": where[s]}, "properties": {"stationIdentifier": s}} for s in where]})}
        for s in where:
            r = readings.get(s)
            t = r and iso(datetime.fromtimestamp(self.w.now - r[1] * 60, timezone.utc))
            self.w.pages[f"https://api.weather.gov/stations/{s}/observations/latest"] = \
                Resp(200, {"properties": {"temperature": {"value": 0}, "textDescription": r[0], "timestamp": t}}) \
                if r else Resp(404, {"title": "Not Found"})

    def go(self, readings, minutes=5):
        self.w.now += minutes * 60
        self.serve(readings)
        cfg = {"weather_locations": {"Franklin": CFG["weather_locations"]["Franklin"]},
               "weather_condition_rules": CFG["weather_condition_rules"],
               "weather_condition_posts": [p for p in CFG["weather_condition_posts"]
                                           if p["loc"] == "Franklin" and "Snow" in p["trigger"]]}
        post.process_weather_conditions(cfg, post.Facebook(CFG["pages"], state=self.state), self.state, seed=False)
        return self.state["wx"]["Franklin"].get("station_id")

    def test_dead_nearest_station_uses_the_next(self):
        self.assertEqual(self.go({"KMSL": ("Cloudy", 5)}), "KMSL")
        self.go({"KMSL": ("Light Snow", 5)}); self.go({"KMSL": ("Snow", 5)})
        self.assertEqual(len(self.w.page), 1); self.assertIn("Light Snow was observed", self.msgs[0])

    def test_nearest_is_used_again_when_it_returns(self):
        self.go({"KMSL": ("Cloudy", 5)})
        self.assertEqual(self.go({"K1M4": ("Cloudy", 5), "KMSL": ("Cloudy", 5)}), "KMSL")
        self.assertEqual(self.go({"K1M4": ("Cloudy", 5), "KMSL": ("Cloudy", 5)}, 721), "K1M4")

    def test_frozen_or_blank_station_is_skipped(self):
        self.assertEqual(self.go({"K1M4": ("Snow", 500), "KMSL": ("Cloudy", 5)}), "KMSL")
        self.state.clear()
        self.assertEqual(self.go({"K1M4": ("", 5), "KMSL": ("Cloudy", 5)}), "KMSL")
        self.go({"KMSL": ("Cloudy", 300)}, 300)                  # KMSL freezes later
        self.assertEqual(self.go({"K1M4": ("Cloudy", 5)}), "K1M4"); self.assertEqual(self.w.page, [])

    def test_far_station_never_used(self):
        self.assertIsNone(self.go({"KFAR": ("Snow", 5)})); self.assertEqual(self.w.page, [])


class Nasa(Base):
    def entry(self, days_ago=0, **k):
        t = datetime.now(timezone.utc) - timedelta(days=days_ago)
        e = {"title": f"Pic {days_ago}", "link": "https://nasa/x", "published_parsed": t.timetuple(),
             "apod_explanation": "<strong>Explanation:</strong> A <a href='x'>star</a> , far.",
             "apod_credit": '<a href="mailto:someone@example.com">Jane Doe</a>', "content": [{"value": "<p>"}],
             "apod_hdurl": "https://assets.science.nasa.gov/content/dam/science/cds/a.jpg"}
        return post.feedparser.FeedParserDict({**e, **k})

    def go(self, entries, minutes=60):
        self.w.now += minutes * 60
        self.w.pages = {"https://assets.science.nasa.gov/dynamicimage/assets/science/cds/a.jpg?w=1536&h=1536&fit=clip":
                        Resp(ctype="image/jpeg")}
        got = None if entries is None else post.feedparser.FeedParserDict(entries=entries)
        with mock.patch.object(post, "fetch_feed", lambda u: got):
            post.process_nasa_apod(CFG, post.Facebook(CFG["pages"], state=self.state), self.state, seed=False)

    def test_todays_picture_once_with_credit(self):
        self.state["apod_date"] = "2026-11-30"
        for _ in range(3): self.go([self.entry(0), self.entry(1), self.entry(20)])
        self.assertEqual(len(self.w.page), 1); self.assertTrue(self.w.page[0]["photo"])
        self.assertIn("Pic 0\n\nA star, far.\n\nImage credit: Jane Doe\n\nProvided by", self.msgs[0])
        self.assertNotIn("@", self.msgs[0])

    def test_video_gets_a_link(self):
        self.go([self.entry(content=[{"value": "<video src=a>"}])])
        self.assertIn("Watch: https://nasa/x", self.msgs[0])

    def test_alarm_when_it_stops_and_clears(self):
        for _ in range(20): self.go(None)
        self.assertEqual(self.raised, [])
        for _ in range(8): self.go([self.entry(9)])
        self.assertEqual(self.raised, ["nasa-picture-down"]); self.assertEqual(self.w.page, [])
        self.go([self.entry()]); self.assertEqual(self.resolved, ["nasa-picture-down"])


class NewFeed(Base):
    def test_backlog_is_not_posted_then_new_item_is(self):
        item = next(f for f in CFG["rss_app_feeds"] if "Watch the Skies" in f["name"])
        def go(ids):
            es = [post.feedparser.FeedParserDict(id=i, title="T " + i, link="https://l/" + i, summary="short " + i,
                                                 content=[{"value": "LONG ARTICLE"}]) for i in ids]
            with mock.patch.object(post, "fetch_feed", lambda u: post.feedparser.FeedParserDict(entries=es)):
                post.process_simple_feed(item, post.Facebook(CFG["pages"], state=self.state), self.state,
                                         seed=False, attach_image=True)
        go(["b", "a"]); self.assertEqual(self.w.page, [])
        go(["c", "b", "a"]); go(["c", "b", "a"]); self.assertEqual(len(self.w.page), 1)
        self.assertIn("T c\n\nshort c\n\nRead more: https://l/c", self.msgs[0]); self.assertNotIn("LONG", self.msgs[0])


class SourceAlarms(Base):
    RSS = "https://rss.app/feeds/%d.xml"

    def setUp(self):
        super().setUp()
        # noon Central, so the no-night-buzz rule doesn't depend on when tests run
        self.w.now = datetime(2026, 12, 30, 18, tzinfo=timezone.utc).timestamp()

    def go(self, minutes=60, **sources):
        """sources: name=(ok, url, age of newest in days, quiet_days)"""
        self.w.now += minutes * 60
        post.SOURCES.seen.clear()
        for n, (ok, url, age, q) in sources.items():
            post.SOURCES.report(n, ok, url=url, quiet_days=q,
                                newest=None if age is None else self.w.now - age * 86400)
        post.check_sources(CFG, self.state); json.dumps(self.state)

    def test_unreachable_six_hours_then_clears(self):
        for _ in range(6): self.go(usgs=(False, "https://u/x", None, None))
        self.assertEqual(self.raised, [])
        for _ in range(5): self.go(usgs=(False, "https://u/x", None, None))
        self.assertEqual(self.raised, ["down-usgs"])
        self.go(usgs=(True, "https://u/x", 0, 1)); self.go(usgs=(True, "https://u/x", 0, 1))
        self.assertEqual(self.resolved, ["down-usgs"])

    def test_one_good_reading_restarts_the_clock(self):
        for _ in range(4):
            for _ in range(5): self.go(a=(False, "https://u/x", None, None))
            self.go(a=(True, "https://u/x", 0, 9))
        self.assertEqual(self.raised, [])

    def test_poster_outage_is_not_blamed_on_a_source(self):
        self.go(a=(False, "https://u/x", None, None))
        for _ in range(4): self.go(minutes=600 if _ == 0 else 1, a=(False, "https://u/x", None, None))
        self.assertEqual(self.raised, [])

    def test_whole_website_down_is_one_alarm(self):
        bad = {f"f{i}": (False, self.RSS % i, None, 7) for i in range(9)}
        for _ in range(12): self.go(other=(True, "https://u/x", 0, 1), **bad)
        self.assertEqual(self.raised, ["down-rss-app"])
        good = {n: (True, u, 0, 7) for n, (_, u, _, _) in bad.items()}
        self.go(**{**good, "f1": bad["f1"]})
        self.assertEqual((self.raised, self.resolved), (["down-rss-app", "down-f1"], ["down-rss-app"]))
        self.go(**good); self.assertEqual(self.resolved, ["down-rss-app", "down-f1"])
        self.assertEqual(self.state["source_health"], {"failing": {}, "alarms": {}})

    def test_quiet_once_then_clears_on_a_new_post(self):
        for d in (5, 6.9): self.go(p=(True, self.RSS % 1, d, 7))
        self.assertEqual(self.raised, [])
        for d in (7.1, 7.2, 9): self.go(p=(True, self.RSS % 1, d, 7))
        self.assertEqual(self.raised, ["quiet-p"])
        self.go(p=(False, self.RSS % 1, None, 7)); self.go(other=(True, "https://u/x", 0, 1))
        self.assertEqual(self.resolved, [])             # a failed read is not "back"
        self.go(p=(True, self.RSS % 1, 0, 7)); self.assertEqual(self.resolved, ["quiet-p"])

    def test_quiet_never_buzzes_at_night(self):
        self.go(minutes=12 * 60, p=(True, self.RSS % 1, 30, 7)); self.assertEqual(self.raised, [])
        self.go(minutes=9 * 60, p=(True, self.RSS % 1, 30, 7)); self.assertEqual(self.raised, ["quiet-p"])

    def test_failed_phone_alarm_is_tried_again(self):
        with mock.patch.object(post, "_raise_alert", lambda *a: False):
            self.go(p=(True, self.RSS % 1, 30, 7))
        self.go(p=(True, self.RSS % 1, 30, 7)); self.assertEqual(self.raised, ["quiet-p"])

    def test_weather_underground_refusing_our_key(self):
        cfg = {"station": dict(CFG["station"])}
        def run(code):
            self.w.pages["https://api.weather.com/v2/pws/observations/current"] = Resp(code, {}, text="x")
            with mock.patch.dict(os.environ, {"WU_API_KEY": "k"}):
                post.process_station(cfg, post.Facebook(CFG["pages"], state=self.state), self.state, seed=False)
            return next(v["ok"] for k, v in post.SOURCES.seen.items() if "Underground" in k)
        self.assertFalse(run(401)); self.assertFalse(run(503)); self.assertTrue(run(204))

    def test_drought_maps(self):
        def head(u, **k):
            r = Resp(self.code, ctype="image/png"); r.headers["last-modified"] = self.mod; return r
        self.mod, self.code = "Wed, 23 Dec 2026 19:56:12 GMT", 200
        with mock.patch.object(post.requests, "head", head):
            post.check_usdm_source(CFG, self.state)
            r = post.SOURCES.seen["U.S. Drought Monitor maps"]
            self.assertTrue(r["ok"]); self.assertEqual(r["newest"], datetime(2026, 12, 23, 19, 56, 12, tzinfo=timezone.utc).timestamp())
            self.code = 404; self.w.now += 3601; post.check_usdm_source(CFG, self.state)
            self.assertFalse(post.SOURCES.seen["U.S. Drought Monitor maps"]["ok"])

    def test_whole_poster_remembers_between_cycles(self):
        """Runs main() itself, with state.json on disk as the only memory."""
        import tempfile
        gone = mock.Mock(side_effect=post.requests.ConnectionError("down"))
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(post, "STATE_PATH", Path(d) / "state.json"), \
                mock.patch.object(post.requests, "get", gone), mock.patch.object(post.requests, "head", gone), \
                mock.patch.object(post, "process_station_health", lambda *a, **k: None), \
                mock.patch.object(sys, "argv", ["post.py"]), mock.patch.dict(os.environ, {"WU_API_KEY": "k"}):
            def run(n):
                for _ in range(n):
                    self.w.now += 1800; post.SOURCES.seen.clear(); post.main()
            run(11); self.assertEqual([x for x in self.raised if x.startswith("down-")], [])
            run(4)
            down = [x for x in self.raised if x.startswith("down-")]
            self.assertEqual(len(down), len(set(down)))
            for x in ("down-rss-app", "down-usgs-earthquakes", "down-u-s-drought-monitor-maps",
                      "down-weather-underground-your-station-s-data", "down-api-weather-gov"):
                self.assertIn(x, down)

    def test_every_page_has_a_quiet_limit(self):
        for f in CFG["rss_app_feeds"] + CFG["official_feeds"]: self.assertGreater(f["quiet_after_days"], 0, f["name"])
        labels = ["down-" + post._slug(f["name"]) for f in CFG["rss_app_feeds"]]
        self.assertEqual(len(set(labels)), len(labels)); self.assertLess(max(map(len, labels)), 50)


class Privacy(unittest.TestCase):
    def test_no_personal_email_in_the_code(self):
        root = Path(post.__file__).parent
        for f in [*root.glob("*.py"), *root.glob("*.yaml"), *root.glob("*.md")]:
            self.assertNotRegex(f.read_text(encoding="utf-8"), r"[\w.]+@(?:hotmail|gmail|outlook|yahoo)\.")


if __name__ == "__main__":
    unittest.main()
