# garmin-training-bridge

A Garmin Connect bridge with a local activity smoke test and daily export,
plus MCP tools for training reports and workout delivery to paired devices.
The upstream `python-garminconnect` clone is only a reference; this application
installs its own released dependency from PyPI.

## Acknowledgements

This bridge uses [python-garminconnect](https://github.com/cyberjunky/python-garminconnect)
to connect to Garmin Connect. Thanks to the project's maintainers and
contributors for building and maintaining the library.

## Setup (Linux/macOS, Python 3.12+ and uv)

From the existing upstream clone:

```bash
cd ../garmin-training-bridge
uv sync --locked
uv run python scripts/smoke_test.py --help
uv run python scripts/daily_report.py --help
```

The project selects Python 3.12 through `.python-version`; uv can download it if
needed. Install uv first if missing, using the [official uv instructions](https://docs.astral.sh/uv/getting-started/installation/).
`uv.lock` records all resolved dependencies and must remain committed. Use
`uv sync --locked` for reproducible installation.

## Daily export

```bash
uv run python scripts/daily_report.py --date 2026-11-25
```

Omit `--date` to use today's calendar date in `Europe/Madrid`. The command opens
one authenticated session using the smoke test's token store. It fetches the
three latest activities, newest first, regardless of the requested date.

Garmin files a typical overnight sleep session and its overnight HRV under the
date you wake up. For example, request November 25 for a night that starts on
November 24 and ends on November 25. The script passes the requested date
unchanged to both endpoints and checks `dailySleepDTO.calendarDate` and
`hrvSummary.calendarDate` when present. A mismatch is flagged and the raw
response is retained. The Madrid timezone sets the default date and the export
timestamp. Garmin's own calendar labels and raw timestamps are preserved.
[Example from a Garmin Connect sleep export](https://github.com/tintin305/GarminSleepAnalytics/blob/master/README.md) ·
[Upstream HRV example spanning midnight](https://github.com/cyberjunky/python-garminconnect/blob/82bc11073b597d20f8b080b7aeaac8d4cef4fc3e/tests/test_typed.py#L103-L123) ·
[Garmin's HRV documentation](https://www.garmin.com/en-GB/garmin-technology/health-science/hrv-status/)

The report is saved to `output/daily_YYYY-MM-DD.json` under the project directory.
It contains `requested_date`, `timezone`, and `retrieved_at` (an ISO 8601 timestamp
with UTC offset). Each of `activities`, `sleep`, and `hrv` contains the original
decoded Garmin `response`, its `status`, and an `error` code on failure or skip.

| Summary field | Meaning |
| --- | --- |
| `sleep.duration_seconds` | Garmin's total time asleep in seconds (`sleepTimeSeconds`). |
| `sleep.score_points` | Garmin's overall sleep score, on a 0–100 point scale (`sleepScores.overall.value`). |
| `sleep.stages` | Time in seconds for deep, light, REM, and awake, from Garmin's corresponding `*SleepSeconds` fields. |
| `hrv.overnight_average_ms` | Garmin's overnight average HRV in milliseconds (`hrvSummary.lastNightAvg`). |
| `hrv.status` | Garmin's HRV category as returned (`hrvSummary.status`, e.g. `BALANCED`). |

Missing measurements are `null`. Each section prints a status. `ok` means data
was available, `unavailable` means the request succeeded with no section data,
and `failed` means a request or response error. An authentication or rate-limit
failure during retrieval marks remaining sections `skipped` and ends retrieval.
An export with any successful request (including an unavailable result) replaces
that date's file and retains successful sections even when another request fails.
Any failure exits nonzero. If every attempted request fails, an existing report
is preserved.

## Compact report and individual laps

```bash
uv run python scripts/daily_report.py --date 2026-11-25 --compact --activity-id 25185837196
```

This command exports November 25 sleep and HRV and fetches individual laps for
the November 24 threshold run. The two options can be used independently.
`--compact` writes `output/daily_YYYY-MM-DD_compact.json` alongside the usual
raw report. It adds Garmin's seven-day HRV average (`weekly_average_ms`, from
`hrvSummary.weeklyAvg`) and puts the activity summaries under
`latest_activities_at_retrieval`. The requested date applies to sleep and HRV.

| Compact activity field | Meaning |
| --- | --- |
| `activity_id`, `name`, `sport` | Garmin activity ID, activity name, and activity type key. |
| `start_time_local`, `start_time_gmt` | Garmin's activity-local and GMT start time strings. |
| `duration_seconds`, `distance_m` | Garmin's recorded duration in seconds and distance in metres. |
| `average_pace` | Seconds per kilometre for running, walking, and hiking, or seconds per 100 metres for swimming. Uses Garmin's average speed when available, with duration and distance as a fallback. |
| `average_hr_bpm`, `max_hr_bpm`, `cadence` | Heart rate in bpm and Garmin's average and maximum cadence when available, with sport-specific units. |
| `training_effect`, `training_load` | Garmin's aerobic and anaerobic Training Effect scores, effect label, and activity training load. |
| `hr_zone_seconds` | Garmin's reported seconds for each of Z1–Z5. The Nov 25 HIIT example records 878 zone seconds in a 3111-second activity. The export leaves those seconds as reported, with no scaling or attribution for the remainder. |
| `workout_blocks` | Garmin's aggregate `splitSummaries`, with type, count, duration, distance, pace, and HR where supplied. Garmin can report overlapping categories, such as run/walk and workout intervals. |

The compact file uses an explicit field allowlist. It excludes account and
device fields, profile URLs, GPS coordinates, routes, and raw time series. It
still contains health data and the original activity names, which can contain
personal information. Missing activity measurements are `null` and reported
zeroes are preserved.

With `--activity-id`, the client reads `get_activity_laps(id)` once. The raw
response is stored in the raw report's `laps` section. With `--compact`, the
same section in the compact report contains the selected ID and allowlisted
individual lap entries in Garmin's order, with index and start times when
provided, duration in seconds, distance in metres, average speed in m/s, and
average and maximum HR in bpm. Aggregate workout blocks stay under each recent
activity. A lap failure appears separately in the terminal and report statuses,
sets a nonzero exit code, and preserves the daily results. If daily retrieval
encounters an authentication failure or rate limit, the lap request is skipped.
[Upstream activity endpoint documentation](https://github.com/cyberjunky/python-garminconnect/blob/82bc11073b597d20f8b080b7aeaac8d4cef4fc3e/docs/API_ENDPOINTS.md#activities-activitylist-service-activity-service-segment-service)

Run the synthetic compact-report and lap checks without a Garmin session.

```bash
uv run python -m unittest discover -s tests
```

## Local MCP with Codex

From the repository root, install the MCP extra and verify your Garmin session
in an interactive terminal.

```bash
uv sync --locked --extra mcp
uv run --locked --extra mcp python scripts/smoke_test.py
```

Register the stdio server with the local Codex CLI from the same directory.
The command records absolute paths to uv and this checkout so Codex can start
the server from another working directory.

```bash
codex mcp add garmin-training-bridge -- "$(command -v uv)" --directory "$PWD" run --locked --extra mcp python scripts/mcp_server.py
codex mcp get garmin-training-bridge
```

Start a new local session with `codex` and enter this prompt.

> Use `get_daily_training_report` to fetch my sleep and HRV for 2026-11-25,
> my latest activities at retrieval time, and the individual laps for
> activity 25185837196, the Nov 24 threshold run. Show the lap results and
> the aggregate workout blocks separately, and report any unavailable or
> failed sections.

The tool accepts `date` in `YYYY-MM-DD` format and an optional positive integer
`activity_id`. Omit `date` for today in `Europe/Madrid`. It returns the same
allowlisted fields and section statuses as the compact CLI report and does not
write report files. It uses the same saved session as the CLI, so run Codex
under the same OS user. If the session is missing or expired, run
`uv run python scripts/smoke_test.py` in your terminal to reauthenticate, then
retry the tool. Password and MFA entry stay in the terminal CLI.
[Codex MCP setup documentation](https://learn.chatgpt.com/docs/extend/mcp?surface=cli)

Run the stdio integration checks with the synthetic fixtures under
`tests/fixtures/`.

```bash
uv run --locked --extra mcp python -m unittest discover -s tests -v
```

## Authenticated synthetic MCP demo over HTTP

The `--demo-http` listener at `http://127.0.0.1:8000/mcp` requires OAuth.
It uses stateless Streamable HTTP with JSON responses and serves the compact
report from [`tests/fixtures/garmin_daily.json`](tests/fixtures/garmin_daily.json)
with `"data_source": "synthetic"`. It never reads Garmin credentials or calls
Garmin. The local stdio command above handles live reports.

Call `get_daily_training_report` with `{"date": "2026-11-25", "activity_id": 42}`.
The synthetic fixture returns a sleep score of **84**, overnight average HRV
of **56 ms**, weekly average HRV of **50 ms** (`BALANCED`), and **2 laps**.
Other dates have unavailable sleep and HRV, and other activity IDs have no
fixture laps.

### Auth0 setup

Auth0 handles login, consent, dynamic client registration (DCR), and
authorization-code exchange with S256 PKCE. Its Resource Parameter Compatibility
Profile lets ChatGPT request a token for this MCP URL using the OAuth
`resource` parameter. The bridge uses the locked MCP SDK for protected-resource
discovery and PyJWT to verify Auth0's signed access tokens.
[OpenAI's MCP authentication guide](https://developers.openai.com/plugins/build/auth) ·
[Auth0 MCP setup](https://auth0.com/blog/secure-csharp-mcp-server-with-auth0/) ·
[Auth0 resource parameter configuration](https://support.auth0.com/center/s/article/mcp-audience-error-with-auth0)

1. Use a dedicated Auth0 development tenant. In **Applications → APIs**, create a
   custom API with the canonical HTTPS MCP resource URL, including `/mcp`, as
   its **Identifier**. Select **RS256** and the **RFC 9068** JWT profile.
   Add the API permission `read:synthetic-report` and set a short access token
   lifetime, such as 300 seconds.
   [Auth0 JWT access token profiles](https://auth0.com/blog/jwt-access-tokens-profiles-now-in-ga/)
2. In tenant **Settings → Advanced**, enable **Dynamic Client Registration**
   and **Resource Parameter Compatibility Profile**. Promote the login connection
   you will use to domain level so the DCR client can use it. Enable user-delegated
   access for third-party applications on the custom API and grant only
   `read:synthetic-report` as the default third-party user-delegated permission
   for this demo API. If RBAC is enabled on the API, assign the same permission
   to your owner account. These settings let the newly registered ChatGPT
   client request the scope. The bridge independently restricts the subject.
   [Auth0 client grants](https://auth0.com/blog/developers-guide-api-access-policies-auth0/) ·
   [Auth0 domain-level connections](https://auth0.com/docs/authenticate/identity-providers/promote-connections-to-domain-level)
3. In **User Management → Users**, open your owner account and copy its exact
   `user_id` (for example, `auth0|...`). The bridge compares that value with
   the verified token's `sub`. Use the issuer shown in Auth0's discovery
   document, including its trailing slash.

### Start and verify locally

Set these values in the launch terminal, replacing the examples with your
HTTPS MCP resource URL, Auth0 issuer, and owner user ID. The command
exits before binding if a required value is missing or malformed.

```bash
export GARMIN_DEMO_RESOURCE_URL='https://garmin-demo.example.com/mcp'
export GARMIN_DEMO_AUTH0_ISSUER='https://your-tenant.eu.auth0.com/'
export GARMIN_DEMO_OWNER_SUB='auth0|YOUR-USER-ID'
uv run --locked --extra mcp python scripts/mcp_server.py --demo-http
```

The bridge requires no OAuth client secret. Auth0 and ChatGPT handle client
registration and token exchange. Keep any provider credentials and bearer
tokens out of the repository, prompts, shell command arguments, and logs.

From another terminal, check OAuth discovery and the unauthenticated challenge.

```bash
curl -fsS http://127.0.0.1:8000/.well-known/oauth-protected-resource/mcp
curl -sS -i -X POST -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  --data '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' \
  http://127.0.0.1:8000/mcp
```

The metadata advertises the HTTPS MCP URL as `resource`, the Auth0 issuer
as the only `authorization_servers` entry, and `read:synthetic-report` as
the supported scope. The POST returns HTTP 401 with a `WWW-Authenticate`
challenge that points to the metadata URL at the HTTPS resource origin. Auth0
publishes authorization server discovery at
`<issuer>.well-known/openid-configuration`. Check for the exact issuer,
authorization, token, registration, and JWKS URLs, supported token endpoint
authentication methods, and S256 PKCE. The bridge loads signing keys from
`<issuer>.well-known/jwks.json`.

Run the full suite from the repository root. The HTTP tests use an in-process
HTTP transport, ephemeral signed test tokens, and a simulated Auth0 JWKS
response, so they run without a tenant or tunnel.

```bash
uv run --locked --extra mcp python -m unittest discover -s tests -v
```

### Secure MCP Tunnel eligibility

In your personal Platform organization, check whether you can create or manage
a tunnel. [Platform tunnel settings](https://platform.openai.com/settings/organization/tunnels)

In your personal ChatGPT workspace, open **Plugins → + → Add custom MCP server**
and check for **Tunnel** under **Connection**. The tunnel must be associated with
that workspace. Creating a tunnel requires Tunnels **Read** and **Manage**.
Selecting it in ChatGPT requires Tunnels **Read** and **Use**. Run
`tunnel-client` with the tunnel ID and a runtime API key with **Read** and
**Use**, using `http://127.0.0.1:8000/mcp` as the upstream. The client needs
outbound HTTPS to `api.openai.com:443`. Configure ChatGPT to use OAuth with
the demo.
[OpenAI Secure MCP Tunnel guide](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)

### Named Cloudflare Tunnel requirements

A named Cloudflare Tunnel with a published application needs a Cloudflare
account with tunnel management access, a domain on Cloudflare with DNS access,
and `cloudflared` running on the demo host. For a remotely managed tunnel, use
its tunnel-specific runtime token. Allow outbound port `7844` to Cloudflare
over UDP for QUIC or TCP for HTTP/2.
[Cloudflare Tunnel setup](https://developers.cloudflare.com/tunnel/get-started/) ·
[Cloudflare firewall requirements](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/configure-tunnels/tunnel-with-firewall/)

Map a stable hostname such as `garmin-demo.example.com` to the local service
`http://127.0.0.1:8000`. The hostname is publicly reachable through Cloudflare.
The origin stays on loopback, and the bridge gates report access on the
Auth0 RFC 9068 access token, `read:synthetic-report` scope, and owner subject.
Use the stable `https://garmin-demo.example.com/mcp` URL as the Auth0 API
Identifier, `GARMIN_DEMO_RESOURCE_URL`, and the ChatGPT server URL.
[Cloudflare hostname routing](https://developers.cloudflare.com/tunnel/concepts/routing/)

On 2026-11-26, **Garmin Synt Connect (new tunnel)** returned the report for
`2026-11-25` and activity `42` via the existing Cloudflare Quick Tunnel. The
Quick Tunnel hostname expires when its process stops. A new hostname requires
a new matching Auth0 audience and ChatGPT endpoint.
[Cloudflare Quick Tunnel lifecycle](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/)

### ChatGPT web sign-in test for an HTTPS URL

Point your HTTPS tunnel at `127.0.0.1:8000` and forward both `/mcp` and
`/.well-known/oauth-protected-resource/mcp`. The same HTTPS `/mcp` URL must be
the Auth0 API Identifier, the bridge's resource URL, and the ChatGPT MCP URL.

1. In **ChatGPT → Plugins → + → Add custom MCP server**, use **Garmin Synthetic
   Demo** as the name, **Read a synthetic Garmin training report** as the
   description, and the public HTTPS URL ending in `/mcp` as the server URL.
   Choose **OAuth** with **Dynamic Client Registration** and select **Create
   as a plugin**. The scope is `read:synthetic-report`, discovered from the
   resource metadata.
2. Use the exact redirect URI shown on the connection's management page.
   DCR supplies this URI to Auth0 during registration. Check the resulting
   application's **Allowed Callback URLs** in Auth0. If it needs to be set
   manually, enter the exact URI from ChatGPT. New connections typically use
   `https://chatgpt.com/connector/oauth/{callback_id}`. ChatGPT uses
   `https://chatgpt.com/connector_platform_oauth_redirect` for eligible issuers
   and some existing connections.
3. Sign in as the configured Auth0 owner when prompted. In a new
   conversation, select the plugin and ask it to call
   `get_daily_training_report` with date `2026-11-25` and activity ID `42`.
   Expect the synthetic values above.
   [OpenAI's plugin testing guide](https://developers.openai.com/plugins/deploy/connect-chatgpt) ·
   [OpenAI's redirect URI guidance](https://developers.openai.com/plugins/build/auth#redirect-url)

### Verify a stable connection across restarts

1. Call `get_daily_training_report` through the configured ChatGPT plugin with
   `{"date": "2026-11-25", "activity_id": 42}`. Check for `data_source` equal
   to `synthetic`, a sleep score of **84**, overnight HRV of **56 ms**, and
   **2** laps for activity `42`.
2. Restart the demo server with the same Auth0 configuration. Restart the
   tunnel client using the same tunnel ID and runtime credential. Wait for
   the local OAuth discovery endpoint and the tunnel client to be ready.
3. In a new ChatGPT conversation, select the same plugin and repeat the call
   with the same arguments. Check that the returned fixture values match.

## Live Garmin Connect over HTTP

Run the live listener on `127.0.0.1:8000/mcp` with the existing
`GARMIN_DEMO_*` OAuth settings. Run one HTTP mode at a time on port `8000`.
For a boot-enabled service and public HTTPS on an IONOS VPS, follow the
[Debian deployment guide](deploy/README.md).

```bash
uv run --locked --extra mcp python scripts/mcp_server.py --live-http
```

The live tools use the signed-in user's saved Garmin session and return
`data_source: garmin_connect`. OAuth discovery and tool metadata advertise
`read:training-report` for reports and `write:workouts` for workout delivery.
The endpoint requires an Auth0 RFC 9068 access token for the configured resource
and an approved user. A token without `read:training-report` receives HTTP 403
before the tool opens a session.
Live access is owner-only when `GARMIN_LIVE_INVITED_SUBJECTS` is unset or set to
`[]`. Malformed invite lists prevent live HTTP startup.

1. In **Auth0 → Applications → APIs**, select the API whose **Identifier** is
   the current HTTPS `/mcp` URL. In **Permissions**, add `read:training-report`
   with the description **Read live Garmin training reports**.
2. In **ChatGPT → Plugins → + → Add custom MCP server**, create a private
   plugin named **Garmin Live Connect**. Use the current HTTPS `/mcp` URL,
   **OAuth**, **Dynamic Client Registration**, and **Default scopes** set to
   `read:training-report`.
3. In the Auth0 API's **Application Access** tab, find the Auth0 client that
   ChatGPT registered for this plugin. Use **Edit → User-Delegated Access →
   Grant Access** to grant `read:training-report` to that client and save.
   The per-client editor uses **Settings → Application Access Policy →
   User-Delegated Access → Per-app authorization**.
   Keep the third-party default permission limited to `read:synthetic-report`.
   If this API has RBAC enabled, assign `read:training-report` to the owner
   under **User Management → Users → Permissions → Assign Permissions**.
   [Auth0 per-application access](https://auth0.com/blog/developers-guide-api-access-policies-auth0/) ·
   [ChatGPT dynamic client registration](https://developers.openai.com/plugins/build/auth#client-registration)
4. Sign in to the plugin as the Auth0 owner. Select **Garmin Live Connect** in
   ChatGPT and call `get_daily_training_report` once with `{}`. The tool uses
   today's date in `Europe/Madrid` and omits individual laps. Check that the
   response contains `data_source: garmin_connect`.

### Intraday heart rate

Call the live HTTP tool `get_intraday_heart_rate` with `{}` for today in
`Europe/Madrid`, or supply a date such as `{"date":"2026-11-25"}`. For an
overnight window, supply `start` and `end` with explicit UTC offsets.

```json
{"start":"2026-11-24T23:45:00+01:00","end":"2026-11-25T00:15:00+01:00"}
```

A window can touch at most three `Europe/Madrid` calendar dates. It includes
its start and excludes its end, so a Madrid midnight end counts through the
preceding date.

The `samples` array contains time-ordered
`{"timestamp":"2026-11-24T22:45:00Z","bpm":70}` records. Plot `bpm: null`
as a gap and use the actual UTC timestamps for sample spacing.

`day_statuses` reports `unavailable` for a day with no measured samples in the
window and `failed` with an error code for a Garmin request or response failure.
Successful dates still contribute samples when another date fails.

### Scheduled workouts and Garmin Coach

Call `get_scheduled_workouts` on the live HTTP server with `{}` for today in
`Europe/Madrid`, or supply a past or future date such as `{"date":"2026-12-10"}`.
The tool reads the signed-in user's schedule and published Coach recommendations
with `read:training-report`. Future workouts can change as the plan adapts.
[Upstream workout schedule API](https://github.com/cyberjunky/python-garminconnect/blob/82bc11073b597d20f8b080b7aeaac8d4cef4fc3e/docs/API_ENDPOINTS.md#workouts-and-schedule-workout-service) ·
[Upstream GraphQL operations](https://github.com/cyberjunky/python-garminconnect/blob/82bc11073b597d20f8b080b7aeaac8d4cef4fc3e/docs/graphql_operations.md#query-texts) ·
[Garmin Coach workout fields](https://github.com/DynamicsNinja/garminconnect-js/blob/main/docs/api/workouts.md#getscheduledworkoutsummaries)

Each workout includes its name and sport, Garmin's estimated duration in
seconds and distance in metres, and its intervals when available. Repeat
groups keep their repetition count and child intervals. Interval pace ranges
use seconds per kilometre. Heart-rate targets include a BPM range or Garmin
zone when supplied. Coach sessions include their recommendation text when
Garmin supplies it. A published Coach rest day appears with type `rest` and
an empty interval list. Missing values are `null`.

`ok` means Garmin returned workouts with details. `unavailable` means Garmin
returned no scheduled workouts for that date, which can include a day for
which the plan has yet to publish recommendations. `partial` preserves
available workout summaries when details or other entries could not be read.
Each workout has a `details_status`. `failed` includes a safe error code for
schedule request or response errors. An expired session returns a
reauthentication message.

### Daily steps and calories

Call the live HTTP tool `get_daily_steps_and_calories` with
`{"date":"2026-11-25"}`. Use `{}` for today in `Europe/Madrid`.

The tool returns Garmin's daily totals and includes only workouts whose
recorded local start date matches the requested date. All calorie values
are in kcal. An example response with synthetic measurements follows.

```json
{
  "requested_date": "2026-11-25",
  "timezone": "Europe/Madrid",
  "total_steps": 8402,
  "total_calories_kcal": 2160,
  "active_calories_kcal": 630,
  "bmr_calories_kcal": 1530,
  "workouts": [
    {"activity_id": 17, "name": "Synthetic run", "calories_kcal": 250.5}
  ],
  "workout_calorie_subtotal_kcal": 250.5,
  "section_statuses": {"stats": {"status": "ok"}, "workouts": {"status": "ok"}},
  "data_source": "garmin_connect"
}
```

Missing measurements are `null`, and reported zeroes stay zero. An explicit
empty page confirms the end of the workout list. A confirmed empty list has
a subtotal of zero. A missing, malformed, or failed workout page leaves the
subtotal `null` and keeps verified workouts and available daily totals.
`section_statuses.workouts` reports the lookup status. Unverified activity
dates and missing calories for matching workouts also leave the subtotal
`null`.

### Send a running workout to a paired device

In the live Auth0 API's **Permissions** tab, add `write:workouts`. Enable
**RBAC** for that API and assign `read:training-report` to its approved users.
Assign `write:workouts` to the users who should send workouts, and grant the
scope to their ChatGPT client under **Application Access**. Set that client's
default scopes to `read:training-report write:workouts` and reauthorize the
connection so the workout tool appears. [Auth0 RBAC for APIs](https://auth0.com/docs/manage-users/access-control/configure-core-rbac/enable-role-based-access-control-for-apis)

Ask Garmin Live Connect to create a named running workout and send it to a
paired watch, or call `send_running_workout` with these arguments for
3 × 8 minutes at 5:10–5:20/km.

```json
{
  "device_name": "fēnix E",
  "workout_name": "3 × 8 minutes",
  "intervals": [
    {"duration_seconds": 480, "pace_min_seconds_per_km": 310, "pace_max_seconds_per_km": 320, "repeat_count": 3}
  ]
}
```

Select one device by its unique Garmin display or model name, or by
`device_id`. Each interval takes either `duration_seconds` or `distance_m`.
Use the two pace bounds together, in faster-to-slower order, and specify
`repeat_count` to repeat an interval. Garmin supports up to 99 repetitions
and 50 workout steps, including repeat groups. [Garmin workout limits](https://support.garmin.com/en-US/?faq=wZ52AaLbLG2GC1Lxu2l4k7)

`queued: true` means Garmin Connect accepted the send or already has that
workout queued for the device. Sync the watch with Garmin Connect and open
the watch's Workout Library to confirm delivery.
[fēnix E Workout Library](https://www8.garmin.com/manuals/webhelp/GUID-A315BE5B-E191-4238-9712-D9C368997ADB/EN-US/GUID-3AA7B50B-EBE5-4A29-A15A-316849BA9BDB.html)

If the response reports `push_unconfirmed`, use the returned `workout_id`
and `device_id` to retry queueing. For example, call `send_running_workout`
with `{"workout_id":52,"device_id":67}`. If the response reports
`upload_unconfirmed`, check your Garmin Connect workout library for the
named workout before creating it again.

### One-friend pilot

Your friend adds the same HTTPS `/mcp` URL in ChatGPT and signs in on the hosted
Auth0 page. The operator confirms the exact Auth0 user ID, approves it in
`GARMIN_LIVE_INVITED_SUBJECTS`, and checks the Auth0 client's live scope.
The friend creates a Garmin session by entering their Garmin credentials and
MFA in their own terminal. The operator installs that session over SSH, restarts
the service, and checks that each account sees its own Garmin report.
[Pilot procedure and revocation](deploy/README.md#invite-one-friend-to-the-live-mcp)

## Activity smoke test

First run:

```bash
uv run python scripts/smoke_test.py --limit 3
```

The script first tries a saved session. If one is missing, malformed, or rejected,
it prompts locally for your email, hidden password, and a hidden MFA code when
Garmin requests one. Never send credentials or tokens to the coding agent.
Fresh login needs an interactive terminal; password/MFA entry refuses echoed input.

Success prints activity ID, name, type, Garmin's `startTimeLocal` (activity-local
wall time, without inventing a timezone), duration in seconds (`s`), distance in
kilometres (`km`, converted from Garmin's metres), and average heart rate in
`bpm`. Missing values appear as `unavailable`.

The original returned activity list is saved as `output/latest_activities.json`,
relative to the project directory. Each successful run overwrites that file.
An empty list is saved if the account has no activities; fewer than three may be
returned if fewer exist. On failure, any previous JSON remains from the last run.

Second run, with the same OS user and home directory:

```bash
uv run python scripts/smoke_test.py --limit 3
```

Verify that it prints `Authenticated using saved session.`, asks for no
credentials or MFA, and retrieves/saves the activities again.

## Session storage and errors

The default session file is `~/.garmin-training-bridge/garmin_tokens.json`.
Set `GARMIN_BRIDGE_DATA_DIR` to the absolute path of an existing private
directory to use `$GARMIN_BRIDGE_DATA_DIR/garmin/garmin_tokens.json`. The Debian
service sets it to `/var/lib/garmin-training-bridge`. The token directory is
restricted to its owner (`0700`), and its files are restricted to its owner
(`0600`) before loading.
Symlinked token directories/files and files owned by another user are refused.
New output files also use private permissions. Output, token-like files, `.env`
files, virtual environments, and Python caches are ignored by Git.

The script makes at most one fresh credential login per invocation, uses only
the library's primary `mobile+cffi` strategy with one TLS fingerprint, and
disables configurable API retries. There is no credential retry loop or strategy
fallback. The dependency
can still refresh tokens and perform its own profile-loading/transport work.
After a rate limit or connection error, wait/check connectivity before running
again. After an authentication error, check your credentials/MFA and account
status. Network failures during session restoration stop the run when surfaced
by the dependency. Error messages omit raw exceptions and library logs to avoid
exposing authentication data. Failures exit nonzero; Ctrl-C exits with code 130.
If a cache keeps being rejected, move the dedicated token directory aside locally
before the next run to force a fresh session.

## Dependency decision and verification

Pinned **`garminconnect==0.3.20`**, a released PyPI version requiring Python 3.12+.
It uses the current native session format rather than the obsolete garth token
format. `curl_cffi` is included by this version's dependency requirements.
The script follows the upstream saved-session-first example and uses
`get_activities(start=0, limit=...)`, which returns activities newest first.
Its `client.dump()`, `client.skip_strategies`, and single-entry
`sso.MOBILE_IMPERSONATIONS` usage is specific to this pinned
version: explicit saving detects persistence failures, and strategy selection
prevents repeated credential attempts through alternate login strategies.

References inspected:

- [Current upstream README](https://github.com/cyberjunky/python-garminconnect/blob/master/README.md)
- [Current upstream authentication example](https://github.com/cyberjunky/python-garminconnect/blob/master/example.py)
- [Released 0.3.20 package](https://pypi.org/project/garminconnect/0.3.20/)
- [Upstream reference revision](https://github.com/cyberjunky/python-garminconnect/tree/82bc11073b597d20f8b080b7aeaac8d4cef4fc3e)
- [Upstream interactive demo](https://github.com/cyberjunky/python-garminconnect/blob/82bc11073b597d20f8b080b7aeaac8d4cef4fc3e/demo.py)
- [Upstream sleep and HRV response fixtures](https://github.com/cyberjunky/python-garminconnect/blob/82bc11073b597d20f8b080b7aeaac8d4cef4fc3e/tests/test_typed.py#L80-L123)

For the daily export, the installed 0.3.20 client uses
`get_sleep_data(date)` and `get_hrv_data(date)`, which return the decoded payloads.
The upstream tests cover HRV's HTTP 204 response for a date with no data.
[Upstream unit tests](https://github.com/cyberjunky/python-garminconnect/blob/82bc11073b597d20f8b080b7aeaac8d4cef4fc3e/tests/test_garmin_unit.py)

Installation and `--help` are checked without credentials. Offline checks with
synthetic data cover summaries, session selection, private file permissions,
error handling, and JSON export. Run the daily export in your local terminal to
validate the sleep and HRV results for your account.
