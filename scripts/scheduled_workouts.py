"""Read and summarize Garmin's dated workout schedule, including Coach sessions."""

import re
from argparse import ArgumentTypeError

from garminconnect import GarminConnectNotFoundError
from requests.exceptions import RequestException

from compact_report import as_dict, number, text
from daily_report import TIMEZONE, calendar_date, positive_activity_id
from smoke_test import GARMIN_ERRORS, garmin_error

ADAPTIVE_WORKOUT_UUID = re.compile(r"[0-9a-f]{8}(?:-?[0-9a-f]{4}){3}-?[0-9a-f]{12}", re.IGNORECASE | re.ASCII)


def numeric_id(value: object) -> int | None:
    try:
        return positive_activity_id(str(value))
    except ArgumentTypeError:
        return None


def adaptive_workout_uuid(workout: dict) -> str | None:
    value = text(workout.get("workoutUuid"))
    return value if value and ADAPTIVE_WORKOUT_UUID.fullmatch(value) else None


def read_coach_schedule(api, requested_date: str) -> tuple[list[dict], str | None]:
    # The query is fixed. Only a validated ISO date is interpolated.
    day = calendar_date(requested_date).isoformat()
    field = "workoutScheduleSummariesScalar"
    try:
        response = api.query_garmin_graphql({"query": f'query{{{field}(startDate:"{day}", endDate:"{day}")}}'})
    except GARMIN_ERRORS as error:
        code, _ = garmin_error(error)
        return [], code
    except ValueError:
        return [], "unexpected_response"
    except RequestException:
        return [], "request_failed"

    response = as_dict(response)
    data = as_dict(response.get("data"))
    if response.get("errors") or field not in data:
        return [], "unexpected_response"
    summaries = data[field]
    if summaries is None:
        return [], None
    if not isinstance(summaries, list):
        return [], "unexpected_response"
    rows = []
    error = None
    for row in summaries:
        if not isinstance(row, dict):
            error = "unexpected_response"
        elif row.get("fbtAdaptivePlanId") is not None or adaptive_workout_uuid(row):
            rows.append(row | {"calendarDate": row.get("scheduleDate")})
    return rows, error


def step_targets(step: dict, sport: str | None) -> tuple[dict | None, dict | None]:
    pace = heart_rate = None
    for kind, first, second, zone in (
        ("targetType", "targetValueOne", "targetValueTwo", "zoneNumber"),
        ("secondaryTargetType", "secondaryTargetValueOne", "secondaryTargetValueTwo", "secondaryZoneNumber"),
    ):
        key = as_dict(step.get(kind)).get("workoutTargetTypeKey")
        bounds = sorted(value for field in (first, second) if (value := number(step.get(field))))
        if pace is None and (key == "pace.zone" or key == "speed.zone" and sport in ("running", "walking")):
            if bounds:
                pace = {
                    "min": number(round(1000 / bounds[-1], 2)),
                    "max": number(round(1000 / bounds[0], 2)),
                }
        if heart_rate is None and key in ("heart.rate.zone", "heart.rate.lap"):
            zone_number = number(step.get(zone), minimum=1)
            if bounds or zone_number is not None:
                heart_rate = {
                    "min_bpm": bounds[0] if bounds else None,
                    "max_bpm": bounds[-1] if bounds else None,
                    "zone": zone_number,
                }
    return pace, heart_rate


def summarize_steps(steps: object, sport: str | None) -> list[dict]:
    if not isinstance(steps, list):
        raise ValueError("Invalid workout steps.")
    intervals = []
    for step in steps:
        if not isinstance(step, dict):
            raise ValueError("Invalid workout step.")
        if step.get("type") == "RepeatGroupDTO" or "workoutSteps" in step:
            skip_rest = step.get("skipLastRestStep")
            intervals.append({
                "type": "repeat",
                "repeat_count": number(step.get("numberOfIterations"), minimum=1),
                "skip_last_rest_step": skip_rest if isinstance(skip_rest, bool) else None,
                "intervals": summarize_steps(step.get("workoutSteps"), sport),
            })
            continue
        condition = as_dict(step.get("endCondition")).get("conditionTypeKey")
        value = number(step.get("endConditionValue"))
        pace, heart_rate = step_targets(step, sport)
        intervals.append({
            "type": text(as_dict(step.get("stepType")).get("stepTypeKey")),
            "duration_seconds": value if condition == "time" else None,
            "distance_m": value if condition == "distance" else None,
            "target_pace_seconds_per_km": pace,
            "target_heart_rate": heart_rate,
        })
    return intervals


def read_details(api, row: dict, workout: dict, blocked: str | None) -> tuple[dict, dict]:
    if workout.get("workoutSegments") is not None:
        return workout, {"status": "ok"}
    schedule_id = numeric_id(row.get("workoutScheduleId"))
    workout_id = numeric_id(workout.get("workoutId"))
    workout_uuid = adaptive_workout_uuid(workout)
    if not (schedule_id or workout_id or workout_uuid):
        return workout, {"status": "unavailable"}
    if blocked:
        return workout, {"status": "skipped", "error": blocked}
    try:
        if workout_uuid:
            detail = api.connectapi(f"{api.garmin_workouts}/fbt-adaptive/{workout_uuid}")
        elif schedule_id:
            scheduled = api.get_scheduled_workout_by_id(schedule_id)
            if scheduled is not None and not isinstance(scheduled, dict):
                return workout, {"status": "failed", "error": "unexpected_response"}
            scheduled = as_dict(scheduled)
            if scheduled.get("calendarDate") not in (None, row["calendarDate"]):
                return workout, {"status": "failed", "error": "date_mismatch"}
            detail = scheduled.get("workout")
        else:
            detail = api.get_workout_by_id(workout_id)
    except GarminConnectNotFoundError:
        return workout, {"status": "unavailable"}
    except GARMIN_ERRORS as error:
        code, _ = garmin_error(error)
        return workout, {"status": "failed", "error": code}
    if detail is None:
        return workout, {"status": "unavailable"}
    if not isinstance(detail, dict) or (
        workout_id and detail.get("workoutId") is not None and numeric_id(detail["workoutId"]) != workout_id
    ):
        return workout, {"status": "failed", "error": "unexpected_response"}
    status = "ok" if detail.get("workoutSegments") is not None else "unavailable"
    return workout | detail, {"status": status}


def summarize_workout(api, row: dict, blocked: str | None) -> dict:
    workout = row | as_dict(row.get("workout"))
    intervals = None
    rest_day = row.get("isRestDay") is True
    if rest_day:
        intervals = []
        details_status = {"status": "ok"}
    else:
        workout, details_status = read_details(api, row, workout, blocked)
    sport = text(as_dict(workout.get("sportType")).get("sportTypeKey")) or text(row.get("workoutType"))
    if not rest_day and details_status["status"] == "ok":
        try:
            segments = workout["workoutSegments"]
            if not isinstance(segments, list):
                raise ValueError("Invalid workout segments.")
            intervals = []
            for segment in segments:
                segment = as_dict(segment)
                segment_sport = text(as_dict(segment.get("sportType")).get("sportTypeKey")) or sport
                intervals.extend(summarize_steps(segment.get("workoutSteps"), segment_sport))
        except ValueError:
            intervals = None
            details_status = {"status": "failed", "error": "unexpected_response"}
    return {
        "schedule_id": numeric_id(row.get("workoutScheduleId")),
        "workout_id": numeric_id(workout.get("workoutId")),
        "workout_uuid": adaptive_workout_uuid(workout),
        "name": text(row.get("newName")) or text(workout.get("workoutName")),
        "workout_type": "rest" if rest_day else sport,
        "coach_recommendation": text(row.get("workoutPhrase")),
        "coach_plan_id": numeric_id(row.get("fbtAdaptivePlanId")),
        "adaptive_plan_type_id": number(row.get("atpPlanTypeId")),
        "duration_seconds": number(workout.get("estimatedDurationInSecs")),
        "distance_m": number(workout.get("estimatedDistanceInMeters")),
        "intervals": intervals,
        "details_status": details_status,
    }


def collect_scheduled_workouts(api, requested_date: str) -> dict:
    workouts = []
    report = {"requested_date": requested_date, "timezone": TIMEZONE, "workouts": workouts}
    try:
        rows = api.get_scheduled_workouts_by_period(requested_date, requested_date)
    except GARMIN_ERRORS as error:
        code, _ = garmin_error(error)
        return report | {"status": "failed", "error": code}
    if rows is not None and not isinstance(rows, list):
        return report | {"status": "failed", "error": "unexpected_response"}

    coach_rows, schedule_error = read_coach_schedule(api, requested_date)
    blocked = schedule_error if schedule_error in ("authentication_failed", "rate_limited") else None
    seen_uuids = set()
    # Coach summaries supply the recommendation text and the UUID used for its detail.
    for row in [*coach_rows, *(rows or [])]:
        day = text(as_dict(row).get("calendarDate"))
        try:
            calendar_date(day or "")
        except ArgumentTypeError:
            schedule_error = schedule_error or "unexpected_response"
            continue
        if day != requested_date:
            continue
        workout_uuid = adaptive_workout_uuid(as_dict(row.get("workout"))) or adaptive_workout_uuid(row)
        if workout_uuid:
            key = workout_uuid.replace("-", "").lower()
            if key in seen_uuids:
                continue
            seen_uuids.add(key)
        workout = summarize_workout(api, row, blocked)
        workouts.append(workout)
        code = workout["details_status"].get("error")
        if code in ("authentication_failed", "rate_limited"):
            blocked = code
    if schedule_error:
        return report | {"status": "partial" if workouts else "failed", "error": schedule_error}
    if not workouts:
        return report | {"status": "unavailable"}
    status = "ok" if all(workout["details_status"]["status"] == "ok" for workout in workouts) else "partial"
    return report | {"status": status}
