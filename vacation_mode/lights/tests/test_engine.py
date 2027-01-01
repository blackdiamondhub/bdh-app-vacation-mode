"""The evening lights engine against the app's real manifest on a FakeBroker and
a fake Home Assistant shaped like Sun Peaks'."""
import queue
import time
from datetime import timedelta
from unittest import TestCase, mock

from bdh_sdk import ha
from bdh_sdk.rpc import PermissionDenied
from bdh_sdk.testing import FakeBroker
from django.db import connections

from vacation_mode.models import LightsConfig, NightPlan, PlanAction as A

from .. import clock, engine, house, plan, status, worker
from .base import (DEFAULT_LIGHTS, DIMMER, HUB_USER, ONOFF, PICK, RGB, WINTER, LightsCase, local,
                   one_slot)


def at(hh, mm=0, ss=0, next_day=False):
    return local(WINTER, hh, mm, ss, next_day=next_day)


def two_slots(first=DIMMER, second=DIMMER, gap=(1, 1)):
    """A at 19:00-19:30, then B ``gap`` minutes after A ends, 20 minutes."""
    return [
        {"id": "a", "name": "A", "window": ["19:00", "19:00"], "dur": [30, 30],
         "lights": [{"entity_id": first, "pct": 50}]},
        {"id": "b", "name": "B", "after": "a", "edge": "end", "gap": list(gap), "dur": [20, 20],
         "lights": [{"entity_id": second, "pct": 70}]},
    ]


class BasicTests(LightsCase):
    def test_one_slot_on_then_off(self):
        self.enable(one_slot())
        self.tick(at(18, 0))
        self.assertEqual(NightPlan.objects.get().evening, WINTER)
        self.assertEqual(self.ha.light_writes(), [])
        self.tick(at(19, 0))
        self.assertEqual(self.ha.light_writes(), [("turn_on", DIMMER, {"brightness_pct": 50})])
        self.assertEqual(self.ha.states[DIMMER]["attributes"]["brightness"], 128)
        self.assertEqual(self.action("s1", A.ON, DIMMER).state, A.OWNED)
        self.tick(at(19, 29, 30))
        self.assertTrue(self.ha.is_on(DIMMER))
        self.tick(at(19, 30))
        self.assertFalse(self.ha.is_on(DIMMER))
        self.assertEqual(self.ha.light_writes("turn_off"), [("turn_off", DIMMER, {})])
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.DONE)
        self.assertEqual(self.action("s1", A.ON, DIMMER).state, A.DONE)
        # Writes go through the scoped path the hub's Block gate knows.
        self.assertTrue(all(p.get("path") == house.PATH for p in self.broker.ops("ha.call_service")))

    def test_off_and_idle_makes_no_calls(self):
        """Off with nothing to clean up: no hub or Home Assistant traffic at all, so
        the idle app's trust window can lapse (the stack test checks the same)."""
        self.broker.calls.clear()
        with mock.patch("vacation_mode.lights.clock.zone", side_effect=AssertionError("zone read")):
            for hh in (12, 19, 23):
                self.tick(at(hh, 0))
        self.assertEqual(self.broker.calls, [])
        self.assertFalse(NightPlan.objects.exists())

    def test_turned_off_still_cleans_up_tonight(self):
        self.enable(one_slot())
        self.tick(at(19, 0))
        self.assertTrue(self.ha.is_on(DIMMER))
        LightsConfig.objects.update(enabled=False)
        engine.cancel_starts("turned_off")
        self.tick(at(19, 30))
        self.assertFalse(self.ha.is_on(DIMMER))
        self.tick(at(1, 0, next_day=True))
        self.assertTrue(NightPlan.objects.get().finished)
        self.broker.calls.clear()
        self.tick(at(1, 5, next_day=True))
        self.assertEqual(self.broker.calls, [])

    def test_night_finishes_after_one_am(self):
        self.enable(one_slot())
        self.ticks(at(19, 0), at(19, 31), timedelta(minutes=1))
        self.assertFalse(NightPlan.objects.get().finished)
        self.tick(at(1, 0, next_day=True))
        self.assertTrue(NightPlan.objects.get().finished)

    def test_on_off_light_gets_no_brightness(self):
        self.broker.pick(PICK, ONOFF)
        self.ha.light(ONOFF)
        self.enable(one_slot(ONOFF, pct=60))
        self.ticks(at(19, 0), at(19, 31), timedelta(minutes=1))
        self.assertEqual(self.ha.light_writes(entity_id=ONOFF),
                         [("turn_on", ONOFF, {}), ("turn_off", ONOFF, {})])
        self.assertEqual(self.action("s1", A.OFF, ONOFF).state, A.DONE)

    def test_rgb_light_dims_and_comes_back_off(self):
        self.enable(one_slot(RGB, pct=30))
        self.ticks(at(19, 0), at(19, 31), timedelta(minutes=1))
        self.assertEqual(self.ha.light_writes(entity_id=RGB)[0], ("turn_on", RGB, {"brightness_pct": 30}))
        self.assertEqual(self.action("s1", A.OFF, RGB).state, A.DONE)

    def test_default_plan_whole_evening(self):
        self.enable()
        self.ticks(at(16, 0), at(1, 30, next_day=True), timedelta(minutes=1))
        night = NightPlan.objects.get()
        self.assertTrue(night.finished)
        ons = self.actions(kind=A.ON)
        self.assertEqual(sum(len(s["lights"]) for s in plan.default_slots()), ons.count())
        self.assertEqual(set(ons.values_list("state", flat=True)), {A.DONE})
        self.assertEqual(set(self.actions(kind=A.OFF).values_list("state", flat=True)), {A.DONE})
        self.assertFalse(any(self.ha.is_on(e) for e in DEFAULT_LIGHTS))
        self.assertEqual(len(self.ha.light_writes("turn_on")), ons.count())
        self.assertEqual(len(self.ha.light_writes("turn_off")), ons.count())
        # The kitchen lights are reused by Cooking and Clean-up: on, off, on, off.
        k = [w[0] for w in self.ha.light_writes(entity_id="light.kitchen_main_lights")]
        self.assertEqual(k, ["turn_on", "turn_off", "turn_on", "turn_off"])

    def test_next_evening_gets_its_own_plan(self):
        self.enable(one_slot())
        self.ticks(at(19, 0), at(19, 31), timedelta(minutes=1))
        self.tick(at(13, 0, next_day=True))
        self.assertEqual(NightPlan.objects.count(), 2)

    def test_disabled_makes_no_plan(self):
        self.tick(at(18, 0))
        self.assertFalse(NightPlan.objects.exists())

    def test_invalid_saved_plan_makes_no_plan(self):
        bad = one_slot()
        bad[0]["dur"] = [0, 0]
        self.enable(bad)
        self.tick(at(18, 0))
        self.assertFalse(NightPlan.objects.exists())

    def test_turned_on_after_one_am_waits_for_the_next_evening(self):
        self.enable(one_slot())
        self.tick(at(1, 0, next_day=True))
        self.assertFalse(NightPlan.objects.exists())


class StaleOffTests(LightsCase):
    """The lodge mode and the light are read again after the allowed-lights
    lookup, right before an off; a slow confirmation holds up nothing."""

    def lookup_then(self, change):
        real = house.allowed

        def lookup(service):
            out = real(service)
            if service == "turn_off":
                change()
            return out
        self._patch("vacation_mode.lights.house.allowed", lookup)

    def test_lodge_opened_during_the_lookup_sends_no_off(self):
        self.enable(one_slot())
        self.tick(at(19, 0))
        self.lookup_then(lambda: self.ha.occupancy("home"))
        self.tick(at(19, 30))
        self.assertEqual(self.ha.light_writes("turn_off"), [])
        self.assertTrue(self.ha.is_on(DIMMER))
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.RELEASED)

    def test_light_dimmed_during_the_lookup_is_let_go(self):
        self.enable(one_slot())
        self.tick(at(19, 0))
        self.lookup_then(lambda: self.ha.touch(DIMMER, brightness=30))
        self.tick(at(19, 30))
        self.assertEqual(self.ha.light_writes("turn_off"), [])
        self.assertEqual(self.action("s1", A.ON, DIMMER).state, A.RELINQUISHED)

    def test_slow_confirmation_doesnt_hold_up_other_offs(self):
        slots = one_slot()
        slots[0]["lights"].append({"entity_id": RGB, "pct": 30})
        self.enable(slots)
        self.tick(at(19, 0))
        self.assertTrue(self.ha.is_on(DIMMER) and self.ha.is_on(RGB))
        waits = []
        self._patch("vacation_mode.lights.house.sleep", waits.append)
        self.ha.ignore.add(DIMMER)  # Home Assistant takes a while to show it off
        self.tick(at(19, 30))
        self.assertEqual(waits, [])
        self.assertFalse(self.ha.is_on(RGB))
        self.assertEqual(self.action("s1", A.OFF, RGB).state, A.DONE)
        off = self.action("s1", A.OFF, DIMMER)
        self.assertEqual((off.state, off.reason), (A.RETRY, "not_confirmed"))
        self.ha.touch(DIMMER, state="off", brightness=None)  # it shows off now
        self.tick(at(19, 30, 30))
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.DONE)
        self.assertEqual(len(self.ha.light_writes("turn_off", DIMMER)), 1)

    def test_unconfirmed_off_is_sent_again_on_the_next_tick(self):
        self.enable(one_slot())
        self.tick(at(19, 0))
        self.ha.ignore.add(DIMMER)
        self.tick(at(19, 30))
        self.tick(at(19, 30, 30))  # looks again: still on, so the next try is a minute after the first
        self.assertEqual(len(self.ha.light_writes("turn_off", DIMMER)), 1)
        self.ha.ignore.discard(DIMMER)
        self.tick(at(19, 31))
        self.assertFalse(self.ha.is_on(DIMMER))
        self.assertEqual(len(self.ha.light_writes("turn_off", DIMMER)), 2)
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.DONE)

    def test_slow_tick_leaves_the_rest_for_the_next(self):
        slots = one_slot()
        slots[0]["lights"] += [{"entity_id": RGB, "pct": 30}, {"entity_id": ONOFF, "pct": None}]
        self.broker.pick(PICK, ONOFF)
        self.ha.light(ONOFF)
        self.enable(slots)
        self.tick(at(18, 0))
        self.slow(engine.TICK_BUDGET_S * 0.75)
        self.tick(at(19, 0))
        self.assertEqual(len(self.ha.light_writes("turn_on")), 2)
        self.elapsed = 0.0
        self.tick(at(19, 0, 30))
        self.assertEqual(len(self.ha.light_writes("turn_on")), 3)
        self.assertEqual({a.state for a in self.actions(kind=A.ON)}, {A.OWNED})


class MissedStartTests(LightsCase):
    """A start whose time came while a read was failing, hanging or refused
    expires; it never runs late."""

    def test_start_due_during_a_hanging_read_is_missed(self):
        self.enable(one_slot())
        self.tick(at(18, 0))
        hung = []

        def hang(ids):
            if not hung:
                hung.append(1)
                self.elapsed += 20  # the read hangs past 19:00, then fails
                self.ha.down = True
        self.ha.before_read.append(hang)
        self.tick(at(18, 59, 50))
        self.ha.down = False
        self.ha.before_read.clear()
        self.ticks(at(19, 0, 30), at(19, 5))
        self.assertEqual(self.ha.light_writes(), [])
        on = self.action("s1", A.ON, DIMMER)
        self.assertEqual((on.state, on.reason), (A.EXPIRED, "missed"))

    def test_reads_refused_at_the_due_time_never_start_late(self):
        self.enable(one_slot())
        self.tick(at(18, 0))
        self.ha.deny_read = {house.OCCUPANCY, DIMMER}
        self.tick(at(19, 0))  # doesn't raise
        on = self.action("s1", A.ON, DIMMER)
        self.assertEqual((on.state, on.reason), (A.EXPIRED, "read_denied"))
        self.ha.deny_read = set()
        self.ticks(at(19, 0, 30), at(19, 5))
        self.assertEqual(self.ha.light_writes(), [])

    def test_one_unreadable_light_expires_while_another_is_cleaned_up(self):
        self.enable(one_slot() + one_slot(RGB, window=("19:30", "19:30"), sid="s2", name="B"))
        self.tick(at(19, 0))
        self.assertTrue(self.ha.is_on(DIMMER))
        self.ha.deny_read = {RGB}
        self.tick(at(19, 30))
        self.assertFalse(self.ha.is_on(DIMMER))
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.DONE)
        on = self.action("s2", A.ON, RGB)
        self.assertEqual((on.state, on.reason), (A.EXPIRED, "read_denied"))
        self.ha.deny_read = set()
        self.ticks(at(19, 30, 30), at(19, 35))
        self.assertEqual(self.ha.light_writes(entity_id=RGB), [])

    def test_refused_read_of_an_owned_light_retries_its_off(self):
        self.enable(one_slot())
        self.tick(at(19, 0))
        self.ha.deny_read = {DIMMER}
        self.tick(at(19, 30))
        off = self.action("s1", A.OFF, DIMMER)
        self.assertEqual((off.state, off.reason), (A.RETRY, "read_denied"))
        self.ha.deny_read = set()
        self.tick(at(19, 31))
        self.assertFalse(self.ha.is_on(DIMMER))
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.DONE)


class ReviveTests(LightsCase):
    """Turning it back on brings back tonight's starts still to come; ones
    already due stay ended."""

    def test_off_then_on_the_same_evening(self):
        self.enable(two_slots(second=RGB))
        self.tick(at(19, 0))
        LightsConfig.objects.update(enabled=False)
        engine.cancel_starts("turned_off", now=at(19, 10))
        b = self.action("b", A.ON, RGB)
        self.assertEqual((b.state, b.done_at), (A.CANCELLED, at(19, 10)))
        self.enable()
        self.assertEqual(engine.revive_starts(at(19, 20), occupancy="away"), 1)
        self.ticks(at(19, 20), at(19, 52))
        self.assertEqual([w[0] for w in self.ha.light_writes(entity_id=RGB)], ["turn_on", "turn_off"])
        self.assertEqual(self.action("b", A.OFF, RGB).state, A.DONE)

    def test_starts_already_due_stay_cancelled(self):
        self.enable(two_slots(second=RGB))
        self.tick(at(19, 0))
        LightsConfig.objects.update(enabled=False)
        engine.cancel_starts("turned_off", now=at(19, 10))
        self.enable()
        self.assertEqual(engine.revive_starts(at(19, 40), occupancy="away"), 0)
        self.ticks(at(19, 40), at(20, 0))
        self.assertEqual(self.ha.light_writes(entity_id=RGB), [])
        self.assertEqual(self.action("b", A.ON, RGB).state, A.CANCELLED)

    def test_only_turned_off_cancellations_come_back(self):
        self.enable(two_slots(second=RGB))
        self.tick(at(19, 0))
        engine.cancel_starts("home", now=at(19, 10))
        self.assertEqual(engine.revive_starts(at(19, 20), occupancy="away"), 0)
        self.assertEqual(self.action("b", A.ON, RGB).state, A.CANCELLED)


class OccupancyTests(LightsCase):
    def test_home_at_start_time_cancels_with_no_writes(self):
        self.ha.occupancy("home")
        self.enable(one_slot())
        self.ticks(at(18, 59), at(19, 31), timedelta(minutes=1))
        self.assertEqual(self.ha.light_writes(), [])
        on = self.action("s1", A.ON, DIMMER)
        self.assertEqual((on.state, on.reason), (A.CANCELLED, "home"))
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.NOT_NEEDED)

    def test_preheat_at_start_time_cancels(self):
        self.ha.occupancy("preheat", flag="off")
        self.enable(one_slot())
        self.tick(at(19, 0))
        self.assertEqual(self.ha.light_writes(), [])
        self.assertEqual(self.action("s1", A.ON, DIMMER).reason, "preheat")

    def test_select_and_flag_disagreeing_is_paused(self):
        # bdl_modes writes the select first, then the flag; in between, nothing starts.
        self.ha.occupancy("away", flag="off")
        self.enable(two_slots(second=RGB))
        self.tick(at(19, 0))
        self.assertEqual(self.action("a", A.ON, DIMMER).reason, "paused")
        self.ha.occupancy("away", flag="on")
        self.ticks(at(19, 1), at(19, 31), timedelta(minutes=1))
        self.assertEqual(self.action("b", A.ON, RGB).state, A.OWNED)

    def test_missing_select_is_paused(self):
        self.ha.occupancy(None, flag="on")
        self.enable(one_slot())
        self.tick(at(19, 0))
        self.assertEqual(self.action("s1", A.ON, DIMMER).reason, "paused")
        self.assertEqual(self.ha.light_writes(), [])

    def test_home_releases_owned_lights_without_a_write(self):
        self.enable(one_slot())
        self.tick(at(19, 0))
        self.ha.occupancy("home")
        self.ticks(at(19, 5), at(1, 0, next_day=True), timedelta(minutes=5))
        self.assertEqual(self.ha.light_writes("turn_off"), [])
        self.assertTrue(self.ha.is_on(DIMMER))
        self.assertEqual(self.action("s1", A.ON, DIMMER).state, A.RELEASED)
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.RELEASED)
        self.assertTrue(NightPlan.objects.get().finished)

    def test_preheat_turns_owned_lights_off_now(self):
        self.enable(one_slot())
        self.tick(at(19, 0))
        self.ha.occupancy("preheat", flag="off")
        self.tick(at(19, 5))
        self.assertFalse(self.ha.is_on(DIMMER))
        off = self.action("s1", A.OFF, DIMMER)
        self.assertEqual((off.state, off.done_at), (A.DONE, at(19, 5)))

    def test_paused_keeps_ownership_and_turns_off_on_time(self):
        self.enable(one_slot())
        self.tick(at(19, 0))
        self.ha.occupancy("away", flag="off")
        self.ticks(at(19, 1), at(19, 31), timedelta(minutes=1))
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.DONE)

    def test_departure_after_home_tonight_starts_nothing_more(self):
        # R3: the lodge was opened tonight, so the rest of tonight is cancelled,
        # even though it's away again before the next slot.
        self.enable(two_slots(second=RGB, gap=(10, 10)))
        self.tick(at(19, 0))
        self.ha.occupancy("home")
        self.tick(at(19, 10))
        b = self.action("b", A.ON, RGB)
        self.assertEqual((b.state, b.reason), (A.CANCELLED, "home"))
        self.ha.occupancy("away")
        self.ticks(at(19, 20), at(19, 45), timedelta(minutes=1))
        self.assertEqual(self.action("a", A.ON, DIMMER).state, A.RELEASED)
        self.assertEqual(self.action("b", A.ON, RGB).state, A.CANCELLED)
        self.assertEqual(self.ha.light_writes(entity_id=RGB), [])

    def test_departure_after_preheat_tonight_starts_nothing_more(self):
        self.enable(two_slots(second=RGB, gap=(10, 10)))
        self.tick(at(19, 0))
        self.ha.occupancy("preheat", flag="off")
        self.tick(at(19, 10))
        self.ha.occupancy("away")
        self.ticks(at(19, 11), at(19, 45), timedelta(minutes=1))
        b = self.action("b", A.ON, RGB)
        self.assertEqual((b.state, b.reason), (A.CANCELLED, "preheat"))
        self.assertEqual(self.ha.light_writes("turn_on"), [("turn_on", DIMMER, {"brightness_pct": 50})])
        self.assertFalse(self.ha.is_on(DIMMER))

    def test_opened_and_left_before_the_evening_still_runs(self):
        # Someone came by in the afternoon: tonight hasn't begun, so it runs.
        self.enable(one_slot())
        self.tick(at(13, 0))
        self.ha.occupancy("home")
        self.tick(at(15, 0))
        self.ha.occupancy("away")
        self.tick(at(17, 0))
        self.tick(at(19, 0))
        self.assertEqual(self.action("s1", A.ON, DIMMER).state, A.OWNED)

    def test_home_mid_batch_stops_the_next_start(self):
        # Two lights due together; the lodge is opened just after the first write.
        self.enable(one_slot() + [dict(one_slot(RGB, sid="s2", name="T2")[0])])
        self.tick(at(18, 0))

        def opened(svc, eid):
            if svc == "turn_on":
                self.ha.occupancy("home")
        self.ha.after_write.append(opened)
        self.tick(at(19, 0))
        self.assertEqual(len(self.ha.light_writes("turn_on")), 1)
        self.assertEqual(self.ha.light_writes("turn_off"), [])
        first = self.ha.light_writes("turn_on")[0][1]
        other = RGB if first == DIMMER else DIMMER
        self.assertEqual(self.actions(kind=A.ON, entity_id=other).get().state, A.CANCELLED)

    def test_preheat_mid_batch_stops_the_next_start(self):
        self.enable(one_slot() + [dict(one_slot(RGB, sid="s2", name="T2")[0])])
        self.tick(at(18, 0))

        def arriving(svc, eid):
            if svc == "turn_on":
                self.ha.occupancy("preheat", flag="off")
        self.ha.after_write.append(arriving)
        self.tick(at(19, 0))
        self.assertEqual(len(self.ha.light_writes("turn_on")), 1)
        self.ha.after_write.clear()
        self.tick(at(19, 0, 30))
        self.assertFalse(self.ha.is_on(DIMMER) or self.ha.is_on(RGB))

    def test_short_outage_at_start_time_is_no_late_start(self):
        self.enable(one_slot())
        self.tick(at(18, 0))
        self.ha.down = True
        self.tick(at(19, 0))
        self.ha.down = False
        self.ticks(at(19, 1), at(19, 31), timedelta(minutes=1))
        self.assertEqual(self.ha.light_writes(), [])
        on = self.action("s1", A.ON, DIMMER)
        self.assertEqual((on.state, on.reason), (A.EXPIRED, "missed"))

    def test_builtin_steps_at_home_send_no_off(self):
        self.enable(one_slot())
        self.tick(at(19, 0))
        self.modes_url = ""
        self.ha.occupancy("home")
        self.ticks(at(19, 1), at(19, 31), timedelta(minutes=1))
        self.assertEqual(self.ha.light_writes("turn_off"), [])
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.RELEASED)

    def test_ha_down_then_back_at_home_releases_without_a_write(self):
        self.enable(one_slot())
        self.tick(at(19, 0))
        self.ha.down = True
        self.tick(at(19, 10))
        self.assertEqual(NightPlan.objects.get().ha_down_since, at(19, 10))
        self.ha.down = False
        self.ha.occupancy("home")
        self.tick(at(19, 40))
        self.assertEqual(self.ha.light_writes("turn_off"), [])
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.RELEASED)
        self.assertIsNone(NightPlan.objects.get().ha_down_since)

    def test_ha_down_then_back_at_preheat_turns_off(self):
        self.enable(one_slot())
        self.tick(at(19, 0))
        self.ha.down = True
        self.tick(at(19, 10))
        self.ha.down = False
        self.ha.occupancy("preheat", flag="off")
        self.tick(at(19, 12))
        self.assertFalse(self.ha.is_on(DIMMER))

    def test_ha_down_at_start_time_means_no_late_start(self):
        self.enable(one_slot())
        self.ha.down = True
        self.ticks(at(19, 0), at(19, 6), timedelta(minutes=1))
        self.ha.down = False
        self.ticks(at(19, 7), at(19, 31), timedelta(minutes=1))
        self.assertEqual(self.ha.light_writes(), [])
        self.assertEqual(self.action("s1", A.ON, DIMMER).state, A.EXPIRED)

    def test_builtin_backend_starts_nothing(self):
        self.modes_url = ""
        self.enable(one_slot())
        self.ticks(at(19, 0), at(19, 31), timedelta(minutes=1))
        self.assertEqual(self.ha.light_writes(), [])
        self.assertEqual(self.action("s1", A.ON, DIMMER).reason, "builtin")

    def test_switch_to_builtin_still_turns_owned_lights_off(self):
        self.enable(one_slot())
        self.tick(at(19, 0))
        self.modes_url = ""
        self.ticks(at(19, 1), at(19, 31), timedelta(minutes=1))
        self.assertFalse(self.ha.is_on(DIMMER))


class OwnershipTests(LightsCase):
    def owned(self, slots=None):
        self.enable(slots or one_slot())
        self.tick(at(19, 0))
        self.assertEqual(self.action((slots or one_slot())[0]["id"], A.ON, DIMMER).state, A.OWNED)
        self.tick(at(19, 1))  # settled: from here a change is someone's

    def assert_left_on(self):
        self.tick(at(19, 30))
        self.assertEqual(self.ha.light_writes("turn_off"), [])
        self.assertTrue(self.ha.is_on(DIMMER))
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.RELINQUISHED)
        self.assertIn(DIMMER, NightPlan.objects.get().relinquished)

    def test_wall_dimmer_change_with_no_user(self):
        self.owned()
        self.ha.touch(DIMMER, user_id=None, brightness=200)
        self.assert_left_on()

    def assert_turned_off_on_time(self, entity_id=DIMMER):
        self.tick(at(19, 30))
        self.assertEqual(self.ha.light_writes("turn_off", entity_id), [("turn_off", entity_id, {})])
        self.assertFalse(self.ha.is_on(entity_id))
        self.assertEqual(self.action("s1", A.OFF, entity_id).state, A.DONE)
        self.assertNotIn(entity_id, NightPlan.objects.get().relinquished)

    def test_manual_dim(self):
        self.owned()
        self.ha.touch(DIMMER, user_id="c" * 32, brightness=90)
        self.assert_left_on()

    def test_another_hub_credential_writer(self):
        # Something else using the hub's own HA credential (same user id) still counts.
        self.owned()
        self.ha.touch(DIMMER, user_id=HUB_USER, brightness=60)
        self.assert_left_on()

    def test_turned_off_by_someone_is_released_with_no_write(self):
        self.owned()
        self.ha.touch(DIMMER, state="off", brightness=None)
        self.tick(at(19, 30))
        self.assertEqual(self.ha.light_writes("turn_off"), [])
        self.assertFalse(self.ha.is_on(DIMMER))
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.RELINQUISHED)
        self.assertIn(DIMMER, NightPlan.objects.get().relinquished)

    # Timestamps are never evidence: only values the routine set count.
    def test_ha_restart_with_the_same_values_keeps_it(self):
        self.owned()
        before = self.ha.restart()
        self.tick(at(19, 10))  # sees every light unavailable
        self.ha.back_up(before)
        self.assert_turned_off_on_time()

    def test_ha_restart_keeps_an_on_off_light(self):
        self.ha.light(ONOFF)
        self.allow(*self.picks, ONOFF)
        self.enable(one_slot(ONOFF))
        self.tick(at(19, 0))
        self.ha.back_up(self.ha.restart())
        self.assert_turned_off_on_time(ONOFF)

    def test_unavailable_at_off_time_is_retried_not_released(self):
        self.owned()
        before = self.ha.restart()
        self.tick(at(19, 30))
        off = self.action("s1", A.OFF, DIMMER)
        self.assertEqual((off.state, off.reason), (A.RETRY, "unreadable"))
        self.ha.back_up(before)
        self.tick(at(19, 32))
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.DONE)
        self.assertFalse(self.ha.is_on(DIMMER))

    def test_rereport_within_tolerance_keeps_it(self):
        # A device rounding its level (128 -> 130) isn't someone dimming it.
        self.owned()
        self.ha.touch(DIMMER, brightness=130)
        self.assert_turned_off_on_time()

    def test_off_and_on_again_to_the_same_value_keeps_it(self):
        self.owned()
        b = self.ha.states[DIMMER]["attributes"]["brightness"]
        self.ha.touch(DIMMER, state="off", brightness=None)
        self.ha.touch(DIMMER, state="on", brightness=b)
        self.assert_turned_off_on_time()

    def test_attributes_it_did_not_set_dont_count(self):
        self.owned()
        self.ha.touch(DIMMER, color_mode="xy", xy_color=[0.5, 0.4])
        self.assert_turned_off_on_time()

    def test_changed_light_is_left_alone_for_the_rest_of_the_evening(self):
        self.owned(two_slots(gap=(5, 5)))
        self.ha.touch(DIMMER, brightness=40)
        self.tick(at(19, 30))
        self.ha.touch(DIMMER, state="off", brightness=None)
        self.ticks(at(19, 31), at(19, 56), timedelta(minutes=1))
        b = self.action("b", A.ON, DIMMER)
        self.assertEqual((b.state, b.reason), (A.LEFT_ALONE, "changed"))
        self.assertEqual(self.ha.light_writes("turn_on"), [("turn_on", DIMMER, {"brightness_pct": 50})])

    def test_dimmed_while_an_earlier_off_is_sent_is_left_alone(self):
        self.enable(one_slot() + [dict(one_slot(RGB, sid="s2", name="T2")[0])])
        self.tick(at(19, 0))

        def dim_the_other(svc, eid):
            if svc == "turn_off":
                other = RGB if eid == DIMMER else DIMMER
                if self.ha.is_on(other):
                    self.ha.touch(other, brightness=30)
        self.ha.after_write.append(dim_the_other)
        self.tick(at(19, 30))
        offs = self.ha.light_writes("turn_off")
        self.assertEqual(len(offs), 1)
        other = RGB if offs[0][1] == DIMMER else DIMMER
        self.assertTrue(self.ha.is_on(other))
        self.assertEqual(self.actions(kind=A.OFF, entity_id=other).get().state, A.RELINQUISHED)

    def test_already_on_is_left_alone(self):
        self.ha.light(DIMMER, on=True, brightness=255)
        self.enable(one_slot())
        self.ticks(at(19, 0), at(19, 31), timedelta(minutes=1))
        self.assertEqual(self.ha.light_writes(), [])
        self.assertEqual(self.action("s1", A.ON, DIMMER).reason, "already_on")
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.NOT_NEEDED)
        self.assertTrue(self.ha.is_on(DIMMER))

    def test_unavailable_light_fails(self):
        self.ha.touch(DIMMER, state="unavailable")
        self.enable(one_slot())
        self.tick(at(19, 0))
        self.assertEqual(self.action("s1", A.ON, DIMMER).reason, "unavailable")
        self.assertEqual(self.ha.light_writes(), [])

    def test_not_confirmed_is_never_owned_but_its_off_still_goes(self):
        self.ha.ignore.add(DIMMER)
        self.enable(one_slot())
        self.ticks(at(19, 0), at(19, 31), timedelta(minutes=1))
        on = self.action("s1", A.ON, DIMMER)
        self.assertEqual((on.state, on.reason), (A.UNCONFIRMED, "not_confirmed"))
        # It may still come on: off doesn't settle it, the off goes anyway.
        self.assertEqual([w[1] for w in self.ha.light_writes("turn_off")], [DIMMER])
        self.assertEqual(len(self.ha.light_writes("turn_on")), 1)

    def test_lost_reply_is_unconfirmed_and_never_resent(self):
        self.ha.lose_reply.add(DIMMER)
        self.enable(one_slot())
        self.ticks(at(19, 0), at(19, 31), timedelta(minutes=1))
        on = self.action("s1", A.ON, DIMMER)
        self.assertEqual((on.state, on.reason), (A.UNCONFIRMED, "no_reply"))
        self.assertEqual(len(self.ha.light_writes("turn_on")), 1)
        # It happened anyway: its off is still owed and goes at the slot's end.
        self.assertEqual([w[1] for w in self.ha.light_writes("turn_off")], [DIMMER])
        self.assertFalse(self.ha.is_on(DIMMER))


class SunTests(LightsCase):
    def test_still_light_skips(self):
        self.ha.sun("above_horizon")
        self.enable(one_slot())
        self.tick(at(19, 0))
        self.assertEqual(self.action("s1", A.ON, DIMMER).reason, "still_light")
        self.assertEqual(self.ha.light_writes(), [])

    def test_unknown_sun_skips(self):
        self.ha.states.pop(house.SUN)
        self.enable(one_slot())
        self.tick(at(19, 0))
        self.assertEqual(self.action("s1", A.ON, DIMMER).reason, "sun_unknown")

    def test_sunset_boundary(self):
        self.ha.sun("above_horizon")
        self.enable(two_slots(second=RGB))
        self.tick(at(19, 0))
        self.ha.sun("below_horizon")
        self.ticks(at(19, 1), at(19, 31), timedelta(minutes=1))
        self.assertEqual(self.action("a", A.ON, DIMMER).reason, "still_light")
        self.assertEqual(self.action("b", A.ON, RGB).state, A.OWNED)


class Died(BaseException):
    """The process stopped (not an error the tick can catch)."""


class RestartTests(LightsCase):
    def crash_after_write(self, exc=Died):
        real = house.call

        def call(*a, **kw):
            real(*a, **kw)
            raise exc("the process died here")
        return mock.patch.object(house, "call", call)

    def test_restart_during_a_start_is_unconfirmed_never_replayed_and_still_turned_off(self):
        self.enable(one_slot())
        with self.crash_after_write(), self.assertRaises(Died):
            self.tick(at(19, 0))
        self.assertEqual(self.action("s1", A.ON, DIMMER).state, A.ATTEMPTING)
        self.assertEqual(engine.recover(), 1)
        on = self.action("s1", A.ON, DIMMER)
        self.assertEqual((on.state, on.reason), (A.UNCONFIRMED, "restarted"))
        self.assertIn(self.action("s1", A.OFF, DIMMER).state, A.PENDING)  # its off is still owed
        self.ticks(at(19, 0, 30), at(19, 31), timedelta(seconds=30))
        self.assertEqual(len(self.ha.light_writes("turn_on")), 1)  # never replayed
        self.assertEqual([w[1] for w in self.ha.light_writes("turn_off")], [DIMMER])  # on time
        self.assertFalse(self.ha.is_on(DIMMER))
        # The start may still land late: its light is sent an off again in the
        # rounds before 02:00 (it's still owed one, from what's saved).
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.DONE)
        self.round(at(1, 59, 0, next_day=True))
        self.assertEqual([w[1] for w in self.ha.light_writes("turn_off")], [DIMMER, DIMMER])
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.DONE)
        self.assertEqual(status.summary(at(1, 59, 50, next_day=True))["may_be_on"], [])

    # An error part way through a write, with no restart: settled in the same
    # tick, so nothing sits "attempting" until the app restarts.
    def test_error_after_a_start_write_is_unconfirmed_at_once(self):
        self.enable(one_slot())
        with self.crash_after_write(RuntimeError):
            self.tick(at(19, 0))
        on = self.action("s1", A.ON, DIMMER)
        self.assertEqual((on.state, on.reason), (A.UNCONFIRMED, "interrupted"))
        self.ticks(at(19, 0, 30), at(19, 31), timedelta(seconds=30))
        self.assertEqual(len(self.ha.light_writes("turn_on")), 1)
        self.assertEqual([w[1] for w in self.ha.light_writes("turn_off")], [DIMMER])
        self.assertFalse(self.ha.is_on(DIMMER))

    def test_error_before_a_start_write_is_unconfirmed_never_sent_again(self):
        self.enable(one_slot())
        with mock.patch.object(house, "call", side_effect=RuntimeError("broker client bug")):
            self.tick(at(19, 0))
        on = self.action("s1", A.ON, DIMMER)
        self.assertEqual((on.state, on.reason), (A.UNCONFIRMED, "interrupted"))
        self.ticks(at(19, 0, 30), at(19, 31), timedelta(seconds=30))
        # Never sent again; its off still goes at the slot's end (it can't tell
        # whether the start went out, and an extra off is fine).
        self.assertEqual([w[:2] for w in self.ha.light_writes()], [("turn_off", DIMMER)])

    def test_a_start_whose_reply_was_lost_is_still_turned_off(self):
        self.enable(one_slot())
        self.ha.lose_reply.add(DIMMER)
        self.tick(at(19, 0))  # it came on; the reply never did
        self.ha.lose_reply.clear()
        on = self.action("s1", A.ON, DIMMER)
        self.assertEqual((on.state, on.reason), (A.UNCONFIRMED, "no_reply"))
        self.ticks(at(19, 0, 30), at(19, 31), timedelta(seconds=30))
        self.assertEqual(len(self.ha.light_writes("turn_on")), 1)
        self.assertEqual([w[1] for w in self.ha.light_writes("turn_off")], [DIMMER])
        self.assertFalse(self.ha.is_on(DIMMER))

    def test_a_start_that_came_on_after_its_check_is_still_turned_off(self):
        self.enable(one_slot())
        self.ha.ignore.add(DIMMER)
        self.tick(at(19, 0))  # not on yet when it's checked
        self.ha.ignore.clear()
        self.assertEqual(self.action("s1", A.ON, DIMMER).reason, "not_confirmed")
        self.ha.touch(DIMMER, user_id=HUB_USER, state="on", brightness=128, color_mode="brightness")  # comes on late, at 50%
        self.ticks(at(19, 0, 30), at(19, 31), timedelta(seconds=30))
        self.assertEqual([w[1] for w in self.ha.light_writes("turn_off")], [DIMMER])
        self.assertFalse(self.ha.is_on(DIMMER))

    def test_an_unconfirmed_start_whose_light_stayed_off_still_gets_its_off(self):
        # Off doesn't settle it (the start may still land): the off goes at the
        # slot's end and again in the rounds before 02:00. Extra offs are fine.
        self.enable(one_slot())
        self.ha.ignore.add(DIMMER)
        self.tick(at(19, 0))
        self.ha.ignore.clear()
        self.ticks(at(19, 0, 30), at(19, 31), timedelta(seconds=30))
        self.assertEqual([w[1] for w in self.ha.light_writes("turn_off")], [DIMMER])
        self.round(at(1, 59, 0, next_day=True))
        self.assertEqual([w[1] for w in self.ha.light_writes("turn_off")], [DIMMER, DIMMER])
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.DONE)

    def late_landing_start(self):
        """A one-minute slot picked up at 19:00:50; its ON hasn't happened yet
        and the reply times out ten seconds later, as the slot ends."""
        self.enable(one_slot(dur=(1, 1)))
        self.ha.ignore.add(DIMMER)
        self.ha.lose_reply.add(DIMMER)

        def slow_on(svc, eid):
            if svc == "turn_on":
                self.elapsed += 10
        self.ha.after_write.append(slow_on)
        self.tick(at(19, 0, 50))
        self.ha.after_write.remove(slow_on)
        self.ha.ignore.clear()
        self.ha.lose_reply.clear()
        self.assertEqual(self.action("s1", A.ON, DIMMER).reason, "no_reply")
        self.assertNotEqual(self.action("s1", A.OFF, DIMMER).state, A.DONE)  # read off, not settled

    def lands(self):
        self.ha.touch(DIMMER, user_id=HUB_USER, state="on", brightness=128, color_mode="brightness")

    def test_a_start_that_lands_after_its_light_read_off_is_still_turned_off(self):
        self.late_landing_start()
        self.lands()  # just after the slot-end read saw it off
        self.ticks(at(19, 1, 30), at(19, 3))
        self.assertEqual([w[1] for w in self.ha.light_writes("turn_off")], [DIMMER])
        self.assertFalse(self.ha.is_on(DIMMER))

    def test_a_start_that_lands_after_its_off_went_is_turned_off_before_2am(self):
        self.late_landing_start()
        self.ticks(at(19, 1, 30), at(19, 2))  # still off: the off goes anyway
        self.assertEqual([w[1] for w in self.ha.light_writes("turn_off")], [DIMMER])
        self.lands()  # after that off
        self.ticks(at(19, 2, 30), at(1, 58, 30, next_day=True), timedelta(minutes=30))
        self.assertTrue(self.ha.is_on(DIMMER))  # (an extra off at 01:59 is the guarantee)
        self.round(at(1, 59, 0, next_day=True))
        self.assertFalse(self.ha.is_on(DIMMER))
        self.assertEqual([w[1] for w in self.ha.light_writes("turn_off")], [DIMMER, DIMMER])
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.DONE)

    def test_an_unconfirmed_start_isnt_followed_by_an_off_after_a_hand_change(self):
        self.enable(one_slot())
        self.ha.lose_reply.add(DIMMER)
        self.tick(at(19, 0))
        self.ha.lose_reply.clear()
        self.tick(at(19, 0, 30))  # too soon to be settled
        self.assertIsNone(self.action("s1", A.ON, DIMMER).fingerprint)
        self.tick(at(19, 1))  # the settled read: as the start left it (50 %)
        self.assertEqual(self.action("s1", A.ON, DIMMER).fingerprint, {"state": "on", "brightness": 128})
        self.ha.touch(DIMMER, brightness=20)  # then someone dims it by hand
        self.ticks(at(19, 1, 30), at(19, 31), timedelta(seconds=30))
        self.assertEqual(self.ha.light_writes("turn_off"), [])
        self.assertTrue(self.ha.is_on(DIMMER))
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.RELINQUISHED)

    def test_an_unconfirmed_start_changed_before_it_was_ever_read_still_gets_its_off(self):
        # Nothing was read back: the first level seen is the start's, as far as the
        # app can tell (a dimmer's own limits look the same), so the off goes. An
        # extra off is allowed; leaving a light the app may have turned on isn't.
        self.enable(one_slot())
        self.ha.lose_reply.add(DIMMER)
        self.tick(at(19, 0))
        self.ha.lose_reply.clear()
        self.ha.touch(DIMMER, brightness=20)
        self.ticks(at(19, 0, 30), at(19, 31), timedelta(seconds=30))
        self.assertEqual([w[1] for w in self.ha.light_writes("turn_off")], [DIMMER])
        self.assertFalse(self.ha.is_on(DIMMER))

    def test_an_unconfirmed_starts_off_still_gets_the_last_pass_before_two(self):
        self.enable(one_slot())
        self.ha.lose_reply.add(DIMMER)
        self.tick(at(19, 0))
        self.ha.lose_reply.clear()
        self.ha.down = True  # can't reach HA until the last minute
        self.ticks(at(19, 30), at(1, 58, 50, next_day=True), timedelta(minutes=10))
        self.ha.down = False
        self.round(at(1, 59, 0, next_day=True))
        self.assertEqual([w[1] for w in self.ha.light_writes("turn_off")], [DIMMER])
        self.assertFalse(self.ha.is_on(DIMMER))

    def test_read_back_refused_is_unconfirmed_not_stuck(self):
        self.enable(one_slot())
        with mock.patch.object(house, "read_back", side_effect=PermissionDenied("forbidden", "no")):
            self.tick(at(19, 0))
        self.assertEqual(self.action("s1", A.ON, DIMMER).state, A.UNCONFIRMED)
        self.assertFalse(self.actions(state=A.ATTEMPTING).exists())

    def test_error_after_an_off_write_retries_it_without_a_restart(self):
        self.enable(one_slot())
        self.tick(at(19, 0))
        with self.crash_after_write(RuntimeError):
            self.tick(at(19, 30))
        # Settled as interrupted, then looked at again before the tick ends: it
        # reads off, so it's done without sending it again.
        off = self.action("s1", A.OFF, DIMMER)
        self.assertEqual((off.state, off.reason), (A.DONE, "already_off"))
        self.assertEqual(len(self.ha.light_writes("turn_off")), 1)

    def test_attempting_left_by_another_tick_is_settled_by_the_next(self):
        self.enable(one_slot())
        self.tick(at(18, 0))
        on = self.action("s1", A.ON, DIMMER)
        on.state = A.ATTEMPTING
        on.save()
        self.tick(at(18, 1))
        on = self.action("s1", A.ON, DIMMER)
        self.assertEqual((on.state, on.reason), (A.UNCONFIRMED, "interrupted"))

    def test_late_resume_never_starts_after_the_slot_ended(self):
        self.enable(one_slot(dur=(1, 1)))
        self.tick(at(18, 0))
        self.assertEqual(self.action("s1", A.ON, DIMMER).expires, at(19, 1))
        self.tick(at(19, 3))
        self.assertEqual(self.ha.light_writes(), [])
        self.assertEqual(self.action("s1", A.ON, DIMMER).state, A.EXPIRED)
        self.assertTrue(self.ha.states[DIMMER]["state"] == "off")

    def test_late_resume_with_a_plan_saved_by_an_earlier_build(self):
        # Plans saved before this fix let a start run 5 minutes past a shorter slot.
        self.enable(one_slot(dur=(1, 1)))
        self.tick(at(18, 0))
        self.actions(kind=A.ON).update(expires=at(19, 5))
        self.tick(at(19, 3))
        self.assertEqual(self.ha.light_writes(), [])
        self.assertFalse(self.ha.is_on(DIMMER))

    def test_slow_write_never_lets_a_start_go_after_the_slot_end(self):
        self.enable([dict(one_slot(dur=(1, 1))[0], lights=[{"entity_id": DIMMER, "pct": 50},
                                                            {"entity_id": RGB, "pct": 50}])])
        self.tick(at(18, 0))
        self.slow(40)
        self.tick(at(19, 0, 30))  # the first write ends at 19:01:10, after the slot
        self.tick(at(19, 1, 30))  # the second, left by the slow tick, is too late now
        self.assertEqual(len(self.ha.light_writes("turn_on")), 1)
        self.assertEqual(self.actions(kind=A.ON, state=A.EXPIRED).count(), 1)

    def test_slow_write_never_lets_an_off_go_after_two_am(self):
        self.enable([dict(one_slot()[0], lights=[{"entity_id": DIMMER, "pct": 50},
                                                 {"entity_id": RGB, "pct": 50}])])
        self.tick(at(19, 0))
        self.ha.ignore.update({DIMMER, RGB})
        self.ticks(at(19, 30), at(1, 57, next_day=True), timedelta(minutes=1))
        before = len(self.ha.light_writes("turn_off"))
        self.slow(40)
        self.tick(at(1, 58, 30, next_day=True))  # the first write ends in the last minute
        self.tick(at(2, 0, 30, next_day=True))  # the second, left by the slow tick, is past 02:00
        self.assertEqual(len(self.ha.light_writes("turn_off")), before + 1)
        # Neither went off (Home Assistant ignores both): both are unconfirmed at 02:00.
        self.assertEqual(self.actions(kind=A.OFF, state=A.UNCONFIRMED, reason="deadline").count(), 2)

    def test_shared_light_due_off_and_on_in_one_tick_is_one_write(self):
        # A's OFF (19:30) and B's ON (19:31) for the same light fall due in one
        # late tick: the light's end state is written once, B's ON (no OFF first).
        self.enable(two_slots(gap=(1, 1)))
        self.tick(at(19, 0))
        self.tick(at(19, 31, 30))
        self.assertEqual([w[0] for w in self.ha.light_writes(entity_id=DIMMER)], ["turn_on", "turn_on"])
        self.assertEqual(self.action("b", A.ON, DIMMER).state, A.OWNED)
        off = self.action("a", A.OFF, DIMMER)
        self.assertEqual((off.state, off.reason, off.tries), (A.DONE, "handed_over", 0))

    def shared_light_handover(self, light, pcts):
        slots = two_slots(light, light)
        for slot, pct in zip(slots, pcts):
            slot["lights"][0]["pct"] = pct
        self.enable(slots)
        self.tick(at(19, 0))
        before = len(self.ha.light_writes(entity_id=light))
        self.tick(at(19, 31, 30))  # A's off and B's start in one late tick
        # One write for the tick: B's ON. No OFF in between (no flicker).
        self.assertEqual([w[0] for w in self.ha.light_writes(entity_id=light)][before:], ["turn_on"])
        a_on, a_off = self.action("a", A.ON, light), self.action("a", A.OFF, light)
        self.assertEqual((a_on.state, a_off.state), (A.DONE, A.DONE))  # handed over
        self.assertEqual(self.action("b", A.ON, light).state, A.OWNED)
        self.ticks(at(19, 32), at(19, 50, 30))
        self.assertTrue(self.ha.is_on(light), "B's light was turned off before B's end")
        self.assertEqual([w[0] for w in self.ha.light_writes(entity_id=light)], ["turn_on", "turn_on"])
        self.ticks(at(19, 51), at(19, 53))
        self.assertFalse(self.ha.is_on(light))
        self.assertEqual([w[0] for w in self.ha.light_writes(entity_id=light)],
                         ["turn_on", "turn_on", "turn_off"])
        self.assertEqual(self.action("b", A.OFF, light).state, A.DONE)
        self.assertEqual(self.action("b", A.OFF, light).attempted_at, at(19, 51))
        self.assertEqual(self.actions(state=A.RELINQUISHED).count(), 0)

    def refuse_turn_on(self):
        real = house.call

        def call(service, entity_id, data=None):
            if service == "turn_on":
                return "denied", "the hub refused it"
            return real(service, entity_id, data)
        self._patch("vacation_mode.lights.house.call", call)

    def test_refused_handover_on_keeps_the_earlier_off(self):
        self.enable(two_slots(DIMMER, DIMMER))
        self.tick(at(19, 0))
        self.refuse_turn_on()
        self.tick(at(19, 31, 30))  # B's ON is refused at the hub: nothing was sent
        self.assertEqual(self.action("b", A.ON, DIMMER).state, A.FAILED)
        self.assertEqual([w[0] for w in self.ha.light_writes(entity_id=DIMMER)], ["turn_on", "turn_off"])
        self.assertFalse(self.ha.is_on(DIMMER))
        off = self.action("a", A.OFF, DIMMER)
        self.assertEqual(off.state, A.DONE)
        self.assertNotEqual(off.reason, "handed_over")

    def test_restart_part_way_through_a_handover_recovers(self):
        self.enable(two_slots(DIMMER, DIMMER))
        self.tick(at(19, 0))
        with self.crash_after_write(), self.assertRaises(Died):
            self.tick(at(19, 31, 30))  # B's ON went out; the app died before it was confirmed
        self.assertEqual(self.action("a", A.OFF, DIMMER).state in A.PENDING, True)  # A still owes its off
        self.assertEqual(engine.recover(), 1)
        self.assertEqual(self.action("b", A.ON, DIMMER).state, A.UNCONFIRMED)
        self.assertTrue(self.ha.is_on(DIMMER))
        self.tick(at(19, 32))
        # A's off goes (the light is as B's uncertain start left it); B's start isn't replayed.
        self.assertFalse(self.ha.is_on(DIMMER))
        self.assertEqual([w[0] for w in self.ha.light_writes(entity_id=DIMMER)], ["turn_on", "turn_on", "turn_off"])
        self.ticks(at(19, 33), at(20, 0), timedelta(minutes=1))
        self.assertEqual(self.action("a", A.OFF, DIMMER).state, A.DONE)
        # B's start never confirmed: its off goes too at B's end (an extra off).
        self.assertEqual([w[0] for w in self.ha.light_writes(entity_id=DIMMER)],
                         ["turn_on", "turn_on", "turn_off", "turn_off"])
        self.assertEqual(self.action("b", A.OFF, DIMMER).attempted_at, at(19, 51))

    def test_restart_part_way_through_a_handover_errs_toward_the_off(self):
        # B's start went out and wasn't read back before the restart. A change
        # made before the app reads the light again looks like a dimmer's own
        # level, so A's off goes (an extra off, allowed) rather than leaving a
        # light it may have turned on.
        self.enable(two_slots(DIMMER, DIMMER))
        self.tick(at(19, 0))
        with self.crash_after_write(), self.assertRaises(Died):
            self.tick(at(19, 31, 30))
        engine.recover()
        self.ha.touch(DIMMER, brightness=20)  # someone dims it meanwhile
        self.tick(at(19, 32))
        self.assertFalse(self.ha.is_on(DIMMER))
        self.assertNotEqual(self.action("a", A.OFF, DIMMER).state, A.RELINQUISHED)

    def test_restart_then_a_hand_change_before_a_settled_on_reading_gets_an_extra_off(self):
        # A's off goes after the restart, so B's start is never read on once
        # settled and has no baseline: turning it on by hand then isn't told
        # apart from B's start, and B's off goes (an extra off, allowed).
        self.enable(two_slots(DIMMER, DIMMER))
        self.tick(at(19, 0))
        with self.crash_after_write(), self.assertRaises(Died):
            self.tick(at(19, 31, 30))
        engine.recover()
        self.tick(at(19, 32))  # A's off goes
        self.tick(at(19, 32, 30))  # B's start reads off once settled: no baseline
        self.assertIsNone(self.action("b", A.ON, DIMMER).fingerprint)
        self.ha.touch(DIMMER, state="on", brightness=20)  # then someone turns it on, dimmed
        self.ticks(at(19, 33), at(19, 52), timedelta(minutes=1))
        self.assertFalse(self.ha.is_on(DIMMER))
        self.assertEqual(self.actions(state=A.RELINQUISHED).count(), 0)

    def three_slots(self):
        return two_slots(DIMMER, DIMMER) + [
            {"id": "c", "name": "C", "after": "b", "edge": "end", "gap": [1, 1], "dur": [20, 20],
             "lights": [{"entity_id": DIMMER, "pct": 30}]}]

    def test_a_third_slot_doesnt_drop_the_off_after_a_cut_short_handover(self):
        # A 19:00-19:30 at 50%, B 19:31-19:51 at 70%, C 19:52-20:12 at 30%.
        self.enable(self.three_slots())
        self.tick(at(19, 0))
        with self.crash_after_write(), self.assertRaises(Died):
            self.tick(at(19, 31, 30))  # B's 70% went out; the app died before confirming
        engine.recover()
        # The app is back just as C is due: nobody touched the light.
        self.tick(at(19, 52, 30))
        off = self.action("a", A.OFF, DIMMER)
        self.assertNotEqual(off.state, A.RELINQUISHED)
        self.assertNotIn(DIMMER, NightPlan.objects.get().relinquished)
        # A's off went (no light left on with nobody owing it), B wasn't replayed.
        self.assertFalse(self.ha.is_on(DIMMER))
        self.assertEqual([w[0] for w in self.ha.light_writes(entity_id=DIMMER)], ["turn_on", "turn_on", "turn_off"])
        self.assertEqual(self.action("c", A.ON, DIMMER).state, A.LEFT_ALONE)
        self.ticks(at(19, 53), at(20, 20), timedelta(minutes=1))
        self.assertEqual(self.action("a", A.OFF, DIMMER).state, A.DONE)
        # B's start never confirmed: its off goes too (an extra off), nothing else.
        self.assertEqual([w[0] for w in self.ha.light_writes(entity_id=DIMMER)],
                         ["turn_on", "turn_on", "turn_off", "turn_off"])
        self.assertFalse(self.ha.is_on(DIMMER))

    def test_restart_after_a_handover_leaves_it_with_the_later_slot(self):
        self.enable(two_slots(DIMMER, DIMMER))
        self.tick(at(19, 0))
        self.tick(at(19, 31, 30))
        engine.recover()
        self.ticks(at(19, 32), at(19, 53), timedelta(minutes=1))
        off = self.action("a", A.OFF, DIMMER)
        self.assertEqual((off.state, off.reason), (A.DONE, "handed_over"))
        self.assertEqual([w[0] for w in self.ha.light_writes(entity_id=DIMMER)], ["turn_on", "turn_on", "turn_off"])
        self.assertEqual(self.action("b", A.OFF, DIMMER).attempted_at, at(19, 51))

    def test_an_off_retry_that_didnt_take_effect_is_handed_over(self):
        self.enable(two_slots(DIMMER, DIMMER))
        self.tick(at(19, 0))
        self.ha.ignore.add(DIMMER)
        self.tick(at(19, 30))  # A's off is sent but doesn't take effect
        self.ha.ignore.clear()
        self.assertTrue(self.ha.is_on(DIMMER))
        self.tick(at(19, 31, 30))  # A's retry and B's start due together: only B's ON
        self.assertEqual([w[0] for w in self.ha.light_writes(entity_id=DIMMER)], ["turn_on", "turn_off", "turn_on"])
        self.assertTrue(self.ha.is_on(DIMMER))
        self.assertEqual(self.action("b", A.ON, DIMMER).state, A.OWNED)
        self.assertEqual(self.action("a", A.OFF, DIMMER).reason, "handed_over")

    def test_an_off_that_took_effect_is_an_ordinary_start(self):
        self.enable(two_slots(DIMMER, DIMMER))
        self.tick(at(19, 0))
        self.ha.lose_reply.add(DIMMER)
        self.tick(at(19, 30))  # A's off took effect; its reply was lost
        self.ha.lose_reply.clear()
        self.assertFalse(self.ha.is_on(DIMMER))
        self.tick(at(19, 31, 30))
        self.assertEqual([w[0] for w in self.ha.light_writes(entity_id=DIMMER)], ["turn_on", "turn_off", "turn_on"])
        self.assertEqual(self.action("b", A.ON, DIMMER).state, A.OWNED)
        self.assertEqual(self.action("a", A.OFF, DIMMER).state, A.DONE)

    def test_shared_light_still_goes_off_when_the_next_start_doesnt_run(self):
        self.enable(two_slots(DIMMER, DIMMER))
        self.tick(at(19, 0))
        self.ha.sun("above_horizon")  # B's start is skipped in the late tick
        self.tick(at(19, 31, 30))
        self.assertEqual([w[0] for w in self.ha.light_writes(entity_id=DIMMER)], ["turn_on", "turn_off"])
        self.assertFalse(self.ha.is_on(DIMMER))
        self.assertEqual(self.action("b", A.ON, DIMMER).state, A.SKIPPED)
        self.assertEqual(self.action("a", A.OFF, DIMMER).state, A.DONE)

    def test_shared_light_changed_by_hand_isnt_taken_over(self):
        self.enable(two_slots(DIMMER, DIMMER))
        self.tick(at(19, 0))
        self.tick(at(19, 1))  # settled
        self.ha.touch(DIMMER, brightness=200)
        self.tick(at(19, 31, 30))
        self.assertEqual([w[0] for w in self.ha.light_writes(entity_id=DIMMER)], ["turn_on"])
        self.assertEqual(self.action("a", A.ON, DIMMER).state, A.RELINQUISHED)
        self.assertEqual(self.action("b", A.ON, DIMMER).state, A.LEFT_ALONE)

    def test_shared_light_same_brightness_stays_with_the_next_slot(self):
        self.shared_light_handover(DIMMER, (50, 50))

    def test_shared_on_off_light_stays_with_the_next_slot(self):
        self.broker.pick(PICK, ONOFF)
        self.ha.light(ONOFF)
        self.shared_light_handover(ONOFF, (None, None))

    def test_shared_light_other_brightness_stays_with_the_next_slot(self):
        self.shared_light_handover(DIMMER, (50, 70))

    def test_restart_before_the_start(self):
        self.enable(one_slot())
        self.tick(at(18, 0))
        self.assertEqual(engine.recover(), 0)
        self.tick(at(19, 0))
        self.assertEqual(self.action("s1", A.ON, DIMMER).state, A.OWNED)

    def test_restart_while_owned_still_turns_off(self):
        self.enable(one_slot())
        self.tick(at(19, 0))
        engine.recover()
        self.tick(at(19, 30))
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.DONE)

    def test_restart_during_an_off_retries_it(self):
        self.enable(one_slot())
        self.tick(at(19, 0))
        with self.crash_after_write(), self.assertRaises(Died):
            self.tick(at(19, 30))
        self.assertEqual(engine.recover(), 1)
        self.tick(at(19, 31))
        off = self.action("s1", A.OFF, DIMMER)
        # It went off before the crash: no second write, just confirmed.
        self.assertEqual((off.state, off.reason), (A.DONE, "already_off"))
        self.assertEqual(len(self.ha.light_writes("turn_off")), 1)

    def test_restart_after_the_start_deadline(self):
        self.enable(one_slot())
        self.tick(at(18, 0))
        self.tick(at(19, 6))
        self.assertEqual(self.action("s1", A.ON, DIMMER).state, A.EXPIRED)
        self.assertEqual(self.ha.light_writes(), [])

    def test_outage_across_one_am_has_no_start_backlog(self):
        self.enable(one_slot(window=("23:30", "23:30"), dur=(60, 60)))
        self.tick(at(22, 0))
        self.ha.down = True
        self.ticks(at(23, 0), at(1, 30, next_day=True), timedelta(minutes=5))
        self.ha.down = False
        self.ticks(at(1, 31, next_day=True), at(3, 0, next_day=True), timedelta(minutes=5))
        self.assertEqual(self.ha.light_writes(), [])
        self.assertEqual(self.action("s1", A.ON, DIMMER).state, A.EXPIRED)
        self.assertTrue(NightPlan.objects.get().finished)

    def test_off_retried_until_two_am_then_unconfirmed(self):
        self.enable(one_slot())
        self.tick(at(19, 0))
        self.ha.ignore.add(DIMMER)
        self.ticks(at(19, 30), at(2, 0, next_day=True), timedelta(minutes=5))
        off = self.action("s1", A.OFF, DIMMER)
        self.assertEqual((off.state, off.reason), (A.UNCONFIRMED, "deadline"))
        tries = len(self.ha.light_writes("turn_off"))
        self.assertGreater(tries, 10)
        self.tick(at(2, 5, next_day=True))
        self.assertEqual(len(self.ha.light_writes("turn_off")), tries)
        self.assertTrue(NightPlan.objects.get().finished)

    def test_off_retry_succeeds_once_ha_listens(self):
        self.enable(one_slot())
        self.tick(at(19, 0))
        self.ha.ignore.add(DIMMER)
        self.tick(at(19, 30))
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.RETRY)
        self.tick(at(19, 30, 30))  # waits a minute between tries
        self.assertEqual(len(self.ha.light_writes("turn_off")), 1)
        self.ha.ignore.discard(DIMMER)
        self.tick(at(19, 31))
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.DONE)

    def test_off_while_ha_down_waits_for_it(self):
        self.enable(one_slot())
        self.tick(at(19, 0))
        self.ha.down = True
        self.ticks(at(19, 30), at(20, 0), timedelta(minutes=1))
        self.ha.down = False
        self.tick(at(20, 1))
        self.assertFalse(self.ha.is_on(DIMMER))


class GrantTests(LightsCase):
    picks = tuple(e for e in DEFAULT_LIGHTS if e != DIMMER)

    def test_unpicked_light_fails_with_no_write(self):
        self.enable(one_slot())
        self.tick(at(19, 0))
        on = self.action("s1", A.ON, DIMMER)
        self.assertEqual((on.state, on.reason), (A.FAILED, "not_allowed"))
        self.assertEqual(self.ha.writes, [])
        self.assertEqual(self.broker.ops("ha.call_service"), [])

    def test_mixed_batch_is_refused_whole_with_no_ha_write(self):
        with self.assertRaises(PermissionDenied):
            ha.call_service("light", "turn_on", [RGB, DIMMER], path=house.PATH)
        self.assertEqual(self.ha.writes, [])

    def test_unknown_grants_wait_then_expire(self):
        self.broker.pick(PICK, DIMMER)
        self.enable(one_slot())
        with mock.patch.object(house, "approved", lambda: None):
            self.ticks(at(19, 0), at(19, 6), timedelta(minutes=1))
        on = self.action("s1", A.ON, DIMMER)
        self.assertEqual((on.state, on.reason), (A.EXPIRED, "grants_unknown"))
        self.assertEqual(self.ha.light_writes(), [])

    def test_group_light_refused(self):
        grp = "light.downstairs"
        self.broker.pick(PICK, grp)
        self.ha.light(grp, template=DIMMER)["attributes"]["entity_id"] = [DIMMER, RGB]
        self.enable(one_slot(grp))
        self.tick(at(19, 0))
        self.assertEqual(self.action("s1", A.ON, grp).reason, "group")
        self.assertEqual(self.ha.light_writes(), [])

    def revoke(self):
        self.broker.ha_picks[(self.broker._default_instance(), PICK)].discard(DIMMER)

    def test_pick_revoked_then_restored_still_turns_it_off(self):
        self.broker.pick(PICK, DIMMER)
        self.enable(one_slot())
        self.tick(at(19, 0))
        self.revoke()
        self.ticks(at(19, 30), at(19, 40), timedelta(minutes=1))
        off = self.action("s1", A.OFF, DIMMER)
        self.assertEqual((off.state, off.reason), (A.RETRY, "not_allowed"))
        self.assertEqual(self.ha.light_writes("turn_off"), [])
        # Never sent while refused: nothing went to the hub, let alone HA.
        self.assertFalse([p for p in self.broker.ops("ha.call_service") if p.get("service") == "turn_off"])
        self.broker.pick(PICK, DIMMER)
        self.ticks(at(19, 41), at(19, 43), timedelta(minutes=1))
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.DONE)
        self.assertFalse(self.ha.is_on(DIMMER))

    def test_pick_revoked_until_two_am_is_blocked(self):
        self.broker.pick(PICK, DIMMER)
        self.enable(one_slot())
        self.tick(at(19, 0))
        self.revoke()
        self.ticks(at(19, 30), at(2, 5, next_day=True), timedelta(minutes=10))
        off = self.action("s1", A.OFF, DIMMER)
        self.assertEqual((off.state, off.reason), (A.BLOCKED, "not_allowed"))
        self.assertEqual(self.ha.light_writes("turn_off"), [])
        self.assertTrue(self.ha.is_on(DIMMER))
        self.assertTrue(NightPlan.objects.get().finished)

    def test_refused_by_the_hub_is_retried(self):
        # The grants read said yes but the hub refused the write (changed in between).
        self.broker.pick(PICK, DIMMER)
        self.enable(one_slot())
        self.tick(at(19, 0))
        with mock.patch.object(house, "allowed", lambda service: None):
            self.revoke()
            self.tick(at(19, 30))
        off = self.action("s1", A.OFF, DIMMER)
        self.assertEqual((off.state, off.reason, off.tries), (A.RETRY, "not_allowed", 0))
        self.broker.pick(PICK, DIMMER)
        self.tick(at(19, 31))
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.DONE)


class SettingsTests(LightsCase):
    def test_edit_mid_evening_does_not_change_tonight(self):
        self.enable(one_slot())
        self.tick(at(18, 0))
        self.enable(one_slot(RGB, window=("19:10", "19:10")))
        self.ticks(at(19, 0), at(19, 31), timedelta(minutes=1))
        self.assertEqual({w[1] for w in self.ha.light_writes()}, {DIMMER})
        self.assertEqual(NightPlan.objects.get().slots, one_slot())

    def test_turning_off_cancels_starts_but_offs_still_run(self):
        self.enable(two_slots(second=RGB, gap=(5, 5)))
        self.tick(at(19, 0))
        cfg = LightsConfig.get()
        cfg.enabled = False
        cfg.save()
        self.ticks(at(19, 1), at(20, 0), timedelta(minutes=1))
        self.assertFalse(self.ha.is_on(DIMMER))
        self.assertEqual(self.action("a", A.OFF, DIMMER).state, A.DONE)
        b = self.action("b", A.ON, RGB)
        self.assertEqual((b.state, b.reason), (A.CANCELLED, "turned_off"))

    def test_off_then_on_again_before_a_later_slot_does_not_start_it(self):
        self.enable(two_slots(second=RGB, gap=(10, 10)))
        self.tick(at(19, 0))
        cfg = LightsConfig.get()
        cfg.enabled = False
        cfg.save()
        engine.cancel_starts("turned_off")  # what the switch does
        cfg.enabled = True
        cfg.save()
        self.ticks(at(19, 1), at(20, 5), timedelta(minutes=1))
        b = self.action("b", A.ON, RGB)
        self.assertEqual((b.state, b.reason), (A.CANCELLED, "turned_off"))
        self.assertEqual(self.ha.light_writes(entity_id=RGB), [])
        self.assertEqual(self.action("a", A.OFF, DIMMER).state, A.DONE)


class ChainTests(LightsCase):
    def test_shared_light_hand_off(self):
        self.enable(two_slots(gap=(1, 1)))
        self.ticks(at(19, 0), at(19, 52), timedelta(seconds=30))
        self.assertEqual([w[0] for w in self.ha.light_writes(entity_id=DIMMER)],
                         ["turn_on", "turn_off", "turn_on", "turn_off"])
        self.assertEqual(self.action("b", A.ON, DIMMER).due, at(19, 31))

    def test_skipped_slot_still_anchors_its_successor(self):
        self.ha.light(DIMMER, on=True)  # someone's on it: A is left alone
        self.enable(two_slots(gap=(1, 1)))
        self.tick(at(19, 0))
        self.ha.touch(DIMMER, state="off", brightness=None)
        self.ticks(at(19, 1), at(19, 31), timedelta(minutes=1))
        self.assertEqual(self.action("a", A.ON, DIMMER).reason, "already_on")
        b = self.action("b", A.ON, DIMMER)
        self.assertEqual((b.state, b.due), (A.OWNED, at(19, 31)))


REAL_ZONE = clock.zone  # before LightsSetup patches it


class TimeZoneTests(LightsCase):
    def test_tz_error_makes_no_plan(self):
        self.zone = clock.TzError("not_set")
        self.enable(one_slot())
        out = self.tick(at(18, 0))
        self.assertEqual(out["tz"], "not_set")
        self.assertFalse(NightPlan.objects.exists())

    def real_zone(self, name, zoneinfo=None):
        """Run the real clock.zone() against a hub Location of ``name``."""
        from types import SimpleNamespace
        clock._cache.update(zone=None, at=0.0)
        self.addCleanup(clock._cache.update, zone=None, at=0.0)
        self._patch("vacation_mode.lights.clock.zone", REAL_ZONE)
        self._patch("bdh_sdk.location.location", lambda: SimpleNamespace(timezone=name))
        if zoneinfo:
            self._patch("vacation_mode.lights.clock.ZoneInfo", zoneinfo)

    def test_the_lodge_zone_loads_in_this_runtime(self):
        # Fails where the image has neither /usr/share/zoneinfo nor the tzdata package.
        from zoneinfo import ZoneInfo
        self.assertEqual(clock.zone_from_name("America/Vancouver"), ZoneInfo("America/Vancouver"))
        import tzdata  # noqa: F401  (a declared dependency, so slim images have zones too)

    def test_zone_missing_from_the_runtime_makes_no_plan_and_no_writes(self):
        from zoneinfo import ZoneInfoNotFoundError

        def missing(name):
            raise ZoneInfoNotFoundError(f"No time zone found with key {name}")
        self.real_zone("America/Vancouver", zoneinfo=missing)
        self.enable(one_slot())
        out = self.tick(at(19, 0))
        self.assertEqual(out["tz"], "unknown")
        self.assertFalse(NightPlan.objects.exists())
        self.assertEqual(self.ha.light_writes(), [])
        from .. import ui
        self.assertEqual(ui.card(now=at(19, 0))["line"]["text"], "Can’t plan tonight")

    def test_zone_lost_while_owned_still_turns_off_on_time(self):
        self.enable(one_slot())
        self.tick(at(19, 0))
        self.zone = clock.TzError("unknown")
        self.tick(at(19, 30))
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.DONE)
        from .. import ui
        card = ui.card(now=at(19, 30))
        self.assertEqual(card["line"]["text"], "Can’t plan tonight")

    def test_zone_lost_after_planning_starts_nothing(self):
        self.enable(one_slot())
        self.tick(at(18, 0))
        self.zone = clock.TzError("unknown")
        self.ticks(at(19, 0), at(19, 31), timedelta(minutes=1))
        self.assertEqual(self.ha.light_writes(), [])
        on = self.action("s1", A.ON, DIMMER)
        self.assertEqual((on.state, on.reason), (A.CANCELLED, "tz"))

    def test_zone_lost_card_still_says_what_it_has_on(self):
        self.enable(one_slot())
        self.tick(at(19, 0))
        self.zone = clock.TzError("unknown")
        from .. import ui
        card = ui.card(now=at(19, 10))
        texts = " ".join(n["text"] for n in card["notes"])
        self.assertIn("will still try to turn off the 1 light", texts)

    def test_plan_times_are_lodge_wall_clock(self):
        self.enable(one_slot())
        self.tick(at(18, 0))
        on = self.action("s1", A.ON, DIMMER)
        self.assertEqual(on.due, at(19, 0))
        self.assertEqual(on.due.astimezone(clock.UTC).hour, 2)


class ChangedTests(TestCase):
    """``house.changed``: values only."""
    FP = {"state": "on", "brightness": 128}

    def st(self, state="on", **attrs):
        return {"state": state, "attributes": attrs, "last_updated": "x", "context": {"id": "y"}}

    def test_never_evidence(self):
        for s in (None, self.st("unavailable"), self.st("unknown"), self.st(brightness=None),
                  self.st(brightness=128 + house.CHANGE_SLACK), self.st(brightness=128 - house.CHANGE_SLACK)):
            self.assertFalse(house.changed(self.FP, s), s)

    def test_evidence(self):
        for s in (self.st("off"), self.st(brightness=128 + house.CHANGE_SLACK + 1), self.st(brightness=20)):
            self.assertTrue(house.changed(self.FP, s), s)

    def test_on_off_light_and_old_fingerprints(self):
        self.assertFalse(house.changed({"state": "on"}, self.st(brightness=3)))
        # A fingerprint saved by an earlier build (timestamps, context) is read for its values only.
        old = {"state": "on", "brightness": 128, "last_updated": "a", "context": "b", "color_mode": "hs"}
        self.assertFalse(house.changed(old, self.st(brightness=128, color_mode="xy")))


class DimmerLimitTests(LightsCase):
    """A dimmer that doesn't land on the level asked for (its own minimum) isn't
    changed by hand: the start never confirms, but its off still goes."""

    def test_a_dimmer_held_at_its_minimum_is_still_turned_off(self):
        self.ha.min_level[DIMMER] = house.brightness_for(20)
        self.enable(one_slot(pct=10))
        self.tick(at(19, 0))
        on = self.action("s1", A.ON, DIMMER)
        self.assertEqual((on.state, on.reason), (A.UNCONFIRMED, "not_confirmed"))
        self.assertEqual(self.ha.states[DIMMER]["attributes"]["brightness"], 51)  # 20 %, not 10 %
        self.ticks(at(19, 0, 30), at(19, 31), timedelta(seconds=30))
        self.assertEqual([w[1] for w in self.ha.light_writes("turn_off")], [DIMMER])
        self.assertFalse(self.ha.is_on(DIMMER))
        self.assertNotIn(DIMMER, NightPlan.objects.get().relinquished)

    def test_a_handover_to_a_dimmer_held_at_its_minimum_keeps_an_off_owed(self):
        # A 19:00-19:30 at 50 %, B 19:31-19:51 at 10 %: the dimmer stops at 20 %.
        slots = two_slots(DIMMER, DIMMER)
        slots[1]["lights"][0]["pct"] = 10
        self.ha.min_level[DIMMER] = house.brightness_for(20)
        self.enable(slots)
        self.tick(at(19, 0))
        self.assertEqual(self.action("a", A.ON, DIMMER).state, A.OWNED)
        self.tick(at(19, 31, 30))  # A's off and B's start in one tick: B's ON goes
        self.assertEqual(self.action("b", A.ON, DIMMER).state, A.UNCONFIRMED)
        self.assertNotEqual(self.action("a", A.OFF, DIMMER).state, A.RELINQUISHED)
        self.ticks(at(19, 32), at(19, 53))
        self.assertFalse(self.ha.is_on(DIMMER))
        self.assertEqual(self.actions(state=A.RELINQUISHED).count(), 0)
        self.assertNotIn(DIMMER, NightPlan.objects.get().relinquished)

    def test_a_dimmer_with_a_35_percent_minimum_asked_for_10_keeps_its_off(self):
        # The reviewer's case: 10 % asked, the dimmer won't go under 35 % (89/255).
        # The level it lands on is what's compared, not the 10 % asked for.
        self.ha.min_level[DIMMER] = 89
        self.enable(one_slot(pct=10))
        self.tick(at(19, 0))
        on = self.action("s1", A.ON, DIMMER)
        self.assertEqual((on.state, on.reason), (A.UNCONFIRMED, "not_confirmed"))
        self.assertEqual(self.ha.states[DIMMER]["attributes"]["brightness"], 89)
        self.tick(at(19, 1))
        self.assertEqual(self.action("s1", A.ON, DIMMER).fingerprint, {"state": "on", "brightness": 89})
        self.ticks(at(19, 1, 30), at(19, 31), timedelta(seconds=30))
        self.assertEqual([w[1] for w in self.ha.light_writes("turn_off")], [DIMMER])
        self.assertFalse(self.ha.is_on(DIMMER))
        self.assertEqual(self.actions(state=A.RELINQUISHED).count(), 0)
        self.assertNotIn(DIMMER, NightPlan.objects.get().relinquished)

    def test_a_clamped_dimmer_turned_up_by_hand_is_let_go(self):
        # Same dimmer; then someone turns it well up: that's a hand change.
        self.ha.min_level[DIMMER] = 89
        self.enable(one_slot(pct=10))
        self.tick(at(19, 0))
        self.tick(at(19, 1))  # settled at 89
        self.ha.touch(DIMMER, user_id="c" * 32, brightness=200)
        self.ticks(at(19, 1, 30), at(19, 31), timedelta(seconds=30))
        self.assertEqual(self.ha.light_writes("turn_off"), [])
        self.assertTrue(self.ha.is_on(DIMMER))
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.RELINQUISHED)

    def test_a_start_whose_reply_was_lost_takes_its_baseline_from_the_first_read(self):
        # No read-back (the reply was lost): the first read that shows it on is the
        # level the start left, so a dimmer held at 35 % still gets its off.
        self.ha.min_level[DIMMER] = 89
        self.ha.lose_reply.add(DIMMER)
        self.enable(one_slot(pct=10))
        self.tick(at(19, 0))
        self.ha.lose_reply.discard(DIMMER)
        self.assertEqual(self.action("s1", A.ON, DIMMER).state, A.UNCONFIRMED)
        self.ticks(at(19, 0, 30), at(19, 31), timedelta(seconds=30))
        self.assertFalse(self.ha.is_on(DIMMER))
        self.assertEqual(self.actions(state=A.RELINQUISHED).count(), 0)


    def drifting(self, levels, then):
        """Readings of the dimmer while it's on: ``levels`` in turn, then ``then``."""
        left = list(levels)

        def read(ids):
            s = self.ha.states[DIMMER]
            if DIMMER in ids and s["state"] == "on":
                s["attributes"]["brightness"] = left.pop(0) if left else then
        self.ha.before_read.append(read)

    def test_a_clamped_dimmer_read_at_several_levels_while_settling_keeps_its_off(self):
        # The reviewer's case: 10 % asked, a 35 % minimum. While it's confirmed
        # it reads 89, 158, 158; it settles back at 89. Nothing read in its
        # first 60 s is a baseline; the settled 89 is.
        self.ha.min_level[DIMMER] = 89
        self.drifting([89, 158, 158], then=89)
        self.enable(one_slot(pct=10))
        self.tick(at(19, 0))
        on = self.action("s1", A.ON, DIMMER)
        self.assertEqual(on.state, A.UNCONFIRMED)
        self.assertIsNone(on.fingerprint)
        self.ticks(at(19, 0, 30), at(19, 31), timedelta(seconds=30))
        self.assertEqual(self.action("s1", A.ON, DIMMER).fingerprint, {"state": "on", "brightness": 89})
        self.assertEqual([w[1] for w in self.ha.light_writes("turn_off")], [DIMMER])
        self.assertFalse(self.ha.is_on(DIMMER))
        self.assertEqual(self.actions(state=A.RELINQUISHED).count(), 0)

    def test_a_start_cut_short_after_its_first_reading_keeps_that_reading(self):
        # Cut short right after the first reading (89): the next tick reads 158
        # (still settling), then 89, the baseline, so the off still goes.
        self.ha.min_level[DIMMER] = 89
        self.drifting([89, 158], then=89)
        cut = []

        def cut_short(seconds):
            if not cut:
                cut.append(1)
                raise RuntimeError("cut short")
        self._patch("vacation_mode.lights.house.sleep", cut_short)
        self.enable(one_slot(pct=10))
        self.tick(at(19, 0))
        self.assertTrue(cut)
        on = self.action("s1", A.ON, DIMMER)
        self.assertEqual((on.state, on.reason), (A.UNCONFIRMED, "interrupted"))
        self.assertIsNone(on.fingerprint)
        self.ticks(at(19, 0, 30), at(19, 31), timedelta(seconds=30))
        self.assertEqual([w[1] for w in self.ha.light_writes("turn_off")], [DIMMER])
        self.assertFalse(self.ha.is_on(DIMMER))
        self.assertEqual(self.actions(state=A.RELINQUISHED).count(), 0)
        self.assertEqual(self.action("s1", A.ON, DIMMER).fingerprint, {"state": "on", "brightness": 89})

    def test_a_dimmer_still_ramping_when_first_read_keeps_its_off(self):
        # First read on its way up (40), then at the 50 % asked for (128): it's
        # about as asked at its slot's end, so it still gets its off.
        self.drifting([40], then=128)
        self.enable(one_slot(pct=50))
        self.tick(at(19, 0))
        on = self.action("s1", A.ON, DIMMER)
        self.assertEqual(on.state, A.OWNED)
        self.assertIsNone(on.fingerprint)
        self.ticks(at(19, 0, 30), at(19, 31), timedelta(seconds=30))
        self.assertEqual(self.action("s1", A.ON, DIMMER).fingerprint, {"state": "on", "brightness": 128})
        self.assertEqual([w[1] for w in self.ha.light_writes("turn_off")], [DIMMER])
        self.assertFalse(self.ha.is_on(DIMMER))
        self.assertEqual(self.actions(state=A.RELINQUISHED).count(), 0)


class SlowConfirmationTests(LightsCase):
    """A confirmation read that takes a long time to answer never holds up
    another light's off, even right before 02:00."""

    def test_slow_off_confirmation_doesnt_push_another_light_past_two(self):
        slots = one_slot()
        slots[0]["lights"].append({"entity_id": RGB, "pct": 30})
        self.enable(slots)
        self.tick(at(19, 0))
        self.assertTrue(self.ha.is_on(DIMMER) and self.ha.is_on(RGB))
        stalled = []

        def slow_reply(ids):
            # Once the dimmer's off went out, the next read of it takes 21 s to answer.
            if not stalled and DIMMER in ids and self.ha.light_writes("turn_off", DIMMER):
                stalled.append(set(ids))
                self.elapsed += 21
        self.ha.before_read.append(slow_reply)
        # The worker was away all evening; both offs are owed at 1:58:35.
        self.tick(at(1, 58, 35, next_day=True))
        self.assertTrue(stalled, "the slow read never happened")
        self.assertEqual([w[1] for w in self.ha.light_writes("turn_off")], [DIMMER, RGB])
        self.tick(at(2, 0, 5, next_day=True))
        self.assertFalse(self.ha.is_on(DIMMER) or self.ha.is_on(RGB))
        for eid in (DIMMER, RGB):
            self.assertEqual(self.action("s1", A.OFF, eid).state, A.DONE)

    def test_slow_writes_never_defer_an_off(self):
        slots = one_slot()
        slots[0]["lights"] += [{"entity_id": RGB, "pct": 30}, {"entity_id": ONOFF, "pct": None}]
        self.broker.pick(PICK, ONOFF)
        self.ha.light(ONOFF)
        self.enable(slots)
        self.tick(at(19, 0))
        self.slow(engine.TICK_BUDGET_S)  # every write takes the whole budget
        self.tick(at(1, 58, 0, next_day=True))
        self.assertEqual(len(self.ha.light_writes("turn_off")), 3)
        self.assertEqual({self.action("s1", A.OFF, e).state for e in (DIMMER, RGB, ONOFF)}, {A.DONE})


class RetryWindowTests(LightsCase):
    """An off whose retry comes due while another light's confirmation is slow
    still gets its own try before 02:00; a confirmation is waited for only so long."""

    def both_on(self):
        slots = one_slot()
        slots[0]["lights"].append({"entity_id": RGB, "pct": 30})
        self.enable(slots)
        self.tick(at(19, 0))
        self.assertTrue(self.ha.is_on(DIMMER) and self.ha.is_on(RGB))

    def test_a_retry_due_during_a_slow_confirmation_still_goes_before_two(self):
        self.both_on()
        # RGB's off went out at 1:57:30 and got no reply; it's tried again from 1:58:30.
        A.objects.filter(slot="s1", kind=A.OFF, entity_id=RGB).update(
            state=A.RETRY, reason="no_reply", tries=1, attempted_at=at(1, 57, 30, next_day=True),
            next_try=at(1, 58, 30, next_day=True))
        stalled = []

        def slow_reply(ids):
            # The dimmer's confirmation answers 21 s later, after RGB's retry time.
            if not stalled and DIMMER in ids and self.ha.light_writes("turn_off", DIMMER):
                stalled.append(set(ids))
                self.elapsed += 21
        self.ha.before_read.append(slow_reply)
        self.tick(at(1, 58, 15, next_day=True))  # the worker's next tick would be in the last minute
        self.assertTrue(stalled, "the slow read never happened")
        self.assertEqual([w[1] for w in self.ha.light_writes("turn_off")], [DIMMER, RGB])
        self.assertFalse(self.ha.is_on(RGB))
        self.tick(at(2, 0, 6, next_day=True))
        for eid in (DIMMER, RGB):
            self.assertEqual(self.action("s1", A.OFF, eid).state, A.DONE, eid)

    def test_a_confirmation_that_doesnt_answer_isnt_waited_for(self):
        self.both_on()
        self._patch("vacation_mode.lights.engine.CONFIRM_LIMIT_S", 0.2)
        self.addCleanup(lambda: [th.join(5) for th in list(engine._confirming)])
        slept = []

        def hanging_reply(ids):
            # A real delay: the reply to the confirmation read takes 1.5 s.
            if not slept and DIMMER in ids and self.ha.light_writes("turn_off", DIMMER):
                slept.append(1)
                time.sleep(1.5)
        self.ha.before_read.append(hanging_reply)
        t0 = time.monotonic()
        self.tick(at(1, 58, 0, next_day=True))
        took = time.monotonic() - t0
        self.assertTrue(slept, "the slow read never happened")
        self.assertLess(took, 1.2)
        self.assertEqual(len(self.ha.light_writes("turn_off")), 2)
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.RETRY)  # not confirmed yet
        for th in list(engine._confirming):
            th.join(5)
        self.tick(at(1, 58, 30, next_day=True))
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.DONE)


class RefusedReadSpanningAStartTests(LightsCase):
    """A start whose light wasn't read before its time (the read came back refused
    after it) expires, even if a fallback read works or the light can be read
    on the next tick. One light the hub keeps refusing doesn't stop the others."""

    def two(self):
        self.enable(one_slot() + one_slot(RGB, window=("19:30", "19:30"), sid="s2", name="B"))
        self.tick(at(18, 0))

    def refuse_across_seven(self, *refused):
        def slow_refusal(ids):
            if self.ha.before_read and len(ids) > 1 and DIMMER in ids:
                self.ha.before_read.clear()
                self.elapsed += 20  # the batch read answers (refused) after 19:00
                self.ha.deny_read = set(refused)
        self.ha.before_read.append(slow_refusal)
        self.tick(at(18, 59, 50))

    def assert_missed(self):
        on = self.action("s1", A.ON, DIMMER)
        self.assertEqual((on.state, on.reason), (A.EXPIRED, "read_denied"))
        self.assertEqual(self.ha.light_writes(entity_id=DIMMER), [])

    def test_fallback_read_works_and_the_light_is_readable_next_tick(self):
        self.two()
        self.refuse_across_seven(RGB)
        self.ha.deny_read = set()
        self.ticks(at(19, 0, 20), at(19, 5))
        self.assert_missed()

    def test_the_refused_light_itself_readable_next_tick(self):
        self.two()
        self.refuse_across_seven(DIMMER)
        self.ha.deny_read = set()
        self.ticks(at(19, 0, 20), at(19, 5))
        self.assert_missed()

    def test_another_light_still_refused_next_tick(self):
        self.two()
        self.refuse_across_seven(RGB)
        self.ticks(at(19, 0, 20), at(19, 5))
        self.assert_missed()

    def test_a_light_refused_all_evening_doesnt_stop_the_others(self):
        self.two()
        self.ha.deny_read = {RGB}
        self.ticks(at(18, 59, 30), at(19, 1))
        self.assertTrue(self.ha.is_on(DIMMER))
        self.assertEqual(self.action("s1", A.ON, DIMMER).state, A.OWNED)

    def test_refused_light_readable_again_after_its_time_is_missed(self):
        self.two()
        self.ha.deny_read = {RGB}
        self.tick(at(19, 29, 50))
        self.ha.deny_read = set()
        self.ticks(at(19, 30, 20), at(19, 35))
        on = self.action("s2", A.ON, RGB)
        self.assertEqual((on.state, on.reason), (A.EXPIRED, "read_denied"))
        self.assertEqual(self.ha.light_writes(entity_id=RGB), [])

    def test_refused_light_readable_again_before_its_time_runs(self):
        self.two()
        self.ha.deny_read = {RGB}
        self.tick(at(19, 20))
        self.ha.deny_read = set()
        self.ticks(at(19, 25), at(19, 31))
        self.assertEqual(self.action("s2", A.ON, RGB).state, A.OWNED)


class ReviveAfterAModeChangeTests(LightsCase):
    """Home or Preheat seen while the routine was off ends the night's starts:
    turning it back on, once the lodge is away again, brings none back."""

    def off_at_ten_past(self):
        self.enable(two_slots(second=RGB))
        self.tick(at(19, 0))
        LightsConfig.objects.update(enabled=False)
        engine.cancel_starts("turned_off", now=at(19, 10))

    def assert_not_revived(self, occ):
        self.ha.occupancy("away")
        self.tick(at(19, 18))
        self.enable()
        self.assertEqual(engine.revive_starts(at(19, 20), occupancy="away"), 0)
        self.ticks(at(19, 20), at(19, 55))
        self.assertEqual(self.ha.light_writes("turn_on", RGB), [])
        b = self.action("b", A.ON, RGB)
        self.assertEqual((b.state, b.reason), (A.CANCELLED, occ))

    def test_home_while_cleaning_up(self):
        self.off_at_ten_past()
        self.ha.occupancy("home")
        self.tick(at(19, 15))
        self.assert_not_revived("home")

    def test_preheat_while_cleaning_up(self):
        self.off_at_ten_past()
        self.ha.occupancy("preheat")
        self.tick(at(19, 15))
        self.assertFalse(self.ha.is_on(DIMMER))
        self.assert_not_revived("preheat")

    def off_before_the_first_slot(self, occ):
        self.enable(two_slots(second=RGB))
        self.tick(at(17, 0))  # tonight's plan is made
        LightsConfig.objects.update(enabled=False)
        engine.cancel_starts("turned_off", now=at(17, 5))
        self.tick(at(17, 10))
        self.ha.occupancy(occ)
        self.tick(at(17, 30))  # the worker sees it while the switch is off
        self.ha.occupancy("away")
        self.tick(at(18, 0))
        self.enable()
        self.assertEqual(engine.revive_starts(at(18, 30), occupancy="away"), 0)
        self.ticks(at(18, 30), at(20, 0), timedelta(minutes=1))
        self.assertEqual(self.ha.light_writes("turn_on"), [])
        for slot, eid in (("a", DIMMER), ("b", RGB)):
            on = self.action(slot, A.ON, eid)
            self.assertEqual((on.state, on.reason), (A.CANCELLED, occ))

    def test_home_before_the_first_slot(self):
        self.off_before_the_first_slot("home")

    def test_preheat_before_the_first_slot(self):
        self.off_before_the_first_slot("preheat")

    def same_mode_before_and_while_off(self, occ):
        self.enable(two_slots(second=RGB))
        self.ha.occupancy(occ)
        self.tick(at(17, 0))  # recorded while on
        LightsConfig.objects.update(enabled=False)
        engine.cancel_starts("turned_off", now=at(17, 5))
        self.tick(at(17, 30))  # seen again while off: no change in mode
        self.ha.occupancy("away")
        self.tick(at(18, 0))
        self.enable()
        self.assertEqual(engine.revive_starts(at(18, 30), occupancy="away"), 0)
        self.ticks(at(18, 30), at(20, 0), timedelta(minutes=1))
        self.assertEqual(self.ha.light_writes("turn_on"), [])
        for slot, eid in (("a", DIMMER), ("b", RGB)):
            on = self.action(slot, A.ON, eid)
            self.assertEqual((on.state, on.reason), (A.CANCELLED, occ))

    def test_home_already_recorded_then_seen_while_off(self):
        self.same_mode_before_and_while_off("home")

    def test_preheat_already_recorded_then_seen_while_off(self):
        self.same_mode_before_and_while_off("preheat")

    def test_home_before_the_first_slot_with_it_left_on_still_runs(self):
        # Ordinary pre-evening behaviour: never turned off, the lodge back to away.
        self.enable(two_slots(second=RGB))
        self.tick(at(17, 0))
        self.ha.occupancy("home")
        self.tick(at(17, 30))
        self.ha.occupancy("away")
        self.ticks(at(18, 0), at(19, 1), timedelta(minutes=1))
        self.assertEqual(self.action("a", A.ON, DIMMER).state, A.OWNED)

    def test_preheat_after_cleanup_finished(self):
        self.off_at_ten_past()
        self.tick(at(19, 30))  # A's light goes off: nothing left to clean up
        self.assertFalse(self.ha.is_on(DIMMER))
        self.ha.occupancy("preheat")
        self.tick(at(19, 31))  # still watched while slots could come back
        self.ha.occupancy("away")
        self.tick(at(19, 32))
        self.enable()
        self.assertEqual(engine.revive_starts(at(19, 32, 10), occupancy="away"), 0)
        self.ticks(at(19, 32, 30), at(19, 55))
        self.assertEqual(self.ha.light_writes("turn_on", RGB), [])

    def test_not_away_when_turned_back_on(self):
        self.off_at_ten_past()
        self.enable()
        self.assertEqual(engine.revive_starts(at(19, 20), occupancy="home"), 0)
        self.assertEqual(engine.revive_starts(at(19, 21), occupancy="away"), 0)
        self.assertEqual(self.action("b", A.ON, RGB).reason, "home")

    def test_mode_unreadable_when_turned_back_on(self):
        self.off_at_ten_past()
        self.enable()
        self.assertEqual(engine.revive_starts(at(19, 20), occupancy=None), 0)
        self.assertEqual(self.action("b", A.ON, RGB).state, A.CANCELLED)

class FinalRoundTests(LightsCase):
    """The last minute before 02:00 (the lead's ruling on the reviewer's five
    races): every 5 s an off goes to every light owed one, all at once, from
    what's saved, never waiting for a reply or a save; nothing new at or after
    02:00; a reply that it went counts the light off, even after 02:00."""

    def owe(self, *eids):
        """``eids`` turned on at 19:00 and still on; their offs not sent yet."""
        self.enable([{"id": "s1", "name": "Test", "window": ["19:00", "19:00"], "dur": [30, 30],
                      "lights": [{"entity_id": e, "pct": 50} for e in eids]}])
        self.tick(at(19, 0))
        self.actions(kind=A.OFF).update(state=A.RETRY, reason="no_reply", next_try=at(2, 0, 10, next_day=True))
        for e in eids:
            self.assertTrue(self.ha.is_on(e), e)
        return NightPlan.objects.get()

    def offs(self):
        return [w[1] for w in self.ha.light_writes("turn_off")]

    # --- the reviewer's probes ----------------------------------------------------
    def test_probe_1_a_stalled_journal_never_holds_up_the_next_round(self):
        # The first off fails (a transient error) and every save of an off
        # stalls 3 s: the round returns at once, and the next one, 5 s later,
        # sends the off without waiting for any save.
        self.owe(DIMMER)
        calls = []

        def flaky(p):
            calls.append(p.get("entity_id"))
            if len(calls) == 1:
                raise FakeBroker.Error("ha_error", "a transient failure", 502)
            return self.ha._call(p)
        self.broker.on("ha.call_service", flaky)
        real_save = A.save

        def stalled(obj, *a, **kw):
            if obj.kind == A.OFF:
                time.sleep(3)
            return real_save(obj, *a, **kw)
        with mock.patch.object(A, "save", stalled):
            for when in (at(1, 59, 51, next_day=True), at(1, 59, 56, next_day=True)):
                started = time.monotonic()
                wait = worker.final_once(when)
                self.assertLess(time.monotonic() - started, 1, when)  # no reply, no save waited for
                self.assertLessEqual(wait, engine.FINAL_ROUND_S)
                deadline = time.monotonic() + 2
                while len(calls) < 2 and time.monotonic() < deadline:
                    time.sleep(0.02)
        self.assertEqual(calls, [DIMMER, DIMMER])
        self.assertFalse(self.ha.is_on(DIMMER))
    def test_probe_2_a_restart_in_the_last_minute_sends_at_once(self):
        # A start cut short by the restart (still "attempting", never settled):
        # the worker starts at 01:59:57 and its first round goes straight away.
        self.owe(DIMMER)
        self.actions(kind=A.ON).update(state=A.ATTEMPTING)
        conn = connections["default"]
        conn.inc_thread_sharing()
        self.addCleanup(conn.dec_thread_sharing)
        real = worker.final_once

        def shared():
            connections["default"] = conn
            return real()
        self._patch("vacation_mode.lights.clock.now", lambda: at(1, 59, 57, next_day=True))
        with mock.patch.object(worker, "_loop", lambda: None), \
                mock.patch.object(worker, "_journal_loop", lambda: None), \
                mock.patch.object(worker, "final_once", shared):
            self.addCleanup(worker.stop)
            started = time.monotonic()
            worker.start()
            while not self.offs() and time.monotonic() - started < 3:
                time.sleep(0.02)
            took = time.monotonic() - started
            worker.stop()
        self.assertEqual(self.offs(), [DIMMER])
        self.assertLess(took, 1.0)
        self.assertFalse(self.ha.is_on(DIMMER))

    def test_probe_3_a_lookup_that_runs_past_2am_sends_nothing(self):
        self.owe(DIMMER)
        clock_at = [at(1, 59, 59, next_day=True) + timedelta(milliseconds=700)]
        real = engine.owed_lights

        def slow(night):
            clock_at[0] += timedelta(milliseconds=500)  # the lookup took half a second
            return real(night)
        with mock.patch.object(engine, "owed_lights", slow):
            self.assertEqual(engine.final_round(lambda: clock_at[0]), [])
        self.assertEqual(self.offs(), [])
        self.assertTrue(self.ha.is_on(DIMMER))

    def test_a_call_sent_just_before_2am_keeps_its_own_4_s(self):
        # Sent 0.1 s before 02:00: its reply may take its full budget, not 0.1 s.
        self.owe(DIMMER)
        seen = []

        def call(service, eid, data=None, deadline=None):
            seen.append(deadline - time.monotonic())
            return "ok", ""
        with mock.patch.object(house, "call", call):
            for th in engine.final_round(lambda: at(2, 0, next_day=True) - timedelta(milliseconds=100)):
                th.join(5)
        self.assertEqual(len(seen), 1)
        self.assertGreater(seen[0], engine.FINAL_IO_LIMIT_S - 0.5)
        self.assertLessEqual(seen[0], engine.FINAL_IO_LIMIT_S)

    def test_a_reply_that_comes_back_after_2am_through_the_broker_counts(self):
        # The reviewer's probe: the off goes 300 ms before 02:00 and its reply
        # comes back about 300 ms after it, well inside its 4 s.
        night = self.owe(DIMMER)
        self.ha.after_write.append(lambda svc, eid: time.sleep(0.6))
        for th in engine.final_round(lambda: at(2, 0, next_day=True) - timedelta(milliseconds=300)):
            th.join(5)
        engine.record_replies()
        self.tick(at(2, 0, 30, next_day=True))
        off = self.action("s1", A.OFF, DIMMER)
        self.assertEqual(off.state, A.DONE)
        self.assertEqual(status.summary(at(2, 1, next_day=True))["may_be_on"], [])
        self.assertEqual(night.pk, off.night_id)

    def test_a_reply_whose_save_fails_is_saved_on_the_next_try(self):
        # The reviewer's probe: the only success of the last round, and its save
        # fails once (the database). It's kept and saved once the database is back.
        from django.db import OperationalError
        from django.db.models import QuerySet
        self.owe(DIMMER)
        for th in engine.final_round(lambda: at(1, 59, 58, next_day=True)):
            th.join(5)
        real, failed = QuerySet.update, []

        def once(qs, **kw):
            if not failed:
                failed.append(1)
                raise OperationalError("database is locked")
            return real(qs, **kw)
        with mock.patch.object(QuerySet, "update", once), self.assertRaises(OperationalError):
            engine.record_replies()
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.RETRY)
        self.tick(at(2, 0, 30, next_day=True))  # given up at 02:00 meanwhile
        self.assertEqual(engine.record_replies(), 1)
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.DONE)
        self.assertEqual(status.summary(at(2, 1, next_day=True))["may_be_on"], [])

    def test_probe_4_a_dimmer_ramping_to_its_minimum_keeps_its_off(self):
        # 10 % asked (26), a 35 % minimum: read 45, then 89, 89, and it stays at 89.
        self.ha.min_level[DIMMER] = 89
        left = [45, 89, 89]

        def read(ids):
            s = self.ha.states[DIMMER]
            if DIMMER in ids and s["state"] == "on":
                s["attributes"]["brightness"] = left.pop(0) if left else 89
        self.ha.before_read.append(read)
        self.enable(one_slot(pct=10))
        self.tick(at(19, 0))
        self.ticks(at(19, 0, 30), at(19, 31))
        self.assertEqual(self.offs(), [DIMMER])
        self.assertFalse(self.ha.is_on(DIMMER))
        self.assertEqual(self.actions(state=A.RELINQUISHED).count(), 0)

    def test_probe_5_a_reply_saved_after_the_off_was_given_up_still_counts(self):
        night = self.owe(DIMMER)
        for th in engine.final_round(lambda: at(1, 59, 58, next_day=True)):
            th.join(5)
        self.tick(at(2, 0, 30, next_day=True))  # 02:00 passed before the reply was saved
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.UNCONFIRMED)
        engine.record_replies()
        off = self.action("s1", A.OFF, DIMMER)
        self.assertEqual(off.state, A.DONE)
        self.assertEqual(off.done_at, at(1, 59, 58, next_day=True))
        self.assertEqual(status.summary(at(2, 1, next_day=True))["may_be_on"], [])
        self.assertEqual(night.pk, off.night_id)

    # --- the ruling, A to E ---------------------------------------------------------
    def test_a_owed_is_every_light_it_turned_on_or_tried_to_but_one_let_go_of(self):
        self.broker.pick(PICK, ONOFF)
        self.ha.light(ONOFF)
        night = self.owe(DIMMER, RGB, ONOFF)
        self.actions(kind=A.ON, entity_id=RGB).update(state=A.UNCONFIRMED)
        self.actions(kind=A.ON, entity_id=ONOFF).update(state=A.ATTEMPTING)  # cut short by a restart
        self.assertEqual(engine.owed_lights(night), {DIMMER, RGB, ONOFF})
        # Turned off and confirmed: still owed (an extra off is fine).
        self.actions(entity_id=DIMMER).update(state=A.DONE)
        self.assertEqual(engine.owed_lights(night), {DIMMER, RGB, ONOFF})
        # Changed by hand, or let go of when the lodge opened: not owed.
        engine._relinquish(night, self.action("s1", A.ON, RGB), self.action("s1", A.OFF, RGB), at(20))
        self.actions(entity_id=ONOFF).update(state=A.RELEASED)
        self.assertEqual(engine.owed_lights(night), {DIMMER})
        night.occupancy = "home"
        self.assertEqual(engine.owed_lights(night), set())

    def test_a_a_later_start_that_never_ran_doesnt_drop_an_earlier_one(self):
        self.enable(two_slots(DIMMER, DIMMER))
        self.tick(at(19, 0))
        self.actions(slot="b", kind=A.ON).update(state=A.EXPIRED)
        self.assertEqual(engine.owed_lights(NightPlan.objects.get()), {DIMMER})

    def test_b_rounds_every_5_s_from_0159_all_lights_at_once(self):
        self.owe(DIMMER, RGB)
        self.assertEqual(worker.final_once(at(1, 58, 59, next_day=True)), 1)
        self.assertEqual(self.offs(), [])
        # A slow light doesn't hold up another, nor the round itself.
        self.ha.after_write.append(lambda svc, eid: time.sleep(2) if eid == DIMMER else None)
        started = time.monotonic()
        threads = engine.final_round(lambda: at(1, 59, 0, next_day=True))
        self.assertLess(time.monotonic() - started, 1)
        for th in threads:
            th.join(5)
        self.assertLess(time.monotonic() - started, 3.5)
        self.assertEqual(sorted(self.offs()), sorted([DIMMER, RGB]))
        # The next round doesn't depend on the last one's replies (none saved).
        self.ha.after_write.clear()
        for th in engine.final_round(lambda: at(1, 59, 5, next_day=True)):
            th.join(5)
        self.assertEqual(sorted(self.offs()), sorted([DIMMER, RGB] * 2))

    def test_b_a_call_that_never_answers_ends_after_4_s(self):
        self.owe(DIMMER)
        self.ha.after_write.append(lambda svc, eid: time.sleep(engine.FINAL_IO_LIMIT_S + 1))
        started = time.monotonic()
        for th in engine.final_round(lambda: at(1, 59, 0, next_day=True)):
            th.join(engine.FINAL_IO_LIMIT_S + 3)
        self.assertLess(time.monotonic() - started, engine.FINAL_IO_LIMIT_S + 1.5)
        self.assertEqual(engine.record_replies(), 0)
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.RETRY)  # not counted

    def test_c_nothing_new_at_or_after_2am(self):
        self.owe(DIMMER)
        for when in (at(2, 0, next_day=True), at(2, 0, 3, next_day=True)):
            self.assertEqual(engine.final_round(lambda: when), [])
            worker.final_once(when)
        self.assertEqual(self.offs(), [])
        # A thread that starts its write only after 02:00 sends nothing either.
        engine._send_off(NightPlan.objects.get().pk, DIMMER, time.monotonic() - 0.01,
                         time.monotonic() + 4, lambda: at(2, 0, next_day=True))
        self.assertEqual(self.offs(), [])

    def test_d_a_reply_that_it_went_shows_the_light_off_else_it_cant_confirm(self):
        self.owe(DIMMER, RGB)
        self.ha.down = True  # RGB's never goes
        with self.assertLogs("vacation_mode.lights.engine", "WARNING"):
            for th in engine.final_round(lambda: at(1, 59, 55, next_day=True)):
                th.join(5)
        self.ha.down = False
        self.actions(kind=A.OFF, entity_id=DIMMER).update(state=A.UNCONFIRMED, reason="deadline")
        engine._replies.put((NightPlan.objects.get().pk, DIMMER, "ok", "", at(2, 0, 2, next_day=True)))
        engine.record_replies()
        self.tick(at(2, 0, 30, next_day=True))
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.DONE)  # back after 02:00, still counts
        self.assertEqual(self.action("s1", A.OFF, RGB).state, A.UNCONFIRMED)
        may = status.summary(at(2, 1, next_day=True))["may_be_on"]
        self.assertEqual([m["entity_id"] for m in may], [RGB])

    def test_e_a_change_counts_only_once_settled_and_away_from_that_reading(self):
        t = at(19, 0)
        b = A(attempted_at=t, pct=10, fingerprint={"state": "on", "brightness": 89})
        on = lambda level: {"state": "on", "attributes": {"brightness": level}}  # noqa: E731
        soon = t + timedelta(seconds=engine.SETTLE_S - 1)
        for st in (on(200), {"state": "off", "attributes": {}}):
            self.assertTrue(engine._could_have_left(b, st, soon))
        later = t + timedelta(seconds=engine.SETTLE_S)
        self.assertTrue(engine._could_have_left(b, on(89 + house.CHANGE_SLACK), later))
        self.assertFalse(engine._could_have_left(b, on(200), later))
        self.assertFalse(engine._could_have_left(b, {"state": "off", "attributes": {}}, later))
        # Not settled yet (no reading since): nothing is someone's change.
        b.fingerprint = None
        for st in (on(200), {"state": "off", "attributes": {}}):
            self.assertTrue(engine._could_have_left(b, st, later + timedelta(hours=1)))

    def test_e_the_baseline_is_the_first_reading_60_s_on_and_never_replaced(self):
        self.enable(one_slot(pct=10))
        self.tick(at(19, 0))
        b = self.action("s1", A.ON, DIMMER)
        self.assertIsNone(b.fingerprint)  # the confirmation reads are too soon
        t = b.attempted_at
        on = lambda level: {"state": "on", "attributes": {"brightness": level, "supported_color_modes": ["brightness"], "color_mode": "brightness"}}  # noqa: E731,E501
        engine._note(b, on(60), t + timedelta(seconds=engine.SETTLE_S - 1))
        self.assertIsNone(b.fingerprint)
        engine._note(b, {"state": "off", "attributes": {}}, t + timedelta(seconds=engine.SETTLE_S))
        self.assertIsNone(b.fingerprint)
        engine._note(b, on(60), t + timedelta(seconds=engine.SETTLE_S))
        self.assertEqual(b.fingerprint["brightness"], 60)
        engine._note(b, on(200), t + timedelta(seconds=engine.SETTLE_S + 30))  # someone's change
        self.assertEqual(self.action("s1", A.ON, DIMMER).fingerprint["brightness"], 60)
        self.assertFalse(engine._could_have_left(b, on(200), t + timedelta(seconds=engine.SETTLE_S + 30)))

    def test_a_dimmer_still_ramping_after_its_confirmation_keeps_its_off(self):
        # The reviewer's probe: 10 % asked, a minimum of 100; the confirmation
        # reads see 45, 50, 55 and it reaches 100 only a few seconds later, so no
        # read during the confirmation sees where it ends up.
        self.ha.min_level[DIMMER] = 100
        left = [45, 50, 55]

        def read(ids):
            s = self.ha.states[DIMMER]
            if DIMMER in ids and s["state"] == "on":
                s["attributes"]["brightness"] = left.pop(0) if left else 100
        self.ha.before_read.append(read)
        self.enable(one_slot(pct=10))
        out = self.tick(at(19, 0))
        self.assertEqual(left, [])
        # The worker wakes for the settled reading and keeps the light owed.
        self.assertEqual(out["wake_at"], at(19, 1))
        night = NightPlan.objects.get()
        self.assertEqual(engine.owed_lights(night), {DIMMER})
        self.tick(at(19, 1))
        self.assertEqual(self.action("s1", A.ON, DIMMER).fingerprint, {"state": "on", "brightness": 100})
        self.ticks(at(19, 1, 30), at(19, 31))
        self.assertEqual(self.offs(), [DIMMER])
        self.assertFalse(self.ha.is_on(DIMMER))
        self.assertEqual(self.actions(state=A.RELINQUISHED).count(), 0)

    def test_a_reading_asked_for_before_60_s_is_never_the_baseline(self):
        # The reviewer's probe: the tick's read starts 59 s after the write and
        # carries 55 (still settling); it comes back at 61 s, by when the
        # dimmer has settled at its minimum of 100. 55 isn't the baseline.
        self.ha.min_level[DIMMER] = 100
        self.enable(one_slot(pct=10))
        self.tick(at(19, 0))
        b = self.action("s1", A.ON, DIMMER)
        self.assertIsNone(b.fingerprint)
        slow = []

        def snapshot(ids):
            if DIMMER in ids and not slow:
                slow.append(1)
                self.ha.states[DIMMER]["attributes"]["brightness"] = 55
                self.elapsed += 2  # comes back at +61 s

        def settled(ids):
            if DIMMER in ids and slow and self.ha.states[DIMMER]["state"] == "on":
                self.ha.states[DIMMER]["attributes"]["brightness"] = 100
        self.ha.before_read.append(settled)
        self.ha.before_read.append(snapshot)
        self.tick(b.attempted_at + timedelta(seconds=59))
        self.assertTrue(slow)
        self.assertIsNone(self.action("s1", A.ON, DIMMER).fingerprint)
        self.ticks(at(19, 1, 30), at(19, 31))
        self.assertEqual(self.action("s1", A.ON, DIMMER).fingerprint, {"state": "on", "brightness": 100})
        self.assertEqual(self.offs(), [DIMMER])
        self.assertFalse(self.ha.is_on(DIMMER))
        self.assertEqual(self.actions(state=A.RELINQUISHED).count(), 0)

    def test_a_failing_journal_keeps_one_reply_per_light_across_nights(self):
        # The reviewer's probe: saving fails for nights on end while the rounds
        # keep going; what's waiting never grows past one per light, the
        # latest, and only the newest night's.
        from django.db import OperationalError
        from django.db.models import QuerySet
        night = self.owe(DIMMER, RGB)

        def fail(qs, **kw):
            raise OperationalError("database is locked")
        sizes = []
        with mock.patch.object(QuerySet, "update", fail):
            for pk in (night.pk, night.pk + 1, night.pk + 2):  # three nights
                for i in range(12):  # a minute of rounds
                    when = at(1, 59, 5 * i, next_day=True)
                    for eid in (DIMMER, RGB):
                        engine._send_off(pk, eid, time.monotonic() + 60, time.monotonic() + 4, lambda: when)
                    with self.assertRaises(OperationalError):
                        engine.record_replies()
                    sizes.append(engine._replies.qsize())
        self.assertLessEqual(max(sizes), 2)
        self.assertEqual(len(self.offs()), 3 * 12 * 2)  # every off still went
        left = []
        while True:
            try:
                left.append(engine._replies.get(block=False))
            except queue.Empty:
                break
        self.assertEqual(sorted((r[0], r[1], r[4]) for r in left),
                         [(night.pk + 2, e, at(1, 59, 55, next_day=True)) for e in sorted((DIMMER, RGB))])

    def test_the_settled_reading_carries_on_after_a_restart(self):
        # Nothing read 60 s on before a restart: the next tick after it takes it.
        self.enable(one_slot(pct=50))
        self.tick(at(19, 0))
        engine._unreadable.clear()
        engine._read_failed.clear()  # a new process: only what's saved
        engine.recover()
        self.assertIsNone(self.action("s1", A.ON, DIMMER).fingerprint)
        self.tick(at(19, 5))
        self.assertEqual(self.action("s1", A.ON, DIMMER).fingerprint, {"state": "on", "brightness": 128})
