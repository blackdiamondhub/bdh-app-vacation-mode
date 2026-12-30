"""Home Assistant reads and writes for the evening lights, all through the broker.

Every write is a single light, so a light the admin didn't pick is refused on
its own and never takes the rest of a slot with it.
"""
import logging
import time

from bdh_sdk import ha
from bdh_sdk.rpc import BrokerError, PermissionDenied

log = logging.getLogger(__name__)

OCCUPANCY = "input_select.bdl_occupancy"
AWAY_FLAG = "input_boolean.home_away_mode_enabled"
SUN = "sun.sun"
PATH = "scheduled:lived_in_lights"
CONFIRM_READS = 3
CONFIRM_GAP_S = 1.0
BRIGHTNESS_SLACK = 3
# What a light's state is compared on: the routine owns a light only while
# all of these are what it read back after turning it on.
FINGERPRINT_ATTRS = ("brightness", "color_mode", "hs_color", "rgb_color", "xy_color",
                     "color_temp_kelvin", "effect")

sleep = time.sleep  # tests replace it


class HADown(Exception):
    """Home Assistant (or the broker) didn't answer a read."""


def read(entity_ids):
    """``{entity_id: state dict}`` for the ones HA has. Raises :class:`HADown`
    when nothing came back at all (HA or the broker is down)."""
    ids = sorted(set(entity_ids))
    try:
        states = ha.get_entity_states(ids)
    except PermissionDenied:
        raise
    except (BrokerError, ha.HAError, OSError) as exc:
        raise HADown(str(exc)) from exc
    if not states:
        raise HADown("no states")
    return states


def occupancy(states):
    """'away', 'preheat', 'home' or 'paused' from the select (authoritative)
    and the away flag. The select saying away while the flag isn't on is a
    disagreement between the mode backend and the select: paused."""
    sel = (states.get(OCCUPANCY) or {}).get("state")
    if sel in ("home", "preheat"):
        return sel
    if sel == "away":
        return "away" if (states.get(AWAY_FLAG) or {}).get("state") == "on" else "paused"
    return "paused"


def sun_down(states):
    """True below the horizon, False above it, None when unknown."""
    s = (states.get(SUN) or {}).get("state")
    return {"below_horizon": True, "above_horizon": False}.get(s)


def is_group(state):
    attrs = (state or {}).get("attributes") or {}
    return "entity_id" in attrs or bool(attrs.get("is_hass_light_group"))


def dimmable(state):
    modes = ((state or {}).get("attributes") or {}).get("supported_color_modes") or []
    return any(m != "onoff" for m in modes)


def brightness_for(pct):
    return round(pct * 255 / 100)


def fingerprint(state):
    attrs = state.get("attributes") or {}
    fp = {"state": state.get("state"), "last_updated": state.get("last_updated"),
          "context": (state.get("context") or {}).get("id")}
    for key in FINGERPRINT_ATTRS:
        value = attrs.get(key)
        fp[key] = list(value) if isinstance(value, tuple) else value
    return fp


def approved():
    """Lights the admin picked for both turning on and off: a set, or None when
    the hub can't say (never "all lights")."""
    try:
        on = ha.allowed_targets("light", "turn_on")
        off = ha.allowed_targets("light", "turn_off")
    except (BrokerError, ha.HAError, OSError) as exc:
        log.warning("presence lighting: can't read the allowed lights: %s", exc)
        return None
    if on is None or off is None:
        return None
    ids = lambda rows: {r.get("entity_id") for r in rows if isinstance(r, dict)}  # noqa: E731
    return ids(on) & ids(off)


def call(service, entity_id, data=None):
    """One write. Returns ``"ok"``, ``"denied"`` (the hub refused: nothing was
    sent) or ``"unknown"`` (failed, or it may still have happened)."""
    try:
        ok, err = ha.call_service("light", service, entity_id, data or None, path=PATH)
    except PermissionDenied as exc:
        log.warning("presence lighting: %s %s refused: %s", service, entity_id, exc)
        return "denied", str(exc)
    except (BrokerError, ha.HAError, OSError) as exc:
        return "unknown", str(exc)
    return ("ok", None) if ok else ("unknown", err or "failed")


def matches_on(state, pct, was_dimmable):
    if (state or {}).get("state") != "on":
        return False
    if pct is None or not was_dimmable:
        return True
    b = ((state.get("attributes") or {}).get("brightness"))
    return isinstance(b, (int, float)) and abs(b - brightness_for(pct)) <= BRIGHTNESS_SLACK


def read_back(entity_id, check):
    """Re-read ``entity_id`` up to :data:`CONFIRM_READS` times until ``check(state)``.
    Returns the last state read (None if none)."""
    last = None
    for i in range(CONFIRM_READS):
        if i:
            sleep(CONFIRM_GAP_S)
        try:
            last = read([entity_id]).get(entity_id) or last
        except HADown:
            continue
        if last is not None and check(last):
            return last
    return last
