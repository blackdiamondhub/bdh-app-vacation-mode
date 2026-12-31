"""The 2.0 -> 2.1 upgrade through the real hub broker (hub CI only).

An install of 2.0.2 (unlimited ``ha.call:<service>`` grants) updates to this
version with the admin's approval, then the admin saves the Home Assistant card
on Manage with no lights picked, then picks lights on Choose. At each point the
built-in mode steps (both seasons) and the light calls are made through the
hub's own ``/_broker/rpc/ha.call_service`` with the app's token, against the
hub tests' fake Home Assistant. Skipped where the hub isn't installed (the app's
own runtime tests).
"""
import importlib.util
import json
from unittest import skipUnless

from django.test import SimpleTestCase
from django.urls import reverse

# The app's own runtime has no hub: skip there. Where the hub is installed, a
# helper that moved or was renamed must fail loudly, not skip the test.
HUB = bool(importlib.util.find_spec("broker") and importlib.util.find_spec("hub_settings"))
if HUB:
    from broker import ha_policy, services
    from broker.ratelimit import limiter
    from broker.tokens import token_for
    from broker.tests.test_ha_access import v
    from hub_settings import ha_access
    from hub_settings.test_ha_access_ui import HaScreens
    from hub_settings.test_ha_save_paths import browser_post
else:
    HaScreens = SimpleTestCase

from vacation_mode.executor import _get_entity_ids_for_action
from vacation_mode.plugin import spec
from vacation_mode.steps import SEASON_COOLING, SEASON_HEATING, build_home_steps, build_vacation_steps

# 2.0.2's Home Assistant permissions, as published.
OLD = [
    "ha.read:input_boolean.home_away_mode_enabled",
    "ha.read:sensor.hvac_load_shift_metrics_outdoor_avg_day",
    "ha.read:switch.*", "ha.read:number.*", "ha.read:climate.*",
    "ha.call:switch.turn_on", "ha.call:switch.turn_off",
    "ha.call:input_boolean.turn_on", "ha.call:input_boolean.turn_off",
    "ha.call:number.set_value", "ha.call:climate.set_temperature",
    "ha.call:climate.set_preset_mode", "ha.call:climate.set_hvac_mode",
]
NEW = [p for p in spec.permissions if p.startswith("ha.")]
LIGHTS = {"light.kitchen_main_lights": "Kitchen", "light.hot_tub_light": "Hot Tub"}
UNPICKED = "light.hall"
GROUP = "light.downstairs"


def step_calls():
    """Every (domain, service, entity_id, data) the built-in steps make, both seasons."""
    out = []
    for season in (SEASON_HEATING, SEASON_COOLING):
        for step in build_vacation_steps(season) + build_home_steps(season):
            for action in step.get("actions", []):
                domain, service = action["action"].split("/")
                data = {k: val for k, val in (action.get("data") or {}).items() if k != "entity_id"}
                for eid in _get_entity_ids_for_action(action):
                    out.append((domain, service, eid, data))
    return out


@skipUnless(HUB, "needs the hub (runs in the hub CI job)")
class UpgradeThroughTheHubTests(HaScreens):
    def setUp(self):
        super().setUp()
        for domain, _, eid, _ in step_calls():
            if eid not in self.ha.states:
                self.ha.add(eid)
        for eid, room in LIGHTS.items():
            self.ha.add(eid, supported_color_modes=["brightness"])
            self.names.things[eid] = {"id": eid, "name": room + " light", "room": room, "device_id": "",
                                      "device_class": "", "domain": "light", "found": True}
        self.ha.add(UNPICKED, supported_color_modes=["brightness"])
        # A Home Assistant light group whose members include a light that isn't picked.
        self.ha.add(GROUP, platform="group", entity_id=list(LIGHTS) + [UNPICKED])
        ha_access.forget_names()

    # --- helpers ----------------------------------------------------------------
    def call(self, domain, service, entity_id, data=None):
        limiter.reset()
        payload = {"domain": domain, "service": service, "entity_id": entity_id}
        if data:
            payload["extra_data"] = data
        return self.client.post("/_broker/rpc/ha.call_service", json.dumps(payload),
                                content_type="application/json", SERVER_PORT="8099",
                                HTTP_AUTHORIZATION=f"Bearer {token_for(self.record())}")

    def refused_steps(self):
        return [(d, s, e) for d, s, e, data in step_calls() if self.call(d, s, e, data).status_code != 200]

    def light_ok(self, service, entity_id):
        return self.call("light", service, entity_id).status_code == 200

    def save_manage(self):
        url = reverse("hub_settings_app_ha_access", args=["hello"])
        return self.client.post(url, browser_post(self.manage(), url), follow=True)

    def choose(self, picks):
        limiter.reset()
        lines = [ln for ln in self.card()["desc"]["lines"] if ln["kind"] == "chosen"]
        self.assertTrue(lines, "no light picker on Manage")
        url = lines[0]["url"]
        page = self.client.get(url).content.decode()
        self.assertIn("hst-choose-save", page)
        return self.client.post(url, {"pick": list(picks)}, follow=True)

    def picked(self):
        return set(ha_policy.picks(self.record()).get(("ha", "pick:light.*")) or ())

    def light_posts(self):
        return [p for p in self.ha.posted if p[0] == "light"] + [p for p in self.ha.legacy if p[0] == "light"]

    def upgraded_and_saved(self):
        """The same steps as test_upgrade_save_then_pick, checked the same way."""
        self.publish(v("2.0.2", *OLD))
        services.install("hello")
        self.assertEqual(self.refused_steps(), [])
        self.publish(v("2.1.0b1", *NEW), v("2.0.2", *OLD))
        services.update_to("hello", approve=True)
        self.assertEqual(self.record().version, "2.1.0b1")
        self.assertEqual(self.refused_steps(), [])
        self.assertIn("Save and limit", self.manage())
        self.save_manage()
        self.assertEqual(self.record().ha_held, [])

    # --- the path ---------------------------------------------------------------
    def test_a_picked_group_with_an_unpicked_member_is_refused(self):
        """Picking the group (or trying to) never lets a write reach a light that
        isn't picked: the group and any batch with it are refused before HA."""
        self.upgraded_and_saved()
        self.assertEqual(self.refused_steps(), [])
        self.choose(["light.kitchen_main_lights"])
        self.assertEqual(self.picked(), {"light.kitchen_main_lights"})
        # Then try to add the group: the hub may refuse the whole choice (the
        # light stays picked) or drop the group; either way it is never picked.
        r = self.choose([GROUP, "light.kitchen_main_lights"])
        said = [str(m) for m in r.context["messages"]] if r.context and "messages" in r.context else []
        self.assertNotIn(GROUP, self.picked(), said)
        self.assertEqual(self.picked(), {"light.kitchen_main_lights"}, said)
        self.ha.posted.clear()
        self.ha.legacy.clear()
        for svc in ("turn_on", "turn_off"):
            self.assertFalse(self.light_ok(svc, GROUP), svc)
            self.assertFalse(self.light_ok(svc, [GROUP, "light.kitchen_main_lights"]), svc)
            self.assertFalse(self.light_ok(svc, UNPICKED), svc)
        self.assertEqual(self.light_posts(), [])
        self.assertTrue(self.light_ok("turn_on", "light.kitchen_main_lights"))
        self.assertEqual(len(self.light_posts()), 1)
        self.assertEqual(self.refused_steps(), [])

    def test_upgrade_save_then_pick(self):
        self.assertTrue(step_calls())
        self.publish(v("2.0.2", *OLD))
        services.install("hello")
        self.assertEqual(self.refused_steps(), [])

        self.publish(v("2.1.0b1", *NEW), v("2.0.2", *OLD))
        services.update_to("hello", approve=True)
        self.assertEqual(self.record().version, "2.1.0b1")
        # Until the admin saves, the old access holds: the modes still work, no lights.
        self.assertEqual(self.refused_steps(), [])
        self.assertFalse(self.light_ok("turn_on", "light.kitchen_main_lights"))
        self.assertIn("Save and limit", self.manage())

        # Manage -> Save with no lights picked: only the exact step pairs.
        self.save_manage()
        record = self.record()
        self.assertEqual(record.ha_held, [])
        calls = sorted(p for p in record.granted_permissions if p.startswith("ha.call:"))
        self.assertEqual(calls, sorted(p for p in NEW if p.startswith("ha.call:")))
        self.assertEqual(self.refused_steps(), [])
        for svc in ("turn_on", "turn_off"):
            for eid in list(LIGHTS) + [UNPICKED, GROUP]:
                self.assertFalse(self.light_ok(svc, eid), (svc, eid))
        # A step's exact pair doesn't stretch to other entities of its domain.
        self.assertNotEqual(self.call("switch", "turn_on", "switch.loose_1").status_code, 200)

        # Choose: pick the two lights.
        self.choose(LIGHTS)
        self.assertEqual(sorted(ha_policy.picks(self.record()).get(("ha", "pick:light.*")) or ()), sorted(LIGHTS))
        for svc in ("turn_on", "turn_off"):
            for eid in LIGHTS:
                self.assertTrue(self.light_ok(svc, eid), (svc, eid))
            self.assertFalse(self.light_ok(svc, UNPICKED), svc)
            self.assertFalse(self.light_ok(svc, GROUP), svc)
            self.assertFalse(self.light_ok(svc, ["light.kitchen_main_lights", UNPICKED]), svc)
        self.assertEqual(self.refused_steps(), [])
