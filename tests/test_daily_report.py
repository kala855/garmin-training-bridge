"""Offline checks using synthetic Garmin responses and a temporary output directory."""

import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import daily_report
from garminconnect import Garmin, GarminConnectConnectionError, GarminConnectTooManyRequestsError


DATE = "2026-11-25"
ACTIVITY_ID = 25185837196


class DailyReportTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock(spec=Garmin)
        self.api.get_activities.return_value = []
        self.api.get_sleep_data.return_value = None
        self.api.get_hrv_data.return_value = None
        self.api.get_activity_laps.return_value = None
        workspace = self.enterContext(tempfile.TemporaryDirectory())
        self.output = Path(workspace) / "output"
        self.enterContext(patch.object(daily_report, "PROJECT_ROOT", Path(workspace)))
        self.auth = self.enterContext(patch.object(daily_report, "authenticated_client", return_value=self.api))

    def run_command(self, *args):
        self.stdout, self.stderr = StringIO(), StringIO()
        with (
            patch.object(sys, "argv", ["daily_report.py", "--date", DATE, *args]),
            redirect_stdout(self.stdout),
            redirect_stderr(self.stderr),
        ):
            result = daily_report.main()
        self.auth.assert_called_once_with()
        return result

    def report(self, suffix=""):
        return json.loads((self.output / f"daily_{DATE}{suffix}.json").read_text())

    def test_default_writes_only_legacy_report(self):
        self.assertEqual(self.run_command(), 0)
        self.api.get_activities.assert_called_once_with(start=0, limit=3)
        self.api.get_sleep_data.assert_called_once_with(DATE)
        self.api.get_hrv_data.assert_called_once_with(DATE)
        self.api.get_activity_laps.assert_not_called()
        self.assertEqual([p.name for p in self.output.iterdir()], [f"daily_{DATE}.json"])
        self.assertEqual(set(self.report()), {
            "requested_date", "timezone", "retrieved_at", "activities", "sleep", "hrv", "summary",
        })

    def test_compact_allowlist_and_distinct_laps(self):
        private = {
            "ownerId": "private-owner", "deviceId": "private-device",
            "ownerProfileImageUrlSmall": "https://example.invalid/private-profile",
            "startLatitude": 22.345678, "startLongitude": 33.456789,
            "route": ["private-route"], "samples": ["private-samples"],
        }
        hiit = {
            **private, "activityId": 7, "activityType": {"typeKey": "hiit", **private},
            "duration": 3111, "distance": 0, "averageSpeed": 0,
            "hrTimeInZone_1": 137.999, "hrTimeInZone_2": 96.001, "hrTimeInZone_3": 237.994,
            "hrTimeInZone_4": 406.006, "hrTimeInZone_5": 0,
        }
        run = {
            **private, "activityId": ACTIVITY_ID, "activityName": "Threshold run",
            "activityType": {"typeKey": "running"}, "startTimeLocal": "2026-11-24 08:00:00",
            "duration": 1250, "distance": 5000, "averageSpeed": 4, "averageHR": 155, "maxHR": 174,
            "averageRunningCadenceInStepsPerMinute": 178, "anaerobicTrainingEffect": 0,
            "aerobicTrainingEffect": 3.4, "activityTrainingLoad": 88,
            "splitSummaries": [{**private, "splitType": "INTERVAL_ACTIVE", "noOfSplits": 3,
                                "distance": 3000, "duration": 720}],
        }
        self.api.get_activities.return_value = [hiit, run]
        self.api.get_sleep_data.return_value = {
            **private, "dailySleepDTO": {**private, "calendarDate": DATE, "sleepTimeSeconds": 28000},
            "sleepLevels": [{"samples": ["private-sleep-series"]}],
        }
        self.api.get_hrv_data.return_value = {
            **private, "hrvSummary": {**private, "calendarDate": DATE, "weeklyAvg": 47,
                                     "lastNightAvg": 52, "status": "BALANCED"},
            "hrvReadings": [{"samples": ["private-hrv-series"]}],
        }
        lap_payload = {"lapDTOs": [{**private, "lapIndex": 1, "duration": 240, "distance": 1000}]}
        self.api.get_activity_laps.return_value = lap_payload
        self.assertEqual(self.run_command("--compact", "--activity-id", str(ACTIVITY_ID)), 0)
        self.api.get_activity_laps.assert_called_once_with(ACTIVITY_ID)

        compact = self.report("_compact")
        self.assertEqual(set(compact), {
            "requested_date", "timezone", "retrieved_at", "summary",
            "latest_activities_at_retrieval", "section_statuses", "laps",
        })
        compact_hiit, compact_run = compact["latest_activities_at_retrieval"]
        self.assertEqual(set(compact_run), {
            "activity_id", "name", "sport", "start_time_local", "start_time_gmt",
            "duration_seconds", "distance_m", "average_pace", "average_hr_bpm", "max_hr_bpm",
            "cadence", "training_effect", "training_load", "hr_zone_seconds", "workout_blocks",
        })
        self.assertEqual(compact_hiit["hr_zone_seconds"], {
            "z1": 137.999, "z2": 96.001, "z3": 237.994, "z4": 406.006, "z5": 0,
        })
        self.assertEqual(compact_hiit["distance_m"], 0)
        self.assertIsNone(compact_hiit["average_pace"])
        self.assertIsNone(compact_run["hr_zone_seconds"]["z1"])
        self.assertEqual(compact_run["average_pace"], {"value": 250, "unit": "s/km"})
        self.assertEqual(compact_run["cadence"], {"average": 178, "max": None, "unit": "steps/min"})
        self.assertEqual(compact_run["training_effect"]["anaerobic"], 0)
        self.assertEqual(compact_run["workout_blocks"][0]["count"], 3)
        self.assertEqual(compact["laps"]["items"][0]["lap_index"], 1)
        self.assertEqual(compact["summary"]["hrv"]["weekly_average_ms"], 47)
        self.assertEqual(compact["section_statuses"]["laps"], {"status": "ok"})
        exported = json.dumps(compact)
        for forbidden in (*private, "private-", "22.345678", "33.456789", "sleepLevels", "hrvReadings", "response"):
            self.assertNotIn(forbidden, exported)
        raw = self.report()
        self.assertEqual(compact["retrieved_at"], raw["retrieved_at"])
        self.assertEqual(raw["activities"]["response"], [hiit, run])
        self.assertEqual(raw["laps"]["response"], lap_payload)

    def test_lap_failure_preserves_daily_results(self):
        self.api.get_activities.return_value = [{"activityId": 7}]
        self.api.get_activity_laps.side_effect = GarminConnectConnectionError("private-server-body")
        self.assertEqual(self.run_command("--compact", "--activity-id", str(ACTIVITY_ID)), 1)
        compact = self.report("_compact")
        self.assertEqual(compact["latest_activities_at_retrieval"][0]["activity_id"], 7)
        self.assertEqual(compact["section_statuses"]["laps"], {"status": "failed", "error": "request_failed"})
        self.assertEqual(compact["laps"], {"activity_id": ACTIVITY_ID, "items": None})
        self.assertEqual(self.report()["activities"]["status"], "ok")
        self.assertIn("Laps: failed", self.stderr.getvalue())
        self.assertNotIn("private-server-body", self.stderr.getvalue())

    def test_compact_only_keeps_weekly_hrv_with_missing_overnight_data(self):
        self.api.get_hrv_data.return_value = {"hrvSummary": {"calendarDate": DATE, "weeklyAvg": 47}}
        self.assertEqual(self.run_command("--compact"), 0)
        self.api.get_activity_laps.assert_not_called()
        compact = self.report("_compact")
        self.assertNotIn("laps", compact)
        self.assertEqual(compact["section_statuses"]["hrv"], {"status": "ok"})
        self.assertEqual(compact["section_statuses"]["sleep"], {"status": "unavailable"})
        self.assertEqual(compact["summary"]["hrv"], {
            "overnight_average_ms": None, "weekly_average_ms": 47, "status": None,
        })

    def test_laps_only_stores_raw_response_separately_from_daily_sections(self):
        lap_payload = {"lapDTOs": []}
        self.api.get_activity_laps.return_value = lap_payload
        self.assertEqual(self.run_command("--activity-id", str(ACTIVITY_ID)), 0)
        self.assertEqual(self.report()["laps"], {
            "activity_id": ACTIVITY_ID, "status": "unavailable", "response": lap_payload,
        })
        self.assertEqual([p.name for p in self.output.iterdir()], [f"daily_{DATE}.json"])

    def test_daily_rate_limit_skips_optional_lap_request(self):
        self.api.get_sleep_data.side_effect = GarminConnectTooManyRequestsError()
        self.assertEqual(self.run_command("--compact", "--activity-id", str(ACTIVITY_ID)), 1)
        self.api.get_hrv_data.assert_not_called()
        self.api.get_activity_laps.assert_not_called()
        statuses = self.report("_compact")["section_statuses"]
        self.assertEqual(statuses["sleep"], {"status": "failed", "error": "rate_limited"})
        self.assertEqual(statuses["laps"], {"status": "skipped", "error": "rate_limited"})

    def test_pinned_lap_method_uses_laps_subresource(self):
        api = Garmin(retry_attempts=0)
        path = f"/activity-service/activity/{ACTIVITY_ID}/laps"
        with patch.object(api.client, "connectapi", return_value={"lapDTOs": []}) as request:
            self.assertEqual(daily_report.fetch_laps(api, ACTIVITY_ID, None)["status"], "unavailable")
        request.assert_called_once_with(path)
