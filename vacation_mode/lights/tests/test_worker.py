"""When the background worker starts, and that it survives failures."""
from datetime import datetime, timedelta, timezone
from unittest import mock

from django.test import SimpleTestCase

from .. import worker

RUNTIME = "/usr/local/lib/python3.12/site-packages/bdh_sdk/runtime/__main__.py"


class IsServerTests(SimpleTestCase):
    def test_app_container(self):
        self.assertTrue(worker.is_server([RUNTIME], {}))

    def test_hub_web_daphne(self):
        self.assertTrue(worker.is_server(["/app/.venv/bin/daphne", "-b", "0.0.0.0"], {"BDH_PROCESS": "web"}))

    def test_hub_other_processes(self):
        for proc in ("mcp", "autoupdate", "siteinstall", "guestverify"):
            self.assertFalse(worker.is_server(["/app/.venv/bin/daphne"], {"BDH_PROCESS": proc}), proc)

    def test_management_commands(self):
        for cmd in ("migrate", "test", "shell", "hub_smoke", "collectstatic"):
            self.assertFalse(worker.is_server(["manage.py", cmd], {}), cmd)

    def test_runserver_only_in_the_reloaded_child(self):
        self.assertFalse(worker.is_server(["manage.py", "runserver"], {}))
        self.assertTrue(worker.is_server(["manage.py", "runserver"], {"RUN_MAIN": "true"}))
        self.assertTrue(worker.is_server(["manage.py", "runserver", "--noreload"], {}))

    def test_can_be_turned_off(self):
        self.assertFalse(worker.is_server([RUNTIME], {"BDH_VACATION_MODE_WORKER": "off"}))


class RunOnceTests(SimpleTestCase):
    def test_a_failing_tick_is_logged_not_raised(self):
        with mock.patch("vacation_mode.lights.engine.tick", side_effect=RuntimeError("boom")), \
                mock.patch("django.db.close_old_connections"), self.assertLogs("vacation_mode.lights.worker"):
            self.assertFalse(worker.run_once())

    def test_a_good_tick(self):
        with mock.patch("vacation_mode.lights.engine.tick", return_value={}), \
                mock.patch("django.db.close_old_connections"):
            self.assertTrue(worker.run_once())


class NextWaitTests(SimpleTestCase):
    now = datetime(2026, 12, 31, 9, 59, 28, tzinfo=timezone.utc)

    def test_usual_half_minute(self):
        self.assertEqual(worker.next_wait({"wake_at": None}, self.now), worker.TICK_S)
        self.assertEqual(worker.next_wait({}, self.now), worker.TICK_S)

    def test_sooner_when_the_tick_asks(self):
        self.assertEqual(worker.next_wait({"wake_at": self.now + timedelta(seconds=17)}, self.now), 17)

    def test_never_later_than_usual(self):
        self.assertEqual(worker.next_wait({"wake_at": self.now + timedelta(minutes=5)}, self.now), worker.TICK_S)

    def test_due_already_means_no_sleep(self):
        # Only the last pass before 02:00 is asked for "now" (failed reads back off).
        self.assertEqual(worker.next_wait({"wake_at": self.now - timedelta(seconds=5)}, self.now), 0)

    def test_counts_from_when_the_tick_ended(self):
        out = {"at": self.now + timedelta(seconds=10), "wake_at": self.now + timedelta(seconds=17)}
        self.assertEqual(worker.next_wait(out), 7)
