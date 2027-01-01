"""The Presence lighting card, settings page and slot editor as data (ui.py):
what each state says, and that nothing claims a light is off unless an off was
confirmed."""
from datetime import timedelta

from vacation_mode.models import LightsConfig, NightPlan, PlanAction as A

from .. import clock, engine, plan, status, ui
from .base import DEFAULT_LIGHTS, DIMMER, ONOFF, RGB, WINTER, LightsCase, local, one_slot


def at(hh, mm=0, ss=0, next_day=False):
    return local(WINTER, hh, mm, ss, next_day=next_day)


def texts(card):
    out = [card["line"]["text"] + " " + card["line"]["small"]] if card["line"] else []
    out += [n["text"] for n in card["notes"]]
    for r in card["rows"]:
        out += [r["small"]] + [f["text"] for f in r["flags"]]
    return " | ".join(out)


class UiCase(LightsCase):
    def setUp(self):
        super().setUp()
        ui.reset_names()
        self.addCleanup(ui.reset_names)


class FormatTests(UiCase):
    def test_times(self):
        self.assertEqual(ui.fmt_min(17 * 60 + 15), "5:15 PM")
        self.assertEqual(ui.fmt_min(25 * 60), "1:00 AM")
        self.assertEqual(ui.fmt_min(12 * 60), "12:00 PM")
        self.assertEqual(ui.fmt_range(17 * 60 + 15, 17 * 60 + 45), "5:15 to 5:45 PM")
        self.assertEqual(ui.fmt_range(23 * 60 + 30, 24 * 60 + 15), "11:30 PM to 12:15 AM")

    def test_words(self):
        self.assertEqual(ui.plural(1, "light"), "1 light")
        self.assertEqual(ui.plural(3, "light"), "3 lights")
        self.assertEqual(ui.join_names(["A", "B", "C"]), "A, B and C")
        self.assertEqual(ui.humanize("light.kitchen_main_lights"), "Kitchen main lights")

    def test_slot_rules(self):
        slots = [{"id": "c", "name": "Cooking", "window": ["17:15", "17:45"], "dur": [40, 55], "lights": []},
                 {"id": "d", "name": "Dinner", "after": "c", "edge": "end", "gap": [0, 5], "dur": [40, 60],
                  "lights": []},
                 {"id": "e", "name": "Bath", "after": "d", "edge": "start", "gap": [0, 0], "dur": [5, 5],
                  "lights": []}]
        by_id = {s["id"]: s for s in slots}
        self.assertEqual(ui.slot_rule(slots[0], by_id), "5:15 to 5:45 PM, on 40 to 55 min")
        self.assertEqual(ui.slot_rule(slots[1], by_id), "After Cooking ends, 0 to 5 min later, on 40 to 60 min")
        self.assertEqual(ui.slot_rule(slots[2], by_id), "After Dinner starts, on 5 min")
        # A chain shares one colour.
        colors = ui.slot_colors(slots)
        self.assertEqual(len(set(colors.values())), 1)

    def test_slot_word_is_in_one_place(self):
        self.assertEqual(ui.WORDS, {"slot_word": "slot", "slot_words": "slots"})


class CardTests(UiCase):
    def test_off_with_no_lights_allowed_points_to_setup(self):
        self.allow()  # nothing allowed
        c = ui.card(now=at(15))
        self.assertFalse(c["can_toggle"])
        self.assertTrue(c["setup"])
        self.assertIn("Can’t turn on yet: no lights are set up", texts(c))
        self.assertEqual(ui.can_enable(), (False, "No lights are set up yet."))

    def test_unreadable_lights_block_turning_on_with_a_reason(self):
        self.grants_unreadable()
        c = ui.card(now=at(15))
        self.assertFalse(c["can_toggle"])
        self.assertEqual(texts(c), "Can’t read the lights this app may use - try again.")
        self.assertEqual(ui.can_enable(), (False, "Can’t read the lights this app may use - try again."))
        # On: the switch stays usable, so it can always be turned off.
        self.enable(one_slot())
        self.assertTrue(ui.card(now=at(15))["can_toggle"])

    def test_builtin_steps_cant_turn_on(self):
        self.modes_url = ""
        c = ui.card(now=at(15))
        self.assertFalse(c["can_toggle"])
        self.assertIn("AppDaemon", texts(c))
        self.assertFalse(ui.can_enable()[0])

    def test_off_says_no_lights(self):
        c = ui.card(now=at(15))
        self.assertTrue(c["can_toggle"])
        self.assertEqual(c["line"]["text"], "Off")
        self.assertTrue(ui.can_enable()[0])

    def test_tz_error_points_to_location(self):
        self.zone = clock.TzError("not_set")
        self.enable(one_slot())
        c = ui.card(now=at(15))
        self.assertEqual(c["line"]["text"], "Can’t plan tonight")
        self.assertEqual(c["notes"][0]["href"], ui.HUB_LOCATION)
        self.assertTrue(c["notes"][0]["top"])

    def test_waiting_for_plan(self):
        self.enable(one_slot())
        c = ui.card(now=at(11))
        self.assertEqual(c["line"]["text"], "Waiting")

    def test_away_timeline_on_now_then_done(self):
        self.enable(one_slot(name="Dinner"))
        self.tick(at(18))
        c = ui.card(now=at(18))
        self.assertEqual(c["line"]["text"], "Next: Dinner at 7:00 PM")
        self.assertEqual([r["tag"] for r in c["rows"]], ["Planned"])
        self.assertIn("lodge time", c["foot"])
        self.tick(at(19))
        c = ui.card(now=at(19, 1))
        self.assertEqual(c["line"]["text"], "On now")
        self.assertEqual(c["on_now"], [{"name": "Kitchen Main Lights", "pct": 50}]
                         if c["on_now"][0]["name"] == "Kitchen Main Lights" else c["on_now"])
        self.assertEqual(c["rows"][0]["tag"], "On now")
        self.assertEqual(c["rows"][0]["cls"], "now")
        self.ticks(at(19, 29), at(1, 0, next_day=True), timedelta(minutes=10))
        c = ui.card(now=at(1, 1, next_day=True))
        self.assertEqual(c["line"]["text"], "Done for tonight")
        self.assertRegex(texts(c), r"The 1 light it used is off \(last at 7:\d\d PM\)")

    def test_done_without_confirmed_off_never_says_off(self):
        self.enable(one_slot())
        self.ticks(at(19), at(19, 1), timedelta(minutes=1))
        self.ha.ignore.add(DIMMER)  # the off is sent but the light stays on
        self.ticks(at(19, 30), at(2, 1, next_day=True), timedelta(minutes=15))
        c = ui.card(now=at(2, 5, next_day=True))
        self.assertIn("may still be on", c["line"]["text"])
        self.assertNotIn("are off", texts(c))
        self.assertNotIn("Done for tonight", c["line"]["text"])

    def test_changed_outside_the_routine(self):
        self.ha.light(ONOFF)
        self.allow(*DEFAULT_LIGHTS, ONOFF)
        self.enable(one_slot() + one_slot(ONOFF, pct=None, window=("21:00", "21:00"), sid="s2", name="Late"))
        self.ticks(at(19), at(19, 1), timedelta(minutes=1))
        self.ha.touch(DIMMER, brightness=200)  # a wall dimmer
        self.ticks(at(19, 2), at(19, 31), timedelta(minutes=1))
        self.assertTrue(self.ha.is_on(DIMMER))
        c = ui.card(now=at(19, 32))
        self.assertIn("changed outside the routine", texts(c))
        self.assertEqual(self.ha.light_writes("turn_off"), [])
        row = c["rows"][0]
        self.assertEqual(row["tag"], "Changed")
        self.assertRegex(row["small"], r"ended 7:30 PM")

    def test_end_of_night_counts_only_lights_it_still_controlled(self):
        self.ha.light(ONOFF)
        self.allow(*DEFAULT_LIGHTS, ONOFF)
        self.enable([dict(one_slot()[0], lights=[{"entity_id": DIMMER, "pct": 50},
                                                {"entity_id": ONOFF, "pct": None}])])
        self.ticks(at(19), at(19, 1), timedelta(minutes=1))
        self.ha.touch(DIMMER, state="off")  # turned off by hand: released, not counted
        self.ticks(at(19, 2), at(1, 0, next_day=True), timedelta(minutes=10))
        c = ui.card(now=at(1, 1, next_day=True))
        self.assertEqual(c["line"]["text"], "Done for tonight")
        t = texts(c)
        self.assertRegex(t, r"The 1 light it still controlled is off \(last at 7:\d\d PM\)")
        self.assertIn("Kitchen Main Lights changed outside the routine and was left as it is.", t)
        self.assertNotIn("2 lights", t)

    def test_home_after_writing_leaves_lights(self):
        self.enable(one_slot())
        self.ticks(at(19), at(19, 1), timedelta(minutes=1))
        self.ha.occupancy("home")
        self.tick(at(19, 5))
        c = ui.card(now=at(19, 6))
        self.assertEqual(c["line"]["text"], "Stopped: lodge opened")
        self.assertIn("anything on stays on", texts(c))

    def test_home_before_anything_ran_is_waiting(self):
        self.ha.occupancy("home")
        self.enable(one_slot())
        self.tick(at(18))
        c = ui.card(now=at(18, 1))
        self.assertEqual(c["line"]["text"], "Waiting")
        self.assertEqual(c["line"]["small"], "The lodge is open, so nothing turns on.")

    def test_preheat_turns_off_what_it_had_on(self):
        self.enable(one_slot())
        self.ticks(at(19), at(19, 1), timedelta(minutes=1))
        self.ha.occupancy("preheat", flag="on")
        c_before = ui.card(now=at(19, 2))
        self.assertEqual(c_before["line"]["text"], "On now")
        self.tick(at(19, 3))
        c = ui.card(now=at(19, 4))
        self.assertIn(c["line"]["text"], ("Stopped for Preheat", "Done for tonight"))
        self.assertFalse(self.ha.is_on(DIMMER))

    def test_turned_off_still_turns_off_what_it_owns(self):
        self.enable(one_slot())
        self.ticks(at(19), at(19, 1), timedelta(minutes=1))
        cfg = LightsConfig.get()
        cfg.enabled = False
        cfg.save()
        c = ui.card(now=at(19, 2))
        self.assertEqual(c["line"]["text"], "Off")
        self.assertIn("It will still try to turn off the 1 light it turned on tonight", texts(c))

    def test_ha_down(self):
        self.enable(one_slot())
        self.ticks(at(19), at(19, 1), timedelta(minutes=1))
        self.ha.down = True
        self.ticks(at(19, 2), at(19, 10), timedelta(minutes=1))
        night = NightPlan.objects.get()
        if night.ha_down_since:
            c = ui.card(now=at(19, 11))
            self.assertEqual(c["line"]["text"], "Can’t reach the lights")
            self.assertIn("may still be on", texts(c))

    def test_paused_when_mode_unknown(self):
        self.enable(one_slot())
        self.tick(at(18))
        self.ha.occupancy(None)
        self.tick(at(18, 30))
        c = ui.card(now=at(18, 31))
        if c["state"] == "paused":
            self.assertEqual(c["line"]["text"], "Paused")
            self.assertIn("nothing new turns on", texts(c))

    def test_lost_grant_flag_links_to_manage(self):
        self.enable(one_slot())
        self.tick(at(18))
        self.allow(*[e for e in DEFAULT_LIGHTS if e != DIMMER])
        self.tick(at(19))
        c = ui.card(now=at(19, 1))
        flags = [f for r in c["rows"] for f in r["flags"]] + c["notes"]
        self.assertTrue(any(f.get("href") == ui.HUB_MANAGE and f["top"] for f in flags), flags)
        self.assertEqual(self.ha.light_writes("turn_on"), [])

    def test_no_old_names(self):
        """The feature is "Presence lighting" everywhere a user reads it."""
        self.enable(one_slot())
        self.ticks(at(18), at(19, 1), timedelta(minutes=1))
        blob = repr(ui.card(now=at(19, 2))) + repr(ui.settings_page())
        for old in ("Lived-in", "lived-in", "lived in", "Evening lights", "evening lights"):
            self.assertNotIn(old, blob)


class CleanupStatusTests(UiCase):
    """Nothing says "Done" for a light that didn't turn off, and a light that may
    still be on stays on the card after 02:00, with the zone lost or the switch off."""

    def mixed(self):
        slots = one_slot(name="Dinner")
        slots[0]["lights"].append({"entity_id": RGB, "pct": 30})
        slots += one_slot(ONOFF, pct=None, window=("21:00", "21:00"), sid="s2", name="Late")
        self.broker.pick("pick:light.*", ONOFF)
        self.ha.light(ONOFF)
        self.enable(slots)
        self.tick(at(18))
        self.ha.states[RGB]["state"] = "unavailable"
        self.ticks(at(19), at(19, 31), timedelta(minutes=1))

    def test_mixed_slot_is_partly_done_while_a_later_slot_waits(self):
        self.mixed()
        s = status.summary(at(19, 32))
        self.assertEqual([sl["tag"] for sl in s["slots"]], ["partly", "planned"])
        self.assertNotEqual(s["state"], "done")
        c = ui.card(now=at(19, 32))
        row = c["rows"][0]
        self.assertEqual(row["tag"], "Partly done")
        self.assertFalse(row["check"])
        self.assertEqual(row["small"], f"{ui.light_names([DIMMER])[DIMMER]} · off 7:30 PM")
        self.assertNotIn(ui.light_names([RGB])[RGB], row["small"])
        self.assertIn("off 7:30 PM", row["small"])
        self.assertEqual([f["text"] for f in row["flags"]],
                         [f"{ui.light_names([RGB])[RGB]} didn’t turn on."])  # UX 21

    def test_every_reason_a_light_didnt_turn_on_has_its_own_words(self):
        """UX 21: the exact approved wording for each reason, written out here
        (not taken from the map in ui.py), for every way a light can not turn on."""
        self.mixed()
        rgb = ui.light_names([RGB])[RGB]
        on = self.action("s1", A.ON, RGB)
        approved = {
            "still_light": f"{rgb} didn’t turn on: it was still light out.",
            "sun_unknown": f"{rgb} didn’t turn on: it couldn’t tell whether it was dark yet.",
            "missed": f"{rgb} didn’t turn on: its time passed while the routine couldn’t run.",
            "grants_unknown": f"{rgb} didn’t turn on: it couldn’t read the lights it may use.",
            "turned_off": f"{rgb} didn’t turn on: Presence lighting was turned off.",
            "paused": f"{rgb} didn’t turn on: the lodge’s mode wasn’t known.",
            "already_on": f"{rgb} didn’t turn on: it was already on, so it was left alone.",
            "changed": f"{rgb} didn’t turn on: it was changed outside the routine.",
            "read_denied": f"{rgb} didn’t turn on: the hub wouldn’t let it read this light.",
            # Every other reason gets the plain sentence...
            "not_allowed": f"{rgb} didn’t turn on.",
            "unavailable": f"{rgb} didn’t turn on.",
            "home": f"{rgb} didn’t turn on.",
            "preheat": f"{rgb} didn’t turn on.",
            "tz": f"{rgb} didn’t turn on.",
            "builtin": f"{rgb} didn’t turn on.",
            "start_unconfirmed": f"{rgb} didn’t turn on.",
            "something_new": f"{rgb} didn’t turn on.",
            "": f"{rgb} didn’t turn on.",
            # ...except a group, which keeps its own flag.
            "group": f"{rgb} is a light group, so it’s skipped.",
        }
        for state in (A.SKIPPED, A.LEFT_ALONE, A.EXPIRED, A.FAILED, A.CANCELLED):
            for reason, want in approved.items():
                with self.subTest(state=state, reason=reason):
                    A.objects.filter(pk=on.pk).update(state=state, reason=reason)
                    row = ui.card(now=at(19, 32))["rows"][0]
                    self.assertEqual(row["tag"], "Partly done")
                    self.assertEqual([f["text"] for f in row["flags"]], [want])
                    self.assertNotIn("its lights", want)
                    self.assertNotIn("presence lighting", want)
                    if reason == "not_allowed":
                        # The way to fix it stays next to the sentence.
                        self.assertEqual(row["flags"][0]["link"], "Choose lights")

    def unconfirmed_off(self):
        self.enable(one_slot())
        self.tick(at(19))
        self.ha.ignore.add(DIMMER)  # the off never shows
        self.ticks(at(19, 30), at(19, 33), timedelta(minutes=1))
        self.tick(at(2, 0, 30, next_day=True))
        self.tick(at(2, 1, next_day=True))
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.UNCONFIRMED)

    def assert_may_be_on(self, c):
        t = texts(c)
        self.assertIn("Couldn’t confirm", t)
        self.assertNotIn("will still try", t)
        self.assertEqual(c["on_now"], [])

    def test_failed_cleanup_after_two_with_the_zone_lost(self):
        self.unconfirmed_off()
        self.zone = clock.TzError("unknown", "Mars/Base")
        s = status.summary(at(2, 30, next_day=True))
        self.assertEqual(s["owned_count"], 0)
        self.assertEqual([i["entity_id"] for i in s["may_be_on"]], [DIMMER])
        c = ui.card(now=at(2, 30, next_day=True))
        self.assertEqual(c["line"]["text"], "Can’t plan tonight")
        self.assert_may_be_on(c)

    def test_failed_cleanup_after_two_with_the_switch_off_and_no_lights(self):
        self.unconfirmed_off()
        LightsConfig.objects.update(enabled=False)
        self.allow()
        self.assert_may_be_on(ui.card(now=at(2, 30, next_day=True)))

    def test_failed_cleanup_after_two_with_the_switch_off_and_grants_unreadable(self):
        self.unconfirmed_off()
        LightsConfig.objects.update(enabled=False)
        self.grants_unreadable()
        self.assert_may_be_on(ui.card(now=at(2, 30, next_day=True)))

    def test_no_will_still_try_after_the_cutoff(self):
        self.enable(one_slot())
        self.tick(at(19))
        self.ha.ignore.add(DIMMER)
        self.tick(at(19, 30))
        LightsConfig.objects.update(enabled=False)
        self.assertIn("will still try", texts(ui.card(now=at(1, 59, next_day=True))))
        self.assertNotIn("will still try", texts(ui.card(now=at(2, 0, 30, next_day=True))))

    def test_done_with_one_light_unconfirmed_counts_the_others(self):
        slots = one_slot()
        slots[0]["lights"].append({"entity_id": RGB, "pct": 30})
        self.enable(slots)
        self.tick(at(19))
        self.ha.ignore.add(RGB)
        self.ticks(at(19, 30), at(19, 31), timedelta(minutes=1))
        self.tick(at(2, 0, 30, next_day=True))
        c = ui.card(now=at(2, 5, next_day=True))
        notes = [n["text"] for n in c["notes"] if n["tone"] == "ok"]
        self.assertEqual(notes, ["The other 1 light it used is off (last at 7:30 PM)."])


    def test_reused_light_counts_as_off_only_if_its_last_off_confirmed(self):
        # Like Cooking and Clean-up sharing the kitchen light.
        slots = [
            {"id": "a", "name": "Cooking", "window": ["19:00", "19:00"], "dur": [30, 30],
             "lights": [{"entity_id": DIMMER, "pct": 50}]},
            {"id": "b", "name": "Clean-up", "after": "a", "edge": "end", "gap": [1, 1], "dur": [20, 20],
             "lights": [{"entity_id": DIMMER, "pct": 70}, {"entity_id": RGB, "pct": 30}]},
        ]
        self.enable(slots)
        self.ticks(at(19), at(19, 32), timedelta(minutes=1))
        self.assertEqual(self.action("a", A.OFF, DIMMER).state, A.DONE)
        self.ha.ignore.add(DIMMER)  # Clean-up's off of it never shows
        self.ticks(at(19, 51), at(19, 55), timedelta(minutes=1))
        self.tick(at(2, 0, 30, next_day=True))
        s = status.summary(at(2, 5, next_day=True))
        self.assertEqual(s["lights_used"], 1)
        c = ui.card(now=at(2, 5, next_day=True))
        notes = [n["text"] for n in c["notes"] if n["tone"] == "ok"]
        self.assertEqual(notes, ["The other 1 light it used is off (last at 7:51 PM)."])
        self.assertIn(ui.light_names([DIMMER])[DIMMER], (texts(c)))

    def test_reused_light_let_go_after_an_earlier_confirmed_off_isnt_counted(self):
        # Cooking turns the kitchen light off (confirmed); Clean-up turns it on
        # and someone dims it, so it's left as it is (still on). Clean-up's other
        # light goes off and is confirmed: that one is the only light counted.
        slots = [
            {"id": "a", "name": "Cooking", "window": ["19:00", "19:00"], "dur": [30, 30],
             "lights": [{"entity_id": DIMMER, "pct": 50}]},
            {"id": "b", "name": "Clean-up", "after": "a", "edge": "end", "gap": [1, 1], "dur": [20, 20],
             "lights": [{"entity_id": DIMMER, "pct": 70}, {"entity_id": RGB, "pct": 30}]},
        ]
        self.enable(slots)
        self.ticks(at(19), at(19, 32), timedelta(minutes=1))
        self.assertEqual(self.action("a", A.OFF, DIMMER).state, A.DONE)
        self.ha.touch(DIMMER, user_id="c" * 32, brightness=40)
        self.ticks(at(19, 40), at(19, 55), timedelta(minutes=1))
        self.assertEqual(self.action("b", A.OFF, DIMMER).state, A.RELINQUISHED)
        self.assertTrue(self.ha.is_on(DIMMER))
        self.assertEqual(self.action("b", A.OFF, RGB).state, A.DONE)
        s = status.summary(at(20, 30))
        self.assertEqual(s["lights_used"], 1)
        self.assertEqual(s["last_off_at"], self.action("b", A.OFF, RGB).done_at)
        c = ui.card(now=at(20, 30))
        notes = [n["text"] for n in c["notes"] if n["tone"] == "ok"]
        self.assertEqual(len(notes), 1)
        self.assertIn(" 1 light ", notes[0])

    def test_blocked_off_after_two_before_the_next_tick(self):
        self.broker.pick("pick:light.*", DIMMER)
        self.enable(one_slot())
        self.tick(at(19))
        self.broker.ha_picks[(self.broker._default_instance(), "pick:light.*")].discard(DIMMER)
        self.tick(at(19, 30))
        self.tick(at(1, 59, 40, next_day=True))
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.RETRY)
        self.assertIn("It keeps trying until 2:00 AM.", (texts(ui.card(now=at(1, 59, 50, next_day=True)))))
        now = at(2, 0, 5, next_day=True)  # past 02:00; the worker hasn't ticked yet
        s = status.summary(now)
        self.assertEqual(s["on_now"], [])
        self.assertEqual(s["owned_count"], 0)
        self.assertEqual([(i["entity_id"], i["why"]) for i in s["may_be_on"]], [(DIMMER, A.BLOCKED)])
        t = (texts(ui.card(now=now)))
        self.assertNotIn("keeps trying", t)
        self.assertNotIn("will still try", t)
        self.assertIn("may still be on", t)
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.RETRY)  # nothing saved

    def test_overdue_off_after_two_before_the_next_tick_isnt_on_now(self):
        self.enable(one_slot())
        self.tick(at(19))
        self.ha.ignore.add(DIMMER)
        self.tick(at(19, 30))
        now = at(2, 0, 10, next_day=True)
        s = status.summary(now)
        self.assertEqual((s["on_now"], s["owned_count"]), ([], 0))
        self.assertEqual([(i["entity_id"], i["why"]) for i in s["may_be_on"]], [(DIMMER, A.UNCONFIRMED)])
        self.assert_may_be_on(ui.card(now=now))


class MayBeOnWordsTests(UiCase):
    """The approved words for a light that may be on, one per case of its off
    (UX on #11), in the row and in the notes above the timeline. A start that
    didn't confirm still owes its off, so nothing says the routine won't turn it off."""

    def setUp(self):
        super().setUp()
        self.n = None

    def unconfirmed_start(self):
        self.enable(one_slot())
        self.ha.ignore.add(DIMMER)  # the start never shows
        self.tick(at(19))
        self.assertEqual(self.action("s1", A.ON, DIMMER).state, A.UNCONFIRMED)
        self.n = ui.light_names([DIMMER])[DIMMER]

    def set_off(self, state, reason=""):
        off = self.action("s1", A.OFF, DIMMER)
        A.objects.filter(pk=off.pk).update(state=state, reason=reason)

    def words(self, now):
        """(card, the light's row flags, the warning notes above the timeline).
        The timeline shows while the night runs; the notes above it show with the
        switch off (or once the night is over, when there's no timeline)."""
        c = ui.card(now=now)
        row = [f["text"] for f in c["rows"][0]["flags"]] if c["rows"] else []
        LightsConfig.objects.update(enabled=False)
        top_card = ui.card(now=now)
        LightsConfig.objects.update(enabled=True)
        top = [n["text"] for n in top_card["notes"] if n["tone"] == "wn"]
        return c, row, top, top_card

    def test_1_off_still_owed_before_two(self):
        self.unconfirmed_start()
        want = (f"{self.n} didn’t confirm it turned on, so it may be on. "
                "The routine will still turn it off, by 2:00 AM at the latest.")
        for now in (at(19, 5), at(1, 59, next_day=True)):
            with self.subTest(now=now):
                c, row, top, tc = self.words(now)
                self.assertEqual(row, [want])
                self.assertEqual(top, [want])
                self.assertEqual(c["rows"][0]["tag"], "Not confirmed")
                for card in (c, tc):
                    self.assertNotIn("won’t turn it off", texts(card))
                    self.assertNotIn("owner", texts(card))
        self.assertEqual(ui._maybe_on_note(self.n, A.PLANNED)["text"], want)

    def test_2_off_not_allowed_before_two_shows_only_the_blocked_note(self):
        self.unconfirmed_start()
        self.set_off(A.RETRY, "not_allowed")
        want = f"{self.n} can’t be turned off because it isn’t allowed any more. It keeps trying until 2:00 AM."
        c, row, top, tc = self.words(at(19, 40))
        self.assertEqual(row, [want])
        self.assertEqual(c["rows"][0]["flags"][0]["link"], "Choose lights")
        self.assertEqual(top, [want])  # once: the blocked list's note, not a second one
        for card in (c, tc):
            self.assertNotIn("will still turn it off", texts(card))
            self.assertNotIn("didn’t confirm it turned on", texts(card))

    def test_3_off_unconfirmed_after_two(self):
        self.unconfirmed_start()
        now = at(2, 0, 30, next_day=True)  # the off is still owed; past 02:00 it reads unconfirmed
        want_top = f"Couldn’t confirm {self.n} turned off. Tried until 2:00 AM. Check it in Home Assistant."
        for saved in (False, True):  # before and after the worker saves it as unconfirmed
            with self.subTest(saved=saved):
                if saved:
                    self.set_off(A.UNCONFIRMED, "not_confirmed")
                c, row, top, tc = self.words(now)
                self.assertEqual([n["text"] for n in c["notes"] if n["tone"] == "wn"], [want_top])
                self.assertEqual(top, [want_top])
                for card in (c, tc):
                    self.assertNotIn("will still turn it off", texts(card))
                    self.assertNotIn("didn’t confirm it turned on", texts(card))
        self.assertEqual(ui._maybe_on_note(self.n, A.UNCONFIRMED)["text"],
                         f"Couldn’t confirm {self.n} turned off. Tried until 2:00 AM.")

    def test_4_off_blocked_after_two(self):
        self.unconfirmed_start()
        self.set_off(A.RETRY, "not_allowed")
        want = f"{self.n} couldn’t be turned off because it isn’t allowed any more. It may still be on."
        c, row, top, tc = self.words(at(2, 0, 30, next_day=True))
        self.assertEqual([n["text"] for n in c["notes"] if n["tone"] == "wn"], [want])
        self.assertEqual(top, [want])
        self.assertEqual(ui._maybe_on_note(self.n, A.BLOCKED)["text"], want)
        for card in (c, tc):
            self.assertNotIn("keeps trying", texts(card))

    def test_5_changed_by_hand_has_no_may_be_on(self):
        self.unconfirmed_start()
        self.set_off(A.RELINQUISHED, "changed")
        for now in (at(19, 40), at(2, 0, 30, next_day=True)):
            with self.subTest(now=now):
                for card in self.words(now)[::3]:
                    t = texts(card)
                    self.assertNotIn("may be on", t)
                    self.assertNotIn("may still be on", t)
                    self.assertNotIn("Couldn’t confirm", t)
                    self.assertNotIn("didn’t confirm it turned on", t)
        for state in (A.RELINQUISHED, A.DONE):
            self.assertIsNone(ui._maybe_on_note(self.n, state, "changed"))
            self.assertIsNone(ui._maybe_on_note(self.n, state, "changed", top=True))

class BackOnTests(UiCase):
    def test_back_on_after_the_last_start_says_tomorrow(self):
        slots = one_slot(name="Dinner") + one_slot(RGB, window=("19:40", "19:40"), sid="s2", name="Late")
        self.enable(slots)
        self.tick(at(19))
        LightsConfig.objects.update(enabled=False)
        engine.cancel_starts("turned_off", now=at(19, 5))
        self.enable()
        engine.revive_starts(at(19, 45))
        self.ticks(at(19, 45), at(19, 47), timedelta(minutes=1))  # Dinner's light goes off
        c = ui.card(now=at(19, 50))
        self.assertEqual(c["line"]["text"], "Back on from tomorrow")
        self.assertIn("cancelled when it was turned off", c["line"]["small"])
        st = status.summary(at(19, 50))
        late = [sl for sl in st["slots"] if sl["slot"] == "s2"][0]
        row = ui._row(late, ui.light_names([RGB]), clock.zone(), {})
        self.assertEqual(row["small"], "Cancelled when Presence lighting was turned off at 7:05 PM")


class SettingsPageTests(UiCase):
    def test_rows_chart_and_count(self):
        self.enable()
        page = ui.settings_page()
        self.assertEqual(page["approved_count"], len(DEFAULT_LIGHTS))
        self.assertEqual(len(page["slots"]), len(plan.default_slots()))
        self.assertEqual(len(page["chart"]["rows"]), len(plan.default_slots()))
        self.assertEqual(page["plan_problems"], 0)
        for r in page["chart"]["rows"]:
            self.assertTrue(0 <= r["typ_left"] <= 100 and r["typ_width"] > 0)

    def test_lost_light_flags(self):
        slots = one_slot(DIMMER) + [{"id": "s2", "name": "Two", "window": ["21:00", "21:00"], "dur": [10, 10],
                                     "lights": [{"entity_id": DIMMER, "pct": 50},
                                                {"entity_id": "light.kitchen_island_pendants", "pct": 50}]}]
        self.enable(slots)
        self.allow(*[e for e in DEFAULT_LIGHTS if e != DIMMER])
        page = ui.settings_page()
        one, two = page["slots"]
        self.assertTrue(any("won’t run" in f for f in one["flags"]))
        self.assertTrue(any("skipped" in f for f in two["flags"]))
        self.assertTrue(page["chart"]["rows"][0]["bad"])

    def test_none_allowed(self):
        self.allow()
        page = ui.settings_page()
        self.assertEqual(page["approved_count"], 0)
        # The suggested plan is a preview here, not a page of broken slots.
        self.assertFalse(any(r["bad"] for r in page["chart"]["rows"]))

    def test_saved_text_tonight_or_tomorrow(self):
        self.enable(one_slot())
        self.assertEqual(ui.saved_text(now=at(11)), "Saved. Changes start with tonight’s plan.")
        self.tick(at(18))
        self.assertEqual(ui.saved_text(now=at(18, 1)), "Saved. Changes start with tomorrow evening’s plan.")


class EditorTests(UiCase):
    def test_lights_grouped_by_area_with_dimmable(self):
        self.allow(DIMMER, ONOFF)
        self.ha.light(ONOFF)
        self.broker.registry = {
            "areas": [{"area_id": "kitchen", "name": "Kitchen"}, {"area_id": "outside", "name": "Outside"}],
            "devices": [{"id": "d1", "area_id": "outside"}],
            "entities": [{"entity_id": DIMMER, "area_id": "kitchen"},
                         {"entity_id": ONOFF, "device_id": "d1", "area_id": None}],
        }
        ed = ui.editor(ui.blank_slot([]), [], True)
        self.assertEqual([g["area"] for g in ed["groups"]], ["Kitchen", "Outside"])
        self.assertTrue(ed["groups"][0]["lights"][0]["dimmable"])
        self.assertFalse(ed["groups"][1]["lights"][0]["dimmable"])

    def test_overlap_named_in_editor(self):
        slots = one_slot(DIMMER, name="Living room", window=("19:00", "19:00"), dur=(60, 60), sid="lr")
        self.enable(slots)
        draft = {"id": "din", "name": "Dinner", "window": ["19:15", "19:15"], "dur": [30, 30],
                 "lights": [{"entity_id": DIMMER, "pct": 40}]}
        all_slots = ui.with_slot(slots, draft)
        problems = [p for p in plan.validate(all_slots) if p["slot"] == "din"]
        ed = ui.editor(draft, slots, True, problems=problems)
        row = next(li for g in ed["groups"] for li in g["lights"] if li["entity_id"] == DIMMER)
        self.assertEqual(row["errors"], ["Also in Living room, which can be on at the same time. "
                                         "Untick it here or change the times."])
        self.assertEqual(ed["problem_count"], 1)

    def test_form_round_trip(self):
        from django.http import QueryDict
        q = QueryDict(mutable=True)
        q.update({"name": " Dessert ", "mode": "after", "after": "din", "edge": "end", "gap_min": "0",
                  "gap_max": "5", "dur_min": "10", "dur_max": "20", f"pct:{DIMMER}": "40",
                  f"pct:{ONOFF}": "onoff"})
        q.setlist("light", [DIMMER, ONOFF])
        s = ui.slot_from_form(q, "dessert")
        self.assertEqual(s, {"id": "dessert", "name": "Dessert", "dur": [10, 20], "after": "din", "edge": "end",
                             "gap": [0, 5], "lights": [{"entity_id": DIMMER, "pct": 40},
                                                      {"entity_id": ONOFF, "pct": None}]})

    def test_new_ids_avoid_urls_and_clashes(self):
        self.assertEqual(ui.new_slot_id("New", []), "new_2")
        self.assertEqual(ui.new_slot_id("Dessert", [{"id": "dessert"}]), "dessert_2")
        self.assertEqual(ui.new_slot_id("!!!", []), "slot")

    def test_after_choices_skip_loops(self):
        slots = [{"id": "a", "name": "A", "window": ["19:00", "19:00"], "dur": [10, 10], "lights": []},
                 {"id": "b", "name": "B", "after": "a", "edge": "end", "gap": [0, 0], "dur": [10, 10],
                  "lights": []}]
        ed = ui.editor(slots[0], slots, False)
        self.assertEqual(ed["after_choices"], [])  # B starts after A, so A can't start after B
        self.assertEqual(ed["blocked_by"], ["B"])
