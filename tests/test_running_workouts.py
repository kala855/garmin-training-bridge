"""Exercise running workout uploads and device queues without Garmin network calls."""

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from garminconnect import Garmin
from pydantic import ValidationError
from requests.exceptions import Timeout

from running_workouts import SendWorkoutRequest, WorkoutInputError, build_running_workout, send_workout

DEVICE = {"deviceId": "67", "displayName": "Runner's watch", "productDisplayName": "fēnix E"}
SAVED = {"workoutId": 52, "workoutName": "3 x 8 min", "sportType": {"sportTypeKey": "running"}, "ownerId": 14}
CREATE = {
    "device_name": "  FE\u0304NIX E  ",
    "workout_name": SAVED["workoutName"],
    "intervals": [
        {"duration_seconds": 480, "pace_min_seconds_per_km": 310, "pace_max_seconds_per_km": 320, "repeat_count": 3},
        {"distance_m": 400},
    ],
}
DEVICE_MESSAGE = {
    "messageType": "workouts", "messageId": 89, "deviceId": 67, "metaDataId": 52, "deviceName": "synthetic-private",
}


class RunningWorkoutsTests(unittest.TestCase):
    def setUp(self):
        self.api = Garmin(retry_attempts=0)
        self.api.profile_id = 14
        self.get = self.enterContext(patch.object(self.api, "connectapi"))
        self.post = self.enterContext(patch.object(self.api.client, "post"))

    def send(self, **args):
        request = SendWorkoutRequest.model_validate(args)
        workout = build_running_workout(request) if request.workout_id is None else None
        return send_workout(self.api, request, workout)

    def test_pinned_upload_and_push_use_running_workout_and_selected_device(self):
        self.get.side_effect = [[DEVICE], SAVED]
        self.post.side_effect = [SAVED, [DEVICE_MESSAGE]]

        result = self.send(**CREATE)

        self.assertEqual(result, {"workout_id": 52, "device_id": 67, "status": "queued", "queued": True})
        self.assertNotIn("synthetic-private", json.dumps(result))
        self.assertEqual(self.get.call_args_list, [
            call("/device-service/deviceregistration/devices"), call("/workout-service/workout/52"),
        ])
        upload, push = self.post.call_args_list
        self.assertEqual(upload.args, ("connectapi", "/workout-service/workout"))
        self.assertEqual(push.args, ("connectapi", "/device-service/devicemessage/messages"))
        self.assertTrue(upload.kwargs["api"])
        self.assertTrue(push.kwargs["api"])
        payload = upload.kwargs["json"]
        self.assertEqual(payload["workoutName"], SAVED["workoutName"])
        self.assertEqual(payload["sportType"]["sportTypeKey"], "running")
        self.assertEqual(payload["estimatedDurationInSecs"], 1440)
        group, distance = payload["workoutSegments"][0]["workoutSteps"]
        timed, = group["workoutSteps"]
        self.assertEqual([group["stepOrder"], timed["stepOrder"], distance["stepOrder"]], [1, 2, 3])
        self.assertEqual((group["type"], group["numberOfIterations"]), ("RepeatGroupDTO", 3))
        self.assertEqual((timed["endCondition"]["conditionTypeKey"], timed["endConditionValue"]), ("time", 480))
        self.assertEqual(timed["targetType"]["workoutTargetTypeKey"], "pace.zone")
        self.assertAlmostEqual(timed["targetValueOne"], 1000 / 310)
        self.assertAlmostEqual(timed["targetValueTwo"], 1000 / 320)
        self.assertEqual((distance["endCondition"]["conditionTypeKey"], distance["endConditionValue"]), ("distance", 400))
        message, = push.kwargs["json"]
        self.assertEqual((message["deviceId"], message["metaDataId"]), (67, 52))
        self.assertEqual(message["messageUrl"], "workout-service/workout/FIT/52")

    def test_push_timeout_preserves_saved_id_and_retry_never_uploads_again(self):
        self.get.side_effect = [[DEVICE], SAVED, [DEVICE], SAVED, SAVED]
        self.post.side_effect = [SAVED, Timeout("synthetic-private-timeout"), [DEVICE_MESSAGE]]

        failed = self.send(**CREATE)
        retry = self.send(device_id=67, workout_id=failed["workout_id"])

        self.assertEqual(failed, {
            "workout_id": 52, "device_id": 67, "queued": False,
            "status": "push_unconfirmed", "error": "request_failed",
        })
        self.assertEqual(retry, {"workout_id": 52, "device_id": 67, "queued": True, "status": "queued"})
        self.assertEqual([request.args[1] for request in self.post.call_args_list], [
            "/workout-service/workout", "/device-service/devicemessage/messages", "/device-service/devicemessage/messages",
        ])

    def test_duplicate_queue_and_unrelated_device_message_have_distinct_status(self):
        for reply, status, queued in (([], "already_queued", True),
                                     ([DEVICE_MESSAGE | {"deviceId": 68}], "push_unconfirmed", False),
                                     ({"error": "synthetic-private"}, "push_unconfirmed", False)):
            with self.subTest(status=status):
                self.get.side_effect = [[DEVICE], SAVED, SAVED]
                self.post.return_value = reply
                result = self.send(device_id=67, workout_id=52)
                self.assertEqual((result["status"], result["queued"], result["workout_id"]), (status, queued, 52))
                self.assertNotIn("synthetic-private", json.dumps(result))

    def test_missing_workout_id_stops_before_queue(self):
        self.get.return_value = [DEVICE]
        self.post.return_value = {"workoutId": False}
        result = self.send(**CREATE)
        self.assertEqual(result, {
            "workout_id": None, "device_id": 67, "queued": False,
            "status": "upload_unconfirmed", "error": "missing_workout_id",
        })
        self.get.assert_called_once_with("/device-service/deviceregistration/devices")
        self.post.assert_called_once()

    def test_foreign_or_non_running_saved_workout_never_reaches_push(self):
        for saved in (SAVED | {"ownerId": 19}, SAVED | {"sportType": {"sportTypeKey": "cycling"}}):
            with self.subTest(saved=saved):
                self.get.side_effect = [[DEVICE], saved]
                result = self.send(device_id=67, workout_id=52)
                self.assertEqual((result["status"], result["error"]), ("workout_lookup_failed", "workout_unavailable"))
        self.post.assert_not_called()

    def test_ambiguous_or_unpaired_devices_never_reach_upload(self):
        self.get.return_value = [DEVICE, DEVICE | {"deviceId": 68}]
        with self.assertRaisesRegex(WorkoutInputError, "More than one paired device"):
            self.send(**CREATE)
        with self.assertRaisesRegex(WorkoutInputError, "No paired device"):
            self.send(**(CREATE | {"device_name": None, "device_id": 99}))
        self.post.assert_not_called()

    def test_invalid_workouts_fail_before_garmin_io(self):
        step = {"duration_seconds": 480}
        invalid = (
            {"device_id": 67}, {"device_name": " "}, {"workout_name": "   "}, {"intervals": []},
            {"workout_id": 52}, {"workout_id": True}, {"intervals": [{}]},
            {"intervals": [step | {"distance_m": 1200}]}, {"intervals": [{"duration_seconds": True}]},
            {"intervals": [{"duration_seconds": float("inf")}]},
            {"intervals": [step | {"repeat_count": 100}]},
            {"intervals": [step | {"pace_min_seconds_per_km": 320}]},
            {"intervals": [step | {"pace_min_seconds_per_km": 320, "pace_max_seconds_per_km": 310}]},
            {"intervals": [step | {"pace_min_seconds_per_km": 1e-320, "pace_max_seconds_per_km": 310}]},
            {"intervals": [step | {"unknown": "synthetic-private"}]},
        )
        for overrides in invalid:
            with self.subTest(overrides=overrides), self.assertRaises(ValidationError):
                self.send(**(CREATE | overrides))
        with self.assertRaisesRegex(WorkoutInputError, "up to 50 workout steps"):
            self.send(**(CREATE | {"intervals": [step | {"repeat_count": 2}] * 26}))
        self.get.assert_not_called()
        self.post.assert_not_called()
