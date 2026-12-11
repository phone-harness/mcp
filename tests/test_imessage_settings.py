"""Where iMessage stands on a phone, asking for it, the webhook, and polling for what arrives, against the fake API.

No network and no phone: a request for iMessage is a row in the fake, a webhook
is an address it keeps, and a test event goes nowhere (`api.webhook_test` is
what it came to). The addresses, the numbers and the secrets are made up. A
token marked `limited` is a sign-in that may only drive phones, as the hosted
server's is: the webhook's routes are the account's, and refuse it.
"""
import logging
import re

import pytest
from fake_api import ESIM, IPHONE, refusal
from support import connected, stdio_server, text_of
from test_chatgpt_commerce import COMMERCE, PROMOTION, endpoint, no_commerce
from test_directory import hosted_app, serving
from test_imessages import DRIVING, SETTINGS, TOOLS, Timed, over_http

from phone_harness_mcp import imessages
from phone_harness_mcp.cloud import Cloud, NotSignedIn, StaticToken, Unreachable
from phone_harness_mcp.server import build_server

pytestmark = pytest.mark.anyio

STATUS_ROUTE = f"/me/devices/{IPHONE}/imessage"
REQUEST_ROUTE = f"{STATUS_ROUTE}/request"
TEST_ROUTE = f"{STATUS_ROUTE}/webhook/test"
LIST_ROUTE = f"{STATUS_ROUTE}/messages"
# A webhook's path can hold a secret of the receiver's own, so it is never repeated in an error.
HOOK = "https://hooks.example.com/in/k3y-in-the-path"
OTHER_HOOK = "https://hooks.example.com/in/another-path"
NOTE = "For the one-time codes our bank sends"
LIMITED = "pct_drive"
SECRET = re.compile(r"whsec_[A-Za-z0-9_]+")
SHOWN_ONCE = "This is the only time this secret is shown: it will not be shown again, here or anywhere else."
MANAGED = ("webhooks are managed from the Phone Harness dashboard, the Phone Harness CLI, or this MCP server used "
           "with an API key.")


@pytest.fixture
def limited(api):
    """The account, as a sign-in that may only drive phones sees it."""
    api.tokens[LIMITED] = dict(api.tokens["pck_test"], limited=True)
    return LIMITED


def failed(tool):
    return f"Error executing tool {tool}: "


async def call(session, tool, **args):
    return await session.call_tool(tool, {"device": IPHONE, **args})


def drive_only(api, token="pck_test"):
    cloud = Cloud(StaticToken(token), api.url)
    return build_server(cloud_for=lambda ctx: cloud, allow_files=False, reservations=False)


def calls(api, route=None):
    return [(method, path, body) for method, path, _headers, body, _query in api.imessage_calls
            if route is None or path == route]


def logged(caplog):
    return [record.getMessage() for record in caplog.records]


# --- what the tools are ---------------------------------------------------------------


async def test_five_more_tools_and_what_each_one_says_it_does(api):
    async with connected(stdio_server(api)) as s:
        tools = {t.name: t for t in (await s.list_tools()).tools}
    status, request, webhook, rotate, test = (tools[name] for name in SETTINGS[:5])
    assert [t.title for t in (status, request, webhook, rotate, test)] == [
        "iMessage status", "Request iMessage", "Set the iMessage webhook", "Rotate the webhook secret",
        "Test the iMessage webhook"]
    hints = {t.name: (t.annotations.read_only_hint, t.annotations.destructive_hint, t.annotations.idempotent_hint,
                      t.annotations.open_world_hint) for t in (status, request, webhook, rotate, test)}
    assert hints == {
        "phone_get_imessage_status": (True, False, None, False),
        "phone_request_imessage": (False, False, True, False),
        # Setting an address replaces the one before, and a webhook posts to anywhere on the internet.
        "phone_set_imessage_webhook": (False, True, True, True),
        "phone_rotate_imessage_webhook_secret": (False, True, False, False),
        "phone_test_imessage_webhook": (False, False, False, True),
    }
    for tool in (status, request, webhook, rotate, test):
        assert tool.input_schema["required"] == ["device", "url"] if tool is webhook else ["device"], tool.name
        assert "device_id from phone_list_available_devices (an id like iph-0a1b2c3d4e)" in tool.description
    assert set(request.input_schema["properties"]) == {"device", "note"}
    # A null or an empty url removes the webhook, so url may be null, and has to be given.
    assert webhook.input_schema["properties"]["url"]["anyOf"] == [{"type": "string"}, {"type": "null"}]
    said = status.description
    assert "the phone's number when it has an eSIM line, otherwise the email address of its Apple Account" in said
    assert "It never shows a webhook's signing secret." in said
    said = request.description
    assert "Phone Harness switches it on per phone, on request, free of charge" in said
    assert "Asking again while a request is waiting changes nothing" in said and "at most 500 characters" in said
    said = webhook.description
    assert "the result shows it this once: it is never shown again" in said
    assert "An empty or null `url` removes the webhook, and its secret with it." in said
    for tool in (webhook, rotate, test):
        assert ("a sign-in that may only drive phones (the hosted server's) is refused, and the error says where "
                "webhooks are managed") in tool.description, tool.name
    assert "show it this once: it is never shown again" in rotate.description
    assert '"test": true' in test.description and "once, and not tried again" in test.description


async def test_the_list_says_how_to_wait_for_a_one_time_code(api):
    async with connected(stdio_server(api)) as s:
        tools = {t.name: t for t in (await s.list_tools()).tools}
    reader = tools["phone_list_imessages"]
    said = reader.description
    assert ("To wait for a reply or a one-time code, keep the newest created_at seen (a send's result gives one; "
            'otherwise call this once with direction="inbound" and limit=1), then call this every few seconds with '
            'direction="inbound" and since set to it (left out when there was none) until the message is listed; '
            "phone_wait_for_imessages does that waiting in one call.") in said
    assert "A one-time code arrives, since it has digits. This is iMessage only: do not count on an SMS arriving." in said
    assert "`cursor` is what a result gives when older messages were left out: pass it back" in said
    assert reader.input_schema["properties"]["cursor"]["anyOf"][0] == {"type": "string"}
    # Nothing here says that an SMS arrives, or that it works.
    for tool in tools.values():
        assert not re.search(r"\bSMS (arrives|works|is (listed|received|supported))", tool.description), tool.name


async def test_no_error_and_no_schema_error_repeats_an_address_a_note_or_a_cursor(api, caplog):
    caplog.set_level(logging.DEBUG)
    cursor = "c3VwZXItc2VjcmV0.0123456789abcdef"
    said = []
    async with connected(stdio_server(api)) as s:
        for args in ({"url": HOOK.replace("https", "http")}, {"url": HOOK + " with a space"},
                     {"url": HOOK + "/" + "x" * 2000}, {"url": "https://hooks.example.com/café"}):
            said.append(await call(s, "phone_set_imessage_webhook", **args))
        said.append(await call(s, "phone_request_imessage", note=NOTE * 20))
        said.append(await call(s, "phone_list_imessages", cursor=cursor + ' "quoted"'))
        api.imessage_answers.append(refusal("bad_request"))
        said.append(await call(s, "phone_list_imessages", cursor=cursor))
        api.imessage_answers.append((400, {"error": f"{HOOK} is not public", "code": "bad_webhook_url"}, None))
        said.append(await call(s, "phone_set_imessage_webhook", url=HOOK))
        # What the schema refuses before the tool runs says nothing of what it was given.
        for tool, args in (("phone_set_imessage_webhook", {"url": [HOOK]}),
                           ("phone_request_imessage", {"note": {"text": NOTE}}),
                           ("phone_list_imessages", {"cursor": [cursor]}),
                           ("phone_set_imessage_webhook", {"device": None, "url": HOOK})):
            r = await s.call_tool(tool, {"device": IPHONE, **args})
            assert r.is_error and "validation error" in text_of(r)
            said.append(r)
    for r in said:
        assert r.is_error
        for private in ("hooks.example.com", "k3y-in-the-path", NOTE, cursor):
            assert private not in text_of(r), text_of(r)
    lines = logged(caplog)
    assert sum("phone_set_imessage_webhook" in line for line in lines) >= 5      # the log was being read
    for line in lines:
        for private in ("hooks.example.com", "k3y-in-the-path", NOTE, cursor, "whsec_"):
            assert private not in line, line
    # Two of them reached the API, each refused; the rest never left this server.
    assert [path for _method, path, _body in calls(api)] == [LIST_ROUTE, STATUS_ROUTE]


# --- where iMessage stands --------------------------------------------------------------


async def test_the_status_says_where_a_ready_phone_stands_and_who_its_messages_come_from(api):
    api.imessage_sender[IPHONE] = ESIM
    api.imessage_paired[IPHONE] = 1765200090.12
    async with connected(stdio_server(api)) as s:
        r = await call(s, "phone_get_imessage_status")
    assert not r.is_error
    assert text_of(r) == "\n".join([
        "iMessage on this iPhone is `ready`: it is switched on and set up, so phone_send_imessage can send from it and "
        "phone_list_imessages lists what arrives.",
        "Recipients see messages come from this iPhone's phone number, +15555550100 (its eSIM line).",
        "Setup: paired with Phone Harness Cloud at 2025-12-08 13:21:30 UTC.",
        "Webhook: none, so what arrives is only in the phone's history, which phone_list_imessages reads.",
        "Sending limits: 25 new contacts a day (0 so far today), 10 new contacts an hour (0 so far this hour), 1,000 "
        "sends a day (0 so far today), 30 sends to one recipient a minute.",
        "Messages are kept 30 days, then erased.",
    ])
    assert calls(api) == [("GET", STATUS_ROUTE, None)]


@pytest.mark.parametrize("sender,says", [
    (ESIM, "Recipients see messages come from this iPhone's phone number, +15555550100 (its eSIM line)."),
    ({"kind": "number", "number": None, "detail": "The line's number could not be read."},
     ("Recipients see messages come from this iPhone's phone number (it has an eSIM line), which Phone Harness Cloud "
      "could not read just now.")),
    ({"kind": "apple_id", "number": None, "detail": "From the Apple Account."},
     ("Recipients see messages come from the email address of the Apple Account on this iPhone, which has no phone "
      "line (no eSIM).")),
    # The line cannot be read right now, so which one it is is not known.
    ({"kind": None, "number": None, "detail": "The line could not be read."}, imessages.SENDER_UNREAD),
    ({"kind": "carrier_pigeon"}, imessages.SENDER_UNSAID),
], ids=["number", "number unread", "apple_id", "kind unread", "a new kind"])
async def test_the_sender_is_the_number_with_an_esim_and_else_the_apple_account(api, sender, says):
    api.imessage_sender[IPHONE] = sender
    async with connected(stdio_server(api)) as s:
        lines = text_of(await call(s, "phone_get_imessage_status")).splitlines()
    assert lines[1] == says
    assert "detail" not in says and "could not be read." not in "\n".join(lines)     # the API's own words are not


async def test_an_api_from_before_the_launch_gives_no_sender_and_the_rule_is_said(api):
    api.imessage_launch = False
    async with connected(stdio_server(api)) as s:
        lines = text_of(await call(s, "phone_get_imessage_status")).splitlines()
    assert lines[1] == imessages.SENDER_UNSAID
    assert imessages.SENDER_UNSAID == (
        "Recipients see messages come from the phone's number when it has an eSIM line, and otherwise from the email "
        "address of its Apple Account; Phone Harness Cloud did not say which this iPhone uses.")


@pytest.mark.parametrize("state,first", [
    ("not_enabled", ("iMessage on this iPhone is `not_enabled`: it is not switched on. Phone Harness switches it on "
                     "for a phone when asked, free of charge: phone_request_imessage asks for it.")),
    ("needs_setup", ("iMessage on this iPhone is `needs_setup`: it is switched on but not set up yet, so it cannot "
                     "send and nothing that arrives is listed. phone_set_up_imessage sets it up, once.")),
    ("paused", ("iMessage on this iPhone is `paused`: it cannot send, and what arrives is still listed. It paused "
                "itself after five failed sends in a row; it is resumed through the Phone Harness API.")),
    ("unavailable", ("iMessage on this iPhone is `unavailable`: Phone Harness Cloud has it closed, or the phone's "
                     "host cannot do it yet. Ask again later.")),
    ("on_fire", "iMessage on this iPhone is `on_fire`, a state this server has no sentence for."),
])
async def test_each_state_says_what_can_be_done_next(api, state, first):
    if state == "on_fire":                                      # a state from an API newer than this server
        api.imessage_answers.append((200, {**api.imessage_status(IPHONE), "state": "on_fire"}, None))
    else:
        api.imessage_state[IPHONE] = state
    async with connected(stdio_server(api)) as s:
        r = await call(s, "phone_get_imessage_status")
    assert not r.is_error and text_of(r).splitlines()[0] == first
    # The API's `detail` is its own sentence, and is not passed on: each state has one here.
    assert "iMessage is not switched on for this phone." not in text_of(r)


async def test_a_pause_phone_harness_set_is_said_to_be_its_own(api):
    api.imessage_state[IPHONE] = "paused"
    status = api.imessage_status(IPHONE)
    api.imessage_answers.append((200, {**status, "paused": {"at": 1765200090, "reason": "operator"}}, None))
    async with connected(stdio_server(api)) as s:
        first = text_of(await call(s, "phone_get_imessage_status")).splitlines()[0]
    assert first.endswith("Phone Harness paused it: the user has to write to Phone Harness to have it lifted.")


async def test_a_waiting_request_is_said_with_when_and_the_note(api):
    api.imessage_state[IPHONE] = "not_enabled"
    api.imessage_requests[IPHONE] = {"requested_at": 1765200090.12, "note": 'Codes "from" the bank\nplease'}
    async with connected(stdio_server(api)) as s:
        first = text_of(await call(s, "phone_get_imessage_status")).splitlines()[0]
    assert first == ('iMessage on this iPhone is `not_enabled`: it was requested at 2025-12-08 13:21:30 UTC with the '
                     'note "Codes \\"from\\" the bank\\nplease", and Phone Harness has not answered yet. Asking again '
                     "changes nothing.")


async def test_the_status_never_shows_a_secret_and_shows_a_limited_sign_in_only_the_host(api, limited):
    api.webhooks[IPHONE] = {"url": HOOK, "secret": "whsec_test_0000abcdefghijklmnopqrstuv"}
    async with connected(stdio_server(api)) as s:
        whole = text_of(await call(s, "phone_get_imessage_status"))
    async with connected(stdio_server(api, token=limited)) as s:
        host = text_of(await call(s, "phone_get_imessage_status"))
    assert f'Webhook: each message that arrives is posted to "{HOOK}", and a signing secret is set for it.' in whole
    assert ('Webhook: each message that arrives is posted to "https://hooks.example.com/…", and a signing secret is '
            "set for it.") in host
    assert not SECRET.search(whole + host) and "k3y-in-the-path" not in host


async def test_fields_the_api_adds_later_are_passed_on(api):
    status = {**api.imessage_status(IPHONE), "queue_depth": 3, "beta": True, "plan_name": "Buy the pro plan",
              "region": {"name": "us-west"}, "nothing": None}
    async with connected(stdio_server(api)) as s:
        api.imessage_answers.append((200, status, None))
        whole = text_of(await call(s, "phone_get_imessage_status"))
    async with connected(drive_only(api)) as s:
        api.imessage_answers.append((200, status, None))
        plain = text_of(await call(s, "phone_get_imessage_status"))
    assert whole.splitlines()[-1] == ('Also from Phone Harness Cloud: queue_depth=3, beta=true, plan_name="Buy the pro '
                                      'plan", region={"name": "us-west"}.')
    # The endpoint that only drives phones passes on a yes or no or a number, and never the API's words.
    assert plain.splitlines()[-1] == "Also from Phone Harness Cloud: queue_depth=3, beta=true."
    no_commerce(plain)


async def test_an_iphone_that_is_not_the_accounts_and_an_api_without_imessage(api):
    async with connected(stdio_server(api)) as s:
        unknown = await s.call_tool("phone_get_imessage_status", {"device": "iph-0000000000"})
        api.imessage_live = False
        old = await call(s, "phone_get_imessage_status")
    assert unknown.is_error and text_of(unknown) == failed("phone_get_imessage_status") + imessages.NO_IPHONE
    api.me_patch = None
    assert old.is_error and text_of(old) == failed("phone_get_imessage_status") + imessages.NOT_LIVE


# --- asking for iMessage ---------------------------------------------------------------


async def test_a_request_is_made_once_and_said_to_be_waiting(api):
    api.imessage_state[IPHONE] = "not_enabled"
    async with connected(stdio_server(api)) as s:
        first = await call(s, "phone_request_imessage", note=f"  {NOTE}  ")
        again = await call(s, "phone_request_imessage", note="once more")
        bare = await call(s, "phone_request_imessage")
    assert not first.is_error and text_of(first) == (
        "Asked Phone Harness to switch iMessage on for this iPhone. It is not on yet: Phone Harness answers the "
        "request, and phone_get_imessage_status shows when it is on (`needs_setup`). Then phone_set_up_imessage is "
        "run on the phone once. Switching it on is free.")
    # The API answers 200 for a request that is already waiting, and does not make a second one.
    assert not again.is_error and text_of(again) == (
        "iMessage was already requested for this iPhone at 2025-12-08 13:21:30 UTC, and Phone Harness has not answered "
        "yet, so nothing new was asked (the note given now was not added). phone_get_imessage_status shows when it is "
        "on.")
    assert "the note given now" not in text_of(bare)
    assert calls(api) == [("POST", REQUEST_ROUTE, {"note": NOTE}), ("POST", REQUEST_ROUTE, {"note": "once more"}),
                          ("POST", REQUEST_ROUTE, {})]
    assert api.imessage_requests[IPHONE] == {"requested_at": 1765200090.12, "note": NOTE}


async def test_a_phone_that_is_switched_on_already_is_said_to_be_and_that_is_no_error(api):
    async with connected(stdio_server(api)) as s:
        r = await call(s, "phone_request_imessage", note=NOTE)
    assert not r.is_error and text_of(r) == imessages.ALREADY_ON
    assert not api.imessage_requests


@pytest.mark.parametrize("reply,says", [
    (refusal("imessage_unavailable"),
     ("iMessage is not available for this phone right now: Phone Harness Cloud has it closed, or the phone's host "
      "cannot do it yet. Try again later, and tell the user if it stays so. Nothing was requested.")),
    ((404, {"error": "No such assigned iPhone"}, None), f"{imessages.NO_IPHONE} Nothing was requested."),
    (refusal("bad_request"), "Phone Harness Cloud refused the request with 400 (bad_request). Nothing was requested."),
    ((500, {"error": "boom"}, None),
     ("Phone Harness Cloud answered 500. Whether Phone Harness got the request is not known. Asking again is "
      "harmless: a request that is already waiting is not made twice.")),
    ((429, {"error": "slow down", "code": "rate_limited"}, {"Retry-After": "30"}),
     ("Phone Harness Cloud is taking fewer requests from this account for now. Try again in 30 seconds. Nothing was "
      "requested.")),
], ids=["503", "404", "400", "500", "429"])
async def test_a_refused_request_says_why_and_that_nothing_was_requested(api, reply, says):
    api.imessage_state[IPHONE] = "not_enabled"
    api.imessage_answers.append(reply)
    async with connected(stdio_server(api)) as s:
        r = await call(s, "phone_request_imessage")
    assert r.is_error and text_of(r) == failed("phone_request_imessage") + says


async def test_a_note_over_500_characters_is_refused_here(api):
    api.imessage_state[IPHONE] = "not_enabled"
    async with connected(stdio_server(api)) as s:
        r = await call(s, "phone_request_imessage", note="x" * 501)
        fits = await call(s, "phone_request_imessage", note="x" * 500)
    assert r.is_error and text_of(r) == failed("phone_request_imessage") + "note is 501 characters; a note is at most 500."
    assert not fits.is_error and len(calls(api)) == 1


async def test_an_api_from_before_requests_says_so_and_not_that_the_phone_is_unknown(api):
    api.imessage_launch = False
    api.imessage_state[IPHONE] = "not_enabled"
    async with connected(stdio_server(api)) as s:
        r = await call(s, "phone_request_imessage")
        test = await call(s, "phone_test_imessage_webhook")
    assert r.is_error and text_of(r) == failed("phone_request_imessage") + (
        "This Phone Harness Cloud API does not take requests for iMessage yet. Nothing was requested.")
    assert test.is_error and text_of(test) == failed("phone_test_imessage_webhook") + (
        "This Phone Harness Cloud API cannot send a test event yet. No test event was sent.")
    # It asked the phone's status to tell an old API from an iPhone it does not know.
    assert [path for _method, path, _body in calls(api)] == [REQUEST_ROUTE, STATUS_ROUTE, TEST_ROUTE, STATUS_ROUTE]


async def test_a_sign_in_that_may_only_drive_phones_may_ask(api, limited):
    api.imessage_state[IPHONE] = "not_enabled"
    async with connected(stdio_server(api, token=limited)) as s:
        r = await call(s, "phone_request_imessage")
    assert not r.is_error and text_of(r).startswith("Asked Phone Harness to switch iMessage on for this iPhone.")


# --- the webhook ----------------------------------------------------------------------------


async def test_the_first_webhook_shows_its_secret_once_and_never_again(api, caplog):
    caplog.set_level(logging.DEBUG)
    async with connected(stdio_server(api)) as s:
        first = text_of(await call(s, "phone_set_imessage_webhook", url=f"  {HOOK}  "))
        status = text_of(await call(s, "phone_get_imessage_status"))
        moved = text_of(await call(s, "phone_set_imessage_webhook", url=OTHER_HOOK))
    secret = api.webhooks[IPHONE]["secret"]
    assert first.splitlines() == [
        f'The webhook for this iPhone is set to "{HOOK}": each message that arrives on it is posted there as a signed '
        "`message.received` event.",
        f"Signing secret: {secret}",
        f"{SHOWN_ONCE} Give it to the user now, to keep with the webhook's receiver and nowhere public: the receiver "
        "checks each event's Phone-Harness-Signature header with it. If it is lost, "
        "phone_rotate_imessage_webhook_secret makes a new one. phone_test_imessage_webhook sends a test event to "
        "check the receiver.",
    ]
    # Changing the address keeps the secret, which is not shown again; and no status shows it.
    assert secret not in status and secret not in moved and not SECRET.search(moved)
    assert moved == (f'The webhook for this iPhone is set to "{OTHER_HOOK}": each message that arrives on it is posted '
                     "there as a signed `message.received` event. It keeps the signing secret it already had, which "
                     "is not shown again: if the receiver does not have it, phone_rotate_imessage_webhook_secret makes "
                     "a new one, shown once. phone_test_imessage_webhook sends a test event to check the receiver.")
    assert calls(api, STATUS_ROUTE) == [("PUT", STATUS_ROUTE, {"webhook_url": HOOK}), ("GET", STATUS_ROUTE, None),
                                        ("PUT", STATUS_ROUTE, {"webhook_url": OTHER_HOOK})]
    for line in logged(caplog):
        assert secret not in line and "hooks.example.com" not in line, line


@pytest.mark.parametrize("url", [None, "", "   "])
async def test_a_null_or_empty_url_removes_the_webhook_and_its_secret(api, url):
    api.webhooks[IPHONE] = {"url": HOOK, "secret": "whsec_test_0000abcdefghijklmnopqrstuv"}
    async with connected(stdio_server(api)) as s:
        r = await call(s, "phone_set_imessage_webhook", url=url)
    assert not r.is_error and text_of(r) == (
        "This iPhone has no webhook now, and no signing secret: no event is posted anywhere. What arrives is still in "
        "the phone's history, which phone_list_imessages reads.")
    assert calls(api) == [("PUT", STATUS_ROUTE, {"webhook_url": None})] and api.webhooks[IPHONE] == {}


async def test_a_webhook_is_removed_even_where_imessage_is_switched_off(api):
    api.imessage_state[IPHONE] = "not_enabled"
    api.webhooks[IPHONE] = {"url": HOOK, "secret": "whsec_test_0000abcdefghijklmnopqrstuv"}
    async with connected(stdio_server(api)) as s:
        refused = await call(s, "phone_set_imessage_webhook", url=OTHER_HOOK)
        rotated = await call(s, "phone_rotate_imessage_webhook_secret")
        removed = await call(s, "phone_set_imessage_webhook", url=None)
    off = ("iMessage is not switched on for this phone. Phone Harness switches it on for a phone when asked: "
           "phone_request_imessage asks for it, if the user wants it, and phone_get_imessage_status shows whether it "
           "has been asked for already. Nothing was changed.")
    assert refused.is_error and text_of(refused) == failed("phone_set_imessage_webhook") + off
    assert rotated.is_error and text_of(rotated) == failed("phone_rotate_imessage_webhook_secret") + off
    assert not removed.is_error and api.webhooks[IPHONE] == {}


@pytest.mark.parametrize("url,says", [
    ("http://hooks.example.com/in", "url must be an https:// address. To remove the webhook, pass an empty url."),
    ("hooks.example.com/in", "url must be an https:// address. To remove the webhook, pass an empty url."),
    ("https://", "url must be an https:// address. To remove the webhook, pass an empty url."),
    ("https://hooks.example.com/" + "x" * 2000,
     "url is 2,026 characters long, and a webhook's address is at most 2,000."),
    ("https://hooks.example.com/in box",
     "url must be one line of plain ASCII with no spaces. Percent-encode anything else (a space is %20)."),
    ("https://hooks.example.com/café",
     "url must be one line of plain ASCII with no spaces. Percent-encode anything else (a space is %20)."),
])
async def test_an_address_that_cannot_be_right_is_refused_here_without_repeating_it(api, url, says):
    async with connected(stdio_server(api)) as s:
        r = await call(s, "phone_set_imessage_webhook", url=url)
    assert r.is_error and text_of(r) == failed("phone_set_imessage_webhook") + says
    assert not api.imessage_calls


async def test_an_address_the_api_refuses_says_what_a_webhook_has_to_be(api):
    async with connected(stdio_server(api)) as s:
        private = await call(s, "phone_set_imessage_webhook", url="https://localhost/in")
        upper = await call(s, "phone_set_imessage_webhook", url="HTTPS://hooks.example.com/in")
    assert private.is_error and text_of(private) == failed("phone_set_imessage_webhook") + (
        "Phone Harness Cloud refused that address. A webhook is one https:// address on the public internet (not a "
        "local or private one), with no user name or password in it. Nothing was changed.")
    # The scheme is not told by its case here: the API is asked, and it decides.
    assert [body for _method, _path, body in calls(api)] == [{"webhook_url": "https://localhost/in"},
                                                             {"webhook_url": "HTTPS://hooks.example.com/in"}]
    assert not upper.is_error and SECRET.search(text_of(upper))


async def test_a_lost_answer_is_not_asked_again_and_says_the_secret_may_be_lost(api, monkeypatch):
    cloud = Cloud(StaticToken("pck_test"), api.url)
    tried = []

    def lost(*args, **kwargs):
        tried.append(args[:2])
        raise Unreachable(f"could not reach {api.url}: timed out")

    monkeypatch.setattr(cloud, "request", lost)
    async with connected(build_server(cloud_for=lambda ctx: cloud, allow_files=False)) as s:
        r = await call(s, "phone_set_imessage_webhook", url=HOOK)
        rotated = await call(s, "phone_rotate_imessage_webhook_secret")
    assert r.is_error and text_of(r) == failed("phone_set_imessage_webhook") + (
        f"could not reach {api.url}: timed out. Whether the webhook was changed is not known, and a signing secret "
        "made for it would have been in the answer that never came; it is not shown again. phone_get_imessage_status "
        "shows the webhook as it is now, and phone_rotate_imessage_webhook_secret makes a new secret if the receiver "
        "has none.")
    assert rotated.is_error and "Call phone_rotate_imessage_webhook_secret again for one that is." in text_of(rotated)
    assert tried == [("PUT", STATUS_ROUTE), ("PUT", STATUS_ROUTE)]       # each once


async def test_a_rotation_shows_the_new_secret_once_and_what_it_means_for_the_receiver(api):
    async with connected(stdio_server(api)) as s:
        await call(s, "phone_set_imessage_webhook", url=HOOK)
        old = api.webhooks[IPHONE]["secret"]
        r = text_of(await call(s, "phone_rotate_imessage_webhook_secret"))
    new = api.webhooks[IPHONE]["secret"]
    assert new != old and old not in r
    assert r.splitlines() == [
        f'A new signing secret for this iPhone\'s webhook ("{HOOK}"), in place of the old one.',
        f"Signing secret: {new}",
        f"{SHOWN_ONCE} Give it to the user now, to keep with the webhook's receiver and nowhere public: the receiver "
        "checks each event's Phone-Harness-Signature header with it. If it is lost, call "
        "phone_rotate_imessage_webhook_secret again for another.",
        "Every event is signed with it from now on, and the old secret no longer matches: until the receiver has the "
        "new one, a receiver that checks signatures refuses events, and each is tried again for about a day.",
    ]
    assert calls(api)[-1] == ("PUT", STATUS_ROUTE, {"rotate_webhook_secret": True})


async def test_there_is_no_secret_to_rotate_without_a_webhook(api):
    async with connected(stdio_server(api)) as s:
        r = await call(s, "phone_rotate_imessage_webhook_secret")
        api.imessage_answers.append((200, api.imessage_status(IPHONE), None))       # an answer with no secret in it
        none = await call(s, "phone_rotate_imessage_webhook_secret")
    assert r.is_error and text_of(r) == failed("phone_rotate_imessage_webhook_secret") + (
        "Phone Harness Cloud refused the request with 400 (bad_request). A signing secret can be rotated only while "
        "the phone has a webhook: phone_get_imessage_status shows whether it has one, and phone_set_imessage_webhook "
        "sets one. Nothing was changed.")
    assert none.is_error and text_of(none) == failed("phone_rotate_imessage_webhook_secret") + (
        "Phone Harness Cloud answered without a new signing secret. Whether a new signing secret was made is not "
        "known, and it would have been in the answer that never came; it is not shown again. Call "
        "phone_rotate_imessage_webhook_secret again for one that is.")


async def test_a_sign_in_that_may_only_drive_phones_is_told_where_webhooks_are_managed(api, limited):
    api.webhooks[IPHONE] = {"url": HOOK, "secret": "whsec_test_0000abcdefghijklmnopqrstuv"}
    said = {}
    async with connected(stdio_server(api, token=limited)) as s:
        for tool, args in (("phone_set_imessage_webhook", {"url": OTHER_HOOK}),
                           ("phone_set_imessage_webhook", {"url": None}),
                           ("phone_rotate_imessage_webhook_secret", {}), ("phone_test_imessage_webhook", {})):
            r = await call(s, tool, **args)
            assert r.is_error
            said.setdefault(tool, text_of(r))
    head = "This sign-in may drive phones but not manage the account, so it cannot"
    assert said == {
        "phone_set_imessage_webhook": f"{failed('phone_set_imessage_webhook')}{head} change the webhook: {MANAGED} "
                                      "Nothing was changed.",
        "phone_rotate_imessage_webhook_secret": f"{failed('phone_rotate_imessage_webhook_secret')}{head} rotate the "
                                                f"webhook's signing secret: {MANAGED} Nothing was changed.",
        "phone_test_imessage_webhook": f"{failed('phone_test_imessage_webhook')}{head} send a test event to the "
                                       f"webhook: {MANAGED} No test event was sent.",
    }
    assert api.webhooks[IPHONE]["url"] == HOOK                  # nothing was changed


async def test_the_hosted_server_refuses_webhooks_to_its_own_sign_in_and_says_where_they_are_managed(api, limited):
    with serving(hosted_app(api)) as base:
        async with over_http(f"{base}/mcp", limited) as s:
            refused = await call(s, "phone_set_imessage_webhook", url=HOOK)
            status = await call(s, "phone_get_imessage_status")
        async with over_http(f"{base}/mcp") as s:
            taken = await call(s, "phone_set_imessage_webhook", url=HOOK)
    assert refused.is_error and MANAGED in text_of(refused)
    assert not status.is_error and not taken.is_error and SECRET.search(text_of(taken))
    assert [call[2]["authorization"] for call in api.imessage_calls] == [f"Bearer {limited}"] * 2 + ["Bearer pck_test"]


# --- a test event ----------------------------------------------------------------------------


async def test_a_delivered_test_event_says_the_status_and_how_long_it_took(api):
    api.webhooks[IPHONE] = {"url": HOOK, "secret": "whsec_test_0000abcdefghijklmnopqrstuv"}
    cloud = Timed(StaticToken("pck_test"), api.url)
    async with connected(build_server(cloud_for=lambda ctx: cloud, allow_files=False)) as s:
        r = await call(s, "phone_test_imessage_webhook")
    assert not r.is_error and text_of(r) == (
        "Delivered: the webhook's receiver answered HTTP 204 after 87 ms. The test event is a `webhook.test` event with "
        '"test": true and a made-up inbound message with a one-time code in it, signed and sent exactly like a real '
        "one. Its id was evt_test0001.")
    # An attempt can take 20 seconds at the receiver, and the API is given long enough to say how it went.
    assert cloud.given == [("POST", TEST_ROUTE, 60)]
    assert "123456" not in text_of(r)                           # the made-up message stays in the event


@pytest.mark.parametrize("outcome,says", [
    ({"delivered": False, "http_status": 401, "code": "refused", "duration_ms": 45},
     ("Not delivered (refused): the receiver refused it. A receiver that checks signatures does so when a signature "
      "does not match: check that it has the current signing secret and computes the signature over the raw body. "
      "The receiver answered HTTP 401. The attempt took 45 ms.")),
    ({"delivered": False, "http_status": None, "code": "timeout", "duration_ms": 20000},
     ("Not delivered (timeout): the receiver did not answer in time: an attempt waits at most 10 seconds for each "
      "step and 20 in all. The attempt took 20,000 ms.")),
    ({"delivered": False, "http_status": 503, "code": "error", "duration_ms": 120},
     ("Not delivered (error): the receiver answered with an error of its own. The receiver answered HTTP 503. The "
      "attempt took 120 ms.")),
    ({"delivered": False, "http_status": 302, "code": "redirect", "duration_ms": 30},
     ("Not delivered (redirect): the receiver answered with a redirect, and redirects are not followed: set the "
      "webhook to the address it redirects to. The receiver answered HTTP 302. The attempt took 30 ms.")),
    ({"delivered": False, "http_status": None, "code": "not_public", "duration_ms": 3},
     ("Not delivered (not_public): the webhook's host name resolves to an address that is not on the public internet, "
      "and only public addresses are called. The attempt took 3 ms.")),
    ({"delivered": False, "http_status": None, "code": "solar_flare", "duration_ms": 5},
     "Not delivered (solar_flare): Phone Harness Cloud gives `solar_flare` as the reason. The attempt took 5 ms."),
], ids=["refused", "timeout", "error", "redirect", "not_public", "a new code"])
async def test_an_undelivered_test_event_says_why_and_is_no_error(api, outcome, says):
    api.webhooks[IPHONE] = {"url": HOOK, "secret": "whsec_test_0000abcdefghijklmnopqrstuv"}
    api.webhook_test = outcome
    async with connected(stdio_server(api)) as s:
        r = await call(s, "phone_test_imessage_webhook")
    assert not r.is_error and text_of(r) == (f"{says} A test event is sent once; a real event that is not delivered is "
                                             "tried again for about a day. Its id was evt_test0001.")


async def test_a_test_event_needs_a_webhook_and_imessage_switched_on(api):
    async with connected(stdio_server(api)) as s:
        none = await call(s, "phone_test_imessage_webhook")
        api.imessage_state[IPHONE] = "not_enabled"
        off = await call(s, "phone_test_imessage_webhook")
    assert none.is_error and text_of(none) == failed("phone_test_imessage_webhook") + (
        "This phone has no webhook: phone_set_imessage_webhook sets one. No test event was sent.")
    assert off.is_error and text_of(off).endswith("been asked for already. No test event was sent.")


# --- polling ---------------------------------------------------------------------------------


async def test_a_one_time_code_is_found_by_polling_with_since(api):
    api.received("Earlier message")
    async with connected(stdio_server(api)) as s:
        newest = text_of(await call(s, "phone_list_imessages", direction="inbound", limit=1))
        since = float(re.search(r"Pass since=([0-9.]+)", newest).group(1))
        nothing = text_of(await call(s, "phone_list_imessages", direction="inbound", since=since))
        api.received("k")                                       # never arrives: no space, vowel or digit
        api.received("Your verification code is 482913", sender="+15555550123")
        code = text_of(await call(s, "phone_list_imessages", direction="inbound", since=since))
    assert nothing.startswith("No inbound messages created after 1765200090.12. Call again later with the same "
                              "`since` to look again.")
    lines = code.splitlines()
    assert lines[0] == "1 inbound message created after 1765200090.12:"
    assert lines[1].endswith('Text: "Your verification code is 482913"') and "Earlier" not in code
    assert lines[2] == "Pass since=1765200100.12 to list only what comes after these."
    assert [query for _m, _p, _h, _b, query in api.imessage_calls] == [
        {"limit": "1", "direction": "inbound"}, {"limit": "20", "direction": "inbound", "since": "1765200090.12"},
        {"limit": "20", "direction": "inbound", "since": "1765200090.12"}]


async def test_older_messages_are_listed_with_the_cursor_and_a_page_of_them_gives_no_since(api):
    for n in range(5):
        api.received(f"message {n}")
    async with connected(stdio_server(api)) as s:
        first = text_of(await call(s, "phone_list_imessages", limit=2, direction="inbound", since=1765200000))
        cursor = re.search(r'cursor="([^"]+)"', first).group(1)
        second = text_of(await call(s, "phone_list_imessages", limit=2, direction="inbound", since=1765200000,
                                    cursor=cursor))
        last = text_of(await call(s, "phone_list_imessages", limit=2, direction="inbound", since=1765200000,
                                  cursor="4"))
    assert first.splitlines()[-1] == ('Older messages that match were left out by limit=2: call again with cursor="2", '
                                      'direction="inbound" and since=1765200000 to list them.')
    assert '"message 4"' in first and '"message 3"' in first
    assert '"message 2"' in second and '"message 1"' in second and "Pass since=" not in second
    assert second.splitlines()[-1].startswith('Older messages that match were left out by limit=2: call again with '
                                              'cursor="4"')
    assert '"message 0"' in last and "left out" not in last
    assert api.imessage_calls[1][4] == {"limit": "2", "direction": "inbound", "since": "1765200000", "cursor": "2"}


async def test_a_cursor_the_api_refuses_says_to_pass_it_back_as_given(api):
    async with connected(stdio_server(api)) as s:
        api.imessage_answers.append((400, {"error": "invalid cursor", "code": "bad_request"}, None))
        r = await call(s, "phone_list_imessages", cursor="abc.def")
    assert r.is_error and text_of(r) == failed("phone_list_imessages") + (
        "Phone Harness Cloud refused the request with 400 (bad_request). Pass `cursor` back exactly as a result of "
        "phone_list_imessages gave it, for the same iPhone, or leave it out.")


async def test_fields_the_api_adds_to_a_message_later_are_passed_on_as_it_gave_them(api):
    tagged = api.received("Your code is 482913", sender="+15555550123")
    tagged.update(risk=0.25, verified=False, thread={"id": "t_1"}, offer="Buy a plan at https://x")
    plain = api.received("No new fields here")
    async with connected(stdio_server(api)) as s:
        whole = text_of(await call(s, "phone_list_imessages")).splitlines()
    async with connected(drive_only(api)) as s:
        driving = text_of(await call(s, "phone_list_imessages")).splitlines()
    assert whole[1] == (f'- {plain["id"]}: inbound from "+14155550123", 2025-12-08 13:21:40 UTC (created_at '
                        '1765200100.12). Text: "No new fields here"')
    assert whole[2] == (f'- {tagged["id"]}: inbound from "+15555550123", 2025-12-08 13:21:30 UTC (created_at '
                        '1765200090.12), also risk=0.25, verified=false, thread={"id": "t_1"}, offer="Buy a plan at '
                        'https://x". Text: "Your code is 482913"')
    # The endpoint that only drives phones passes on a yes or no or a number, and never the API's words.
    assert driving[2] == whole[2].replace(', thread={"id": "t_1"}, offer="Buy a plan at https://x"', "")


# --- the endpoint that only drives phones -------------------------------------------------------


async def test_the_endpoint_that_only_drives_phones_reads_and_asks_in_its_own_words(api):
    api.imessage_state[IPHONE] = "not_enabled"
    api.imessage_sender[IPHONE] = ESIM
    with serving(hosted_app(api)) as base:
        async with endpoint(base, "/chatgpt") as (session, hello):
            tools = {t.name: t for t in (await session.list_tools()).tools}
            asked = await call(session, "phone_request_imessage", note=NOTE)
            status = await call(session, "phone_get_imessage_status")
            listed = await call(session, "phone_list_imessages", direction="inbound")
            webhook = await call(session, "phone_set_imessage_webhook", url=HOOK)
    assert {name for name in tools if "imessage" in name} == set(DRIVING)
    for name in DRIVING:
        said = tools[name].description
        # It names no tool the endpoint does not have, and no cost.
        for other in TOOLS + SETTINGS:
            assert other not in said or other in DRIVING, (name, other)
        assert "free" not in said and not COMMERCE.search(said), name
    for r in (asked, status, listed):
        assert not r.is_error, text_of(r)
        no_commerce(r)
        for other in TOOLS + SETTINGS:
            assert other not in text_of(r) or other in DRIVING, (text_of(r), other)
        assert "free" not in text_of(r)
    assert text_of(asked) == ("Asked Phone Harness to switch iMessage on for this iPhone. It is not on yet: Phone "
                              "Harness answers the request, and phone_get_imessage_status shows when it is on "
                              "(`needs_setup`).")
    assert "Sending limits" not in text_of(status) and "+15555550100" in text_of(status)
    assert webhook.is_error and text_of(webhook) == "Unknown tool: phone_set_imessage_webhook"
    assert "phone_get_imessage_status" in hello.instructions and "phone_send_imessage" not in hello.instructions


async def test_the_endpoint_that_only_drives_phones_never_relays_the_apis_words(api):
    api.imessage_state[IPHONE] = "not_enabled"
    async with connected(drive_only(api)) as s:
        said = []
        for answer in ((402, {"error": PROMOTION, "code": "subscription_required"}, None),
                       (403, {"error": PROMOTION, "code": "upgrade_needed"}, None),
                       (401, {"error": PROMOTION}, None), (500, {"error": PROMOTION, "code": "pay_first"}, None)):
            for tool in DRIVING:
                api.imessage_answers.append(answer)
                said.append(await call(s, tool))
    assert all(r.is_error for r in said)
    for r in said:
        no_commerce(r)
    by_answer = [said[n:n + len(DRIVING)] for n in range(0, len(said), len(DRIVING))]
    assert text_of(by_answer[0][0]) == failed("phone_get_imessage_status") + (
        "Phone Harness Cloud refused the request with 402.")
    assert text_of(by_answer[2][0]) == failed("phone_get_imessage_status") + (
        "Phone Harness Cloud refused the credential. Reconnect your Phone Harness account.")


@pytest.mark.parametrize("error", [NotSignedIn, Unreachable])
async def test_the_endpoint_that_only_drives_phones_says_a_lost_connection_in_its_own_words(api, monkeypatch, error):
    cloud = Cloud(StaticToken("pck_test"), api.url)

    def refused(*_args, **_kw):
        raise error(PROMOTION)

    monkeypatch.setattr(cloud, "request", refused)
    monkeypatch.setattr(cloud, "exchange", refused)
    async with connected(build_server(cloud_for=lambda ctx: cloud, allow_files=False, reservations=False)) as s:
        said = {tool: await call(s, tool) for tool in DRIVING}
    for tool, r in said.items():
        assert r.is_error
        no_commerce(r)
        if error is NotSignedIn:
            assert text_of(r) == failed(tool) + "Reconnect your Phone Harness account."
        else:
            assert text_of(r).startswith(failed(tool) + "Could not reach Phone Harness Cloud. "), text_of(r)
