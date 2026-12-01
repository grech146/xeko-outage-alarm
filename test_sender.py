#!/usr/bin/env python3
"""Fixtures for the follow-up sender entry in check.py ("may_be_off") against a fake n8n and a fake ntfy on
this machine. Nothing real is called. Fixture times are UTC and each states its Sydney reading; the test
refuses to run if Python's own converter disagrees, so no weekday or local time rests on hand arithmetic.
Usage: python3 outage-alarm/test_sender.py   (exit 0 = every case passed)
"""

import json
import os
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
WATCH = json.load(open(os.path.join(HERE, "watch.json")))
Q = WATCH[0]
S = [w for w in WATCH if w.get("may_be_off")][0]
NODE = S["heartbeat_node"]
STATE = {}

FIX = {  # name: (UTC, Sydney weekday, Sydney HH:MM)
    "wed1000": ("2026-12-01T23:00:00+00:00", "Wed", "10:00"),
    "wed0700": ("2026-12-01T20:00:00+00:00", "Wed", "07:00"),
    "wed0750": ("2026-12-01T20:50:00+00:00", "Wed", "07:50"),
    "sat1000": ("2026-12-04T23:00:00+00:00", "Sat", "10:00"),
}
for k, (iso, wd, hm) in FIX.items():
    loc = datetime.fromisoformat(iso).astimezone(ZoneInfo("Australia/Sydney"))
    if loc.strftime("%a") != wd or loc.strftime("%H:%M") != hm:
        raise SystemExit("STOPPED: fixture {} reads {}".format(k, loc.isoformat()))


def ago(key, minutes):
    return (datetime.fromisoformat(FIX[key][0]) - timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")


class Fake(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body):
        self.send_response(code)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_GET(self):
        p = self.path
        STATE["paths"].append(p)
        if STATE["n8n_down"]:
            return self._send(503, {"message": "offline"})
        if p.startswith("/api/v1/workflows/" + Q["id"]):
            return self._send(200, {"active": True, "versionId": Q["known_good"], "activeVersionId": Q["known_good"]})
        if p.startswith("/api/v1/workflows/" + S["id"]):
            return self._send(200, {"active": STATE["active"], "versionId": "v", "updatedAt": STATE["updated"]})
        if p.startswith("/api/v1/executions?"):
            if STATE["exec_fail"]:
                return self._send(500, {})
            return self._send(200, {"data": [{"id": str(i), "startedAt": r["at"]} for i, r in enumerate(STATE["runs"])]})
        if p.startswith("/api/v1/executions/"):
            r = STATE["runs"][int(p.split("/")[-1].split("?")[0])]
            run = {"data": {"main": [[{"json": {"ok": 1}}], []] if r["landed"] else [[], [{"json": {"error": "x"}}]]}}
            return self._send(200, {"data": {"resultData": {"runData": {NODE: [run]}}}})
        self._send(404, {})

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        if self.path.endswith("/activate"):
            STATE["activates"] += 1
            return self._send(200, {})
        if self.path.startswith("/topic"):
            STATE["buzzes"].append(body)
            return self._send(200, {})
        self._send(404, {})


def run(srv, now, **case):
    STATE.clear()
    STATE.update(paths=[], activates=0, buzzes=[], active=case.get("active", True), updated=case.get("updated", "2026-11-20T00:00:00Z"),
                 runs=case.get("runs", []), exec_fail=case.get("exec_fail", False), n8n_down=case.get("n8n_down", False))
    url = "http://127.0.0.1:{}".format(srv.server_port)
    e = dict(os.environ, N8N_URL=url, N8N_KEY="k", NTFY_TOPIC="topic", NTFY_URL=url, RETRIES="2", RETRY_WAIT="0.05",
             NOW_UTC=FIX[now][0])
    p = subprocess.run([sys.executable, os.path.join(HERE, "check.py")], env=e, capture_output=True, text=True, timeout=60)
    return p.returncode, dict(STATE), p.stdout + p.stderr


sender_reads = lambda s: [p for p in s["paths"] if S["id"] in p]  # noqa: E731
CASES = [
    ("sender off: silent, never switched on, runs not read", "wed1000", {"active": False},
     lambda c, s: c == 0 and not s["buzzes"] and s["activates"] == 0 and not any("executions" in p for p in s["paths"])),
    ("on, heartbeat 10 min ago: silent", "wed1000", {"runs": [{"at": ago("wed1000", 10), "landed": True}]},
     lambda c, s: c == 0 and not s["buzzes"]),
    ("on, newest run's heartbeat failed, the one before landed 25 min ago: silent", "wed1000",
     {"runs": [{"at": ago("wed1000", 10), "landed": False}, {"at": ago("wed1000", 25), "landed": True}]},
     lambda c, s: c == 0 and not s["buzzes"]),
    ("on, last heartbeat 45 min ago in working hours: one buzz, not switched", "wed1000", {"runs": [{"at": ago("wed1000", 45), "landed": True}]},
     lambda c, s: c == 0 and len(s["buzzes"]) == 1 and "no run has written its heartbeat" in s["buzzes"][0] and s["activates"] == 0),
    ("on, runs succeed but the heartbeat never landed: one buzz (output, not just 'it ran')", "wed1000",
     {"runs": [{"at": ago("wed1000", 5), "landed": False}, {"at": ago("wed1000", 20), "landed": False}]},
     lambda c, s: c == 0 and len(s["buzzes"]) == 1),
    ("on, no runs at all, Saturday: silent", "sat1000", {}, lambda c, s: c == 0 and not s["buzzes"]),
    ("on, no runs at all, 07:00: silent", "wed0700", {}, lambda c, s: c == 0 and not s["buzzes"]),
    ("on, no runs yet today, 07:50 (20 working minutes): silent", "wed0750", {}, lambda c, s: c == 0 and not s["buzzes"]),
    ("switched on 10 min ago, no runs yet: silent", "wed1000", {"updated": ago("wed1000", 10)}, lambda c, s: c == 0 and not s["buzzes"]),
    ("on, its runs cannot be read: one buzz", "wed1000", {"exec_fail": True},
     lambda c, s: c == 0 and len(s["buzzes"]) == 1 and "could not be read" in s["buzzes"][0]),
    ("n8n down: ONE buzz (the questionnaire's), sender not read", "wed1000", {"n8n_down": True},
     lambda c, s: c == 0 and len(s["buzzes"]) == 1 and "suss questionnaire" in s["buzzes"][0] and not sender_reads(s)),
]


def main():
    srv = HTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    bad = 0
    for name, now, case, ok in CASES:
        code, s, out = run(srv, now, **case)
        good = ok(code, s)
        bad += not good
        print("{}  {}  (exit {}, buzzes {}, switch-ons {})".format("PASS" if good else "FAIL", name, code, len(s["buzzes"]), s["activates"]))
        if not good:
            print("      " + " ".join(out.split())[:400])
    print("{} of {} passed".format(len(CASES) - bad, len(CASES)))
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
