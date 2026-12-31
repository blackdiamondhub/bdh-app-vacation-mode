"""Drive the running app through one Presence lighting slot (ci/load_check.sh).

Runs in the broker sidecar (it shares the app's network but not its memory
cgroup). Signs requests the way the hub does, as an admin. Saves a slot that
starts a minute or two from now with two dimmers, turns Presence lighting on,
then keeps the card, settings page, slot editor, live check and the Vacation
Mode page busy until the slot has turned its lights on and off again. While
the slot's lights are on it runs a mode operation through the app: a real
(not dry-run) Away run of the built-in steps, whose writes go through the same
broker with the app's scoped grants, and an Away command to the mode service.
Neither may be refused, and the lights must still go off on time.

    python load_drive.py <app id> <time zone> <light> <light> <seconds>
"""
import http.cookies
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from bdh_sdk.identity import signed_headers

APP = "http://127.0.0.1:8000"
ADMIN = {"u": "loadcheck", "n": "Load check", "staff": True, "uid": 1, "mode": "admin"}
cookies = {}


def request(method, path, form=None, csrf=None, json_body=None):
    body = None if form is None else urllib.parse.urlencode(form, doseq=True).encode()
    if json_body is not None:
        body = json.dumps(json_body).encode()
    # The hub signs the path with its query; the body only on /_bdh/ calls.
    headers = signed_headers(os.environ["BDH_LOAD_TOKEN"], method, path, identity=ADMIN)
    if json_body is not None:
        headers["Content-Type"] = "application/json"
    elif body is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    if csrf:
        headers["X-CSRFToken"] = csrf
    if cookies:
        headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
    req = urllib.request.Request(APP + path, data=body, method=method, headers=headers)

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args):
            return None

    try:
        resp = urllib.request.build_opener(NoRedirect).open(req, timeout=30)
        status, text, hdrs = resp.status, resp.read().decode(), resp.headers
    except urllib.error.HTTPError as exc:
        status, text, hdrs = exc.code, exc.read().decode(errors="replace"), exc.headers
    for raw in hdrs.get_all("Set-Cookie") or ():
        jar = http.cookies.SimpleCookie(raw)
        cookies.update({k: m.value for k, m in jar.items()})
    return status, text


def expect(status, text, want, what):
    if status not in want:
        sys.exit(f"{what}: HTTP {status}\n{text[:2000]}")


def writes():
    with urllib.request.urlopen("http://127.0.0.1:8765/writes", timeout=10) as r:
        return json.load(r)


REFUSED = ("forbidden", "denied", "not allowed", "permission", "403")


def start_mode_run(base, csrf):
    """Start a real Away run of the built-in steps and send Away to the mode service."""
    status, text = request("POST", base + "api/execute/", csrf=csrf,
                           json_body={"mode": "vacation", "dry_run": False})
    expect(status, text, (200,), "start an Away run")
    run_id = json.loads(text)["run_id"]
    status, text = request("POST", base + "api/modes/command/", csrf=csrf, json_body={"cmd": "vacation"})
    expect(status, text, (200,), "Away command to the mode service")
    return run_id


def mode_run_result(base, run_id):
    status, text = request("GET", base + f"api/status/{run_id}/")
    expect(status, text, (200,), "Away run status")
    return json.loads(text)


def main():
    app, tz, lights, seconds = sys.argv[1], ZoneInfo(sys.argv[2]), sys.argv[3:5], int(sys.argv[5])
    base = f"/{app}/"
    status, page = request("GET", base)
    expect(status, page, (200,), "Vacation Mode page")
    m = re.search(r'data-csrf="([^"]+)"', page)
    if not m:
        sys.exit("no data-csrf on the Vacation Mode page")
    csrf = m.group(1)

    local = datetime.now(tz)
    start = (local + timedelta(minutes=2)).replace(second=0, microsecond=0)
    form = {"name": "Load check", "mode": "window", "win_from": start.strftime("%H:%M"),
            "win_to": (start + timedelta(minutes=1)).strftime("%H:%M"), "dur_min": "2", "dur_max": "2",
            "light": lights, **{f"pct:{eid}": "60" for eid in lights}}
    status, text = request("POST", base + "lights/slots/new/", form, csrf)
    expect(status, text, (302,), "save the slot")
    status, text = request("POST", base + "lights/toggle/", {"enabled": "1"}, csrf)
    expect(status, text, (200,), "turn Presence lighting on")
    print(f"slot saved for {form['win_from']}-{form['win_to']} {sys.argv[2]}, Presence lighting on", flush=True)

    pages = [base, base + "lights/", base + "lights/slots/new/", base + "lights/slots/load_check/"]
    end = time.monotonic() + seconds
    n = 0
    seen_on = False
    run_id, run = None, None
    while time.monotonic() < end:
        status, text = request("GET", base + "lights/card/")
        expect(status, text, (200,), "card")
        if n % 5 == 0:
            for p in pages:
                status, text = request("GET", p)
                expect(status, text, (200,), p)
            status, text = request("POST", base + "lights/slots/check/", dict(form, sid="load_check"), csrf)
            expect(status, text, (200,), "live check")
        w = writes()
        if not seen_on and all(x in w["on"] for x in lights):
            seen_on = True
            print(f"{datetime.now(tz):%H:%M:%S} slot lights are on", flush=True)
            run_id = start_mode_run(base, csrf)
            print(f"{datetime.now(tz):%H:%M:%S} Away run {run_id} started while they're on", flush=True)
        if run_id and (run is None or run.get("status") == "running"):
            run = mode_run_result(base, run_id)
            if run.get("status") != "running":
                print(f"{datetime.now(tz):%H:%M:%S} Away run {run.get('status')}", flush=True)
        if seen_on and not any(x in w["on"] for x in lights) and (run or {}).get("status") != "running":
            print(f"{datetime.now(tz):%H:%M:%S} slot lights are off again", flush=True)
            break
        n += 1
        time.sleep(3)
    w = writes()
    ons = [x for x in w["writes"] if x[0] == "turn_on" and x[1] in lights]
    offs = [x for x in w["writes"] if x[0] == "turn_off" and x[1] in lights]
    step_writes = [x for x in w["writes"] if x[2] not in ("light", "modes")]
    # The page's own status and preview reads aren't mode operations.
    commands = [x[0] for x in w["writes"] if x[2] == "modes" and x[0] not in ("status", "preview")]
    steps = (run or {}).get("steps") or []
    by_status = {}
    for st in steps:
        by_status[st.get("status")] = by_status.get(st.get("status"), 0) + 1
    refused = [st.get("error") for st in steps
               if any(r in (st.get("error") or "").lower() for r in REFUSED)]
    print(json.dumps({"requests_rounds": n, "turn_on": len(ons), "turn_off": len(offs),
                      "still_on": [x for x in lights if x in w["on"]],
                      "mode_run": (run or {}).get("status"), "mode_steps": by_status,
                      "mode_step_writes": len(step_writes), "mode_commands": commands,
                      "refused": refused}), flush=True)
    if not seen_on or len(ons) < len(lights) or len(offs) < len(lights):
        sys.exit("the slot didn't turn its lights on and off in time")
    if any(x in w["on"] for x in lights):
        sys.exit("a slot light is still on")
    if (run or {}).get("status") != "complete":
        sys.exit(f"the Away run didn't finish: {run}")
    if refused or not step_writes:
        sys.exit(f"the Away run's writes were refused or never reached Home Assistant: {refused}")
    if by_status.get("failed"):
        sys.exit(f"Away run steps failed: {[st.get('error') for st in steps if st.get('status') == 'failed']}")
    if "vacation" not in commands:
        sys.exit("the Away command never reached the mode service")


if __name__ == "__main__":
    main()
