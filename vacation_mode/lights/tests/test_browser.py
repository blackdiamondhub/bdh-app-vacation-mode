"""Presence lighting in a real browser: the settings page, the slot editor and the
card on the Vacation Mode page at 1920, 1440 and 390 px wide. Nothing may spill
out of its card or the page, touch targets are at least 48 px, and the editor's
live check, brightness stepper, save and hold-to-remove work.

Set ``LIVEDIN_SHOTS`` to a directory to also save full-page screenshots."""
import os
import time
import unittest
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import Client, override_settings, tag

from vacation_mode.models import LightsConfig
from vacation_mode.tests import BM_PREVIEW, BM_STATUS, BM_URL, SELENIUM_AVAILABLE, _chrome_service

from .. import plan, ui
from .base import DIMMER, ONOFF, WINTER, LightsSetup, local, one_slot

if SELENIUM_AVAILABLE:
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options
    from selenium.webdriver.common.action_chains import ActionChains
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support import expected_conditions as EC
    from selenium.webdriver.support.ui import WebDriverWait

WIDTHS = ((1920, 1080), (1440, 900), (390, 844))
SHOTS = os.environ.get("LIVEDIN_SHOTS")

# Everything a finger presses. Inline text links in sentences are exempt.
TARGETS = ("button", "a.hst-btn", "a.li-slot", ".li-seg label", "input.hst-in", "select.hst-in",
           ".li-light > label", ".li-foot a.lk")

LAYOUT_JS = """
var out = {page: null, spill: [], small: []};
var de = document.documentElement;
if (de.scrollWidth > de.clientWidth + 1) out.page = [de.scrollWidth, de.clientWidth];
function shown(el) { var r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0 &&
    getComputedStyle(el).visibility !== 'hidden'; }
document.querySelectorAll('.hst-card, .li-card').forEach(function (card) {
    if (!shown(card)) return;
    var c = card.getBoundingClientRect();
    card.querySelectorAll('*').forEach(function (el) {
        if (!shown(el) || el.closest('svg')) return;
        var r = el.getBoundingClientRect();
        if (r.right > c.right + 1 || r.left < c.left - 1)
            out.spill.push((el.className && el.className.baseVal === undefined ? el.className : el.tagName)
                           + ' ' + (el.textContent || '').trim().slice(0, 40) + ' ' + Math.round(r.right) + '>' + Math.round(c.right));
    });
});
document.querySelectorAll(arguments[0]).forEach(function (el) {
    if (!shown(el) || el.closest('[hidden]') || el.closest('#li-park')) return;
    if (!el.closest('.li-scope, .li-card')) return;
    var r = el.getBoundingClientRect();
    var min = el.matches('button, .li-seg label, .li-tog') ? 48 : 0;
    if (r.height < 47.5 || r.width < min - 0.5)
        out.small.push(el.tagName + '.' + el.className + ' "' + (el.textContent || el.getAttribute('aria-label') || '').trim().slice(0, 30)
                       + '" ' + Math.round(r.width) + 'x' + Math.round(r.height));
});
return out;
"""


@tag("selenium")
@override_settings(BDL_MODES_URL=BM_URL, BDL_MODES_API_KEY="secret", BDL_MODES_PREHEAT=True)
class PresenceLightingBrowserTests(LightsSetup, StaticLiveServerTestCase):
    @classmethod
    def setUpClass(cls):
        if not SELENIUM_AVAILABLE:
            raise unittest.SkipTest("Selenium not available")
        super().setUpClass()
        opts = Options()
        for a in ("--headless", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
                  "--hide-scrollbars", "--force-device-scale-factor=1"):
            opts.add_argument(a)
        try:
            cls.driver = (webdriver.Chrome(service=_chrome_service, options=opts) if _chrome_service
                          else webdriver.Chrome(options=opts))
        except Exception as e:  # pragma: no cover - CI has Chrome
            super().tearDownClass()
            raise unittest.SkipTest(f"Chrome WebDriver not available: {e}")

    @classmethod
    def tearDownClass(cls):
        cls.driver.quit()
        super().tearDownClass()

    def setUp(self):
        super().setUp()
        ui.reset_names()
        self.addCleanup(ui.reset_names)
        self.now = local(WINTER, 15)
        self._patch("vacation_mode.lights.clock.now", lambda: self.now)
        self._patch("vacation_mode.views.bdl_client.call",
                    lambda cmd, **kw: (BM_STATUS if cmd == "status" else BM_PREVIEW, None, 200))
        self.ha.light(ONOFF)
        self.allow(*self.picks, ONOFF)
        d = self.driver
        d.get("about:blank")
        d.delete_all_cookies()
        client = Client()
        client.force_login(User.objects.create_user("admin", password="pw", is_staff=True))
        d.get(self.live_server_url + "/static/vacation_mode/livedin.css")
        d.add_cookie({"name": "sessionid", "value": client.cookies["sessionid"].value, "path": "/"})

    # --- helpers -------------------------------------------------------------------
    def size(self, w, h):
        self.driver.set_window_size(w, h)
        # The window includes browser chrome only when not headless; check the viewport.
        vw = self.driver.execute_script("return window.innerWidth")
        if vw != w:
            self.driver.set_window_size(w + (w - vw), h)

    def open(self, path, wait_css):
        self.driver.get(self.live_server_url + path)
        return WebDriverWait(self.driver, 20).until(EC.presence_of_element_located((By.CSS_SELECTOR, wait_css)))

    def click(self, el):
        """Click like a finger after scrolling: the save bar floats over the page's foot."""
        self.driver.execute_script("arguments[0].scrollIntoView({block: 'center'})", el)
        el.click()

    def save(self):
        """Save the way a person would: the hub's floating bar in its Settings shell,
        else the page's own bar."""
        if self.driver.find_elements(By.ID, "hst-dirty"):
            btn = self.driver.find_element(By.CSS_SELECTOR, "#hst-dirty.on [data-act=save]")
            WebDriverWait(self.driver, 5).until(lambda d: btn.is_displayed() and btn.is_enabled())
            btn.click()
            return
        save = self.driver.find_element(By.CSS_SELECTOR, "#li-form [data-save]")
        WebDriverWait(self.driver, 5).until(lambda d: save.is_enabled())
        self.click(save)

    def layout_ok(self, where):
        r = self.driver.execute_script(LAYOUT_JS, ", ".join(TARGETS))
        self.assertIsNone(r["page"], f"{where}: page scrolls sideways {r['page']}")
        self.assertEqual(r["spill"], [], f"{where}: content spills out of its card")
        self.assertEqual(r["small"], [], f"{where}: touch targets under 48 px")

    def shot(self, name, w, h):
        if not SHOTS:
            return
        os.makedirs(SHOTS, exist_ok=True)
        d = self.driver
        time.sleep(0.3)
        full = d.execute_script("return Math.max(document.documentElement.scrollHeight, document.body.scrollHeight)")
        d.save_screenshot(os.path.join(SHOTS, f"{name}_{w}x{h}.png"))
        if full > h + 4:
            d.execute_cdp_cmd("Emulation.setDeviceMetricsOverride",
                              {"width": w, "height": full, "deviceScaleFactor": 1, "mobile": w < 600})
            time.sleep(0.3)
            d.save_screenshot(os.path.join(SHOTS, f"{name}_{w}x{h}_full.png"))
            d.execute_cdp_cmd("Emulation.clearDeviceMetricsOverride", {})

    def evening(self):
        """The suggested plan with real lights, the lodge away, 7:01 PM with lights on."""
        slots = plan.default_slots()
        lights = [DIMMER, ONOFF] + [e for e in self.picks if e not in (DIMMER, ONOFF)]
        for i, s in enumerate(slots):
            s["lights"] = [{"entity_id": lights[i % len(lights)], "pct": None if lights[i % len(lights)] == ONOFF
                            else 40}]
        self.enable(slots)
        t = local(WINTER, 12, 5)
        while t <= local(WINTER, 19, 1):
            self.tick(t)
            t += timedelta(minutes=2)
        self.now = local(WINTER, 19, 2)

    # --- the settings page -----------------------------------------------------------
    def test_settings_page_fits_at_every_width(self):
        self.evening()
        for w, h in WIDTHS:
            with self.subTest(width=w):
                self.size(w, h)
                self.open("/vacation_mode/lights/", "#li-settings")
                self.layout_ok(f"settings {w}")
                chart = self.driver.find_elements(By.CSS_SELECTOR, ".li-gantt-card")
                self.assertTrue(chart)
                self.assertEqual(chart[0].is_displayed(), w > 600)
                rows = self.driver.find_elements(By.CSS_SELECTOR, "a.li-slot")
                self.assertEqual(len(rows), len(plan.default_slots()))
                self.assertIn("Presence lighting", self.driver.find_element(By.TAG_NAME, "h2").text)
                self.shot("settings", w, h)

    def test_settings_page_with_no_lights_allowed(self):
        self.allow()
        self.enable(plan.default_slots())
        for w, h in WIDTHS:
            with self.subTest(width=w):
                self.size(w, h)
                self.open("/vacation_mode/lights/", "#li-settings")
                self.layout_ok(f"settings empty {w}")
                link = self.driver.find_element(By.CSS_SELECTOR, "#li-h-lights ~ .hst-row a.hst-btn")
                self.assertEqual(link.get_attribute("target"), "_top")
                self.shot("settings_empty", w, h)

    # --- the slot editor -------------------------------------------------------------
    def test_editor_fits_at_every_width(self):
        self.evening()
        sid = plan.default_slots()[1]["id"]
        for w, h in WIDTHS:
            with self.subTest(width=w):
                self.size(w, h)
                self.open(f"/vacation_mode/lights/slots/{sid}/", "#li-form")
                self.layout_ok(f"editor {w}")
                # In the hub's Settings shell its floating bar replaces the page's own.
                hub_bar = self.driver.find_elements(By.ID, "hst-dirty")
                bar = self.driver.find_element(By.CSS_SELECTOR, ".li-savebar")
                self.assertEqual(bar.is_displayed(), not hub_bar)
                self.shot("slot_edit", w, h)

    def test_add_a_custom_slot(self):
        self.enable(one_slot(DIMMER, name="Dinner", sid="din"))
        self.size(1440, 900)
        self.open("/vacation_mode/lights/", "#li-settings")
        self.driver.find_element(By.PARTIAL_LINK_TEXT, "Add slot").click()
        form = WebDriverWait(self.driver, 10).until(EC.presence_of_element_located((By.ID, "li-form")))
        form.find_element(By.NAME, "name").send_keys("Dessert")
        # Starts after Dinner ends.
        self.click(form.find_element(By.XPATH, ".//input[@name='mode'][@value='after']/.."))
        self.assertTrue(form.find_element(By.NAME, "gap_min").is_displayed())
        self.assertFalse(form.find_element(By.NAME, "win_from").is_displayed())
        row = form.find_element(By.CSS_SELECTOR, f'.li-light[data-light="{ONOFF}"]')
        self.click(row.find_element(By.TAG_NAME, "label"))
        self.shot("slot_new", 1440, 900)
        time.sleep(0.6)  # let the live check settle
        self.save()
        WebDriverWait(self.driver, 10).until(EC.presence_of_element_located((By.ID, "li-settings")))
        slots = LightsConfig.get().slots
        self.assertEqual([s["name"] for s in slots], ["Dinner", "Dessert"])
        self.assertEqual((slots[1]["after"], slots[1]["edge"]), ("din", "end"))
        self.assertEqual(slots[1]["lights"], [{"entity_id": ONOFF, "pct": None}])
        self.assertIn("Dessert", self.driver.find_element(By.CSS_SELECTOR, '[data-slot="dessert"]').text)

    def test_live_check_names_the_overlap_and_blocks_save(self):
        self.enable(one_slot(DIMMER, name="Living room", window=("19:00", "19:00"), dur=(60, 60), sid="lr"))
        self.size(390, 844)
        form = self.open("/vacation_mode/lights/slots/new/", "#li-form")
        form.find_element(By.NAME, "name").send_keys("Dinner")
        self.driver.execute_script(
            "var f=document.getElementById('li-form');f.win_from.value='19:15';f.win_to.value='19:15';"
            "f.win_from.dispatchEvent(new Event('input',{bubbles:true}));")
        row = form.find_element(By.CSS_SELECTOR, f'.li-light[data-light="{DIMMER}"]')
        self.click(row.find_element(By.TAG_NAME, "label"))
        err = row.find_element(By.CSS_SELECTOR, "[data-err-light]")
        WebDriverWait(self.driver, 10).until(lambda d: err.is_displayed() and "Also in Living room" in err.text)
        bar = self.driver.find_element(By.CSS_SELECTOR, ".li-savebar")
        if not self.driver.find_elements(By.ID, "hst-dirty"):
            # The app's own Settings shell (the one the hub shows): the bar counts the problems.
            self.assertIn("Fix 1 problem to save", bar.text)
        self.layout_ok("editor with an error 390")
        self.shot("slot_error", 390, 844)
        self.save()
        time.sleep(0.5)
        self.assertEqual(len(LightsConfig.get().slots), 1)
        # Brightness goes in tens.
        out = row.find_element(By.TAG_NAME, "output")
        before = int(out.text.rstrip("%"))
        self.click(row.find_element(By.CSS_SELECTOR, '[data-step="10"]'))
        self.assertEqual(out.text, f"{before + 10}%")

    def test_hold_to_remove(self):
        self.enable(one_slot(DIMMER, name="Dinner", sid="din") + [
            {"id": "dessert", "name": "Dessert", "after": "din", "edge": "end", "gap": [0, 5], "dur": [10, 20],
             "lights": []}])
        self.size(1440, 900)
        self.open("/vacation_mode/lights/slots/din/", "#li-form")
        self.assertFalse(self.driver.find_element(By.ID, "li-remove").is_enabled())
        self.open("/vacation_mode/lights/slots/dessert/", "#li-form")
        btn = self.driver.find_element(By.ID, "li-remove")
        self.driver.execute_script("arguments[0].scrollIntoView({block:'center'})", btn)
        ActionChains(self.driver).click_and_hold(btn).pause(2.5).release().perform()
        WebDriverWait(self.driver, 10).until(EC.presence_of_element_located((By.ID, "li-settings")))
        self.assertEqual([s["id"] for s in LightsConfig.get().slots], ["din"])

    # --- the card on the Vacation Mode page --------------------------------------------
    def test_card_fits_and_switches_at_every_width(self):
        self.evening()
        cfg = LightsConfig.get()
        cfg.enabled = False
        cfg.save()
        for w, h in WIDTHS:
            with self.subTest(width=w):
                self.size(w, h)
                card = self.open("/vacation_mode/", "#li-slot #livedin")
                self.assertTrue(card.is_displayed())
                self.layout_ok(f"card off {w}")
                self.shot("card_off", w, h)
                tog = card.find_element(By.CSS_SELECTOR, "[data-li-toggle]")
                self.assertEqual(tog.get_attribute("aria-checked"), "false")
                tog.click()
                WebDriverWait(self.driver, 10).until(
                    lambda d: d.find_element(By.CSS_SELECTOR, "#livedin [data-li-toggle]")
                    .get_attribute("aria-checked") == "true")
                self.assertTrue(LightsConfig.get().enabled)
                self.assertIn("On now", card.text)
                self.layout_ok(f"card on {w}")
                self.shot("card_on", w, h)
                card.find_element(By.CSS_SELECTOR, "[data-li-toggle]").click()
                WebDriverWait(self.driver, 10).until(lambda d: not LightsConfig.get().enabled)
