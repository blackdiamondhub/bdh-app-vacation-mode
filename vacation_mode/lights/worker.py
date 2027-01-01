"""The evening lights' background threads: a tick about every half minute
(well inside the one-minute response the design promises); the rounds of offs
in the last minute before 02:00 on a thread of their own, so a tick that's
still waiting for a read or busy with writes never holds them up; and a third
that saves the rounds' replies, so a slow save never holds up a round. All
survive broker and Home Assistant errors and never block startup."""
import logging
import os
import sys
import threading
import time

log = logging.getLogger(__name__)

TICK_S = 30
BACKOFF_MAX_S = 300
START_DELAY_S = 5

# The rounds' thread looks again this soon after a failure (the database).
ROUND_RETRY_S = 0.5
# A reply that couldn't be saved is tried again, waiting longer each time up to this.
JOURNAL_BACKOFF_MAX_S = 30

_start_lock = threading.Lock()
_thread = None
_final_thread = None
_journal_thread = None
_stop = threading.Event()


def _is_runtime(path):
    """``python -m bdh_sdk.runtime`` (the app's container) runs ``bdh_sdk/runtime/__main__.py``."""
    parts = path.replace("\\", "/").split("/")
    return parts[-3:] == ["bdh_sdk", "runtime", "__main__.py"]


def is_server(argv=None, environ=None):
    """True only in the one serving process: the app's container, or the hub's
    web daphne when the app runs inside the hub. Not migrate, test, shell,
    hub_smoke, collectstatic or the hub's other daphne (MCP)."""
    argv = sys.argv if argv is None else argv
    env = os.environ if environ is None else environ
    if env.get("BDH_VACATION_MODE_WORKER", "").lower() in ("0", "false", "off", "no"):
        return False
    if env.get("BDH_PROCESS", "web") != "web":
        return False
    if argv and _is_runtime(argv[0]):
        return True
    prog = os.path.basename(argv[0]) if argv else ""
    if "daphne" in prog:
        return True
    if len(argv) > 1 and prog in ("manage.py", "django-admin", "__main__.py") and argv[1] == "runserver":
        return env.get("RUN_MAIN") == "true" or "--noreload" in argv
    return False


def run_once():
    """One guarded tick. Returns its result (truthy) when it worked."""
    from django.db import close_old_connections

    from . import engine

    close_old_connections()
    try:
        return {"wake_at": None, **(engine.tick() or {})}
    except Exception:  # noqa: BLE001 - log and go on; the next tick reads again
        log.exception("presence lighting: tick failed")
        return False
    finally:
        close_old_connections()


def next_wait(out, now=None):
    """Seconds until the next tick: the usual half minute, or sooner when the
    tick asked for it (an off retry coming due). A
    confirmation still waiting for its reply never pushes this back."""
    from . import clock

    out = out or {}
    when = out.get("wake_at")
    if when is None:
        return TICK_S
    secs = (when - (now or out.get("at") or clock.now())).total_seconds()
    # Due already: no sleep.
    # The engine never asks for that over and over (failed reads back off).
    return max(0.0, min(TICK_S, secs))


def final_once(now=None):
    """One round before 02:00 if it's in the last minute (:func:`engine.final_round`:
    it doesn't wait for replies). Returns the seconds until the next look: the
    next round, or the start of the next last minute (at most the usual half
    minute)."""
    from django.db import close_old_connections

    from . import clock, engine
    from ..models import NightPlan

    close_old_connections()
    began = time.monotonic()
    try:
        clock_now = (lambda: now) if now else clock.now
        now = clock_now()
        cutoffs = list(NightPlan.objects.filter(off_cutoff__gt=now).values_list("off_cutoff", flat=True))
        if any(c - engine.FINAL_LEAD <= now for c in cutoffs):
            engine.final_round(clock_now)
            return max(0.0, engine.FINAL_ROUND_S - (time.monotonic() - began))
        starts = [(c - engine.FINAL_LEAD - now).total_seconds() for c in cutoffs]
        return min([TICK_S] + starts)
    except Exception:  # noqa: BLE001 - log and look again shortly
        log.exception("presence lighting: a round before 02:00 failed")
        return ROUND_RETRY_S
    finally:
        close_old_connections()


def _tables_ready():
    """The app's tables are there (the runtime migrates after the apps load)."""
    from django.db import close_old_connections, connection

    from ..models import NightPlan

    try:
        return NightPlan._meta.db_table in connection.introspection.table_names()
    except Exception:  # noqa: BLE001 - the database isn't up yet: look again
        return False
    finally:
        close_old_connections()


def _final_loop():
    # No fixed delay at startup: a restart in the last minute sends its round
    # as soon as the tables are there (at once, on any start but the first).
    while not _stop.is_set() and not _tables_ready():
        _stop.wait(ROUND_RETRY_S)
    while not _stop.is_set():
        _stop.wait(final_once())


def _journal_loop():
    """Saves the rounds' replies, apart from the rounds (a slow save never holds one up)."""
    from django.db import close_old_connections

    from . import engine

    backoff = ROUND_RETRY_S
    while not _stop.is_set():
        try:
            if engine.record_replies(block=True, timeout=1.0):
                close_old_connections()
            backoff = ROUND_RETRY_S
        except Exception:  # noqa: BLE001 - the reply is back on the queue: try again later
            log.exception("presence lighting: saving a reply before 02:00 failed")
            close_old_connections()
            _stop.wait(backoff)
            backoff = min(JOURNAL_BACKOFF_MAX_S, backoff * 2)

def _recover():
    from django.db import close_old_connections

    from . import engine

    close_old_connections()
    try:
        n = engine.recover()
        if n:
            log.warning("presence lighting: %d write(s) were in flight at the last restart", n)
        return True
    except Exception:  # noqa: BLE001 - e.g. the table isn't there yet: try again
        log.exception("presence lighting: recovery failed")
        return False
    finally:
        close_old_connections()


def _loop():
    # The runtime migrates after the apps load, and the broker may not be up
    # yet during a hub deploy: wait, then back off until things answer.
    if _stop.wait(START_DELAY_S):
        return
    backoff = TICK_S
    while not _stop.is_set() and not _recover():
        _stop.wait(backoff)
        backoff = min(BACKOFF_MAX_S, backoff * 2)
    backoff = TICK_S
    while not _stop.is_set():
        out = run_once()
        if out is not False:
            backoff, wait = TICK_S, next_wait(out)
        else:
            wait, backoff = backoff, min(BACKOFF_MAX_S, backoff * 2)
        _stop.wait(wait)


def start():
    """Start the worker once per process (idempotent)."""
    global _thread, _final_thread, _journal_thread
    with _start_lock:
        if _thread is not None and _thread.is_alive():
            return False
        _stop.clear()
        _thread = threading.Thread(target=_loop, name="lived-in-lights", daemon=True)
        _thread.start()
        if _final_thread is None or not _final_thread.is_alive():
            _final_thread = threading.Thread(target=_final_loop, name="lived-in-lights-final",
                                             daemon=True)
            _final_thread.start()
        if _journal_thread is None or not _journal_thread.is_alive():
            _journal_thread = threading.Thread(target=_journal_loop, name="lived-in-lights-journal",
                                               daemon=True)
            _journal_thread.start()
        return True


def stop(timeout=5):
    _stop.set()
    for t in (_thread, _final_thread, _journal_thread):
        if t is not None:
            t.join(timeout)


def alive():
    return _thread is not None and _thread.is_alive()
