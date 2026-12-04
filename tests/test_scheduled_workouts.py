"""Verify the pinned scheduled-workout reads with synthetic Garmin responses."""

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from garminconnect import Garmin, GarminConnectConnectionError, GarminConnectTooManyRequestsError

from scheduled_workouts import collect_scheduled_workouts

DATE = "2030-01-03"
COACH_UUID = "87e67652-b591-46b4-9a7a-f1357419bc3e"
SUMMARY_FIELD = "workoutScheduleSummariesScalar"
RUN = {
    "workoutId": 52,
    "workoutName": "Threshold run",
    "sportType": {"sportTypeKey": "running"},
    "estimatedDurationInSecs": 1800,
    "estimatedDistanceInMeters": 5100,
    "ownerId": "synthetic-private-owner",
    "workoutSegments": [{"workoutSteps": [{
        "type": "RepeatGroupDTO",
        "numberOfIterations": 3,
        "skipLastRestStep": True,
        "workoutSteps": [{
            "stepType": {"stepTypeKey": "interval"},
            "endCondition": {"conditionTypeKey": "time"},
            "endConditionValue": 480,
            "targetType": {"workoutTargetTypeKey": "pace.zone"},
            "targetValueOne": 1000 / 320,
            "targetValueTwo": 1000 / 310,
            "secondaryTargetType": {"workoutTargetTypeKey": "heart.rate.zone"},
            "secondaryTargetValueOne": 155,
            "secondaryTargetValueTwo": 168,
        }, {
            "stepType": {"stepTypeKey": "recovery"},
            "endCondition": {"conditionTypeKey": "distance"},
            "endConditionValue": 250,
            "targetType": {"workoutTargetTypeKey": "heart.rate.zone"},
            "zoneNumber": 2,
        }],
    }]}],
}
SCHEDULED = {"calendarDate": DATE, "workoutScheduleId": 21, "atpPlanTypeId": 9, "workout": RUN}


class ScheduledWorkoutsTests(unittest.TestCase):
    def setUp(self):
        self.api = Garmin(retry_attempts=0)
        self.request = self.enterContext(patch.object(self.api, "connectapi"))
        self.gateway = self.enterContext(patch.object(self.api.client, "post"))
        self.gateway.return_value.json.return_value = {"data": {SUMMARY_FIELD: []}}

    def test_reads_adaptive_workouts_for_one_future_date_and_preserves_repeat_groups(self):
        self.request.return_value = [SCHEDULED, SCHEDULED | {"calendarDate": "2030-01-04"}]
        report = collect_scheduled_workouts(self.api, DATE)
        self.request.assert_called_once_with(
            "/workout-service/schedule/workoutScheduleByPeriod", params={"startDate": DATE, "endDate": DATE},
        )
        self.assertEqual(report["status"], "ok")
        self.assertEqual((report["requested_date"], report["timezone"]), (DATE, "Europe/Madrid"))
        workout, = report["workouts"]
        self.assertEqual(workout, {
            "schedule_id": 21,
            "workout_id": 52,
            "workout_uuid": None,
            "name": "Threshold run",
            "workout_type": "running",
            "coach_recommendation": None,
            "coach_plan_id": None,
            "adaptive_plan_type_id": 9,
            "duration_seconds": 1800,
            "distance_m": 5100,
            "details_status": {"status": "ok"},
            "intervals": [{
                "type": "repeat", "repeat_count": 3, "skip_last_rest_step": True, "intervals": [{
                    "type": "interval", "duration_seconds": 480, "distance_m": None,
                    "target_pace_seconds_per_km": {"min": 310.0, "max": 320.0},
                    "target_heart_rate": {"min_bpm": 155, "max_bpm": 168, "zone": None},
                }, {
                    "type": "recovery", "duration_seconds": None, "distance_m": 250,
                    "target_pace_seconds_per_km": None,
                    "target_heart_rate": {"min_bpm": None, "max_bpm": None, "zone": 2},
                }],
            }],
        })
        self.assertNotIn("synthetic-private", json.dumps(report))

    def test_coach_recommendations_use_uuid_details_even_without_a_calendar_entry(self):
        coach = {
            "scheduleDate": DATE, "workoutUuid": COACH_UUID, "workoutId": None,
            "fbtAdaptivePlanId": 42, "workoutPhrase": "Run through your threshold intervals",
        }
        self.gateway.return_value.json.return_value = {"data": {SUMMARY_FIELD: [
            coach | {"scheduleDate": "2030-01-04"},
            coach,
            {"scheduleDate": DATE, "fbtAdaptivePlanId": 43, "isRestDay": True},
        ]}}
        self.request.side_effect = [[{"calendarDate": DATE, "workoutUuid": COACH_UUID}],
                                    {key: value for key, value in RUN.items() if key != "workoutId"}]
        report = collect_scheduled_workouts(self.api, DATE)
        self.gateway.assert_called_once_with("connectapi", "graphql-gateway/graphql", json={
            "query": f'query{{{SUMMARY_FIELD}(startDate:"{DATE}", endDate:"{DATE}")}}',
        })
        self.assertEqual(self.request.call_count, 2)
        self.request.assert_called_with(f"/workout-service/fbt-adaptive/{COACH_UUID}")
        workout, rest = report["workouts"]
        self.assertEqual(report["status"], "ok")
        self.assertIsNone(workout["workout_id"])
        self.assertEqual(workout["workout_uuid"], COACH_UUID)
        self.assertEqual(workout["coach_recommendation"], coach["workoutPhrase"])
        self.assertEqual(workout["coach_plan_id"], 42)
        self.assertEqual(workout["intervals"][0]["repeat_count"], 3)
        self.assertEqual(rest["workout_type"], "rest")
        self.assertEqual(rest["intervals"], [])

    def test_graphql_error_preserves_calendar_workouts_and_hides_provider_errors(self):
        self.request.return_value = [SCHEDULED]
        self.gateway.return_value.json.return_value = {"errors": [{"message": "synthetic-private"}]}
        report = collect_scheduled_workouts(self.api, DATE)
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["error"], "unexpected_response")
        self.assertEqual([workout["workout_id"] for workout in report["workouts"]], [52])
        self.assertNotIn("synthetic-private", json.dumps(report))

    def test_scheduled_detail_fills_omitted_intervals_and_keeps_the_calendar_name(self):
        self.request.side_effect = [[{
            "calendarDate": DATE, "workoutScheduleId": 21, "newName": "Coach intervals",
            "workout": {"workoutId": 52},
        }], SCHEDULED]
        report = collect_scheduled_workouts(self.api, DATE)
        self.assertEqual(self.request.call_args_list, [
            call("/workout-service/schedule/workoutScheduleByPeriod", params={"startDate": DATE, "endDate": DATE}),
            call("/workout-service/schedule/21"),
        ])
        workout, = report["workouts"]
        self.assertEqual(report["status"], "ok")
        self.assertEqual(workout["name"], "Coach intervals")
        self.assertEqual(workout["intervals"][0]["repeat_count"], 3)

    def test_empty_missing_malformed_and_failed_schedules_have_explicit_status(self):
        cases = (
            ([], None, "unavailable", None),
            (None, None, "unavailable", None),
            ([{"workout": RUN}], None, "failed", "unexpected_response"),
            ({"workouts": []}, None, "failed", "unexpected_response"),
            (None, GarminConnectConnectionError("synthetic-private"), "failed", "request_failed"),
        )
        for rows, upstream_error, status, code in cases:
            with self.subTest(rows=rows, code=code):
                self.request.return_value = rows
                self.request.side_effect = upstream_error
                report = collect_scheduled_workouts(self.api, DATE)
                self.assertEqual((report["status"], report.get("error"), report["workouts"]), (status, code, []))

    def test_rate_limit_stops_new_detail_requests_but_keeps_inline_workouts(self):
        self.request.side_effect = [[
            SCHEDULED | {"workout": {"workoutId": 52}},
            SCHEDULED | {"workoutScheduleId": 22, "workout": {"workoutId": 53}},
            SCHEDULED | {"workoutScheduleId": 23},
        ], GarminConnectTooManyRequestsError("synthetic-private")]
        report = collect_scheduled_workouts(self.api, DATE)
        self.assertEqual(report["status"], "partial")
        self.assertEqual([workout["details_status"] for workout in report["workouts"]], [
            {"status": "failed", "error": "rate_limited"},
            {"status": "skipped", "error": "rate_limited"},
            {"status": "ok"},
        ])
        self.assertEqual(self.request.call_count, 2)

    def test_bad_detail_does_not_replace_calendar_summary(self):
        self.request.side_effect = [[SCHEDULED | {"workout": {"workoutName": "Same-day workout"}}],
                                    SCHEDULED | {"calendarDate": "2030-01-04"}]
        report = collect_scheduled_workouts(self.api, DATE)
        workout, = report["workouts"]
        self.assertEqual(report["status"], "partial")
        self.assertEqual(workout["name"], "Same-day workout")
        self.assertEqual(workout["details_status"], {"status": "failed", "error": "date_mismatch"})
        self.assertIsNone(workout["intervals"])
