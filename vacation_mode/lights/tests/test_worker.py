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


class FinalOnceTests(SimpleTestCase):
    """The last pass before 02:00 has a thread of its own (it never waits for a tick)."""
    now = datetime(2027, 1, 1, 9, 59, 45, tzinfo=timezone.utc)

    def run_final(self, final_at, final_pass=None):
        with mock.patch("vacation_mode.lights.engine.final_at", return_value=final_at), \
                mock.patch("vacation_mode.lights.engine.final_pass", side_effect=final_pass) as fp, \
                mock.patch("django.db.close_old_connections"):
            return worker.final_once(self.now), fp

    def test_nothing_owed_looks_again_as_usual(self):
        wait, fp = self.run_final(None)
        self.assertEqual(wait, worker.TICK_S)
        fp.assert_not_called()

    def test_waits_until_it_is_due(self):
        wait, fp = self.run_final(self.now + timedelta(seconds=12))
        self.assertEqual(wait, 12)
        fp.assert_not_called()

    def test_due_runs_it_and_looks_again_soon(self):
        wait, fp = self.run_final(self.now - timedelta(seconds=1))
        self.assertEqual(wait, worker.FINAL_AGAIN_S)
        fp.assert_called_once_with(self.now)

    def test_a_failing_pass_is_logged_and_tried_again_soon(self):
        with self.assertLogs("vacation_mode.lights.worker"):
            wait, fp = self.run_final(self.now, final_pass=RuntimeError("boom"))
        self.assertEqual(wait, worker.FINAL_AGAIN_S)

    def test_start_runs_both_threads(self):
        import threading
        ran = {"tick": threading.Event(), "final": threading.Event()}
        with mock.patch.object(worker, "_loop", lambda: ran["tick"].set()), \
                mock.patch.object(worker, "_final_loop", lambda: ran["final"].set()):
            self.addCleanup(worker.stop)
            worker.start()
            self.assertTrue(ran["tick"].wait(5))
            self.assertTrue(ran["final"].wait(5))
