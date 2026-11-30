"""Check intraday selection and sample normalization with synthetic Garmin data."""

import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import intraday_heart_rate
from garminconnect import Garmin, GarminConnectConnectionError, GarminConnectTooManyRequestsError


DATE = "2026-11-25"


def heart_rates(date, *samples):
    return {
        "calendarDate": date,
        "userProfilePK": "synthetic-private-account",
        "heartRateValues": [
            [round(datetime.fromisoformat(timestamp).timestamp() * 1000), bpm]
            for timestamp, bpm in samples
        ],
    }


class IntradayHeartRateTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock(spec=Garmin)

    def report(self, date=None, start=None, end=None):
        return intraday_heart_rate.collect_heart_rates(
            self.api, *intraday_heart_rate.select_window(date, start, end),
        )

    def test_default_date_uses_today_in_madrid(self):
        self.api.get_heart_rates.return_value = heart_rates(DATE)
        with patch.object(intraday_heart_rate, "datetime", wraps=datetime) as clock:
            clock.now.side_effect = (
                lambda zone: datetime.fromisoformat("2026-11-24T23:30:00Z").astimezone(zone)
            )
            report = self.report()
        self.api.get_heart_rates.assert_called_once_with(DATE)
        self.assertEqual(report["start"], "2026-11-24T23:00:00Z")
        self.assertEqual(report["end"], "2026-11-25T23:00:00Z")

    def test_calendar_date_filters_and_sorts_samples_with_gaps(self):
        self.api.get_heart_rates.return_value = heart_rates(
            DATE,
            ("2026-11-25T23:00:00Z", 90),
            ("2026-11-25T20:08:00.125Z", 81),
            ("2026-11-25T20:03:00Z", None),
            ("2026-11-24T22:59:59.999Z", 55),
            ("2026-11-24T23:00:00Z", 62),
            ("2026-11-25T20:00:00Z", 0),
        )
        report = self.report(DATE)
        self.api.get_heart_rates.assert_called_once_with(DATE)
        self.assertEqual(report["day_statuses"], {DATE: {"status": "ok"}})
        self.assertEqual(report["samples"], [
            {"timestamp": "2026-11-24T23:00:00Z", "bpm": 62},
            {"timestamp": "2026-11-25T20:00:00Z", "bpm": None},
            {"timestamp": "2026-11-25T20:03:00Z", "bpm": None},
            {"timestamp": "2026-11-25T20:08:00.125000Z", "bpm": 81},
        ])
        self.assertNotIn("synthetic-private", repr(report))

    def test_window_crosses_madrid_midnight_and_deduplicates_readings(self):
        self.api.get_heart_rates.side_effect = [
            heart_rates(
                "2026-11-24", ("2026-11-24T22:57:59.999Z", 65),
                ("2026-11-24T22:58:00Z", 67), ("2026-11-24T23:00:00Z", 70),
            ),
            heart_rates(
                DATE, ("2026-11-24T23:00:00Z", None),
                ("2026-11-24T23:01:00Z", 72), ("2026-11-24T23:02:00Z", 75),
            ),
        ]
        report = self.report(start="2026-11-24T22:58:00Z", end="2026-11-24T18:02:00-05:00")
        self.assertEqual(self.api.get_heart_rates.call_args_list, [call("2026-11-24"), call(DATE)])
        self.assertEqual(report["samples"], [
            {"timestamp": "2026-11-24T22:58:00Z", "bpm": 67},
            {"timestamp": "2026-11-24T23:00:00Z", "bpm": 70},
            {"timestamp": "2026-11-24T23:01:00Z", "bpm": 72},
        ])

    def test_window_ending_at_madrid_midnight_does_not_fetch_next_day(self):
        self.api.get_heart_rates.return_value = heart_rates("2026-11-24", ("2026-11-24T23:00:00Z", 70))
        report = self.report(start="2026-11-24T23:58+01:00", end="2026-11-25T00:00+01:00")
        self.api.get_heart_rates.assert_called_once_with("2026-11-24")
        self.assertEqual(report["samples"], [])
        self.assertEqual(report["day_statuses"], {"2026-11-24": {"status": "unavailable"}})

    def test_three_date_window_through_fall_back_ends_at_madrid_midnight(self):
        days = ("2026-10-24", "2026-10-25", "2026-10-26")
        self.api.get_heart_rates.side_effect = lambda day: heart_rates(day, (f"{day}T08:00:00Z", 70))

        report = self.report(start="2026-10-24T00:00:00+02:00", end="2026-10-27T00:00:00+01:00")

        self.assertEqual(self.api.get_heart_rates.call_args_list, [call(day) for day in days])
        self.assertEqual(report["day_statuses"], {day: {"status": "ok"} for day in days})
        self.assertEqual(report["samples"], [{"timestamp": f"{day}T08:00:00Z", "bpm": 70} for day in days])

    def test_madrid_calendar_date_covers_short_and_long_dst_days(self):
        for day, start, end in (
            ("2026-03-29", "2026-03-28T23:00:00Z", "2026-03-29T22:00:00Z"),
            ("2026-10-25", "2026-10-24T22:00:00Z", "2026-10-25T23:00:00Z"),
        ):
            with self.subTest(day=day):
                self.api.get_heart_rates.reset_mock()
                self.api.get_heart_rates.return_value = heart_rates(day, (start, 64), (end, 80))
                report = self.report(day)
                self.api.get_heart_rates.assert_called_once_with(day)
                self.assertEqual((report["start"], report["end"]), (start, end))
                self.assertEqual(report["samples"], [{"timestamp": start, "bpm": 64}])

    def test_fall_back_preserves_both_occurrences_of_a_local_time(self):
        self.api.get_heart_rates.return_value = heart_rates(
            "2026-10-25", ("2026-10-25T02:30:00+01:00", 73), ("2026-10-25T02:30:00+02:00", 62),
        )
        report = self.report(start="2026-10-25T02:25:00+02:00", end="2026-10-25T02:35:00+01:00")
        self.api.get_heart_rates.assert_called_once_with("2026-10-25")
        self.assertEqual(report["samples"], [
            {"timestamp": "2026-10-25T00:30:00Z", "bpm": 62},
            {"timestamp": "2026-10-25T01:30:00Z", "bpm": 73},
        ])

    def test_invalid_selections_fail_before_garmin_io(self):
        start = "2026-11-25T12:00:00+01:00"
        end = "2026-11-25T14:00:00+01:00"
        for arguments in (
            {"date": "2026-02-30"},
            {"start": start},
            {"end": end},
            {"date": DATE, "start": start, "end": end},
            {"start": "2026-11-25T12:00:00", "end": end},
            {"start": "2026-11-25T12:00:00+01:65", "end": end},
            {"start": start, "end": "2026-11-25T11:00:00Z"},
            {"start": start, "end": "2026-11-25T11:59:59+01:00"},
        ):
            with self.subTest(arguments=arguments), self.assertRaises(intraday_heart_rate.HeartRateInputError):
                self.report(**arguments)
        self.api.get_heart_rates.assert_not_called()

    def test_null_response_from_the_pinned_client_is_unavailable(self):
        api = Garmin(retry_attempts=0)
        api.display_name = "synthetic-user"
        with patch.object(api, "connectapi", return_value=None) as request:
            report = intraday_heart_rate.collect_heart_rates(
                api, *intraday_heart_rate.select_window(DATE, None, None),
            )
        request.assert_called_once()
        self.assertEqual(request.call_args.kwargs["params"], {"date": DATE})
        self.assertEqual(report["samples"], [])
        self.assertEqual(report["day_statuses"], {DATE: {"status": "unavailable"}})

    def test_missing_data_and_request_errors_are_distinct_with_partial_results(self):
        self.api.get_heart_rates.side_effect = [
            {"calendarDate": "2026-11-24", "heartRateValues": None, "restingHeartRate": 55},
            GarminConnectConnectionError("synthetic-private-error"),
            heart_rates("2026-11-26", ("2026-11-26T06:00:00Z", 68)),
        ]
        report = self.report(start="2026-11-24T12:00:00+01:00", end="2026-11-26T12:00:00+01:00")
        self.assertEqual(report["day_statuses"], {
            "2026-11-24": {"status": "unavailable"},
            DATE: {"status": "failed", "error": "request_failed"},
            "2026-11-26": {"status": "ok"},
        })
        self.assertEqual(report["samples"], [{"timestamp": "2026-11-26T06:00:00Z", "bpm": 68}])
        self.assertNotIn("synthetic-private", repr(report))

    def test_invalid_series_and_rate_limit_are_reported_separately(self):
        self.api.get_heart_rates.side_effect = [
            {"calendarDate": "2026-11-24", "heartRateValues": "synthetic-private-unexpected"},
            GarminConnectTooManyRequestsError("synthetic-private-rate-limit"),
        ]
        report = self.report(start="2026-11-24T12:00:00+01:00", end="2026-11-26T12:00:00+01:00")
        self.assertEqual(self.api.get_heart_rates.call_args_list, [call("2026-11-24"), call(DATE)])
        self.assertEqual(report["samples"], [])
        self.assertEqual(report["day_statuses"], {
            "2026-11-24": {"status": "failed", "error": "unexpected_response"},
            DATE: {"status": "failed", "error": "rate_limited"},
            "2026-11-26": {"status": "skipped", "error": "rate_limited"},
        })
        self.assertNotIn("synthetic-private", repr(report))
