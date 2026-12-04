"""Exercise signed HTTP and stdio MCP requests with synthetic Garmin data."""

import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import asynccontextmanager, redirect_stdout
from datetime import datetime
from hashlib import sha256
from importlib.util import find_spec
from io import BytesIO, StringIO
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import patch
from zoneinfo import ZoneInfo

if find_spec("mcp") is None:
    raise unittest.SkipTest("Install the mcp extra to run the stdio integration tests.")

import httpx2
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client

from fixtures.mcp_fixture_server import (
    ACTIVITY_ID, DATE, FIXTURES, MadridMidnight, daily_report, fixture_api, mcp_server, smoke_test,
)
from demo_auth import DEMO_SCOPE, INVITED_SUBJECTS_ENV, DemoAuthConfigError

TOOL = "get_daily_training_report"
HEART_RATE = "get_intraday_heart_rate"
SCHEDULED_WORKOUTS = "get_scheduled_workouts"
STEPS_AND_CALORIES = "get_daily_steps_and_calories"
HEART_RATE_TIME = "2026-11-25T10:00:00Z"
HEART_RATE_MS = int(datetime.fromisoformat(HEART_RATE_TIME).timestamp() * 1000)
WRITER_SCOPES = "read:training-report write:workouts"
SEND_WORKOUT = "send_running_workout"
WORKOUT_ARGS = {"device_name": "fēnix E", "workout_name": "Synthetic run", "intervals": [{"duration_seconds": 480}]}
RESOURCE_ORIGIN = "https://garmin-demo.example.test"
RESOURCE = RESOURCE_ORIGIN + "/mcp"
ISSUER = "https://tenant.example.test/"
OWNER = "auth0|synthetic-owner"
INVITED = "google-oauth2|Synthetic-Invitee"
AUTH_ENV = {
    "GARMIN_DEMO_RESOURCE_URL": RESOURCE,
    "GARMIN_DEMO_AUTH0_ISSUER": ISSUER,
    "GARMIN_DEMO_OWNER_SUB": OWNER,
}
PILOT_ENV = AUTH_ENV | {INVITED_SUBJECTS_ENV: json.dumps([INVITED])}
METADATA_PATH = "/.well-known/oauth-protected-resource/mcp"
LIVE_SCOPE = "read:training-report"
EMPTY_COACH_SCHEDULE = {"data": {"workoutScheduleSummariesScalar": []}}


def write_session(path, token):
    path.touch(mode=0o600)
    path.write_text(json.dumps({"di_token": token}), encoding="utf-8")


class DemoHTTPTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.untrusted_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public_jwk = jwt.algorithms.RSAAlgorithm.to_jwk(cls.key.public_key(), as_dict=True)
        public_jwk.update(kid="fixture-key", alg="RS256", use="sig")
        cls.jwks = json.dumps({"keys": [public_jwk]}).encode()

    def signed_token(self, *, key=None, token_type="at+jwt", **overrides):
        now = int(time.time())
        claims = {
            "iss": ISSUER, "aud": RESOURCE, "sub": OWNER, "client_id": "fixture-client",
            "iat": now - 60, "exp": now + 300, "scope": DEMO_SCOPE,
        }
        return jwt.encode(
            claims | overrides, key or self.key, algorithm="RS256", headers={"kid": "fixture-key", "typ": token_type},
        )

    def serve_jwks(self, request, *, timeout):
        self.assertEqual(request.full_url, ISSUER + ".well-known/jwks.json")
        self.assertEqual(timeout, 5)
        return BytesIO(self.jwks)

    @asynccontextmanager
    async def live_client(self, app, subject, *, scopes=LIVE_SCOPE, **claims):
        headers = {"Authorization": f"Bearer {self.signed_token(sub=subject, scope=scopes, **claims)}"}
        async with (
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app), base_url=RESOURCE_ORIGIN, headers=headers,
            ) as http,
            Client(streamable_http_client("/mcp", http_client=http), read_timeout_seconds=5) as client,
        ):
            yield client

    def test_missing_or_invalid_configuration_fails_closed(self):
        for name in AUTH_ENV:
            with self.subTest(name=name), patch.dict(os.environ, AUTH_ENV | {name: ""}):
                with self.assertRaisesRegex(DemoAuthConfigError, name):
                    mcp_server.create_demo_http_app()
        with patch.dict(os.environ, AUTH_ENV | {"GARMIN_DEMO_RESOURCE_URL": "http://example.test/mcp"}):
            with self.assertRaisesRegex(DemoAuthConfigError, "GARMIN_DEMO_RESOURCE_URL"):
                mcp_server.create_demo_http_app()
        for value in (
            "", "[", "{}", "null", "[1]", '["no-provider"]', '["auth0|space here"]', r'["auth0|\ud800"]',
        ):
            with self.subTest(value=value), patch.dict(
                os.environ, AUTH_ENV | {INVITED_SUBJECTS_ENV: value},
            ):
                with self.assertRaisesRegex(DemoAuthConfigError, INVITED_SUBJECTS_ENV):
                    mcp_server.create_live_http_app()
                mcp_server.create_demo_http_app()

    async def test_rejects_unauthorized_calls_before_reading_report(self):
        with patch.dict(os.environ, PILOT_ENV):
            app = mcp_server.create_demo_http_app()

        cases = {
            "missing": (None, 401),
            "invalid": ("invalid-token", 401),
            "bad signature": (self.signed_token(key=self.untrusted_key), 401),
            "expired": (self.signed_token(exp=int(time.time()) - 1), 401),
            "wrong audience": (self.signed_token(aud="https://other.example.test/mcp"), 401),
            "wrong issuer": (self.signed_token(iss="https://other.example.test/"), 401),
            "non-owner": (self.signed_token(sub="auth0|another-user"), 401),
            "live invite cannot use demo": (self.signed_token(sub=INVITED), 401),
            "ID token": (self.signed_token(token_type="JWT"), 401),
            "missing scope": (self.signed_token(scope=""), 403),
        }
        with (
            patch("urllib.request.OpenerDirector.open", side_effect=self.serve_jwks),
            patch.object(mcp_server, "get_demo_training_report") as report,
        ):
            async with (
                app.router.lifespan_context(app),
                httpx2.AsyncClient(transport=httpx2.ASGITransport(app), base_url=RESOURCE_ORIGIN) as http,
            ):
                discovery = await http.get(METADATA_PATH)
                self.assertEqual(discovery.status_code, 200)
                metadata = discovery.json()
                self.assertEqual(metadata["authorization_servers"], [ISSUER])
                self.assertEqual(metadata["resource"], RESOURCE)
                self.assertEqual(metadata["scopes_supported"], [DEMO_SCOPE])
                for name, (token, status) in cases.items():
                    with self.subTest(name=name):
                        headers = {"Accept": "application/json, text/event-stream"}
                        if token is not None:
                            headers["Authorization"] = f"Bearer {token}"
                        response = await http.post("/mcp", headers=headers, json={
                            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                            "params": {"name": TOOL, "arguments": {"date": DATE, "activity_id": ACTIVITY_ID}},
                        })
                        self.assertEqual(response.status_code, status)
                        self.assertIn(
                            f'resource_metadata="{RESOURCE_ORIGIN}{METADATA_PATH}"',
                            response.headers["www-authenticate"],
                        )
                        self.assertNotIn("result", response.json())
            report.assert_not_called()

    async def test_lists_and_serves_only_the_fixture(self):
        with patch.dict(os.environ, AUTH_ENV):
            app = mcp_server.create_demo_http_app()
        post_responses = []

        async def check_response(response):
            if response.request.method == "POST":
                self.assertNotIn("mcp-session-id", response.headers)
                if response.status_code == 200:
                    self.assertEqual(response.headers["content-type"], "application/json")
                    post_responses.append(response)

        args = {"date": DATE, "activity_id": ACTIVITY_ID}
        with (
            patch("urllib.request.OpenerDirector.open", side_effect=self.serve_jwks),
            patch.object(mcp_server, "authenticated_client", side_effect=AssertionError) as authenticate,
        ):
            async with (
                app.router.lifespan_context(app),
                httpx2.AsyncClient(
                    transport=httpx2.ASGITransport(app),
                    event_hooks={"response": [check_response]},
                    base_url="http://127.0.0.1:8000",
                    headers={"Authorization": f"Bearer {self.signed_token()}"},
                ) as http,
                Client(streamable_http_client("/mcp", http_client=http), read_timeout_seconds=5) as client,
            ):
                listed = await client.list_tools()
                self.assertEqual([tool.name for tool in listed.tools], [TOOL])
                self.assertEqual(listed.tools[0].input_schema, mcp_server.TOOL.input_schema)
                self.assertEqual(listed.tools[0].output_schema, mcp_server.TOOL.output_schema)
                self.assertEqual(listed.tools[0].meta["securitySchemes"], [{"type": "oauth2", "scopes": [DEMO_SCOPE]}])
                result = await client.call_tool(TOOL, args)
                other = await client.call_tool(TOOL, {"date": "2026-11-24", "activity_id": 43})
                invalid = await client.call_tool(TOOL, {"date": "2026-02-30"})
                with patch.object(mcp_server, "DEMO_FIXTURE", FIXTURES / "missing.json"):
                    missing_fixture = await client.call_tool(TOOL, args)
                self.assertEqual((await http.get("/")).status_code, 404)
            authenticate.assert_not_called()

        self.assertGreaterEqual(len(post_responses), 2)
        self.assertFalse(result.is_error)
        report = result.structured_content
        self.assertEqual(json.loads(result.content[0].text), report)
        self.assertEqual(report["data_source"], "synthetic")
        self.assertEqual(report["summary"]["sleep"]["score_points"], 84)
        self.assertEqual(report["summary"]["hrv"], {
            "status": "BALANCED", "overnight_average_ms": 56, "weekly_average_ms": 50,
        })
        self.assertEqual(len(report["laps"]["items"]), 2)
        self.assertNotIn("synthetic-private", result.model_dump_json())
        self.assertEqual(other.structured_content["section_statuses"], {
            "activities": {"status": "ok"},
            "sleep": {"status": "unavailable"},
            "hrv": {"status": "unavailable"},
            "laps": {"status": "unavailable"},
        })
        self.assertTrue(invalid.is_error)
        self.assertIn("YYYY-MM-DD", invalid.content[0].text)
        self.assertTrue(missing_fixture.is_error)
        self.assertEqual(missing_fixture.content[0].text, "Could not build the synthetic Garmin fixture report.")

    async def test_live_http_checks_subject_scope_and_signed_token_before_loading_session(self):
        with patch.dict(os.environ, PILOT_ENV):
            app = mcp_server.create_live_http_app()

        invited_claims = {"scope": LIVE_SCOPE, "sub": INVITED}
        cases = {
            "owner without live scope": (self.signed_token(), 403),
            "approved invitee without live scope": (self.signed_token(sub=INVITED), 403),
            "uninvited": (self.signed_token(scope=LIVE_SCOPE, sub=INVITED.lower()), 401),
            "bad signature": (self.signed_token(key=self.untrusted_key, **invited_claims), 401),
            "expired": (self.signed_token(exp=int(time.time()) - 1, **invited_claims), 401),
            "wrong audience": (self.signed_token(aud="https://other.example.test/mcp", **invited_claims), 401),
            "wrong issuer": (self.signed_token(iss="https://other.example.test/", **invited_claims), 401),
            "ID token": (self.signed_token(token_type="JWT", **invited_claims), 401),
        }
        with (
            patch("urllib.request.OpenerDirector.open", side_effect=self.serve_jwks),
            patch.object(mcp_server, "authenticated_client") as authenticate,
        ):
            async with (
                app.router.lifespan_context(app),
                httpx2.AsyncClient(transport=httpx2.ASGITransport(app), base_url=RESOURCE_ORIGIN) as http,
            ):
                discovery = await http.get(METADATA_PATH)
                self.assertEqual(discovery.status_code, 200)
                metadata = discovery.json()
                self.assertEqual(metadata["scopes_supported"].pop(), "write:workouts")
                self.assertEqual(metadata["authorization_servers"], [ISSUER])
                self.assertEqual(metadata["resource"], RESOURCE)
                self.assertEqual(metadata["scopes_supported"], [LIVE_SCOPE])
                for tool_name in (TOOL, HEART_RATE, SCHEDULED_WORKOUTS, STEPS_AND_CALORIES):
                    for name, (token, status) in cases.items():
                        with self.subTest(tool=tool_name, name=name):
                            response = await http.post("/mcp", headers={
                                "Accept": "application/json, text/event-stream",
                                "Authorization": f"Bearer {token}",
                            }, json={
                                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                "params": {"name": tool_name, "arguments": {"date": DATE}},
                            })
                            self.assertEqual(response.status_code, status)
                            self.assertNotIn("result", response.json())
                            self.assertNotIn(token, response.text)
            authenticate.assert_not_called()

    async def test_live_heart_rate_rejects_four_dates_before_session_restore(self):
        with patch.dict(os.environ, PILOT_ENV):
            app = mcp_server.create_live_http_app()
        api = fixture_api("full")

        with (
            patch("urllib.request.OpenerDirector.open", side_effect=self.serve_jwks),
            patch.object(mcp_server, "load_report_session", return_value=(api, mcp_server.REAUTH_MESSAGE)) as restore,
        ):
            async with app.router.lifespan_context(app), self.live_client(app, OWNER) as client:
                result = await client.call_tool(HEART_RATE, {
                    "start": "2026-10-24T23:59:59+02:00",
                    "end": "2026-10-27T00:00:00.000001+01:00",
                })

        self.assertTrue(result.is_error)
        self.assertEqual(
            result.content[0].text, "Heart-rate windows can touch at most 3 Europe/Madrid calendar dates.",
        )
        restore.assert_not_called()
        api.get_heart_rates.assert_not_called()

    async def test_live_http_uses_saved_session_and_tags_the_report(self):
        with patch.dict(os.environ, AUTH_ENV):
            os.environ.pop(INVITED_SUBJECTS_ENV, None)
            app = mcp_server.create_live_http_app()

        api = fixture_api("full")
        api.get_scheduled_workouts_by_period.return_value = []
        api.query_garmin_graphql.return_value = EMPTY_COACH_SCHEDULE
        api.get_stats.return_value = {"calendarDate": DATE, "totalSteps": 8402}
        api.connectapi.return_value = []
        with (
            patch("urllib.request.OpenerDirector.open", side_effect=self.serve_jwks),
            patch.object(mcp_server, "authenticated_client", return_value=api) as authenticate,
            patch.object(mcp_server, "datetime", MadridMidnight),
        ):
            async with (
                app.router.lifespan_context(app),
                httpx2.AsyncClient(
                    transport=httpx2.ASGITransport(app),
                    base_url=RESOURCE_ORIGIN,
                    headers={"Authorization": f"Bearer {self.signed_token(scope=LIVE_SCOPE)}"},
                ) as http,
                Client(streamable_http_client("/mcp", http_client=http), read_timeout_seconds=5) as client,
            ):
                denied = await http.post("/mcp", headers={
                    "Accept": "application/json, text/event-stream",
                    "Authorization": f"Bearer {self.signed_token(sub=INVITED, scope=LIVE_SCOPE)}",
                }, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
                self.assertEqual(denied.status_code, 401)
                listed = await client.list_tools()
                self.assertEqual([tool.name for tool in listed.tools], [
                    TOOL, HEART_RATE, SCHEDULED_WORKOUTS, STEPS_AND_CALORIES,
                ])
                self.assertEqual(listed.tools[0].input_schema, mcp_server.TOOL.input_schema)
                self.assertEqual(listed.tools[0].output_schema, mcp_server.TOOL.output_schema)
                for tool in listed.tools:
                    self.assertTrue(tool.annotations.read_only_hint)
                    self.assertEqual(tool.meta["securitySchemes"], [{"type": "oauth2", "scopes": [LIVE_SCOPE]}])
                invalid = await client.call_tool(STEPS_AND_CALORIES, {"date": "2026-02-30"})
                self.assertTrue(invalid.is_error)
                self.assertIn("valid calendar date", invalid.content[0].text)
                authenticate.assert_not_called()
                result = await client.call_tool(TOOL, {})
                authenticate.assert_called_once_with(interactive=False)
                api.connectapi.assert_not_called()
                steps_result = await client.call_tool(STEPS_AND_CALORIES, {})
                self.assertEqual(authenticate.call_count, 2)
                authenticate.assert_called_with(interactive=False)
                scheduled = await client.call_tool(SCHEDULED_WORKOUTS, {})

        self.assertFalse(result.is_error)
        report = result.structured_content
        self.assertEqual(report["data_source"], "garmin_connect")
        self.assertEqual(report["requested_date"], DATE)
        self.assertEqual(report["timezone"], "Europe/Madrid")
        self.assertEqual(report["summary"]["sleep"]["score_points"], 84)
        self.assertNotIn("laps", report)
        api.get_activities.assert_called_once_with(start=0, limit=3)
        api.get_stats.assert_called_once_with(DATE)
        api.connectapi.assert_called_once_with(api.garmin_connect_activities, params={
            "startDate": DATE, "endDate": DATE, "start": "0", "limit": "20",
        })
        self.assertFalse(steps_result.is_error)
        self.assertEqual(steps_result.structured_content["data_source"], "garmin_connect")
        self.assertEqual(steps_result.structured_content["requested_date"], DATE)
        self.assertEqual(steps_result.structured_content["total_steps"], 8402)
        self.assertFalse(scheduled.is_error)
        self.assertEqual(scheduled.structured_content, {
            "requested_date": DATE, "timezone": "Europe/Madrid", "data_source": "garmin_connect",
            "workouts": [], "status": "unavailable",
        })
        api.get_scheduled_workouts_by_period.assert_called_once_with(DATE, DATE)

    async def test_live_http_loads_separate_sessions_for_concurrent_accounts(self):
        owner_token, invited_token = "synthetic-private-owner-session", "synthetic-private-invited-session"
        activity_ids = {owner_token: ACTIVITY_ID, invited_token: 99}
        heart_rates = {owner_token: 70, invited_token: 84}
        step_counts = {owner_token: 8402, invited_token: 3310}
        both_collecting = Barrier(2, timeout=3)

        def get_activities(api, *, start, limit):
            both_collecting.wait()
            return [{"activityId": activity_ids[api.client.di_token]}]

        def get_heart_rates(api, date):
            both_collecting.wait()
            return {"calendarDate": date, "heartRateValues": [[HEART_RATE_MS, heart_rates[api.client.di_token]]]}

        def get_stats(api, date):
            both_collecting.wait()
            return {"calendarDate": date, "totalSteps": step_counts[api.client.di_token]}

        def get_scheduled_workouts_by_period(api, start, end):
            self.assertEqual(start, end)
            both_collecting.wait()
            workout_id = activity_ids[api.client.di_token]
            return [{"calendarDate": start, "workout": {"workoutId": workout_id, "workoutSegments": []}}]

        def connectapi(api, path, *, params):
            self.assertEqual(path, api.garmin_connect_activities)
            self.assertEqual((params["startDate"], params["endDate"]), (DATE, DATE))
            if params["start"] == "20":
                return []
            self.assertEqual(params["start"], "0")
            return [{
                "activityId": activity_ids[api.client.di_token],
                "activityName": "Synthetic workout",
                "startTimeLocal": f"{DATE} 08:00:00",
                "calories": activity_ids[api.client.di_token],
            }]

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ, PILOT_ENV),
            patch("urllib.request.OpenerDirector.open", side_effect=self.serve_jwks),
            patch.object(smoke_test, "restore_saved_session", wraps=smoke_test.restore_saved_session) as restore,
            patch.object(smoke_test.Garmin, "_load_profile_and_settings"),
            patch.object(smoke_test.Garmin, "get_activities", get_activities),
            patch.object(smoke_test.Garmin, "get_heart_rates", get_heart_rates),
            patch.object(smoke_test.Garmin, "get_stats", get_stats),
            patch.object(smoke_test.Garmin, "get_scheduled_workouts_by_period", get_scheduled_workouts_by_period),
            patch.object(smoke_test.Garmin, "query_garmin_graphql", return_value=EMPTY_COACH_SCHEDULE),
            patch.object(smoke_test.Garmin, "connectapi", connectapi),
            patch.object(smoke_test.Garmin, "get_sleep_data", return_value=None),
            patch.object(smoke_test.Garmin, "get_hrv_data", return_value=None),
        ):
            base = Path(directory)
            owner_directory = base / "garmin"
            users_directory = base / "garmin-users"
            invited_directory = users_directory / sha256(INVITED.encode("utf-8")).hexdigest()
            for session_directory in (owner_directory, users_directory, invited_directory):
                session_directory.mkdir(mode=0o700)
            write_session(owner_directory / "garmin_tokens.json", owner_token)
            write_session(invited_directory / "garmin_tokens.json", invited_token)

            async def call(subject, tool_name):
                async with self.live_client(app, subject) as client:
                    return await client.call_tool(tool_name, {"date": DATE})

            with (
                patch.object(smoke_test, "TOKEN_DIRECTORY", owner_directory),
                patch.dict(os.environ, {"GARMIN_BRIDGE_DATA_DIR": directory}),
            ):
                app = mcp_server.create_live_http_app()
                async with app.router.lifespan_context(app):
                    owner_result, invited_result = await asyncio.gather(call(OWNER, TOOL), call(INVITED, TOOL))
                    owner_heart_rate, invited_heart_rate = await asyncio.gather(
                        call(OWNER, HEART_RATE), call(INVITED, HEART_RATE),
                    )
                    owner_steps, invited_steps = await asyncio.gather(
                        call(OWNER, STEPS_AND_CALORIES), call(INVITED, STEPS_AND_CALORIES),
                    )
                    owner_scheduled, invited_scheduled = await asyncio.gather(
                        call(OWNER, SCHEDULED_WORKOUTS), call(INVITED, SCHEDULED_WORKOUTS),
                    )

        self.assertCountEqual(
            [call.args for call in restore.call_args_list], [(owner_directory,), (invited_directory,)] * 4,
        )
        for result, expected in ((owner_result, ACTIVITY_ID), (invited_result, 99)):
            self.assertFalse(result.is_error)
            report = result.structured_content
            self.assertEqual(report["data_source"], "garmin_connect")
            self.assertEqual([a["activity_id"] for a in report["latest_activities_at_retrieval"]], [expected])
            self.assertNotIn("synthetic-private", result.model_dump_json())
        for result, bpm in ((owner_heart_rate, 70), (invited_heart_rate, 84)):
            self.assertFalse(result.is_error)
            report = result.structured_content
            self.assertEqual(report["data_source"], "garmin_connect")
            self.assertEqual(report["samples"], [{"timestamp": HEART_RATE_TIME, "bpm": bpm}])
            self.assertNotIn("synthetic-private", result.model_dump_json())
        for result, steps, activity in ((owner_steps, 8402, ACTIVITY_ID), (invited_steps, 3310, 99)):
            self.assertFalse(result.is_error)
            report = result.structured_content
            self.assertEqual(report["total_steps"], steps)
            self.assertEqual(report["workouts"], [{
                "activity_id": activity, "name": "Synthetic workout", "calories_kcal": activity,
            }])
            self.assertEqual(report["workout_calorie_subtotal_kcal"], activity)
            self.assertNotIn("synthetic-private", result.model_dump_json())
        for result, workout_id in ((owner_scheduled, ACTIVITY_ID), (invited_scheduled, 99)):
            self.assertFalse(result.is_error)
            self.assertEqual([workout["workout_id"] for workout in result.structured_content["workouts"]], [workout_id])
            self.assertNotIn("synthetic-private", result.model_dump_json())

    async def test_live_steps_and_calories_keeps_workouts_after_page_auth_failure(self):
        with patch.dict(os.environ, PILOT_ENV):
            app = mcp_server.create_live_http_app()
        api = fixture_api("full")
        api.get_stats.side_effect = smoke_test.GarminConnectConnectionError("synthetic-private-stats-error")
        api.connectapi.side_effect = [
            [{
                "activityId": ACTIVITY_ID,
                "activityName": "Synthetic run",
                "startTimeLocal": f"{DATE} 08:00:00",
                "calories": 90,
            }],
            smoke_test.GarminConnectAuthenticationError("synthetic-private-page-error"),
        ]
        with (
            patch("urllib.request.OpenerDirector.open", side_effect=self.serve_jwks),
            patch.object(mcp_server, "authenticated_client", return_value=api),
        ):
            async with app.router.lifespan_context(app), self.live_client(app, OWNER) as client:
                result = await client.call_tool(STEPS_AND_CALORIES, {"date": DATE})

        self.assertFalse(result.is_error)
        report = result.structured_content
        self.assertEqual(report["workouts"], [{
            "activity_id": ACTIVITY_ID, "name": "Synthetic run", "calories_kcal": 90,
        }])
        self.assertIsNone(report["workout_calorie_subtotal_kcal"])
        self.assertEqual(report["section_statuses"], {
            "stats": {"status": "failed", "error": "request_failed"},
            "workouts": {"status": "failed", "error": "authentication_failed"},
        })
        self.assertNotIn("synthetic-private", result.model_dump_json())

    async def test_workout_requires_the_signed_write_scope_and_valid_input_before_session_restore(self):
        with patch.dict(os.environ, PILOT_ENV):
            app = mcp_server.create_live_http_app()
        with (
            patch("urllib.request.OpenerDirector.open", side_effect=self.serve_jwks),
            patch.object(mcp_server, "authenticated_client") as authenticate,
        ):
            async with app.router.lifespan_context(app):
                async with self.live_client(app, OWNER, permissions=["write:workouts"]) as client:
                    listed = await client.list_tools()
                    self.assertNotIn(SEND_WORKOUT, [tool.name for tool in listed.tools])
                    denied = await client.call_tool(SEND_WORKOUT, WORKOUT_ARGS)
                    self.assertTrue(denied.is_error)
                    self.assertIn("permission write:workouts is required", denied.content[0].text)
                async with self.live_client(app, INVITED, scopes=WRITER_SCOPES) as client:
                    listed = await client.list_tools()
                    tool = next(tool for tool in listed.tools if tool.name == SEND_WORKOUT)
                    self.assertFalse(tool.annotations.read_only_hint)
                    self.assertFalse(tool.annotations.idempotent_hint)
                    self.assertEqual(tool.meta["securitySchemes"], [{"type": "oauth2", "scopes": WRITER_SCOPES.split()}])
                    bad_interval = await client.call_tool(SEND_WORKOUT, WORKOUT_ARGS | {
                        "intervals": [{"duration_seconds": -1, "distance_m": 800}],
                    })
                    bad_account = await client.call_tool(SEND_WORKOUT, WORKOUT_ARGS | {"account": OWNER})
                    self.assertTrue(bad_interval.is_error)
                    self.assertTrue(bad_account.is_error)
                    self.assertNotIn(OWNER, bad_account.model_dump_json())
            authenticate.assert_not_called()

    async def test_concurrent_workout_writes_use_the_signed_in_users_paired_devices(self):
        owner_token, invited_token = "synthetic-private-owner-session", "synthetic-private-invited-session"
        ids = {owner_token: (65, 101), invited_token: (79, 202)}
        both_uploading = Barrier(2, timeout=3)

        def get_devices(api):
            device_id, _ = ids[api.client.di_token]
            return [{"displayName": "fēnix E", "deviceId": device_id}]

        def upload(api, workout):
            both_uploading.wait()
            self.assertEqual(workout.workoutName, WORKOUT_ARGS["workout_name"])
            return {"workoutId": ids[api.client.di_token][1]}

        def push(api, workout_id, device_id):
            self.assertEqual((device_id, workout_id), ids[api.client.di_token])
            return [{"deviceId": device_id, "metaDataId": workout_id, "messageType": "workouts", "messageId": 10}]

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ, PILOT_ENV | {"GARMIN_BRIDGE_DATA_DIR": directory}),
            patch("urllib.request.OpenerDirector.open", side_effect=self.serve_jwks),
            patch.object(smoke_test.Garmin, "_load_profile_and_settings"),
            patch.object(smoke_test.Garmin, "get_devices", get_devices),
            patch.object(smoke_test.Garmin, "upload_running_workout", upload),
            patch.object(smoke_test.Garmin, "push_workout_to_device", push),
        ):
            base = Path(directory)
            owner_directory = base / "garmin"
            users_directory = base / "garmin-users"
            invited_directory = users_directory / sha256(INVITED.encode("utf-8")).hexdigest()
            for session_directory in (owner_directory, users_directory, invited_directory):
                session_directory.mkdir(mode=0o700)
            write_session(owner_directory / "garmin_tokens.json", owner_token)
            write_session(invited_directory / "garmin_tokens.json", invited_token)

            with patch.object(smoke_test, "TOKEN_DIRECTORY", owner_directory):
                app = mcp_server.create_live_http_app()
                async with (
                    app.router.lifespan_context(app),
                    self.live_client(app, OWNER, scopes=WRITER_SCOPES) as owner,
                    self.live_client(app, INVITED, scopes=WRITER_SCOPES) as invited,
                ):
                    cross_device = await invited.call_tool(SEND_WORKOUT, WORKOUT_ARGS | {
                        "device_id": 65, "device_name": None,
                    })
                    self.assertTrue(cross_device.is_error)
                    self.assertIn("No paired device", cross_device.content[0].text)
                    owner_result, invited_result = await asyncio.gather(
                        owner.call_tool(SEND_WORKOUT, WORKOUT_ARGS), invited.call_tool(SEND_WORKOUT, WORKOUT_ARGS),
                    )

        for result, token in ((owner_result, owner_token), (invited_result, invited_token)):
            self.assertFalse(result.is_error, result.content)
            device_id, workout_id = ids[token]
            self.assertEqual(result.structured_content, {
                "status": "queued", "queued": True, "device_id": device_id, "workout_id": workout_id,
                "data_source": "garmin_connect",
            })
            self.assertNotIn("synthetic-private", result.model_dump_json())

    async def test_live_tools_share_one_session_lock(self):
        loop = asyncio.get_running_loop()
        collecting_daily = asyncio.Event()
        waiting_for_session = asyncio.Event()
        release_daily = Event()
        lock_factory = mcp_server.anyio.Lock

        class ObservedLock:
            def __init__(self):
                self.lock = lock_factory()

            async def __aenter__(self):
                if self.lock.locked():
                    waiting_for_session.set()
                return await self.lock.__aenter__()

            async def __aexit__(self, *exc):
                return await self.lock.__aexit__(*exc)

        api = fixture_api("full")

        def get_activities(*, start, limit):
            loop.call_soon_threadsafe(collecting_daily.set)
            if not release_daily.wait(5):
                raise TimeoutError("The test did not release the daily report")
            return []

        api.get_activities.side_effect = get_activities
        api.get_heart_rates.return_value = {"calendarDate": DATE, "heartRateValues": [[HEART_RATE_MS, 70]]}
        api.get_stats.return_value = {"calendarDate": DATE, "totalSteps": 8402}
        api.connectapi.return_value = []
        with patch.dict(os.environ, PILOT_ENV), patch.object(mcp_server.anyio, "Lock", ObservedLock):
            app = mcp_server.create_live_http_app()

        with (
            patch("urllib.request.OpenerDirector.open", side_effect=self.serve_jwks),
            patch.object(mcp_server, "authenticated_client", return_value=api) as authenticate,
        ):
            async with (
                app.router.lifespan_context(app),
                self.live_client(app, OWNER) as daily_client,
                self.live_client(app, OWNER) as heart_rate_client,
                self.live_client(app, OWNER) as steps_client,
                asyncio.TaskGroup() as calls,
            ):
                daily = calls.create_task(daily_client.call_tool(TOOL, {"date": DATE}))
                try:
                    await asyncio.wait_for(collecting_daily.wait(), timeout=3)
                    heart_rate = calls.create_task(heart_rate_client.call_tool(HEART_RATE, {"date": DATE}))
                    await asyncio.wait_for(waiting_for_session.wait(), timeout=3)
                    waiting_for_session.clear()
                    steps = calls.create_task(steps_client.call_tool(STEPS_AND_CALORIES, {"date": DATE}))
                    await asyncio.wait_for(waiting_for_session.wait(), timeout=3)
                    authenticate.assert_called_once_with(interactive=False)
                    api.get_heart_rates.assert_not_called()
                    api.get_stats.assert_not_called()
                finally:
                    release_daily.set()

        self.assertFalse(daily.result().is_error)
        self.assertFalse(heart_rate.result().is_error)
        self.assertFalse(steps.result().is_error)
        self.assertEqual(authenticate.call_count, 3)

    async def test_live_http_invitee_session_errors_never_read_owner_session(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ, PILOT_ENV),
            patch("urllib.request.OpenerDirector.open", side_effect=self.serve_jwks),
            patch.object(smoke_test, "restore_saved_session", wraps=smoke_test.restore_saved_session) as restore,
            patch.object(smoke_test.Garmin, "_load_profile_and_settings") as load_profile,
            patch.object(smoke_test.Garmin, "get_activities", return_value=[]) as get_activities,
            patch.object(smoke_test.Garmin, "get_sleep_data", return_value=None),
            patch.object(smoke_test.Garmin, "get_hrv_data", return_value=None),
        ):
            base = Path(directory)
            owner_directory = base / "garmin"
            owner_directory.mkdir(mode=0o700)
            owner_file = owner_directory / "garmin_tokens.json"
            write_session(owner_file, "synthetic-private-owner-session")
            users_directory = base / "garmin-users"
            invited_directory = users_directory / sha256(INVITED.encode("utf-8")).hexdigest()
            invited_file = invited_directory / "garmin_tokens.json"

            with (
                patch.object(smoke_test, "TOKEN_DIRECTORY", owner_directory),
                patch.dict(os.environ, {"GARMIN_BRIDGE_DATA_DIR": directory}),
            ):
                app = mcp_server.create_live_http_app()
                async with app.router.lifespan_context(app), self.live_client(app, INVITED) as client:
                    async def check_session_error(
                        expected_reads=(), *, message=mcp_server.INVITED_REAUTH_MESSAGE, tool=TOOL,
                    ):
                        restore.reset_mock()
                        result = await client.call_tool(tool, {"date": DATE})
                        self.assertTrue(result.is_error)
                        self.assertEqual(result.content[0].text, message)
                        self.assertIsNone(result.structured_content)
                        self.assertNotIn("synthetic-private", result.model_dump_json())
                        self.assertEqual([call.args for call in restore.call_args_list], list(expected_reads))

                    with self.subTest(session="missing"):
                        await check_session_error()
                        await check_session_error(tool=HEART_RATE)
                        await check_session_error(tool=STEPS_AND_CALORIES)
                        self.assertFalse(users_directory.exists())
                    users_directory.mkdir(mode=0o700)
                    with self.subTest(session="symlinked directory"):
                        invited_directory.symlink_to(owner_directory, target_is_directory=True)
                        await check_session_error()
                        invited_directory.unlink()
                    invited_directory.mkdir(mode=0o700)
                    with self.subTest(session="missing token file"):
                        await check_session_error()
                        self.assertFalse(invited_file.exists())
                    with self.subTest(session="symlinked tokens"):
                        invited_file.symlink_to(owner_file)
                        await check_session_error()
                        invited_file.unlink()
                    with self.subTest(session="hardlinked tokens"):
                        os.link(owner_file, invited_file)
                        await check_session_error()
                        invited_file.unlink()
                    with self.subTest(session="non-private modes"):
                        write_session(invited_file, "synthetic-private-invited-session")
                        for path, unsafe, private in (
                            (base, 0o755, 0o700), (users_directory, 0o755, 0o700),
                            (invited_directory, 0o755, 0o700), (invited_file, 0o644, 0o600),
                        ):
                            with self.subTest(path=path.name):
                                path.chmod(unsafe)
                                await check_session_error()
                                path.chmod(private)
                    with self.subTest(session="malformed tokens"):
                        invited_file.write_text("synthetic-private-invalid-json", encoding="utf-8")
                        await check_session_error([(invited_directory,)])
                        load_profile.assert_not_called()
                    with self.subTest(session="Garmin rejected during restore"):
                        write_session(invited_file, "synthetic-private-invited-session")
                        load_profile.side_effect = smoke_test.GarminConnectAuthenticationError(
                            "synthetic-private-rejection"
                        )
                        await check_session_error([(invited_directory,)])
                        load_profile.assert_called_once()
                    with self.subTest(session="rate limited during restore"):
                        load_profile.side_effect = smoke_test.GarminConnectTooManyRequestsError(
                            "synthetic-private-rate-limit"
                        )
                        await check_session_error(
                            [(invited_directory,)],
                            message="Garmin rate limited or blocked access (HTTP 429/427). Wait before running again.",
                        )
                    with self.subTest(session="connection error during restore"):
                        load_profile.side_effect = smoke_test.GarminConnectConnectionError(
                            "synthetic-private-connection-error"
                        )
                        await check_session_error(
                            [(invited_directory,)],
                            message=(
                                "Could not connect to Garmin. Check your network and Garmin service status before retrying."
                            ),
                        )
                    with self.subTest(session="Garmin rejected during collection"):
                        load_profile.side_effect = None
                        get_activities.side_effect = smoke_test.GarminConnectAuthenticationError(
                            "synthetic-private-rejection"
                        )
                        await check_session_error([(invited_directory,)])
                        get_activities.assert_called_once()

    async def test_live_http_rejects_caller_supplied_account(self):
        with patch.dict(os.environ, PILOT_ENV):
            app = mcp_server.create_live_http_app()

        with (
            patch("urllib.request.OpenerDirector.open", side_effect=self.serve_jwks),
            patch.object(mcp_server, "authenticated_client") as authenticate,
        ):
            async with app.router.lifespan_context(app), self.live_client(app, INVITED) as client:
                result = await client.call_tool(TOOL, {"date": DATE, "account": OWNER})
                heart_rate = await client.call_tool(HEART_RATE, {"date": DATE, "account": OWNER})
                scheduled = await client.call_tool(SCHEDULED_WORKOUTS, {"date": DATE, "account": OWNER})
                bad_date = await client.call_tool(SCHEDULED_WORKOUTS, {"date": "2026-02-30"})
            authenticate.assert_not_called()
        self.assertTrue(result.is_error)
        self.assertEqual(result.content[0].text, "Only date and activity_id arguments are supported.")
        self.assertTrue(heart_rate.is_error)
        self.assertEqual(heart_rate.content[0].text, "Only date, start and end arguments are supported.")
        self.assertTrue(scheduled.is_error)
        self.assertEqual(scheduled.content[0].text, "Only date arguments are supported.")
        self.assertTrue(bad_date.is_error)
        self.assertIn("valid calendar date", bad_date.content[0].text)


class MCPServerTests(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def client(self, scenario):
        process = StdioServerParameters(
            command=sys.executable,
            args=[str(FIXTURES / "mcp_fixture_server.py"), scenario],
        )
        transport_errors = []

        async def receive_message(message):
            if isinstance(message, Exception):
                transport_errors.append(message)

        with tempfile.TemporaryFile(mode="w+") as stderr:
            transport = stdio_client(process, errlog=stderr)
            async with Client(
                transport, mode="legacy", read_timeout_seconds=10, message_handler=receive_message,
            ) as client:
                yield client
            self.assertEqual(transport_errors, [])
            stderr.seek(0)
            self.assertEqual(stderr.read(), "")

    async def test_list_and_call_matches_compact_cli(self):
        args = {"date": DATE, "activity_id": ACTIVITY_ID}
        async with self.client("full") as client:
            listed = await client.list_tools()
            self.assertEqual([tool.name for tool in listed.tools], [TOOL])
            tool = listed.tools[0]
            self.assertTrue(tool.annotations.read_only_hint)
            self.assertEqual(set(tool.input_schema["properties"]), set(args))
            result = await client.call_tool(TOOL, args)

        self.assertFalse(result.is_error)
        compact = result.structured_content
        self.assertEqual(json.loads(result.content[0].text), compact)
        with (
            tempfile.TemporaryDirectory() as workspace,
            patch.object(daily_report, "PROJECT_ROOT", Path(workspace)),
            patch.object(daily_report, "datetime", MadridMidnight),
            redirect_stdout(StringIO()),
        ):
            status = daily_report.export_daily(
                fixture_api("full"), DATE, ZoneInfo("Europe/Madrid"), compact=True, activity_id=ACTIVITY_ID,
            )
            cli_file = Path(workspace) / "output" / f"daily_{DATE}_compact.json"
            self.assertEqual(status, 0)
            self.assertEqual(json.loads(cli_file.read_text()), compact)
        self.assertEqual(compact["summary"]["sleep"]["score_points"], 84)
        self.assertEqual(compact["summary"]["sleep"]["stages"]["awake_seconds"], 0)
        self.assertIsNone(compact["summary"]["sleep"]["stages"]["rem_seconds"])
        self.assertEqual(compact["summary"]["hrv"], {
            "status": "BALANCED", "overnight_average_ms": 56, "weekly_average_ms": 50,
        })
        activity = compact["latest_activities_at_retrieval"][0]
        self.assertEqual(activity["workout_blocks"][0]["count"], 3)
        self.assertEqual([lap["lap_index"] for lap in compact["laps"]["items"]], [1, 2])
        self.assertNotIn("synthetic-private", result.model_dump_json())

    async def test_default_date_and_optional_laps(self):
        async with self.client("full") as client:
            default = await client.call_tool(TOOL)
            other_date = await client.call_tool(TOOL, {"date": "2026-11-24"})
        report = default.structured_content
        self.assertEqual(report["requested_date"], DATE)
        self.assertEqual(report["timezone"], "Europe/Madrid")
        self.assertEqual(report["retrieved_at"], "2026-11-25T00:30:00+01:00")
        self.assertNotIn("laps", report)
        self.assertNotIn("laps", report["section_statuses"])
        alternate = other_date.structured_content
        self.assertEqual(alternate["latest_activities_at_retrieval"], report["latest_activities_at_retrieval"])
        self.assertEqual(alternate["section_statuses"]["hrv"], {"status": "unavailable"})

    async def test_partial_failures_remain_in_the_report(self):
        async with self.client("partial") as client:
            result = await client.call_tool(TOOL, {"date": DATE, "activity_id": ACTIVITY_ID})
        self.assertFalse(result.is_error)
        report = result.structured_content
        self.assertEqual(report["section_statuses"], {
            "activities": {"status": "ok"},
            "sleep": {"status": "unavailable"},
            "hrv": {"status": "ok"},
            "laps": {"status": "failed", "error": "request_failed"},
        })
        self.assertIsNone(report["summary"]["sleep"]["duration_seconds"])
        self.assertEqual(report["summary"]["hrv"]["weekly_average_ms"], 50)
        self.assertIsNone(report["laps"]["items"])
        self.assertNotIn("synthetic-private", result.model_dump_json())

    async def test_missing_session_and_invalid_inputs_return_safe_errors(self):
        async with self.client("missing-session") as client:
            missing = await client.call_tool(TOOL, {"date": DATE})
            bad_date = await client.call_tool(TOOL, {"date": "2026-02-30"})
            bad_id = await client.call_tool(TOOL, {"activity_id": "synthetic-private-input"})
            extra = await client.call_tool(TOOL, {"unexpected": "synthetic-private-input"})
        self.assertTrue(missing.is_error)
        self.assertIsNone(missing.structured_content)
        self.assertIn("uv run python scripts/smoke_test.py", missing.content[0].text)
        self.assertTrue(bad_date.is_error)
        self.assertIn("YYYY-MM-DD", bad_date.content[0].text)
        self.assertTrue(bad_id.is_error)
        self.assertIn("positive integer", bad_id.content[0].text)
        self.assertNotIn("synthetic-private", bad_id.model_dump_json())
        self.assertTrue(extra.is_error)
        self.assertNotIn("synthetic-private", extra.model_dump_json())

    async def test_first_request_rejection_returns_reauthentication_command(self):
        async with self.client("rejected-session") as client:
            result = await client.call_tool(TOOL, {"date": DATE})
        self.assertTrue(result.is_error)
        self.assertIn("uv run python scripts/smoke_test.py", result.content[0].text)
        self.assertNotIn("synthetic-private", result.model_dump_json())
