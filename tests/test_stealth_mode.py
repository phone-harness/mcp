"""Stealth mode belongs to the iPhone. A running session can have a different mode."""
import pytest

from fake_api import IPHONE
from phone_harness_mcp.cloud import Cloud, StaticToken
from phone_harness_mcp.server import build_server
from support import connected, stdio_server, text_of

pytestmark = pytest.mark.anyio

GET = "phone_get_stealth_mode"
SET = "phone_set_stealth_mode"
LIST = "phone_list_available_devices"
PATH = f"/me/devices/{IPHONE}/stealth"


def requests(api):
    return [(method, path) for method, path, _ in api.requests]


async def test_tools_take_the_iphone_id_and_setting_is_repeatable(api):
    async with connected(stdio_server(api)) as s:
        tools = {t.name: t for t in (await s.list_tools()).tools}
    for name in (GET, SET):
        tool = tools[name]
        assert "device_id from phone_list_available_devices" in tool.description
        assert tool.annotations.read_only_hint is (name == GET)
        assert tool.annotations.destructive_hint is False and tool.annotations.open_world_hint is False
    assert tools[GET].input_schema["required"] == ["device"]
    assert tools[SET].input_schema["required"] == ["device", "enabled"]
    assert tools[SET].input_schema["properties"]["enabled"]["type"] == "boolean"
    assert tools[SET].annotations.idempotent_hint is True


@pytest.mark.parametrize("allowed", [True, False])
async def test_get_without_a_session_reports_access_without_starting_one(api, allowed):
    api.stealth_allowed = allowed
    async with connected(stdio_server(api)) as s:
        result = await s.call_tool(GET, {"device": IPHONE})
    assert not result.is_error
    access = "allowed" if allowed else "not enabled"
    assert text_of(result) == ("Mode: normal. No active session. Next session: normal (no change pending). "
                               f"Stealth access: {access}.")
    assert requests(api) == [("GET", PATH)]
    assert not api.sessions


@pytest.mark.parametrize("enabled,mode,previous", [(True, "stealth", "normal"), (False, "normal", "stealth")])
async def test_switch_live_then_repeat_and_read_back(api, enabled, mode, previous):
    api.session_mode = previous
    sid = api.running()
    args = {"device": IPHONE, "enabled": enabled}
    async with connected(stdio_server(api)) as s:
        switched = await s.call_tool(SET, args)
        again = await s.call_tool(SET, args)
        status = await s.call_tool(GET, {"device": IPHONE})
    assert not switched.is_error and not again.is_error and not status.is_error
    access = "" if enabled else " Stealth access is unchanged."
    assert text_of(switched) == f"Switched the active session to {mode} mode.{access}"
    assert text_of(again) == f"Already set to {mode} mode.{access}"
    assert text_of(status) == (f"Mode: {mode}. Active session: {mode}. Next session: {mode} (no change pending). "
                               "Stealth access: allowed.")
    assert requests(api) == [("PUT", PATH), ("PUT", PATH), ("GET", PATH)]
    assert api.stealth_bodies == [{"mode": mode}, {"mode": mode}]
    assert api.sessions[sid]["state"] == "ready" and api.stealth_allowed


async def test_save_without_a_session_then_list_and_start(api):
    async with connected(stdio_server(api)) as s:
        before = text_of(await s.call_tool(LIST, {}))
        saved = await s.call_tool(SET, {"device": IPHONE, "enabled": True})
        after = text_of(await s.call_tool(LIST, {}))
        assert not api.sessions
        api.running()
        status = await s.call_tool(GET, {"device": IPHONE})
    assert text_of(saved) == "Saved stealth mode for the next session."
    assert "mode=normal, stealth_allowed=true" in before
    assert "mode=stealth, stealth_allowed=true" in after
    assert "Active session: stealth." in text_of(status)
    assert requests(api) == [("GET", "/sessions"), ("GET", "/me"), ("PUT", PATH),
                             ("GET", "/sessions"), ("GET", "/me"), ("GET", PATH)]


async def test_pending_change_is_not_reported_as_live_even_when_repeated(api):
    api.session_mode = "stealth"
    api.switch_live = False
    api.running()
    args = {"device": IPHONE, "enabled": False}
    async with connected(stdio_server(api)) as s:
        saved = await s.call_tool(SET, args)
        again = await s.call_tool(SET, args)
        status = await s.call_tool(GET, {"device": IPHONE})
    still = " The active session is still in stealth mode. Stealth access is unchanged."
    assert text_of(saved) == "Saved normal mode for the next session." + still
    assert text_of(again) == "Already set to normal mode for the next session." + still
    assert text_of(status) == ("Mode: normal. Active session: stealth. Next session: normal (change pending). "
                               "Stealth access: allowed.")
    assert api.stealth_bodies == [{"mode": "normal"}, {"mode": "normal"}]


@pytest.mark.parametrize("reservations", [True, False])
async def test_403_explains_stealth_access_on_both_endpoints(api, reservations):
    api.stealth_allowed = False
    cloud = Cloud(StaticToken("pck_test"), api.url)
    server = build_server(cloud_for=lambda ctx: cloud, allow_files=False, reservations=reservations)
    async with connected(server) as s:
        result = await s.call_tool(SET, {"device": IPHONE, "enabled": True})
        devices = text_of(await s.call_tool(LIST, {}))
    assert result.is_error
    assert text_of(result) == f"Error executing tool {SET}: Stealth access is not enabled for this iPhone."
    assert "mode=normal, stealth_allowed=false" in devices
    assert api.stealth_bodies == [{"mode": "stealth"}]
    assert not api.sessions


async def test_list_only_reports_modes_for_iphones_that_supply_them(api):
    api.me_patch = {"available": [
        {"platform": "android", "kind": "emulator", "session_mode": "normal", "stealth_allowed": True},
        {"platform": "ios", "kind": "device", "id": "iph-old"},
        {"platform": "ios", "kind": "device", "id": "iph-flag", "stealth": True},
        {"platform": "ios", "kind": "device", "id": "iph-mode", "session_mode": "normal"},
    ]}
    async with connected(stdio_server(api)) as s:
        devices = text_of(await s.call_tool(LIST, {}))
    rows = [line for line in devices.splitlines() if line.startswith("- ")]
    assert rows == [
        "- phone: platform=android, kind=emulator",
        "- phone: platform=ios, kind=device, device_id=iph-old",
        "- phone: platform=ios, kind=device, device_id=iph-flag, mode=stealth",
        "- phone: platform=ios, kind=device, device_id=iph-mode, mode=normal",
    ]


@pytest.mark.parametrize("tool,args", [(GET, {}), (SET, {"enabled": True})])
async def test_bad_id_never_enters_a_path_and_a_session_id_gets_device_guidance(api, tool, args):
    sid = api.running()
    async with connected(stdio_server(api)) as s:
        bad = await s.call_tool(tool, {"device": "../../sessions", **args})
        assert not api.requests
        unknown = await s.call_tool(tool, {"device": sid, **args})
    assert bad.is_error and "../../sessions" not in text_of(bad)
    assert unknown.is_error and "device_id from phone_list_available_devices" in text_of(unknown)
    assert not api.stealth_bodies


@pytest.mark.parametrize("reply", [{}, {"applied": "live", "active_mode": None}, {"applied": "unknown"}])
async def test_incomplete_or_unknown_result_never_confirms_a_switch(api, monkeypatch, reply):
    def answer(method, device, user, h):
        return 200, reply, None

    if reply:
        reply = dict(reply, mode="stealth", next_mode="stealth", pending=False, stealth_allowed=True)
        reply.setdefault("active_mode", "normal")
    monkeypatch.setattr(api, "stealth_route", answer)
    async with connected(stdio_server(api)) as s:
        result = await s.call_tool(SET, {"device": IPHONE, "enabled": True})
    assert result.is_error and "phone_get_stealth_mode" in text_of(result)
