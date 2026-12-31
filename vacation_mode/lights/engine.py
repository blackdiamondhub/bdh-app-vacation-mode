"""Runs presence lighting: makes each evening's plan and carries it out.

:func:`tick` is called by the worker about every half minute (and directly by
tests). Everything it decides is saved before and after each write, so a
restart picks up where it left off without replaying a start:

* A start is saved as ``attempting`` before it's sent. One left in that state
  (a restart, or an error part way through a tick) becomes ``unconfirmed``
  (the light may be on): it's never sent again or claimed. An off left in that
  state is tried again after a fresh read. Every tick settles these first, so
  nothing waits for a restart.
* Right before each write it reads the lodge mode, the sun and that light again,
  and checks the time again: a slow write or confirmation earlier in the tick
  never makes a later write act on what was true a minute ago. Due offs go
  before due starts.
* The routine owns a light only once it read back what it asked for. It keeps
  the first reading after its write that shows the light on (the fingerprint:
  on, and the brightness if it set one), saved as it comes in and never
  replaced by a later reading. Before turning a light off it reads it again.
  Only values count (:func:`_could_have_left`): off when it should be on, or a
  brightness clearly different (more than about 10 %) both from that first
  reading and from what it asked for, means someone changed it, and it's left
  alone for the rest of the evening. A start that never confirmed (no reply,
  not as asked, cut short) still owes its off by the same rule (a light not
  read on since is taken as it is), and the light being off doesn't settle it
  (the start may still land): the off goes anyway, and once more in the last
  pass before 02:00.
  Timestamps never count, so an HA restart doesn't take a light from it.
* Starts happen only while the lodge is away (``input_select.bdl_occupancy``,
  with the away flag agreeing), with the mode service in use, the hub's time
  zone known, after dark, and within a few minutes of their time, never at or
  after their slot's end or 01:00. A start whose time passes while it can't run
  (Home Assistant or the broker not answering, the allowed lights unreadable,
  paused) is never made up later. What decides is whether the light was read
  before its time: a light the hub refused to read misses every start due by the
  time it's read again, even if another read or the next tick succeeds.
* The lodge being opened or starting to warm up for an arrival once the evening
  has begun cancels the rest of tonight's starts for good. Turning the routine
  off cancels them too; turning it back on brings back the ones whose time is
  still to come (never one that's already due), but only while the lodge is
  still away and nothing else ended the night (a Home or Preheat seen while it
  was off, at any time tonight including before the first slot, by the worker
  or at the switch, keeps them ended, even when that mode was already the one
  on record before it was turned off: every reading counts, not just changes).
* A tick takes no new start after :data:`TICK_BUDGET_S`; the rest goes on the
  next tick. Offs are never held back by the budget. They're confirmed together
  with one read after every write of the tick is out, waited for at most
  :data:`CONFIRM_LIMIT_S`, and checked again on the next tick if they don't show
  yet. Offs whose retry came due meanwhile go before the tick ends, so a slow
  confirmation never takes another light's last try before 02:00.
* The tick also says when the worker must wake next (``wake_at``, counted from
  when the tick ended): the next off retry, and the start of the last pass
  while any off is still owed. A read that fails fast never turns an overdue
  retry into a busy loop: it waits :data:`RETRY_AFTER`.
* The last pass (:func:`final_pass`) starts :data:`FINAL_LEAD` before 02:00 on
  its own clock: the worker runs it in a thread of its own, so a tick still
  waiting for a read or busy with its own writes never holds it up (a tick that
  finds it due runs it too, unless it's already running). Every off still owed
  goes at once, each light in its own thread, with no read first and before
  anything is saved: only a light already let go of (changed by hand, the lodge
  opened) is left out, and an extra off is fine. 02:00 is checked for each
  light right before its write, and the call itself ends by 02:00 (and after
  :data:`FINAL_IO_LIMIT_S`). An off counts as sent only when the hub says it
  went: one refused, failed or not answered in time is sent again
  (:data:`FINAL_AGAIN_S` later) until 02:00, and after 02:00 is unconfirmed
  (blocked, if the hub refused it). Each light's result is saved once its own
  write is back, so a slow save never holds up or cancels another's write.
  Ticks inside the last pass send no offs of their own.
* A light gets at most one write per tick, even when the reply to its off
  didn't come back. When one slot ends and a later one starts on the same light
  in the same tick (a retry of an earlier off included, worked out before any
  off goes), only the later slot's ON is written (no OFF, no flicker), unless
  the light was changed by hand, which lets it go as usual. The earlier slot's
  off is done as handed over only once that ON is confirmed, in the same save;
  if the ON is refused, not confirmed or a restart cuts in, the off is still
  owed and goes if the light is as either slot left it. A third slot never
  drops it while such a start could explain the light; that slot leaves the
  light alone and the off goes.
* A light shared by two slots: when the later slot reads it off and turns it
  on, the earlier slot's off is done. An off is never sent while a later slot
  owns the light.
* Turning off what it owns goes on while paused, for an arrival, with the time
  zone lost and after the routine is turned off, and is retried until 02:00,
  including while the hub refuses it (a removed pick): it's never sent while
  refused, and goes again if the pick comes back. When the lodge is opened it
  lets go of everything without a write.
"""
import logging
import queue
import threading
import time
from datetime import timedelta

from bdh_sdk.rpc import PermissionDenied
from django.db import transaction

from .. import config
from ..models import LightsConfig, NightPlan, PlanAction
from . import clock, house, plan

log = logging.getLogger(__name__)

START_GRACE = timedelta(minutes=5)
RETRY_AFTER = timedelta(seconds=60)
# A tick stops taking new starts after this long (slow writes): what's left is
# still due and goes on the next tick, half a minute later, well inside a start's
# few minutes. Offs go first and aren't held back by it.
TICK_BUDGET_S = 20
BASE_IDS = frozenset({house.OCCUPANCY, house.AWAY_FLAG, house.SUN})
# The end-of-tick confirmation of the offs gets at most this long (a reply that
# comes later is ignored, and the next tick reads the light again), so a slow
# confirmation never uses up another light's last retry before 02:00.
CONFIRM_LIMIT_S = 3.0
# The last pass before 02:00 (final_pass) starts this long before it, whatever
# the tick rhythm or a read still outstanding; in it every off still owed is
# sent, even one whose next retry would be after 02:00.
FINAL_LEAD = timedelta(seconds=15)
# In the last pass each try of a light's off is a call that ends after this
# long at most (and never after 02:00): one that hasn't answered by then wasn't
# sent, as far as the routine knows.
FINAL_IO_LIMIT_S = 4.0
# ...and an off that wasn't sent (refused, failed, no answer) is sent again
# this long after its answer (or its time limit), until 02:00.
FINAL_AGAIN_S = 1.0
# How often the last pass looks for answers and for offs newly owed.
FINAL_POLL_S = 0.2
DEAD = house.DEAD

A = PlanAction

# Starts whose off is owed: owned, or sent with an outcome not known (it may
# have come on). The off of an uncertain one goes only if the light is as it asked.
HOLDING = (A.OWNED, A.UNCONFIRMED)
# Offs still owed: to be sent, or being sent by a tick.
_OWED = A.PENDING + (A.ATTEMPTING,)

elapsed = time.monotonic  # tests replace it to make a write take a while

# Lights the hub refused to read, per night (by id): left out of the tick's
# batch read and read on their own, so one refused light can't fail everyone's read.
# Kept in memory: after a restart the first refused batch finds them again.
_unreadable = {}
# Per night, in this process only: the offs the hub said were sent in the last
# pass before 02:00 (also saved: their attempted_at is in it), and when the
# night's batch read last failed (cleared by the next one that works).
_final_seen = {}
_read_failed = {}
# One last pass at a time (the worker's own thread, or a tick that finds it due).
_final_lock = threading.Lock()


def builtin_backend():
    """The feature needs the bdl_modes backend, which keeps the select right;
    the built-in steps only set the away flag (see the README)."""
    return not (config.modes_url() or "").strip()


# --- the plan ---------------------------------------------------------------------

def make_plan(evening, tz, slots):
    """Save the plan for ``evening`` from ``slots`` (valid) and return it. A start
    expires a few minutes after its time, and never later than its slot's end
    or 01:00, so a late start can't leave a light on past its slot."""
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
                    due=item["start"], expires=min(item["start"] + START_GRACE, item["end"], cutoff))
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


# --- writes that didn't finish, and cancelling ----------------------------------------

def _partner(on):
    """The off paired with start ``on``, fresh from the database."""
    return A.objects.filter(pair=on).first()


def _settle(a, reason):
    """``a`` was being sent when something went wrong. A start may have
    happened: it's unconfirmed, never resent or owned, and its off is still owed
    (sent if the light is as the start asked). An off is tried again after a
    fresh read (ownership kept)."""
    if a.kind == A.ON:
        _end(a, A.UNCONFIRMED, reason)
    else:
        a.state, a.reason, a.next_try = A.RETRY, reason, None
        a.save(update_fields=["state", "reason", "next_try"])


def recover(reason="restarted"):
    """Settle writes left in flight: at startup (``restarted``) and at the start
    of every tick (``interrupted``; one worker, so nothing else is mid-write)."""
    n = 0
    for a in A.objects.filter(state=A.ATTEMPTING, night__finished=False):
        _settle(a, reason)
        n += 1
    return n


def cancel_starts(reason, nights=None, now=None):
    """End every start still to come. Offs for lights it has on now stay. Only
    starts cancelled by turning the routine off can come back (:func:`revive_starts`)."""
    now = now or clock.now()
    qs = A.objects.filter(kind=A.ON, state__in=A.PENDING, night__finished=False)
    if nights is not None:
        qs = qs.filter(night__in=nights)
    n = 0
    for a in qs:
        _end(a, A.CANCELLED, reason, now)
        off = _partner(a)
        if off is not None and off.state in A.PENDING:
            _end(off, A.NOT_NEEDED, reason)
        n += 1
    return n


def _revivable(night, now):
    return night.actions.filter(kind=A.ON, state=A.CANCELLED, reason="turned_off", due__gt=now)


def revive_starts(now=None, occupancy=None):
    """Turned back on: tonight's starts cancelled by turning it off come back if
    their time is still to come and the lodge is still away (``occupancy``, read
    just now; None when it couldn't be read, and then nothing comes back). Starts
    already due, or ended any other way (the lodge opened or warmed up for an
    arrival while it was off, missed, done), stay ended."""
    now = now or clock.now()
    n = 0
    for night in NightPlan.objects.filter(finished=False):
        if occupancy is not None:
            if occupancy != night.occupancy:
                _transition(night, occupancy, now)
            _observe(night, occupancy, now)  # a Home or Preheat now ends the night's starts
    if occupancy != "away":
        return 0
    qs = A.objects.filter(kind=A.ON, state=A.CANCELLED, reason="turned_off", night__finished=False,
                          due__gt=now).select_related("night")
    for a in qs:
        if now >= a.night.start_cutoff or a.night.occupancy != "away":
            continue
        off = _partner(a)
        a.state, a.reason, a.done_at = A.PLANNED, "", None
        a.save(update_fields=["state", "reason", "done_at"])
        if off is not None and off.state == A.NOT_NEEDED and off.reason == "turned_off":
            off.state, off.reason = A.PLANNED, ""
            off.save(update_fields=["state", "reason"])
        n += 1
    return n


# --- one tick ----------------------------------------------------------------------

def tick(now=None):
    """Do whatever is due. Returns a short dict of what it saw (for logs/tests).
    ``now`` is when the tick started; time spent in the tick is added to it."""
    start, t0 = now or clock.now(), elapsed()

    def clock_now():
        return start + timedelta(seconds=max(0.0, elapsed() - t0))

    # The last pass before 02:00 first, if it's due and not running already:
    # nothing saved before it (settling interrupted writes, the plan) holds up
    # its offs. (It sends to offs left mid-write too.)
    for night in NightPlan.objects.filter(finished=False).order_by("evening"):
        _final_if_due(night, clock_now)
    n = recover("interrupted")
    if n:
        log.warning("presence lighting: %d write(s) were interrupted", n)
    cfg = LightsConfig.get()
    out = {"tz": None, "occupancy": None, "night": None}
    if not cfg.enabled and not NightPlan.objects.filter(finished=False).exists():
        # Off with nothing left to clean up: no hub or Home Assistant calls at all,
        # so an idle app stays idle (its trust window can lapse).
        return out
    try:
        tz = clock.zone()
    except clock.TzError as exc:
        tz = None
        out["tz"] = exc.reason
    if tz is not None:
        night = ensure_plan(start, tz, cfg)
        out["night"] = night.evening.isoformat() if night else None
    def over():
        return elapsed() - t0 > TICK_BUDGET_S

    for night in NightPlan.objects.filter(finished=False).order_by("evening"):
        out["occupancy"] = _run_night(night, clock_now, tz is not None, over)
    out["at"] = clock_now()  # when the tick ended: the worker's wait counts from here
    out["wake_at"] = wake_at(out["at"])
    return out


def wake_at(now):
    """When the worker must run next, if sooner than its usual half minute.

    * An off still owed: its next retry; but one already overdue whose night's
      read just failed waits :data:`RETRY_AFTER` from that failure (never a busy
      loop), and never past the start of the last pass (:data:`FINAL_LEAD`
      before 02:00).
    * Nothing once the last pass has begun: the worker's own thread runs it
      (:func:`final_at`), retrying until 02:00, and a tick runs it too if it's
      free, so the tick's wake never has to.

    None when nothing needs an early wake."""
    soon = []
    offs = A.objects.filter(kind=A.OFF, state__in=A.PENDING, pair__state__in=HOLDING,
                            night__finished=False).select_related("night")
    for a in offs:
        cutoff = a.night.off_cutoff
        if now >= cutoff or _final_sent(a.night, a):
            continue
        final = cutoff - FINAL_LEAD
        failed = _read_failed.get(a.night_id)
        if now >= final:
            continue
        when = max(a.due, a.next_try or a.due)
        if failed is not None and when <= failed:
            when = failed + RETRY_AFTER
        soon.append(min(when, final))
    return min(soon) if soon else None


def _pending(night):
    return night.actions.filter(state__in=A.PENDING)


class _Lazy:
    def __init__(self, fn):
        self.fn, self.done, self.value = fn, False, None

    def __call__(self):
        if not self.done:
            self.value, self.done = self.fn(), True
        return self.value


class _Tick:
    """What one night's tick shares: the clock, the zone check, the allowed lights."""

    def __init__(self, night, now, tz_ok):
        self.night, self.now, self.tz_ok = night, now, tz_ok
        self.allowed_on = _Lazy(house.approved)
        self.allowed_off = _Lazy(lambda: house.allowed("turn_off"))
        self.sent = []  # offs sent this tick, confirmed once every write is out
        self.written = set()  # lights written this tick (at most one write each)
        self.handover = set()  # lights a later slot takes over this tick (its ON only)

    def final(self):
        """In the last pass before 02:00 (every off still owed is tried)."""
        return self.now() >= self.night.off_cutoff - FINAL_LEAD


def _run_night(night, clock_now, tz_ok, over=lambda: False):
    now = clock_now()
    _expire(night, now)
    pending = list(_pending(night))
    if not pending:
        if _revivable(night, now).exists():
            # Turned off with slots still to come tonight (before the first one
            # too): keep watching the lodge mode, so a Home or Preheat while it's
            # off means they don't come back when it's turned on again.
            try:
                _see(night, house.read(BASE_IDS), now)
            except (house.HADown, PermissionDenied) as exc:
                log.info("presence lighting: couldn't read the lodge mode: %s", exc)
        _finish_if_done(night, now)
        return night.occupancy or None
    lights = {a.entity_id for a in pending}
    # The last pass before 02:00, if it's due and not running already (the
    # worker's own thread runs it on time even while a tick is busy): every off
    # still owed goes first, all at once, with no read before it.
    _final_if_due(night, clock_now)
    refused = _unreadable.setdefault(night.pk, set())
    batch = lights - refused
    try:
        states = house.read(set(BASE_IDS) | batch)
    except house.HADown as exc:
        # The time the failure was seen: a start that came due while the read
        # was hanging is missed too.
        _read_failed[night.pk] = clock_now()
        _down(night, clock_now(), exc)
        return "ha_down"
    except PermissionDenied:
        # The hub refuses the whole read when one light can't be read. None of
        # these lights was read, so every start that came due by the time the
        # refusal came back is missed (a later read never makes it up). Then
        # read the lodge mode and the sun alone, and each light on its own
        # (after the offs, so the probes never hold up cleanup).
        _miss(night, clock_now(), "read_denied", entity_ids=batch)
        refused |= batch
        try:
            states = house.read(BASE_IDS)
        except house.HADown as exc:
            _read_failed[night.pk] = clock_now()
            _down(night, clock_now(), exc)
            return "ha_down"
        except PermissionDenied as exc:
            log.warning("presence lighting: the hub refused reading the lodge mode: %s", exc)
            _read_failed[night.pk] = clock_now()
            _miss(night, clock_now(), "read_denied")
            return "read_denied"
    _read_failed.pop(night.pk, None)
    _see(night, states, now)
    _observe_starts(night, states)
    t = _Tick(night, clock_now, tz_ok)
    t.handover = _handovers(night, now)
    # A read that took this tick into the last pass: that pass goes now.
    _final_if_due(night, clock_now)
    # Offs first, none held back by the tick budget (each is read again right
    # before it), so a slow call never pushes one past 02:00. (In the last pass
    # the tick sends none: final_pass does.)
    _offs(t, now)
    for eid in sorted(refused & lights):
        asked = clock_now()
        try:
            house.read({eid})
        except (house.HADown, PermissionDenied):
            # Still not readable: its starts that came due by now are missed.
            _miss(night, clock_now(), "read_denied", entity_ids={eid})
        else:
            # Readable again. A start that came due since its last read failed
            # wasn't read in time, so it's missed too; later ones run as usual.
            _miss(night, asked, "read_denied", entity_ids={eid})
            refused.discard(eid)
    starts = list(night.actions.filter(kind=A.ON, state__in=A.PENDING, due__lte=now))
    starts.sort(key=lambda a: (a.due, a.id))
    for a in starts:
        if over():
            log.warning("presence lighting: a slow tick; the rest goes on the next one")
            break
        _one(t, a)
    if t.final():
        # Offs the last pass sent that didn't show off yet: confirmed with the rest.
        t.sent += [a for a in _pending(night).filter(kind=A.OFF, reason="not_confirmed")
                   if _final_sent(night, a)]
    _confirm_offs(night, t.sent, clock_now())
    # Offs whose retry came due while this tick was busy go now, not a tick later.
    first = [a.pk for a in t.sent]
    t.sent, t.handover = [], set()
    _offs(t, clock_now(), skip=set(first))
    _confirm_offs(night, t.sent, clock_now())
    # A tick that ran into the last pass: it goes now if it hasn't yet.
    _final_if_due(night, clock_now)
    _finish_if_done(night, clock_now())
    return night.occupancy


def _handovers(night, now):
    """Lights with a slot ending and a later slot starting in this tick, worked
    out before any off goes (a retry of an earlier off that didn't take effect
    too). Each light gets one write a tick, so its end state is written: the
    later slot's ON, no OFF (no flicker). The OFF is held back for the start; if
    the start doesn't take it over, the OFF goes in the tick's second sweep."""
    offs = night.actions.filter(kind=A.OFF, state__in=A.PENDING, due__lte=now,
                                pair__state=A.OWNED).select_related("pair")
    starts = night.actions.filter(kind=A.ON, state__in=A.PENDING, due__lte=now)
    return {off.entity_id for off in offs
            if any(s.entity_id == off.entity_id and s.due > off.pair.due for s in starts)}


def _one(t, a):
    a.refresh_from_db()
    if a.state not in A.PENDING:
        return
    if a.kind == A.OFF:
        if t.final():
            return  # the last pass (final_pass) sends every off still owed
        if a.next_try is not None and a.next_try > t.now():
            return
        if a.entity_id in t.handover:
            return  # a later slot's start on this light goes instead (one write)
    try:
        (_stop if a.kind == A.OFF else _start)(t, a)
    except Exception:  # noqa: BLE001 - settle it now, not at the next restart
        log.exception("presence lighting: %s failed", a.action_id)
        a.refresh_from_db()
        if a.state == A.ATTEMPTING:
            _settle(a, "interrupted")


def _offs(t, now, skip=()):
    """Every off due by ``now`` whose retry time has come."""
    offs = [a for a in t.night.actions.filter(kind=A.OFF, state__in=A.PENDING, due__lte=now)
            if a.pk not in skip]
    offs.sort(key=lambda a: (a.due, a.id))
    for a in offs:
        _one(t, a)


def _confirm_offs(night, sent, now):
    """Confirm the offs sent this tick with one read, after every other write in
    the tick went out, so a slow reply holds nothing up. Lights that don't show
    off yet are looked at again on the next tick."""
    if not sent:
        return
    try:
        states = _read_within({a.entity_id for a in sent}, CONFIRM_LIMIT_S)
    except (house.HADown, PermissionDenied) as exc:
        log.info("presence lighting: couldn't confirm %d off(s) yet: %s", len(sent), exc)
        return
    for a in sent:
        a.refresh_from_db()
        if a.state != A.RETRY or a.reason != "not_confirmed":
            continue
        if (states.get(a.entity_id) or {}).get("state") == "off":
            on = A.objects.filter(pk=a.pair_id).first()
            if on is not None and on.state == A.UNCONFIRMED and not _final_sent(night, a):
                # Its start never confirmed and may still land: one more off
                # in the last pass before 02:00 (see _stop).
                _until_final(night, a, now)
                continue
            if on is not None and on.state == A.OWNED:
                _end(on, A.DONE, "")
            _end(a, A.DONE, "", a.attempted_at)  # (an uncertain start stays unconfirmed)


def _final_sent(night, a):
    """The hub said ``a``'s off was sent in the last pass before 02:00 (only that
    pass sends in it, and it saves ``attempted_at`` only then)."""
    if a.pk in _final_seen.get(night.pk, ()):
        return True
    at = a.attempted_at
    return at is not None and night.off_cutoff - FINAL_LEAD <= at < night.off_cutoff


def _until_final(night, a, now):
    """An off that went out after a start that never confirmed, with the light
    off: owed again in the last pass before 02:00, in case that start lands late."""
    final = night.off_cutoff - FINAL_LEAD
    return _retry(a, now, "until_final", after=max(timedelta(0), final - now))


def final_at(now):
    """When the last pass before 02:00 is due: the start of the earliest one
    with an off still owed that the hub hasn't said was sent in it (at or before
    ``now``: due now), or None. The worker's own thread runs it then
    (:func:`final_pass`), whatever a tick is doing."""
    soon = None
    offs = A.objects.filter(kind=A.OFF, state__in=_OWED, pair__state__in=HOLDING,
                            night__finished=False).select_related("night")
    for a in offs:
        if now >= a.night.off_cutoff or _final_sent(a.night, a):
            continue
        when = a.night.off_cutoff - FINAL_LEAD
        soon = when if soon is None else min(soon, when)
    return soon


def final_pass(now=None):
    """The last pass before 02:00 for every night it's due in. The worker runs
    it in a thread of its own, so a tick still waiting for a read or busy with
    its own writes never holds it up. False when one is running already."""
    start, t0 = now or clock.now(), elapsed()

    def clock_now():
        return start + timedelta(seconds=max(0.0, elapsed() - t0))

    if not _final_lock.acquire(blocking=False):
        return False
    try:
        for night in NightPlan.objects.filter(finished=False).order_by("evening"):
            if night.off_cutoff - FINAL_LEAD <= clock_now() < night.off_cutoff:
                _final_night(night, clock_now)
    finally:
        _final_lock.release()
    return True


def _final_if_due(night, clock_now):
    """A tick that finds the last pass due runs it, unless it's running already."""
    if not night.off_cutoff - FINAL_LEAD <= clock_now() < night.off_cutoff:
        return
    if not _final_lock.acquire(blocking=False):
        return
    try:
        _final_night(night, clock_now)
    finally:
        _final_lock.release()


def _final_owed(night):
    """Offs still owed that the hub hasn't said were sent in the last pass, by
    light (their ids). Only a light let go of (changed by hand, the lodge opened)
    isn't owed any more; one whose slot hasn't ended yet is owed by 02:00 too,
    and one a tick is sending right now goes anyway (an extra off is fine)."""
    by_light = {}
    for a in night.actions.filter(kind=A.OFF, state__in=_OWED,
                                  pair__state__in=HOLDING).order_by("due", "id"):
        if not _final_sent(night, a):
            by_light.setdefault(a.entity_id, []).append(a.pk)
    return by_light


def _final_night(night, clock_now):
    """The last pass for ``night``. Every off still owed goes at once, each light
    in its own thread, with no read first and nothing saved first. 02:00 is
    checked for each light right before its write, and the call itself ends by
    02:00 and after :data:`FINAL_IO_LIMIT_S`. Only an answer from the hub that it
    was sent counts: a light refused, failed or not answered in time is sent
    again :data:`FINAL_AGAIN_S` later, until 02:00. Each light's result is saved
    once its own answer is back (:func:`_final_saved`), so no light's write waits
    for a save or for another light. Then the sent ones are confirmed with one read."""
    cutoff = night.off_cutoff
    # Real time as well as the clock: the pass never outlasts 02:00.
    until = time.monotonic() + max(0.0, (cutoff - clock_now()).total_seconds())

    def left():
        return min((cutoff - clock_now()).total_seconds(), until - time.monotonic())

    answers = queue.Queue()

    def send(eid):
        room = left()
        if room <= 0:
            answers.put((eid, "late", "", None))  # 02:00 came: not sent
            return
        at = clock_now()
        try:
            outcome, err = house.call("turn_off", eid,
                                      deadline=time.monotonic() + min(room, FINAL_IO_LIMIT_S))
        except Exception as exc:  # noqa: BLE001 - not known to be sent: it goes again
            outcome, err = "unknown", str(exc)
        answers.put((eid, outcome, err, at))

    busy, again, sent = {}, {}, []
    while True:
        owed = _final_owed(night) if left() > 0 else {}
        for eid, pks in owed.items():
            if eid not in busy and again.get(eid, 0.0) <= time.monotonic():
                busy[eid] = pks
                threading.Thread(target=send, args=(eid,), name="presence-lighting-final-off",
                                 daemon=True).start()
        if not busy and not owed:
            break
        if time.monotonic() > until + FINAL_IO_LIMIT_S:
            break  # a call past its own limit: not counted as sent
        try:
            eid, outcome, err, at = answers.get(timeout=FINAL_POLL_S)
        except queue.Empty:
            continue
        pks = busy.pop(eid)
        if outcome != "ok":
            again[eid] = time.monotonic() + FINAL_AGAIN_S
        sent += _final_saved(night, pks, outcome, err, at, clock_now())
    _confirm_offs(night, sent, clock_now())


def _final_saved(night, pks, outcome, err, at, now):
    """Save what a light's off in the last pass came to. Sent (the hub said so):
    done in this pass, and confirmed with a read. Refused, failed or no answer in
    time: not sent, so still owed (after 02:00 it's unconfirmed, or blocked if
    refused). Offs settled meanwhile (let go of, seen off) are left as they are.
    Returns the sent ones."""
    if outcome == "late":
        return []
    seen = _final_seen.setdefault(night.pk, set())
    done = []
    for pk in pks:
        if outcome == "ok":
            seen.add(pk)  # (in memory first: nothing sends it again in this pass)
        a = A.objects.filter(pk=pk).first()
        if a is None or a.state not in _OWED:
            continue
        a.state, a.next_try = A.RETRY, now
        fields = ["state", "reason", "next_try", "last_error"]
        if outcome == "ok":
            a.reason, a.last_error = "not_confirmed", ""
            a.attempted_at, a.tries = at, a.tries + 1
            fields += ["attempted_at", "tries"]
            done.append(a)
        elif outcome == "denied":
            a.reason, a.last_error = "not_allowed", (err or "")[:200]
        else:
            a.reason, a.last_error = "no_reply", (err or "")[:200]
            a.tries += 1  # (it may have gone out)
            fields.append("tries")
        a.save(update_fields=fields)
    return done


_confirming = []  # a confirmation read still waiting for its reply (at most one)


def _read_within(ids, limit):
    """:func:`house.read` that gives up waiting after ``limit`` seconds (HADown).
    A reply that comes later is dropped. While one is still outstanding no other
    is started, so slow replies never pile up."""
    if _confirming and _confirming[0].is_alive():
        raise house.HADown("an earlier confirmation hasn't answered yet")
    _confirming.clear()
    box = {}

    def run():
        try:
            box["states"] = house.read(ids)
        except BaseException as exc:  # noqa: BLE001 - handed back to the caller
            box["error"] = exc

    th = threading.Thread(target=run, name="presence-lighting-confirm", daemon=True)
    _confirming.append(th)
    th.start()
    th.join(limit)
    if th.is_alive():
        raise house.HADown(f"no reply within {limit:g} s")
    _confirming.clear()
    if "error" in box:
        raise box["error"]
    return box["states"]


def _see(night, states, now):
    """A read came back: Home Assistant is answering; apply a lodge mode change."""
    occ = house.occupancy(states)
    if night.ha_down_since is not None:
        night.ha_down_since = None
        night.save(update_fields=["ha_down_since"])
    if occ != night.occupancy:
        _transition(night, occ, now)
    _observe(night, occ, now)


def _end(a, state, reason="", now=None):
    a.state, a.reason = state, reason
    fields = ["state", "reason"]
    if now is not None:
        a.done_at = now
        fields.append("done_at")
    a.save(update_fields=fields)


def _miss(night, now, reason="missed", entity_ids=None):
    """Starts whose time came while it couldn't run (or couldn't read their
    light: ``entity_ids``) expire, never made up later."""
    qs = _pending(night).filter(kind=A.ON, due__lte=now)
    if entity_ids is not None:
        qs = qs.filter(entity_id__in=entity_ids)
    for a in qs:
        _end(a, A.EXPIRED, reason, now)
        off = _partner(a)
        if off is not None and off.state in A.PENDING:
            _end(off, A.NOT_NEEDED, "start_missed")


def _down(night, now, exc):
    if night.ha_down_since is None:
        night.ha_down_since = now
        night.save(update_fields=["ha_down_since"])
        log.warning("presence lighting: Home Assistant isn't answering: %s", exc)
    _miss(night, now)


def _give_up(a, now):
    """02:00: an off still owed is unconfirmed (blocked, if the hub refused it)."""
    if a.reason == "not_allowed":
        return _end(a, A.BLOCKED, "not_allowed", now)
    return _end(a, A.UNCONFIRMED, "deadline", now)


def _expire(night, now):
    """Starts that missed their few minutes expire; offs still owed after 02:00
    are unconfirmed."""
    for a in _pending(night).filter(kind=A.ON, expires__lte=now):
        _end(a, A.EXPIRED, a.reason or "missed")
        off = _partner(a)
        if off is not None and off.state in A.PENDING:
            _end(off, A.NOT_NEEDED, "start_missed")
    if now >= night.off_cutoff:
        for a in _pending(night).filter(kind=A.OFF).select_related("pair"):
            on = a.pair
            if on is not None and on.state in HOLDING:
                _give_up(a, now)
            else:
                _end(a, A.NOT_NEEDED, "")


def _finish_if_done(night, now):
    if now >= night.start_cutoff and not night.actions.filter(state__in=A.PENDING + (A.ATTEMPTING,)).exists():
        night.finished = True
        night.save(update_fields=["finished"])
        _unreadable.pop(night.pk, None)
        _final_seen.pop(night.pk, None)
        _read_failed.pop(night.pk, None)


def _evening_begun(night, now):
    first = night.actions.filter(kind=A.ON).order_by("due").values_list("due", flat=True).first()
    return first is not None and first <= now


def _observe(night, occ, now):
    """Every reading of the lodge mode, changed or not. A Home or Preheat seen
    while the routine is off (at any time tonight, before the first slot too,
    and even if the mode was already that before it was turned off) means its
    cancelled starts can't come back when it's turned on again."""
    if occ in ("home", "preheat"):
        for a in _revivable(night, now):
            _end(a, A.CANCELLED, occ)
            off = _partner(a)
            if off is not None and off.state == A.NOT_NEEDED and off.reason == "turned_off":
                _end(off, A.NOT_NEEDED, occ)


def _transition(night, occ, now):
    old = night.occupancy
    log.info("presence lighting: occupancy %s -> %s", old or "(first reading)", occ)
    night.occupancy, night.occupancy_since = occ, now
    night.save(update_fields=["occupancy", "occupancy_since"])
    if occ in ("home", "preheat") and old in ("away", "paused") and _evening_begun(night, now):
        # The lodge stopped being away tonight: the rest of tonight is cancelled,
        # even if it's away again later, and even if the routine is turned back
        # on (starts cancelled by turning it off can't come back any more).
        cancel_starts(occ, nights=[night])
    owned_offs = night.actions.filter(kind=A.OFF, state__in=A.PENDING, pair__state__in=HOLDING)
    if occ == "home":
        # People are there: let go of everything, no writes.
        for off in owned_offs.select_related("pair"):
            _end(off.pair, A.RELEASED, "home")
            _end(off, A.RELEASED, "home")
    elif occ == "preheat":
        # The house is still empty and getting ready: turn off what it has on now.
        owned_offs.filter(due__gt=now).update(due=now)


def _look(t, a):
    """Read the lodge mode, the sun and ``a``'s light again right before a write,
    and apply a mode change first (it may end ``a``). Raises HADown."""
    ids = {house.OCCUPANCY, house.AWAY_FLAG, house.SUN, a.entity_id}
    states = house.read(ids)
    occ = house.occupancy(states)
    if occ != t.night.occupancy:
        _transition(t.night, occ, t.now())
    _observe(t.night, occ, t.now())
    a.refresh_from_db()
    return occ, states


def _start_by(night, a, off):
    """A start must go out before this: its few minutes, its slot's end, 01:00."""
    limit = min(a.expires, night.start_cutoff)
    return min(limit, off.due) if off is not None else limit


def _start(t, a):
    night = t.night
    off = _partner(a)

    def no(state, reason):
        _end(a, state, reason)
        if off is not None and off.state in A.PENDING:
            _end(off, A.NOT_NEEDED, reason)

    if t.now() >= _start_by(night, a, off):
        return no(A.EXPIRED, a.reason or "missed")
    if not t.tz_ok:
        return no(A.CANCELLED, "tz")
    if not LightsConfig.get().enabled:
        return no(A.CANCELLED, "turned_off")
    if builtin_backend():
        return no(A.CANCELLED, "builtin")
    if a.entity_id in night.relinquished:
        return no(A.LEFT_ALONE, "changed")
    ok = t.allowed_on()
    if ok is None:
        # The hub can't say which lights are allowed: this start is missed.
        return no(A.EXPIRED, "grants_unknown")
    if a.entity_id not in ok:
        return no(A.FAILED, "not_allowed")
    try:
        occ, states = _look(t, a)
    except house.HADown as exc:
        return _down(night, t.now(), exc)
    except PermissionDenied:
        # The hub won't let it read this light: it can't check it, so no start.
        return no(A.EXPIRED, "read_denied")
    if a.state not in A.PENDING:
        return None  # the mode change cancelled it
    if occ != "away":
        return no(A.CANCELLED, occ)
    sun = house.sun_down(states)
    if sun is None:
        return no(A.SKIPPED, "sun_unknown")
    if not sun:
        return no(A.SKIPPED, "still_light")
    st = states.get(a.entity_id)
    if st is None or st.get("state") in DEAD:
        return no(A.FAILED, "unavailable")
    if house.is_group(st):
        return no(A.FAILED, "group")
    prev = _taking_over(night, a)
    if prev is not None and st.get("state") == "off" and prev[1].tries:
        prev = None  # the earlier slot's off took effect: an ordinary start
    if prev is not None:
        # An earlier slot still has this light on (its off hasn't gone, or didn't
        # take effect): one write, this slot's ON, unless someone changed it.
        p_on, p_off = prev
        if st.get("state") != "off" and _uncertain_explains(night, p_on, st, before=a.due):
            # A start in between was cut short (a restart part way through a
            # handover) and may have left it like this: the earlier slot still
            # owes its off (it goes in this tick's second sweep), and this slot
            # doesn't take on a light it can't account for.
            return no(A.LEFT_ALONE, "already_on")
        if st.get("state") == "off" or not _could_have_left(p_on, st):
            _relinquish(night, p_on, p_off, t.now())
            return no(A.LEFT_ALONE, "changed")
    elif st.get("state") != "off":
        return no(A.LEFT_ALONE, "already_on")
    else:
        _handed_over(night, a)
    now = t.now()
    if now >= _start_by(night, a, off):
        return no(A.EXPIRED, "missed")
    if a.entity_id in t.written:
        return None  # one write per light per tick: the next tick reads it again
    # In a handover the earlier slot keeps its off duty until this ON is
    # confirmed (a refusal, no reply or a restart in between leaves it owed).
    dim = house.dimmable(st)
    data = {"brightness_pct": a.pct} if (a.pct and dim) else None
    a.state, a.attempted_at, a.tries = A.ATTEMPTING, now, a.tries + 1
    a.save(update_fields=["state", "attempted_at", "tries"])
    t.written.add(a.entity_id)
    outcome, err = house.call("turn_on", a.entity_id, data)
    if outcome == "denied":
        t.written.discard(a.entity_id)  # nothing was sent
        a.last_error = (err or "")[:200]
        a.save(update_fields=["last_error"])
        return no(A.FAILED, "not_allowed")
    if outcome != "ok":
        # It may have come on: unconfirmed, never resent or owned, and its off
        # is still owed (sent if the light is as this start asked).
        a.last_error = (err or "")[:200]
        a.save(update_fields=["last_error"])
        return _end(a, A.UNCONFIRMED, "no_reply")

    def first_on(st):
        # The first reading after the write that shows it on is what this start
        # left (a dimmer's own minimum or maximum included), saved as it comes in
        # and never replaced by a later one, so a restart part way through keeps it.
        if a.fingerprint is None and st.get("state") == "on":
            a.fingerprint = house.fingerprint(st, set_brightness=bool(data))
            a.save(update_fields=["fingerprint"])

    back = house.read_back(a.entity_id, lambda s: house.matches_on(s, a.pct, dim), seen=first_on)
    if back is None or not house.matches_on(back, a.pct, dim):
        return _end(a, A.UNCONFIRMED, "not_confirmed")
    a.state, a.reason, a.done_at = A.OWNED, "", t.now()
    with transaction.atomic():
        # Ownership moves in one save: this slot owns it, the earlier one is done.
        a.save(update_fields=["state", "reason", "done_at"])
        if prev is not None:
            _end(prev[0], A.DONE, "")
            _end(prev[1], A.DONE, "handed_over", a.done_at)
    return None


def _taking_over(night, a):
    """An earlier slot's owned light whose off is still owed: (its ON, its OFF)."""
    off = night.actions.filter(kind=A.OFF, state__in=A.PENDING, entity_id=a.entity_id,
                               pair__state=A.OWNED, pair__due__lt=a.due).select_related("pair").first()
    return (off.pair, off) if off is not None else None


def _handed_over(night, a):
    """``a`` read its light off just now: an earlier slot's off for the same
    light that already went out took effect. It's done, before ``a`` turns the
    light on, so it can never turn ``a``'s light off later."""
    for off in night.actions.filter(kind=A.OFF, state__in=A.PENDING, entity_id=a.entity_id,
                                    tries__gt=0).exclude(pair=a).select_related("pair"):
        if off.pair is not None and off.pair.state == A.OWNED:
            _end(off.pair, A.DONE, "")
        _end(off, A.DONE, "", off.attempted_at)


def _taken_by_later(night, on):
    """A later start on the same light that may have it on now (owned first)."""
    later = night.actions.filter(kind=A.ON, entity_id=on.entity_id, due__gt=on.due,
                                 state__in=(A.ATTEMPTING, A.OWNED, A.UNCONFIRMED))
    return later.filter(state=A.OWNED).first() or later.order_by("-due").first()


def _uncertain_explains(night, on, st, before=None):
    """A later start on ``on``'s light whose outcome isn't known (no reply, not
    confirmed, cut short by a restart) could have left the light as ``st`` is."""
    later = night.actions.filter(kind=A.ON, entity_id=on.entity_id, due__gt=on.due,
                                 state__in=(A.ATTEMPTING, A.UNCONFIRMED))
    if before is not None:
        later = later.filter(due__lt=before)
    return any(_could_have_left(b, st) for b in later)


def _could_have_left(b, st):
    """Start ``b`` could have left its light as ``st``: on, and as first read
    on after its write (whatever level a dimmer's own minimum or maximum held
    it at; a later reading never replaces it), or about as it asked (a dimmer
    still on its way up when first read). Anything else is someone's change.
    Not read on since its write (an unconfirmed start): this reading is the
    first, so it could."""
    if (st or {}).get("state") != "on":
        return False
    if not b.fingerprint:
        return True
    return not house.changed(b.fingerprint, st) or house.near_on(st, b.pct, house.dimmable(st))


def _first_seen(b, st):
    """Keep the first reading of an unconfirmed start's light that shows it on,
    as what that start left (a later change from it is someone's)."""
    if b.fingerprint or (st or {}).get("state") != "on":
        return
    b.fingerprint = house.fingerprint(st, set_brightness=bool(b.pct) and house.dimmable(st))
    b.save(update_fields=["fingerprint"])


def _observe_starts(night, states):
    """The tick's read: note what each unconfirmed start's light first shows on."""
    for b in night.actions.filter(kind=A.ON, state=A.UNCONFIRMED, fingerprint__isnull=True,
                                  entity_id__in=list(states)):
        _first_seen(b, states.get(b.entity_id))


def _relinquish(night, on, off, now):
    night.relinquished[on.entity_id] = {"at": now.isoformat(), "slot": on.slot}
    night.save(update_fields=["relinquished"])
    _end(on, A.RELINQUISHED, "changed")
    _end(off, A.RELINQUISHED, "changed", now)


def _retry(a, now, reason, err="", after=RETRY_AFTER):
    a.state, a.reason, a.next_try = A.RETRY, reason, now + after
    a.last_error = (err or "")[:200]
    a.save(update_fields=["state", "reason", "next_try", "last_error"])


def _stop(t, a):
    """Turn off a light it owns. The allowed-lights lookup comes first; then the
    lodge mode and the light are read again, right before the write. The off is
    confirmed with one read: if it doesn't show yet, the next tick checks again
    (no waiting here, so other lights' offs aren't held up)."""
    night = t.night
    on = A.objects.filter(pk=a.pair_id).first() if a.pair_id else None
    if on is None or on.state not in HOLDING:
        return _end(a, A.NOT_NEEDED, "")
    if t.now() >= night.off_cutoff:
        return _give_up(a, t.now())
    ok = t.allowed_off()
    try:
        occ, states = _look(t, a)
    except house.HADown as exc:
        _down(night, t.now(), exc)
        return _retry(a, t.now(), "ha_down", str(exc))
    except PermissionDenied as exc:
        # Can't read it: keep ownership and look again shortly (until 02:00).
        return _retry(a, t.now(), "read_denied", str(exc))
    if a.state not in A.PENDING:
        return None  # the mode change settled it (Home lets go)
    on.refresh_from_db()
    if on.state not in HOLDING:
        return _end(a, A.NOT_NEEDED, "")
    if occ == "home":
        _end(on, A.RELEASED, "home")
        return _end(a, A.RELEASED, "home")
    now = t.now()
    st = states.get(a.entity_id)
    if st is None or st.get("state") in DEAD:
        # Can't see it: keep ownership and look again shortly (until 02:00).
        return _retry(a, now, "unreadable")
    uncertain = on.state == A.UNCONFIRMED
    is_off = st.get("state") == "off"
    if is_off and a.tries and not uncertain:
        # Its own off went out before (a restart or a slow reply): confirmed off.
        _end(on, A.DONE, "")
        return _end(a, A.DONE, "already_off", now)
    if is_off and uncertain:
        # The start it follows never confirmed: it may still land after this
        # read, so off doesn't settle it. The off goes anyway, once now and once
        # more in the last pass before 02:00; only off after that one is done.
        if _final_sent(night, a):
            return _end(a, A.DONE, "already_off", now)
        if a.tries and not t.final():
            return _until_final(night, a, now)
    on.refresh_from_db()
    if on.state not in HOLDING:
        return _end(a, A.NOT_NEEDED, "")
    later = _taken_by_later(night, on)
    if later is not None and later.state == A.OWNED:
        # A later slot has the light (it read it off after this off went out):
        # it's that slot's, so this off is never sent.
        _end(on, A.DONE, "")
        return _end(a, A.DONE, "", a.attempted_at or now)
    if uncertain:
        # Its start never confirmed: the light is as first read on after that
        # start (whatever level a dimmer's own limits held it at), about as it
        # asked, or as a later uncertain start could have left it, so the off
        # goes; a clear change from that is someone's, and it's let go.
        # (Off: the off goes anyway, see above.)
        _first_seen(on, st)
        explained = is_off or _could_have_left(on, st) or _uncertain_explains(night, on, st)
        if not explained:
            return _relinquish(night, on, a, now)
    elif not _could_have_left(on, st) and not _uncertain_explains(night, on, st):
        # Not as this slot left it, nor as any later start whose outcome isn't
        # known (a restart part way through a handover) could have left it:
        # someone's change, and it's let go. Otherwise the off is still owed.
        return _relinquish(night, on, a, now)
    if ok is not None and a.entity_id not in ok:
        # The admin removed the pick: never send it; try again while it still has it.
        return _retry(a, now, "not_allowed")
    if now >= night.off_cutoff:
        return _give_up(a, now)
    if a.reason == "not_confirmed" and a.attempted_at is not None and not t.final():
        # Still on as it left it after its off: send it again a minute after the last one.
        again = a.attempted_at + RETRY_AFTER
        if now < again:
            return _retry(a, now, "no_change", after=again - now)
    if a.entity_id in t.written:
        # At most one write per light per tick, even one whose reply didn't come
        # back (it may have happened): the next tick reads it and decides.
        return None
    if t.final():
        return None  # the last pass sends it (no tick sends an off in it)
    was = (a.state, a.attempted_at, a.tries)
    a.state, a.attempted_at, a.tries = A.ATTEMPTING, now, a.tries + 1
    a.save(update_fields=["state", "attempted_at", "tries"])
    # The time it's sent, taken after the journal save, right at the call.
    sent_at = t.now()
    if sent_at >= night.off_cutoff - FINAL_LEAD:
        # The save took it into the last pass, which sends it (or past 02:00,
        # when nothing is sent): nothing went out here.
        a.refresh_from_db()
        if a.state == A.ATTEMPTING:
            a.state, a.attempted_at, a.tries = was
            a.save(update_fields=["state", "attempted_at", "tries"])
        if sent_at >= night.off_cutoff and a.state in A.PENDING:
            return _give_up(a, sent_at)
        return None
    t.written.add(a.entity_id)
    outcome, err = house.call("turn_off", a.entity_id)
    if outcome == "denied":
        t.written.discard(a.entity_id)  # nothing was sent
        a.attempted_at, a.tries = was[1], was[2]
        a.save(update_fields=["attempted_at", "tries"])
        return _retry(a, t.now(), "not_allowed", err)
    if outcome != "ok":
        return _retry(a, t.now(), "no_reply", err)
    # Confirmed at the end of the tick (:func:`_confirm_offs`), after the other
    # writes; until then, and if it doesn't show off yet, the next tick reads it
    # again (and turns it off again if it's still on as it left it).
    _retry(a, t.now(), "not_confirmed", after=timedelta(0))
    t.sent.append(a)
    return None
