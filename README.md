# garmin-training-bridge

A small, read-only smoke test: authenticate to Garmin Connect and retrieve your
three latest activities. No server, database, scheduler, dashboard, or AI integration.
The upstream `python-garminconnect` clone is only a reference; this application
installs its own released dependency from PyPI.

## Setup (Linux/macOS, Python 3.12+ and uv)

From the existing upstream clone:

```bash
cd ../garmin-training-bridge
uv sync --locked
uv run python scripts/smoke_test.py --help
```

The project selects Python 3.12 through `.python-version`; uv can download it if
needed. Install uv first if missing, using the [official uv instructions](https://docs.astral.sh/uv/getting-started/installation/).
`uv.lock` records all resolved dependencies and must remain committed. Use
`uv sync --locked` for reproducible installation.

## Run twice in your local terminal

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
credentials or MFA, and retrieves/saves the activities again. Authentication and
saved-session reuse are verified only after these local runs succeed.

## Session storage and errors

Tokens live only in `~/.garmin-training-bridge/garmin_tokens.json`, outside this
repository. The directory is restricted to your user (`0700`); its files are
restricted to your user (`0600`), including existing files before loading.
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

Installation and `--help` are checked without credentials. Offline checks with
synthetic data cover summaries, session selection, private file permissions,
error handling, and JSON export. These checks do **not** verify account access,
Garmin's current acceptance of this login strategy, MFA delivery, real activity
retrieval, or real saved-session reuse. Run the two commands above locally to
verify those. This test only reads Garmin data; it does not modify activities.
