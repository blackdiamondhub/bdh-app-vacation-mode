"""The plan: checks over every possible evening, and each evening's times."""
from datetime import date, timedelta

from django.test import SimpleTestCase

from .. import clock, plan
from .base import LODGE, SUMMER, WINTER, local


def codes(problems, field=None):
    return sorted({p["code"] for p in problems if field is None or p["field"] == field})


def slot(sid, *, window=None, after=None, edge="end", gap=(0, 0), dur=(10, 10), lights=("light.a",), name=None):
    s = {"id": sid, "name": name or sid.title(), "dur": list(dur),
         "lights": [{"entity_id": e, "pct": 50} for e in lights]}
    if after:
        s.update(after=after, edge=edge, gap=list(gap))
    else:
        s["window"] = list(window or ("19:00", "19:30"))
    return s


class DefaultPlanTests(SimpleTestCase):
    def test_default_plan_is_valid(self):
        # Includes the correlated chain Cooking -> Dinner -> Clean-up, which
        # reuses the kitchen main lights: their bounds only stay apart because
        # Clean-up's start moves with Cooking's end.
        self.assertEqual(plan.validate(plan.default_slots()), [])

    def test_default_plan_has_the_ten_slots_of_the_design(self):
        names = [s["name"] for s in plan.default_slots()]
        self.assertEqual(names, ["Cooking", "Dinner", "Clean-up", "Living room", "Game area",
                                 "Kids\u2019 bedtime", "Kids\u2019 bath", "Master bedroom", "Master bath", "Reading"])
        reading = plan.default_slots()[-1]
        self.assertEqual(reading["lights"], [{"entity_id": "light.master_bedroom_left_reading_light", "pct": 40}])

    def test_default_evening_respects_windows_durations_and_chains(self):
        for evening in (WINTER, SUMMER, date(2027, 3, 14), date(2027, 11, 7)):
            got = {i["slot"]: i for i in plan.generate(plan.default_slots(), evening, LODGE)}
            cook, dinner, clean = got["cooking"], got["dinner"], got["clean_up"]
            self.assertGreaterEqual(cook["start"], local(evening, 17, 15))
            self.assertLessEqual(cook["start"], local(evening, 17, 45))
            self.assertTrue(timedelta(minutes=40) <= cook["end"] - cook["start"] <= timedelta(minutes=55))
            self.assertTrue(timedelta(0) <= dinner["start"] - cook["end"] <= timedelta(minutes=5))
            self.assertTrue(timedelta(0) <= clean["start"] - dinner["end"] <= timedelta(minutes=3))
            bath, bed = got["kids_bath"], got["kids_bedtime"]
            self.assertTrue(timedelta(0) <= bath["start"] - bed["start"] <= timedelta(minutes=5))
            self.assertEqual(got["reading"]["start"], got["master_bedroom"]["end"])
            # Overlap is allowed between slots with different lights.
            self.assertLess(got["game_area"]["start"], got["living_room"]["end"])
            # Nothing past 01:00.
            self.assertTrue(all(i["end"] <= local(evening, 1, 0, next_day=True) for i in got.values()))

    def test_spans_report_correlated_bounds(self):
        sp = plan.spans(plan.default_slots())
        self.assertEqual(sp["cooking"]["earliest_start"], 17 * 60 + 15)
        self.assertEqual(sp["dinner"]["earliest_start"], 17 * 60 + 15 + 40)
        self.assertEqual(sp["clean_up"]["latest_end"], 17 * 60 + 45 + 55 + 5 + 60 + 3 + 20)


class DeterminismTests(SimpleTestCase):
    def test_same_evening_same_times(self):
        a = plan.generate(plan.default_slots(), WINTER, LODGE)
        b = plan.generate(plan.default_slots(), WINTER, LODGE)
        self.assertEqual(a, b)

    def test_other_evenings_differ(self):
        a = plan.generate(plan.default_slots(), WINTER, LODGE)
        b = plan.generate(plan.default_slots(), WINTER + timedelta(days=1), LODGE)
        self.assertNotEqual([i["start"].time() for i in a], [i["start"].time() for i in b])

    def test_an_edit_changes_the_draw(self):
        slots = plan.default_slots()
        a = plan.generate(slots, WINTER, LODGE)
        slots[3]["dur"] = [150, 170]
        b = plan.generate(slots, WINTER, LODGE)
        self.assertNotEqual(a, b)

    def test_window_is_lodge_wall_clock_in_winter_and_summer(self):
        s = [slot("x", window=("19:00", "19:00"))]
        for evening in (WINTER, SUMMER):
            got = plan.generate(s, evening, LODGE)[0]
            self.assertEqual(got["start"], local(evening, 19, 0))
            # Sun Peaks is UTC-7 all year since BC's change.
            self.assertEqual(got["start"].hour, 2)

    def test_after_midnight_window_is_the_morning_after(self):
        got = plan.generate([slot("x", window=("00:30", "00:30"), dur=(10, 10))], WINTER, LODGE)[0]
        self.assertEqual(got["start"], local(WINTER, 0, 30, next_day=True))


class ValidationTests(SimpleTestCase):
    def test_unknown_reference(self):
        self.assertIn("unknown", codes(plan.validate([slot("a", after="nope")]), "after"))

    def test_self_reference(self):
        self.assertIn("self", codes(plan.validate([slot("a", after="a")]), "after"))

    def test_cycle(self):
        p = plan.validate([slot("a", after="b"), slot("b", after="c"), slot("c", after="a"),
                           slot("d", window=("19:00", "19:10"), lights=("light.z",))])
        self.assertEqual({x["slot"] for x in p if x["code"] == "cycle"}, {"a", "b", "c"})

    def test_ranges(self):
        bad = [
            slot("a", dur=(30, 10)),
            slot("b", dur=(0, 10), lights=("light.b",)),
            slot("c", after="a", gap=(5, 1), lights=("light.c",)),
            slot("d", window=("19:45", "19:15"), lights=("light.d",)),
            slot("e", window=("7pm", "8pm"), lights=("light.e",)),
        ]
        p = plan.validate(bad)
        self.assertIn("range", codes([x for x in p if x["slot"] == "a"]))
        self.assertIn("range", codes([x for x in p if x["slot"] == "b"]))
        self.assertIn("range", codes([x for x in p if x["slot"] == "c"]))
        self.assertIn("order", codes([x for x in p if x["slot"] == "d"]))
        self.assertIn("malformed", codes([x for x in p if x["slot"] == "e"]))

    def test_brightness_steps(self):
        s = slot("a")
        s["lights"] = [{"entity_id": "light.a", "pct": 45}, {"entity_id": "light.b", "pct": 0},
                       {"entity_id": "light.c", "pct": None}, {"entity_id": "light.d", "pct": 100}]
        p = [x for x in plan.validate([s]) if x["code"] == "pct"]
        self.assertEqual({x["light"] for x in p}, {"light.a", "light.b"})

    def test_names_and_lights(self):
        a = slot("a", name=" ")
        b = slot("b", lights=("light.b", "light.b"))
        c = slot("c", lights=("switch.x",))
        p = plan.validate([a, b, c])
        self.assertIn("required", codes(p, "name"))
        self.assertIn("duplicate", codes(p, "lights"))
        self.assertIn("malformed", codes(p, "lights"))

    def test_latest_end_after_one_am_rejected(self):
        p = plan.validate([slot("a", window=("23:30", "23:50"), dur=(60, 75))])
        self.assertIn("too_late", codes(p))
        # Exactly 01:00 at the latest is fine.
        self.assertEqual(plan.validate([slot("a", window=("23:30", "23:45"), dur=(60, 75))]), [])

    def test_latest_end_through_a_chain_after_one_am_rejected(self):
        p = plan.validate([slot("a", window=("22:00", "22:30")),
                           slot("b", after="a", gap=(0, 120), dur=(30, 60), lights=("light.b",))])
        self.assertEqual([x["slot"] for x in p if x["code"] == "too_late"], ["b"])

    def test_overlapping_windows_sharing_a_light_rejected(self):
        p = plan.validate([slot("a", window=("19:00", "19:30"), dur=(30, 60)),
                           slot("b", window=("19:45", "20:00"), dur=(10, 10))])
        self.assertEqual({(x["slot"], x["other"]) for x in p if x["code"] == "overlap"}, {("a", "b"), ("b", "a")})

    def test_touching_counts_as_overlap(self):
        p = plan.validate([slot("a", window=("19:00", "19:00"), dur=(30, 30)),
                           slot("b", window=("19:30", "19:30"), dur=(10, 10))])
        self.assertIn("overlap", codes(p))

    def test_zero_gap_chain_reusing_a_light_rejected(self):
        # A exact hand-off (B starts when A ends, same light) is a conflict:
        # there is no hand-off without an off; the light would be turned off by A
        # at the moment B wants it on.
        p = plan.validate([slot("a", window=("19:00", "19:10")),
                           slot("b", after="a", gap=(0, 0))])
        self.assertIn("overlap", codes(p))

    def test_chain_with_a_middle_slot_keeps_the_correlation(self):
        # c follows b which follows a: c always starts >= 5 min after a ends.
        s = [slot("a", window=("19:00", "20:00"), dur=(10, 50)),
             slot("b", after="a", gap=(0, 0), dur=(5, 5), lights=("light.b",)),
             slot("c", after="b", gap=(0, 10), dur=(10, 10))]
        self.assertEqual(plan.validate(s), [])
        # Independent windows with the same ranges would overlap.
        s2 = [slot("a", window=("19:00", "20:00"), dur=(10, 50)),
              slot("c", window=("19:15", "21:05"), dur=(10, 10))]
        self.assertIn("overlap", codes(plan.validate(s2)))

    def test_start_edge_chain_sharing_a_light_rejected(self):
        p = plan.validate([slot("a", window=("19:00", "19:10"), dur=(30, 40)),
                           slot("b", after="a", edge="start", gap=(5, 10))])
        self.assertIn("overlap", codes(p))

    def test_malformed_input(self):
        self.assertEqual(codes(plan.validate("x")), ["malformed"])
        self.assertIn("duplicate", codes(plan.validate([slot("a"), slot("a")])))
        self.assertIn("too_many", codes(plan.validate([slot(f"s{i}", lights=(f"light.l{i}",)) for i in range(21)])))

    def test_hm_minutes(self):
        self.assertEqual(plan.hm_minutes("17:15"), 17 * 60 + 15)
        self.assertEqual(plan.hm_minutes("00:30"), 24 * 60 + 30)
        self.assertEqual(plan.hm_minutes("12:00"), 12 * 60)
        self.assertIsNone(plan.hm_minutes("24:00"))
        self.assertIsNone(plan.hm_minutes("5 pm"))


class OverlapMathTests(SimpleTestCase):
    """can_overlap is exact: compare with brute force over the box corners and a grid."""

    def brute(self, slots, a, b):
        start, end, box = plan._forms(slots)
        keys = sorted(box)
        import itertools
        grids = [sorted({lo, hi, (lo + hi) // 2, lo + (hi - lo) // 3}) for lo, hi in (box[k] for k in keys)]
        for combo in itertools.product(*grids):
            v = dict(zip(keys, combo))
            ev = lambda f: f[1] + sum(c * v[k] for k, c in f[0].items())  # noqa: E731
            if max(ev(start[a]) - ev(end[b]), ev(start[b]) - ev(end[a])) <= 0:
                return True
        return False

    def test_matches_brute_force(self):
        import random
        rng = random.Random(7)
        for _ in range(150):
            a0, a1 = sorted(rng.sample(range(17 * 60, 21 * 60, 5), 2))
            slots = [
                {"id": "a", "name": "A", "window": [f"{a0 // 60}:{a0 % 60:02d}", f"{a1 // 60}:{a1 % 60:02d}"],
                 "dur": sorted(rng.sample(range(5, 90, 5), 2)), "lights": []},
                {"id": "b", "name": "B", "after": "a", "edge": rng.choice(plan.EDGES),
                 "gap": sorted(rng.sample(range(0, 60, 5), 2)), "dur": sorted(rng.sample(range(5, 60, 5), 2)),
                 "lights": []},
                {"id": "c", "name": "C", "after": rng.choice("ab"), "edge": rng.choice(plan.EDGES),
                 "gap": sorted(rng.sample(range(0, 60, 5), 2)), "dur": sorted(rng.sample(range(5, 60, 5), 2)),
                 "lights": []},
            ]
            start, end, box = plan._forms(slots)
            for x, y in (("a", "b"), ("a", "c"), ("b", "c")):
                exact = plan.can_overlap(x, y, start, end, box)
                if exact != self.brute(slots, x, y):
                    # The grid can miss a touching point the exact test finds;
                    # it must never find an overlap the exact test misses.
                    self.assertTrue(exact, (slots, x, y))


class ClockTests(SimpleTestCase):
    def test_evening_of(self):
        self.assertEqual(clock.evening_of(local(WINTER, 12, 0), LODGE), WINTER)
        self.assertEqual(clock.evening_of(local(WINTER, 23, 59), LODGE), WINTER)
        self.assertEqual(clock.evening_of(local(WINTER, 0, 30, next_day=True), LODGE), WINTER)
        self.assertEqual(clock.evening_of(local(WINTER, 11, 59, next_day=True), LODGE), WINTER)

    def test_lodge_is_utc_minus_7_winter_and_summer(self):
        for d in (WINTER, SUMMER):
            self.assertEqual(clock.at(d, clock.START_CUTOFF, LODGE, next_day=True).hour, 8)

    def test_missing_or_unknown_zone_is_an_error_not_utc(self):
        with self.assertRaises(clock.TzError) as cm:
            clock.zone_from_name("")
        self.assertEqual(cm.exception.reason, "not_set")
        with self.assertRaises(clock.TzError) as cm:
            clock.zone_from_name("Mars/Olympus_Mons")
        self.assertEqual(cm.exception.reason, "unknown")
        self.assertEqual(clock.zone_from_name("America/Vancouver").key, "America/Vancouver")

    def test_zone_reads_the_hub_location_not_the_sdk_fallback(self):
        from unittest import mock
        clock.reset()
        self.addCleanup(clock.reset)
        with mock.patch("bdh_sdk.location.location", return_value=None):
            with self.assertRaises(clock.TzError):
                clock.zone()
        clock.reset()
        loc = mock.Mock(timezone="Not/AZone")
        with mock.patch("bdh_sdk.location.location", return_value=loc):
            with self.assertRaises(clock.TzError):
                clock.zone()
        clock.reset()
        loc = mock.Mock(timezone="America/Vancouver")
        with mock.patch("bdh_sdk.location.location", return_value=loc):
            self.assertEqual(clock.zone().key, "America/Vancouver")
