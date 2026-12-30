"""What the evening lights are doing, as plain data for the status card (the
UI comes later) and for tests. Never claims a light is off unless an off was
confirmed."""
from ..models import LightsConfig, NightPlan, PlanAction
from . import clock, engine, plan

A = PlanAction

# One row per slot: the tag the card shows.
TAG_DONE, TAG_ON, TAG_PLANNED, TAG_SKIPPED, TAG_LEFT, TAG_UNCONFIRMED, TAG_WONT = (
    "done", "on_now", "planned", "skipped", "left_alone", "not_confirmed", "wont_run")


def _slot_tag(actions):
    ons = [a for a in actions if a.kind == A.ON]
    offs = [a for a in actions if a.kind == A.OFF]
    if any(a.state == A.UNCONFIRMED for a in actions) or any(a.state == A.BLOCKED for a in offs):
        return TAG_UNCONFIRMED
    if any(a.state == A.OWNED for a in ons):
        return TAG_ON
    if any(a.state in A.PENDING + (A.ATTEMPTING,) for a in ons):
        return TAG_PLANNED
    if any(a.state == A.DONE for a in ons):
        return TAG_DONE
    if any(a.state in (A.LEFT_ALONE, A.RELINQUISHED, A.RELEASED) for a in ons):
        return TAG_LEFT
    if any(a.state == A.SKIPPED for a in ons):
        return TAG_SKIPPED
    return TAG_WONT


def summary(now=None):
    """``{"enabled", "state", "evening", "zone", "slots": [...], "on_now": [...],
    "may_be_on": [...], "relinquished": {...}, "ha_down_since", "occupancy",
    "problems"}``. ``state`` is one of: tz_error, off, builtin, no_plan,
    waiting, ha_down, paused, away, preheat, home, done."""
    now = now or clock.now()
    cfg = LightsConfig.get()
    out = {"enabled": cfg.enabled, "evening": None, "zone": None, "slots": [], "on_now": [],
           "may_be_on": [], "relinquished": {}, "ha_down_since": None, "occupancy": None,
           "problems": len(plan.validate(cfg.slots))}
    try:
        tz = clock.zone()
    except clock.TzError as exc:
        out.update(state="tz_error", tz_error=exc.reason)
        return out
    out["zone"] = tz.key
    night = NightPlan.objects.filter(evening=clock.evening_of(now, tz)).first()
    if night is None:
        out["state"] = ("off" if not cfg.enabled else "builtin" if engine.builtin_backend() else "no_plan")
        return out
    actions = list(night.actions.all())
    by_slot = {}
    for a in actions:
        by_slot.setdefault(a.slot, []).append(a)
    for sid, acts in sorted(by_slot.items(), key=lambda kv: min(a.due for a in kv[1])):
        ons = [a for a in acts if a.kind == A.ON]
        offs = [a for a in acts if a.kind == A.OFF]
        out["slots"].append({
            "slot": sid, "name": acts[0].slot_name, "tag": _slot_tag(acts),
            "start": min(a.due for a in ons), "end": max(a.due for a in offs),
            "lights": [{"entity_id": a.entity_id, "pct": a.pct, "state": a.state, "reason": a.reason}
                       for a in ons],
        })
    for a in actions:
        if a.kind == A.ON and a.state == A.OWNED:
            out["on_now"].append({"entity_id": a.entity_id, "pct": a.pct, "slot": a.slot})
        if a.kind == A.ON and a.state == A.UNCONFIRMED:
            out["may_be_on"].append({"entity_id": a.entity_id, "slot": a.slot, "why": "start_unconfirmed"})
        if a.kind == A.OFF and a.state in (A.UNCONFIRMED, A.BLOCKED):
            out["may_be_on"].append({"entity_id": a.entity_id, "slot": a.slot, "why": a.state})
    out.update(evening=night.evening.isoformat(), relinquished=dict(night.relinquished),
               ha_down_since=night.ha_down_since, occupancy=night.occupancy or None)
    if night.ha_down_since:
        out["state"] = "ha_down"
    elif night.finished or not any(a.state in A.PENDING + (A.ATTEMPTING,) for a in actions):
        out["state"] = "done"
    elif not cfg.enabled:
        out["state"] = "off"
    else:
        out["state"] = night.occupancy or "waiting"
    out["all_off_confirmed"] = (out["state"] == "done" and not out["may_be_on"] and not out["on_now"])
    return out
