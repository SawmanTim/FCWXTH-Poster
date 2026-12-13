#!/usr/bin/env python3
"""Phone alarm for posting failures — opens a GitHub issue that @mentions the
repo owner. GitHub Mobile pushes @mentions to the phone immediately, so this
acts like an instant text message the moment a cycle fails (no waiting for the
6-hour job window to end).

Never opens a duplicate: if an alert issue is already open, it COMMENTS on it
instead (another phone buzz), at most once per RENOTIFY_HOURS — so an open
issue can't silence a new alarm, and a long outage can't spam either.
`--resolve --label X --comment "..."` closes X's open issue(s) when the
problem clears; post.py does that for the station alarms.

Called from run.yml. Needs env GH_TOKEN (the workflow's github.token) and the
workflow permission `issues: write`. Pass --test for a harmless test alert;
pass --log <path> to quote the failing cycle's error lines in the issue body
so the alarm itself says WHAT failed (no log-digging needed).

For a DIFFERENT kind of alarm (e.g. the weather station going offline), pass
--title/--body plus a --label of its own, so it dedupes independently instead
of being swallowed by an already-open posting alert.
"""
import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timezone


def error_excerpt(path: str, limit: int = 2500) -> str:
    """Pull the interesting lines out of a cycle log: errors, tracebacks,
    warnings. Falls back to the tail if nothing matches. API keys are masked —
    urllib3 exception text can include the full request URL, query and all."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return ""
    keep = [ln for ln in lines
            if re.search(r"ERROR|FATAL|Traceback|UNEXPECTED|WARNING|Error\b|failed",
                         ln)]
    if not keep:
        keep = lines[-15:]
    text = "\n".join(keep[-40:])[-limit:]
    return re.sub(r"(apiKey|api_key|access_token)=[^&\s\"']+", r"\1=****",
                  text, flags=re.I)

REPO = os.environ["GITHUB_REPOSITORY"]
API = f"https://api.github.com/repos/{REPO}/issues"
HDRS = {"Authorization": "Bearer " + os.environ["GH_TOKEN"],
        "Accept": "application/vnd.github+json",
        "User-Agent": "fcwxth-poster-alert"}
def _arg(flag: str, default: str = "") -> str:
    return sys.argv[sys.argv.index(flag) + 1] if flag in sys.argv else default


TEST = "--test" in sys.argv
LOG_PATH = _arg("--log")
# --label lets a DIFFERENT kind of alarm dedupe on its own issue. The station
# going offline and Facebook posting failing are unrelated problems: sharing one
# label would mean an open posting alert silences the station alarm entirely.
LABEL = _arg("--label", "poster-alert")
CUSTOM_TITLE = _arg("--title")
CUSTOM_BODY = _arg("--body")
# --resolve closes this label's open issue(s) with --comment as the closing
# note. post.py calls it the moment the problem clears (station back online).
RESOLVE = "--resolve" in sys.argv
RESOLVE_COMMENT = _arg("--comment")
# An open issue must never silence an alarm for good (2026-11-30 incident: the
# station came back, nobody closed issue #7, and every later station alarm
# was swallowed for 12 days). So an alarm that fires while an old issue is
# still open COMMENTS on it (the @mention buzzes the phone) instead of
# skipping -- but at most once per this many hours, so a long outage that
# re-fires can't turn into a comment storm.
RENOTIFY_HOURS = 6

owner = REPO.split("/")[0]
run_url = (f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/"
           f"{REPO}/actions/runs/{os.environ.get('GITHUB_RUN_ID', '')}")


def _call(url: str, payload: dict | None = None, method: str | None = None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=HDRS, method=method)
    return json.load(urllib.request.urlopen(req, timeout=30))


open_issues = _call(f"{API}?state=open&labels={LABEL}")

if RESOLVE:
    for iss in open_issues:
        _call(f"{API}/{iss['number']}/comments",
              {"body": f"@{owner} — ✅ {RESOLVE_COMMENT}\n\n"
                       "Closed automatically; a new alarm opens if it happens "
                       f"again.\n\nRun: {run_url}"})
        _call(f"{API}/{iss['number']}",
              {"state": "closed", "state_reason": "completed"}, method="PATCH")
        print(f"alert issue #{iss['number']} resolved and closed")
    if not open_issues:
        print(f"no open {LABEL} issue — nothing to resolve")
    sys.exit(0)

if open_issues:
    iss = open_issues[0]
    updated = datetime.strptime(iss["updated_at"], "%Y-%m-%dT%H:%M:%SZ") \
        .replace(tzinfo=timezone.utc)
    age_h = (datetime.now(timezone.utc) - updated).total_seconds() / 3600
    if age_h < RENOTIFY_HOURS:
        print(f"alert issue #{iss['number']} already open and recent "
              f"({age_h:.1f}h) — not notifying again")
        sys.exit(0)
    what = CUSTOM_TITLE or ("TEST alarm" if TEST else "posting FAILURE")
    _call(f"{API}/{iss['number']}/comments",
          {"body": f"@{owner} — ⚠️ this alarm fired AGAIN ({what}) while this "
                   f"issue was still open (last activity {age_h:.0f}h ago). "
                   "If the earlier problem was fixed, this is a NEW one.\n\n"
                   f"Run: {run_url}"})
    print(f"alert issue #{iss['number']} still open — re-notified with a comment")
    sys.exit(0)

if CUSTOM_TITLE:
    title = CUSTOM_TITLE
    body = f"@{owner} — {CUSTOM_BODY}\n\nRun: {run_url}"
elif TEST:
    title = "TEST — FCWXTH Poster phone alert"
    body = (f"@{owner} — this is a TEST of the phone alarm. If your phone "
            "buzzed, it works! You can close this issue.\n\n"
            f"Run: {run_url}")
else:
    title = "🚨 FCWXTH Poster: posting FAILURE"
    body = (f"@{owner} — the FCWXTH Poster just FAILED to post to Facebook.\n\n"
            "Common causes: an expired Facebook Page token (they last ~2 "
            "months), an API/Facebook outage, or a crash — the log excerpt "
            "below usually says which. If posting recovers on its own, it "
            "was an outage.\n\n"
            f"Full run log: {run_url}\n\n"
            "Close this issue after fixing — a new one opens automatically if "
            "posting fails again.")
    excerpt = error_excerpt(LOG_PATH) if LOG_PATH else ""
    if excerpt:
        body += f"\n\n**What the failing cycle said:**\n\n```text\n{excerpt}\n```"

data = json.dumps({"title": title, "body": body, "labels": [LABEL]}).encode()
urllib.request.urlopen(urllib.request.Request(API, data=data, headers=HDRS),
                       timeout=30)
print("alert issue created — phone notification on its way")
