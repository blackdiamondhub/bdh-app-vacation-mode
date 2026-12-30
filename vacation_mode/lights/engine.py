"""Runs the evening lights: makes each evening's plan and carries it out.

:func:`tick` is called by the worker about every half minute (and directly by
tests). Everything it decides is saved before and after each write, so a
restart picks up where it left off without replaying a start:

* A start is saved as ``attempting`` before it's sent. :func:`recover` turns
  one left over from a restart into ``unconfirmed`` (the light may be on), and
  it's never sent again or claimed.
* The routine owns a light only once it read back what it asked for, and keeps
  what it set as read back (the fingerprint: on, and the brightness if it set
  one). Before turning a light off it reads it again. Only values count
  (:func:`house.changed`): off when it should be on, or a different brightness,
  means someone changed it, and it's left alone for the rest of the evening.
  Timestamps never count, so an HA restart doesn't take a light from it.
* Starts happen only while the lodge is away (``input_select.bdl_occupancy``,
  with the away flag agreeing), after dark, before 01:00 and within a few
  minutes of their time: a missed start is never made up later.
* Turning off what it owns goes on while paused, at Preheat and after the
  feature is turned off, and is retried until 02:00. At Home it lets go of
  everything without a write.
"""
import logging
from datetime import timedelta

from django.db import transaction

from .. import config
from ..models import LightsConfig, NightPlan, PlanAction
from . import clock, house, plan

log = logging.getLogger(__name__)

START_GRACE = timedelta(minutes=5)
RETRY_AFTER = timedelta(seconds=60)
DEAD = house.DEAD

A = PlanAction


def builtin_backend():
    """The feature needs the bdl_modes backend, which keeps the select right;
    the built-in steps only set the away flag (see the README)."""
    return not (config.modes_url() or "").strip()


# --- the plan ---------------------------------------------------------------------

def make_plan(evening, tz, slots):
    """Save the plan for ``evening`` from ``slots`` (valid) and return it."""
    cutoff = clock.start_cutoff(evening, tz)
    with transaction.atomic():
        night = NightPlan.objects.create(evening=evening, zone=tz.key, slots=slots,
                                         start_cutoff=cutoff, off_cutoff=clock.off_cutoff(evening, tz))
        for item in plan.generate(slots, evening, tz):
            for li in item["lights"]:
                eid = li["entity_id"]
                on = A.objects.create(
                    night=night, action_id=f"{item['slot']}:on:{eid}", slot=item["slot"],
                    slot_name=item["name"], entity_id=eid, kind=A.ON, pct=li.get("pct"),
                    due=item["start"], expires=min(item["start"] + START_GRACE, cutoff))
                A.objects.create(
                    night=night, action_id=f"{item['slot']}:off:{eid}", slot=item["slot"],
                    slot_name=item["name"], entity_id=eid, kind=A.OFF, pct=None, pair=on,
                    due=item["end"], expires=night.off_cutoff)
    return night


def ensure_plan(now, tz, cfg):
    """Tonight's plan: the saved one, else a new one if the feature is on, the
    plan is valid and it isn't past 01:00. None otherwise."""
    evening = clock.evening_of(now, tz)
    night = NightPlan.objects.filter(evening=evening).first()
    if night or not cfg.enabled or now >= clock.start_cutoff(evening, tz):
        return night
    problems = plan.validate(cfg.slots)
    if problems:
        log.warning("presence lighting: the saved plan has %d problem(s); no plan tonight", len(problems))
        return None
    night = make_plan(evening, tz, cfg.slots)
    log.info("presence lighting: planned %s (%d actions)", evening, night.actions.count())
    return night


# --- one tick ----------------------------------------------------------------------

def recover():
    """After a restart: a start that was being sent is unconfirmed (never resent,
    never owned); an off that was being sent is tried again after a fresh read."""
    n = 0
    for a in A.objects.filter(state=A.ATTEMPTING, night__finished=False).select_related("partner"):
        if a.kind == A.ON:
            a.state, a.reason = A.UNCONFIRMED, "restarted"
            a.save(update_fields=["state", "reason"])
            off = getattr(a, "partner", None)
            if off is not None and off.state in A.PENDING:
                _end(off, A.NOT_NEEDED, "start_unconfirmed")
        else:
            a.state, a.reason = A.RETRY, "restarted"
            a.save(update_fields=["state", "reason"])
        n += 1
    return n


def tick(now=None):
    """Do whatever is due. Returns a short dict of what it saw (for logs/tests)."""
    now = now or clock.now()
    cfg = LightsConfig.get()
    out = {"tz": None, "occupancy": None, "night": None}
    try:
        tz = clock.zone()
    except clock.TzError as exc:
        tz = None
        out["tz"] = exc.reason
    if tz is not None:
        night = ensure_plan(now, tz, cfg)
        out["night"] = night.evening.isoformat() if night else None
    for night in NightPlan.objects.filter(finished=False).order_by("evening"):
        out["occupancy"] = _run_night(night, now, cfg)
    return out


def _pending(night):
    return night.actions.filter(state__in=A.PENDING)


def _run_night(night, now, cfg):
    _expire(night, now)
    pending = list(_pending(night))
    if not pending:
        _finish_if_done(night, now)
        return None
    ids = {house.OCCUPANCY, house.AWAY_FLAG, house.SUN} | {a.entity_id for a in pending}
    try:
        states = house.read(ids)
    except house.HADown as exc:
        if night.ha_down_since is None:
            night.ha_down_since = now
            night.save(update_fields=["ha_down_since"])
            log.warning("presence lighting: Home Assistant isn't answering: %s", exc)
        return "ha_down"
    # With the built-in steps nothing keeps the select right, so nothing new
    # turns on; anything it still owns (the backend changed tonight) still goes off.
    occ = "builtin" if builtin_backend() else house.occupancy(states)
    if night.ha_down_since is not None:
        night.ha_down_since = None
        night.save(update_fields=["ha_down_since"])
    if occ != night.occupancy:
        _transition(night, occ, now)
    allowed = _Lazy(house.approved)
    for a in night.actions.filter(state__in=A.PENDING, due__lte=now).order_by("due", "kind", "id"):
        if a.kind == A.ON:
            _start(night, a, now, cfg, occ, states, allowed)
        elif a.next_try is None or a.next_try <= now:
            _stop(night, a, now, occ, states)
    _finish_if_done(night, now)
    return occ


class _Lazy:
    def __init__(self, fn):
        self.fn, self.done, self.value = fn, False, None

    def __call__(self):
        if not self.done:
            self.value, self.done = self.fn(), True
        return self.value


def _end(a, state, reason="", now=None):
    a.state, a.reason = state, reason
    fields = ["state", "reason"]
    if now is not None:
        a.done_at = now
        fields.append("done_at")
    a.save(update_fields=fields)


def _expire(night, now):
    """Starts that missed their few minutes expire (never made up later); offs
    still owed after 02:00 are unconfirmed."""
    for a in _pending(night).filter(kind=A.ON, expires__lt=now):
        _end(a, A.EXPIRED, a.reason or "missed")
        off = getattr(a, "partner", None)
        if off is not None and off.state in A.PENDING:
            _end(off, A.NOT_NEEDED, "start_missed")
    if now >= night.off_cutoff:
        for a in _pending(night).filter(kind=A.OFF):
            on = a.pair
            if on is not None and on.state == A.OWNED:
                _end(a, A.UNCONFIRMED, "deadline", now)
            else:
                _end(a, A.NOT_NEEDED, "")


def _finish_if_done(night, now):
    if now >= night.start_cutoff and not night.actions.filter(state__in=A.PENDING + (A.ATTEMPTING,)).exists():
        night.finished = True
        night.save(update_fields=["finished"])


def _transition(night, occ, now):
    old = night.occupancy
    log.info("presence lighting: occupancy %s -> %s", old or "(first reading)", occ)
    night.occupancy, night.occupancy_since = occ, now
    night.save(update_fields=["occupancy", "occupancy_since"])
    owned_offs = night.actions.filter(kind=A.OFF, state__in=A.PENDING, pair__state=A.OWNED)
    if occ == "home":
        # People are there: let go of everything, no writes.
        for off in owned_offs.select_related("pair"):
            _end(off.pair, A.RELEASED, "home")
            _end(off, A.RELEASED, "home")
    elif occ == "preheat":
        # The house is still empty and getting ready: turn off what it has on now.
        owned_offs.filter(due__gt=now).update(due=now)


def _start(night, a, now, cfg, occ, states, allowed):
    if now > a.expires:
        return _end(a, A.EXPIRED, "missed")
    off = getattr(a, "partner", None)

    def no(state, reason):
        _end(a, state, reason)
        if off is not None and off.state in A.PENDING:
            _end(off, A.NOT_NEEDED, reason)

    if not cfg.enabled:
        return no(A.CANCELLED, "turned_off")
    if occ != "away":
        return no(A.CANCELLED, occ)
    if a.entity_id in night.relinquished:
        return no(A.LEFT_ALONE, "changed")
    sun = house.sun_down(states)
    if sun is None:
        return no(A.SKIPPED, "sun_unknown")
    if not sun:
        return no(A.SKIPPED, "still_light")
    ok = allowed()
    if ok is None:
        # The hub can't say which lights are allowed right now: wait (it
        # expires after a few minutes rather than going late).
        if a.reason != "grants_unknown":
            a.reason = "grants_unknown"
            a.save(update_fields=["reason"])
        return None
    if a.entity_id not in ok:
        return no(A.FAILED, "not_allowed")
    st = states.get(a.entity_id)
    if st is None or st.get("state") in DEAD:
        return no(A.FAILED, "unavailable")
    if house.is_group(st):
        return no(A.FAILED, "group")
    if st.get("state") != "off":
        return no(A.LEFT_ALONE, "already_on")
    dim = house.dimmable(st)
    data = {"brightness_pct": a.pct} if (a.pct and dim) else None
    a.state, a.attempted_at, a.tries = A.ATTEMPTING, now, a.tries + 1
    a.save(update_fields=["state", "attempted_at", "tries"])
    outcome, err = house.call("turn_on", a.entity_id, data)
    if outcome == "denied":
        a.last_error = (err or "")[:200]
        a.save(update_fields=["last_error"])
        return no(A.FAILED, "not_allowed")
    if outcome != "ok":
        a.last_error = (err or "")[:200]
        a.save(update_fields=["last_error"])
        return no(A.UNCONFIRMED, "no_reply")
    back = house.read_back(a.entity_id, lambda s: house.matches_on(s, a.pct, dim))
    if back is None or not house.matches_on(back, a.pct, dim):
        return no(A.UNCONFIRMED, "not_confirmed")
    a.fingerprint = house.fingerprint(back, set_brightness=bool(data))
    a.state, a.reason, a.done_at = A.OWNED, "", now
    a.save(update_fields=["fingerprint", "state", "reason", "done_at"])
    return None


def _relinquish(night, on, off, now):
    night.relinquished[on.entity_id] = {"at": now.isoformat(), "slot": on.slot}
    night.save(update_fields=["relinquished"])
    _end(on, A.RELINQUISHED, "changed")
    _end(off, A.RELINQUISHED, "changed", now)


def _retry(a, now, reason, err=""):
    a.state, a.reason, a.next_try = A.RETRY, reason, now + RETRY_AFTER
    a.last_error = (err or "")[:200]
    a.save(update_fields=["state", "reason", "next_try", "last_error"])


def _stop(night, a, now, occ, states):
    on = a.pair
    if on is None or on.state != A.OWNED:
        return _end(a, A.NOT_NEEDED, "")
    if occ == "home":
        _end(on, A.RELEASED, "home")
        return _end(a, A.RELEASED, "home")
    st = (states or {}).get(a.entity_id)
    if st is None or st.get("state") in DEAD:
        # Can't see it: keep ownership and look again shortly (until 02:00).
        return _retry(a, now, "unreadable")
    if st.get("state") == "off" and a.tries:
        # Its own off went out before (a restart or a slow reply): confirmed.
        _end(on, A.DONE, "")
        return _end(a, A.DONE, "already_off", now)
    if house.changed(on.fingerprint, st):
        return _relinquish(night, on, a, now)
    a.state, a.attempted_at, a.tries = A.ATTEMPTING, now, a.tries + 1
    a.save(update_fields=["state", "attempted_at", "tries"])
    outcome, err = house.call("turn_off", a.entity_id)
    if outcome == "denied":
        a.last_error = (err or "")[:200]
        a.save(update_fields=["last_error"])
        return _end(a, A.BLOCKED, "not_allowed", now)
    if outcome != "ok":
        return _retry(a, now, "no_reply", err)
    back = house.read_back(a.entity_id, lambda s: s.get("state") == "off")
    if back is not None and back.get("state") == "off":
        _end(on, A.DONE, "")
        return _end(a, A.DONE, "", now)
    return _retry(a, now, "not_confirmed")
