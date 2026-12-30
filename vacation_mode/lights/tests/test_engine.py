"""The evening lights engine against the app's real manifest on a FakeBroker and
a fake Home Assistant shaped like Sun Peaks'."""
from datetime import timedelta
from unittest import mock

from bdh_sdk import ha
from bdh_sdk.rpc import PermissionDenied

from vacation_mode.models import LightsConfig, NightPlan, PlanAction as A

from .. import clock, engine, house, plan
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

    def test_home_then_away_again_resumes_later_slots(self):
        self.enable(two_slots(second=RGB, gap=(10, 10)))
        self.tick(at(19, 0))
        self.ha.occupancy("home")
        self.tick(at(19, 10))
        self.ha.occupancy("away")
        self.ticks(at(19, 20), at(19, 45), timedelta(minutes=1))
        self.assertEqual(self.action("a", A.ON, DIMMER).state, A.RELEASED)
        self.assertEqual(self.action("b", A.ON, RGB).state, A.OWNED)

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

    def test_brightness_only_change(self):
        self.owned()
        self.ha.touch(DIMMER, user_id="c" * 32, brightness=129)
        self.assert_left_on()

    def test_off_and_on_again_to_the_same_value(self):
        self.owned()
        b = self.ha.states[DIMMER]["attributes"]["brightness"]
        self.ha.touch(DIMMER, state="off", brightness=None)
        self.ha.touch(DIMMER, state="on", brightness=b)
        self.assert_left_on()

    def test_another_hub_credential_writer(self):
        # Something else using the hub's own HA credential (same user id) still counts.
        self.owned()
        self.ha.touch(DIMMER, user_id=HUB_USER, brightness=128)
        self.assert_left_on()

    def test_turned_off_by_someone_needs_no_write(self):
        self.owned()
        self.ha.touch(DIMMER, state="off", brightness=None)
        self.tick(at(19, 30))
        self.assertEqual(self.ha.light_writes("turn_off"), [])
        self.assertEqual(self.action("s1", A.OFF, DIMMER).reason, "already_off")

    def test_changed_light_is_left_alone_for_the_rest_of_the_evening(self):
        self.owned(two_slots(gap=(5, 5)))
        self.ha.touch(DIMMER, brightness=40)
        self.tick(at(19, 30))
        self.ha.touch(DIMMER, state="off", brightness=None)
        self.ticks(at(19, 31), at(19, 56), timedelta(minutes=1))
        b = self.action("b", A.ON, DIMMER)
        self.assertEqual((b.state, b.reason), (A.LEFT_ALONE, "changed"))
        self.assertEqual(self.ha.light_writes("turn_on"), [("turn_on", DIMMER, {"brightness_pct": 50})])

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

    def test_not_confirmed_is_never_owned_or_turned_off(self):
        self.ha.ignore.add(DIMMER)
        self.enable(one_slot())
        self.ticks(at(19, 0), at(19, 31), timedelta(minutes=1))
        on = self.action("s1", A.ON, DIMMER)
        self.assertEqual((on.state, on.reason), (A.UNCONFIRMED, "not_confirmed"))
        self.assertEqual(self.ha.light_writes("turn_off"), [])
        self.assertEqual(len(self.ha.light_writes("turn_on")), 1)

    def test_lost_reply_is_unconfirmed_and_never_resent(self):
        self.ha.lose_reply.add(DIMMER)
        self.enable(one_slot())
        self.ticks(at(19, 0), at(19, 31), timedelta(minutes=1))
        on = self.action("s1", A.ON, DIMMER)
        self.assertEqual((on.state, on.reason), (A.UNCONFIRMED, "no_reply"))
        self.assertEqual(len(self.ha.light_writes("turn_on")), 1)
        self.assertEqual(self.ha.light_writes("turn_off"), [])
        # It happened anyway: the light is on, and the status says it may be.
        self.assertTrue(self.ha.is_on(DIMMER))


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


class RestartTests(LightsCase):
    def crash_after_write(self):
        real = house.call

        def call(*a, **kw):
            real(*a, **kw)
            raise RuntimeError("the process died here")
        return mock.patch.object(house, "call", call)

    def test_restart_during_a_start_is_unconfirmed_never_replayed(self):
        self.enable(one_slot())
        with self.crash_after_write(), self.assertRaises(RuntimeError):
            self.tick(at(19, 0))
        self.assertEqual(self.action("s1", A.ON, DIMMER).state, A.ATTEMPTING)
        self.assertEqual(engine.recover(), 1)
        on = self.action("s1", A.ON, DIMMER)
        self.assertEqual((on.state, on.reason), (A.UNCONFIRMED, "restarted"))
        self.ticks(at(19, 0, 30), at(19, 31), timedelta(seconds=30))
        self.assertEqual(len(self.ha.light_writes("turn_on")), 1)
        self.assertEqual(self.ha.light_writes("turn_off"), [])
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.NOT_NEEDED)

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
        with self.crash_after_write(), self.assertRaises(RuntimeError):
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

    def test_pick_revoked_mid_evening_blocks_the_off(self):
        self.broker.pick(PICK, DIMMER)
        self.enable(one_slot())
        self.tick(at(19, 0))
        self.broker.ha_picks[(self.broker._default_instance(), PICK)].discard(DIMMER)
        self.tick(at(19, 30))
        off = self.action("s1", A.OFF, DIMMER)
        self.assertEqual((off.state, off.reason), (A.BLOCKED, "not_allowed"))
        self.assertEqual(self.ha.light_writes("turn_off"), [])
        self.assertTrue(self.ha.is_on(DIMMER))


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


class TimeZoneTests(LightsCase):
    def test_tz_error_makes_no_plan(self):
        self.zone = clock.TzError("not_set")
        self.enable(one_slot())
        out = self.tick(at(18, 0))
        self.assertEqual(out["tz"], "not_set")
        self.assertFalse(NightPlan.objects.exists())

    def test_tz_error_mid_evening_keeps_tonight_running(self):
        self.enable(one_slot())
        self.tick(at(19, 0))
        self.zone = clock.TzError("unknown")
        self.tick(at(19, 30))
        self.assertEqual(self.action("s1", A.OFF, DIMMER).state, A.DONE)

    def test_plan_times_are_lodge_wall_clock(self):
        self.enable(one_slot())
        self.tick(at(18, 0))
        on = self.action("s1", A.ON, DIMMER)
        self.assertEqual(on.due, at(19, 0))
        self.assertEqual(on.due.astimezone(clock.UTC).hour, 2)
