"""Validate, upload and queue a running workout through the caller's Garmin session."""

import math
from argparse import ArgumentTypeError
from typing import Self
from unicodedata import normalize

from garminconnect import GarminConnectNotFoundError
from garminconnect.workout import (
    RunningWorkout, SportType, TargetType, WorkoutSegment, create_distance_interval_step, create_interval_step,
    create_repeat_group,
)
from pydantic import BaseModel, ConfigDict, Field, PositiveFloat, PositiveInt, model_validator

from compact_report import as_dict, text
from daily_report import positive_activity_id
from smoke_test import GARMIN_ERRORS, garmin_error

MAX_STEPS = 50
INPUT_CONFIG = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True, allow_inf_nan=False)
REQUEST_ERRORS = (*GARMIN_ERRORS, OSError, KeyError, TypeError, ValueError)


class WorkoutInputError(Exception):
    """An invalid workout or device selection with a message safe to return."""


class RunningInterval(BaseModel):
    model_config = INPUT_CONFIG

    duration_seconds: PositiveFloat | None = Field(default=None, description="Time in seconds for a timed interval.")
    distance_m: PositiveFloat | None = Field(default=None, description="Distance in metres for a distance interval.")
    pace_min_seconds_per_km: PositiveFloat | None = Field(default=None, description="Faster pace bound in seconds per kilometre.")
    pace_max_seconds_per_km: PositiveFloat | None = Field(default=None, description="Slower pace bound in seconds per kilometre.")
    repeat_count: int = Field(default=1, ge=1, le=99, description="Number of times to run this interval.")

    @model_validator(mode="after")
    def validate_interval(self) -> Self:
        if (self.duration_seconds is None) == (self.distance_m is None):
            raise ValueError("An interval requires exactly one of duration_seconds and distance_m.")
        fast, slow = self.pace_min_seconds_per_km, self.pace_max_seconds_per_km
        if (fast is None) != (slow is None) or (fast is not None and (fast > slow or not math.isfinite(1000 / fast))):
            raise ValueError("Supply both pace bounds in faster-to-slower order, with finite speeds.")
        return self


class SendWorkoutRequest(BaseModel):
    model_config = INPUT_CONFIG

    device_id: PositiveInt | None = Field(default=None, description="ID of a device paired to your Garmin account.")
    device_name: str | None = Field(default=None, min_length=1, description="Unique name of a paired Garmin device.")
    workout_id: PositiveInt | None = Field(default=None, description="ID of your saved running workout for a queue retry.")
    workout_name: str | None = Field(default=None, min_length=1, description="Name to use when creating a running workout.")
    intervals: list[RunningInterval] | None = Field(default=None, min_length=1, max_length=MAX_STEPS)

    @model_validator(mode="after")
    def validate_request(self) -> Self:
        if (self.device_id is None) == (self.device_name is None):
            raise ValueError("Select one paired device with device_id or device_name.")
        if self.workout_id is None:
            if self.workout_name is None or not self.workout_name.isprintable() or self.intervals is None:
                raise ValueError("A new workout requires a printable workout_name and at least one interval.")
        elif self.workout_name is not None or self.intervals is not None:
            raise ValueError("A queue retry accepts workout_id and a device selector only.")
        return self


def build_running_workout(request: SendWorkoutRequest) -> RunningWorkout:
    steps = []
    step_order = 1
    duration = 0.0
    for interval in request.intervals:
        target = {}
        if interval.pace_min_seconds_per_km is not None:
            # Garmin's workout payload uses metres per second, faster bound first.
            target = {
                "target_type": {
                    "workoutTargetTypeId": TargetType.PACE_ZONE,
                    "workoutTargetTypeKey": "pace.zone",
                    "displayOrder": 1,
                },
                "target_value_one": 1000 / interval.pace_min_seconds_per_km,
                "target_value_two": 1000 / interval.pace_max_seconds_per_km,
            }
        repeated = interval.repeat_count > 1
        order = step_order + int(repeated)
        if interval.duration_seconds is not None:
            step = create_interval_step(interval.duration_seconds, order, **target)
            duration += interval.duration_seconds * interval.repeat_count
        else:
            step = create_distance_interval_step(interval.distance_m, order, **target)
        if repeated:
            step = create_repeat_group(interval.repeat_count, [step], step_order)
        steps.append(step)
        step_order = order + 1

    if step_order - 1 > MAX_STEPS:
        raise WorkoutInputError(f"Garmin supports up to {MAX_STEPS} workout steps, including repeat groups.")
    if not math.isfinite(duration):
        raise WorkoutInputError("The total workout duration must be finite.")
    sport = {"sportTypeId": SportType.RUNNING, "sportTypeKey": "running", "displayOrder": 1}
    return RunningWorkout(
        workoutName=request.workout_name,
        estimatedDurationInSecs=round(duration),
        workoutSegments=[WorkoutSegment(segmentOrder=1, sportType=sport, workoutSteps=steps)],
    )


def garmin_id(value: object) -> int | None:
    if type(value) not in (int, str):
        return None
    try:
        return positive_activity_id(str(value))
    except (ArgumentTypeError, ValueError):
        return None


def device_name_key(value: str) -> str:
    return normalize("NFC", value.strip().casefold())


def resolve_device(devices: object, request: SendWorkoutRequest) -> int:
    if not isinstance(devices, list):
        raise ValueError("Malformed Garmin device list.")
    candidates = set()
    requested_name = device_name_key(request.device_name or "")
    for device in devices:
        device = as_dict(device)
        device_id = garmin_id(device.get("deviceId"))
        if device_id is None:
            continue
        if request.device_id is not None:
            if device_id == request.device_id:
                candidates.add(device_id)
            continue
        names = {
            device_name_key(name) for field in ("displayName", "productDisplayName")
            if (name := text(device.get(field)))
        }
        if requested_name in names:
            candidates.add(device_id)
    if not candidates:
        raise WorkoutInputError("No paired device matches the requested ID or name on your Garmin account.")
    if len(candidates) > 1:
        ids = ", ".join(str(device_id) for device_id in sorted(candidates))
        raise WorkoutInputError(f"More than one paired device matches. Select its device_id from {ids}.")
    return candidates.pop()


def confirm_queue(reply: object, workout_id: int, device_id: int) -> str | None:
    if reply == []:
        # Garmin returns an empty list when the same message is already pending.
        return "already_queued"
    if reply == {} or as_dict(reply).get("result") == "ok":
        return "queued"
    if isinstance(reply, list) and any(
        garmin_id(message.get("messageId")) and garmin_id(message.get("deviceId")) == device_id
        and garmin_id(message.get("metaDataId")) == workout_id
        and message.get("messageType") == "workouts"
        for item in reply if (message := as_dict(item))
    ):
        return "queued"
    return None


def send_workout(api, request: SendWorkoutRequest, workout: RunningWorkout | None) -> dict:
    workout_id = request.workout_id
    result = {"workout_id": workout_id, "device_id": None, "queued": False}
    stage = "device_lookup_failed"
    try:
        device_id = resolve_device(api.get_devices(), request)
        result["device_id"] = device_id
        if workout is None:
            stage = "workout_lookup_failed"
            saved = as_dict(api.get_workout_by_id(workout_id))
            caller = garmin_id(api.profile_id)
            if (
                caller is None or garmin_id(saved.get("ownerId")) != caller
                or garmin_id(saved.get("workoutId")) != workout_id
                or as_dict(saved.get("sportType")).get("sportTypeKey") != "running"
            ):
                return result | {"status": stage, "error": "workout_unavailable"}
        else:
            stage = "upload_unconfirmed"
            uploaded = api.upload_running_workout(workout)
            workout_id = garmin_id(as_dict(uploaded).get("workoutId"))
            if workout_id is None:
                return result | {"status": stage, "error": "missing_workout_id"}
            result["workout_id"] = workout_id

        stage = "push_unconfirmed"
        reply = api.push_workout_to_device(workout_id, device_id)
    except GarminConnectNotFoundError:
        code = "workout_unavailable" if stage == "workout_lookup_failed" else "request_failed"
        return result | {"status": stage, "error": code}
    except REQUEST_ERRORS as error:
        if isinstance(error, GARMIN_ERRORS):
            code, _ = garmin_error(error)
        elif isinstance(error, (KeyError, TypeError, ValueError)):
            code = "unexpected_response"
        else:
            code = "request_failed"
        return result | {"status": stage, "error": code}
    except Exception:
        if stage != "push_unconfirmed":
            raise
        # Preserve the saved workout ID if the upstream queue call fails unexpectedly.
        return result | {"status": stage, "error": "unexpected_response"}

    status = confirm_queue(reply, workout_id, device_id)
    if status is None:
        return result | {"status": stage, "error": "unexpected_response"}
    return result | {"status": status, "queued": True}
