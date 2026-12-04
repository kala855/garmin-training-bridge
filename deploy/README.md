# Deploy on an IONOS VPS S+ running Debian

## DNS and Auth0

Point your hostname's DNS `A` record at the VPS public IPv4 address. Add an
`AAAA` record if you have working public IPv6 on the VPS. Allow inbound TCP
80 and 443 in the IONOS Cloud Panel and any host firewall, and keep SSH access.
Caddy obtains and renews the TLS certificate. The bridge listens on
`127.0.0.1:8000`. [IONOS VPS setup](https://www.ionos.com/help/server-cloud-infrastructure/first-steps-vps/vps-getting-started/) ·
[Caddy automatic HTTPS](https://caddyserver.com/docs/automatic-https)

Use `https://garmin.example.com/mcp` with your hostname as the Auth0 API
Identifier and the ChatGPT MCP URL. For a new API, select RS256 and the RFC 9068
access token profile. Enable Dynamic Client Registration and the Resource
Parameter Compatibility Profile in the tenant. Grant the ChatGPT client
`read:training-report` and use the owner's exact Auth0 `user_id` and the issuer
URL with its trailing slash. [Auth0 tenant setup](../README.md#auth0-setup) ·
[Live client and scope setup](../README.md#live-garmin-connect-over-http)

To enable workout uploads and device sends, grant `write:workouts` to the
approved clients and users following the
[workout permission setup](../README.md#send-a-running-workout-to-a-paired-device).

## Install the files and configure the VPS

From the repository root on your workstation, replace the example IP with the
VPS address. This copies the application files from your working tree, including
new deployment files, and opens the VPS shell.

```bash
VPS='root@203.0.113.10'
(
    set -euo pipefail
    git ls-files -z --cached --others --exclude-standard -- \
        .python-version README.md pyproject.toml uv.lock scripts tests deploy |
        tar --null -T - -czf - |
        ssh "$VPS" 'umask 022
            install -d -m 0755 /opt/garmin-training-bridge/app &&
            tar --no-same-owner --no-same-permissions -xzf - -C /opt/garmin-training-bridge/app'
) && ssh "$VPS"
```

On the VPS as root, replace the three example Auth0 and hostname values before
running the block. The install uses Debian's `caddy` package and installs `uv`
in `/usr/local/bin`. [Debian Caddy package](https://packages.debian.org/en/caddy) ·
[uv installer options](https://docs.astral.sh/uv/reference/installer/)

```bash
set -euo pipefail
GARMIN_HOST='garmin.example.com'
AUTH0_ISSUER='https://your-tenant.eu.auth0.com/'
AUTH0_OWNER_SUB='auth0|YOUR-USER-ID'

apt-get update
apt-get install -y ca-certificates caddy curl iproute2 jq tzdata
curl -fsSL https://astral.sh/uv/install.sh | env UV_UNMANAGED_INSTALL=/usr/local/bin sh

id -u garmin-bridge >/dev/null 2>&1 || useradd --system --user-group \
    --home-dir /var/lib/garmin-training-bridge --no-create-home \
    --shell /usr/sbin/nologin garmin-bridge
install -d -m 0700 /etc/garmin-training-bridge
install -d -m 0700 -o garmin-bridge -g garmin-bridge \
    /var/lib/garmin-training-bridge /var/lib/garmin-training-bridge/garmin

cd /opt/garmin-training-bridge/app
install -m 0644 deploy/garmin-training-bridge.service /etc/systemd/system/
install -m 0600 /dev/null /etc/garmin-training-bridge/live.env
cat > /etc/garmin-training-bridge/live.env <<EOF
GARMIN_DEMO_RESOURCE_URL=https://${GARMIN_HOST}/mcp
GARMIN_DEMO_AUTH0_ISSUER=${AUTH0_ISSUER}
GARMIN_DEMO_OWNER_SUB=${AUTH0_OWNER_SUB}
EOF
sed "s/garmin\.example\.com/$GARMIN_HOST/" deploy/Caddyfile > /etc/caddy/Caddyfile
chmod 0644 /etc/caddy/Caddyfile
runuser -u caddy -- caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
systemctl daemon-reload
```

## Migrate the Garmin session

The current session file is `~/.garmin-training-bridge/garmin_tokens.json` on the
workstation. In a second workstation terminal, set `VPS` again and copy it over
SSH before starting the service. The VPS file belongs to `garmin-bridge` with
mode `0600`. The transfer replaces it only after the upload succeeds.

```bash
VPS='root@203.0.113.10'
ssh "$VPS" '
    set -eu
    directory=/var/lib/garmin-training-bridge/garmin
    incoming=$(mktemp "$directory/.garmin-session.XXXXXX")
    trap "rm -f -- \"$incoming\"" EXIT
    cat > "$incoming"
    if ! jq -es "length == 1 and (.[0] | type == \"object\")" "$incoming" >/dev/null 2>&1; then
        printf "Incomplete or invalid Garmin session file.\n" >&2
        exit 1
    fi
    chmod 0600 "$incoming"
    chown garmin-bridge:garmin-bridge "$incoming"
    mv -T -- "$incoming" "$directory/garmin_tokens.json"
' < "$HOME/.garmin-training-bridge/garmin_tokens.json"
```

Keep the workstation copy until an authenticated tool call succeeds. To replace
an expired session later, stop `garmin-training-bridge.service` on the VPS, run
`uv run --locked --extra mcp python scripts/smoke_test.py --limit 1` in your
workstation terminal, repeat the transfer, then start the VPS service again.

`/var/lib/garmin-training-bridge` is the service's private persistent data
directory (`0700`), configured through `GARMIN_BRIDGE_DATA_DIR`. The owner's
Garmin session lives under its `garmin/` subdirectory. Use
`$GARMIN_BRIDGE_DATA_DIR/apple-health.sqlite3` for future Apple Health storage so
the database and its SQLite sidecar files stay in the same private directory.

### Invite one friend to the live MCP

#### Approve the Auth0 user

1. Have your friend add the existing HTTPS `/mcp` URL in their ChatGPT account
   with **OAuth**, **Dynamic Client Registration**, and **Default scopes** set
   to `read:training-report`. They sign in on the hosted Auth0 page using a
   login connection enabled for the application. If signup is disabled,
   provision their Auth0 identity first.
2. In Auth0 **Monitoring → Logs**, open the login or authorization event from
   your friend's connection attempt and record the `client_id`. Match it to
   **Client ID** under **Applications → Applications**. Confirm the exact
   `user_id` in **User Management → Users**, including its provider prefix and
   capitalization.
   [Auth0 tenant logs](https://auth0.com/docs/deploy-monitor/logs/view-log-events) ·
   [Auth0 login event fields](https://support.auth0.com/center/s/article/troubleshooting-auth0-log-type-feacft-after-the-success-login-log)
3. If the OAuth client needs the live scope, open the API with the existing
   HTTPS `/mcp` Identifier in **Applications → APIs**. Under **Application
   Access → Edit → User-Delegated Access → Grant Access**, grant
   `read:training-report` only to the client you identified. The per-client
   editor uses the API's **Settings → Application Access Policy →
   User-Delegated Access → Per-app authorization**. If API RBAC is enabled,
   open your friend's profile and use **Permissions → Assign Permissions** to
   assign `read:training-report` for the same API. Have your friend reauthorize
   their ChatGPT connection to get a fresh access token with the scope.
   [Auth0 per-application access](https://auth0.com/blog/developers-guide-api-access-policies-auth0/) ·
   [Auth0 user permissions](https://auth0.com/docs/manage-users/access-control/configure-core-rbac/rbac-users/assign-permissions-to-users)
4. Confirm the exact ID against the successful Auth0 sign-in event. Before
   approval, verify that the bridge returns HTTP 401 to the friend's MCP
   request. As the operator, set the following line in
   `/etc/garmin-training-bridge/live.env` and run
   `systemctl restart garmin-training-bridge.service` on the VPS.

   ```ini
   GARMIN_LIVE_INVITED_SUBJECTS='["auth0|FRIEND-USER-ID"]'
   ```

5. Have the friend retry or finish authorizing the connection. Before putting
   a Garmin session on the server, ask them to call
   `get_daily_training_report` with `{}`. Expect a message asking them to
   contact the bridge administrator. HTTP 403 at this stage means the token
   lacks `read:training-report`. Have the owner call the same tool from their
   own connection and verify their Garmin report.

#### Provision the Garmin session

Your friend runs this from their own checkout in an interactive terminal on
their workstation. They enter their Garmin email, password, and any MFA code
on that terminal.

```bash
FRIEND_GARMIN_DATA_DIR="$(mktemp -d)"
GARMIN_BRIDGE_DATA_DIR="$FRIEND_GARMIN_DATA_DIR" \
    uv run --locked --extra mcp python scripts/smoke_test.py --limit 1
```

Repeat the `uv run` command with the same data directory and check that it prints
`Authenticated using saved session.` Use the file at
`$FRIEND_GARMIN_DATA_DIR/garmin/garmin_tokens.json`. Treat it as a password.
If the operator needs to stage the file on another workstation, use a
private SSH file transfer and keep the staging file at mode `0600`.

The operator runs the following from Bash on a Linux workstation with the
session file. Use the exact Auth0 ID approved above. The SHA-256 input is the
ID in UTF-8, without a trailing newline. The upload stages the file privately
alongside the invitee's directory while the service runs. The pinned Garmin
client uses `di_token` to restore the session and `di_refresh_token` and
`di_client_id` to refresh it. The command checks all three fields before
stopping the service for the atomic replacement. If a later step fails, the
command attempts to bring the previously running service back up and returns
the original error status.

```bash
VPS='root@203.0.113.10'
INVITED_SUB='auth0|FRIEND-USER-ID'
SESSION_FILE='/private/path/to/garmin_tokens.json'
(
    set -euo pipefail
    test -s "$SESSION_FILE"
    read -r INVITED_HASH _ < <(printf '%s' "$INVITED_SUB" | sha256sum)
    [[ "$INVITED_HASH" =~ ^[0-9a-f]{64}$ ]]
    ssh "$VPS" "
set -eu
account_hash=$INVITED_HASH
$(cat <<'REMOTE'
base=/var/lib/garmin-training-bridge
service=garmin-training-bridge.service
bridge_python=/opt/garmin-training-bridge/venv/bin/python
users="$base/garmin-users"
directory="$users/$account_hash"
target="$directory/garmin_tokens.json"
for path in "$base" "$users" "$directory" "$target"; do
    if [ -L "$path" ]; then
        printf 'The Garmin session path contains a symlink.\n' >&2
        exit 1
    fi
done

umask 077
install -d -m 0700 -o garmin-bridge -g garmin-bridge "$users"
incoming=$(mktemp "$users/.garmin-session.XXXXXX")
restart_on_exit=false
cleanup() {
    status=$?
    if [ "$restart_on_exit" = true ]; then
        systemctl start "$service" || printf 'Could not bring the Garmin bridge back up.\n' >&2
    fi
    rm -f -- "$incoming" || true
    exit "$status"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

cat > "$incoming"
if ! jq -es '
    length == 1 and (
        .[0] | type == "object" and (
            [.di_token, .di_refresh_token, .di_client_id]
            | all(type == "string" and length > 0 and (test("[[:space:][:cntrl:]]") | not))
        )
    )
' "$incoming" >/dev/null 2>&1; then
    printf 'Incomplete or invalid Garmin session file.\n' >&2
    exit 1
fi

test -x "$bridge_python"
install -d -m 0700 -o garmin-bridge -g garmin-bridge "$directory"
staging_device=$(stat -c %d -- "$incoming")
account_device=$(stat -c %d -- "$directory")
if [ "$staging_device" != "$account_device" ]; then
    printf 'The staging file and invitee directory must be on the same filesystem.\n' >&2
    exit 1
fi
chown garmin-bridge:garmin-bridge "$incoming"

if systemctl is-active --quiet "$service"; then
    restart_on_exit=true
fi
systemctl stop "$service"
"$bridge_python" -c 'import os, sys; os.replace(sys.argv[1], sys.argv[2])' "$incoming" "$target"
systemctl restart "$service"
systemctl is-active "$service"
restart_on_exit=false
stat -c '%a %U:%G %n' "$base" "$users" "$directory" "$target"
REMOTE
)" < "$SESSION_FILE"
)
```

Expect mode `0700` on the directories and `0600` on the file, all owned by
`garmin-bridge`. The session path is
`$GARMIN_BRIDGE_DATA_DIR/garmin-users/<sha256-of-exact-sub>/garmin_tokens.json`.
Have the friend and owner each call `get_daily_training_report` with `{}` in
their own ChatGPT connections. Each should see `data_source: garmin_connect`
and recent activities from their own Garmin account. Remove staging copies
after verification. To renew the session, repeat this section with a fresh
session from the friend's workstation.

#### Revoke access

Remove the friend's exact ID from `GARMIN_LIVE_INVITED_SUBJECTS` and restart
`garmin-training-bridge.service`. Set the list to `[]` when the pilot is over.
The friend's next request receives HTTP 401 even if their access token is
still valid. Confirm this and verify the owner's report. On the VPS, remove
the token file from the revoked user's hashed directory. Remove the friend's
pilot-only Auth0 permission and any pilot-only client grant, and have them
disconnect the plugin. Retain Auth0 grants used by the owner's connection.

## Start and verify the deployment

In the VPS root shell, run the deploy script and enable both services at boot.
The script installs the locked MCP dependencies and a managed Python from
`.python-version` under `/opt/garmin-training-bridge` before restarting the app.

```bash
/opt/garmin-training-bridge/app/deploy/deploy.sh
systemctl enable garmin-training-bridge.service caddy.service
systemctl reload-or-restart caddy.service

systemctl is-enabled garmin-training-bridge.service caddy.service
systemctl is-active garmin-training-bridge.service caddy.service
ss -ltn 'sport = :8000'
stat -c '%a %U:%G %n' /var/lib/garmin-training-bridge{,/garmin,/garmin/garmin_tokens.json}
curl -fsS --retry 10 --retry-connrefused --retry-delay 1 \
    http://127.0.0.1:8000/.well-known/oauth-protected-resource/mcp | jq .
```

Expect both services to be `enabled` and `active`, a listener on
`127.0.0.1:8000`, and modes `700`, `700`, and `600` for the three paths owned by
`garmin-bridge`. Wait for DNS propagation and Caddy's certificate, then run
these commands in a workstation terminal with `curl` and `jq`. The metadata
check should print `true`.
The POST should return HTTP `401` and a `WWW-Authenticate` header pointing to
the public HTTPS metadata URL.

```bash
GARMIN_HOST='garmin.example.com'
AUTH0_ISSUER='https://your-tenant.eu.auth0.com/'
curl -fsS "https://$GARMIN_HOST/.well-known/oauth-protected-resource/mcp" |
    jq -e --arg resource "https://$GARMIN_HOST/mcp" --arg issuer "$AUTH0_ISSUER" \
        '.resource == $resource and .authorization_servers == [$issuer] and .scopes_supported == ["read:training-report", "write:workouts"]'
curl -sS -D - -o /dev/null \
    -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
    --data '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' "https://$GARMIN_HOST/mcp"
```

For the authenticated check, connect ChatGPT to the HTTPS `/mcp` URL, sign in
as the Auth0 owner, and call `get_daily_training_report` with `{}`. Check that
the result contains `data_source: garmin_connect`. Repeat after a service
restart to verify the migrated session persists. [Live client setup](../README.md#live-garmin-connect-over-http)

For workout delivery, use a test workout and an authorized user with both live
scopes. Verify the saved workout and interval targets in Garmin Connect, then
sync the selected watch and check its Workout Library. Use a read-only token
to verify that the same tool call returns an authorization error.

For updates, repeat the source copy and rerun `deploy.sh` on the VPS. If the
unit changed, reinstall it and run `systemctl daemon-reload` before deploying.
For startup or TLS errors, run
`journalctl -u garmin-training-bridge.service -u caddy.service -n 60 --no-pager`
on the VPS.
