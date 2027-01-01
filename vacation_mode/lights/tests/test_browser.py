"""Presence lighting in a real browser: the settings page, the slot editor and the
card on the Vacation Mode page at exact viewports (1920x1080, 1440x900, 390x844, and
1920x1015, the hub's app frame). Nothing may spill out of its card or the page,
touch targets are at least 48 px, the card sits where it belongs, its tags line up
with its switch, and the editor's live check, brightness stepper, save and
hold-to-remove work. Data is the suggested plan on Sun Peaks' recorded lights, today.

Set ``LIVEDIN_SHOTS`` to a directory to also save screenshots (viewport and full page);
each file's pixel size is checked against its name."""
import os
import struct
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import Client, override_settings, tag

from vacation_mode.models import LightsConfig, NightPlan
from vacation_mode.tests import BM_PREVIEW, BM_STATUS, BM_URL, SELENIUM_AVAILABLE, _chrome_service

from .. import clock, plan, ui
from .base import DEFAULT_LIGHTS, DIMMER, LODGE, ONOFF, LightsSetup, local, one_slot

def contrast(a, b):
    def lum(c):
        c = [v / 255 for v in c]
        c = [v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in c]
        return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]
    hi, lo = sorted((lum(a), lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


if SELENIUM_AVAILABLE:
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options
    from selenium.webdriver.common.action_chains import ActionChains
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support import expected_conditions as EC
    from selenium.webdriver.support.ui import WebDriverWait

WIDTHS = ((1920, 1080), (1440, 900), (390, 844))
FRAME = (1920, 1015)  # the app's iframe on the 1920x1080 wall screen
TODAY = datetime.now(LODGE).date()
SHOTS = os.environ.get("LIVEDIN_SHOTS")

# Everything a finger presses. Inline text links in sentences are exempt.
TARGETS = ("button", "a.hst-btn", "a.li-slot", ".li-seg label", "input.hst-in", "select.hst-in",
           ".li-light > label", ".li-foot a.lk")

# Every tag on the card ends at or before the switch's right edge.
TAGS_JS = """
var card = document.getElementById('livedin'), tog = card.querySelector('.li-tog').getBoundingClientRect();
var out = [];
card.querySelectorAll('.li-row .li-tag').forEach(function (t) {
    var r = t.getBoundingClientRect();
    if (r.width && r.right > tog.right + 0.5) out.push(t.textContent + ' ' + r.right + '>' + tog.right);
    // the words sit inside the pill (a page-wide .tg rule once squeezed it to 28px)
    var range = document.createRange(); range.selectNodeContents(t);
    var tr = range.getBoundingClientRect();
    if (r.width && (tr.right > r.right + 0.5 || tr.left < r.left - 0.5 || t.scrollWidth > t.clientWidth + 1))
        out.push(t.textContent + ' spills its pill');
});
return out;
"""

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
        self.now = local(TODAY, 15)
        self._patch("vacation_mode.lights.clock.now", lambda: self.now)
        self.bm_status = dict(BM_STATUS)
        self.bm_down = False  # the AppDaemon mode service doesn't answer
        self._patch("vacation_mode.views.bdl_client.call",
                    lambda cmd, **kw: (None, "Lodge controller unreachable: timed out", 502) if self.bm_down
                    else (self.bm_status if cmd == "status" else BM_PREVIEW, None, 200))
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
    def at(self, hh, mm=0, next_day=False):
        return local(TODAY, hh, mm, next_day=next_day)

    def size(self, w, h):
        """Set the page's viewport to exactly w x h (not the window: a window has chrome)."""
        self.vp = (w, h)
        self.driver.execute_cdp_cmd("Emulation.setDeviceMetricsOverride",
                                    {"width": w, "height": h, "deviceScaleFactor": 1, "mobile": False})

    def check_viewport(self):
        got = tuple(self.driver.execute_script("return [window.innerWidth, window.innerHeight]"))
        self.assertEqual(got, self.vp, "viewport")

    def open(self, path, wait_css):
        self.driver.get(self.live_server_url + path)
        el = WebDriverWait(self.driver, 20).until(EC.presence_of_element_located((By.CSS_SELECTOR, wait_css)))
        self.check_viewport()
        return el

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

    def tags_ok(self, where):
        self.assertEqual(self.driver.execute_script(TAGS_JS), [], f"{where}: a tag ends past the switch")

    def _png(self, path, w, h):
        self.driver.save_screenshot(path)
        with open(path, "rb") as f:
            head = f.read(24)
        self.assertEqual(struct.unpack(">II", head[16:24]), (w, h), path)

    def shot(self, name, w, h):
        if not SHOTS:
            return
        os.makedirs(SHOTS, exist_ok=True)
        d = self.driver
        self.assertEqual(self.vp, (w, h))
        time.sleep(0.3)
        full = d.execute_script("return Math.max(document.documentElement.scrollHeight, document.body.scrollHeight)")
        self._png(os.path.join(SHOTS, f"{name}_{w}x{h}.png"), w, h)
        if full > h + 4:
            d.execute_cdp_cmd("Emulation.setDeviceMetricsOverride",
                              {"width": w, "height": full, "deviceScaleFactor": 1, "mobile": False})
            time.sleep(0.3)
            self._png(os.path.join(SHOTS, f"{name}_{w}x{h}_full.png"), w, full)
            self.size(w, h)

    def run_until(self, hh, mm=0, next_day=False, step=timedelta(minutes=2), start=None):
        t = start or self.at(12, 5)
        end = self.at(hh, mm, next_day=next_day)
        while t <= end:
            self.tick(t)
            t += step
        self.now = end + timedelta(minutes=1)
        return end

    def evening(self, hh=19, mm=1):
        """The suggested plan as shipped (real lights and brightness), the lodge
        away, today, run to ``hh:mm`` (7:01 PM: Dinner's dimmed lights are on)."""
        self.enable(plan.default_slots())
        self.run_until(hh, mm)

    def fresh_evening(self, hh=19, mm=1):
        """Start tonight over (no plan, every light off, switch on), so each screen
        size sees the same state rather than what the last size left."""
        NightPlan.objects.all().delete()
        for eid in DEFAULT_LIGHTS:
            self.ha.light(eid)
        self.evening(hh, mm)

    def switch_to(self, want):
        tog = self.driver.find_element(By.CSS_SELECTOR, "#livedin [data-li-toggle]")
        self.click(tog)
        WebDriverWait(self.driver, 10).until(
            lambda d: d.find_element(By.CSS_SELECTOR, "#livedin [data-li-toggle]")
            .get_attribute("aria-checked") == ("true" if want else "false"))
        self.assertEqual(LightsConfig.get().enabled, want)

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
                # No bar until something changes; the back link is the way out.
                self.assertFalse(bar.is_displayed())
                self.assertEqual(self.driver.find_element(By.CSS_SELECTOR, "#li-remove .lbl").text,
                                 "Remove Dinner")
                if w <= 600:
                    self.after_row_ok()
                self.shot("slot_edit", w, h)
                stepper = self.driver.find_element(By.CSS_SELECTOR, ".li-light:not(.off) .li-step")
                self.click(stepper.find_element(By.CSS_SELECTOR, '[data-step="10"]'))
                WebDriverWait(self.driver, 5).until(lambda d: bar.is_displayed() != bool(hub_bar))
                if w <= 600:
                    # An on/off light says so under its name, not on a line of its own.
                    row = self.driver.find_element(By.CSS_SELECTOR, f'.li-light[data-light="{ONOFF}"]')
                    self.click(row.find_element(By.TAG_NAME, "label"))
                    small = row.find_element(By.CSS_SELECTOR, ".li-onoff2")
                    self.assertTrue(small.is_displayed())
                    self.assertFalse(row.find_element(By.CSS_SELECTOR, ".li-onoff").is_displayed())
                    name = row.find_element(By.CSS_SELECTOR, ".t")
                    self.assertAlmostEqual(small.rect["x"], name.rect["x"], delta=1)
                    self.layout_ok(f"editor {w} with an on/off light")
                    self.shot("slot_edit_onoff", w, h)

    def after_row_ok(self):
        """Phone: After [slot] / [ends] / [0] to [5] min later, the last kept on one line."""
        js = """var r = document.querySelector('[data-mode=after] .ctl'), o = {};
            ['select[name=after]', 'select[name=edge]', 'input[name=gap_min]', 'input[name=gap_max]'].forEach(function (q) {
                var b = r.querySelector(q).getBoundingClientRect(); o[q.split('=')[1].replace(']', '')] = [b.top, b.bottom]; });
            var u = r.querySelectorAll('.li-nw .hst-unit'); o.unit = [u[1].getBoundingClientRect().top]; return o;"""
        o = self.driver.execute_script(js)
        self.assertLess(o["after"][0], o["edge"][0])
        self.assertGreaterEqual(o["gap_min"][0], o["edge"][1] - 1)
        self.assertAlmostEqual(o["gap_min"][0], o["gap_max"][0], delta=2)
        self.assertLess(o["unit"][0], o["gap_min"][1])

    def test_add_a_custom_slot(self):
        self.enable(one_slot(DIMMER, name="Dinner", sid="din"))
        self.size(1440, 900)
        self.open("/vacation_mode/lights/", "#li-settings")
        self.driver.find_element(By.PARTIAL_LINK_TEXT, "Add slot").click()
        form = WebDriverWait(self.driver, 10).until(EC.presence_of_element_located((By.ID, "li-form")))
        # A new slot starts with nothing ticked.
        self.assertEqual(form.find_elements(By.CSS_SELECTOR, "input[name=light]:checked"), [])
        self.shot("slot_new", 1440, 900)
        form.find_element(By.NAME, "name").send_keys("Dessert")
        # Starts after Dinner ends.
        self.click(form.find_element(By.XPATH, ".//input[@name='mode'][@value='after']/.."))
        self.assertTrue(form.find_element(By.NAME, "gap_min").is_displayed())
        self.assertFalse(form.find_element(By.NAME, "win_from").is_displayed())
        row = form.find_element(By.CSS_SELECTOR, f'.li-light[data-light="{ONOFF}"]')
        self.click(row.find_element(By.TAG_NAME, "label"))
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
        save = bar.find_element(By.CSS_SELECTOR, "[data-save]")
        own_bar = not self.driver.find_elements(By.ID, "hst-dirty")
        if own_bar:
            # The app's own Settings shell (the one the hub shows): the bar counts the
            # problems and Save looks disabled until they're fixed.
            self.assertIn("Fix 1 problem to save", bar.text)
            self.assertEqual(save.get_attribute("aria-disabled"), "true")
        self.layout_ok("editor with an error 390")
        self.shot("slot_error", 390, 844)
        if own_bar:
            form.submit()  # Enter in a field: still refused
        else:
            self.save()
        time.sleep(0.5)
        self.assertEqual(len(LightsConfig.get().slots), 1)
        if own_bar:
            self.click(form.find_element(By.NAME, "win_from"))
            self.driver.execute_script(
                "var f=document.getElementById('li-form');f.win_from.value='21:00';f.win_to.value='21:00';"
                "f.win_from.dispatchEvent(new Event('input',{bubbles:true}));")
            WebDriverWait(self.driver, 10).until(lambda d: save.get_attribute("aria-disabled") is None)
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
        for w, h in WIDTHS + (FRAME,):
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
                self.assertRegex(card.text, r"Dining Room Chandelier\s*60%")
                self.layout_ok(f"card on {w}")
                self.tags_ok(f"card on {w}")
                self.placed_ok(w)
                self.shot("card_on", w, h)
                card.find_element(By.CSS_SELECTOR, "[data-li-toggle]").click()
                WebDriverWait(self.driver, 10).until(lambda d: not LightsConfig.get().enabled)

    @override_settings(CSRF_COOKIE_NAME="bdhapp_csrf", CSRF_COOKIE_HTTPONLY=True)
    def test_switch_works_with_the_app_runtime_csrf_cookie(self):
        """The app runtime names its CSRF cookie differently and hides it from
        scripts, so the switch must post the page's token. Both directions."""
        self.evening()
        cfg = LightsConfig.get()
        cfg.enabled = False
        cfg.save()
        self.size(*FRAME)
        self.driver.delete_cookie("csrftoken")  # left by other tests on this host
        self.open("/vacation_mode/", "#li-slot #livedin")
        self.assertFalse(self.driver.execute_script("return /csrftoken=/.test(document.cookie)"))
        for want in ("true", "false"):
            self.driver.find_element(By.CSS_SELECTOR, "#livedin [data-li-toggle]").click()
            WebDriverWait(self.driver, 10).until(
                lambda d: d.find_element(By.CSS_SELECTOR, "#livedin [data-li-toggle]")
                .get_attribute("aria-checked") == want)
            self.assertEqual(LightsConfig.get().enabled, want == "true")

    def test_off_switch_stays_when_the_mode_service_is_down(self):
        """The mode service (AppDaemon) not answering hides the mode cards, never the
        card's switch: it can still be turned off."""
        self.bm_down = True
        for w, h in (FRAME, (390, 844)):
            with self.subTest(width=w):
                self.fresh_evening()
                self.size(w, h)
                card = self.open("/vacation_mode/", "#livedin [data-li-toggle]")
                self.assertTrue(card.is_displayed())
                self.layout_ok(f"mode service down {w}")
                self.shot("state_modes_down", w, h)
                self.click(card)
                WebDriverWait(self.driver, 10).until(lambda d: not LightsConfig.get().enabled)

    def test_off_then_on_the_same_evening(self):
        """Turned off at 7:02 PM and back on at 7:50 PM: the slots due in between stay
        cancelled, later ones run. Each size starts the evening over."""
        for w, h in (FRAME, (390, 844)):
            with self.subTest(width=w):
                self.fresh_evening()
                self.size(w, h)
                self.open("/vacation_mode/", "#li-slot #livedin")
                self.switch_to(False)
                self.run_until(19, 49, start=self.at(19, 3))
                self.open("/vacation_mode/", "#li-slot #livedin")
                self.switch_to(True)
                card = self.open("/vacation_mode/", "#li-slot #livedin")
                self.assertIn("Cancelled when Presence lighting was turned off at 7:02 PM", card.text)
                self.assertTrue(self.actions(slot="kids_bedtime", kind="on", state="planned").exists())
                self.assertFalse(self.actions(slot="living_room", kind="on", state="planned").exists())
                self.layout_ok(f"back on {w}")
                self.tags_ok(f"back on {w}")
                self.placed_ok(w)
                self.shot("state_back_on", w, h)

    def placed_ok(self, w):
        """Last card in the right-hand column (after "Here now?", above Dry run); on a
        phone, after "Plan an arrival" and the other cards. Never above a main card."""
        r = self.driver.execute_script("""
            var card = document.getElementById('livedin'), cols = document.querySelectorAll('#main .grid > .col');
            var col = card.closest('.col'), i = Array.prototype.indexOf.call(cols, col);
            var cards = Array.prototype.filter.call(col.children, function (c) { return c.offsetHeight; });
            var last = cards[cards.length - 1], dry = col.querySelector('.dry, [onclick*=Dry], [onclick*=dry]');
            var plan = document.getElementById('plan-foot'), here = Array.prototype.find.call(
                document.querySelectorAll('#main .card h3'), function (h) { return /Here now/.test(h.textContent); });
            var cr = card.getBoundingClientRect();
            return {col: i, cols: cols.length, lastOrDry: last.id === 'li-slot' || (last.contains(dry) && cards[cards.length - 2].id === 'li-slot'),
                    belowPlan: plan ? cr.top > plan.getBoundingClientRect().bottom || cr.left > plan.getBoundingClientRect().right : true,
                    belowHere: here ? cr.top > here.getBoundingClientRect().bottom : true,
                    planVisible: plan ? plan.getBoundingClientRect().bottom <= window.innerHeight : true};""")
        self.assertEqual(r["col"], r["cols"] - 1, r)
        self.assertTrue(r["lastOrDry"], r)
        self.assertTrue(r["belowPlan"] and r["belowHere"], r)
        if w > 960:
            self.assertTrue(r["planVisible"], r)

    # --- every state of the card -------------------------------------------------------
    def card_state(self, name, expect, widths=(FRAME, (390, 844))):
        for w, h in widths:
            with self.subTest(state=name, width=w):
                self.size(w, h)
                card = self.open("/vacation_mode/", "#li-slot #livedin")
                self.assertIn(expect, card.text)
                self.layout_ok(f"{name} {w}")
                self.tags_ok(f"{name} {w}")
                self.placed_ok(w)
                self.shot(f"state_{name}", w, h)
        return card

    def test_state_not_set_up(self):
        self.allow()
        self.card_state("not_set_up", "no lights are set up")

    def test_state_waiting_not_away(self):
        self.ha.occupancy("home")
        self.bm_status["occupancy"] = "home"
        self.evening(18, 0)
        card = self.card_state("waiting", "Waiting")
        self.assertIn("The lodge is open, so nothing turns on.", card.text)

    def test_state_paused(self):
        self.enable(plan.default_slots())
        self.run_until(18, 0)
        self.ha.occupancy("away", flag="off")
        self.run_until(18, 31, start=self.at(18, 30))
        self.card_state("paused", "Paused")

    def test_state_ha_down(self):
        self.evening()
        self.size(*FRAME)  # the page was open (it polls), so it has HA's names
        self.open("/vacation_mode/", "#li-slot #livedin")
        self.ha.down = True
        self.run_until(19, 9, start=self.at(19, 3))
        card = self.card_state("ha_down", "Can’t reach the lights")
        self.assertIn("Dining Room Chandelier and Kitchen Shelf Lights may still be on.", card.text)

    def test_state_not_confirmed_on(self):
        self.ha.ignore.add("light.dining_room_chandelier")
        self.evening()
        card = self.card_state("not_confirmed_on", "Not confirmed")
        want = ("Dining Room Chandelier didn’t confirm it turned on, so it may be on. "
                "The routine will still turn it off, by 2:00 AM at the latest.")
        self.assertIn(want, card.text)
        self.assertNotIn("won’t turn it off", card.text)
        for w, h in ((1440, 900), (1024, 768)):
            self.size(w, h)
            self.open("/vacation_mode/", "#li-slot #livedin")
            self.layout_ok(f"not confirmed {w}")
            self.tags_ok(f"not confirmed {w}")
        # The night theme (the hub's 18:00-06:00 look), at the screen's and a phone's size.
        for w, h in ((1920, 1080), (390, 844)):
            with self.subTest(night=w):
                self.size(w, h)
                card = self.open("/vacation_mode/", "#li-slot #livedin")
                self.driver.execute_script("document.body.classList.add('theme-night')")
                self.assertIn(want, card.text)
                self.layout_ok(f"not confirmed night {w}")
                # The flag itself in view (on a phone the card is below the fold).
                self.driver.execute_script(
                    "const el = [...document.querySelectorAll('#livedin *')].find("
                    "e => e.children.length === 0 && e.textContent.includes('confirm it turned on'));"
                    "if (el) el.scrollIntoView({block: 'center'});")
                self.shot("state_not_confirmed_on_night", w, h)
        return card

    def test_state_not_confirmed_off(self):
        self.enable(plan.default_slots())
        self.run_until(19, 1)
        self.ha.ignore.add("light.dining_room_chandelier")
        self.run_until(2, 3, next_day=True, start=self.at(19, 3), step=timedelta(minutes=5))
        self.card_state("not_confirmed_off", "may still be on")

    def test_state_done(self):
        self.enable(plan.default_slots())
        self.run_until(1, 1, next_day=True, step=timedelta(minutes=5))
        self.card_state("done", "Done for tonight")

    def test_state_preheat(self):
        self.evening()
        self.ha.occupancy("preheat", flag="on")
        self.bm_status["occupancy"] = "preheat"
        self.run_until(19, 5, start=self.at(19, 3))
        self.card_state("preheat", "Stopped for an arrival")

    def test_state_home_mid_evening(self):
        self.evening()
        self.ha.occupancy("home")
        self.bm_status["occupancy"] = "home"
        self.run_until(19, 5, start=self.at(19, 3))
        self.card_state("home", "Stopped: lodge opened")

    def test_state_tz(self):
        self.enable(plan.default_slots())
        self.zone = clock.TzError("not_set")
        self.card_state("tz", "Can’t plan tonight")

    def test_state_changed_outside(self):
        self.evening()
        self.ha.touch("light.dining_room_chandelier", brightness=230)
        self.run_until(21, 1, start=self.at(19, 3), step=timedelta(minutes=5))
        self.card_state("changed", "changed outside the routine")

    def test_state_lights_unreadable(self):
        self.grants_unreadable()
        card = self.card_state("unreadable", "Can’t read the lights this app may use - try again.")
        self.assertFalse(card.find_element(By.CSS_SELECTOR, "[data-li-toggle]").is_enabled())

    def test_state_builtin(self):
        """With the built-in steps the Vacation Mode page is the built-in one, which has
        no card; Settings says why nothing turns on."""
        self.modes_url = ""
        self.enable(plan.default_slots())
        for w, h in (FRAME, (390, 844)):
            with self.subTest(width=w):
                self.size(w, h)
                self.open("/vacation_mode/", "#action-btn")
                self.assertEqual(self.driver.find_elements(By.ID, "livedin"), [])
                self.shot("state_builtin_page", w, h)
                page = self.open("/vacation_mode/lights/", "#li-settings")
                self.assertIn("It needs the lodge’s mode service (AppDaemon)", page.text)
                link = page.find_element(By.CSS_SELECTOR, "#li-builtin a")
                fg, bg = self.driver.execute_script("""
                    function rgba(c) { var v = c.match(/[\\d.]+/g).map(Number); return [v[0], v[1], v[2], v.length > 3 ? v[3] : 1]; }
                    var a = arguments[0], layers = [], el = a.closest('#li-builtin'), bg = null;
                    for (; el && !bg; el = el.parentElement) {
                        var cs = getComputedStyle(el), l = rgba(cs.backgroundColor);
                        if (l[3] >= 1) { bg = l.slice(0, 3); break; }
                        layers.push(l);
                        // A gradient page: the lightest of its colours is the worst case.
                        var stops = (cs.backgroundImage.match(/rgba?\\([^)]*\\)/g) || []).map(rgba);
                        if (stops.length) bg = stops.map(function (c) { return c.slice(0, 3); })
                            .sort(function (x, y) { return (y[0] + y[1] + y[2]) - (x[0] + x[1] + x[2]); })[0];
                    }
                    bg = bg || [255, 255, 255];
                    layers.reverse().forEach(function (l) { bg = [0, 1, 2].map(function (i) { return l[i] * l[3] + bg[i] * (1 - l[3]); }); });
                    return [rgba(getComputedStyle(a).color).slice(0, 3), bg];""", link)
                self.assertGreaterEqual(contrast(fg, bg), 4.5, f"Manage link on the banner {fg} on {bg}")
                self.layout_ok(f"builtin settings {w}")
                self.shot("state_builtin_settings", w, h)
