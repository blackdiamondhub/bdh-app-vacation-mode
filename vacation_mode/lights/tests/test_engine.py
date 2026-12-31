"""The evening lights engine against the app's real manifest on a FakeBroker and
a fake Home Assistant shaped like Sun Peaks'."""
import threading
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
        # The start may still land late: its off is owed once more in the last pass.
        off = self.action("s1", A.OFF, DIMMER)
        self.assertEqual((off.state, off.reason), (A.RETRY, "until_final"))
        self.tick(at(1, 59, 45, next_day=True))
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
        # slot's end and once more in the last pass. Extra offs are fine.
        self.enable(one_slot())
        self.ha.ignore.add(DIMMER)
        self.tick(at(19, 0))
        self.ha.ignore.clear()
        self.ticks(at(19, 0, 30), at(19, 31), timedelta(seconds=30))
        self.assertEqual([w[1] for w in self.ha.light_writes("turn_off")], [DIMMER])
        self.assertEqual(self.action("s1", A.OFF, DIMMER).reason, "until_final")
        self.tick(at(1, 59, 45, next_day=True))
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

    def test_a_start_that_lands_after_its_off_went_is_turned_off_in_the_last_pass(self):
        self.late_landing_start()
        self.ticks(at(19, 1, 30), at(19, 2))  # still off: the off goes anyway
        self.assertEqual([w[1] for w in self.ha.light_writes("turn_off")], [DIMMER])
        off = self.action("s1", A.OFF, DIMMER)
        self.assertEqual((off.state, off.reason), (A.RETRY, "until_final"))
        self.assertEqual(self.tick(at(19, 2, 30))["wake_at"], at(1, 59, 45, next_day=True))
        self.lands()  # after that off
        self.tick(at(1, 59, 45, next_day=True))
        self.assertFalse(self.ha.is_on(DIMMER))
        self.assertEqual([w[1] for w in self.ha.light_writes("turn_off")], [DIMMER, DIMMER])
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.DONE)

    def test_an_unconfirmed_start_isnt_followed_by_an_off_after_a_hand_change(self):
        self.enable(one_slot())
        self.ha.lose_reply.add(DIMMER)
        self.tick(at(19, 0))
        self.ha.lose_reply.clear()
        self.tick(at(19, 0, 30))  # the first read of it: as the start left it (50 %)
        self.assertEqual(self.action("s1", A.ON, DIMMER).fingerprint, {"state": "on", "brightness": 128})
        self.ha.touch(DIMMER, brightness=20)  # then someone dims it by hand
        self.ticks(at(19, 1), at(19, 31), timedelta(seconds=30))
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
        self.ha.down = True  # can't reach HA until the last pass
        self.ticks(at(19, 30), at(1, 59, 30, next_day=True), timedelta(minutes=10))
        out = self.tick(at(1, 59, 35, next_day=True))
        self.assertIsNotNone(out["wake_at"])  # the worker still wakes for it
        self.assertLess(out["wake_at"], at(2, 0, next_day=True))
        self.ha.down = False
        self.tick(out["wake_at"])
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
        self.ticks(at(19, 30), at(1, 58, next_day=True), timedelta(minutes=1))
        before = len(self.ha.light_writes("turn_off"))
        self.slow(40)
        self.tick(at(1, 59, 30, next_day=True))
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

    def test_restart_then_a_hand_change_after_the_first_read_is_left_alone(self):
        self.enable(two_slots(DIMMER, DIMMER))
        self.tick(at(19, 0))
        with self.crash_after_write(), self.assertRaises(Died):
            self.tick(at(19, 31, 30))
        engine.recover()
        self.tick(at(19, 32))  # A's off goes; B's start is read: on at 50 %, its level now
        self.ha.touch(DIMMER, state="on", brightness=20)  # then someone turns it on, dimmed
        self.ticks(at(19, 33), at(19, 52), timedelta(minutes=1))
        self.assertTrue(self.ha.is_on(DIMMER))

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

    def test_near_on(self):
        dim = True
        # Within about 10 % of what was asked, or on with no level reported: as
        # the start left it. (A dimmer's own limits are judged against what was
        # first read back after the write: DimmerLimitTests.)
        for pct, b in ((50, 128), (50, 128 + house.CHANGE_SLACK), (50, 128 - house.CHANGE_SLACK),
                       (10, 51), (50, None)):
            self.assertTrue(house.near_on(self.st(brightness=b), pct, dim), (pct, b))
        # Off, or a clear change: someone else's doing.
        for pct, b in ((50, 128 + house.CHANGE_SLACK + 1), (50, 60), (10, 89), (100, 200), (30, 20)):
            self.assertFalse(house.near_on(self.st(brightness=b), pct, dim), (pct, b))
        self.assertFalse(house.near_on(self.st("off"), 50, dim))
        self.assertTrue(house.near_on(self.st(brightness=3), 50, False))  # an on/off light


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
        self.assertEqual(on.fingerprint, {"state": "on", "brightness": 89})
        self.ticks(at(19, 0, 30), at(19, 31), timedelta(seconds=30))
        self.assertEqual([w[1] for w in self.ha.light_writes("turn_off")], [DIMMER])
        self.assertFalse(self.ha.is_on(DIMMER))
        self.assertEqual(self.actions(state=A.RELINQUISHED).count(), 0)
        self.assertNotIn(DIMMER, NightPlan.objects.get().relinquished)

    def test_a_clamped_dimmer_turned_up_by_hand_is_let_go(self):
        # Same dimmer; then someone turns it well up: that's a hand change.
        self.ha.min_level[DIMMER] = 89
        self.enable(one_slot(pct=10))
        self.tick(at(19, 0))
        self.ha.touch(DIMMER, user_id="c" * 32, brightness=200)
        self.ticks(at(19, 0, 30), at(19, 31), timedelta(seconds=30))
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

    def test_a_clamped_dimmer_read_several_times_keeps_its_first_reading_and_its_off(self):
        # The reviewer's case: 10 % asked, a 35 % minimum. While it's confirmed
        # it reads 89, 158, 158; it settles back at 89. The first reading is
        # the baseline; the later ones never replace it.
        self.ha.min_level[DIMMER] = 89
        self.drifting([89, 158, 158], then=89)
        self.enable(one_slot(pct=10))
        self.tick(at(19, 0))
        on = self.action("s1", A.ON, DIMMER)
        self.assertEqual(on.state, A.UNCONFIRMED)
        self.assertEqual(on.fingerprint, {"state": "on", "brightness": 89})
        self.ticks(at(19, 0, 30), at(19, 31), timedelta(seconds=30))
        self.assertEqual([w[1] for w in self.ha.light_writes("turn_off")], [DIMMER])
        self.assertFalse(self.ha.is_on(DIMMER))
        self.assertEqual(self.actions(state=A.RELINQUISHED).count(), 0)
        self.assertEqual(self.action("s1", A.ON, DIMMER).fingerprint, {"state": "on", "brightness": 89})

    def test_a_start_cut_short_after_its_first_reading_keeps_that_reading(self):
        # Cut short right after the first reading (89): later ticks read 158,
        # then 89 again. 89 stays the baseline, so the off still goes.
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
        self.assertEqual(on.fingerprint, {"state": "on", "brightness": 89})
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
        self.assertEqual(on.fingerprint, {"state": "on", "brightness": 40})
        self.ticks(at(19, 0, 30), at(19, 31), timedelta(seconds=30))
        self.assertEqual([w[1] for w in self.ha.light_writes("turn_off")], [DIMMER])
        self.assertFalse(self.ha.is_on(DIMMER))
        self.assertEqual(self.actions(state=A.RELINQUISHED).count(), 0)


class FinalPassThreadTests(LightsCase):
    """The last pass runs on its own thread: a tick stuck in a read doesn't hold
    it up (the reviewer's case: a tick from 01:59:44 with a 16 s read)."""

    def in_thread(self, fn):
        conn = connections["default"]
        conn.inc_thread_sharing()
        self.addCleanup(conn.dec_thread_sharing)
        box = {}

        def run():
            connections["default"] = conn  # the test's database (as a live server does)
            try:
                box["out"] = fn()
            except BaseException as exc:  # noqa: BLE001 - handed back to the test
                box["error"] = exc
        th = threading.Thread(target=run, daemon=True)
        th.start()
        self.addCleanup(th.join, 30)
        return th, box

    def test_a_tick_stuck_in_its_read_doesnt_hold_up_the_last_pass(self):
        slots = one_slot()
        slots[0]["lights"].append({"entity_id": RGB, "pct": 30})
        self.enable(slots)
        self.tick(at(19, 0))
        self.ha.down = True  # nothing answers from the slot's end until the last pass
        self.tick(at(19, 30))
        self.ha.down = False
        reading, release, stuck = threading.Event(), threading.Event(), []

        def stuck_read(ids):
            if not stuck:  # the tick's own read: 16 s on its clock
                stuck.append(1)
                reading.set()
                release.wait(20)
                self.elapsed += 16
        self.ha.before_read.append(stuck_read)
        self.addCleanup(release.set)
        th, box = self.in_thread(lambda: self.tick(at(1, 59, 44, next_day=True)))
        self.assertTrue(reading.wait(10), "the tick never read")
        # The worker's last-pass thread, while the tick is still reading.
        with mock.patch("django.db.close_old_connections"):
            worker.final_once(at(1, 59, 45, next_day=True))
        self.assertTrue(th.is_alive(), "the tick should still be stuck")
        self.assertEqual(sorted(w[1] for w in self.ha.light_writes("turn_off")), sorted([DIMMER, RGB]))
        self.assertFalse(self.ha.is_on(DIMMER) or self.ha.is_on(RGB))
        release.set()
        th.join(30)
        self.assertNotIn("error", box)
        for eid in (DIMMER, RGB):
            off = self.action("s1", A.OFF, eid)
            self.assertLess(off.attempted_at, at(2, 0, next_day=True))
            self.assertNotEqual(off.state, A.RELINQUISHED)

class FinalPassConcurrentTests(LightsCase):
    """In the last pass every owed off goes out at once, with no read first:
    lights that are slow to answer can't cost the others their off. Real time
    here (the tick's clock follows the wall clock), as on a hub."""

    def setUp(self):
        super().setUp()
        self._patch("vacation_mode.lights.engine.elapsed", time.monotonic)

    LIGHTS = DEFAULT_LIGHTS[:8]

    def owed_offs_until_the_last_pass(self, lights):
        slots = [dict(one_slot()[0], lights=[{"entity_id": e, "pct": 50} for e in lights])]
        self.enable(slots)
        self.tick(at(19, 0))
        self.assertTrue(all(self.ha.is_on(e) for e in lights))
        self.ha.down = True  # HA isn't answering from the slot's end ...
        self.tick(at(19, 30))
        self.tick(at(1, 59, 30, next_day=True))
        self.ha.down = False  # ... until the last pass
        self.assertTrue(all(a.state in A.PENDING for a in self.actions(kind=A.OFF)))

    def run_to_two(self):
        t, cutoff = at(1, 59, 45, next_day=True), at(2, 0, next_day=True)
        for _ in range(20):  # the worker's wakes until 02:00
            if t >= cutoff:
                break
            out = self.tick(t)
            t = max(out["wake_at"] or out["at"] + timedelta(seconds=30), out["at"])
        self.tick(at(2, 0, 30, next_day=True))
        return cutoff

    def test_eight_owed_lights_four_slow_all_get_their_off_before_two(self):
        # The slow ones first (the order a one-by-one pass would take them in).
        slow = self.LIGHTS[:4]
        lights = list(slow) + list(self.LIGHTS[4:])
        self.owed_offs_until_the_last_pass(lights)

        def slow_read(ids):
            if set(ids) & set(slow):
                time.sleep(1.9)

        def slow_write(svc, eid):
            if svc == "turn_off" and eid in slow:
                time.sleep(1.9)
        self.ha.before_read.append(slow_read)
        self.ha.after_write.append(slow_write)
        cutoff = self.run_to_two()
        for eid in lights:
            with self.subTest(eid):
                self.assertFalse(self.ha.is_on(eid))
                off = self.action("s1", A.OFF, eid)
                self.assertIsNotNone(off.attempted_at)
                self.assertLess(off.attempted_at, cutoff)
        self.assertEqual(sorted(w[1] for w in self.ha.light_writes("turn_off")), sorted(lights))

    def test_a_write_hanging_past_its_limit_isnt_counted_and_goes_again(self):
        slow, other = DIMMER, RGB
        self.owed_offs_until_the_last_pass([slow, other])
        hung = []

        def hanging_write(svc, eid):
            if not hung and svc == "turn_off" and eid == slow:
                hung.append(1)
                time.sleep(engine.FINAL_IO_LIMIT_S + 1)
        self.ha.after_write.append(hanging_write)
        self.tick(at(1, 59, 45, next_day=True))
        self.assertTrue(hung)
        cutoff = at(2, 0, next_day=True)
        self.assertFalse(self.ha.is_on(other))
        self.assertLess(self.action("s1", A.OFF, other).attempted_at, cutoff)
        # No answer in time: not sent as far as the hub knows, so it went again.
        self.assertEqual(len(self.ha.light_writes("turn_off", slow)), 2)
        self.assertFalse(self.ha.is_on(slow))
        off = self.action("s1", A.OFF, slow)
        self.assertEqual(off.tries, 2)
        self.assertLess(off.attempted_at, cutoff)

    def test_a_late_refusal_is_consumed_and_the_off_goes_again(self):
        # The reviewer's case: the first off is answered with a refusal only after
        # the call's limit. That isn't "sent": it's tried again before 02:00.
        refused, other = DIMMER, RGB
        self.owed_offs_until_the_last_pass([refused, other])
        real, first = self.ha._call, []

        def call(p):
            if p.get("service") == "turn_off" and p.get("entity_id") == refused and not first:
                first.append(1)
                time.sleep(engine.FINAL_IO_LIMIT_S + 1.5)
                raise FakeBroker.Error("forbidden", "not allowed", 403)
            return real(p)
        self.broker.on("ha.call_service", call)
        self.tick(at(1, 59, 45, next_day=True))
        self.assertTrue(first)
        cutoff = at(2, 0, next_day=True)
        for eid in (refused, other):
            with self.subTest(eid):
                self.assertFalse(self.ha.is_on(eid))
                self.assertLess(self.action("s1", A.OFF, eid).attempted_at, cutoff)

    def test_a_write_that_never_answers_is_unconfirmed_after_two(self):
        self.owed_offs_until_the_last_pass([DIMMER])
        self.ha.ignore.add(DIMMER)  # still on

        def hang(svc, eid):
            if svc == "turn_off":
                time.sleep(3.5)
        self.ha.after_write.append(hang)
        started = time.monotonic()
        self.tick(at(1, 59, 57, next_day=True))  # 3 s left
        self.assertLess(time.monotonic() - started, 3 + engine.FINAL_IO_LIMIT_S)
        self.assertGreaterEqual(len(self.ha.light_writes("turn_off", DIMMER)), 1)
        off = self.action("s1", A.OFF, DIMMER)
        self.assertNotIn(off.pk, engine._final_seen.get(off.night_id, ()))
        self.assertFalse(engine._final_sent(off.night, off))
        self.ha.after_write.clear()
        self.tick(at(2, 0, 30, next_day=True))
        off.refresh_from_db()
        self.assertEqual((off.state, off.reason), (A.UNCONFIRMED, "deadline"))
    def test_a_light_let_go_of_gets_no_off_in_the_last_pass(self):
        self.owed_offs_until_the_last_pass([DIMMER, RGB])
        # Changed by hand (as _relinquish leaves it): no longer owed.
        A.objects.filter(slot="s1", entity_id=RGB).update(state=A.RELINQUISHED, reason="changed")
        self.run_to_two()
        self.assertEqual([w[1] for w in self.ha.light_writes("turn_off")], [DIMMER])
        self.assertTrue(self.ha.is_on(RGB))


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
        # The worker was away all evening; both offs are owed at 1:59:35.
        self.tick(at(1, 59, 35, next_day=True))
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
        # RGB's off went out at 1:58:30 and got no reply; it's tried again from 1:59:30.
        A.objects.filter(slot="s1", kind=A.OFF, entity_id=RGB).update(
            state=A.RETRY, reason="no_reply", tries=1, attempted_at=at(1, 58, 30, next_day=True),
            next_try=at(1, 59, 30, next_day=True))
        stalled = []

        def slow_reply(ids):
            # The dimmer's confirmation answers 21 s later, after RGB's retry time.
            if not stalled and DIMMER in ids and self.ha.light_writes("turn_off", DIMMER):
                stalled.append(set(ids))
                self.elapsed += 21
        self.ha.before_read.append(slow_reply)
        self.tick(at(1, 59, 15, next_day=True))  # the worker's next tick would be after 02:00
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
        self.tick(at(1, 59, 0, next_day=True))
        took = time.monotonic() - t0
        self.assertTrue(slept, "the slow read never happened")
        self.assertLess(took, 1.2)
        self.assertEqual(len(self.ha.light_writes("turn_off")), 2)
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.RETRY)  # not confirmed yet
        for th in list(engine._confirming):
            th.join(5)
        self.tick(at(1, 59, 30, next_day=True))
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.DONE)


class FinalPassTests(LightsCase):
    """The worker wakes for an off retry and for its last pass before 02:00 on
    its own schedule: a confirmation still waiting for its reply never moves it."""

    def both_on(self):
        slots = one_slot()
        slots[0]["lights"].append({"entity_id": RGB, "pct": 30})
        self.enable(slots)
        self.tick(at(19, 0))

    def rgb_retry(self, sent, next_try):
        # RGB's off went out at ``sent`` and got no reply (it didn't happen).
        A.objects.filter(slot="s1", kind=A.OFF, entity_id=RGB).update(
            state=A.RETRY, reason="no_reply", tries=1, attempted_at=sent, next_try=next_try)

    def hang_dimmer_confirmation(self, seconds):
        self._patch("vacation_mode.lights.engine.CONFIRM_LIMIT_S", 0.2)
        self.addCleanup(lambda: [th.join(10) for th in list(engine._confirming)])
        self.release = threading.Event()  # the reply arrives when the test says so
        self.addCleanup(self.release.set)
        hung = []

        def hanging_reply(ids):
            if not hung and DIMMER in ids and self.ha.light_writes("turn_off", DIMMER):
                hung.append(1)
                self.release.wait(seconds)  # a real delay: the reply is still on its way
        self.ha.before_read.append(hanging_reply)
        return hung

    def run_worker(self, start, until):
        """The worker's loop on lodge time: each wake comes from the last tick."""
        t, wakes = start, []
        while t < until:
            wakes.append(t)
            out = self.tick(t)
            t = t + timedelta(seconds=worker.next_wait(out, now=t))
        return wakes

    def test_outstanding_confirmation_doesnt_cost_another_light_its_last_off(self):
        self.both_on()
        # RGB's off got no reply; it's tried again from 1:59:45, after the next
        # half-minute tick would have been (2:00 and later).
        self.rgb_retry(at(1, 58, 45, next_day=True), at(1, 59, 45, next_day=True))
        hung = self.hang_dimmer_confirmation(30)
        first = at(1, 59, 28, next_day=True)
        out = self.tick(first)
        self.assertTrue(hung, "the slow read never happened")
        self.assertTrue(engine._confirming and engine._confirming[0].is_alive(), "the reply came already")
        self.assertEqual([w[1] for w in self.ha.light_writes("turn_off")], [DIMMER])
        self.assertLessEqual(out["wake_at"], at(1, 59, 45, next_day=True))
        wakes = self.run_worker(first + timedelta(seconds=worker.next_wait(out, now=first)),
                                at(1, 59, 46, next_day=True))
        self.assertTrue(engine._confirming[0].is_alive(), "the reply should still be outstanding")
        self.assertLess(wakes[-1], at(2, 0, next_day=True))
        # The last pass sends every off still owed (the dimmer's again: unconfirmed).
        self.assertEqual(len(self.ha.light_writes("turn_off", RGB)), 1)
        self.assertFalse(self.ha.is_on(RGB))
        self.release.set()
        for th in list(engine._confirming):
            th.join(10)
        self.tick(at(1, 59, 55, next_day=True))
        for eid in (DIMMER, RGB):
            self.assertEqual(self.action("s1", A.OFF, eid).state, A.DONE, eid)

    def test_last_pass_tries_an_off_whose_retry_would_be_after_two(self):
        self.both_on()
        # RGB's off got no reply; its next retry would be after 02:00.
        self.rgb_retry(at(1, 59, 10, next_day=True), at(2, 0, 10, next_day=True))
        out = self.tick(at(1, 59, 25, next_day=True))
        self.assertEqual([w[1] for w in self.ha.light_writes("turn_off")], [DIMMER])
        self.assertEqual(out["wake_at"], at(1, 59, 45, next_day=True))  # the last pass
        self.assertEqual(worker.next_wait(out, now=at(1, 59, 25, next_day=True)), 20)
        out = self.tick(out["wake_at"])
        self.assertEqual([w[1] for w in self.ha.light_writes("turn_off")], [DIMMER, RGB])
        self.assertFalse(self.ha.is_on(RGB))
        self.assertIsNone(out["wake_at"])

    def test_a_slow_refused_light_probe_waits_for_an_eligible_off(self):
        # Slot A's off is due; slot B's light can't be read (its start is later).
        self.enable(one_slot() + one_slot(RGB, window=("19:45", "19:45"), sid="s2", name="B"))
        self.tick(at(19, 0))
        self.ha.deny_read = {RGB}
        order = []

        def probe(ids):
            if set(ids) == {RGB}:
                order.append("probe")
                self.elapsed += 20  # a slow probe
        self.ha.before_read.append(probe)
        self.ha.after_write.append(lambda svc, eid: order.append(f"{svc} {eid}"))
        self.tick(at(19, 30))
        self.assertEqual(order, [f"turn_off {DIMMER}", "probe"])


class FinalPassCrossingTests(LightsCase):
    """The last pass before 02:00 happens once for every off still owed, even when
    a tick crosses into it after skipping one; a light gets one write per tick;
    a read that fails fast never makes the worker spin."""

    def both_on(self):
        slots = one_slot()
        slots[0]["lights"].append({"entity_id": RGB, "pct": 30})
        self.enable(slots)
        self.tick(at(19, 0))
        self.assertTrue(self.ha.is_on(DIMMER) and self.ha.is_on(RGB))

    def off(self, eid):
        return A.objects.filter(slot="s1", kind=A.OFF, entity_id=eid)

    def timed_tick(self, start):
        """A tick, and when it ended on the tick's own clock."""
        e0 = self.elapsed
        out = self.tick(start)
        return out, start + timedelta(seconds=self.elapsed - e0)

    def run_worker(self, start, until):
        """The worker's loop: each wait counts from when the last tick ended."""
        t, waits = start, []
        while t < until:
            out, end = self.timed_tick(t)
            w = worker.next_wait(out, now=end)
            waits.append((end, w))
            t = end + timedelta(seconds=w)
        return waits

    def lost_once(self, eid, delay=0):
        """The first off to ``eid`` isn't carried out and its reply is lost
        (taking ``delay`` seconds of the tick's time)."""
        real, first = self.ha._call, []

        def call(p):
            if p.get("service") == "turn_off" and p.get("entity_id") == eid and not first:
                first.append(1)
                self.ha.writes.append(("turn_off", eid, {}))
                self.elapsed += delay
                raise FakeBroker.Error("ha_error", "timed out waiting for Home Assistant", 504)
            return real(p)
        self.broker.on("ha.call_service", call)

    def final_sent(self, eid):
        a = self.off(eid).get()
        return engine._final_sent(a.night, a)

    def test_a_tick_that_crosses_into_the_last_pass_after_skipping_an_off(self):
        self.both_on()
        # RGB's off got no reply; its retry would be after 02:00. It sorts first.
        self.off(RGB).update(due=at(19, 20), state=A.RETRY, reason="no_reply", tries=1,
                             attempted_at=at(1, 59, 10, next_day=True), next_try=at(2, 0, 10, next_day=True))
        # The dimmer's off retries at 1:59:40: it goes in the tick's second sweep.
        self.off(DIMMER).update(state=A.RETRY, reason="no_reply", tries=1,
                                attempted_at=at(1, 58, 40, next_day=True), next_try=at(1, 59, 40, next_day=True))
        # RGB was refused earlier; its probe answers slowly (01:59:35 -> 01:59:46).
        night = A.objects.first().night
        engine._unreadable[night.pk] = {RGB}
        probed = []

        def slow_probe(ids):
            if set(ids) == {RGB} and not probed:
                probed.append(1)
                self.elapsed += 11
        self.ha.before_read.append(slow_probe)
        self.slow(5)  # the dimmer's write takes 5 s
        out, end = self.timed_tick(at(1, 59, 30, next_day=True))
        self.assertGreaterEqual(end, at(1, 59, 45, next_day=True))
        self.assertLess(end, at(2, 0, next_day=True))
        # The tick ran into the last pass, so RGB's off went before it ended.
        self.assertEqual([w[1] for w in self.ha.light_writes("turn_off")], [DIMMER, RGB])
        self.assertFalse(self.ha.is_on(RGB))
        self.assertTrue(self.final_sent(RGB))

    def test_a_read_failure_that_crosses_into_the_last_pass(self):
        self.both_on()
        self.off(RGB).update(state=A.RETRY, reason="no_reply", tries=1,
                             attempted_at=at(1, 59, 10, next_day=True), next_try=at(2, 0, 10, next_day=True))
        self.off(DIMMER).update(state=A.RETRY, reason="no_reply", tries=1,
                                attempted_at=at(1, 59, 10, next_day=True), next_try=at(2, 0, 10, next_day=True))
        hang = []

        def hanging_then_down(ids):
            if not hang:
                hang.append(1)
                self.elapsed += 7  # 01:59:40 -> 01:59:47, then fails
                self.ha.down = True
        self.ha.before_read.append(hanging_then_down)
        out = self.tick(at(1, 59, 40, next_day=True))
        self.assertEqual(out["occupancy"], "ha_down")
        # The worker's own thread has the last pass due: it doesn't wait for a tick.
        self.assertEqual(engine.final_at(at(1, 59, 47, next_day=True)), at(1, 59, 45, next_day=True))
        self.ha.down = False
        self.assertTrue(engine.final_pass(at(1, 59, 48, next_day=True)))
        self.assertEqual(sorted(w[1] for w in self.ha.light_writes("turn_off")), sorted([DIMMER, RGB]))
        self.assertIsNone(engine.final_at(at(1, 59, 49, next_day=True)))

    def test_an_off_with_no_answer_in_the_last_pass_goes_again_until_two(self):
        self.both_on()
        self.off(DIMMER).update(state=A.RETRY, reason="no_reply", tries=1,
                                attempted_at=at(1, 59, 10, next_day=True), next_try=at(2, 0, 10, next_day=True))
        self.ha.ignore.add(DIMMER)      # HA still shows it on...
        self.ha.lose_reply.add(DIMMER)  # ...and the reply doesn't come back
        # RGB's off isn't due until 1:59:47: in the last pass it goes anyway.
        self.off(RGB).update(due=at(1, 59, 47, next_day=True))
        self.slow(3)
        self.tick(at(1, 59, 45, next_day=True))
        self.assertGreaterEqual(len(self.ha.light_writes("turn_off", DIMMER)), 2)
        self.assertEqual(len(self.ha.light_writes("turn_off", RGB)), 1)
        self.assertFalse(self.ha.is_on(RGB))
        self.assertTrue(self.final_sent(RGB))
        self.assertFalse(self.final_sent(DIMMER))  # never answered: not counted as sent
        self.ha.after_write.clear()
        self.tick(at(2, 0, 30, next_day=True))
        off = self.off(DIMMER).get()
        self.assertEqual((off.state, off.reason), (A.UNCONFIRMED, "deadline"))

    def test_a_lost_reply_just_before_the_last_pass_leaves_it_owed(self):
        self.enable(one_slot())
        self.tick(at(19, 0))
        # The off goes at 1:59:43 (before the last pass); its reply is lost at
        # 1:59:46 and the light is still on.
        self.lost_once(DIMMER, delay=3)
        out, end = self.timed_tick(at(1, 59, 43, next_day=True))
        self.assertGreaterEqual(end, at(1, 59, 45, next_day=True))
        self.assertLess(end, at(2, 0, next_day=True))
        self.assertEqual(len(self.ha.light_writes("turn_off", DIMMER)), 2)  # the last pass sent it again
        self.assertFalse(self.ha.is_on(DIMMER))
        self.assertTrue(self.final_sent(DIMMER))

    def test_a_ticks_off_that_would_go_inside_the_last_pass_is_left_to_it(self):
        self.enable(one_slot())
        self.tick(at(19, 0))
        reads = []

        def slow_fresh_read(ids):
            if DIMMER in ids:
                reads.append(1)
                if len(reads) == 2:  # the fresh read right before the tick's write
                    self.elapsed += 2
        self.ha.before_read.append(slow_fresh_read)
        # It's looked at at 1:59:44 and would be sent at 1:59:46, in the last pass.
        out, end = self.timed_tick(at(1, 59, 44, next_day=True))
        self.assertEqual(len(self.ha.light_writes("turn_off", DIMMER)), 1)
        self.assertFalse(self.ha.is_on(DIMMER))
        self.assertTrue(self.final_sent(DIMMER))
        self.assertIsNone(out["wake_at"])

    def slow_journal(self, seconds, only=A.ATTEMPTING):
        """Each save of an off (only those marking it as being sent, unless
        ``only`` is None) takes ``seconds``."""
        real = A.save
        case = self

        def save(this, *args, **kw):
            real(this, *args, **kw)
            if this.kind == A.OFF and (only is None or this.state == only):
                case.elapsed += seconds
        self._patch("vacation_mode.models.PlanAction.save", save)

    def test_an_off_whose_journal_save_crosses_into_the_last_pass_goes_in_it(self):
        self.enable(one_slot())
        self.tick(at(19, 0))
        self.slow_journal(1.2)
        out, end = self.timed_tick(at(1, 59, 44, next_day=True))  # would be sent at 1:59:45.2
        self.assertEqual(len(self.ha.light_writes("turn_off", DIMMER)), 1)
        self.assertFalse(self.ha.is_on(DIMMER))
        self.assertTrue(self.final_sent(DIMMER))
        self.assertIsNone(out["wake_at"])

    def sends_at(self, start):
        """When each off was sent, on the tick's clock."""
        e0, sent = self.elapsed, []
        self.ha.after_write.append(
            lambda svc, eid: svc == "turn_off" and sent.append((eid, start + timedelta(seconds=self.elapsed - e0))))
        return sent

    def test_half_a_second_before_two_with_slow_saves_every_off_still_goes(self):
        # The reviewer's case: every save of an off takes 0.3 s and half a second
        # is left. The offs go first, the saves after.
        self.both_on()
        self.slow_journal(0.3, only=None)
        start = at(1, 59, 59, next_day=True) + timedelta(milliseconds=500)
        sent = self.sends_at(start)
        self.tick(start)
        self.assertEqual(sorted(e for e, _ in sent), sorted([DIMMER, RGB]))
        self.assertTrue(all(when < at(2, 0, next_day=True) for _, when in sent), sent)
        self.assertFalse(self.ha.is_on(DIMMER) or self.ha.is_on(RGB))

    def test_a_restart_half_a_second_before_two_with_slow_saves_still_sends_every_off(self):
        # A restart left both offs mid-write; settling them takes 0.3 s each.
        self.both_on()
        self.off(DIMMER).update(state=A.ATTEMPTING, attempted_at=at(1, 59, 40, next_day=True))
        self.off(RGB).update(state=A.ATTEMPTING, attempted_at=at(1, 59, 40, next_day=True))
        self.slow_journal(0.3, only=None)
        start = at(1, 59, 59, next_day=True) + timedelta(milliseconds=500)
        sent = self.sends_at(start)
        self.tick(start)
        self.assertEqual(sorted(e for e, _ in sent), sorted([DIMMER, RGB]))
        self.assertTrue(all(when < at(2, 0, next_day=True) for _, when in sent), sent)
        self.assertFalse(self.ha.is_on(DIMMER) or self.ha.is_on(RGB))

    def test_a_refusal_in_the_last_pass_isnt_its_last_pass(self):
        self.enable(one_slot())
        self.tick(at(19, 0))
        real, calls = house.call, []

        def refused(svc, eid, data=None, **kw):
            if svc != "turn_off":
                return real(svc, eid, data, **kw)
            calls.append(self.elapsed)
            self.elapsed += 4  # each refusal takes 4 s of the pass's time
            return "denied", "refused"
        self._patch("vacation_mode.lights.house.call", refused)
        self.tick(at(1, 59, 46, next_day=True))
        self.assertEqual(self.ha.light_writes("turn_off"), [])  # nothing was sent
        self.assertGreaterEqual(len(calls), 2)  # tried again before 02:00
        self.assertFalse(self.final_sent(DIMMER))

    def test_a_late_read_failure_still_leaves_one_try_before_two(self):
        self.enable(one_slot())
        self.tick(at(19, 0))
        hang = []

        def hanging_then_down(ids):
            if not hang:
                hang.append(1)
                self.elapsed += 18  # 01:59:40 -> 01:59:58, then fails
                self.ha.down = True
        self.ha.before_read.append(hanging_then_down)
        out, end = self.timed_tick(at(1, 59, 40, next_day=True))
        self.assertEqual(out["occupancy"], "ha_down")
        self.ha.down = False
        # The worker's last-pass thread, at 01:59:58.5.
        with mock.patch("django.db.close_old_connections"):
            self.assertEqual(worker.final_once(end + timedelta(milliseconds=500)), worker.FINAL_AGAIN_S)
        self.assertEqual(len(self.ha.light_writes("turn_off", DIMMER)), 1)
        self.assertFalse(self.ha.is_on(DIMMER))

    def test_failures_in_the_last_pass_back_off_and_stop_at_two(self):
        self.enable(one_slot())
        self.tick(at(19, 0))
        tries = []

        def down(p):
            tries.append(self.elapsed)
            self.elapsed += 5
            raise FakeBroker.Error("ha_error", "Home Assistant isn't answering", 502)
        self.broker.on("ha.call_service", down)
        started = time.monotonic()
        out = self.tick(at(1, 59, 45, next_day=True))
        self.assertEqual(len(tries), 3)  # 1:59:45, :50, :55; not at 02:00
        self.assertGreaterEqual(time.monotonic() - started, 2 * engine.FINAL_AGAIN_S)
        self.assertIsNone(out["wake_at"])
    def test_fast_read_failures_back_off(self):
        self.both_on()
        self.ha.down = True  # every read fails at once; the dimmer's off is overdue from 19:30
        waits = self.run_worker(at(19, 31), at(19, 41))
        self.assertTrue(all(w >= worker.TICK_S for _, w in waits), waits[:5])
        self.assertLessEqual(len(waits), 21)

    def test_failed_reads_still_wake_for_the_last_pass(self):
        self.both_on()
        self.ha.down = True
        out = self.tick(at(1, 59, 0, next_day=True))  # its retry would be 2:00:00: too late
        self.assertEqual(out["wake_at"], at(1, 59, 45, next_day=True))
        self.ha.down = False
        self.tick(out["wake_at"])
        self.assertEqual(sorted(w[1] for w in self.ha.light_writes("turn_off")), sorted([DIMMER, RGB]))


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
