"""The evening plan: slots, their checks, and one evening's times (pure code).

A slot is a dict::

    {"id": "cooking", "name": "Cooking",
     "window": ["17:15", "17:45"],            # starts at a random time in this window, or
     "after": "cooking", "edge": "end",       # ...after another slot starts/ends
     "gap": [0, 5],                           # ...this many minutes later (random)
     "dur": [40, 55],                         # on for this many minutes (random)
     "lights": [{"entity_id": "light.kitchen_main_lights", "pct": 80},   # pct None: on/off
                ...]}

A slot always ends with its lights off. Times are lodge time; a window is
between noon and 1 AM. Every possible evening must end by 01:00, and the same
light can't be in two slots that could be on at the same time. Each slot's
start and end are linear in independent random variables (window start, gap,
duration), so these checks are exact over every possible evening, with the
correlation through a chain kept (Clean-up after Dinner after Cooking can
reuse Cooking's light).
"""
import hashlib
import json
import random
import re
from datetime import datetime, timedelta

from . import clock

MAX_SLOTS = 20
MAX_LIGHTS = 12
NAME_MAX = 40
DUR_RANGE = (1, 360)
GAP_RANGE = (0, 180)
PCT_STEP = 10
PCT_RANGE = (10, 100)
EDGES = ("start", "end")

NOON_MIN = 12 * 60
LAST_END_MIN = 25 * 60  # 01:00 the morning after, in minutes from the evening's midnight
_HM = re.compile(r"([01]?\d|2[0-3]):([0-5]\d)")
_EID = re.compile(r"light\.[a-z0-9_]{1,200}")
_SID = re.compile(r"[a-z0-9_-]{1,40}")


def _light(eid, pct=None):
    return {"entity_id": f"light.{eid}", "pct": pct}


# The plan the app ships with (lead's design, issue #11 Revision 2): the
# Sun Peaks lodge's lights. The admin still has to allow each light on the
# hub's Manage page before any of them is used.
DEFAULT_SLOTS = (
    {"id": "cooking", "name": "Cooking", "window": ["17:15", "17:45"], "dur": [40, 55],
     "lights": [_light("kitchen_main_lights", 80), _light("kitchen_island_pendants", 80)]},
    {"id": "dinner", "name": "Dinner", "after": "cooking", "edge": "end", "gap": [0, 5], "dur": [40, 60],
     "lights": [_light("dining_room_chandelier", 60), _light("kitchen_shelf_lights", 30)]},
    {"id": "clean_up", "name": "Clean-up", "after": "dinner", "edge": "end", "gap": [0, 3], "dur": [10, 20],
     "lights": [_light("kitchen_main_lights", 70)]},
    {"id": "living_room", "name": "Living room", "window": ["19:15", "19:45"], "dur": [150, 180],
     "lights": [_light("living_room_main_lights", 40), _light("living_room_fireplace_top_light", 50)]},
    {"id": "game_area", "name": "Game area", "window": ["19:15", "19:45"], "dur": [75, 105],
     "lights": [_light("basement_game_area_main_lights", 70)]},
    {"id": "kids_bedtime", "name": "Kids\u2019 bedtime", "window": ["20:40", "21:00"], "dur": [15, 25],
     "lights": [_light("double_bunk_bedroom_main_lights", 50), _light("bunk_with_queen_bedroom_main_lights", 50)]},
    {"id": "kids_bath", "name": "Kids\u2019 bath", "after": "kids_bedtime", "edge": "start", "gap": [0, 5],
     "dur": [5, 10], "lights": [_light("kids_bathroom_main_lights")]},
    {"id": "master_bedroom", "name": "Master bedroom", "window": ["22:20", "22:45"], "dur": [30, 45],
     "lights": [_light("master_bedroom_main_lights", 50)]},
    {"id": "master_bath", "name": "Master bath", "after": "master_bedroom", "edge": "start", "gap": [5, 15],
     "dur": [5, 10], "lights": [_light("master_bathroom_main_lights")]},
    {"id": "reading", "name": "Reading", "after": "master_bedroom", "edge": "end", "gap": [0, 0],
     "dur": [15, 30], "lights": [_light("master_bedroom_left_reading_light", 40)]},
)


def default_slots():
    return json.loads(json.dumps(DEFAULT_SLOTS))


class Problem(dict):
    """``{"slot", "field", "code", "message"}``; extra keys (``light``, ``other``) as needed."""

    def __init__(self, slot, field, code, message, **extra):
        super().__init__(slot=slot, field=field, code=code, message=message, **extra)


def hm_minutes(text):
    """'17:15' -> minutes from the evening's midnight; times before noon are the
    morning after (00:30 -> 24:30). None if it isn't HH:MM."""
    m = _HM.fullmatch(str(text or "").strip())
    if not m:
        return None
    mins = int(m.group(1)) * 60 + int(m.group(2))
    return mins + 24 * 60 if mins < NOON_MIN else mins


def _pair(value, lo, hi):
    """A [min, max] pair of ints within lo..hi, else None."""
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    a, b = value
    if type(a) is not int or type(b) is not int or not lo <= a <= b <= hi:
        return None
    return a, b


# --- linear forms over the random variables ------------------------------------

def _forms(slots):
    """Each valid slot's start and end as ``({var: coef}, const)`` with the box
    ``{var: (lo, hi)}``, in minutes from the evening's midnight. Slots that are
    malformed, in a cycle or after an unknown slot are left out."""
    by_id = {s["id"]: s for s in slots if isinstance(s, dict) and isinstance(s.get("id"), str)}
    box, start, end = {}, {}, {}

    def build(sid, seen):
        if sid in start:
            return True
        if sid in seen or sid not in by_id:
            return False
        s = by_id[sid]
        dur = _pair(s.get("dur"), *DUR_RANGE)
        if dur is None:
            return False
        if s.get("after"):
            gap = _pair(s.get("gap"), *GAP_RANGE)
            if gap is None or s.get("edge") not in EDGES or not build(s["after"], seen | {sid}):
                return False
            parent = end[s["after"]] if s["edge"] == "end" else start[s["after"]]
            coef = dict(parent[0])
            coef[("gap", sid)] = 1
            box[("gap", sid)] = gap
            start[sid] = (coef, parent[1])
        else:
            w = s.get("window")
            if not isinstance(w, (list, tuple)) or len(w) != 2:
                return False
            lo, hi = hm_minutes(w[0]), hm_minutes(w[1])
            if lo is None or hi is None or lo > hi:
                return False
            box[("win", sid)] = (lo, hi)
            start[sid] = ({("win", sid): 1}, 0)
        box[("dur", sid)] = dur
        coef = dict(start[sid][0])
        coef[("dur", sid)] = 1
        end[sid] = (coef, start[sid][1])
        return True

    for sid in by_id:
        build(sid, frozenset())
    return start, end, box


def _extreme(form, box, pick):
    coef, const = form
    return const + sum(pick(c * box[v][0], c * box[v][1]) for v, c in coef.items())


def _sub(a, b):
    coef = dict(a[0])
    for v, c in b[0].items():
        coef[v] = coef.get(v, 0) - c
    return coef, a[1] - b[1]


def _min_of_max(f1, f2, box):
    """min over the box of max(f1, f2) (both linear): max over lambda in [0, 1]
    of min over the box of lambda*f1 + (1-lambda)*f2. That's concave and
    piecewise linear in lambda, so its maximum is at 0, 1 or a point where
    some variable's coefficient changes sign."""
    keys = set(f1[0]) | set(f2[0])
    lams = {0.0, 1.0}
    for v in keys:
        a, b = f1[0].get(v, 0), f2[0].get(v, 0)
        if a != b:
            lam = b / (b - a)
            if 0 < lam < 1:
                lams.add(lam)

    def g(lam):
        total = lam * f1[1] + (1 - lam) * f2[1]
        for v in keys:
            c = lam * f1[0].get(v, 0) + (1 - lam) * f2[0].get(v, 0)
            total += min(c * box[v][0], c * box[v][1])
        return total

    return max(g(lam) for lam in lams)


def can_overlap(a, b, start, end, box):
    """Whether slots a and b can ever be on at the same time (touching counts:
    one slot's off and the other's on at the same instant would race)."""
    f1 = _sub(start[a], end[b])  # a starts before b ends: f1 < 0
    f2 = _sub(start[b], end[a])
    return _min_of_max(f1, f2, box) <= 0


def spans(slots):
    """``{slot id: {"earliest_start", "latest_start", "earliest_end", "latest_end",
    "typical_start", "typical_end"}}`` in minutes from the evening's midnight."""
    start, end, box = _forms(slots)
    mid = {v: (lo + hi) / 2 for v, (lo, hi) in box.items()}
    out = {}
    for sid in start:
        typ = lambda f: f[1] + sum(c * mid[v] for v, c in f[0].items())  # noqa: E731
        out[sid] = {
            "earliest_start": _extreme(start[sid], box, min), "latest_start": _extreme(start[sid], box, max),
            "earliest_end": _extreme(end[sid], box, min), "latest_end": _extreme(end[sid], box, max),
            "typical_start": typ(start[sid]), "typical_end": typ(end[sid]),
        }
    return out


# --- checks ---------------------------------------------------------------------

def _cycle_ids(by_id):
    """Ids of slots on a cycle of "after" references."""
    bad = set()
    for sid in by_id:
        seen, cur = [], sid
        while cur in by_id and by_id[cur].get("after"):
            if cur in seen:
                bad.update(seen[seen.index(cur):])
                break
            seen.append(cur)
            cur = by_id[cur]["after"]
    return bad


def validate(slots):
    """Every problem with ``slots`` (a list of dicts), as :class:`Problem` s. Empty means it's valid."""
    out = []
    if not isinstance(slots, list):
        return [Problem(None, "slots", "malformed", "The plan isn\u2019t a list of slots.")]
    if len(slots) > MAX_SLOTS:
        out.append(Problem(None, "slots", "too_many", f"A plan can have up to {MAX_SLOTS} slots."))
    by_id = {}
    for s in slots:
        if not isinstance(s, dict) or not isinstance(s.get("id"), str) or not _SID.fullmatch(s["id"]):
            out.append(Problem(None, "id", "malformed", "A slot has no valid id."))
            continue
        if s["id"] in by_id:
            out.append(Problem(s["id"], "id", "duplicate", "Two slots have the same id."))
            continue
        by_id[s["id"]] = s
    names = {}
    for sid, s in by_id.items():
        name = s.get("name")
        if not isinstance(name, str) or not name.strip():
            out.append(Problem(sid, "name", "required", "Give the slot a name."))
        elif len(name) > NAME_MAX:
            out.append(Problem(sid, "name", "too_long", f"Use up to {NAME_MAX} characters."))
        elif name.strip().casefold() in names:
            out.append(Problem(sid, "name", "duplicate", f"Another slot is called {name.strip()}."))
        else:
            names[name.strip().casefold()] = sid
        if _pair(s.get("dur"), *DUR_RANGE) is None:
            out.append(Problem(sid, "dur", "range",
                               f"On for {DUR_RANGE[0]} to {DUR_RANGE[1]} min, the smaller number first."))
        if s.get("after"):
            if s["after"] == sid:
                out.append(Problem(sid, "after", "self", "A slot can\u2019t start after itself."))
            elif s["after"] not in by_id:
                out.append(Problem(sid, "after", "unknown", "It starts after a slot that doesn\u2019t exist."))
            if s.get("edge") not in EDGES:
                out.append(Problem(sid, "edge", "malformed", "Pick whether it follows the start or the end."))
            if _pair(s.get("gap"), *GAP_RANGE) is None:
                out.append(Problem(sid, "gap", "range",
                                   f"{GAP_RANGE[0]} to {GAP_RANGE[1]} min later, the smaller number first."))
        else:
            w = s.get("window")
            ok = isinstance(w, (list, tuple)) and len(w) == 2
            lo, hi = (hm_minutes(w[0]), hm_minutes(w[1])) if ok else (None, None)
            if lo is None or hi is None:
                out.append(Problem(sid, "window", "malformed", "Give a start window like 5:15 PM to 5:45 PM."))
            elif lo > hi:
                out.append(Problem(sid, "window", "order", "The window ends before it starts."))
            elif hi >= LAST_END_MIN:
                out.append(Problem(sid, "window", "range", "Start between noon and 1 AM."))
        lights = s.get("lights")
        if not isinstance(lights, list):
            out.append(Problem(sid, "lights", "malformed", "The slot\u2019s lights aren\u2019t a list."))
            continue
        if len(lights) > MAX_LIGHTS:
            out.append(Problem(sid, "lights", "too_many", f"A slot can have up to {MAX_LIGHTS} lights."))
        seen = set()
        for li in lights:
            eid = li.get("entity_id") if isinstance(li, dict) else None
            if not isinstance(eid, str) or not _EID.fullmatch(eid):
                out.append(Problem(sid, "lights", "malformed", "A light isn\u2019t a Home Assistant light."))
                continue
            if eid in seen:
                out.append(Problem(sid, "lights", "duplicate", "A light is in the slot twice.", light=eid))
            seen.add(eid)
            pct = li.get("pct")
            if pct is not None and (type(pct) is not int or not PCT_RANGE[0] <= pct <= PCT_RANGE[1]
                                    or pct % PCT_STEP):
                out.append(Problem(sid, "lights", "pct", "Brightness is 10% to 100% in steps of 10.", light=eid))
    for sid in sorted(_cycle_ids(by_id)):
        out.append(Problem(sid, "after", "cycle", "These slots start after each other in a loop."))
    start, end, box = _forms(list(by_id.values()))
    for sid in start:
        if _extreme(end[sid], box, max) > LAST_END_MIN:
            out.append(Problem(sid, "dur", "too_late", "It could still be on after 1 AM. Make it start or end earlier."))
    ids = [sid for sid in by_id if sid in start]
    for i, a in enumerate(ids):
        la = _light_ids(by_id[a])
        for b in ids[i + 1:]:
            shared = sorted(la & _light_ids(by_id[b]))
            if shared and can_overlap(a, b, start, end, box):
                for light in shared:
                    out.append(Problem(a, "lights", "overlap", "Also in another slot that can be on at the same time.",
                                       light=light, other=b))
                    out.append(Problem(b, "lights", "overlap", "Also in another slot that can be on at the same time.",
                                       light=light, other=a))
    return out


def _light_ids(slot):
    return {li["entity_id"] for li in slot.get("lights") or () if isinstance(li, dict) and li.get("entity_id")}


def dependents(slots, sid):
    """Slots that start after ``sid``."""
    return [s for s in slots if isinstance(s, dict) and s.get("after") == sid]


# --- one evening ---------------------------------------------------------------

def digest(slots):
    return hashlib.sha256(json.dumps(slots, sort_keys=True).encode()).hexdigest()[:16]


def generate(slots, evening, tz):
    """One evening's times: ``[{"slot", "name", "start", "end", "lights"}]`` (UTC),
    in start order. The same slots and evening always give the same times.
    ``slots`` must be valid (:func:`validate`)."""
    rng = random.Random(f"lived-in:{evening.isoformat()}:{digest(slots)}")
    by_id = {s["id"]: s for s in slots}
    order, seen = [], set()

    def visit(sid):
        if sid in seen:
            return
        if by_id[sid].get("after"):
            visit(by_id[sid]["after"])
        seen.add(sid)
        order.append(sid)

    for s in slots:
        visit(s["id"])
    midnight = datetime.combine(evening, datetime.min.time())
    times = {}
    for sid in order:
        s = by_id[sid]
        if s.get("after"):
            p = times[s["after"]]
            anchor = p["end"] if s["edge"] == "end" else p["start"]
            start = anchor + timedelta(seconds=rng.randint(s["gap"][0] * 60, s["gap"][1] * 60))
        else:
            lo, hi = hm_minutes(s["window"][0]), hm_minutes(s["window"][1])
            wall = midnight + timedelta(seconds=rng.randint(lo * 60, hi * 60))
            start = wall.replace(tzinfo=tz).astimezone(clock.UTC)
        end = start + timedelta(seconds=rng.randint(s["dur"][0] * 60, s["dur"][1] * 60))
        times[sid] = {"start": start, "end": end}
    return sorted(({"slot": sid, "name": by_id[sid]["name"], "start": t["start"], "end": t["end"],
                    "lights": [dict(li) for li in by_id[sid]["lights"]]} for sid, t in times.items()),
                  key=lambda x: (x["start"], x["slot"]))
