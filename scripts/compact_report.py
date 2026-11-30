"""Project Garmin responses onto the fields allowed in a shareable report."""

import math


def as_dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def number(value, minimum=0, maximum=math.inf) -> int | float | None:
    if type(value) in (int, float) and minimum <= value <= maximum and value < math.inf:
        return value
    return None


def text(value) -> str | None:
    return value if isinstance(value, str) else None


def pace(activity: dict, sport: str | None) -> dict | None:
    sport_words = set((sport or "").split("_"))
    if sport_words & {"run", "running", "walk", "walking", "hike", "hiking"}:
        metres, unit = 1000, "s/km"
    elif sport_words & {"swim", "swimming"}:
        metres, unit = 100, "s/100m"
    else:
        return None
    distance = number(activity.get("distance"))
    speed = number(activity.get("averageSpeed"))
    duration = number(activity.get("duration"))
    if speed and distance != 0:
        seconds = metres / speed
    elif speed is None and duration and distance:
        seconds = duration / distance * metres
    else:
        return None
    return {"value": round(seconds, 2), "unit": unit} if math.isfinite(seconds) else None


def cadence(activity: dict) -> dict | None:
    for average_key, max_key, unit in (
        ("averageRunningCadenceInStepsPerMinute", "maxRunningCadenceInStepsPerMinute", "steps/min"),
        ("averageBikingCadenceInRevPerMinute", "maxBikingCadenceInRevPerMinute", "rev/min"),
        ("averageSwimCadenceInStrokesPerMinute", "maxSwimCadenceInStrokesPerMinute", "strokes/min"),
    ):
        average, maximum = number(activity.get(average_key)), number(activity.get(max_key))
        if average is not None or maximum is not None:
            return {"average": average, "max": maximum, "unit": unit}
    return None


def workout_block(block: dict, sport: str | None) -> dict:
    return {
        "type": text(block.get("splitType")),
        "count": number(block.get("noOfSplits")),
        "duration_seconds": number(block.get("duration")),
        "distance_m": number(block.get("distance")),
        "average_pace": pace(block, sport),
        "average_hr_bpm": number(block.get("averageHR")),
        "max_hr_bpm": number(block.get("maxHR")),
    }


def activity_summary(activity: dict) -> dict:
    sport = text(as_dict(activity.get("activityType")).get("typeKey"))
    blocks = activity.get("splitSummaries")
    activity_id = activity.get("activityId")
    if not (isinstance(activity_id, str) and activity_id.isascii() and activity_id.isdecimal()):
        activity_id = activity_id if type(activity_id) is int and activity_id >= 0 else None
    return {
        "activity_id": activity_id,
        "name": text(activity.get("activityName")),
        "sport": sport,
        "start_time_local": text(activity.get("startTimeLocal")),
        "start_time_gmt": text(activity.get("startTimeGMT")),
        "duration_seconds": number(activity.get("duration")),
        "distance_m": number(activity.get("distance")),
        "average_pace": pace(activity, sport),
        "average_hr_bpm": number(activity.get("averageHR")),
        "max_hr_bpm": number(activity.get("maxHR")),
        "cadence": cadence(activity),
        "training_effect": {
            "aerobic": number(activity.get("aerobicTrainingEffect")),
            "anaerobic": number(activity.get("anaerobicTrainingEffect")),
            "label": text(activity.get("trainingEffectLabel")),
        },
        "training_load": number(activity.get("activityTrainingLoad")),
        "hr_zone_seconds": {f"z{i}": number(activity.get(f"hrTimeInZone_{i}")) for i in range(1, 6)},
        "workout_blocks": (
            [workout_block(block, sport) for block in blocks if isinstance(block, dict)]
            if isinstance(blocks, list) else None
        ),
    }


def lap_summary(lap: dict) -> dict:
    return {
        "lap_index": number(lap.get("lapIndex")),
        "start_time_local": text(lap.get("startTimeLocal")),
        "start_time_gmt": text(lap.get("startTimeGMT")),
        "duration_seconds": number(lap.get("duration")),
        "distance_m": number(lap.get("distance")),
        "average_speed_m_per_s": number(lap.get("averageSpeed")),
        "average_hr_bpm": number(lap.get("averageHR")),
        "max_hr_bpm": number(lap.get("maxHR")),
    }


def build_compact_report(report: dict) -> dict:
    sleep = report["summary"]["sleep"]
    hrv = report["summary"]["hrv"]
    hrv_section = report["hrv"]
    hrv_detail = (
        as_dict(as_dict(hrv_section["response"]).get("hrvSummary"))
        if hrv_section["status"] in ("ok", "unavailable") else {}
    )
    activities = report["activities"]
    section_names = ["activities", "sleep", "hrv"]
    compact = {
        "requested_date": report["requested_date"],
        "timezone": report["timezone"],
        "retrieved_at": report["retrieved_at"],
        "summary": {
            "sleep": {
                "duration_seconds": sleep["duration_seconds"],
                "score_points": sleep["score_points"],
                "stages": {
                    f"{stage}_seconds": sleep["stages"][f"{stage}_seconds"]
                    for stage in ("deep", "light", "rem", "awake")
                },
            },
            "hrv": {
                "overnight_average_ms": hrv["overnight_average_ms"],
                "weekly_average_ms": number(hrv_detail.get("weeklyAvg")),
                "status": hrv["status"],
            },
        },
        "latest_activities_at_retrieval": (
            [activity_summary(activity) for activity in activities["response"] or []]
            if activities["status"] in ("ok", "unavailable") else None
        ),
    }
    if "laps" in report:
        laps = report["laps"]
        section_names.append("laps")
        compact["laps"] = {
            "activity_id": laps["activity_id"],
            "items": (
                [lap_summary(lap) for lap in as_dict(laps["response"]).get("lapDTOs") or []]
                if laps["status"] in ("ok", "unavailable") else None
            ),
        }
    compact["section_statuses"] = {
        name: {field: report[name][field] for field in ("status", "error") if field in report[name]}
        for name in section_names
    }
    return compact
