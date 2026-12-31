"""A hub broker for the image load check (ci/load_check.sh).

Runs in a sidecar from the app's own image. It is the SDK's FakeBroker with the
app's real manifest enforced (scoped ha.call, legacy grants refused), a Home
Assistant built from the states recorded at Sun Peaks, and a stand-in for the
bdl_modes AppDaemon status endpoint at /modes. Light writes change the light
the way Home Assistant reports it, so the app's read-back confirms them. The
mode steps' writes (switches, input booleans, numbers, climate) change their
entities too, so a mode run started during the check verifies its steps.

    python load_broker.py <port> <fixtures dir> <time zone> <extra light>...
"""
import copy
import http.server
import json
import os
import sys
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

from bdh_sdk.testing import FakeBroker

from vacation_mode.plugin import spec

PICK = "pick:light.*"
OCCUPANCY = "input_select.bdl_occupancy"
AWAY_FLAG = "input_boolean.home_away_mode_enabled"
SUN = "sun.sun"
DIMMER = "light.kitchen_main_lights"
MODES_STATUS = {"active": None, "history": [], "dry_run": False, "occupancy": "away",
                "season": "heating", "season_avg": 3.0, "leads_h": {"house": 24, "amenities": 6}}


def now():
    return datetime.now(timezone.utc).isoformat()


def main():
    port, fixtures, tz = int(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
    extra = sys.argv[4:]
    recorded = json.loads((fixtures / "sp_states.json").read_text())["states"]
    registry = json.loads((fixtures / "sp_registry.json").read_text())
    broker = FakeBroker.for_plugin(spec, token=os.environ["BDH_LOAD_TOKEN"])
    broker.ha_legacy_ok = False
    broker.registry = {k: v for k, v in registry.items() if k != "recorded_from"}
    broker.settings[("hub", "location")] = {"name": "Sun Peaks", "latitude": 50.88,
                                            "longitude": -119.89, "timezone": tz}
    broker.settings[("vacation_mode", "modes_url")] = f"http://127.0.0.1:{port}/modes"
    broker.settings[("vacation_mode", "modes_api_key")] = "load-check"

    states = {}
    lights = []
    for eid, s in recorded.items():
        s = copy.deepcopy(s)
        if eid.startswith("light."):
            lights.append(eid)
            _off(s)
        states[eid] = s
    for eid in extra:  # dimmers the load check's own slot uses (no other slot has them)
        s = copy.deepcopy(recorded[DIMMER])
        s["entity_id"] = eid
        s["attributes"]["friendly_name"] = eid.split(".", 1)[1].replace("_", " ").title()
        _off(s)
        states[eid] = s
        lights.append(eid)
    states[OCCUPANCY]["state"] = "away"
    states[AWAY_FLAG]["state"] = "on"
    states[SUN]["state"] = "below_horizon"
    broker.ha_picks[(broker._default_instance(), PICK)] = set(lights)
    lock = threading.Lock()
    writes = []

    def read(p):
        with lock:
            return {e: copy.deepcopy(states[e]) for e in p.get("entity_ids") or () if e in states}

    def read_one(p):
        with lock:
            return copy.deepcopy(states.get(p.get("entity_id")))

    def step_write(domain, svc, t, data):
        """A mode step's write, applied the way Home Assistant reports it."""
        s = states.setdefault(t, {"entity_id": t, "state": "off", "attributes": {},
                                  "last_changed": now(), "last_updated": now()})
        if svc in ("turn_on", "turn_off"):
            s["state"] = "on" if svc == "turn_on" else "off"
        elif domain == "number" and svc == "set_value":
            s["state"] = str(data.get("value"))
        elif domain == "climate" and svc == "set_temperature":
            s["attributes"]["temperature"] = data.get("temperature")
        elif domain == "climate" and svc == "set_preset_mode":
            s["attributes"]["preset_mode"] = data.get("preset_mode")
        elif domain == "climate" and svc == "set_hvac_mode":
            s["state"] = data.get("hvac_mode")
        s["last_updated"] = now()

    def call(p):
        svc, data = p.get("service"), p.get("extra_data") or {}
        eid, domain = p.get("entity_id"), p.get("domain")
        with lock:
            for t in eid if isinstance(eid, list) else [eid]:
                writes.append((svc, t, domain))
                if domain != "light":
                    step_write(domain, svc, t, data)
                    continue
                s = states.get(t)
                if s is None:
                    continue
                attrs = s["attributes"]
                modes = attrs.get("supported_color_modes") or []
                dim = any(m != "onoff" for m in modes)
                if svc == "turn_on":
                    s["state"] = "on"
                    attrs["color_mode"] = modes[0] if modes else "onoff"
                    if dim:
                        attrs["brightness"] = round(data.get("brightness_pct", 100) * 255 / 100)
                elif svc == "turn_off":
                    _off(s)
                s["last_updated"] = s["last_reported"] = now()
                s["context"] = {"id": uuid.uuid4().hex, "parent_id": None, "user_id": "b" * 32}
        return [True, None]

    broker.on("ha.get_entity_states", read)
    broker.on("ha.get_entity_state", read_one)
    broker.on("ha.call_service", call)

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, status, body):
            raw = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/writes":  # for the load check's own assertions
                with lock:
                    return self._send(200, {"writes": writes, "on": sorted(
                        e for e, s in states.items() if e.startswith("light.") and s["state"] == "on")})
            self._send(404, {})

        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.path == "/modes":
                if self.headers.get("X-API-Key") != "load-check":
                    return self._send(401, {"error": "bad key"})
                cmd = (json.loads(raw or b"{}") or {}).get("cmd")
                with lock:
                    writes.append((cmd, "", "modes"))  # the mode service's commands, for the summary
                return self._send(200, MODES_STATUS if cmd == "status" else {"groups": []})
            path = self.path
            if path.startswith("/_broker"):
                path = path[len("/_broker"):]
            self._send(*broker._handle(path, self.headers, raw))

    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    print(f"load broker on {port}: {len(lights)} lights picked, zone {tz}", flush=True)
    server.serve_forever()


def _off(s):
    s["state"] = "off"
    for key in ("color_mode", "brightness", "hs_color", "rgb_color", "xy_color"):
        if key in s["attributes"]:
            s["attributes"][key] = None


if __name__ == "__main__":
    main()
