#!/usr/bin/env python3
"""Questionnaire outage alarm (BL-303 a). Runs from GitHub's scheduler, OUTSIDE n8n.

Every run, for each workflow in watch.json: is the n8n account answering, and is the workflow switched on?
  - answering and on            -> silent
  - not answering               -> retried within the run; still down -> buzz Ben's phone
  - answering, OFF, and the version is the recorded known-good one -> switch it back on, re-read, buzz
  - answering, OFF, any other version -> buzz "off, NOT switched on"; a failed change is left off on purpose
Never creates an n8n execution: API reads and the switch-on only. Standard library only.

An entry with "may_be_off": true (the follow-up sender, three-emails plan T4) is handled differently and is
NEVER switched on: it stays off until Ben's yes, so
  - off                                            -> silent ("left off on purpose")
  - on, outside Mon to Fri 07:30 to 18:00 Sydney    -> silent
  - on, in working hours, and no run has written its heartbeat (the heartbeat step's success output in a
    successful run) within "limit_minutes" working minutes -> buzz
  - n8n down or the key refused: already buzzed by an earlier entry this run, so not read and not buzzed again
"Intentionally off" is the workflow's own active flag: the one thing that decides whether it runs.

Settings come from the environment (GitHub secrets): N8N_URL, N8N_KEY, NTFY_TOPIC. Optional: NTFY_URL
(default https://ntfy.sh), DRY_RUN=1 (decide and print, never switch on or buzz), RETRIES, RETRY_WAIT.
Exit 1 if a buzz could not be sent, so GitHub's own failure email is the last line of defence.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))


def env(name, default=None):
    v = os.environ.get(name, default)
    if v is None:
        raise SystemExit("STOPPED: setting {} is missing".format(name))
    return v


def n8n(path, method="GET"):
    req = urllib.request.Request(env("N8N_URL").rstrip("/") + "/api/v1" + path, method=method,
                                 data=b"" if method == "POST" else None,
                                 headers={"X-N8N-API-KEY": env("N8N_KEY"), "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode() or "{}")


def read(wf_id, retries, wait):
    """The workflow record, or the last error text after every retry failed."""
    last = None
    for i in range(retries):
        try:
            return n8n("/workflows/" + wf_id), None
        except (urllib.error.URLError, TimeoutError, ValueError) as e:
            last = "HTTP {}".format(e.code) if isinstance(e, urllib.error.HTTPError) else str(e)[:120]
            if last in ("HTTP 401", "HTTP 403"):
                break
            if i < retries - 1:
                time.sleep(wait)
    return None, last


def decide(wf, rec, err):
    """What to do, as (action, message). action: none | buzz | switch_on."""
    if rec is None and err in ("HTTP 401", "HTTP 403"):
        return "buzz", "[xeko] PROBLEM: n8n refused the outage alarm's key ({}), so the {} is NOT being watched. Replace the key.".format(
            err, wf["name"])
    if rec is None:
        return "buzz", "[xeko] PROBLEM: n8n is not answering, so the {} may be down ({}). Checked from outside n8n.".format(
            wf["name"], err)
    if rec.get("active"):
        return "none", "{}: on".format(wf["name"])
    if rec.get("versionId") == wf["known_good"]:
        return "switch_on", None
    return "buzz", ("[xeko] PROBLEM: the {} is switched OFF and its version ({}) is not the recorded good one, "
                    "so the alarm did NOT switch it back on. Check it by hand.").format(wf["name"], str(rec.get("versionId"))[:8])


SYDNEY = ZoneInfo("Australia/Sydney")


def parse_utc(text):
    try:
        t = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
        return t if t.tzinfo else None
    except ValueError:
        return None


def heartbeat_landed(ex, node):
    """True if this execution's heartbeat step ran and sent its output down the success branch."""
    runs = (((ex.get("data") or {}).get("resultData") or {}).get("runData") or {}).get(node) or []
    if not runs or runs[-1].get("error"):
        return False
    main = (runs[-1].get("data") or {}).get("main") or []
    return bool(main and main[0])


def last_heartbeat(wf, now, retries, wait):
    """Start time of the newest successful run whose heartbeat landed, newest runs first, only runs inside
    the limit window. (time or None, error text or None)."""
    since = now - timedelta(minutes=wf["limit_minutes"] + 20)
    q = urllib.parse.urlencode({"workflowId": wf["id"], "status": "success", "limit": 10})
    try:
        runs = n8n("/executions?" + q).get("data") or []
        for r in runs:
            started = parse_utc(r.get("startedAt"))
            if not started or started < since:
                continue
            ex = n8n("/executions/{}?includeData=true".format(r.get("id")))
            if heartbeat_landed(ex, wf["heartbeat_node"]):
                return started, None
        return None, None
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        return None, "HTTP {}".format(e.code) if isinstance(e, urllib.error.HTTPError) else str(e)[:120]


def decide_may_be_off(wf, rec, now, retries, wait):
    """The follow-up sender's rules. Never returns switch_on."""
    if not rec.get("active"):
        return "none", "{}: off, left off on purpose".format(wf["name"])
    local = now.astimezone(SYDNEY)
    open_at = local.replace(hour=7, minute=30, second=0, microsecond=0)
    close_at = local.replace(hour=18, minute=0, second=0, microsecond=0)
    if local.weekday() >= 5 or local < open_at or local > close_at:
        return "none", "{}: on, outside working hours, not checked".format(wf["name"])
    beat, err = last_heartbeat(wf, now, retries, wait)
    if err:
        return "buzz", ("[xeko] PROBLEM: the {} is switched ON but its recent runs could not be read ({}), so the alarm "
                        "cannot tell whether it is working. Checked from outside n8n.").format(wf["name"], err)
    changed = parse_utc(rec.get("updatedAt")) or open_at
    ref = max(x for x in (beat, open_at.astimezone(timezone.utc), changed) if x is not None)
    gap = int((now - ref).total_seconds() // 60)
    if gap > wf["limit_minutes"]:
        return "buzz", ("[xeko] PROBLEM: the {} is switched ON but no run has written its heartbeat for {} working "
                        "minutes (limit {}). Checked from outside n8n; it was NOT switched off or on.").format(
                            wf["name"], gap, wf["limit_minutes"])
    return "none", "{}: on, heartbeat {} min ago".format(wf["name"], gap)


def buzz(text):
    url = os.environ.get("NTFY_URL", "https://ntfy.sh").rstrip("/") + "/" + env("NTFY_TOPIC")
    urllib.request.urlopen(urllib.request.Request(url, data=text.encode(), method="POST"), timeout=30).read()


def main():
    dry = os.environ.get("DRY_RUN") == "1"
    retries = int(os.environ.get("RETRIES", "4"))
    wait = float(os.environ.get("RETRY_WAIT", "20"))
    watch = json.load(open(os.path.join(HERE, "watch.json")))
    now = parse_utc(os.environ["NOW_UTC"]) if os.environ.get("NOW_UTC") else datetime.now(timezone.utc)  # NOW_UTC: tests only
    failed_buzz = False
    n8n_down = False
    for wf in watch:
        if wf.get("may_be_off") and n8n_down:
            print(json.dumps({"workflow": wf["name"], "action": "none",
                              "message": "not read: n8n already reported down this run"}), flush=True)
            continue
        rec, err = read(wf["id"], retries, wait)
        n8n_down = n8n_down or rec is None
        if wf.get("may_be_off") and rec is not None:
            action, msg = decide_may_be_off(wf, rec, now, retries, wait)
        else:
            action, msg = decide(wf, rec, err)
        if wf.get("may_be_off") and action == "switch_on":
            raise SystemExit("STOPPED: a may_be_off workflow must never be switched on")
        if action == "switch_on":
            if dry:
                msg = "DRY RUN: would switch the {} back on".format(wf["name"])
                action = "none"
            else:
                try:
                    n8n("/workflows/{}/activate".format(wf["id"]), "POST")
                    after, err2 = read(wf["id"], retries, wait)
                except urllib.error.URLError as e:
                    after, err2 = None, str(e)[:120]
                ok = bool(after and after.get("active") and after.get("activeVersionId") == wf["known_good"])
                msg = ("[xeko] The {} was found switched OFF; the alarm switched it back ON (version {}). Nothing for you "
                       "unless this repeats.").format(wf["name"], wf["known_good"][:8]) if ok else (
                       "[xeko] PROBLEM: the {} is switched OFF and switching it back on did not hold ({}). Check it by hand."
                       ).format(wf["name"], err2 or "still off")
                action = "buzz"
        print(json.dumps({"workflow": wf["name"], "action": action, "message": msg}), flush=True)
        if action == "buzz" and not dry:
            try:
                buzz(msg)
            except Exception as e:  # noqa: BLE001 - any failure to buzz must fail the run
                print("BUZZ FAILED: {}".format(e), file=sys.stderr)
                failed_buzz = True
    sys.exit(1 if failed_buzz else 0)


if __name__ == "__main__":
    main()
