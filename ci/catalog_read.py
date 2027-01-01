"""Read the built wheel with the live catalog's own reader (bdh-app-catalog
scripts/bdhcatalog.py, read_wheel), as the catalog does before it lists a release.

    python ci/catalog_read.py <catalog scripts dir> <wheel>

Exit 1 only when the reader runs and rejects the wheel (its WheelError, e.g.
"PluginSpec permissions is not a literal"). When the reader can't be fetched
or imported, or crashes in its own code (catalog main broken, a network
failure, an API change), it prints a GitHub ``::warning::`` and exits 0, so
catalog-side churn never fails an unrelated app PR.
"""
import json
import sys
import traceback
from pathlib import Path


def warn(msg, title="catalog reader didn't run"):
    print(f"::warning title={title}::{msg}")
    return 0


def main(scripts, wheel):
    if not (Path(scripts) / "bdhcatalog.py").is_file():
        return warn(f"no bdhcatalog.py in {scripts} (catalog not fetched, or the reader moved)")
    sys.path.insert(0, str(scripts))
    try:
        import bdhcatalog
        read_wheel, rejected = bdhcatalog.read_wheel, bdhcatalog.WheelError
    except Exception as exc:  # noqa: BLE001 - the reader, not the wheel
        traceback.print_exc()
        return warn(f"couldn't import the catalog reader: {type(exc).__name__}: {exc}")
    try:
        info = read_wheel(wheel)
    except rejected as exc:
        print(f"::error title=catalog rejects this wheel::{exc}")
        return 1
    except Exception as exc:  # noqa: BLE001 - a crash in the reader's own code
        traceback.print_exc()
        return warn(f"the catalog reader crashed: {type(exc).__name__}: {exc}")
    # read_wheel returned: the catalog accepts the wheel. The summary is
    # best-effort; a result shape we don't expect only warns.
    try:
        print(json.dumps({k: info[k] for k in ("id", "version", "hub_api", "manifest")}, indent=1))
    except Exception as exc:  # noqa: BLE001 - the reader's result, not the wheel
        print(f"accepted; result: {safe_repr(info)}")
        return warn(f"the catalog accepted the wheel but its result couldn't be summarised: "
                    f"{type(exc).__name__}: {exc}", title="catalog accepted the wheel")
    return 0


def safe_repr(value):
    try:
        return repr(value)[:2000]
    except Exception:  # noqa: BLE001
        return f"<unprintable {type(value).__name__}>"


if __name__ == "__main__":
    try:
        code = main(*sys.argv[1:3])
    except Exception as exc:  # noqa: BLE001 - only a WheelError may fail the job
        traceback.print_exc()
        code = warn(f"catalog_read.py failed: {type(exc).__name__}: {exc}")
    sys.exit(code)
