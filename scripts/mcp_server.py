#!/usr/bin/env python3
"""Serve Garmin reports over stdio or authenticated HTTP."""

import argparse
import json
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import anyio
from mcp.server import Server
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.stdio import stdio_server
from mcp_types import CallToolResult, ListToolsResult, TextContent, Tool, ToolAnnotations
from pydantic import ValidationError

from compact_report import build_compact_report
from daily_report import TIMEZONE, calendar_date, collect_daily
from daily_steps_and_calories import collect_steps_and_calories
from intraday_heart_rate import (
    MAX_WINDOW_DATES, TIMESTAMP_PATTERN, HeartRateInputError, collect_heart_rates, select_window,
)
from scheduled_workouts import collect_scheduled_workouts
from smoke_test import (
    GARMIN_ERRORS, SmokeTestError, authenticated_client, garmin_error, invited_token_directory,
    validate_invited_token_store,
)
from running_workouts import SendWorkoutRequest, WorkoutInputError, build_running_workout, send_workout

REAUTH_COMMAND = "uv run python scripts/smoke_test.py"
REAUTH_MESSAGE = f"No usable saved Garmin session. Run {REAUTH_COMMAND} in your terminal, then retry."
INVITED_REAUTH_MESSAGE = (
    "No usable Garmin session for your account. Ask the bridge administrator to link or renew it."
)
REPORT_FAILURE = (
    "Could not build the Garmin report. Check the local installation with uv sync --locked --extra mcp."
)
DEMO_FIXTURE = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "garmin_daily.json"
DEMO_DATE = "2026-11-25"
DEMO_ACTIVITY_ID = 42
LIVE_SCOPE = "read:training-report"
WORKOUT_WRITE_SCOPE = "write:workouts"
TOOL = Tool(
    name="get_daily_training_report",
    description=(
        "Read the compact Garmin report using the saved session. The date selects sleep and HRV. "
        "Activities are the latest at retrieval time. Supply an activity ID to include individual laps."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "date": {
                "type": ["string", "null"],
                "pattern": "^[0-9]{4}-[0-9]{2}-[0-9]{2}$",
                "description": "Sleep and HRV date in YYYY-MM-DD. Defaults to today in Europe/Madrid.",
            },
            "activity_id": {
                "type": ["integer", "null"],
                "minimum": 1,
                "description": "Garmin activity ID for optional individual laps.",
            },
        },
        "additionalProperties": False,
    },
    output_schema={"type": "object"},
    annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=True),
)
HEART_RATE_TOOL = Tool(
    name="get_intraday_heart_rate",
    description=(
        "Read recorded Garmin heart-rate samples in UTC. Supply a calendar date or a window that "
        f"touches at most {MAX_WINDOW_DATES} {TIMEZONE} calendar dates. "
        "The window includes start and excludes end. Null BPM values mark gaps in the series."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "date": {
                **TOOL.input_schema["properties"]["date"],
                "description": "Calendar date in YYYY-MM-DD. Defaults to today in Europe/Madrid.",
            },
            "start": {
                "type": ["string", "null"],
                "pattern": TIMESTAMP_PATTERN,
                "description": "Window start as an ISO 8601 timestamp with an explicit UTC offset.",
            },
            "end": {
                "type": ["string", "null"],
                "pattern": TIMESTAMP_PATTERN,
                "description": "Window end as an ISO 8601 timestamp with an explicit UTC offset.",
            },
        },
        "additionalProperties": False,
    },
    output_schema={
        "type": "object",
        "properties": {
            "samples": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"timestamp": {"type": "string"}, "bpm": {"type": ["number", "null"]}},
                    "required": ["timestamp", "bpm"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["samples"],
    },
    annotations=TOOL.annotations,
)
SCHEDULED_WORKOUTS_TOOL = Tool(
    name="get_scheduled_workouts",
    description=(
        "Read scheduled workouts, including Garmin Coach and adaptive-plan workouts Garmin has published "
        "for the selected date. Includes available workout estimates, intervals, pace and heart-rate targets."
    ),
    input_schema={
        "type": "object",
        "properties": {"date": HEART_RATE_TOOL.input_schema["properties"]["date"]},
        "additionalProperties": False,
    },
    output_schema={"type": "object"},
    annotations=TOOL.annotations,
)
STEPS_AND_CALORIES_TOOL = Tool(
    name="get_daily_steps_and_calories",
    description=(
        "Read Garmin's total steps and daily total, active, and basal metabolic rate calories in kcal. "
        "Includes workouts from the selected date and a separate workout calorie subtotal."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "date": {
                **TOOL.input_schema["properties"]["date"],
                "description": "Calendar date in YYYY-MM-DD. Defaults to today in Europe/Madrid.",
            },
        },
        "additionalProperties": False,
    },
    output_schema={"type": "object"},
    annotations=TOOL.annotations,
)
DEMO_TOOL = TOOL.model_copy(update={
    "description": (
        "Read a synthetic Garmin report from a local fixture. "
        f"Use date {DEMO_DATE} for sleep and HRV and activity ID {DEMO_ACTIVITY_ID} for individual laps."
    ),
    "annotations": TOOL.annotations.model_copy(update={"open_world_hint": False}),
})
SEND_WORKOUT_TOOL = Tool(
    name="send_running_workout",
    description=(
        "Create a running workout in Garmin Connect and queue it for your paired device. "
        "Select one device by ID or unique name. To retry queueing a saved workout, supply its workout ID "
        "and the device selector. A queued workout appears after the device syncs."
    ),
    input_schema=SendWorkoutRequest.model_json_schema(),
    output_schema={"type": "object"},
    annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True,
    ),
)


class ReportError(Exception):
    """A report failure with a message safe to return to the client."""


def report_selection(date: str | None, activity_id: int | None) -> tuple[str, ZoneInfo]:
    if date is not None and not isinstance(date, str):
        raise ReportError("Date must be a valid calendar date in YYYY-MM-DD format.")
    if activity_id is not None and (type(activity_id) is not int or activity_id <= 0):
        raise ReportError("Activity ID must be a positive integer.")
    try:
        zone = ZoneInfo(TIMEZONE)
        requested = datetime.now(zone).date() if date is None else calendar_date(date)
    except argparse.ArgumentTypeError as error:
        raise ReportError(str(error)) from None
    except ZoneInfoNotFoundError:
        raise ReportError(f"Local timezone data for {TIMEZONE} is unavailable.") from None
    return requested.isoformat(), zone


def load_report_session(token_directory: Path | None):
    if os.name != "posix":
        raise ReportError("Garmin session storage requires POSIX file permissions (Linux/macOS).")
    reauth_message = REAUTH_MESSAGE if token_directory is None else INVITED_REAUTH_MESSAGE

    try:
        if token_directory is None:
            api = authenticated_client(interactive=False)
        else:
            validate_invited_token_store(token_directory)
            api = authenticated_client(interactive=False, token_directory=token_directory)
    except GARMIN_ERRORS as error:
        code, message = garmin_error(error)
        if code == "authentication_failed":
            message = reauth_message
        raise ReportError(message) from None
    except (OSError, SmokeTestError):
        if token_directory is not None:
            raise ReportError(reauth_message) from None
        raise ReportError(
            f"Could not access the Garmin session store. Check its ownership and permissions, "
            f"then run {REAUTH_COMMAND} in your terminal and retry."
        ) from None
    return api, reauth_message


def check_report_authentication(statuses, reauth_message: str) -> None:
    if any(section.get("error") == "authentication_failed" for section in statuses) and not any(
        section["status"] in ("ok", "unavailable") for section in statuses
    ):
        raise ReportError(reauth_message)


def get_daily_training_report(
    date: str | None = None, activity_id: int | None = None, token_directory: Path | None = None,
) -> dict:
    """Collect the same compact fields as the CLI, using saved credentials only."""
    requested, zone = report_selection(date, activity_id)
    api, reauth_message = load_report_session(token_directory)
    report = build_compact_report(collect_daily(api, requested, zone, activity_id=activity_id))
    check_report_authentication(report["section_statuses"].values(), reauth_message)
    return report


def get_intraday_heart_rate(
    date: str | None = None, start: str | None = None, end: str | None = None,
    *, token_directory: Path | None = None,
) -> dict:
    try:
        window_start, window_end, days = select_window(date, start, end)
    except HeartRateInputError as error:
        raise ReportError(str(error)) from None
    api, reauth_message = load_report_session(token_directory)
    report = collect_heart_rates(api, window_start, window_end, days)
    check_report_authentication(report["day_statuses"].values(), reauth_message)
    return report


def get_scheduled_workouts(date: str | None = None, *, token_directory: Path | None = None) -> dict:
    requested, _ = report_selection(date, activity_id=None)
    api, reauth_message = load_report_session(token_directory)
    report = collect_scheduled_workouts(api, requested)
    if not report["workouts"]:
        check_report_authentication((report,), reauth_message)
    return report


def get_daily_steps_and_calories(date: str | None = None, *, token_directory: Path | None = None) -> dict:
    requested, _ = report_selection(date, activity_id=None)
    api, reauth_message = load_report_session(token_directory)
    report = collect_steps_and_calories(api, requested)
    if not report["workouts"]:
        check_report_authentication(report["section_statuses"].values(), reauth_message)
    return report


def send_running_workout(*, token_directory: Path | None = None, **arguments) -> dict:
    try:
        request = SendWorkoutRequest.model_validate(arguments)
        workout = build_running_workout(request) if request.workout_id is None else None
        api, reauth_message = load_report_session(token_directory)
        result = send_workout(api, request, workout)
    except ValidationError as error:
        message = error.errors(include_url=False, include_context=False, include_input=False)[0]["msg"]
        raise ReportError(message.removeprefix("Value error, ")) from None
    except WorkoutInputError as error:
        raise ReportError(str(error)) from None

    if result.get("error") == "authentication_failed":
        result["message"] = reauth_message
    return result


class FixtureGarmin:
    """Supply fixture responses to the same report collector used by stdio."""

    def __init__(self):
        self.data = json.loads(DEMO_FIXTURE.read_text(encoding="utf-8"))

    def get_activities(self, *, start, limit):
        return self.data["activities"][start : start + limit]

    def get_sleep_data(self, date):
        return self.data["sleep"] if date == DEMO_DATE else None

    def get_hrv_data(self, date):
        return self.data["hrv"] if date == DEMO_DATE else None

    def get_activity_laps(self, activity_id):
        return self.data["laps"] if activity_id == DEMO_ACTIVITY_ID else None


def get_demo_training_report(date: str | None = None, activity_id: int | None = None) -> dict:
    requested, zone = report_selection(date, activity_id)
    report = collect_daily(FixtureGarmin(), requested, zone, activity_id=activity_id)
    return build_compact_report(report) | {"data_source": "synthetic"}


def tool_error(message: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=message)], is_error=True)


def create_server(tools, failure_message, *, tool_scopes=None) -> Server:
    by_name = {tool.name: (tool, read_report) for tool, read_report in tools}
    tool_scopes = tool_scopes or {}

    def missing_scope(tool_name):
        scope = tool_scopes.get(tool_name)
        if scope is not None:
            token = get_access_token()
            if token is None or scope not in token.scopes:
                return scope
        return None

    async def list_tools(_context, _params) -> ListToolsResult:
        return ListToolsResult(tools=[tool for tool, _ in tools if missing_scope(tool.name) is None])

    async def call_tool(_context, params) -> CallToolResult:
        entry = by_name.get(params.name)
        if entry is None:
            return tool_error("Unknown tool.")
        if scope := missing_scope(params.name):
            return tool_error(f"Auth0 permission {scope} is required for this tool.")
        tool, read_report = entry
        arguments = params.arguments or {}
        properties = tool.input_schema["properties"]
        if arguments.keys() - properties.keys():
            allowed = " and ".join(", ".join(properties).rsplit(", ", 1))
            return tool_error(f"Only {allowed} arguments are supported.")
        try:
            report = await read_report(**arguments)
            serialized = json.dumps(report, allow_nan=False)
        except ReportError as error:
            return tool_error(str(error))
        except Exception:
            return tool_error(failure_message)
        return CallToolResult(
            content=[TextContent(type="text", text=serialized)], structured_content=report,
        )

    return Server("garmin-training-bridge", version="0.1.0", on_list_tools=list_tools, on_call_tool=call_tool)


def create_session_reader(token_directory: Path | None = None):
    # Hold this session's lock through restore, refresh, and report collection.
    session_lock = anyio.Lock()

    async def read_session(collect, **arguments):
        async with session_lock:
            return await anyio.to_thread.run_sync(
                partial(collect, token_directory=token_directory, **arguments),
            )

    return read_session


async def serve() -> None:
    read_report = partial(create_session_reader(), get_daily_training_report)
    server = create_server(((TOOL, read_report),), REPORT_FAILURE)
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


def create_demo_http_app():
    from demo_auth import DEMO_SCOPE, DemoAuthConfig

    async def read_demo_report(**arguments):
        return await anyio.to_thread.run_sync(partial(get_demo_training_report, **arguments))

    return create_http_app(
        ((DEMO_TOOL, read_demo_report),), scope=DEMO_SCOPE, resource_name="Garmin Synthetic Demo",
        failure_message="Could not build the synthetic Garmin fixture report.",
        config=DemoAuthConfig.from_environment(),
    )


def create_live_http_app():
    from demo_auth import DemoAuthConfig

    config = DemoAuthConfig.from_environment(allow_invited=True)
    readers = {
        subject: create_session_reader(invited_token_directory(subject))
        for subject in config.invited_subjects
    }
    readers[config.owner_subject] = create_session_reader()

    async def read_http_report(collect, **arguments):
        token = get_access_token()
        reader = readers.get(token.subject) if token is not None else None
        if reader is None:
            raise ReportError("Authentication required.")
        report = await reader(collect, **arguments)
        return report | {"data_source": "garmin_connect"}

    tools = (
        (TOOL, partial(read_http_report, get_daily_training_report)),
        (HEART_RATE_TOOL, partial(read_http_report, get_intraday_heart_rate)),
        (SCHEDULED_WORKOUTS_TOOL, partial(read_http_report, get_scheduled_workouts)),
        (STEPS_AND_CALORIES_TOOL, partial(read_http_report, get_daily_steps_and_calories)),
        (SEND_WORKOUT_TOOL, partial(read_http_report, send_running_workout)),
    )
    return create_http_app(tools, scope=LIVE_SCOPE, resource_name="Garmin Connect", failure_message=REPORT_FAILURE,
                           config=config, tool_scopes={SEND_WORKOUT_TOOL.name: WORKOUT_WRITE_SCOPE})


def create_http_app(tools, *, scope, resource_name, failure_message, config, tool_scopes=None):
    from mcp.server.auth.middleware.auth_context import AuthContextMiddleware
    from mcp.server.auth.middleware.bearer_auth import BearerAuthBackend, RequireAuthMiddleware
    from mcp.server.auth.routes import build_resource_metadata_url, create_protected_resource_routes
    from mcp.server.streamable_http_manager import StreamableHTTPASGIApp, StreamableHTTPSessionManager
    from starlette.applications import Starlette
    from starlette.middleware.authentication import AuthenticationMiddleware
    from starlette.routing import Route

    from demo_auth import MCP_PATH, Auth0TokenVerifier

    tool_scopes = tool_scopes or {}
    http_tools = []
    for tool, handler in tools:
        scopes = [scope, tool_scopes[tool.name]] if tool.name in tool_scopes else [scope]
        meta = {"securitySchemes": [{"type": "oauth2", "scopes": scopes}]}
        http_tools.append((tool.model_copy(update={"meta": meta}), handler))
    server = create_server(http_tools, failure_message, tool_scopes=tool_scopes)
    manager = StreamableHTTPSessionManager(server, stateless=True, json_response=True)
    protected_mcp = RequireAuthMiddleware(
        AuthContextMiddleware(StreamableHTTPASGIApp(manager)), [scope],
        build_resource_metadata_url(config.resource),
    )
    authenticated_mcp = AuthenticationMiddleware(
        protected_mcp, backend=BearerAuthBackend(Auth0TokenVerifier(config)),
    )

    metadata_routes = create_protected_resource_routes(
        config.resource, [config.issuer], list(dict.fromkeys([scope, *tool_scopes.values()])),
        resource_name=resource_name,
    )

    @asynccontextmanager
    async def lifespan(_app):
        async with manager.run():
            yield

    return Starlette(
        routes=[Route(MCP_PATH, authenticated_mcp), *metadata_routes],
        lifespan=lifespan,
    )


def serve_demo_http() -> None:
    serve_http(create_demo_http_app, "demo")


def serve_http(app_factory, name) -> None:
    import uvicorn

    from demo_auth import DemoAuthConfigError

    try:
        app = app_factory()
    except DemoAuthConfigError as error:
        raise SystemExit(f"Cannot start the authenticated {name}. {error}") from None
    uvicorn.run(
        app, host="127.0.0.1", port=8000,
        workers=1, access_log=True, proxy_headers=False,
    )


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--demo-http", action="store_true",
                      help="Serve the OAuth-protected synthetic fixture at 127.0.0.1:8000/mcp.")
    mode.add_argument("--live-http", action="store_true",
                      help="Serve OAuth-protected live Garmin reports at 127.0.0.1:8000/mcp.")
    args = parser.parse_args(argv)
    os.umask(0o077)
    if args.demo_http:
        serve_demo_http()
        return
    if args.live_http:
        # Keep upstream Garmin request diagnostics out of the HTTP server logs.
        logging.getLogger("garminconnect").setLevel(logging.CRITICAL + 1)
        serve_http(create_live_http_app, "live HTTP server")
        return

    # Dependency diagnostics can include server payloads. The tool returns safe errors.
    logging.disable(logging.CRITICAL)
    anyio.run(serve)


if __name__ == "__main__":
    main()
