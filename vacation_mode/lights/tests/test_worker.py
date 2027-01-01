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
    """The rounds before 02:00 have a thread of their own (they never wait for a
    tick or for a save), and a third thread saves their replies."""
    now = datetime(2027, 1, 1, 9, 59, 30, tzinfo=timezone.utc)

    def run_final(self, cutoffs, final_round=None):
        qs = mock.Mock()
        qs.values_list.return_value = cutoffs
        with mock.patch("vacation_mode.models.NightPlan.objects") as objects, \
                mock.patch("vacation_mode.lights.engine.final_round", side_effect=final_round) as fr, \
                mock.patch("django.db.close_old_connections"):
            objects.filter.return_value = qs
            return worker.final_once(self.now), fr

    def test_no_night_looks_again_as_usual(self):
        wait, fr = self.run_final([])
        self.assertEqual(wait, worker.TICK_S)
        fr.assert_not_called()

    def test_waits_until_the_last_minute(self):
        wait, fr = self.run_final([self.now + timedelta(seconds=72)])
        self.assertEqual(wait, 12)
        fr.assert_not_called()

    def test_in_the_last_minute_a_round_goes_and_the_next_is_five_seconds_on(self):
        wait, fr = self.run_final([self.now + timedelta(seconds=30)])
        fr.assert_called_once()
        self.assertEqual(fr.call_args.args[0](), self.now)
        self.assertGreater(wait, worker.ROUND_RETRY_S)
        self.assertLessEqual(wait, 5)

    def test_a_failing_round_is_logged_and_tried_again_soon(self):
        with self.assertLogs("vacation_mode.lights.worker"):
            wait, fr = self.run_final([self.now + timedelta(seconds=30)], final_round=RuntimeError("boom"))
        self.assertEqual(wait, worker.ROUND_RETRY_S)

    def test_start_runs_all_three_threads(self):
        import threading
        ran = {k: threading.Event() for k in ("tick", "final", "journal")}
        with mock.patch.object(worker, "_loop", lambda: ran["tick"].set()), \
                mock.patch.object(worker, "_final_loop", lambda: ran["final"].set()), \
                mock.patch.object(worker, "_journal_loop", lambda: ran["journal"].set()):
            self.addCleanup(worker.stop)
            worker.start()
            for k, ev in ran.items():
                self.assertTrue(ev.wait(5), k)

    def test_rounds_wait_quietly_for_the_tables_then_go_at_once(self):
        # A first start: the runtime migrates after the apps load. The rounds'
        # thread looks for the tables (no query of them, nothing logged) and
        # runs its first round as soon as they're there.
        from vacation_mode.models import NightPlan
        seen = []
        tables = iter([[], ["django_migrations"], [NightPlan._meta.db_table]])

        def table_names():
            seen.append("look")
            return next(tables)

        def final_once():
            seen.append("round")
            worker._stop.set()
            return 0
        worker._stop.clear()
        self.addCleanup(worker._stop.clear)
        with mock.patch("django.db.connection.introspection.table_names", table_names), \
                mock.patch("django.db.close_old_connections"), \
                mock.patch.object(worker, "ROUND_RETRY_S", 0.01), \
                mock.patch.object(worker, "final_once", final_once), \
                self.assertNoLogs("vacation_mode.lights.worker"):
            worker._final_loop()
        self.assertEqual(seen, ["look", "look", "look", "round"])

    def test_a_failed_save_is_tried_again_with_a_growing_wait(self):
        waits, results = [], [RuntimeError("locked"), RuntimeError("locked"), RuntimeError("locked"), 1]

        def record(block, timeout):
            r = results.pop(0)
            if not results:
                worker._stop.set()
            if isinstance(r, Exception):
                raise r
            return r
        worker._stop.clear()
        self.addCleanup(worker._stop.clear)
        with mock.patch("vacation_mode.lights.engine.record_replies", record), \
                mock.patch("django.db.close_old_connections"), \
                mock.patch.object(worker._stop, "wait", waits.append), \
                self.assertLogs("vacation_mode.lights.worker"):
            worker._journal_loop()
        self.assertEqual(waits, [worker.ROUND_RETRY_S, worker.ROUND_RETRY_S * 2, worker.ROUND_RETRY_S * 4])