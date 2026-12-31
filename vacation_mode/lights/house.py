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
# How far a light's brightness (0-255) may be from what the routine set before
# it counts as changed by someone: about 10 %. Devices round levels (a 0-99
# Z-Wave dimmer is ~2.6 steps) and some don't land exactly on the level asked
# for, so only a clear change counts. (Getting it wrong the other way only
# costs an off for a light someone nudged, which is fine.) A dimmer set up with
# its own minimum or maximum level is handled by comparing with what was read
# back after the write (the engine keeps it), not with what was asked for.
CHANGE_SLACK = 26
DEAD = ("unavailable", "unknown")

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


def fingerprint(state, set_brightness):
    """What the routine set, as read back after turning the light on: its state,
    and its brightness when the routine set one. Only values: timestamps and
    contexts change when nothing did (an HA restart re-reports every light)."""
    fp = {"state": state.get("state")}
    if set_brightness:
        fp["brightness"] = (state.get("attributes") or {}).get("brightness")
    return fp


def changed(fp, state):
    """True when ``state`` shows a value the routine didn't set: off (or any state
    but on) when it should be on, or brightness more than :data:`CHANGE_SLACK`
    from what it read back. Unavailable/unknown, or a missing reading, is never
    evidence; neither are timestamps, contexts or attributes it didn't set."""
    s = (state or {}).get("state")
    if s is None or s in DEAD:
        return False
    if s != "on":
        return True
    want = (fp or {}).get("brightness")
    have = (state.get("attributes") or {}).get("brightness")
    if isinstance(want, (int, float)) and isinstance(have, (int, float)):
        return abs(have - want) > CHANGE_SLACK
    return False


def allowed(service):
    """Lights the admin picked for ``light.<service>``: a set, or None when the
    hub can't say (never "all lights")."""
    try:
        rows = ha.allowed_targets("light", service)
    except (BrokerError, ha.HAError, OSError) as exc:
        log.warning("presence lighting: can't read the lights allowed for %s: %s", service, exc)
        return None
    if rows is None:
        return None
    return {r.get("entity_id") for r in rows if isinstance(r, dict)}


def approved():
    """Lights the admin picked for both turning on and off: a set, or None when
    the hub can't say (never "all lights")."""
    on = allowed("turn_on")
    off = allowed("turn_off") if on is not None else None
    if on is None or off is None:
        return None
    return on & off


def call(service, entity_id, data=None, deadline=None):
    """One write. Returns ``"ok"``, ``"denied"`` (the hub refused: nothing was
    sent) or ``"unknown"`` (failed, or it may still have happened). With a
    ``deadline`` (``time.monotonic()``), the call itself ends by then: one that
    hasn't answered is ``"unknown"``."""
    kw = {} if deadline is None else {"deadline": deadline}
    try:
        ok, err = ha.call_service("light", service, entity_id, data or None, path=PATH, **kw)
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


def near_on(state, pct, was_dimmable):
    """``state`` could be what a start asking for ``pct`` left, as far as telling
    a hand change goes (not confirming the start: that's :func:`matches_on`).
    On, and the brightness within :data:`CHANGE_SLACK` of what was asked. A
    light that is on with no brightness reported isn't evidence of a change
    either. (Where a dimmer's own limits put it is judged against what was
    first read back after the write: see ``engine._could_have_left``.)"""
    if (state or {}).get("state") != "on":
        return False
    if pct is None or not was_dimmable:
        return True
    b = (state.get("attributes") or {}).get("brightness")
    if not isinstance(b, (int, float)):
        return True
    return abs(b - brightness_for(pct)) <= CHANGE_SLACK


def read_back(entity_id, check, reads=CONFIRM_READS, seen=None):
    """Re-read ``entity_id`` up to ``reads`` times until ``check(state)``.
    ``seen(state)`` is called with each reading as it comes in (the engine keeps
    the first one that shows the light on). Returns the last state read (None
    if none)."""
    last = None
    for i in range(reads):
        if i:
            sleep(CONFIRM_GAP_S)
        try:
            st = read([entity_id]).get(entity_id)
        except (HADown, PermissionDenied):
            continue
        if st is None:
            continue
        last = st
        if seen is not None:
            seen(st)
        if check(st):
            return st
    return last
