#!/usr/bin/env python3
"""Export the latest Garmin activities and one calendar day's sleep and HRV."""

import argparse
import logging
import os
import sys
from datetime import date, datetime
from getpass import GetPassWarning
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from compact_report import as_dict, build_compact_report, number
from smoke_test import (
    GARMIN_ERRORS,
    PROJECT_ROOT,
    SmokeTestError,
    authenticated_client,
    garmin_error,
    save_json,
)

TIMEZONE = "Europe/Madrid"


def calendar_date(value: str) -> date:
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() == value:
            return parsed
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("date must be a valid calendar date in YYYY-MM-DD format")


def positive_activity_id(value: str) -> int:
    try:
        if value.isascii() and value.isdecimal() and (parsed := int(value)) > 0:
            return parsed
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("activity ID must be a positive integer")


def summarize_sleep(sleep: dict) -> dict:
    overall = as_dict(as_dict(sleep.get("sleepScores")).get("overall"))
    duration = number(sleep.get("sleepTimeSeconds"), minimum=1)
    score = number(overall.get("value"), maximum=100)
    stages = {
        f"{stage}_seconds": number(sleep.get(f"{stage}SleepSeconds"))
        for stage in ("deep", "light", "rem", "awake")
    }
    # A date-only placeholder can contain zero durations without a recorded night.
    if not (duration or score or sleep.get("id") or any(stages.values())):
        score = None
        stages = dict.fromkeys(stages)
    return {"duration_seconds": duration, "score_points": score, "stages": stages}


def summarize_hrv(hrv: dict) -> dict:
    status = hrv.get("status")
    return {
        "overnight_average_ms": number(hrv.get("lastNightAvg")) or None,
        "status": status if isinstance(status, str) and status.strip() else None,
    }


def quiet_status(message: str, *, error: bool = False) -> None:
    pass


def print_status(message: str, *, error: bool = False) -> None:
    print(message, file=sys.stderr if error else sys.stdout)


def fetch_laps(api, activity_id: int, stop_reason: str | None, emit=quiet_status) -> dict:
    section = {"activity_id": activity_id, "status": "unavailable", "response": None}
    if stop_reason:
        emit("Laps: skipped after Garmin access failure")
        return section | {"status": "skipped", "error": stop_reason}
    try:
        response = api.get_activity_laps(activity_id)
    except GARMIN_ERRORS as error:
        code, message = garmin_error(error)
        if code == "request_failed":
            message = "Garmin lap request failed."
        emit(f"Laps: failed. {message}", error=True)
        return section | {"status": "failed", "error": code}

    section["response"] = response
    laps = as_dict(response).get("lapDTOs")
    if (response is not None and not isinstance(response, dict)) or (
        laps is not None and (
            not isinstance(laps, list) or any(not isinstance(lap, dict) for lap in laps)
        )
    ):
        emit("Laps: failed. Unexpected Garmin response.", error=True)
        return section | {"status": "failed", "error": "unexpected_response"}
    if laps:
        section["status"] = "ok"
        emit(f"Laps: ok ({len(laps)} retrieved)")
    else:
        emit("Laps: unavailable")
    return section


def collect_daily(
    api, requested_date: str, zone: ZoneInfo, *,
    activity_id: int | None = None, emit=quiet_status,
) -> dict:
    sections = {}
    summary = {"sleep": summarize_sleep({}), "hrv": summarize_hrv({})}
    stop_reason = None
    requests = (
        ("activities", lambda: api.get_activities(start=0, limit=3), None),
        ("sleep", lambda: api.get_sleep_data(requested_date), "dailySleepDTO"),
        ("hrv", lambda: api.get_hrv_data(requested_date), "hrvSummary"),
    )
    for name, fetch, summary_key in requests:
        label = "HRV" if name == "hrv" else name.capitalize()
        section = {"status": "unavailable", "response": None}
        sections[name] = section
        if stop_reason:
            section.update(status="skipped", error=stop_reason)
            emit(f"{label}: skipped after Garmin access failure")
            continue
        try:
            response = fetch()
        except GARMIN_ERRORS as error:
            code, message = garmin_error(error)
            section.update(status="failed", error=code)
            if code in ("rate_limited", "authentication_failed"):
                stop_reason = code
            else:
                message = "Garmin API request failed."
            emit(f"{label}: failed. {message}", error=True)
            continue

        section["response"] = response
        detail = as_dict(response).get(summary_key)
        if summary_key is None:
            valid = isinstance(response, list) and all(isinstance(item, dict) for item in response)
        else:
            valid = isinstance(response, dict) and (detail is None or isinstance(detail, dict))
        if response is not None and not valid:
            section.update(status="failed", error="unexpected_response")
            emit(f"{label}: failed. Unexpected Garmin response.", error=True)
            continue
        detail = as_dict(detail)
        returned_date = detail.get("calendarDate")
        if returned_date is not None and returned_date != requested_date:
            section.update(status="failed", error="date_mismatch")
            emit(f"{label}: failed. Garmin returned a different calendar date.", error=True)
            continue

        if name == "activities":
            available = bool(response)
        elif name == "sleep":
            values = summary["sleep"] = summarize_sleep(detail)
            measurements = (values["duration_seconds"], values["score_points"], *values["stages"].values())
            available = any(value is not None for value in measurements) or bool(
                as_dict(response).get("sleepLevels")
            )
        else:
            values = summary["hrv"] = summarize_hrv(detail)
            available = (
                any(value is not None for value in values.values())
                or number(detail.get("weeklyAvg")) is not None
                or bool(as_dict(response).get("hrvReadings"))
            )
        if available:
            section["status"] = "ok"
        count = f" ({len(response)} retrieved)" if name == "activities" and available else ""
        emit(f"{label}: {section['status']}{count}")

    retrieved_at = datetime.now(zone).isoformat(timespec="seconds")
    if activity_id is not None:
        sections["laps"] = fetch_laps(api, activity_id, stop_reason, emit)
    return {
        "requested_date": requested_date,
        "timezone": zone.key,
        "retrieved_at": retrieved_at,
        **sections,
        "summary": summary,
    }


def export_daily(
    api, requested_date: str, zone: ZoneInfo, *,
    compact: bool = False, activity_id: int | None = None,
) -> int:
    report = collect_daily(api, requested_date, zone, activity_id=activity_id, emit=print_status)
    names = ("activities", "sleep", "hrv", "laps")
    statuses = {report[name]["status"] for name in names if name in report}

    if statuses & {"ok", "unavailable"}:
        output = PROJECT_ROOT / "output" / f"daily_{requested_date}.json"
        save_json(output, report)
        print(f"Saved {output}")
        if compact:
            compact_output = output.with_stem(f"{output.stem}_compact")
            save_json(compact_output, build_compact_report(report))
            print(f"Saved {compact_output}")
    return int("failed" in statuses)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--date", type=calendar_date, metavar="YYYY-MM-DD",
        help=f"calendar date for sleep and HRV (default: today in {TIMEZONE})",
    )
    parser.add_argument("--compact", action="store_true", help="also write a shareable compact JSON report")
    parser.add_argument(
        "--activity-id", type=positive_activity_id, metavar="ID",
        help="also retrieve individual laps for this Garmin activity ID",
    )
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    if os.name != "posix":
        print("Error: this export requires POSIX file permissions (Linux/macOS).", file=sys.stderr)
        return 1
    os.umask(0o077)
    try:
        zone = ZoneInfo(TIMEZONE)
        requested = args.date or datetime.now(zone).date()
        api = authenticated_client()
        return export_daily(api, requested.isoformat(), zone, compact=args.compact, activity_id=args.activity_id)
    except ZoneInfoNotFoundError:
        message = f"Local timezone data for {TIMEZONE} is unavailable."
    except GARMIN_ERRORS as error:
        _, message = garmin_error(error)
    except (GetPassWarning, EOFError):
        message = "Secure credential input is unavailable. Run in your local interactive terminal."
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 130
    except OSError:
        message = "Could not access local token/output files. Check ownership, permissions, and free space."
    except SmokeTestError as error:
        message = str(error)
    except Exception:
        message = "Unexpected failure. Check the pinned installation with uv sync --locked before retrying."
    print(f"Error: {message}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
