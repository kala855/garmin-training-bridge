#!/usr/bin/env python3
"""Restore a Garmin session or log in locally, then read the latest activities."""

import argparse
import json
import logging
import math
import os
import stat
import sys
import tempfile
import warnings
from getpass import GetPassWarning, getpass
from hashlib import sha256
from pathlib import Path

from garminconnect import (
    Garmin,
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectTooManyRequestsError,
)
from garminconnect.client import sso

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if data_directory := os.getenv("GARMIN_BRIDGE_DATA_DIR"):
    TOKEN_DIRECTORY = Path(data_directory) / "garmin"
else:
    TOKEN_DIRECTORY = Path.home() / ".garmin-training-bridge"
OUTPUT_FILE = PROJECT_ROOT / "output" / "latest_activities.json"
GARMIN_ERRORS = (
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectTooManyRequestsError,
)


class SmokeTestError(Exception):
    """An error with a message safe to show in the terminal."""


def invited_token_directory(subject: str) -> Path:
    account = sha256(subject.encode("utf-8")).hexdigest()
    return Path(os.environ.get("GARMIN_BRIDGE_DATA_DIR", "")) / "garmin-users" / account


def validate_invited_token_store(token_directory: Path) -> None:
    """Require a provisioned private store before calling the saved-session loader."""
    if not token_directory.is_absolute():
        raise SmokeTestError("Set GARMIN_BRIDGE_DATA_DIR to an absolute path.")
    owner = os.geteuid()
    users_directory = token_directory.parent
    for directory in (users_directory.parent, users_directory, token_directory):
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != owner or stat.S_IMODE(info.st_mode) != 0o700:
            raise SmokeTestError("Expected private, service-owned Garmin session directories.")

    info = (token_directory / "garmin_tokens.json").lstat()
    if (
        not stat.S_ISREG(info.st_mode) or info.st_uid != owner
        or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
    ):
        raise SmokeTestError("Expected a private, service-owned Garmin session file.")


def secure_token_directory(token_directory: Path) -> None:
    """Enforce owner-only POSIX permissions before any tokens are read."""
    if not token_directory.is_absolute():
        raise SmokeTestError("Set GARMIN_BRIDGE_DATA_DIR to an absolute path.")
    if token_directory.is_symlink():
        raise SmokeTestError("The token directory must not be a symbolic link.")
    token_directory.mkdir(mode=0o700, exist_ok=True)
    if token_directory.stat().st_uid != os.getuid():
        raise SmokeTestError("The token directory must be owned by your user.")
    token_directory.chmod(0o700)
    for path in token_directory.iterdir():
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise SmokeTestError("The token directory must contain only your regular files.")
        path.chmod(0o600)


def secret(prompt: str) -> str:
    # Refuse getpass's fallback to echoed input on terminals without echo control.
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        value = getpass(prompt)
    if not value:
        raise SmokeTestError("Empty password or MFA code; stopped without retrying.")
    return value


def new_client(**kwargs) -> Garmin:
    api = Garmin(retry_attempts=0, **kwargs)
    # 0.3.20 otherwise cascades through five strategies, even after HTTP 429.
    # Keep only the primary browser-impersonating mobile strategy for this test.
    api.client.skip_strategies = {
        "mobile+requests", "widget+cffi", "portal+cffi", "portal+requests"
    }
    # The selected strategy also rotates TLS fingerprints after failures.
    # Limit that version-specific list to one, so credentials are submitted once.
    sso.MOBILE_IMPERSONATIONS = sso.MOBILE_IMPERSONATIONS[:1]
    return api


def check_restore_error(error: Exception) -> None:
    """Do not turn a wrapped network/rate-limit failure into a fresh login."""
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, GarminConnectTooManyRequestsError):
            raise error
        if isinstance(error, GarminConnectConnectionError):
            status = getattr(getattr(error, "response", None), "status_code", None)
            if status in (427, 429):
                raise GarminConnectTooManyRequestsError() from None
            if status not in (401, 403):
                raise error
        error = error.__cause__ or error.__context__


def restore_saved_session(token_directory: Path) -> Garmin:
    """Restore the token store without credentials or terminal input."""
    api = new_client()
    api.login(str(token_directory))
    return api


def authenticate(token_directory: Path) -> Garmin:
    try:
        api = restore_saved_session(token_directory)
    except GarminConnectAuthenticationError as error:
        check_restore_error(error)
        print("No usable saved session; local login is required.")
    else:
        print("Authenticated using saved session.")
        return api

    if not sys.stdin.isatty():
        raise SmokeTestError("Run in your local interactive terminal to enter credentials.")
    email = input("Garmin email: ").strip()
    if not email:
        raise SmokeTestError("Email is required; stopped without attempting login.")
    password = secret("Garmin password: ")
    api = new_client(
        email=email,
        password=password,
        prompt_mfa=lambda: secret("Garmin MFA code: ").strip(),
    )
    del password
    try:
        api.login(str(token_directory))
    finally:
        api.password = None
    print("Authenticated using local credentials.")
    return api


def authenticated_client(*, interactive: bool = True, token_directory: Path | None = None) -> Garmin:
    token_directory = TOKEN_DIRECTORY if token_directory is None else token_directory
    secure_token_directory(token_directory)
    api = authenticate(token_directory) if interactive else restore_saved_session(token_directory)
    # login() suppresses save failures; explicitly persist so failures are visible.
    api.client.dump(str(token_directory))
    secure_token_directory(token_directory)
    return api


def garmin_error(error: Exception) -> tuple[str, str]:
    try:
        check_restore_error(error)
    except GarminConnectTooManyRequestsError:
        return "rate_limited", "Garmin rate limited or blocked access (HTTP 429/427). Wait before running again."
    except GarminConnectConnectionError:
        return "request_failed", "Could not connect to Garmin. Check your network and Garmin service status before retrying."
    return "authentication_failed", "Authentication failed. Check credentials/MFA and Garmin account status before retrying."


def save_json(path: Path, data) -> None:
    path.parent.mkdir(mode=0o700, exist_ok=True)
    if path.is_symlink():
        raise SmokeTestError("The output file must not be a symbolic link.")
    if path.exists():
        path.chmod(0o600)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False,
    ) as output:
        temporary = Path(output.name)
        try:
            json.dump(data, output, indent=2)
            output.write("\n")
            output.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def text(value) -> str:
    if value is None or value == "":
        return "unavailable"
    # Keep each summary on one terminal line, including unusual activity names.
    return " ".join(str(value).split()) or "unavailable"


def measurement(value, unit: str, divisor: float = 1) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "unavailable"
    if not math.isfinite(value) or value < 0:
        return "unavailable"
    return f"{value / divisor:.1f} {unit}"


def summary(activity: dict) -> str:
    activity_type = activity.get("activityType")
    if isinstance(activity_type, dict):
        activity_type = activity_type.get("typeKey")
    return " | ".join((
        f"ID: {text(activity.get('activityId'))}",
        f"Name: {text(activity.get('activityName'))}",
        f"Type: {text(activity_type)}",
        f"Local date/time: {text(activity.get('startTimeLocal'))}",
        f"Duration: {measurement(activity.get('duration'), 's')}",
        f"Distance: {measurement(activity.get('distance'), 'km', 1000)}",
        f"Average HR: {measurement(activity.get('averageHR'), 'bpm')}",
    ))


def activity_limit(value: str) -> int:
    try:
        limit = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("limit must be an integer from 1 to 1000") from None
    if not 1 <= limit <= 1000:
        raise argparse.ArgumentTypeError("limit must be an integer from 1 to 1000")
    return limit


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--limit", type=activity_limit, default=3,
        help="number of latest activities to fetch (1-1000; default: 3)",
    )
    args = parser.parse_args()
    # Library diagnostics can include server payloads. Show only our safe messages.
    logging.disable(logging.CRITICAL)
    if os.name != "posix":
        print("Error: this smoke test requires POSIX file permissions (Linux/macOS).", file=sys.stderr)
        return 1
    os.umask(0o077)
    try:
        api = authenticated_client()
        activities = api.get_activities(start=0, limit=args.limit)
        if not isinstance(activities, list) or any(not isinstance(a, dict) for a in activities):
            raise SmokeTestError("Garmin returned an unexpected activity response; no output saved.")
        # Requests are read-only; retain the original returned objects and their order.
        save_json(OUTPUT_FILE, activities)
        for activity in activities:
            print(summary(activity))
        print(f"Saved {len(activities)} activities to {OUTPUT_FILE}")
        if not activities:
            print("Garmin returned no activities for this account.")
        return 0
    except GARMIN_ERRORS as error:
        _, message = garmin_error(error)
    except (GetPassWarning, EOFError):
        message = "Secure credential input is unavailable. Run in your local interactive terminal."
    except KeyboardInterrupt:
        print("\nCancelled; no login retry.", file=sys.stderr)
        return 130
    except OSError:
        message = "Could not access local token/output files. Check ownership, permissions, and free space."
    except SmokeTestError as error:
        message = str(error)
    except Exception:
        # Do not expose raw exception text, response bodies, credentials or tokens.
        message = "Unexpected failure. Check the pinned installation with uv sync --locked before retrying."
    print(f"Error: {message} Stopped; no login retry loop.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
