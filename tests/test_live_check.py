"""Offline tests for live_check.py (no network)."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import live_check as lc

PAGE = '<link rel="canonical" href="https://www.youtube.com/channel/UCabc">'


class ReadPage(unittest.TestCase):
    def test_live(self):
        self.assertIs(lc.read_page(PAGE + '"THUMBNAIL_OVERLAY_BADGE_STYLE_LIVE"'), True)

    def test_scheduled_is_not_live(self):
        self.assertIs(lc.read_page(PAGE + '"THUMBNAIL_OVERLAY_BADGE_STYLE_UPCOMING"'), False)

    def test_past_streams_only(self):
        self.assertIs(lc.read_page(PAGE), False)

    def test_blocked_page_is_unknown(self):
        self.assertIsNone(lc.read_page("Sign in to confirm THUMBNAIL_OVERLAY_BADGE_STYLE_LIVE"))


class Main(unittest.TestCase):
    def run_main(self, **kw):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "live.json"
            out.write_text("old")
            with mock.patch.object(lc, "OUT", out), mock.patch.object(lc, "check", **kw):
                self.assertEqual(lc.main(), 0)
            return out.read_text()

    def test_writes_answer(self):
        j = json.loads(self.run_main(return_value=True))
        self.assertIs(j["live"], True)
        self.assertGreater(j["checked"], 1_700_000_000)

    def test_unknown_or_error_changes_nothing(self):
        self.assertEqual(self.run_main(return_value=None), "old")
        self.assertEqual(self.run_main(side_effect=OSError("down")), "old")


if __name__ == "__main__":
    unittest.main()
