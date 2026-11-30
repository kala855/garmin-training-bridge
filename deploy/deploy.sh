#!/usr/bin/env bash
set -euo pipefail

install_dir=/opt/garmin-training-bridge
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
if (( EUID != 0 )) || [[ $(pwd -P) != "$install_dir/app" ]]; then
    printf 'Run as root using %s/app/deploy/deploy.sh.\n' "$install_dir" >&2
    exit 1
fi

umask 022
exec 9>"$install_dir/.deploy.lock"
flock --exclusive 9

export UV_PYTHON_INSTALL_DIR="$install_dir/python"
export UV_PROJECT_ENVIRONMENT="$install_dir/venv"
/usr/local/bin/uv sync --locked --extra mcp --no-dev --managed-python

systemctl restart garmin-training-bridge.service
