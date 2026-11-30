"""Read Garmin's intraday heart-rate series for a date or time window."""

import re
from argparse import ArgumentTypeError
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from garminconnect import GarminConnectConnectionError

from compact_report import number
from daily_report import TIMEZONE, calendar_date
from smoke_test import GARMIN_ERRORS, garmin_error

MAX_WINDOW_DATES = 3
TIMESTAMP_PATTERN = (
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}"
    r"(?::[0-9]{2}(?:\.[0-9]{1,6})?)?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])$"
)
UTC_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class HeartRateInputError(ValueError):
    """An invalid selection with a message safe to return to the client."""


def parse_timestamp(value: str) -> datetime:
    if isinstance(value, str) and re.fullmatch(TIMESTAMP_PATTERN, value):
        try:
            return datetime.fromisoformat(value).astimezone(UTC)
        except (ValueError, OverflowError):
            pass
    raise HeartRateInputError("Start and end must be ISO 8601 timestamps with explicit UTC offsets.")


def select_window(
    requested_date: str | None, start: str | None, end: str | None,
) -> tuple[datetime, datetime, range]:
    try:
        zone = ZoneInfo(TIMEZONE)
        if start is None and end is None:
            if requested_date is not None and not isinstance(requested_date, str):
                raise HeartRateInputError("Date must be a valid calendar date in YYYY-MM-DD format.")
            day = datetime.now(zone).date() if requested_date is None else calendar_date(requested_date)
            begin = datetime.combine(day, time.min, zone).astimezone(UTC)
            finish = datetime.combine(day + timedelta(days=1), time.min, zone).astimezone(UTC)
            return begin, finish, range(day.toordinal(), day.toordinal() + 1)

        if requested_date is not None or start is None or end is None:
            raise HeartRateInputError("Supply either a date or both start and end.")
        begin, finish = parse_timestamp(start), parse_timestamp(end)
        if begin >= finish:
            raise HeartRateInputError("End must be after start.")
        first = begin.astimezone(zone).date()
        last = (finish - timedelta(microseconds=1)).astimezone(zone).date()
        days = range(first.toordinal(), last.toordinal() + 1)
        if len(days) > MAX_WINDOW_DATES:
            raise HeartRateInputError(
                f"Heart-rate windows can touch at most {MAX_WINDOW_DATES} {TIMEZONE} calendar dates."
            )
        return begin, finish, days
    except ArgumentTypeError as error:
        raise HeartRateInputError(str(error)) from None
    except ZoneInfoNotFoundError:
        raise HeartRateInputError(f"Local timezone data for {TIMEZONE} is unavailable.") from None
    except OverflowError:
        raise HeartRateInputError("The heart-rate window is outside the supported calendar.") from None


def window_samples(payload, start: datetime, end: datetime) -> list[tuple[datetime, int | float | None]]:
    if payload is None:
        return []
    if not isinstance(payload, dict):
        raise ValueError("Invalid heart-rate response")
    values = payload.get("heartRateValues")
    if values is None:
        return []
    if not isinstance(values, list):
        raise ValueError("Invalid heart-rate series")

    samples = []
    for row in values:
        if not isinstance(row, (list, tuple)) or len(row) != 2 or type(row[0]) is not int:
            raise ValueError("Invalid heart-rate sample")
        timestamp = UTC_EPOCH + timedelta(milliseconds=row[0])
        if start <= timestamp < end:
            bpm = number(row[1])
            if row[1] is not None and bpm is None:
                raise ValueError("Invalid heart-rate value")
            samples.append((timestamp, bpm or None))
    return samples


def collect_heart_rates(api, start: datetime, end: datetime, days: range) -> dict:
    samples = {}
    statuses = {}
    stop_reason = None
    for ordinal in days:
        day = date.fromordinal(ordinal).isoformat()
        if stop_reason:
            statuses[day] = {"status": "skipped", "error": stop_reason}
            continue
        try:
            payload = api.get_heart_rates(day)
        except GARMIN_ERRORS as error:
            # garminconnect 0.3.20 raises this when Garmin returns JSON null.
            if type(error) is GarminConnectConnectionError and error.args == ("No heart rate data received",):
                statuses[day] = {"status": "unavailable"}
                continue
            code, _ = garmin_error(error)
            statuses[day] = {"status": "failed", "error": code}
            if code in ("authentication_failed", "rate_limited"):
                stop_reason = code
            continue

        if isinstance(payload, dict) and payload.get("calendarDate") not in (None, day):
            statuses[day] = {"status": "failed", "error": "date_mismatch"}
            continue
        try:
            readings = window_samples(payload, start, end)
        except (ValueError, OverflowError):
            statuses[day] = {"status": "failed", "error": "unexpected_response"}
            continue
        statuses[day] = {"status": "ok" if any(bpm is not None for _, bpm in readings) else "unavailable"}
        for timestamp, bpm in readings:
            if bpm is not None or timestamp not in samples:
                samples[timestamp] = bpm

    return {
        "timezone": TIMEZONE,
        "start": start.isoformat().replace("+00:00", "Z"),
        "end": end.isoformat().replace("+00:00", "Z"),
        "day_statuses": statuses,
        "samples": [
            {"timestamp": timestamp.isoformat().replace("+00:00", "Z"), "bpm": bpm}
            for timestamp, bpm in sorted(samples.items())
        ],
    }
