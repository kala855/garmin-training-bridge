"""Run the production stdio server with only synthetic Garmin inputs."""

import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

FIXTURES = Path(__file__).resolve().parent
sys.path.insert(0, str(FIXTURES.parents[1] / "scripts"))

import daily_report
import mcp_server
import smoke_test
from garminconnect import Garmin, GarminConnectAuthenticationError, GarminConnectConnectionError

DATE = "2026-11-25"
ACTIVITY_ID = 42


class MadridMidnight(datetime):
    @classmethod
    def now(cls, zone=None):
        return cls(2026, 11, 24, 23, 30, tzinfo=timezone.utc).astimezone(zone)


def fixture_api(scenario):
    data = json.loads((FIXTURES / "garmin_daily.json").read_text())
    api = Mock(spec=Garmin)
    api.garmin_connect_activities = "/activitylist-service/activities/search/activities"
    api.get_activities.return_value = data["activities"]
    api.get_sleep_data.side_effect = lambda date: data["sleep"] if date == DATE else None
    api.get_hrv_data.side_effect = lambda date: data["hrv"] if date == DATE else None
    api.get_activity_laps.side_effect = lambda activity_id: data["laps"] if activity_id == ACTIVITY_ID else None
    if scenario == "partial":
        api.get_sleep_data.side_effect = None
        api.get_sleep_data.return_value = None
        api.get_activity_laps.side_effect = GarminConnectConnectionError("synthetic-private-lap-error")
    if scenario == "rejected-session":
        api.get_activities.side_effect = GarminConnectAuthenticationError("synthetic-private-rejection")
    return api


def main(scenario):
    api = fixture_api(scenario)

    def fake_auth(*, interactive):
        assert not interactive
        logging.getLogger("garminconnect").error("synthetic-private-log")
        return api

    # The missing-session case exercises the real credential-free restore path.
    with (
        TemporaryDirectory() as directory,
        patch.object(smoke_test, "TOKEN_DIRECTORY", Path(directory) / "empty-session"),
        patch.object(mcp_server, "datetime", MadridMidnight),
        patch.object(daily_report, "datetime", MadridMidnight),
        patch("builtins.input", side_effect=AssertionError("unexpected credential prompt")),
        patch.object(smoke_test, "getpass", side_effect=AssertionError("unexpected hidden prompt")),
        patch.object(mcp_server, "authenticated_client", side_effect=(
            smoke_test.authenticated_client if scenario == "missing-session" else fake_auth
        )),
    ):
        mcp_server.main([])


if __name__ == "__main__":
    main(sys.argv[1])
