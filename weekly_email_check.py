#!/usr/bin/env python3
"""Weekly numbers email, the OFF-MAC watcher (weekly numbers email plan, open decision 4, task 5).

Runs from GitHub's scheduler several times on Monday morning (GitHub delays and drops scheduled runs, so one run is
not enough). Asks n8n's run list whether the "Weekly numbers email (Monday 7am)" job has a successful run since this
Monday 07:00 Sydney; a successful run means the send was confirmed or an earlier send was found (plan criterion 10).
If not, and it is past 07:45 Sydney, it buzzes Ben's phone ONCE: before buzzing it reads the ntfy topic's own feed
since 07:00 and stays silent if this watcher (or the Mac one) already buzzed about it (alarm budget).

Same secrets as check.py: N8N_URL, N8N_KEY, NTFY_TOPIC. DRY_RUN=1 decides and prints, never buzzes.
Standard library only. Exit 1 if a needed buzz could not be sent, so GitHub's failure email is the backstop.
  python3 weekly_email_check.py            the real check
  python3 weekly_email_check.py --selftest the decision rules against planted run lists
"""
import datetime as dt
import json
import os
import sys
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

SYD = ZoneInfo("Australia/Sydney")
JOB = os.environ.get("T24_JOB_NAME") or "Weekly numbers email (Monday 7am)"  # override for the task 6 test only
MARK = "weekly numbers email"


def window(now_utc):
    """(due, act_after) for the Monday this run belongs to, or None when it is not a Monday morning in Sydney."""
    local = now_utc.astimezone(SYD)
    if local.weekday() != 0 or local.hour >= 13:
        return None
    due = dt.datetime.combine(local.date(), dt.time(7, 0), SYD)
    return due.astimezone(dt.timezone.utc), (due + dt.timedelta(minutes=45)).astimezone(dt.timezone.utc)


def decide(job_found, runs, now_utc, already_buzzed):
    """runs: n8n execution records for the job. Returns (action, message); action is 'silent' or 'buzz'."""
    w = window(now_utc)
    if not w:
        return "silent", "not a Monday morning in Sydney"
    due, act_after = w
    if not job_found:
        msg = "the n8n job '" + JOB + "' was not found"
    else:
        def t(r):
            return dt.datetime.fromisoformat(str(r.get("startedAt", "")).replace("Z", "+00:00"))
        good = [r for r in runs if r.get("status") == "success" and r.get("startedAt") and t(r) >= due]
        if good:
            return "silent", "sent: a successful run started " + good[0]["startedAt"]
        bad = [r for r in runs if r.get("startedAt") and t(r) >= due]
        msg = ("this Monday's run did not succeed (" + bad[0].get("status", "?") + ")") if bad else "no run at all since 07:00 Sydney"
    if now_utc < act_after:
        return "silent", "not yet past 07:45 Sydney: " + msg
    if already_buzzed:
        return "silent", "already buzzed this morning: " + msg
    return "buzz", msg


def env(k):
    v = os.environ.get(k, "")
    if not v:
        sys.exit("missing setting " + k)
    return v


def n8n(path):
    req = urllib.request.Request(env("N8N_URL").rstrip("/") + "/api/v1" + path, headers={"X-N8N-API-KEY": env("N8N_KEY")})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def ntfy_url():
    return os.environ.get("NTFY_URL", "https://ntfy.sh").rstrip("/") + "/" + env("NTFY_TOPIC")


def already_buzzed(due):
    since = str(int(due.timestamp()))
    with urllib.request.urlopen(ntfy_url() + "/json?poll=1&since=" + since, timeout=30) as r:
        lines = [json.loads(x) for x in r.read().decode().splitlines() if x.strip()]
    return any(MARK in (m.get("message", "") + m.get("title", "")).lower() for m in lines)


def selftest():
    U = lambda s: dt.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    ok_run = [{"status": "success", "startedAt": "2026-12-06T20:00:03.000Z"}]
    cases = [  # (case, job found, runs, now UTC, already buzzed, want)  times by scripts/fault_claim_date_check.py
        ("Mon 7 Dec 08:00 AEDT, sent at 07:00", True, ok_run, "2026-12-06T21:00:00Z", False, "silent"),
        ("Mon 7 Dec 08:00 AEDT, no run", True, [], "2026-12-06T21:00:00Z", False, "buzz"),
        ("Mon 7 Dec 08:00 AEDT, the run errored", True, [{"status": "error", "startedAt": "2026-12-06T20:00:03.000Z"}], "2026-12-06T21:00:00Z", False, "buzz"),
        ("Mon 7 Dec 07:30 AEDT, too early to call it", True, [], "2026-12-06T20:30:00Z", False, "silent"),
        ("Mon 7 Dec 09:00 AEDT, no run, already buzzed", True, [], "2026-12-06T22:00:00Z", True, "silent"),
        ("Mon 7 Dec, only last week's success", True, [{"status": "success", "startedAt": "2026-11-29T20:00:03.000Z"}], "2026-12-06T21:00:00Z", False, "buzz"),
        ("Mon 7 Dec, job missing from n8n", False, [], "2026-12-06T21:00:00Z", False, "buzz"),
        ("Sun 6 Dec 08:00 AEDT, not Monday", True, [], "2026-12-05T21:00:00Z", False, "silent"),
        ("Mon 5 Apr 2027 08:00 AEST, after clocks go back, sent", True, [{"status": "success", "startedAt": "2027-04-04T21:00:03.000Z"}], "2027-04-04T22:00:00Z", False, "silent"),
        ("Mon 5 Apr 2027 08:00 AEST, no run", True, [], "2027-04-04T22:00:00Z", False, "buzz"),
    ]
    fails = 0
    for name, found, runs, now, b, want in cases:
        got, msg = decide(found, runs, U(now), b)
        fails += got != want
        print(("PASS " if got == want else "FAIL ") + name + ": " + got + ", " + msg)
    print("selftest: %d of %d pass" % (len(cases) - fails, len(cases)))
    return 0 if not fails else 1


def main():
    if "--selftest" in sys.argv:
        return selftest()
    now = dt.datetime.now(dt.timezone.utc)
    if os.environ.get("NOW_UTC") and os.environ.get("DRY_RUN") == "1":  # test hook, honoured only in a dry run
        now = dt.datetime.fromisoformat(os.environ["NOW_UTC"].replace("Z", "+00:00"))
    w = window(now)
    if not w:
        print("silent: not a Monday morning in Sydney")
        return 0
    wfs = n8n("/workflows?name=" + urllib.parse.quote(JOB)).get("data", [])
    runs = n8n("/executions?workflowId=" + wfs[0]["id"] + "&limit=20").get("data", []) if wfs else []
    action, msg = decide(bool(wfs), runs, now, already_buzzed(w[0]))
    print(action + ": " + msg)
    if action == "buzz" and os.environ.get("DRY_RUN") != "1":
        try:
            req = urllib.request.Request(ntfy_url(), data=("Weekly numbers email: " + msg + ". Tell Code.").encode(),
                                         method="POST", headers={"Title": "xeko weekly numbers email missing", "Priority": "high"})
            urllib.request.urlopen(req, timeout=30).read()
        except Exception as e:
            print("could not buzz:", e)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
