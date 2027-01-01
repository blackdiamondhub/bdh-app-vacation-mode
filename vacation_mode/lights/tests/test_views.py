"""Presence lighting pages over HTTP: admin only, the switch's refusals, slot
saves that keep the edit on a problem, the live check, removal and the card on
the Vacation Mode page."""
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.test import Client

from vacation_mode.models import LightsConfig

from vacation_mode.models import PlanAction as A

from .. import ui
from .base import DIMMER, ONOFF, RGB, WINTER, LightsCase, local, one_slot

BASE = "/vacation_mode/lights/"


class ViewCase(LightsCase):
    def setUp(self):
        super().setUp()
        ui.reset_names()
        self.addCleanup(ui.reset_names)
        self.client = Client()
        self.client.force_login(User.objects.create_user("admin", password="pw", is_staff=True))


class AccessTests(ViewCase):
    def test_non_admins_get_403_everywhere(self):
        c = Client()
        c.force_login(User.objects.create_user("guest", password="pw"))
        self.enable(one_slot())
        for method, url in (("get", BASE), ("get", BASE + "card/"), ("post", BASE + "toggle/"),
                            ("get", BASE + "slots/new/"), ("get", BASE + "slots/s1/"),
                            ("post", BASE + "slots/check/"), ("post", BASE + "slots/s1/remove/")):
            for client in (c, Client()):
                r = getattr(client, method)(url)
                self.assertEqual(r.status_code, 403, (method, url))
        self.assertEqual(LightsConfig.get().slots, one_slot())


class ToggleTests(ViewCase):
    def test_turn_on_and_off(self):
        r = self.client.post(BASE + "toggle/", {"enabled": "1"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(LightsConfig.get().enabled)
        self.assertContains(r, "Presence lighting")
        r = self.client.post(BASE + "toggle/", {"enabled": "0"})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(LightsConfig.get().enabled)

    def test_refused_with_builtin_steps(self):
        self.modes_url = ""
        r = self.client.post(BASE + "toggle/", {"enabled": "1"})
        self.assertEqual(r.status_code, 409)
        self.assertIn("AppDaemon", r.json()["error"])
        self.assertFalse(LightsConfig.get().enabled)

    def test_refused_with_no_lights_but_turning_off_always_works(self):
        self.enable(one_slot())
        self.allow()
        r = self.client.post(BASE + "toggle/", {"enabled": "0"})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(LightsConfig.get().enabled)
        r = self.client.post(BASE + "toggle/", {"enabled": "1"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"], "Can’t turn on: No lights are set up yet.")

    def test_refused_when_the_lights_cant_be_read_but_turning_off_works(self):
        self.grants_unreadable()
        r = self.client.post(BASE + "toggle/", {"enabled": "1"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"],
                         "Can’t turn on: Can’t read the lights this app may use - try again.")
        self.assertFalse(LightsConfig.get().enabled)
        self.enable(one_slot())
        r = self.client.post(BASE + "toggle/", {"enabled": "0"})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(LightsConfig.get().enabled)

    def test_get_not_allowed(self):
        self.assertEqual(self.client.get(BASE + "toggle/").status_code, 405)

    def switch(self, want, hh, mm, ss=0):
        with mock.patch("vacation_mode.lights.clock.now", lambda: local(WINTER, hh, mm, ss)):
            r = self.client.post(BASE + "toggle/", {"enabled": want})
        self.assertEqual(r.status_code, 200)

    def test_off_just_before_a_start_then_on_just_after_never_runs_it(self):
        self.enable(one_slot(window=("20:00", "20:00")))
        self.tick(local(WINTER, 19, 0))
        self.switch("0", 19, 59, 50)
        self.switch("1", 20, 0, 10)
        for ss in (10, 40, 70, 100):
            self.tick(local(WINTER, 20, 0, 0) + timedelta(seconds=ss))
        self.assertEqual(self.ha.light_writes(), [])
        self.assertEqual(self.action("s1", A.ON, DIMMER).state, A.CANCELLED)

    def test_off_then_on_before_a_start_runs_it(self):
        self.enable(one_slot(window=("20:00", "20:00")))
        self.tick(local(WINTER, 19, 0))
        self.switch("0", 19, 50)
        self.switch("1", 19, 55)
        self.tick(local(WINTER, 20, 0))
        self.assertEqual(self.ha.light_writes("turn_on"), [("turn_on", DIMMER, {"brightness_pct": 50})])


    def test_home_seen_while_off_isnt_undone_by_turning_it_back_on(self):
        self.enable(one_slot(window=("19:00", "19:00")) + one_slot(RGB, window=("20:00", "20:00"), sid="s2", name="B"))
        self.tick(local(WINTER, 19, 0))
        self.switch("0", 19, 10)
        self.ha.occupancy("home")
        self.tick(local(WINTER, 19, 15))
        self.ha.occupancy("away")
        self.tick(local(WINTER, 19, 20))
        self.switch("1", 19, 25)
        for mm in range(26, 62, 2):
            self.tick(local(WINTER, 19, 0) + timedelta(minutes=mm))
        self.assertEqual(self.ha.light_writes("turn_on", RGB), [])
        self.assertEqual(self.action("s2", A.ON, RGB).reason, "home")

    def test_lodge_open_when_turned_back_on_brings_nothing_back(self):
        self.enable(one_slot(window=("19:00", "19:00")) + one_slot(RGB, window=("20:00", "20:00"), sid="s2", name="B"))
        self.tick(local(WINTER, 19, 0))
        self.switch("0", 19, 10)
        self.ha.occupancy("home")  # the worker hasn't seen it yet
        self.switch("1", 19, 12)
        self.ha.occupancy("away")
        for mm in range(13, 62, 2):
            self.tick(local(WINTER, 19, 0) + timedelta(minutes=mm))
        self.assertEqual(self.ha.light_writes("turn_on", RGB), [])

class CsrfTests(ViewCase):
    """The switch through CSRF checks, with the token the way the page gives it to
    the script (data-csrf on the card). The plain test client skips CSRF, which
    is how a 403 on the real page went unnoticed."""

    def setUp(self):
        super().setUp()
        self.client = Client(enforce_csrf_checks=True)
        self.client.force_login(User.objects.get(username="admin"))

    def token(self):
        import re
        page = self.client.get("/vacation_mode/").content.decode()
        m = re.search(r'id="livedin"[^>]*data-csrf="([^"]+)"', page)
        self.assertIsNotNone(m, "the card carries no CSRF token")
        return m.group(1)

    def test_switch_on_and_off_with_the_page_token(self):
        self.enable(one_slot())
        LightsConfig.objects.update(enabled=False)
        tok = self.token()
        self.assertEqual(self.client.post(BASE + "toggle/", {"enabled": "1"}).status_code, 403)
        r = self.client.post(BASE + "toggle/", {"enabled": "1"}, HTTP_X_CSRFTOKEN=tok)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(LightsConfig.get().enabled)
        r = self.client.post(BASE + "toggle/", {"enabled": "0"}, HTTP_X_CSRFTOKEN=tok)
        self.assertEqual(r.status_code, 200)
        self.assertFalse(LightsConfig.get().enabled)

    def test_off_works_with_the_page_token_when_grants_are_unreadable(self):
        self.enable(one_slot())
        tok = self.token()
        self.grants_unreadable()
        r = self.client.post(BASE + "toggle/", {"enabled": "0"}, HTTP_X_CSRFTOKEN=tok)
        self.assertEqual(r.status_code, 200)
        self.assertFalse(LightsConfig.get().enabled)


def form(**kw):
    d = {"name": "Dessert", "mode": "time", "win_from": "20:00", "win_to": "20:10",
         "dur_min": "20", "dur_max": "30", "light": [DIMMER], f"pct:{DIMMER}": "40"}
    d.update(kw)
    return d


class SlotTests(ViewCase):
    def test_settings_page(self):
        self.enable()
        r = self.client.get(BASE)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Presence lighting")
        self.assertContains(r, "Add slot")
        self.assertNotContains(r, "Evening lights")
        self.assertNotContains(r, "Lived-in")

    def test_saved_and_removed_toasts(self):
        self.enable(one_slot())
        self.assertContains(self.client.get(BASE + "?saved=1"), "Changes start with")
        self.assertContains(self.client.get(BASE + "?saved=1&removed=Dessert"), "Removed Dessert.")

    def test_add_custom_slot(self):
        self.enable(one_slot())
        r = self.client.post(BASE + "slots/new/", form())
        self.assertRedirects(r, BASE + "?saved=1", fetch_redirect_response=False)
        slots = LightsConfig.get().slots
        self.assertEqual([s["id"] for s in slots], ["s1", "dessert"])
        self.assertEqual(slots[1], {"id": "dessert", "name": "Dessert", "window": ["20:00", "20:10"],
                                    "dur": [20, 30], "lights": [{"entity_id": DIMMER, "pct": 40}]})

    def test_add_after_another_slot(self):
        self.enable(one_slot(name="Dinner", sid="din"))
        self.ha.light(ONOFF)
        self.allow(DIMMER, ONOFF)
        r = self.client.post(BASE + "slots/new/", form(
            mode="after", after="din", edge="end", gap_min="0", gap_max="5", light=[ONOFF],
            **{f"pct:{ONOFF}": "onoff"}))
        self.assertEqual(r.status_code, 302)
        s = LightsConfig.get().slots[1]
        self.assertEqual((s["after"], s["edge"], s["gap"]), ("din", "end", [0, 5]))
        self.assertNotIn("window", s)

    def test_names_that_clash_with_urls_get_other_ids(self):
        self.enable([])
        for name in ("New", "Check"):
            self.assertEqual(self.client.post(BASE + "slots/new/",
                                              form(name=name, light=[], win_from="20:00",
                                                   win_to="20:00")).status_code, 302)
        ids = [s["id"] for s in LightsConfig.get().slots]
        self.assertNotIn("new", ids)
        self.assertNotIn("check", ids)
        self.assertEqual(self.client.get(BASE + f"slots/{ids[0]}/").status_code, 200)

    def test_overlap_is_shown_and_the_edit_kept(self):
        slots = one_slot(DIMMER, name="Living room", window=("19:00", "19:00"), dur=(60, 60), sid="lr")
        self.enable(slots)
        r = self.client.post(BASE + "slots/new/", form(name="Dinner", win_from="19:15", win_to="19:15"))
        self.assertEqual(r.status_code, 400)
        self.assertContains(r, "Also in Living room", status_code=400)
        self.assertContains(r, 'value="Dinner"', status_code=400)
        self.assertContains(r, "data-dirty", status_code=400)
        self.assertEqual(LightsConfig.get().slots, slots)

    def test_edit_existing(self):
        self.enable(one_slot(name="Dinner", sid="din"))
        r = self.client.get(BASE + "slots/din/")
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'value="Dinner"')
        r = self.client.post(BASE + "slots/din/", form(name="Late dinner"))
        self.assertEqual(r.status_code, 302)
        self.assertEqual(LightsConfig.get().slots[0]["name"], "Late dinner")
        self.assertEqual(LightsConfig.get().slots[0]["id"], "din")

    def test_renaming_to_a_used_name_is_shown_on_the_name(self):
        self.enable(one_slot(name="Dinner", sid="din") + [
            {"id": "dessert", "name": "Dessert", "window": ["21:00", "21:00"], "dur": [10, 10], "lights": []}])
        r = self.client.post(BASE + "slots/din/", form(name="Dessert", win_from="19:00", win_to="19:00"))
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.context["ed"]["field_errors"], {"name": ["Another slot is called Dessert."]})
        d = self.client.post(BASE + "slots/check/", form(sid="din", name="dessert ")).json()
        self.assertEqual([(p["field"], p["mine"]) for p in d["problems"]], [("name", True)])

    def test_unknown_slot_404(self):
        self.enable(one_slot())
        self.assertEqual(self.client.get(BASE + "slots/nope/").status_code, 404)

    def test_a_light_that_isnt_allowed_cant_be_added(self):
        self.ha.light(ONOFF)
        self.enable(one_slot(DIMMER, sid="din"))
        self.allow(ONOFF)  # the kitchen light was taken away on the hub
        r = self.client.post(BASE + "slots/new/", form(light=[DIMMER, ONOFF], **{f"pct:{ONOFF}": "onoff"}))
        self.assertEqual(r.status_code, 302)
        self.assertEqual(LightsConfig.get().slots[1]["lights"], [{"entity_id": ONOFF, "pct": None}])
        # A slot that already had it keeps it (shown as lost until it's allowed again).
        r = self.client.post(BASE + "slots/din/", form(name="Dinner", win_from="19:00", win_to="19:00"))
        self.assertEqual(r.status_code, 302)
        self.assertEqual(LightsConfig.get().slots[0]["lights"], [{"entity_id": DIMMER, "pct": 40}])

    def test_a_group_cant_be_added(self):
        grp = "light.downstairs"
        self.broker.pick("pick:light.*", grp)
        self.ha.light(grp, template=DIMMER)["attributes"]["entity_id"] = [DIMMER, ONOFF]
        self.enable([])
        r = self.client.post(BASE + "slots/new/", form(light=[grp, DIMMER], **{f"pct:{grp}": "40"}))
        self.assertEqual(r.status_code, 302)
        self.assertEqual(LightsConfig.get().slots[0]["lights"], [{"entity_id": DIMMER, "pct": 40}])

    def test_a_registry_group_without_members_cant_be_added(self):
        """A group light shows no members while they're unavailable: the registry
        still says it's a group."""
        grp = "light.downstairs"
        self.broker.pick("pick:light.*", grp)
        self.ha.light(grp, template=DIMMER)  # no entity_id attribute
        self.broker.registry["entities"].append({"entity_id": grp, "platform": "group", "area_id": None,
                                                 "device_id": None})
        self.enable([{"id": "din", "name": "Dinner", "window": ["19:00", "19:00"], "dur": [30, 30],
                      "lights": [{"entity_id": DIMMER, "pct": 40}, {"entity_id": grp, "pct": 40}]}])
        self.assertNotIn(grp, [li["entity_id"] for li in ui.light_options()["lights"]])
        r = self.client.post(BASE + "slots/new/", form(light=[grp, DIMMER], **{f"pct:{grp}": "40"}))
        self.assertEqual(r.status_code, 302)
        self.assertEqual(LightsConfig.get().slots[1]["lights"], [{"entity_id": DIMMER, "pct": 40}])
        # Even a slot that already has it can't keep it.
        r = self.client.post(BASE + "slots/din/", form(name="Dinner", win_from="19:00", win_to="19:00",
                                                       light=[DIMMER, grp], **{f"pct:{grp}": "40"}))
        self.assertEqual(r.status_code, 302)
        self.assertEqual(LightsConfig.get().slots[0]["lights"], [{"entity_id": DIMMER, "pct": 40}])

    def test_a_light_home_assistant_doesnt_know_cant_be_added(self):
        gone = "light.removed_lamp"
        self.broker.pick("pick:light.*", gone)  # allowed on the hub, but not in HA any more
        self.enable([])
        r = self.client.post(BASE + "slots/new/", form(light=[gone, DIMMER], **{f"pct:{gone}": "40"}))
        self.assertEqual(r.status_code, 302)
        self.assertEqual(LightsConfig.get().slots[0]["lights"], [{"entity_id": DIMMER, "pct": 40}])

    def test_nothing_new_is_added_while_the_grants_cant_be_read(self):
        self.ha.light(ONOFF)
        self.enable(one_slot(DIMMER, sid="din"))
        self.grants_unreadable()
        r = self.client.post(BASE + "slots/din/", form(name="Dinner", win_from="19:00", win_to="19:00",
                                                       light=[DIMMER, ONOFF], **{f"pct:{ONOFF}": "onoff"}))
        self.assertEqual(r.status_code, 302)
        self.assertEqual(LightsConfig.get().slots[0]["lights"], [{"entity_id": DIMMER, "pct": 40}])

    def test_nothing_new_is_added_while_home_assistant_is_down(self):
        self.enable([])
        self.ha.down = True
        r = self.client.post(BASE + "slots/new/", form())
        self.assertEqual(r.status_code, 302)
        self.assertEqual(LightsConfig.get().slots[0]["lights"], [])


class CheckTests(ViewCase):
    def test_clean_draft(self):
        self.enable(one_slot())
        r = self.client.post(BASE + "slots/check/", form())
        d = r.json()
        self.assertEqual(d["count"], 0)
        self.assertIn("Usually", d["usually"])

    def test_overlap_reported(self):
        self.enable(one_slot(DIMMER, name="Living room", window=("19:00", "19:00"), dur=(60, 60), sid="lr"))
        d = self.client.post(BASE + "slots/check/", form(name="Dinner", win_from="19:15",
                                                         win_to="19:15")).json()
        self.assertEqual(d["count"], 1)
        p = d["problems"][0]
        self.assertEqual((p["field"], p["light"], p["mine"]), ("lights", DIMMER, True))
        self.assertIn("Also in Living room", p["message"])

    def test_bad_window_reported(self):
        self.enable([])
        d = self.client.post(BASE + "slots/check/", form(win_from="21:00", win_to="20:00")).json()
        self.assertGreaterEqual(d["count"], 1)
        self.assertIn("window", [p["field"] for p in d["problems"]])


class RemoveTests(ViewCase):
    def two(self):
        return one_slot(name="Dinner", sid="din") + [
            {"id": "dessert", "name": "Dessert", "after": "din", "edge": "end", "gap": [0, 5], "dur": [10, 20],
             "lights": []}]

    def test_blocked_by_a_slot_that_starts_after_it(self):
        self.enable(self.two())
        r = self.client.post(BASE + "slots/din/remove/")
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"], "Dessert starts after Dinner. Change that first.")
        self.assertEqual(len(LightsConfig.get().slots), 2)

    def test_remove(self):
        self.enable(self.two())
        r = self.client.post(BASE + "slots/dessert/remove/")
        d = r.json()
        self.assertTrue(d["ok"])
        self.assertIn("removed=Dessert", d["next"])
        self.assertEqual([s["id"] for s in LightsConfig.get().slots], ["din"])
        self.assertEqual(self.client.post(BASE + "slots/dessert/remove/").status_code, 404)

    def test_editor_shows_why_remove_is_off(self):
        self.enable(self.two())
        r = self.client.get(BASE + "slots/din/")
        self.assertContains(r, "Dessert starts after")


class CardOnPageTests(ViewCase):
    def test_card_fragment(self):
        self.enable(one_slot())
        r = self.client.get(BASE + "card/")
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Presence lighting")
        self.assertContains(r, 'role="switch"')

    def test_modes_page_has_the_card(self):
        from vacation_mode.tests import BM_STATUS
        with mock.patch("vacation_mode.views.bdl_client.call",
                        side_effect=lambda cmd, **kw: (BM_STATUS if cmd == "status" else {}, None, 200)):
            r = self.client.get("/vacation_mode/")
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'id="livedin"')
        self.assertContains(r, "livedin.js")

    def test_card_failure_never_breaks_the_modes_page(self):
        from vacation_mode.tests import BM_STATUS
        with mock.patch("vacation_mode.views.bdl_client.call",
                        side_effect=lambda cmd, **kw: (BM_STATUS if cmd == "status" else {}, None, 200)), \
                mock.patch("vacation_mode.lights.ui.card", side_effect=RuntimeError("boom")):
            r = self.client.get("/vacation_mode/")
        self.assertEqual(r.status_code, 200)
        self.assertNotContains(r, 'id="livedin"')

