# bdh-app-vacation-mode

Black Diamond Hub app: Vacation / home mode switching via Home Assistant and the bdl_modes AppDaemon app. Moved out of
[BlackDiamondHub](https://github.com/blackdiamondhub/BlackDiamondHub) and
installed into the hub through the `blackdiamondhub.plugins` entry point
(see [bdh-sdk](https://github.com/blackdiamondhub/bdh-sdk)).

Page: `/vacation_mode/`.

## Container (hub API 2)

Since 2.0.0 the app runs in its own container and talks to Home Assistant through the hub
broker (`bdh_sdk.ha`), not with the hub's HA token.

- Writes are exact grants: each `ha.call:<service>@<entity>` pair the fixed mode steps in
  `steps.py` make, for both seasons (`FIXED_CALLS` in `plugin.py`; `tests.ManifestTests`
  checks they match). Presence lighting adds `ha.call:light.turn_on@pick:light.*` and
  `ha.call:light.turn_off@pick:light.*`: the admin picks the lights on the hub's Manage page.
  Reads: `input_boolean.home_away_mode_enabled` (the away flag),
  `sensor.hvac_load_shift_metrics_outdoor_avg_day` (heating/cooling season),
  `switch.*`, `number.*`, `climate.*` (checking each target reached its new state), and for
  presence lighting `light.*`, `input_select.bdl_occupancy` and `sun.sun`. `min_hub=1`
  (scoped grants need a hub that enforces them).
- `network: lan`: the bdl_modes AppDaemon endpoint is on the LAN (`192.168.10.217:5050`).
- `lifecycle: always`, `memory_mb: 96`: a run takes minutes in a background thread and must
  not be stopped as idle part-way through.

Settings (Settings page, or seed them):

| Key | Type | Was (hub env) |
| --- | --- | --- |
| `modes_url` | string | `BDL_MODES_URL` |
| `modes_api_key` | secret | `BDL_MODES_API_KEY` |
| `preheat` | bool | `BDL_MODES_PREHEAT` |

`modes_api_key` is read with `bdh_sdk.secrets.get` (the vault's legacy-plain migration
moves an existing value into the secret store), falling back to the old setting. In the
container, settings come from the hub through the broker; `BDL_MODES_*` and
`BDH_VACATION_MODE_*` environment variables on the hub are not visible to the app. Nothing
is stored in the database, so no data migration is needed.

CI's `image` job (from bdh-sdk's `app-ci.yml`) locks the dependencies against the hub's app
runtime, builds the app's image and smoke-tests it the way the supervisor runs it.

## Presence lighting (2.1)

While the lodge is away, a plan of "slots" turns lights on and off each evening so the
lodge looks like someone's there. Admins turn it on or off on the Vacation Mode page and
edit the plan on Settings -> Presence lighting. Code name: `lights/` ("lived-in lights").

- Runs only while `input_select.bdl_occupancy` is `away`. It stops at Preheat or Home and
  turns off the lights it turned on, unless someone changed them since. "Changed" means a
  value it set is different: the light is off, or its brightness moved by more than a few
  steps. Timestamps never count, so a Home Assistant restart doesn't take a light from it.
- Needs the bdl_modes AppDaemon service (`modes_url` set). The built-in steps only write
  the away flag, not `input_select.bdl_occupancy`, so with them nothing turns on.
- The plan is made once per evening in lodge time (the hub's time zone). Slots that would
  start while it's still light out (`sun.sun`) are skipped.
- Limits: at most 12 lights per slot. Light groups can't be picked; pick the lights in them.
  Lights must be allowed on the Manage page first.
- It can't be turned on while the hub can't say which lights the app may use; turning it
  off always works. With no time zone set (or a zone the runtime doesn't know) it plans
  nothing; the app ships `tzdata` so slim images know every zone.

Rollout at Sun Peaks: approve the upgrade (new permissions), open Manage and save the
fixed grants with no lights picked, check both mode paths still work, then pick the
lights and check the suggested plan's slots.

## Development

CI (`.github/workflows/ci.yml`) uses the reusable `app-ci.yml` from
bdh-sdk. It builds the wheel, installs it next to the hub, then runs
`hub_smoke`, the app tests and the selenium tests.

To release, bump `version` in `pyproject.toml`. When that lands on
`main`, `release.yml` tags it and publishes the wheel, and the release
notes include the hashed line for the hub's `sites/<site>/apps.txt`.
