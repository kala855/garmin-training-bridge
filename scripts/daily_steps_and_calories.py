"""Read Garmin's daily totals and calories for workouts on the selected date."""

from datetime import datetime

from garminconnect import GarminConnectConnectionError
from garminconnect.api._common import MAX_PAGINATED_REQUESTS

from compact_report import activity_id, as_dict, number, text
from daily_report import TIMEZONE
from smoke_test import GARMIN_ERRORS, garmin_error

DAILY_FIELDS = {
    "total_steps": "totalSteps",
    "total_calories_kcal": "totalKilocalories",
    "active_calories_kcal": "activeKilocalories",
    "bmr_calories_kcal": "bmrKilocalories",
}
WORKOUT_PAGE_SIZE = 20


def fetch_daily_totals(api, requested_date: str) -> tuple[dict, dict]:
    missing = dict.fromkeys(DAILY_FIELDS)
    try:
        stats = api.get_stats(requested_date)
    except GARMIN_ERRORS as error:
        # garminconnect 0.3.20 raises this when Garmin returns an empty summary.
        if type(error) is GarminConnectConnectionError and error.args == ("No data received from server",):
            return missing, {"status": "unavailable"}
        code, _ = garmin_error(error)
        return missing, {"status": "failed", "error": code}
    except AttributeError:
        # The pinned summary method reads fields from the response before returning it.
        return missing, {"status": "failed", "error": "unexpected_response"}

    if stats is not None and not isinstance(stats, dict):
        return missing, {"status": "failed", "error": "unexpected_response"}
    stats = as_dict(stats)
    if stats.get("calendarDate") not in (None, requested_date):
        return missing, {"status": "failed", "error": "date_mismatch"}
    totals = {key: number(stats.get(field)) for key, field in DAILY_FIELDS.items()}
    status = "ok" if any(value is not None for value in totals.values()) else "unavailable"
    return totals, {"status": status}


def fetch_workouts(api, requested_date: str) -> tuple[list[dict] | None, int | float | None, dict]:
    workouts = []
    unverified_dates = False
    # Read each page before the pinned client's get_activities_by_date can collapse falsey responses.
    for page in range(MAX_PAGINATED_REQUESTS):
        try:
            activities = api.connectapi(api.garmin_connect_activities, params={
                "startDate": requested_date,
                "endDate": requested_date,
                "start": str(page * WORKOUT_PAGE_SIZE),
                "limit": str(WORKOUT_PAGE_SIZE),
            })
        except GARMIN_ERRORS as error:
            code, _ = garmin_error(error)
            return workouts or None, None, {"status": "failed", "error": code}

        if activities is None:
            if page == 0:
                return None, None, {"status": "unavailable"}
            return workouts or None, None, {"status": "failed", "error": "missing_page"}
        if not isinstance(activities, list):
            return workouts or None, None, {"status": "failed", "error": "unexpected_response"}
        if not activities:
            break

        for activity in activities:
            activity = as_dict(activity)
            try:
                activity_date = datetime.fromisoformat(activity.get("startTimeLocal")).date().isoformat()
            except (TypeError, ValueError):
                unverified_dates = True
                continue
            if activity_date == requested_date:
                workouts.append({
                    "activity_id": activity_id(activity.get("activityId")),
                    "name": text(activity.get("activityName")),
                    "calories_kcal": number(activity.get("calories")),
                })
    else:
        return workouts or None, None, {"status": "failed", "error": "pagination_limit"}

    if unverified_dates:
        return workouts, None, {"status": "failed", "error": "unexpected_response"}
    calories = [workout["calories_kcal"] for workout in workouts]
    subtotal = number(sum(calories)) if all(value is not None for value in calories) else None
    return workouts, subtotal, {"status": "ok"}


def collect_steps_and_calories(api, requested_date: str) -> dict:
    totals, stats_status = fetch_daily_totals(api, requested_date)
    if stats_status.get("error") in ("authentication_failed", "rate_limited"):
        workouts, subtotal = None, None
        workouts_status = {"status": "skipped", "error": stats_status["error"]}
    else:
        workouts, subtotal, workouts_status = fetch_workouts(api, requested_date)
    return {
        "requested_date": requested_date,
        "timezone": TIMEZONE,
        **totals,
        "workouts": workouts,
        "workout_calorie_subtotal_kcal": subtotal,
        "section_statuses": {"stats": stats_status, "workouts": workouts_status},
    }
