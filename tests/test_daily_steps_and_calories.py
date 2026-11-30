"""Verify daily totals and workout subtotals with synthetic Garmin responses."""

import sys
import unittest
from pathlib import Path
from unittest.mock import call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from garminconnect import Garmin, GarminConnectConnectionError

import daily_steps_and_calories

DATE = "2026-11-25"
WORKOUT = {
    "activityId": 17,
    "activityName": "Synthetic run",
    "startTimeLocal": "2026-11-25 00:05:00",
    "startTimeGMT": "2026-11-24 23:05:00",
    "calories": 250.5,
    "ownerDisplayName": "synthetic-private-account",
}


class DailyStepsAndCaloriesTests(unittest.TestCase):
    def setUp(self):
        self.api = Garmin(retry_attempts=0)
        self.api.display_name = "synthetic-user"
        self.request = self.enterContext(patch.object(self.api, "connectapi"))
        self.stats = {
            "calendarDate": DATE,
            "totalSteps": 8402,
            "totalKilocalories": 2160,
            "activeKilocalories": 630,
            "bmrKilocalories": 1530,
            "userProfileId": "synthetic-private-account",
        }

    def report(self, *pages):
        self.request.side_effect = [self.stats, *pages]
        return daily_steps_and_calories.collect_steps_and_calories(self.api, DATE)

    def test_only_workouts_on_the_selected_local_date_are_counted(self):
        first = [
            WORKOUT | {"activityId": 15, "startTimeLocal": "2026-11-24 23:59:59", "calories": None},
            WORKOUT,
        ]
        second = [
            WORKOUT | {"activityId": "18", "activityName": "Synthetic walk", "calories": 60},
            WORKOUT | {"activityId": 19, "startTimeLocal": "2026-11-26 00:00:00", "calories": 900},
        ]

        report = self.report(first, second, [])

        self.assertEqual(self.request.call_args_list[0].kwargs["params"], {"calendarDate": DATE})
        self.assertEqual(self.request.call_args_list[1:], [
            call(self.api.garmin_connect_activities, params={
                "startDate": DATE, "endDate": DATE, "start": start, "limit": "20",
            })
            for start in ("0", "20", "40")
        ])
        self.assertEqual(report, {
            "requested_date": DATE,
            "timezone": "Europe/Madrid",
            "total_steps": 8402,
            "total_calories_kcal": 2160,
            "active_calories_kcal": 630,
            "bmr_calories_kcal": 1530,
            "workouts": [
                {"activity_id": 17, "name": "Synthetic run", "calories_kcal": 250.5},
                {"activity_id": "18", "name": "Synthetic walk", "calories_kcal": 60},
            ],
            "workout_calorie_subtotal_kcal": 310.5,
            "section_statuses": {"stats": {"status": "ok"}, "workouts": {"status": "ok"}},
        })

    def test_missing_measurements_are_null_and_zeroes_are_preserved(self):
        self.stats = {"calendarDate": DATE, "totalSteps": 0, "activeKilocalories": 0}
        no_calories = {key: value for key, value in WORKOUT.items() if key != "calories"}
        report = self.report([
            WORKOUT | {"calories": 0},
            no_calories | {"activityId": 18, "activityName": "Synthetic walk"},
        ], [])

        self.assertEqual(report["total_steps"], 0)
        self.assertEqual(report["active_calories_kcal"], 0)
        self.assertIsNone(report["total_calories_kcal"])
        self.assertIsNone(report["bmr_calories_kcal"])
        self.assertEqual(report["workouts"], [
            {"activity_id": 17, "name": "Synthetic run", "calories_kcal": 0},
            {"activity_id": 18, "name": "Synthetic walk", "calories_kcal": None},
        ])
        self.assertIsNone(report["workout_calorie_subtotal_kcal"])

    def test_confirmed_empty_workouts_have_zero_subtotal(self):
        report = self.report([])
        self.assertEqual(report["workouts"], [])
        self.assertEqual(report["workout_calorie_subtotal_kcal"], 0)
        self.assertEqual(report["section_statuses"]["workouts"], {"status": "ok"})
        self.assertEqual(self.request.call_count, 2)

    def test_missing_malformed_or_failed_first_page_preserves_daily_totals(self):
        for page, status in (
            (None, {"status": "unavailable"}),
            ({}, {"status": "failed", "error": "unexpected_response"}),
            (GarminConnectConnectionError("synthetic-private-workout-error"), {
                "status": "failed", "error": "request_failed",
            }),
        ):
            with self.subTest(page=type(page).__name__):
                report = self.report(page)
                self.assertEqual(report["total_calories_kcal"], 2160)
                self.assertIsNone(report["workouts"])
                self.assertIsNone(report["workout_calorie_subtotal_kcal"])
                self.assertEqual(report["section_statuses"]["workouts"], status)
                self.assertNotIn("synthetic-private", repr(report))

    def test_missing_malformed_or_failed_later_page_keeps_verified_workouts(self):
        first = [WORKOUT, WORKOUT | {"activityId": 15, "startTimeLocal": "2026-11-24 23:59:59"}]
        for page, error in (
            (None, "missing_page"),
            ({}, "unexpected_response"),
            (GarminConnectConnectionError("synthetic-private-page-error"), "request_failed"),
        ):
            with self.subTest(error=error):
                report = self.report(first, page)
                self.assertEqual(report["total_calories_kcal"], 2160)
                self.assertEqual(report["workouts"], [
                    {"activity_id": 17, "name": "Synthetic run", "calories_kcal": 250.5},
                ])
                self.assertIsNone(report["workout_calorie_subtotal_kcal"])
                self.assertEqual(report["section_statuses"]["workouts"], {"status": "failed", "error": error})
                self.assertNotIn("synthetic-private", repr(report))

    def test_page_limit_leaves_subtotal_unavailable_and_keeps_workouts(self):
        with patch.object(daily_steps_and_calories, "MAX_PAGINATED_REQUESTS", 2):
            report = self.report([WORKOUT], [WORKOUT | {"activityId": 18}])

        self.assertEqual(self.request.call_count, 3)
        self.assertEqual([workout["activity_id"] for workout in report["workouts"]], [17, 18])
        self.assertIsNone(report["workout_calorie_subtotal_kcal"])
        self.assertEqual(report["section_statuses"]["workouts"], {"status": "failed", "error": "pagination_limit"})

    def test_unknown_workout_date_keeps_verified_rows_and_leaves_subtotal_unavailable(self):
        report = self.report([WORKOUT, WORKOUT | {"startTimeLocal": None, "activityId": 18}], [])

        self.assertEqual(report["workouts"], [{"activity_id": 17, "name": "Synthetic run", "calories_kcal": 250.5}])
        self.assertIsNone(report["workout_calorie_subtotal_kcal"])
        self.assertEqual(report["section_statuses"]["workouts"], {"status": "failed", "error": "unexpected_response"})

    def test_daily_totals_from_a_different_date_do_not_discard_workouts(self):
        self.stats["calendarDate"] = "2026-11-24"
        report = self.report([WORKOUT], [])

        self.assertIsNone(report["total_steps"])
        self.assertIsNone(report["total_calories_kcal"])
        self.assertEqual(report["section_statuses"]["stats"], {"status": "failed", "error": "date_mismatch"})
        self.assertEqual(report["workout_calorie_subtotal_kcal"], 250.5)

    def test_pinned_summary_method_reports_empty_response_as_unavailable(self):
        self.stats = None
        report = self.report([])

        self.assertEqual(self.request.call_args_list[0].kwargs["params"], {"calendarDate": DATE})
        self.assertEqual(report["section_statuses"]["stats"], {"status": "unavailable"})
        self.assertIsNone(report["total_steps"])
        self.assertEqual(report["workout_calorie_subtotal_kcal"], 0)
