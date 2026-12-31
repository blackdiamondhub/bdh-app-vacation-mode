"""The evening lights' one background thread: a tick about every half minute
(well inside the one-minute response the design promises). It survives broker
and Home Assistant errors, backing off, and never blocks startup."""
import logging
import os
import sys
import threading

log = logging.getLogger(__name__)

TICK_S = 30
BACKOFF_MAX_S = 300
START_DELAY_S = 5

_start_lock = threading.Lock()
_thread = None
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
    tick asked for it (an off retry coming due, the last pass before 02:00). A
    confirmation still waiting for its reply never pushes this back."""
    from . import clock

    out = out or {}
    when = out.get("wake_at")
    if when is None:
        return TICK_S
    secs = (when - (now or out.get("at") or clock.now())).total_seconds()
    # Due already (the last pass before 02:00 that hasn't happened): no sleep.
    # The engine never asks for that over and over (failed reads back off).
    return max(0.0, min(TICK_S, secs))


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
    global _thread
    with _start_lock:
        if _thread is not None and _thread.is_alive():
            return False
        _stop.clear()
        _thread = threading.Thread(target=_loop, name="lived-in-lights", daemon=True)
        _thread.start()
        return True


def stop(timeout=5):
    _stop.set()
    t = _thread
    if t is not None:
        t.join(timeout)


def alive():
    return _thread is not None and _thread.is_alive()
