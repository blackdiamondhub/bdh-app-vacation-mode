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

- Starts lights only while `input_select.bdl_occupancy` is `away`. What happens when that
  changes:
  - **Home** (people are there): the rest of the evening is cancelled and it lets go of
    every light, with no writes. Lights it had on stay on.
  - **Preheat** (warming up for an arrival, still empty): the rest of the evening is
    cancelled and it turns off, right away, the lights it still controls.
  - **Paused** (away flag off without a mode change): no new starts; lights it has on go
    off at their slot's end.
  - **Turned off** on the Vacation Mode page: tonight's starts are cancelled; lights it
    has on go off at their slot's end. Turned back on the same evening, the cancelled
    slots whose start time is still to come run again; ones already due stay cancelled.
- It only tries to turn off lights it still controls. A light someone changed is left as it is.
  "Changed" is decided from values only: the light is off when it should be on, or its
  brightness moved by more than a few steps. `unavailable`/`unknown` and timestamps never
  count, so a Home Assistant restart doesn't take a light from it. A change that keeps the
  same values (e.g. off and on again at the same brightness) can't be seen.
- A turn-on it can't confirm is never retried and the routine never turns that light
  off: it may be on, and the card says to check it in Home Assistant.
- A turn-off it can't confirm, or that fails (Home Assistant down, a refused call or
  read), is tried again, about once a minute, until 02:00. Each try first reads the lodge
  mode and the light again, so a light someone changed meanwhile is left alone. If it
  still isn't confirmed off by 02:00 the light may be on; the card says which, also after
  02:00 and with the time zone lost.
- A start whose time comes while Home Assistant isn't answering, or while the hub refuses
  a read, is missed: it never runs late.
- Tonight's plan and each light's state are kept in the app's database (`/data`), so an
  app restart or update picks up where it was.
- Needs the bdl_modes AppDaemon service (`modes_url` set). The built-in steps only write
  the away flag, not `input_select.bdl_occupancy`, so with them nothing turns on.
- The plan is made once per evening in lodge time (the hub's time zone). Slots that would
  start while it's still light out (`sun.sun`) are skipped.
- Limits: at most 12 lights per slot. Light groups (by their members, or a `group`
  entity in Home Assistant's registry) can't be put in a slot; pick the lights in them.
  Lights must be allowed on the Manage page first.
- It can't be turned on while the hub can't say which lights the app may use; turning it
  off always works. With no time zone set (or a zone the runtime doesn't know) it plans
  nothing; the app ships `tzdata` so slim images know every zone.

Rollout (beta, Sun Peaks only):

1. Install the beta at Sun Peaks and approve the upgrade (the permissions changed).
2. Open Settings -> Apps -> Vacation Mode -> Manage and Save with **no lights picked**.
   This replaces the old broad `ha.call` grants with the exact ones the mode steps use.
3. With no lights picked, check the built-in steps under the new grants for real, not
   as a dry run: at a time the lodge may be switched (Stefan's OK), start Away and then
   Home through the app's `api/execute/` (`{"mode": "vacation"}`, then `"home"`; Sun
   Peaks' own page uses AppDaemon). Every step must succeed, and the hub's audit log must
   show no refused `ha.call` for the app. This live run is needed only for the season
   Sun Peaks is in. The other season is covered by hub CI instead: `test_upgrade`
   (`test_full_mode_runs_both_seasons_with_no_lights_picked`) runs complete Away and Home
   step runs for both seasons through the hub broker after the upgrade and a zero-pick
   Save, and fails on any refused call or failed step. Check that test passed in the
   PR's hub CI job before the soak.
   Also send Away and Home (or Plan an arrival) through the AppDaemon page and check the
   lodge mode follows.
4. Resolve each light the suggested plan uses to a controllable single light before
   picking it: it exists in Home Assistant, is not a group (no `entity_id` member list
   and not `group` in the entity registry) and answers (turn it on and off once from
   Home Assistant). Then pick those lights on Manage and check the plan's slots on
   Settings -> Presence lighting (a group or unknown light can't be saved in a slot).
5. Turn it on before an away night and watch that night: each slot's lights go on and off
   on time (the card and the app log), and everything it turned on is off by morning.
   Promote only after that night is clean.

CI also checks the built image (`ci/load_check.sh`): its time zones, and a slot run end to
end under the app's memory limit with peak memory reported in the job summary. While the
slot's lights are on, it runs a real Away run of the built-in steps through the same
broker (scoped grants, no lights picked for the steps) and sends Away to a stand-in mode
service; no write may be refused and the lights must still go off on time.

## Development

CI (`.github/workflows/ci.yml`) uses the reusable `app-ci.yml` from
bdh-sdk. It builds the wheel, installs it next to the hub, then runs
`hub_smoke`, the app tests and the selenium tests.

To release, bump `version` in `pyproject.toml`. When that lands on
`main`, `release.yml` tags it and publishes the wheel, and the release
notes include the hashed line for the hub's `sites/<site>/apps.txt`.
