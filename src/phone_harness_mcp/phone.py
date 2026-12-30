"""Sessions and ops: the API's vocabulary, in the words the tools use.

Screen and app tools take a session id as `device`. Every op goes to
`POST /sessions/{id}/op`, and the API's own executor runs it on whichever
phone the session holds, an Android emulator or a real iPhone, so this module
knows nothing about either. What a phone cannot do comes back as `Unsupported`.
Stealth mode and iMessage name the iPhone itself by device_id, even when
no session is running.

Errors are translated here, once, into sentences a model can act on.
"""
from __future__ import annotations

import base64
import re
import time

import anyio
from mcp.server.mcpserver.exceptions import ToolError

from .cloud import Cloud, CloudError, NotSignedIn, Unreachable

READY_WAIT = 240        # seconds to wait for a starting phone before giving it back, as the CLI does
READY_POLL = 2          # seconds between two looks at a phone that is starting
BUSY_WAIT = 12          # seconds of retrying a 409 "busy" before the model is told
OP_WAIT = 90            # seconds the API is given to answer one op
# A turn that has to change Portrait Orientation Lock goes through Settings
# first: about 46 s on the phone it was measured on, where a plain turn takes a
# second or two. The phone's host says to allow two minutes. Under the hosted
# server's 300 s, with room for the op that reads the size afterwards.
SLOW_OPS = {"device.rotate": 200}
DEFAULT_MINUTES = 30

# An iPhone on its lock screen. The phone's host refuses to touch it and says
# so with this code. The API's op route answers a plain 502 for that refusal
# today, so both are read: the code when the API passes it on, and otherwise a
# 502 from an op the host only refuses on a locked phone.
LOCKED_CODE = "locked"
LOCKED = ("The iPhone is locked or asleep. Call phone_wake, then try again. A cloud iPhone is set up with no "
          "passcode, so there is nothing to type and nothing to ask the user for.")
# How the op route begins its 400 for a name it does not serve; the names follow.
NOT_SERVED = "op must be one of:"
MAYBE_ASLEEP = ("If the iPhone is asleep, on its lock screen or showing the StandBy clock (a screenshot shows "
                "which), call phone_wake and try again.")
# A turn that did not come back may not have failed: one that has to change the
# rotation lock takes longer than the API has waited for an op, and the phone's
# host carries on. Asking again at once would start a second turn under the
# first, so the sentence says to look first.
MAYBE_STILL_TURNING = ("A turn that has to change the phone's rotation lock first takes about a minute and may "
                       "still be going: wait a minute, then take a screenshot to see which way up the phone is "
                       "before asking again.")


def needs_awake(op: str) -> bool:
    """Does the phone's host refuse this op while an iPhone shows its lock screen?
    Touching the screen, typing, the app switcher, launching an app, opening a
    link and turning the phone: yes. Looking at the screen and pressing Home: no."""
    return op.startswith("input.") or op in ("nav.recents", "apps.launch", "url.open", "device.rotate")


class PhoneError(ToolError):
    """A message for the model: what went wrong and what to do about it.

    A `ToolError`, so the SDK hands the sentence to the model as an `is_error`
    result instead of hiding it behind "Error executing tool"."""


class Unsupported(PhoneError):
    """This phone cannot do that, and retrying will not help."""


class Locked(PhoneError):
    """The phone is on its lock screen, and waking it is what gets past that."""


NO_AVAILABLE_PHONE = "No phone is available on your account."

# Loose on purpose: enough to be safe in a URL path. The API decides what exists.
DEVICE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
WHICH_DEVICE = ("`device` has to be an iPhone's device_id from phone_list_available_devices (an id like "
                "iph-0a1b2c3d4e), not a running phone's id.")
STEALTH_ERRORS = {
    403: "Stealth access is not enabled for this iPhone.",
    404: f"Could not find this iPhone's Stealth setting. {WHICH_DEVICE}",
}


def iphone_id(device: str) -> str:
    """The id as it goes into a path. One that could not be an id is refused here, and is not repeated."""
    name = device.strip()
    if not DEVICE_ID.fullmatch(name):
        raise PhoneError(WHICH_DEVICE)
    return name


def _drive_only_error(e: CloudError, sid: str | None) -> PhoneError:
    """Account/service errors for the ChatGPT endpoint, without upstream sales copy.

    The API can recommend a plan or return a payment link in any error or
    code. Use status-based messages here instead of trying to recognize every
    possible wording. Device content is still returned by the driving tools.
    """
    if e.status == 401:
        return PhoneError("Phone Harness Cloud refused the credential. Reconnect your Phone Harness account.")
    if e.status == 404 and sid:
        return PhoneError("This phone is not running or is not available on your account. "
                          "phone_list_available_devices shows the available phones.")
    if e.status == 400 and e.unsupported:
        return Unsupported("This operation is not available on this phone.")
    if e.status in (402, 403, 404) or (e.status == 400 and sid is None):
        return PhoneError(NO_AVAILABLE_PHONE)
    if e.status == 409 and e.code == LOCKED_CODE:
        return Locked(LOCKED)
    messages = {
        400: "The phone did not accept those arguments.",
        409: "The phone is not ready or is busy. Try again later.",
        410: "This phone is no longer available on your account.",
        413: "The request is too large.",
        422: "The phone could not find the requested app.",
    }
    return PhoneError(messages.get(e.status, "Phone Harness Cloud could not complete the request. Try again later."))


def minutes_left(session: dict) -> int | None:
    expires = session.get("expires_at")
    if not expires:
        return None
    try:
        return max(0, int((float(expires) - time.time()) // 60))
    except (TypeError, ValueError):
        return None


def describe(session: dict) -> str:
    """One line for a running phone: id, what it is, state, screen, time left."""
    what = session.get("device") or f"{session.get('platform') or ''} {session.get('kind') or ''}".strip() or "phone"
    bits = [f"{session['id']}: {what} ({session.get('platform')}/{session.get('kind')})", str(session.get("state", "?"))]
    screen = session.get("screen")
    if isinstance(screen, dict) and screen.get("w") and screen.get("h"):
        bits.append(f"screen {screen['w']}x{screen['h']}")
    left = minutes_left(session)
    if left is not None:
        bits.append(f"{left} min left")
    return ", ".join(bits)


class Phones:
    """The account's phones, as seen through one signed-in `Cloud`."""

    def __init__(self, cloud: Cloud, *, allow_commerce: bool = True):
        self.cloud = cloud
        self.allow_commerce = allow_commerce

    # --- the account ---------------------------------------------------------

    def me(self) -> dict:
        return self._call("GET", "/me")

    def get_stealth_mode(self, device: str) -> dict:
        return self._call("GET", f"/me/devices/{iphone_id(device)}/stealth", errors=STEALTH_ERRORS)

    def set_stealth_mode(self, device: str, enabled: bool) -> dict:
        body = {"mode": "stealth" if enabled else "normal"}
        return self._call("PUT", f"/me/devices/{iphone_id(device)}/stealth", body, errors=STEALTH_ERRORS)

    def running(self) -> list[dict]:
        live = self._call("GET", "/sessions")
        if isinstance(live, dict):
            live = live.get("sessions") or []
        # The API can keep a failed session after cleanup. A closing session still holds the phone.
        return [s for s in live if isinstance(s, dict) and s.get("id") and s.get("state") != "error"]

    # --- sessions -------------------------------------------------------------

    def start(self, body: dict) -> dict:
        return self._call("POST", "/sessions", body)

    def session(self, sid: str) -> dict:
        return self._call("GET", f"/sessions/{sid}", sid=sid)

    def stop(self, sid: str) -> dict:
        return self._call("DELETE", f"/sessions/{sid}", sid=sid)

    def platform(self, sid: str) -> str | None:
        """"ios" or "android", or None when the API will not say. Asked only to
        word an error that has already happened, so it never raises one."""
        try:
            session = self.cloud.request("GET", f"/sessions/{sid}")
        except (CloudError, NotSignedIn, Unreachable):
            return None
        value = session.get("platform") if isinstance(session, dict) else None
        return value if isinstance(value, str) else None

    # --- ops ------------------------------------------------------------------

    def ops(self, sid: str) -> list[str]:
        return list(self._call("GET", f"/sessions/{sid}/ops", sid=sid).get("ops") or [])

    def op(self, sid: str, op: str, /, **kw):
        """Run one op. A phone busy with another op is retried for a while
        first: one op at a time is the API's contract, not a fault."""
        deadline = time.monotonic() + BUSY_WAIT
        retried_outage = False
        while True:
            try:
                return self.cloud.request("POST", f"/sessions/{sid}/op", {"op": op, "kw": kw},
                                          timeout=SLOW_OPS.get(op, OP_WAIT))["result"]
            except CloudError as e:
                if e.status == 409 and e.retry_after is not None and time.monotonic() < deadline:
                    time.sleep(min(max(e.retry_after, 0.2), 2))
                    continue
                if e.status == 503 and not retried_outage:
                    retried_outage = True        # the phone's input service is restarting; once more
                    time.sleep(2)
                    continue
                if e.status == 400 and not e.unsupported and e.error.startswith(NOT_SERVED):
                    # The route names what it serves, and this op is not on the
                    # list: an API from before the op was offered. To the model
                    # that is a phone that cannot do it, not a mistake of its own.
                    raise Unsupported(f"Phone Harness Cloud does not offer {op!r} yet.") from None
                error = self._translate(e, sid, allow_commerce=self.allow_commerce)
                if e.status == 502 and needs_awake(op) and self.platform(sid) == "ios":
                    # The API does not say why the phone did not do it. A locked
                    # iPhone is one reason, and the one a tool here can fix.
                    error = PhoneError(f"{error} {MAYBE_ASLEEP}"
                                       + (f" {MAYBE_STILL_TURNING}" if op == "device.rotate" else ""))
                raise error from None
            except (NotSignedIn, Unreachable) as e:
                raise self._connection_error(e) from None

    def capture(self, sid: str) -> tuple[bytes, dict | None]:
        """The screen as PNG bytes, and the phone's coordinate bounds."""
        result = self.op(sid, "screen.capture")
        if not isinstance(result, dict) or not result.get("png_b64"):
            raise PhoneError("the phone returned no screenshot")
        try:
            png = base64.b64decode(result["png_b64"])
        except (ValueError, TypeError):
            raise PhoneError("the phone returned a screenshot that could not be decoded") from None
        bounds = result.get("bounds")
        return png, bounds if isinstance(bounds, dict) else None

    def bounds(self, sid: str) -> dict:
        result = self.op(sid, "screen.bounds")
        if not isinstance(result, dict) or not result.get("w") or not result.get("h"):
            raise PhoneError("the phone did not report its screen size")
        return result

    # --- errors ---------------------------------------------------------------

    def _call(self, method, path, body=None, sid=None, *, errors: dict[int, str] | None = None):
        try:
            return self.cloud.request(method, path, body)
        except CloudError as e:
            if errors and e.status in errors:
                raise PhoneError(errors[e.status]) from None
            raise self._translate(e, sid, allow_commerce=self.allow_commerce) from None
        except (NotSignedIn, Unreachable) as e:
            raise self._connection_error(e) from None

    def _connection_error(self, e: NotSignedIn | Unreachable) -> PhoneError:
        if self.allow_commerce:
            return PhoneError(str(e))
        if isinstance(e, NotSignedIn):
            return PhoneError("Reconnect your Phone Harness account.")
        return PhoneError("Could not reach Phone Harness Cloud. Try again later.")

    @staticmethod
    def _translate(e: CloudError, sid: str | None, *, allow_commerce: bool = True) -> PhoneError:
        if not allow_commerce:
            return _drive_only_error(e, sid)
        if e.status == 401:
            return PhoneError(f"Phone Harness Cloud refused the credential ({e.error}). Check the API key, or run "
                              "`phone-harness cloud login` again.")
        if e.status == 404 and sid:
            return PhoneError(f"device {sid} is not running: it ended, or it is not this account's. "
                              "phone_list_available_devices shows what is running.")
        if e.status == 400 and e.unsupported:
            return Unsupported(e.error)
        if e.status == 409 and e.code == LOCKED_CODE:
            return Locked(LOCKED)
        if e.status in (400, 403, 404, 409, 410, 413):
            text = e.error
            if e.code and e.code not in text:
                text = f"{text} ({e.code})"
            return PhoneError(text)
        return PhoneError(f"Phone Harness Cloud answered {e.status}: {e.error}")


async def start_and_wait(ph: Phones, body: dict, ctx) -> dict:
    """Start a session and wait until its phone is ready; the session as the
    API last described it.

    What phone_start_device does, and what a tool that needs a phone running
    does first (an iMessage needs a session on its iPhone), so the two start
    one the same way. `ctx` is told each new phase. A phone that is not ready
    after READY_WAIT is given back."""
    session = await anyio.to_thread.run_sync(ph.start, body)
    sid = session["id"]
    started = time.monotonic()
    shown = None
    while session.get("state") != "ready":
        if session.get("state") in ("error", "closing"):
            if not ph.allow_commerce:
                raise PhoneError("The phone did not start. phone_list_available_devices shows "
                                 "the phones available on your account.")
            raise PhoneError(f"The phone did not start: {session.get('error') or session['state']}")
        elapsed = time.monotonic() - started
        if elapsed >= READY_WAIT:
            try:
                await anyio.to_thread.run_sync(ph.stop, sid)
            except PhoneError:
                pass
            raise PhoneError(f"Gave up after {READY_WAIT}s waiting for the phone; asked the service to end session {sid}.")
        progress = session.get("progress") or {}
        phase = progress.get("phase") or "provisioning"
        if progress.get("queue_position"):
            phase += f", position {progress['queue_position']} in the queue"
        if not ph.allow_commerce:
            # Progress is service-authored copy too; do not relay an upsell.
            phase = "Starting the phone."
        if phase != shown:
            shown = phase
            try:
                await ctx.report_progress(elapsed, READY_WAIT, phase)
            except Exception:   # a client without a progress token
                pass
        await anyio.sleep(READY_POLL)
        session = await anyio.to_thread.run_sync(ph.session, sid)
    return session
