#!/usr/bin/env bash
# Presence lighting in the built image, run the way the supervisor runs it:
#
#   ci/load_check.sh <image> [summary.md]
#
# 1. Time zones: the image's ZoneInfo knows America/Vancouver (UTC-7 all year
#    since BC's change) and the app's clock loads it, from the image alone.
# 2. A running plan: the app (non-root, read-only, its memory limit) with a
#    broker sidecar (ci/load_broker.py: the app's manifest enforced, Home
#    Assistant from the states recorded at Sun Peaks, a bdl_modes stand-in).
#    ci/load_drive.py saves a slot starting in two minutes, turns Presence
#    lighting on and keeps every page busy until the slot's lights have gone
#    on and off again. Memory is sampled from the host every second (no exec
#    into the app, so the probe isn't counted): the RSS summed over the app's
#    processes, the cgroup's working set and its peak. Fails if the slot
#    doesn't run, the app logs a traceback, is OOM-killed, or its RSS reaches
#    the memory limit.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
fixtures=$(cd "$here/../vacation_mode/lights/tests/fixtures" && pwd)
image=$1
summary=${2:-/dev/null}
app=$(docker image inspect -f '{{index .Config.Labels "org.blackdiamondlodge.bdh.app"}}' "$image")
mem=$(docker run --rm --entrypoint python "$image" -c \
    'import json; print(json.load(open("/opt/bdh/app.json")).get("memory_mb") or 96)')
name="bdh-load-${app}-$$"
token=$(python3 -c 'import secrets; print(secrets.token_hex(32))')
lights=(light.load_check_one light.load_check_two)

echo "== time zones in $image"
docker run --rm --user 10001:10001 --read-only --network none --entrypoint python "$image" -c '
from datetime import datetime
from importlib import metadata
from zoneinfo import ZoneInfo
from vacation_mode.lights import clock
try:
    src = "tzdata " + metadata.version("tzdata")
except metadata.PackageNotFoundError:
    src = "system zoneinfo only"
z = clock.zone_from_name("America/Vancouver")
for when in (datetime(2027, 1, 15, 12), datetime(2027, 7, 15, 12)):
    off = when.replace(tzinfo=z).utcoffset().total_seconds() / 3600
    assert off == -7, (when, off)
for bad in ("", "Mars/Olympus"):
    try:
        clock.zone_from_name(bad)
    except clock.TzError as exc:
        print("refused:", repr(bad), exc.reason)
    else:
        raise SystemExit(f"{bad!r} was accepted")
print("America/Vancouver: UTC-7 in January and July 2027;", src)
' | tee /tmp/tz.txt

# A zone where it is about 7 PM now, so the slot falls inside the evening (noon to 1 AM).
tz=$(python3 -c '
import datetime
off = 19 - datetime.datetime.now(datetime.timezone.utc).hour
off = off - 24 if off > 14 else off
print("Etc/GMT%+d" % -off if off else "Etc/GMT")')

cleanup() {
    docker rm -f "$name" "$name-broker" >/dev/null 2>&1 || true
    docker volume rm -f "$name-data" >/dev/null 2>&1 || true
    [ -z "${sampler:-}" ] || kill "$sampler" 2>/dev/null || true
}
trap cleanup EXIT
docker volume create "$name-data" >/dev/null
docker run -d --name "$name-broker" --user 10001:10001 --read-only --cap-drop ALL \
    -e BDH_LOAD_TOKEN="$token" -e PYTHONDONTWRITEBYTECODE=1 \
    -v "$here:/opt/ci:ro" -v "$fixtures:/opt/fixtures:ro" --entrypoint python "$image" \
    /opt/ci/load_broker.py 8765 /opt/fixtures "$tz" "${lights[@]}" >/dev/null

docker run -d --name "$name" --network "container:$name-broker" \
    --user 10001:10001 --read-only --init \
    --tmpfs /tmp:rw,noexec,nosuid,nodev,size=64m,uid=10001,gid=10001,mode=0700 \
    --cap-drop ALL --security-opt no-new-privileges:true \
    --pids-limit 256 --memory "${mem}m" --memory-swap "${mem}m" \
    --mount "type=volume,source=$name-data,target=/data" \
    -e BDH_APP_ID="$app" -e BDH_APP_TOKEN="$token" -e BDH_DATA_DIR=/data \
    -e BDH_BROKER_URL=http://127.0.0.1:8765/_broker/ -e BDH_HOST=0.0.0.0 -e BDH_PORT=8000 \
    -e BDH_TIME_ZONE=UTC -e BDH_HUB_BRAND='{"name":"Load check"}' \
    --entrypoint python "$image" -m bdh_sdk.runtime >/dev/null

# Wait for health from the sidecar (an exec into the app would count in its cgroup).
docker exec "$name-broker" python -c '
import time, urllib.request
deadline = time.monotonic() + 120
while True:
    try:
        urllib.request.urlopen("http://127.0.0.1:8000/_bdh/health", timeout=5).read()
        break
    except Exception as e:
        if time.monotonic() > deadline:
            raise SystemExit(f"no health answer: {e}")
        time.sleep(1)
print("app is up")
' || { docker logs "$name" 2>&1 | tail -n 80; exit 1; }

cid=$(docker inspect -f '{{.Id}}' "$name")
cg=$(find /sys/fs/cgroup -maxdepth 3 -type d -name "*${cid}*" | head -n 1)
[ -n "$cg" ] || { echo "no cgroup for $cid" >&2; exit 1; }
samples=$(mktemp)
sudo python3 - "$cg" "$samples" <<'PY' &
import json, sys, time
cg, out = sys.argv[1], sys.argv[2]
while True:
    try:
        pids = open(f"{cg}/cgroup.procs").read().split()
        rss = 0
        for pid in pids:
            try:
                for line in open(f"/proc/{pid}/smaps_rollup"):
                    if line.startswith("Rss:"):
                        rss += int(line.split()[1])
            except OSError:
                pass
        cur = int(open(f"{cg}/memory.current").read())
        stat = dict(line.split() for line in open(f"{cg}/memory.stat"))
        ws = cur - int(stat.get("inactive_file", 0))
    except OSError:
        break
    with open(out, "a") as f:
        f.write(json.dumps({"t": time.time(), "rss_kb": rss, "cgroup": cur, "ws": ws}) + "\n")
    time.sleep(1)
PY
sampler=$!

echo "== running a slot (zone $tz)"
docker exec -e BDH_LOAD_TOKEN="$token" "$name-broker" \
    python /opt/ci/load_drive.py "$app" "$tz" "${lights[@]}" 420 | tee /tmp/drive.txt || {
    docker logs "$name" 2>&1 | tail -n 80; exit 1; }
sleep 2
kill "$sampler" 2>/dev/null || true
sampler=

state=$(docker inspect -f '{{.State.Running}} {{.State.OOMKilled}}' "$name")
peak=$(sudo cat "$cg/memory.peak" 2>/dev/null || echo 0)
docker logs "$name" > /tmp/app.log 2>&1 || true
python3 - "$samples" "$mem" "$peak" "$state" "$summary" <<'PY'
import json, sys
rows = [json.loads(l) for l in open(sys.argv[1]) if l.strip()]
limit, peak, state, summary = int(sys.argv[2]), int(sys.argv[3]), sys.argv[4], sys.argv[5]
mb = lambda b: round(b / 2**20, 1)
out = {"samples": len(rows), "memory_limit_mb": limit,
       "peak_rss_mb": round(max(r["rss_kb"] for r in rows) / 1024, 1),
       "peak_working_set_mb": mb(max(r["ws"] for r in rows)),
       "peak_cgroup_mb": mb(max(r["cgroup"] for r in rows)),
       "cgroup_memory_peak_mb": mb(peak) if peak else None,
       "running_oomkilled": state}
print(json.dumps(out))
with open(summary, "a") as f:
    f.write("### Presence lighting load check\n\n```\n" + open("/tmp/tz.txt").read()
            + open("/tmp/drive.txt").read() + json.dumps(out, indent=2) + "\n```\n")
if state != "true false":
    raise SystemExit(f"app not running or OOM-killed: {state}")
if out["peak_rss_mb"] >= limit:
    raise SystemExit(f"peak RSS {out['peak_rss_mb']} MB reached the {limit} MB limit")
PY
if grep -E '^Traceback|ImportError|OperationalError' /tmp/app.log; then
    echo "the app logged errors during the run:" >&2; tail -n 80 /tmp/app.log; exit 1
fi
grep -i 'presence lighting' /tmp/app.log || true
