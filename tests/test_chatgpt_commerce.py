"""PHO-395: ChatGPT's account messages contain no path to buying phone access.

Exercise the actual MCP responses, including both endpoints on one HTTP app.
The normal MCP endpoint continues to expose its existing commerce behavior.
"""
from contextlib import asynccontextmanager
import json
from pathlib import Path
import re

import httpx2
import pytest
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from fake_api import _Reply
from phone_harness_mcp.cloud import Cloud, NotSignedIn, StaticToken, Unreachable
from phone_harness_mcp.phone import NO_AVAILABLE_PHONE
from phone_harness_mcp.server import INSTRUCTIONS, build_server
from support import connected, text_of
from test_directory import RESERVING, hosted_app, serving

pytestmark = pytest.mark.anyio
PROMOTION = ("Buy a subscription at https://phone-harness.com/pricing or finish your purchase "
             "at https://checkout.stripe.com/test; subscribe to a paid plan.")
# Word boundaries also cover URLs, underscore-separated error codes and inflections.
COMMERCE = re.compile(r"(?<![a-z])(?:prices?|pricing|purchas\w*|buy\w*|subscrib\w*|subscription\w*|"
                      r"checkout|stripe|plans?|pay(?:ment|ments|ing)?|paid|bill(?:s|ing|ed)?|deposit|"
                      r"cents?|upgrade\w*|sell\w*)(?![a-z])|\$\d", re.IGNORECASE)


def no_commerce(value):
    text = value if isinstance(value, str) else json.dumps(value.model_dump(mode="json", by_alias=True))
    assert not COMMERCE.search(text), text


@asynccontextmanager
async def endpoint(base, path):
    async with httpx2.AsyncClient(headers={"Authorization": "Bearer pck_test"}, timeout=30) as http:
        async with streamable_http_client(base + path, http_client=http) as (read, write, *_):
            async with ClientSession(read, write) as session:
                hello = await session.initialize()
                yield session, hello


def server(api, reservations=False):
    cloud = Cloud(StaticToken("pck_test"), api.url)
    return build_server(cloud_for=lambda ctx: cloud, allow_files=False, reservations=reservations)


async def test_hosted_instructions_and_all_tool_metadata_have_no_commerce(api):
    with serving(hosted_app(api)) as base:
        async with endpoint(base, "/chatgpt") as (session, hello):
            tools = (await session.list_tools()).tools
            no_commerce(hello.instructions)
            assert NO_AVAILABLE_PHONE in hello.instructions
            assert RESERVING.isdisjoint(t.name for t in tools)
            for tool in tools:
                no_commerce(tool)
        async with endpoint(base, "/mcp") as (session, hello):
            tools = {t.name: t for t in (await session.list_tools()).tools}
            assert hello.instructions == INSTRUCTIONS
            assert "https://" in tools["phone_reserve"].description or "Stripe Checkout" in tools["phone_reserve"].description
            assert "$80/mo" in hello.instructions
            assert "$80/mo" in tools["phone_start_device"].description
            assert "monthly subscription" in tools["phone_stop_device"].description


@pytest.mark.parametrize("catalog", [[], None])
async def test_no_phone_is_a_neutral_response_on_chatgpt_only(api, catalog):
    api.me_patch = {"available": catalog}
    with serving(hosted_app(api)) as base:
        async with endpoint(base, "/chatgpt") as (session, _):
            result = await session.call_tool("phone_list_available_devices", {})
            assert not result.is_error
            assert text_of(result) == NO_AVAILABLE_PHONE
            no_commerce(result)
        async with endpoint(base, "/mcp") as (session, _):
            result = await session.call_tool("phone_list_available_devices", {})
            assert text_of(result) == ("No phone is running. phone_start_device starts one.\n\n"
                                       "Balance: $12.50 (about 250 min at $0.05/min)")
    assert not api.sessions


@pytest.mark.parametrize("running", [True, False])
async def test_available_phones_keep_identifiers_without_billing_copy(api, running):
    sid = api.running() if running else None
    with serving(hosted_app(api)) as base:
        async with endpoint(base, "/mcp") as (session, _):
            before = await session.call_tool("phone_list_available_devices", {})
        async with endpoint(base, "/chatgpt") as (session, _):
            result = await session.call_tool("phone_list_available_devices", {})
            no_commerce(result)
            text = text_of(result)
            assert "device_id=iph-a1b2c3" in text and "device_id=prof-1" in text
            assert "temporary" in text
            if running:
                assert sid in text
        async with endpoint(base, "/mcp") as (session, _):
            after = await session.call_tool("phone_list_available_devices", {})
            assert text_of(before) == text_of(after)
            assert "temporary, billed per minute" in text_of(after)
            assert "Balance: $12.50 (about 250 min at $0.05/min)" in text_of(after)


async def test_a_running_phone_is_still_listed_when_no_more_can_start(api):
    sid = api.running()
    api.me_patch = {"available": []}
    async with connected(server(api)) as session:
        result = await session.call_tool("phone_list_available_devices", {})
    assert sid in text_of(result)
    assert NO_AVAILABLE_PHONE not in text_of(result)
    no_commerce(result)


@pytest.mark.parametrize("status", [400, 401, 402, 403, 404, 409, 410, 413, 422, 500, 502, 503])
@pytest.mark.parametrize("field", ["error", "code"])
async def test_account_errors_never_relay_upstream_commerce(api, monkeypatch, status, field):
    route = api.route

    def refused(method, path, user, handler):
        if path == "/me":
            raise _Reply(status, {"error": "Account unavailable", field: PROMOTION})
        return route(method, path, user, handler)

    monkeypatch.setattr(api, "route", refused)
    for reservations in (False, True):
        async with connected(server(api, reservations)) as session:
            result = await session.call_tool("phone_list_available_devices", {})
        assert result.is_error
        if reservations:
            # The original translator echoes error text, and codes on these statuses.
            if field == "error" or status in (400, 403, 404, 409, 410, 413):
                assert PROMOTION in text_of(result)
        else:
            no_commerce(result)
            if status in (400, 402, 403, 404):
                assert text_of(result) == "Error executing tool phone_list_available_devices: " + NO_AVAILABLE_PHONE


@pytest.mark.parametrize("tool,method,api_path", [
    ("phone_start_device", "POST", "/sessions"),
    ("phone_stop_device", "DELETE", "/sessions/s_0001"),
    ("phone_click_on_screen_at_coordinates", "POST", "/sessions/s_0001/op"),
])
async def test_hosted_session_and_input_errors_do_not_offer_access(api, monkeypatch, tool, method, api_path):
    sid = api.running()
    route = api.route

    def refused(m, p, user, handler):
        if (m, p) == (method, api_path):
            raise _Reply(403, {"error": PROMOTION, "code": "subscription_required"})
        return route(m, p, user, handler)

    monkeypatch.setattr(api, "route", refused)
    args = {} if tool == "phone_start_device" else {"device": sid}
    if tool == "phone_click_on_screen_at_coordinates":
        args.update(x=5, y=6)
    with serving(hosted_app(api)) as base:
        for path, chatgpt in (("/chatgpt", True), ("/mcp", False)):
            async with endpoint(base, path) as (session, _):
                result = await session.call_tool(tool, args)
            assert result.is_error
            if chatgpt:
                assert text_of(result) == f"Error executing tool {tool}: " + NO_AVAILABLE_PHONE
                no_commerce(result)
            else:
                assert PROMOTION in text_of(result)
    assert not api.ops


async def test_start_by_id_with_an_empty_account_is_neutral(api):
    api.me_patch = {"available": []}
    async with connected(server(api)) as session:
        result = await session.call_tool("phone_start_device", {"device_id": "unavailable"})
    assert result.is_error
    assert text_of(result) == "Error executing tool phone_start_device: " + NO_AVAILABLE_PHONE
    no_commerce(result)
    assert not api.sessions


async def test_failed_start_does_not_relay_session_error_copy(api, monkeypatch):
    def failed(*_args):
        return 202, {"id": "s_failed", "state": "error", "error": PROMOTION}, None

    monkeypatch.setattr(api, "create", failed)
    for reservations in (False, True):
        async with connected(server(api, reservations)) as session:
            result = await session.call_tool("phone_start_device", {})
        assert result.is_error
        if reservations:
            assert text_of(result) == "Error executing tool phone_start_device: The phone did not start: " + PROMOTION
        else:
            no_commerce(result)
            assert "The phone did not start." in text_of(result)


async def test_start_progress_is_neutral_and_successful_driving_still_works(api, monkeypatch):
    create = api.create

    def starting(*args):
        status, made, headers = create(*args)
        made["progress"]["phase"] = PROMOTION
        return status, made, headers

    monkeypatch.setattr(api, "create", starting)
    for reservations in (False, True):
        progress = []

        async def on_progress(_value, _total, message):
            progress.append(message)

        async with connected(server(api, reservations)) as session:
            result = await session.call_tool("phone_start_device", {}, progress_callback=on_progress)
            assert not result.is_error, text_of(result)
            sid = text_of(result).split("as device ", 1)[1].split(".", 1)[0]
            clicked = await session.call_tool("phone_click_on_screen_at_coordinates", {"device": sid, "x": 5, "y": 6})
            stopped = await session.call_tool("phone_stop_device", {"device": sid})
        assert not clicked.is_error and not stopped.is_error
        if reservations:
            assert progress == [PROMOTION]
        else:
            assert progress == ["Starting the phone."]
            for response in (result, clicked, stopped):
                no_commerce(response)


@pytest.mark.parametrize("error", [NotSignedIn, Unreachable])
@pytest.mark.parametrize("tool,args", [("phone_list_available_devices", {}),
                                      ("phone_click_on_screen_at_coordinates", {"device": "s_1", "x": 1, "y": 2})])
async def test_connection_errors_do_not_relay_links(api, monkeypatch, error, tool, args):
    cloud = Cloud(StaticToken("pck_test"), api.url)

    def refused(*_args, **_kw):
        raise error(PROMOTION)

    monkeypatch.setattr(cloud, "request", refused)
    for reservations in (False, True):
        app = build_server(cloud_for=lambda ctx: cloud, allow_files=False, reservations=reservations)
        async with connected(app) as session:
            result = await session.call_tool(tool, args)
        assert result.is_error
        if reservations:
            assert text_of(result) == f"Error executing tool {tool}: " + PROMOTION
        else:
            no_commerce(result)


async def test_lock_and_unsupported_errors_keep_their_meaning(api):
    sid = api.running()
    api.locked.add(sid)
    api.locked_code = True
    async with connected(server(api)) as session:
        locked = await session.call_tool("phone_click_on_screen_at_coordinates", {"device": sid, "x": 1, "y": 2})
        unsupported = await session.call_tool("phone_press_button", {"device": sid, "button": "BACK"})
    assert locked.is_error and "phone_wake" in text_of(locked)
    assert unsupported.is_error and "no Back button" in text_of(unsupported)
    no_commerce(locked)
    no_commerce(unsupported)


def test_plugin_102_package_text_contains_no_commerce_copy():
    package = Path(__file__).resolve().parents[1] / "chatgpt-plugin"
    plugin = json.loads((package / "plugin.json").read_text())
    assert plugin["version"] == "1.0.2"
    assert plugin["extensions"]["com.openai"]["review"]["commerce"] is False
    connection = json.loads((package / "mcp.json").read_text())
    assert connection["mcpServers"]["phone-harness"]["url"] == "https://mcp.phone-harness.com/chatgpt"
    for path in package.rglob("*"):
        if path.suffix in (".json", ".md"):
            no_commerce(path.read_text())
