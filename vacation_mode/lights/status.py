"""What presence lighting is doing, as plain data for the status card
(``ui.card``) and for tests. Never claims a light is off unless an off was
confirmed: lights it confirmed off, lights it let go of (changed by someone,
or the lodge opened) and lights it couldn't confirm are kept apart."""
from datetime import timedelta

from ..models import LightsConfig, NightPlan, PlanAction
from . import clock, engine, plan

A = PlanAction

# One row per slot: the tag the card shows.
TAG_DONE, TAG_ON, TAG_PLANNED, TAG_SKIPPED, TAG_LEFT, TAG_UNCONFIRMED, TAG_WONT, TAG_CHANGED = (
    "done", "on_now", "planned", "skipped", "left_alone", "not_confirmed", "wont_run", "changed")
TAG_PARTLY = "partly"
# An off that ended without confirming the light is off: it may still be on.
OFF_UNRESOLVED = (A.UNCONFIRMED, A.BLOCKED)


def _slot_tag(actions):
    """Done only when every light in the slot was turned on and confirmed off;
    partly when some were and the others didn't turn on."""
    ons = [a for a in actions if a.kind == A.ON]
    offs = [a for a in actions if a.kind == A.OFF]
    if any(a.state == A.UNCONFIRMED for a in actions) or any(a.state == A.BLOCKED for a in offs):
        return TAG_UNCONFIRMED
    if any(a.state == A.OWNED for a in ons):
        return TAG_ON
    if any(a.state in A.PENDING + (A.ATTEMPTING,) for a in ons):
        return TAG_PLANNED
    if any(a.state == A.RELINQUISHED for a in ons):
        return TAG_CHANGED
    if any(a.state == A.RELEASED for a in ons):
        return TAG_LEFT
    if any(a.state == A.DONE for a in ons):
        return TAG_DONE if all(a.state == A.DONE for a in ons) else TAG_PARTLY
    if any(a.state == A.LEFT_ALONE for a in ons):
        return TAG_LEFT
    if any(a.state == A.SKIPPED for a in ons):
        return TAG_SKIPPED
    return TAG_WONT


def summary(now=None):
    """``{"enabled", "state", "evening", "zone", "slots": [...], "on_now": [...],
    "may_be_on": [...], "relinquished": {...}, "ha_down_since", "occupancy",
    "problems", ...}``. ``state`` is one of: tz_error, off, builtin, no_plan,
    waiting, ha_down, paused, away, preheat, home, done. With the time zone
    lost it still reports the latest unfinished night's lights, so cleanup
    warnings stay visible."""
    now = now or clock.now()
    cfg = LightsConfig.get()
    out = {"enabled": cfg.enabled, "evening": None, "zone": None, "slots": [], "on_now": [],
           "may_be_on": [], "relinquished": {}, "ha_down_since": None, "occupancy": None,
           "occupancy_since": None, "lights_used": 0, "last_off_at": None, "owned_count": 0,
           "blocked_offs": [], "wrote": False, "off_cutoff": None,
           "problems": len(plan.validate(cfg.slots))}
    try:
        tz = clock.zone()
    except clock.TzError as exc:
        tz = None
        out.update(state="tz_error", tz_error=exc.reason)
    if tz is not None:
        out["zone"] = tz.key
        night = NightPlan.objects.filter(evening=clock.evening_of(now, tz)).first()
    else:
        night = NightPlan.objects.filter(finished=False).order_by("-evening").first() or _warned(now)
    if night is None:
        if tz is not None:
            out["state"] = ("off" if not cfg.enabled else "builtin" if engine.builtin_backend() else "no_plan")
        return out
    actions = _as_of(night, list(night.actions.all()), now)
    _fill(out, night, actions)
    if tz is None:
        return out
    pending = any(a.state in A.PENDING + (A.ATTEMPTING,) for a in actions)
    if night.finished or not pending:
        out["state"] = "done"
    elif night.ha_down_since:
        out["state"] = "ha_down"
    elif not cfg.enabled:
        out["state"] = "off"
    else:
        out["state"] = night.occupancy or "waiting"
    out["all_off_confirmed"] = (out["state"] == "done" and not out["may_be_on"] and not out["on_now"])
    return out


def _as_of(night, actions, now):
    """The actions as they stand at ``now``: past 02:00 an off still owed for a
    light it has on is given up, even before the worker's next tick records it
    (unconfirmed, or blocked if the hub was refusing it). Nothing is saved."""
    if now < night.off_cutoff:
        return actions
    by_id = {a.id: a for a in actions}
    for a in actions:
        on = by_id.get(a.pair_id)
        if a.kind == A.OFF and a.state in A.PENDING and on is not None and on.state in (A.OWNED, A.UNCONFIRMED):
            a.state = A.BLOCKED if a.reason == "not_allowed" else A.UNCONFIRMED
            a.done_at = a.done_at or night.off_cutoff
    return actions


def _after_unconfirmed(off, actions):
    """An off that follows a start that never confirmed: that start is the one
    shown as maybe on, so the light isn't listed twice."""
    return any(a.id == off.pair_id and a.state == A.UNCONFIRMED for a in actions)


def _warned(now):
    """With the zone lost: the last night if it left a light that may still be
    on (an off that never confirmed, or a start that didn't), so the warning
    stays after that night finished."""
    night = (NightPlan.objects.filter(evening__gte=(now - timedelta(days=2)).date())
             .order_by("-evening").first())
    if night is None:
        return None
    bad = night.actions.filter(kind=A.OFF, state__in=OFF_UNRESOLVED).exists() or night.actions.filter(
        kind=A.ON, state=A.UNCONFIRMED).exists()
    return night if bad else None


# Starts that reached their light (or may have).
ACTED = (A.ATTEMPTING, A.OWNED, A.DONE, A.RELEASED, A.RELINQUISHED, A.UNCONFIRMED)


def _fill(out, night, actions):
    off_of = {a.pair_id: a for a in actions if a.kind == A.OFF and a.pair_id}

    def still_owned(on):
        """Owned, and its off can still happen (not given up at 02:00)."""
        off = off_of.get(on.id)
        return on.state == A.OWNED and (off is None or off.state not in OFF_UNRESOLVED)

    by_slot = {}
    for a in actions:
        by_slot.setdefault(a.slot, []).append(a)
    for sid, acts in sorted(by_slot.items(), key=lambda kv: min(a.due for a in kv[1])):
        ons = [a for a in acts if a.kind == A.ON]
        offs = {a.entity_id: a for a in acts if a.kind == A.OFF}
        done_offs = [a.done_at for a in offs.values() if a.state == A.DONE and a.done_at]
        ended = [a.done_at for a in offs.values() if a.state in (A.DONE, A.RELINQUISHED) and a.done_at]
        out["slots"].append({
            "slot": sid, "name": acts[0].slot_name, "tag": _slot_tag(acts),
            "start": min(a.due for a in ons), "end": max(a.due for a in offs.values()),
            "off_at": max(done_offs) if done_offs else None,
            "ended_at": max(ended) if ended else None,
            "lights": [{"entity_id": a.entity_id, "pct": a.pct, "state": a.state, "reason": a.reason,
                        "at": a.done_at,
                        "off_state": getattr(offs.get(a.entity_id), "state", None),
                        "off_reason": getattr(offs.get(a.entity_id), "reason", "")}
                       for a in ons],
        })
    for a in actions:
        if a.kind == A.ON and still_owned(a):
            out["on_now"].append({"entity_id": a.entity_id, "pct": a.pct, "slot": a.slot})
        if a.kind == A.ON and a.state == A.UNCONFIRMED and getattr(off_of.get(a.id), "state", None) not in (
                A.DONE, A.RELINQUISHED):
            # (A start that never confirmed whose off then confirmed is off; one
            # changed by hand is left as it is, which the card says separately.)
            off = off_of.get(a.id)
            out["may_be_on"].append({"entity_id": a.entity_id, "slot": a.slot, "why": "start_unconfirmed",
                                     "off_state": getattr(off, "state", None),
                                     "off_reason": getattr(off, "reason", "")})
        if a.kind == A.OFF and a.state in (A.UNCONFIRMED, A.BLOCKED) and not _after_unconfirmed(a, actions):
            out["may_be_on"].append({"entity_id": a.entity_id, "slot": a.slot, "why": a.state})
        if a.kind == A.OFF and a.state == A.RETRY and a.reason == "not_allowed":
            out["blocked_offs"].append({"entity_id": a.entity_id, "slot": a.slot})
    # A light counts as off only if the routine's last action on it was an off
    # that's confirmed: not a light a later slot still has on, let go of (changed
    # by hand, or the lodge opened) or couldn't confirm.
    last = {}
    for a in sorted((a for a in actions if a.kind == A.ON and a.state in ACTED), key=lambda a: (a.due, a.id)):
        last[a.entity_id] = a
    last_offs = [off_of.get(on.id) for on in last.values()]
    last_offs = [off for off in last_offs if off is not None and off.state == A.DONE]
    off_lights = {off.entity_id for off in last_offs}
    offs_done = [off.done_at for off in last_offs if off.done_at]
    out.update(evening=night.evening.isoformat(), relinquished=dict(night.relinquished),
               ha_down_since=night.ha_down_since, occupancy=night.occupancy or None,
               occupancy_since=night.occupancy_since, off_cutoff=night.off_cutoff,
               # Lights it turned off and confirmed off (not ones it let go of).
               lights_used=len(off_lights),
               last_off_at=max(offs_done) if offs_done else None,
               owned_count=len({a.entity_id for a in actions if a.kind == A.ON and still_owned(a)}),
               wrote=any(a.kind == A.ON and a.state in (A.OWNED, A.DONE, A.RELEASED, A.RELINQUISHED,
                                                         A.UNCONFIRMED) for a in actions))
