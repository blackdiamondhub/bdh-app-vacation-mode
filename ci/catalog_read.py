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


def warn(msg):
    print(f"::warning title=catalog reader didn't run::{msg}")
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
    print(json.dumps({k: info.get(k) for k in ("id", "version", "hub_api", "manifest")}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:3]))
