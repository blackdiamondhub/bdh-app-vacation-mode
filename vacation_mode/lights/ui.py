"""What the Presence lighting card and settings pages show, as plain
data (the templates only lay it out). All the wording lives here so tests can
check it: nothing says a light is off unless an off was confirmed, a change by
anything else is "changed outside the routine", and times are lodge time."""
import logging
import re
import threading
import time as _time
from datetime import datetime

from bdh_sdk import ha
from bdh_sdk.rpc import BrokerError, PermissionDenied

from .. import config
from ..models import LightsConfig, NightPlan, PlanAction
from . import clock, engine, house, plan, status

log = logging.getLogger(__name__)
A = PlanAction

APP_ID = "vacation_mode"
HUB_MANAGE = f"/settings/apps/{APP_ID}/manage/"
HUB_LOCATION = "/settings/location/"
# One colour per chain of slots (a slot and the ones that start after it).
PALETTE = ("#f2a65a", "#5ba4e6", "#8b8cf6", "#4cc38a", "#e879a6", "#2dd4bf", "#facc15")
CHART_FROM = 17 * 60   # 5 PM
CHART_TO = 25 * 60     # 1 AM
SUB = ("Turns lights on and off in the evening so the lodge looks like someone’s there. "
       "Runs only while the lodge is away; stops when the lodge is opened or starts warming up "
       "for an arrival.")
# The user-facing word for a slot, for the templates (one place to rename it).
WORDS = {"slot_word": "slot", "slot_words": "slots"}
NAMES_TTL = 600
RESERVED_IDS = {"new", "check"}  # URL words under lights/slots/

_names = {"at": 0.0, "map": {}}
_names_lock = threading.Lock()


# --- small formatting helpers ------------------------------------------------------

def fmt_min(minutes):
    """Minutes from the evening's midnight -> '5:15 PM' (25:00 -> '1:00 AM')."""
    m = int(round(minutes)) % (24 * 60)
    h, mm = divmod(m, 60)
    return f"{h % 12 or 12}:{mm:02d} {'AM' if h < 12 else 'PM'}"


def fmt_range(a, b):
    """'5:15 to 5:45 PM', or '11:30 PM to 12:15 AM' across noon/midnight."""
    fa, fb = fmt_min(a), fmt_min(b)
    if fa[-2:] == fb[-2:]:
        return f"{fa[:-3]} to {fb}"
    return f"{fa} to {fb}"


def fmt_day(day):
    return f"{day.strftime('%a')}, {day.strftime('%b')} {day.day}"


def plural(n, word, words=None):
    return f"{n} {word if n == 1 else (words or word + 's')}"


def humanize(entity_id):
    """'light.kitchen_main_lights' -> 'Kitchen main lights' (when HA has no name for it)."""
    raw = entity_id.split(".", 1)[-1].replace("_", " ").strip()
    return raw[:1].upper() + raw[1:] if raw else entity_id


def join_names(names):
    names = list(names)
    if len(names) <= 2:
        return " and ".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def light_names(entity_ids, states=None):
    """{entity_id: friendly name}. Names are refreshed every few minutes; while
    Home Assistant doesn't answer, the last names it gave are kept (so a light
    keeps the same name on every line of the card). A light it never named gets
    a name made from its id."""
    ids = sorted(set(entity_ids))
    now = _time.monotonic()
    with _names_lock:
        fresh = now - _names["at"] < NAMES_TTL
        known = dict(_names["map"])
    given = {}
    for eid, st in (states or {}).items():
        name = ((st or {}).get("attributes") or {}).get("friendly_name")
        if name:
            given[eid] = name
    ask = [e for e in ids if e not in given and (not fresh or e not in known)]
    answered = False
    if ask:
        try:
            got = house.read(ask)
            answered = True
        except (house.HADown, PermissionDenied):
            got = {}
        for eid, st in got.items():
            name = ((st or {}).get("attributes") or {}).get("friendly_name")
            if name:
                given[eid] = name
    known.update(given)
    with _names_lock:
        if answered and not fresh:
            _names["at"] = now
        _names["map"].update(given)
    return {e: known.get(e) or humanize(e) for e in ids}


def reset_names():
    with _names_lock:
        _names.update(at=0.0, map={})


# --- the lights it may use ---------------------------------------------------------

def light_options():
    """``{"approved": set | None, "lights": [{"entity_id", "name", "area", "dimmable"}],
    "states": {...}, "unread": bool}``: the allowed leaf lights Home Assistant
    knows (groups, and lights it has no state for, left out), sorted by area then
    name. ``approved`` None means the hub couldn't say; ``unread`` that Home
    Assistant didn't answer, so nothing can be offered."""
    approved = house.approved()
    out = {"approved": approved, "lights": [], "states": {}, "groups": set(), "unread": False}
    if not approved:
        return out
    try:
        states = house.read(approved)
    except (house.HADown, PermissionDenied):
        out["unread"] = True
        return out
    out["states"] = states
    areas, reg_groups = _registry(approved)
    names = light_names(approved, states)
    for eid in sorted(approved):
        st = states.get(eid)
        if st is None:
            continue  # Home Assistant doesn't know it (removed or renamed)
        if house.is_group(st) or eid in reg_groups:
            # A group by its members, or by the registry (a group light shows
            # no members while they're unavailable).
            out["groups"].add(eid)
            continue
        out["lights"].append({"entity_id": eid, "name": names[eid], "area": areas.get(eid) or "",
                              "dimmable": house.dimmable(st)})
    out["lights"].sort(key=lambda li: (li["area"] == "", li["area"].casefold(), li["name"].casefold()))
    return out


def _registry(entity_ids):
    """``({entity_id: area name}, {group entity_ids})`` from HA's registries: an
    entity's own area, else its device's; groups are entities of the ``group``
    platform."""
    try:
        reg = ha.get_registry()
    except (BrokerError, ha.HAError, OSError) as exc:
        log.info("presence lighting: no registry for areas: %s", exc)
        return {}, set()
    area_name = {a.get("area_id"): a.get("name") for a in reg.get("areas") or () if a.get("area_id")}
    dev_area = {d.get("id"): d.get("area_id") for d in reg.get("devices") or ()}
    out, groups = {}, set()
    wanted = set(entity_ids)
    for e in reg.get("entities") or ():
        eid = e.get("entity_id")
        if eid in wanted:
            if e.get("platform") == "group":
                groups.add(eid)
            aid = e.get("area_id") or dev_area.get(e.get("device_id"))
            if aid and area_name.get(aid):
                out[eid] = area_name[aid]
    return out, groups


# --- slots in plain words ------------------------------------------------------------

def slot_rule(slot, by_id):
    """'5:15 to 5:45 PM, on 40 to 55 min' or 'After Cooking ends, 0 to 5 min later, on 40 to 60 min'."""
    dur = slot.get("dur") or [0, 0]
    on = f"on {_span_words(dur)} min"
    if slot.get("after"):
        parent = by_id.get(slot["after"], {}).get("name") or "another slot"
        edge = "ends" if slot.get("edge") == "end" else "starts"
        gap = slot.get("gap") or [0, 0]
        later = "" if gap == [0, 0] or tuple(gap) == (0, 0) else f", {_span_words(gap)} min later"
        return f"After {parent} {edge}{later}, {on}"
    w = slot.get("window") or ["", ""]
    lo, hi = plan.hm_minutes(w[0]), plan.hm_minutes(w[1])
    if lo is None or hi is None:
        return on[:1].upper() + on[1:]
    when = fmt_min(lo) if lo == hi else fmt_range(lo, hi)
    return f"{when}, {on}"


def _span_words(pair):
    a, b = pair
    return f"{a}" if a == b else f"{a} to {b}"


def slot_lights_text(slot, names):
    parts = []
    for li in slot.get("lights") or ():
        eid = li.get("entity_id")
        name = names.get(eid) or humanize(eid)
        parts.append(f"{name} {li['pct']}%" if li.get("pct") else f"{name} (on/off)")
    return ", ".join(parts)


def slot_colors(slots):
    """{slot id: colour}: a slot shares its chain's colour."""
    by_id = {s["id"]: s for s in slots if isinstance(s, dict) and s.get("id")}

    def root(sid, seen=()):
        s = by_id.get(sid)
        if s is None or not s.get("after") or s["after"] in seen or s["after"] not in by_id:
            return sid
        return root(s["after"], seen + (sid,))

    roots, out = [], {}
    for sid in by_id:
        r = root(sid)
        if r not in roots:
            roots.append(r)
        out[sid] = PALETTE[roots.index(r) % len(PALETTE)]
    return out


def usually(slots, sid):
    """'Usually about 6:20 to 7:10 PM.' for one slot, or '' when it can't be worked out."""
    sp = plan.spans(slots).get(sid)
    if not sp:
        return ""
    return f"Usually about {fmt_range(sp['typical_start'], sp['typical_end'])}."


def plan_span_text(slots):
    """'Plan: 10 slots, about 5:15 PM to 11:45 PM' (typical first start to last end)."""
    sp = plan.spans(slots)
    if not sp:
        return f"Plan: {plural(len(slots), 'slot')}"
    lo = min(v["typical_start"] for v in sp.values())
    hi = max(v["typical_end"] for v in sp.values())
    return f"Plan: {plural(len(slots), 'slot')}, about {fmt_range(lo, hi)}"


def first_start_text(slots):
    sp = plan.spans(slots)
    if not sp:
        return ""
    return f"Next evening starts about {fmt_min(min(v['typical_start'] for v in sp.values()))}."


def _pct(v, lo=CHART_FROM, hi=CHART_TO):
    v = max(lo, min(hi, v))
    return round((v - lo) / (hi - lo) * 100, 2)


def chart(slots, bad=()):
    """Rows for "A typical evening": the faded bar from the earliest start to the
    latest end, the solid bar for a typical evening, in % of 5 PM to 1 AM."""
    sp = plan.spans(slots)
    colors = slot_colors(slots)
    rows = []
    for s in slots:
        v = sp.get(s.get("id"))
        if not v:
            continue
        f0, f1 = _pct(v["earliest_start"]), _pct(v["latest_end"])
        t0, t1 = _pct(v["typical_start"]), _pct(v["typical_end"])
        rows.append({"name": s.get("name") or "", "color": colors.get(s["id"]), "bad": s["id"] in bad,
                     "far_left": f0, "far_width": max(f1 - f0, 0.6),
                     "typ_left": t0, "typ_width": max(t1 - t0, 0.6)})
    axis = [{"label": lbl, "left": round(i * 12.5, 2)}
            for i, lbl in enumerate(("5 PM", "6", "7", "8", "9", "10", "11", "12 AM", "1"))]
    return {"rows": rows, "axis": axis}


# --- the settings page -------------------------------------------------------------

def settings_page():
    cfg = LightsConfig.get()
    opts = light_options()
    approved = opts["approved"]
    slots = cfg.slots if isinstance(cfg.slots, list) else []
    ids = {li.get("entity_id") for s in slots for li in s.get("lights") or () if isinstance(li, dict)}
    names = light_names(set(ids) | {li["entity_id"] for li in opts["lights"]}, opts["states"])
    names.update({li["entity_id"]: li["name"] for li in opts["lights"]})
    problems = plan.validate(slots)
    by_id = {s["id"]: s for s in slots if isinstance(s, dict) and s.get("id")}
    colors = slot_colors(slots)
    rows, wont = [], set()
    for s in slots:
        lights = [li.get("entity_id") for li in s.get("lights") or ()]
        flags = []
        if approved is not None:
            lost = [e for e in lights if e not in approved or e in opts["groups"]]
            if lost and len(lost) == len(lights):
                wont.add(s["id"])
                flags.append(f"{join_names(names[e] for e in lost)} "
                             f"{'isn’t' if len(lost) == 1 else 'aren’t'} allowed any more, "
                             "so this slot won’t run.")
            elif lost:
                flags.append(f"{join_names(names[e] for e in lost)} "
                             f"{'isn’t' if len(lost) == 1 else 'aren’t'} allowed any more, "
                             f"so {'it’s' if len(lost) == 1 else 'they’re'} skipped.")
        if not lights:
            wont.add(s["id"])
            flags.append("No lights picked, so this slot won’t run.")
        errs = sorted({p["message"] for p in problems if p.get("slot") == s.get("id")})
        rows.append({"id": s["id"], "name": s.get("name") or "", "color": colors.get(s["id"]),
                     "rule": slot_rule(s, by_id), "lights": slot_lights_text(s, names),
                     "flags": flags, "errors": errs})
    count = None if approved is None else len(approved - opts["groups"])
    if count == 0:
        # Nothing allowed yet: the page shows the suggested plan as a preview,
        # so don't mark every slot as one that won't run.
        wont = set()
    return {
        "enabled": cfg.enabled,
        "approved_count": count,
        "builtin": engine.builtin_backend(),
        "chart": chart(slots, bad=wont),
        "slots": rows,
        "can_add": len(slots) < plan.MAX_SLOTS,
        "max_slots": plan.MAX_SLOTS,
        "hub_manage": HUB_MANAGE,
        "plan_problems": len(problems),
        "saved_text": saved_text(),
    }


def saved_text(now=None):
    """What a save changes: tonight's plan, if it isn't made yet, else the next evening's."""
    now = now or clock.now()
    try:
        tz = clock.zone()
    except clock.TzError:
        return "Saved. Changes start with the next evening’s plan."
    if NightPlan.objects.filter(evening=clock.evening_of(now, tz)).exists():
        return "Saved. Changes start with tomorrow evening’s plan."
    return "Saved. Changes start with tonight’s plan."


# --- the slot editor ---------------------------------------------------------------

def new_slot_id(name, slots):
    taken = {s.get("id") for s in slots if isinstance(s, dict)} | RESERVED_IDS
    base = re.sub(r"[^a-z0-9]+", "_", (name or "").casefold()).strip("_")[:32] or "slot"
    sid, n = base, 2
    while sid in taken:
        sid = f"{base[:32]}_{n}"
        n += 1
    return sid


def blank_slot(slots):
    return {"id": new_slot_id("slot", slots), "name": "", "window": ["18:00", "18:30"],
            "dur": [30, 45], "lights": []}


def _int(v):
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None


def slot_from_form(data, sid):
    """A slot dict from the editor's fields (a QueryDict or a dict of lists).
    Bad numbers become None so :func:`plan.validate` names the field."""
    get = data.get
    getlist = data.getlist if hasattr(data, "getlist") else (lambda k: data.get(k) or [])
    slot = {"id": sid, "name": (get("name") or "").strip(), "dur": [_int(get("dur_min")), _int(get("dur_max"))]}
    if get("mode") == "after":
        slot.update(after=get("after") or "", edge=get("edge") or "end",
                    gap=[_int(get("gap_min")), _int(get("gap_max"))])
    else:
        slot["window"] = [(get("win_from") or "").strip()[:5], (get("win_to") or "").strip()[:5]]
    lights = []
    for eid in getlist("light"):
        pct = get(f"pct:{eid}")
        lights.append({"entity_id": eid, "pct": None if pct in (None, "", "onoff") else _int(pct)})
    slot["lights"] = lights
    return slot


def keep_allowed(slot, current=None, opts=None):
    """A posted slot's lights, limited to what the editor may offer: allowed,
    single lights (not groups) that Home Assistant knows. Lights the saved slot
    already has are kept (they show as lost until the admin allows them again).
    When the hub or Home Assistant can't say, nothing new is added. The editor
    only offers these; this stops a crafted or stale post."""
    opts = opts if opts is not None else light_options()
    keep = {li.get("entity_id") for li in (current or {}).get("lights") or () if isinstance(li, dict)}
    keep |= {li["entity_id"] for li in opts["lights"]}
    keep -= opts.get("groups") or set()  # never a group, even one the slot already has
    return dict(slot, lights=[li for li in slot["lights"] if li["entity_id"] in keep])


def with_slot(slots, slot):
    """``slots`` with ``slot`` replacing the one with its id (or added at the end)."""
    out = [s for s in slots]
    for i, s in enumerate(out):
        if isinstance(s, dict) and s.get("id") == slot["id"]:
            out[i] = slot
            return out
    return out + [slot]


def slot_problems(slots, sid):
    """Problems that concern slot ``sid`` (its own and overlaps it's part of)."""
    return [p for p in plan.validate(slots) if p.get("slot") in (sid, None)]


def problem_text(p, names, slots):
    if p.get("code") == "overlap":
        other = next((s.get("name") for s in slots if s.get("id") == p.get("other")), "another slot")
        return f"Also in {other}, which can be on at the same time. Untick it here or change the times."
    return p["message"]


def editor(slot, slots, is_new, problems=None, opts=None):
    """Everything the slot editor shows. ``slot`` may be a draft (not saved)."""
    opts = opts if opts is not None else light_options()
    approved = opts["approved"]
    by_id = {s["id"]: s for s in slots if isinstance(s, dict) and s.get("id")}
    draft = with_slot(slots, slot)
    problems = problems if problems is not None else []
    picked = {li.get("entity_id"): li.get("pct") for li in slot.get("lights") or ()}
    offered = {li["entity_id"]: li for li in opts["lights"]}
    extra = [e for e in picked if e not in offered]
    names = light_names(set(offered) | set(extra), opts["states"])
    names.update({e: li["name"] for e, li in offered.items()})
    others = {}
    for s in slots:
        if s.get("id") == slot["id"]:
            continue
        for li in s.get("lights") or ():
            others.setdefault(li.get("entity_id"), []).append(s.get("name") or "")
    light_err = {}
    for p in problems:
        if p.get("field") == "lights" and p.get("light"):
            light_err.setdefault(p["light"], []).append(problem_text(p, names, draft))
    groups = []
    rows = list(opts["lights"]) + [{"entity_id": e, "name": names.get(e) or humanize(e), "area": "",
                                     "dimmable": True, "lost": e not in (approved or ())} for e in extra]
    for li in rows:
        eid = li["entity_id"]
        lost = bool(li.get("lost"))
        row = {"entity_id": eid, "name": li["name"], "dimmable": li["dimmable"], "checked": eid in picked,
               "pct": picked.get(eid) or (50 if li["dimmable"] else None),
               "also": ", ".join(others.get(eid, ())), "lost": lost and approved is not None,
               "errors": light_err.get(eid, [])}
        area = "Not allowed any more" if row["lost"] else (li["area"] or "Other lights")
        if not groups or groups[-1]["area"] != area:
            groups.append({"area": area, "lights": []})
        groups[-1]["lights"].append(row)
    field_err = {}
    for p in problems:
        if p.get("field") == "lights" and p.get("light"):
            continue
        key = {"edge": "after", "gap": "after", "id": "name", "slots": "lights"}.get(p["field"], p["field"])
        field_err.setdefault(key, []).append(problem_text(p, names, draft))
    chains = [s for s in plan.dependents(slots, slot["id"])] if not is_new else []
    after_choices = [{"id": s["id"], "name": s.get("name") or s["id"]} for s in slots
                     if s.get("id") != slot["id"] and not _starts_after(slots, s.get("id"), slot["id"])]
    sp = plan.spans(draft).get(slot["id"])
    w = slot.get("window") or ["18:00", "18:30"]
    return {
        "slot": slot, "is_new": is_new,
        "mode": "after" if slot.get("after") else "time",
        "win_from": w[0] if len(w) > 0 else "", "win_to": w[1] if len(w) > 1 else "",
        "after": slot.get("after") or (after_choices[0]["id"] if after_choices else ""),
        "edge": slot.get("edge") or "end",
        "gap": slot.get("gap") or [0, 5], "dur": slot.get("dur") or [30, 45],
        "after_choices": after_choices,
        "groups": groups, "approved": approved, "approved_count": len(offered),
        "field_errors": field_err, "problem_count": len(problems),
        "usually": f"Usually about {fmt_range(sp['typical_start'], sp['typical_end'])}." if sp else "",
        "blocked_by": [s.get("name") or s["id"] for s in chains],
        "hub_manage": HUB_MANAGE,
        "max_lights": plan.MAX_LIGHTS,
    }


def _starts_after(slots, sid, target):
    """Whether slot ``sid`` starts (directly or through a chain) after ``target``:
    then ``target`` can't start after it without a loop."""
    by_id = {s.get("id"): s for s in slots if isinstance(s, dict)}
    seen, cur = set(), sid
    while cur in by_id and cur not in seen:
        seen.add(cur)
        nxt = by_id[cur].get("after")
        if nxt == target:
            return True
        cur = nxt
    return False


# --- the status card -----------------------------------------------------------------

def _note(tone, text, link=None, href=None, top=False):
    return {"tone": tone, "text": text, "link": link, "href": href, "top": top}


def _maybe_on_note(n, off_state, off_reason="", top=False):
    """The one wording for a light that may be on, picked by its off's state, in
    the timeline's row and in the notes above it alike (``top``: the notes; only
    case 3 differs, by its last sentence). After 02:00 an off still owed reads
    as unconfirmed or blocked (``status._as_of``), so its state says which side
    of 02:00 it's on.

    1. The off is still owed, before 02:00 (its start didn't confirm): it still goes.
    2. The off isn't allowed any more, before 02:00: only that, with its link.
    3. After 02:00, the off wasn't confirmed.
    4. After 02:00, the off wasn't allowed.
    5. Changed by hand (the off was let go of), or the off confirmed: None.
    """
    if off_state in (A.RELINQUISHED, A.DONE):
        return None
    if off_state == A.BLOCKED:
        return _note("wn", f"{n} couldn’t be turned off because it isn’t allowed any more. It may still be on.")
    if off_state == A.RETRY and off_reason == "not_allowed":
        return _note("wn", _blocked_off_text(n), "Choose lights", HUB_MANAGE, True)
    if off_state is None or off_state in A.PENDING + (A.ATTEMPTING,):
        return _note("wn", f"{n} didn’t confirm it turned on, so it may be on. "
                           "The routine will still turn it off, by 2:00 AM at the latest.")
    text = f"Couldn’t confirm {n} turned off. Tried until 2:00 AM."
    return _note("wn", f"{text} Check it in Home Assistant." if top else text)


def _may_be_on_text(item, names):
    """The note above the timeline for one of ``status`` ``may_be_on`` (None: no note)."""
    n = names.get(item["entity_id"])
    if item["why"] == "start_unconfirmed":
        note = _maybe_on_note(n, item.get("off_state"), item.get("off_reason") or "", top=True)
    else:
        note = _maybe_on_note(n, item["why"], top=True)
    return note


def _blocked_off_text(n):
    return (f"{n} can’t be turned off because it isn’t allowed any more. "
            "It keeps trying until 2:00 AM.")


_SKIP_WORDS = {
    "still_light": "Still light out",
    "sun_unknown": "Couldn’t tell whether it’s dark yet",
    "missed": "Its time passed while it couldn’t run",
    "grants_unknown": "Couldn’t read the lights it may use",
    "turned_off": "Presence lighting was turned off",
    "paused": "Paused: the lodge mode wasn’t known",
    "home": "The lodge was open",
    "preheat": "Cancelled for an arrival",
    "builtin": "Can’t run with the built-in steps",
    "tz": "The hub’s time zone wasn’t known",
    "not_allowed": "No lights it’s allowed to use",
    "unavailable": "Its lights weren’t available",
    "group": "Light groups are skipped",
    "already_on": "Its lights were already on",
    "changed": "Its lights changed outside the routine",
    "start_unconfirmed": "No reply when turning on",
    "read_denied": "The hub wouldn’t let it read its lights",
}
# Why one light in a partly done slot didn't turn on, after "<light> didn’t turn on: ".
# Its own wording (one light, not "its lights"); never derived from _SKIP_WORDS.
_NOT_ON_WORDS = {
    "still_light": "it was still light out.",
    "sun_unknown": "it couldn’t tell whether it was dark yet.",
    "missed": "its time passed while the routine couldn’t run.",
    "grants_unknown": "it couldn’t read the lights it may use.",
    "turned_off": "Presence lighting was turned off.",
    "paused": "the lodge’s mode wasn’t known.",
    "already_on": "it was already on, so it was left alone.",
    "changed": "it was changed outside the routine.",
    "read_denied": "the hub wouldn’t let it read this light.",
}
# Lights in a partly done slot that never turned on.
_NOT_ON = (A.SKIPPED, A.LEFT_ALONE, A.EXPIRED, A.FAILED, A.CANCELLED)


def _not_on_text(name, reason):
    """The flag for one light in a partly done slot that didn't turn on."""
    why = _NOT_ON_WORDS.get(reason)
    return f"{name} didn’t turn on: {why}" if why else f"{name} didn’t turn on."


def _row(s, names, tz, relinq):
    tag = s["tag"]
    lights = [names[li["entity_id"]] for li in s["lights"]]
    flags = []
    for li in s["lights"]:
        n = names[li["entity_id"]]
        r = relinq.get(li["entity_id"])
        if r and r.get("slot") == s["slot"]:
            try:
                at = clock.hm(datetime.fromisoformat(r["at"]), tz)
                flags.append(_note("neu", f"{n} changed outside the routine at {at}, "
                                          "so it’s left as it is tonight."))
            except (KeyError, ValueError, TypeError):
                flags.append(_note("neu", f"{n} changed outside the routine, so it’s left as it is tonight."))
        elif tag == "partly" and li["state"] in _NOT_ON and li["reason"] != "group":
            if li["reason"] == "not_allowed":
                flags.append(_note("wn", _not_on_text(n, li["reason"]), "Choose lights", HUB_MANAGE, True))
            else:
                flags.append(_note("neu", _not_on_text(n, li["reason"])))
        elif li["reason"] == "not_allowed":
            flags.append(_note("wn", f"{n} isn’t allowed any more.", "Choose lights", HUB_MANAGE, True))
        elif li["state"] == A.UNCONFIRMED or li["off_state"] in (A.BLOCKED, A.UNCONFIRMED) or (
                li["off_state"] == A.RETRY and li.get("off_reason") == "not_allowed"):
            note = _maybe_on_note(n, li["off_state"], li.get("off_reason") or "")
            if note:
                flags.append(note)
        elif li["off_state"] == A.RETRY:
            flags.append(_note("neu", f"Trying again to turn off {n}."))
        elif li["reason"] == "already_on":
            flags.append(_note("neu", f"{n} was already on, so it’s left as it is."))
        elif li["reason"] == "group":
            flags.append(_note("wn", f"{n} is a light group, so it’s skipped."))
        elif li["reason"] == "unavailable" and tag != "wont_run":
            flags.append(_note("neu", f"{n} wasn’t available."))
    if tag in ("skipped", "wont_run"):
        reasons = [li["reason"] for li in s["lights"] if li["reason"]]
        small = _SKIP_WORDS.get(reasons[0], "It won’t run tonight") if reasons else "It won’t run tonight"
        off_at = next((li["at"] for li in s["lights"] if li["reason"] == "turned_off" and li.get("at")), None)
        if reasons and reasons[0] == "turned_off" and off_at:
            small = f"Cancelled when Presence lighting was turned off at {clock.hm(off_at, tz)}"
    elif tag == "partly":
        small = ", ".join(names[li["entity_id"]] for li in s["lights"] if li["state"] == A.DONE)
        if s.get("off_at"):
            small += f" · off {clock.hm(s['off_at'], tz)}"
    else:
        small = ", ".join(lights)
        if tag == "done" and s.get("off_at"):
            small += f" · off {clock.hm(s['off_at'], tz)}"
        elif tag == "changed" and s.get("ended_at"):
            small += f" · ended {clock.hm(s['ended_at'], tz)}"
        elif tag not in ("left_alone", "changed"):
            small += f" · off about {clock.hm(s['end'], tz)}"
    cls = {"done": "done", "on_now": "now", "not_confirmed": "now", "skipped": "skip",
           "left_alone": "skip", "wont_run": "skip"}.get(tag, "")
    label, tone = TAGS[tag]
    sun = tag == "skipped" and any(li["reason"] == "still_light" for li in s["lights"])
    return {"time": clock.hm(s["start"], tz), "name": s["name"], "small": small, "cls": cls,
            "tag": label, "tone": tone, "flags": flags, "sun": sun, "check": tag == "done"}


TAGS = {
    "done": ("Done", "ok"), "on_now": ("On now", "go"), "planned": ("Planned", "cx"),
    "skipped": ("Skipped", "cx"), "left_alone": ("Left alone", "cx"), "changed": ("Changed", "cx"),
    "not_confirmed": ("Not confirmed", "wn"), "wont_run": ("Won’t run", "wn"),
    "partly": ("Partly done", "cx"),
}


def _is_are(n):
    return "is" if n == 1 else "are"


def card(now=None):
    """The Presence lighting card's content. Warnings about lights that may
    still be on (or that it still has to turn off) come before setup or outage
    copy in every state."""
    now = now or clock.now()
    cfg = LightsConfig.get()
    s = status.summary(now)
    builtin = engine.builtin_backend()
    approved = house.approved()
    slots = cfg.slots if isinstance(cfg.slots, list) else []
    out = {"enabled": cfg.enabled, "sub": SUB, "can_toggle": True, "state": s["state"],
           "line": None, "notes": [], "on_now": [], "rows": [], "tonight": "", "foot": "",
           "edit": True, "setup": False, "hub_manage": HUB_MANAGE}
    try:
        tz = clock.zone()
    except clock.TzError:
        tz = None
    ids = set(s["relinquished"])
    for sl in s["slots"]:
        ids.update(li["entity_id"] for li in sl["lights"])
    ids.update(i["entity_id"] for i in s["may_be_on"])
    names = light_names(ids) if ids else {}
    blocked = [_note("wn", _blocked_off_text(names[i["entity_id"]]), "Choose lights", HUB_MANAGE, True)
               for i in s["blocked_offs"]]
    may = [m for m in (_may_be_on_text(i, names) for i in s["may_be_on"]) if m and m not in blocked]

    def cleanup(owned=True):
        """What it still has to turn off, and what may be on: shown first."""
        notes = []
        cutoff = s.get("off_cutoff")
        if owned and s["owned_count"] and (cutoff is None or now < cutoff):
            notes.append(_note("neu", f"It will still try to turn off the "
                                      f"{plural(s['owned_count'], 'light')} it turned on tonight, on time."))
        return notes + blocked + may

    if not cfg.enabled and builtin:
        out.update(can_toggle=False, edit=True)
        out["notes"] += cleanup()
        out["notes"].append(_note("neu", "Can’t turn on: it needs the lodge’s mode service (AppDaemon), "
                                         "which keeps the lodge’s away state right. The built-in steps don’t."))
        return out
    if not cfg.enabled and approved is None:
        # Turning off always works; turning on waits until the hub says which lights it may use.
        out.update(can_toggle=False, edit=True)
        out["notes"] += cleanup()
        out["notes"].append(_note("wn", UNREADABLE))
        return out
    if not cfg.enabled and approved is not None and not approved:
        out.update(can_toggle=False, edit=False, setup=True)
        out["notes"] += cleanup()
        out["notes"].append(_note("neu", "Can’t turn on yet: no lights are set up. Choose the lights it may "
                                         "use on the app’s Manage page, then plan the evening."))
        return out
    state = s["state"]
    if state == "done" and s.get("occupancy") in ("home", "preheat") and s["wrote"] and any(
            "released" in (li["state"], li["off_state"]) or "cancelled" in (li["state"], li["off_state"])
            for sl in s["slots"] for li in sl["lights"]):
        state = s["occupancy"]  # the night ended because the lodge stopped being away
    since = s.get("occupancy_since")

    def line(text, small="", tone="", icon=""):
        out["line"] = {"text": text, "small": small, "tone": tone, "icon": icon}

    def timeline():
        out["tonight"] = f"Tonight · {fmt_day(clock.parse_date(s['evening']))}"
        out["rows"] = [_row(sl, names, tz, s["relinquished"]) for sl in s["slots"]]
        out["foot"] = "Times are lodge time and change a little each evening."

    if state == "tz_error":
        line("Can’t plan tonight", tone="bad", icon="x")
        out["notes"] += cleanup()
        text = ("The hub’s time zone isn’t set, so no lights will turn on."
                if s.get("tz_error") == "not_set" else
                "The hub’s time zone isn’t one this app knows, so no lights will turn on.")
        out["notes"].append(_note("bad", text + " Set it in", "Settings › Location", HUB_LOCATION, True))
        return out
    if state == "off":
        line("Off", "No lights turn on in the evening.")
        out["notes"] += cleanup()
        out["foot"] = plan_span_text(slots) if not plan.validate(slots) else ""
        return out
    if state == "builtin" or (state in ("away", "waiting", "paused") and builtin):
        line("Can’t run with the built-in steps", tone="warn", icon="warn")
        out["notes"] += cleanup()
        out["notes"].append(_note("wn", "It needs the lodge’s mode service (AppDaemon), which keeps the "
                                        "lodge’s away state right, so no lights turn on."))
        return out
    if state == "no_plan":
        if s["problems"]:
            line("No plan tonight", tone="warn", icon="warn")
            out["notes"].append(_note("wn", f"The plan has {plural(s['problems'], 'problem')}, "
                                            "so no lights turn on until it’s fixed."))
        else:
            line("Waiting", "The next evening’s plan is made at noon.")
            out["foot"] = plan_span_text(slots)
        return out
    if state == "waiting":
        line("Waiting", "Checking whether the lodge is away.")
        out["foot"] = plan_span_text(slots)
        return out
    if state == "ha_down":
        line("Can’t reach the lights", tone="warn", icon="warn")
        down = s.get("ha_down_since")
        head = (f"Home Assistant hasn’t answered since {clock.hm(down, tz)}" if down
                else "Home Assistant isn’t answering")
        off_by = s.get("off_cutoff")
        keeps = ("It keeps trying." if off_by is None or now < off_by
                 else f"It stopped trying at {clock.hm(off_by, tz)}.")
        text = f"{head}, so lights can’t be turned on or off. {keeps}"
        maybe = [names[i["entity_id"]] for i in s["on_now"]] + [names[i["entity_id"]] for i in s["may_be_on"]]
        if maybe:
            text += f" {join_names(dict.fromkeys(maybe))} may still be on."
        out["notes"].append(_note("wn", text))
        return out
    if state in ("home", "preheat") and not s["wrote"]:
        line("Waiting", "The lodge is open, so nothing turns on." if state == "home"
             else "The lodge is warming up for an arrival, so nothing turns on.")
        out["notes"] += cleanup(owned=False)
        out["foot"] = plan_span_text(slots)
        return out
    if state == "home":
        line("Stopped: lodge opened")
        at = f"The lodge was opened at {clock.hm(since, tz)}. " if since else "The lodge was opened. "
        out["notes"].append(_note("neu", at + "Lights were left as they are, so anything on stays on."))
        out["notes"] += cleanup(owned=False)
        return out
    if state == "preheat":
        line("Stopped for an arrival")
        at = (f"The lodge started warming up for an arrival at {clock.hm(since, tz)}. " if since
              else "The lodge started warming up for an arrival. ")
        if s["owned_count"]:
            text = (f"{at}It will try to turn off the {plural(s['owned_count'], 'light')} it had on; "
                    "the rest of tonight’s plan is cancelled.")
        else:
            text = f"{at}The rest of tonight’s plan is cancelled."
        out["notes"].append(_note("neu", text))
        out["notes"] += cleanup(owned=False)
        return out
    if state == "done":
        relinq = [names.get(e) or humanize(e) for e in s["relinquished"]]
        used = s["lights_used"]
        last = f" (last at {clock.hm(s['last_off_at'], tz)})" if s.get("last_off_at") else ""
        if s["may_be_on"]:
            line(f"{plural(len({i['entity_id'] for i in s['may_be_on']}), 'light')} may still be on",
                 tone="warn", icon="warn")
            out["notes"] += cleanup()
            if used:
                out["notes"].append(_note("ok", f"The other {plural(used, 'light')} it used "
                                                f"{_is_are(used)} off{last}."))
        elif used:
            line("Done for tonight", tone="ok", icon="check")
            if relinq:
                out["notes"].append(_note("ok", f"The {plural(used, 'light')} it still controlled "
                                                f"{_is_are(used)} off{last}."))
            elif used == 1:
                out["notes"].append(_note("ok", f"The 1 light it used is off{last}."))
            else:
                out["notes"].append(_note("ok", f"All {plural(used, 'light')} it used are off{last}."))
        elif s["wrote"]:
            line("Done for tonight")
        else:
            line("Done for tonight", "No lights were turned on tonight.")
        if relinq:
            left = "was left as it is" if len(relinq) == 1 else "were left as they are"
            out["notes"].append(_note("neu", f"{join_names(relinq)} changed outside the routine and {left}."))
        # Lights it may no longer use: the admin has to act, so say so after the night too.
        for sl in s["slots"]:
            out["notes"] += [f for f in _row(sl, names, tz, s["relinquished"])["flags"]
                             if f.get("href") and f not in out["notes"]]
        if cfg.enabled and not s["may_be_on"] and any(
                li["state"] == A.CANCELLED and li["reason"] == "turned_off"
                for sl in s["slots"] for li in sl["lights"]):
            # Turned back on after tonight's last start time: nothing more runs tonight.
            line("Back on from tomorrow", "Tonight’s remaining slots were cancelled when it was turned off. "
                 + first_start_text(slots))
            return out
        out["foot"] = first_start_text(slots)
        return out
    # away or paused: tonight's timeline.
    if state == "paused":
        line("Paused", icon="pause")
        out["notes"].append(_note("neu", "Can’t tell whether the lodge is away, so nothing new turns on. "
                                         "It still tries to turn off lights it already turned on, on time. "
                                         "Carries on when the lodge mode is known again."))
    else:
        on = s["on_now"]
        if on:
            slots_on = list(dict.fromkeys(next(sl["name"] for sl in s["slots"] if sl["slot"] == i["slot"])
                                          for i in on))
            line("On now", f"{plural(len(on), 'light')} · {', '.join(slots_on)}")
        else:
            nxt = next((sl for sl in s["slots"] if sl["tag"] == "planned"), None)
            if nxt:
                line(f"Next: {nxt['name']} at {clock.hm(nxt['start'], tz)}")
            else:
                line("Nothing more tonight")
    out["on_now"] = [{"name": names[i["entity_id"]], "pct": i["pct"]} for i in s["on_now"]]
    timeline()
    return out


def has_lights():
    """Whether any light is allowed (None: the hub can't say)."""
    a = house.approved()
    return None if a is None else bool(a)


UNREADABLE = "Can’t read the lights this app may use - try again."


def can_enable():
    """(ok, why) for turning the routine on. Turning it off is never refused."""
    if engine.builtin_backend():
        return False, "It needs the lodge’s mode service (AppDaemon)."
    lights = has_lights()
    if lights is None:
        return False, UNREADABLE
    if lights is False:
        return False, "No lights are set up yet."
    return True, ""


__all__ = ["card", "settings_page", "editor", "light_options", "slot_from_form", "with_slot",
           "slot_problems", "new_slot_id", "blank_slot", "can_enable", "HUB_MANAGE", "config"]
