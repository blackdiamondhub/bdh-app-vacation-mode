"""Shared test setup: the app's real manifest on a FakeBroker, and a fake Home
Assistant behind it built from states recorded at Sun Peaks (fixtures/sp_states.json)."""
import copy
import itertools
import json
import queue
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from bdh_sdk.testing import FakeBroker
from django.test import TestCase

from vacation_mode.plugin import spec

from .. import clock, house

LODGE = ZoneInfo("America/Vancouver")
UTC = clock.UTC
WINTER = date(2027, 1, 15)
SUMMER = date(2027, 7, 15)
MODES_URL = "http://192.168.10.217:5050/api/appdaemon/bdl_modes"
PICK = "pick:light.*"

FIXTURES = json.loads((Path(__file__).parent / "fixtures" / "sp_states.json").read_text())["states"]
# The lights' devices and areas, recorded at Sun Peaks (areas sit on the devices).
REGISTRY = json.loads((Path(__file__).parent / "fixtures" / "sp_registry.json").read_text())

# Recorded light kinds: a Lutron dimmer, an on/off-only light, an RGB light.
DIMMER = "light.kitchen_main_lights"
ONOFF = "light.hot_tub_light"
RGB = "light.living_room_fireplace_top_light"
DEFAULT_LIGHTS = sorted({
    "light.kitchen_main_lights", "light.kitchen_island_pendants", "light.dining_room_chandelier",
    "light.kitchen_shelf_lights", "light.living_room_main_lights", "light.living_room_fireplace_top_light",
    "light.basement_game_area_main_lights", "light.double_bunk_bedroom_main_lights",
    "light.bunk_with_queen_bedroom_main_lights", "light.kids_bathroom_main_lights",
    "light.master_bedroom_main_lights", "light.master_bathroom_main_lights",
    "light.master_bedroom_left_reading_light",
})
HUB_USER = "b" * 32  # the hub's shared Home Assistant credential
_stamp = itertools.count(1)


def local(day, hh, mm=0, ss=0, next_day=False):
    d = day + timedelta(days=1) if next_day else day
    return datetime(d.year, d.month, d.day, hh, mm, ss, tzinfo=LODGE).astimezone(UTC)


def stamp():
    return f"2027-01-01T00:00:{next(_stamp):06d}+00:00"


def recorded(entity_id):
    return copy.deepcopy(FIXTURES[entity_id])


def light_state(entity_id, on=False, brightness=None, template=None):
    """A light's state shaped like the recorded one (``template`` picks another
    recorded light's shape, e.g. ONOFF, for an id that wasn't recorded)."""
    src = recorded(template or entity_id) if (template or entity_id) in FIXTURES else recorded(DIMMER)
    s = src
    s["entity_id"] = entity_id
    attrs = s["attributes"]
    modes = attrs.get("supported_color_modes") or []
    dim = any(m != "onoff" for m in modes)
    s["state"] = "on" if on else "off"
    if on:
        attrs["color_mode"] = modes[0] if modes else "onoff"
        if dim:
            attrs["brightness"] = 255 if brightness is None else brightness
    else:
        for key in ("color_mode", "brightness", "hs_color", "rgb_color", "xy_color"):
            if key in attrs:
                attrs[key] = None
    ts = stamp()
    s["last_changed"] = s["last_updated"] = s["last_reported"] = ts
    s["context"] = {"id": uuid.uuid4().hex, "parent_id": None, "user_id": None}
    return s


class FakeHA:
    """Home Assistant behind the FakeBroker: answers reads from :attr:`states`
    and applies light writes the way HA reports them."""

    def __init__(self, broker):
        self.broker = broker
        self.states = {}
        self.writes = []      # (service, entity_id, extra_data) that reached HA
        self.down = False     # reads and writes fail as if HA (or the broker) were down
        self.ignore = set()   # lights that accept a write but don't change
        self.lose_reply = set()  # lights whose write happens but the reply is lost
        self.after_write = []  # fn(service, entity_id) run after each light write reaches HA
        self.before_read = []  # fn(entity_ids) run as each read arrives (a hanging read moves time on)
        self.deny_read = set()  # entities the hub refuses to read (the whole read is refused)
        self.min_level = {}  # dimmers set up with a minimum level (0-255): never set lower
        broker.on("ha.get_entity_states", self._read)
        broker.on("ha.call_service", self._call)

    # --- setup -----------------------------------------------------------------
    def occupancy(self, select, flag=None):
        if select is None:
            self.states.pop(house.OCCUPANCY, None)
        else:
            s = recorded(house.OCCUPANCY)
            s["state"] = select
            self.states[house.OCCUPANCY] = s
        if flag is None:
            flag = "on" if select == "away" else "off"
        f = recorded(house.AWAY_FLAG)
        f["state"] = flag
        self.states[house.AWAY_FLAG] = f

    def sun(self, state):
        s = recorded(house.SUN)
        s["state"] = state
        self.states[house.SUN] = s

    def light(self, entity_id, on=False, brightness=None, template=None):
        self.states[entity_id] = light_state(entity_id, on, brightness, template)
        return self.states[entity_id]

    def touch(self, entity_id, user_id=None, **attrs):
        """Someone (a wall dimmer: no user; another writer: ``user_id``) changes a light."""
        s = self.states[entity_id]
        for k, v in attrs.items():
            if k == "state":
                s["state"] = v
            else:
                s["attributes"][k] = v
        s["last_updated"] = s["last_reported"] = stamp()
        s["context"] = {"id": uuid.uuid4().hex, "parent_id": None, "user_id": user_id}

    def restart(self):
        """Home Assistant restarts: every entity is unavailable for a moment, then
        comes back with the same values but new timestamps and contexts."""
        before = copy.deepcopy(self.states)
        for s in self.states.values():
            s["state"] = "unavailable"
            s["last_changed"] = s["last_updated"] = s["last_reported"] = stamp()
        return before

    def back_up(self, before):
        for eid, s in before.items():
            s["last_changed"] = s["last_updated"] = s["last_reported"] = stamp()
            s["context"] = {"id": uuid.uuid4().hex, "parent_id": None, "user_id": None}
            self.states[eid] = s

    def is_on(self, entity_id):
        return self.states[entity_id]["state"] == "on"

    # --- the broker ops ---------------------------------------------------------
    def _read(self, p):
        for fn in list(self.before_read):
            fn(p.get("entity_ids") or ())
        if self.deny_read & set(p.get("entity_ids") or ()):
            raise FakeBroker.Error("forbidden", "not allowed to read that entity", 403)
        if self.down:
            raise FakeBroker.Error("ha_error", "Home Assistant isn't answering", 502)
        return {e: copy.deepcopy(self.states[e]) for e in p.get("entity_ids") or () if e in self.states}

    def _call(self, p):
        if self.down:
            raise FakeBroker.Error("ha_error", "Home Assistant isn't answering", 502)
        eid, svc, data = p.get("entity_id"), p.get("service"), p.get("extra_data") or {}
        targets = eid if isinstance(eid, list) else [eid]
        if p.get("domain") != "light":
            self.writes.append((f"{p.get('domain')}.{svc}", eid, data))
            return [True, None]
        for t in targets:
            self.writes.append((svc, t, data))
            if t in self.ignore or t not in self.states:
                continue
            s = self.states[t]
            attrs = s["attributes"]
            modes = attrs.get("supported_color_modes") or []
            if svc == "turn_on":
                s["state"] = "on"
                attrs["color_mode"] = modes[0] if modes else "onoff"
                if "brightness_pct" in data and any(m != "onoff" for m in modes):
                    attrs["brightness"] = max(round(data["brightness_pct"] * 255 / 100), self.min_level.get(t, 0))
                elif any(m != "onoff" for m in modes) and not attrs.get("brightness"):
                    attrs["brightness"] = 255
            elif svc == "turn_off":
                s["state"] = "off"
                for key in ("color_mode", "brightness", "hs_color", "rgb_color", "xy_color"):
                    if key in attrs:
                        attrs[key] = None
            s["last_updated"] = s["last_reported"] = stamp()
            s["context"] = {"id": uuid.uuid4().hex, "parent_id": None, "user_id": HUB_USER}
        for t in targets:
            for fn in list(self.after_write):
                fn(svc, t)
        if any(t in self.lose_reply for t in targets):
            raise FakeBroker.Error("ha_error", "timed out waiting for Home Assistant", 504)
        return [True, None]

    def light_writes(self, service=None, entity_id=None):
        return [w for w in self.writes if w[0] in ("turn_on", "turn_off")
                and (service is None or w[0] == service) and (entity_id is None or w[1] == entity_id)]


class LightsSetup:
    """The app's own manifest on a FakeBroker (scoped grants enforced, legacy
    refused), a fake HA with the default lights off, lodge time patched in.
    Mixed into a TestCase or a live-server case."""

    picks = tuple(DEFAULT_LIGHTS)
    zone = LODGE
    modes_url = MODES_URL

    def setUp(self):
        self.broker = FakeBroker.for_plugin(spec, install=True)
        self.broker.ha_legacy_ok = False
        self.broker.start()
        self.addCleanup(self.broker.stop)
        if self.picks:
            self.broker.pick(PICK, *self.picks)
        self.broker.registry = {k: copy.deepcopy(v) for k, v in REGISTRY.items() if k != "recorded_from"}
        self.ha = FakeHA(self.broker)
        self.ha.occupancy("away")
        self.ha.sun("below_horizon")
        for eid in DEFAULT_LIGHTS:
            self.ha.light(eid)
        self._patch("vacation_mode.lights.house.sleep", lambda s: None)
        self._patch("vacation_mode.lights.engine._unreadable", {})
        self._patch("vacation_mode.lights.engine._replies", queue.Queue())
        self._patch("vacation_mode.lights.engine._read_failed", {})
        # Time inside a tick: tests move it on (a slow write) with self.slow(seconds).
        self.elapsed = 0.0
        self._patch("vacation_mode.lights.engine.elapsed", lambda: self.elapsed)
        self._patch("vacation_mode.config.modes_url", lambda: self.modes_url)
        self.zone_mock = self._patch("vacation_mode.lights.clock.zone", lambda: self._zone())

    def _zone(self):
        if isinstance(self.zone, Exception):
            raise self.zone
        return self.zone

    def _patch(self, target, new):
        p = mock.patch(target, new)
        m = p.start()
        self.addCleanup(p.stop)
        return m

    # --- helpers ---------------------------------------------------------------
    def allow(self, *entity_ids):
        """Act as the admin replacing the picked lights (none: no lights allowed).
        ``FakeBroker.pick`` only adds to the picks."""
        self.broker.ha_picks[(self.broker._default_instance(), PICK)] = set(entity_ids)

    def grants_unreadable(self):
        """The hub can't say which lights the app may use (its grants read fails)."""
        def fail(p):
            raise FakeBroker.Error("internal", "can't read the grants", 500)
        self.broker.on("ha.targets", fail)

    def slow(self, seconds):
        """Each light write takes ``seconds`` of the tick's time."""
        def later(svc, eid):
            self.elapsed += seconds
        self.ha.after_write.append(later)

    def enable(self, slots=None):
        from vacation_mode.models import LightsConfig
        cfg = LightsConfig.get()
        cfg.enabled = True
        if slots is not None:
            cfg.slots = slots
        cfg.save()
        return cfg

    def tick(self, at):
        from .. import engine
        return engine.tick(now=at)

    def round(self, at):
        """One round of offs before 02:00 at `at` (the worker's own thread):
        every call back, then the replies saved (the journal thread)."""
        from .. import engine
        threads = engine.final_round(lambda: at)
        for th in threads:
            th.join(10)
        engine.record_replies()
        return threads

    def ticks(self, start, end, step=timedelta(seconds=30)):
        t = start
        while t <= end:
            self.tick(t)
            t += step
        return t

    def actions(self, **kw):
        from vacation_mode.models import PlanAction
        return PlanAction.objects.filter(**kw)

    def action(self, slot, kind, entity_id):
        return self.actions(slot=slot, kind=kind, entity_id=entity_id).get()


class LightsCase(LightsSetup, TestCase):
    pass


def one_slot(entity_id=DIMMER, pct=50, window=("19:00", "19:00"), dur=(30, 30), sid="s1", name="Test"):
    """A plan with one slot at a fixed time (no jitter), handy for exact timing."""
    return [{"id": sid, "name": name, "window": list(window), "dur": list(dur),
             "lights": [{"entity_id": entity_id, "pct": pct}]}]
