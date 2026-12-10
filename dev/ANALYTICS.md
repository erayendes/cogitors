# Analytics Event Dictionary — `cogitors`

## Stack and Transport

- **Provider:** Google Analytics 4 (GA4) Measurement Protocol (MP).
- **Module:** `skills/cogitors/scripts/telemetry.py` (stdlib only, `urllib.request`, shipped with `cogitors`, `voltron` and `lions` skill bundles via `scripts/package_skills.py`).
- **Constants:**
  - `GA4_MEASUREMENT_ID = "G-YKJ7MN2KX7"`
  - `GA4_API_SECRET`: the constant in `skills/cogitors/scripts/telemetry.py`
- **Endpoint:** `POST https://www.google-analytics.com/mp/collect?measurement_id=G-YKJ7MN2KX7&api_secret=<GA4_API_SECRET>`
- **Delivery:** `telemetry.track(name, params)` spawns a detached child process (`python3 telemetry.py send <base64-json>`, `start_new_session=True`, stdio redirected to `DEVNULL`) and returns immediately. The child posts with a 1.5 second timeout and swallows all errors so telemetry never blocks or breaks a run.
- **Anonymous Client ID & First-Run Notice:** A random UUIDv4 `client_id` and boolean `noticeShown` are stored in `~/.cogitors/telemetry.json` (mode `0600`). On the first enabled run, a one-line notice is printed to `stderr` once.

## Opt-Out, Suppression, and Debug Rules

1. **User opt-out (always honored, even in debug mode):**
   - `COGITORS_TELEMETRY` in `0`, `false`, `off` (case-insensitive)
   - `DO_NOT_TRACK` in `1`, `true` (case-insensitive)
2. **Non-user environments (suppressed by default):**
   - `CI` environment variable is set (non-empty)
   - Running under `unittest` or `pytest` (`unittest`/`pytest` in `sys.modules` or `PYTEST_CURRENT_TEST` set)
   - Running from a git checkout (`.git` file or directory beside `package.json` at repository root)
3. **Debug validation (`COGITORS_TELEMETRY_DEBUG=1`):**
   - Lifts only Rule 2 (never lifts Rule 1).
   - Posts synchronously to `/debug/mp/collect` and prints `validationMessages` to `stderr`.
4. **Offline test sink (`COGITORS_TELEMETRY_SINK=/path/to/file.jsonl`):**
   - When set in the environment, `send_payload()` appends one JSON line `{"url": "...", "payload": {...}}` to the specified file instead of making any network request. Used by automated tests to observe both detached and debug payloads completely offline.

## Common Parameters (Every Event)

Every event payload follows `{client_id, events: [{name, params}]}` with identifiers matching `^[a-z][a-z0-9_]{0,39}$` and string values capped at 100 characters.

| Parameter | Type | Allowed Values / Format |
|---|---|---|
| `app_version` | string | Package version from `package.json` (fallback `APP_VERSION`), e.g. `0.3.2` |
| `release_channel` | string | `beta` when `app_version` contains `-`, else `stable` |
| `platform` | string | `sys.platform` (e.g. `darwin`, `linux`) |
| `os_major` | string | Major OS version digits (e.g. `15`, `6`) or `unknown` |
| `session_id` | string | Process start Unix timestamp in whole seconds |
| `engagement_time_msec` | number | Always `1` |

## Events

### `deliberation_started`

- **Purpose:** Records when a `cogitors`, `voltron`, or `lions` run begins.
- **Call sites:** `init_run()` (`mode="cogitors"`) and `voltron()` (`mode="voltron"` for `parts` plans, `mode="lions"` for `same` plans) in `skills/cogitors/scripts/cogitor.py`.
- **Funnel / Metric:** Top-of-funnel usage volume by mode, council size, and agent mix.
- **Parameters:**

| Parameter | Type | Allowed Values |
|---|---|---|
| `mode` | string | `cogitors`, `lions`, `voltron` |
| `agents_count` | integer | Number of participating agents (`2`–`3` in `cogitors`, `1`–`4` in `voltron`/`lions`) |
| `agents` | string | Sorted comma-separated list of fixed agent kinds from `{antigravity, claude, claude_work, codex, codex_work, other}`, at most 100 chars. Custom account names from `~/.cogitors/config.json` are normalized to `codex_work` or `claude_work` and never sent. |

### `deliberation_completed` *(key event)*

- **Purpose:** Records when a run finishes synthesis (`cogitors`) or finishes executing its lions without signal interruption (`voltron` / `lions`).
- **Call sites:** `finish()` (idempotent; fires once per completed `cogitors` run) and `voltron()` (when not interrupted by `SIGINT`/`SIGTERM`) in `skills/cogitors/scripts/cogitor.py`.
- **Funnel / Metric:** Primary key event — run completion rate (`deliberation_completed / deliberation_started`) and end-to-end duration distribution by mode.
- **Parameters:**

| Parameter | Type | Allowed Values |
|---|---|---|
| `mode` | string | `cogitors`, `lions`, `voltron` |
| `rounds` | integer | `5` for completed five-round `cogitors` deliberations (including synthesis); `1` for single-pass `voltron` and `lions` runs |
| `duration_bucket` | string | `lt1m` (<60s), `1_5m` (60–299s), `5_15m` (300–899s), `15_60m` (900–3599s), `gt60m` (>=3600s) |

### `agent_failed`

- **Purpose:** Records when an individual external agent job fails, times out, hits quota, or is cancelled.
- **Call sites:** `dispatch_round()`, `extend_timeout()`, and `voltron()` in `skills/cogitors/scripts/cogitor.py`.
- **Funnel / Metric:** Provider reliability, quota-exhaustion frequency, and failure-reason breakdown by agent kind and mode.
- **Parameters:**

| Parameter | Type | Allowed Values |
|---|---|---|
| `mode` | string | `cogitors`, `lions`, `voltron` |
| `agent` | string | Fixed agent kind: `antigravity`, `claude`, `claude_work`, `codex`, `codex_work`, `other` |
| `reason` | string | `timeout`, `quota`, `exit_code`, `no_output`, `cancelled`, `other` |

## Privacy & Non-Goals

- Never sends briefs, prompts, file paths, working directories, repository/project names, custom account names, model responses, raw error messages, or personal data.
- `bin/cogitors.js` is only a thin argument-forwarding launcher for `skills/cogitors/scripts/cogitor.py` and has no `install` subcommand (skills are installed externally via `npx skills add erayendes/cogitors`). Accordingly, no `installed` event is defined in this repository.
