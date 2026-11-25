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
from pathlib import Path

from garminconnect import (
    Garmin,
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectTooManyRequestsError,
)
from garminconnect.client import sso

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TOKEN_DIRECTORY = Path.home() / ".garmin-training-bridge"
OUTPUT_FILE = PROJECT_ROOT / "output" / "latest_activities.json"


class SmokeTestError(Exception):
    """An error with a message safe to show in the terminal."""


def secure_token_directory() -> None:
    """Enforce owner-only POSIX permissions before any tokens are read."""
    if TOKEN_DIRECTORY.is_symlink():
        raise SmokeTestError("The token directory must not be a symbolic link.")
    TOKEN_DIRECTORY.mkdir(mode=0o700, exist_ok=True)
    if TOKEN_DIRECTORY.stat().st_uid != os.getuid():
        raise SmokeTestError("The token directory must be owned by your user.")
    TOKEN_DIRECTORY.chmod(0o700)
    for path in TOKEN_DIRECTORY.iterdir():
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


def authenticate() -> Garmin:
    api = new_client()
    try:
        api.login(str(TOKEN_DIRECTORY))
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
        api.login(str(TOKEN_DIRECTORY))
    finally:
        api.password = None
    print("Authenticated using local credentials.")
    return api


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
        secure_token_directory()
        api = authenticate()
        # login() suppresses save failures; explicitly persist so failures are visible.
        api.client.dump(str(TOKEN_DIRECTORY))
        secure_token_directory()
        activities = api.get_activities(start=0, limit=args.limit)
        if not isinstance(activities, list) or any(not isinstance(a, dict) for a in activities):
            raise SmokeTestError("Garmin returned an unexpected activity response; no output saved.")
        # Requests are read-only; retain the original returned objects and their order.
        OUTPUT_FILE.parent.mkdir(mode=0o700, exist_ok=True)
        if OUTPUT_FILE.is_symlink():
            raise SmokeTestError("The output file must not be a symbolic link.")
        if OUTPUT_FILE.exists():
            OUTPUT_FILE.chmod(0o600)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=OUTPUT_FILE.parent, delete=False,
        ) as output:
            temporary = Path(output.name)
            try:
                json.dump(activities, output, indent=2)
                output.write("\n")
                output.close()
                temporary.replace(OUTPUT_FILE)
            finally:
                temporary.unlink(missing_ok=True)
        for activity in activities:
            print(summary(activity))
        print(f"Saved {len(activities)} activities to {OUTPUT_FILE}")
        if not activities:
            print("Garmin returned no activities for this account.")
        return 0
    except (
        GarminConnectAuthenticationError,
        GarminConnectConnectionError,
        GarminConnectTooManyRequestsError,
    ) as error:
        try:
            check_restore_error(error)
        except GarminConnectTooManyRequestsError:
            message = "Garmin rate limited or blocked access (HTTP 429/427). Wait before running again."
        except GarminConnectConnectionError:
            message = "Could not connect to Garmin. Check your network and Garmin service status before retrying."
        else:
            message = "Authentication failed. Check credentials/MFA and Garmin account status before retrying."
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
