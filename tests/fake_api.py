"""Enough of api.phone-harness.com to drive the server end to end, in one thread.

Shapes follow phone-cloud's docs/api.md: bearer auth, `GET /me`, the session
lifecycle, and `POST /sessions/{sid}/op` with its 400/404/409 contract. Every
op lands in `.ops`, every request in `.requests`, so a test can assert what the
server actually sent. The same process also plays the OAuth token endpoint, so
the CLI-login refresh path can be tested without Clerk.

An iPhone here can be on its lock screen (`.locked`), as a real one is after it
has been left alone. The phone's host then refuses to touch it, and the op
route answers what phone-cloud's answers: a plain 502 with no reason. Set
`.locked_code` for an API that passes the host's own `409 locked` on instead.

It also plays the reservation routes (docs/api.md, "Reservations"): a phone is
asked for, the answer is a quote and a Stripe Checkout link, and nothing here
ever charges anyone. `.reservation_calls` keeps each of those requests with its
headers and body.

And it plays iMessage on the account's iPhone (phone-cloud's contract for
PHO-483, v3): `POST` and `GET /me/devices/{device_id}/imessage/messages`,
`POST /me/devices/{device_id}/imessage/setup`, and the `imessage` object each
iPhone carries in `GET /me`. Nothing is sent to anyone: a send becomes a row
in `.messages` with whatever `.imessage_outcome` says became of it, and five
failed ones in a row pause the phone. A send is answered once the phone has
handed the message to Messages (`sent`, when how it went comes later), or
with how it went when it asked to wait for that (`wait: "delivered"`). A send asked for again under its key is
answered before anything else is looked at, with the message as it stands.
With iMessage switched off for a phone, a send and a setup are refused and its
history reads as empty. A message arrives only when its text holds a space, a
Latin vowel or a digit (`arrives`). `.imessage_calls` keeps each request with
its headers, body and query. No error here repeats a recipient or a message's
text, as the API's never do.

The launch of iMessage to every customer (phone-cloud's contract v1 for
PHO-483) is played too: `GET` and `PUT /me/devices/{device_id}/imessage` (the
status, and the settings: a webhook, its signing secret), `POST .../request`
(asking Phone Harness to switch iMessage on) and `POST .../webhook/test`. The
status carries `request` and `sender`. A token marked `limited` is a sign-in
that may only drive phones: the settings and the test event are the account's,
and refuse it with `scope_limited`, and its status shows only the webhook's
host. A test event goes nowhere: `.webhook_test` is what it came to. Set
`.imessage_launch` False for an API from before the launch.

A read of the history can be held (`wait`, phone-cloud's long-poll for
PHO-483): it is answered at once when a message newer than `since` is there,
and otherwise held until one arrives or `wait` seconds are up. Its page is the
oldest of those messages, newest first, with `next_since`. How a held read
passes its time is the test's: `.pass_time(seconds, arrived)` (unset, it is
answered at once). Set `.imessage_holds` False for an API from before held
reads, which refuses `wait` as it refuses any parameter a read does not take.
"""
from __future__ import annotations

import base64
import json
import re
import struct
import threading
import time
import unicodedata
import urllib.parse
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PUBLIC_OPS = ("screen.capture", "screen.bounds", "screen.require", "screen.text", "screen.text_pixels",
              "input.tap", "input.press", "input.drag", "input.scroll", "input.keys", "input.text",
              "nav.home", "nav.back", "nav.recents", "apps.launch", "apps.current", "apps.list", "tree",
              # Admitted by name, not by a `device.` prefix: waking an iPhone, turning it, and
              # handing it a link.
              "device.wake", "device.rotate", "url.open")
ORIENTATIONS = ("portrait", "landscape_left", "landscape_right")
# What the phone's host will not do while an iPhone shows its lock screen
# (phone-host, `OPS`). Looking at the screen and pressing Home are not here.
GATED = ("screen.require", "input.tap", "input.press", "input.drag", "input.scroll", "input.keys", "input.text",
         "nav.recents", "apps.launch", "url.open", "device.rotate")
HOST_LOCKED = "The iPhone is locked. Unlock it on the phone, then retry; the host never enters a passcode."
NOT_DONE = "The phone did not complete that operation."
URL_MAX = 4096
SAFARI = "com.apple.mobilesafari"
UNSET = object()        # "no answer was scripted", where None is an answer a host can give

BOUNDS = {"x": 0, "y": 0, "w": 390, "h": 844, "id": "mock"}
# The capture is twice the coordinate space on each side, like a Retina iPhone,
# so the mapping text has something to say.
CAPTURE_SIZE = (780, 1688)
TEXT = [
    {"text": "Hello Cloud", "confidence": 1.0, "source": "tree", "x": 195.0, "y": 200.0, "w": 200.0, "h": 30.0},
    {"text": "Continue", "confidence": 1.0, "source": "tree", "x": 195.0, "y": 500.0, "w": 160.0, "h": 44.0},
]


CHECKOUT = "https://checkout.stripe.com/c/pay/cs_test_"
DEPOSIT = 2000
# (standard, intro) cents for one phone for one billing period. For a short
# while the API took a reservation for a cloud Android, before it had a price.
# It refuses one now, and these tools never ask, but one made then can still
# be on the account.
PRICES = {("iphone", "monthly"): (8000, 5000), ("iphone", "annual"): (76800, 48000),
          ("iphone_esim", "monthly"): (10000, 6500), ("iphone_esim", "annual"): (96000, 62400),
          ("android", "monthly"): (None, None), ("android", "annual"): (None, None)}
DETAIL = {
    "pending_payment": "This reservation is not finished. Pay the deposit to hold a place.",
    "queued": "You are in the queue. Cancel any time and the deposit comes back in full.",
    "cancelling": "You have left the queue. Your deposit is on its way back to your card.",
    "granted": "Your phone is yours. The deposit went towards your first bill.",
    "ended": "The plan for this phone has ended.",
    "cancelled": "You left the queue and the deposit was refunded in full.",
}
NEVER_PAID = "This reservation was never paid for, so nothing was charged and no place is held."
GRANTED_REFUSAL = ("Your phone has been handed over, and its deposit went towards your first bill. "
                   "Manage the plan from your account.")


IPHONE = "iph-a1b2c3"            # the account's iPhone, as `GET /me` lists it
# What an iMessage route refuses with, by code: the status and a sentence. None
# of the sentences says who a message was for or what it said.
IMESSAGE_REFUSALS = {
    "bad_recipient": (400, "Send to one phone number or one email address."),
    "bad_text": (400, "A message is 1 to 4,000 characters of text."),
    "bad_wait": (400, 'wait is "sent" or "delivered", or wait_seconds a number from 0 to 30, and not both.'),
    "bad_request": (400, "That request was not understood."),
    "imessage_not_enabled": (403, "iMessage is not switched on for this phone."),
    "imessage_needs_setup": (409, "iMessage is switched on for this phone, and setup has not been run on it yet."),
    "imessage_paused": (409, "iMessage is paused on this phone after five failed sends in a row."),
    "no_session": (409, "Start a session on this iPhone first."),
    "idempotency_conflict": (409, "Idempotency-Key was already used with a different request."),
    "rate_limited": (429, "This phone has reached one of its sending limits."),
    "imessage_unavailable": (503, "iMessage is closed right now."),
    "imessage_busy": (503, "Too many messages are being sent right now."),
    "imessage_already_enabled": (409, "iMessage is already switched on for this phone."),
    "no_webhook": (409, "This phone has no webhook."),
    "bad_webhook_url": (400, "The webhook URL must be https, on a public host, with no user name or password."),
    "scope_limited": (403, "this sign-in can drive phones, not manage the account; use the dashboard or an API key"),
    "too_many_waits": (429, "Too many reads are waiting at once. Try again in a moment."),
}
# What a read with a parameter it does not take is refused with: the parameters it takes. An API from before held
# reads does not take `wait`, and says so in these words.
OLD_QUERY = "the query may hold limit, cursor, direction and since"
HELD_QUERY = "the query may hold limit, cursor, direction, since and wait"
MAX_HOLD = 30           # the longest a read is held, in seconds
# What a send answers for an iPhone in each state other than `ready`. A setup
# answers the first and the last of them too. Reading answers only the last: a
# phone with the switch off reads as empty, and one that is paused, or not set
# up yet, can still be read.
IMESSAGE_STATES = {"not_enabled": "imessage_not_enabled", "needs_setup": "imessage_needs_setup",
                   "paused": "imessage_paused", "unavailable": "imessage_unavailable"}
# Why a setup did not finish, as the API says it in the `error` of its 409. The
# contract says what each sentence is about and not how it is worded.
NO_SHORTCUTS = "The Phone Harness shortcuts are not on this phone, so it is not set up. Write to Phone Harness."
NOBODY_ANSWERED = ("The phone asked a question and nobody answered it, so it is not set up. Run setup again and "
                   "answer on the phone's screen while it runs: Allow, or Always Allow where that is offered.")
PAUSE_AFTER = 5          # failed sends in a row
IMESSAGE_LIMITS = {"new_contacts_per_day": 25, "new_contacts_per_hour": 10, "sends_per_day": 1000,
                   "sends_per_recipient_per_minute": 30}
EMAIL = re.compile(r"[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+")
# Who an iPhone's messages come from, as its status says: its number with an eSIM line, else its Apple Account.
APPLE_ID = {"kind": "apple_id", "number": None,
            "detail": "Messages come from the email address of the Apple Account on this iPhone."}
ESIM = {"kind": "number", "number": "+15555550100", "detail": "Messages come from this iPhone's phone number."}
# What a test event came to, when a test does not say otherwise: delivered, as a receiver that is up answers.
DELIVERED = {"delivered": True, "http_status": 204, "code": None, "duration_ms": 87}
# Hosts a webhook may not be on: the API calls public addresses only.
PRIVATE_HOSTS = re.compile(r"(localhost|127\.\d+\.\d+\.\d+|10\.\d+\.\d+\.\d+|192\.168\.\d+\.\d+|.*\.local|"
                           r".*\.internal)", re.IGNORECASE)


def refusal(code, **fields):
    """An iMessage refusal as the API words it, as (status, body, headers): the
    body is `error`, `code`, and whatever fields that code carries. A cap and a
    service with too many sends in flight say when to come back, in the body
    and in a `Retry-After` header. Too many held reads at once says it in the
    header only. A test can put one in `.imessage_answers`."""
    status, sentence = IMESSAGE_REFUSALS[code]
    if code == "too_many_waits":
        return status, {"error": sentence, "code": code, **fields}, {"Retry-After": "2"}
    if code == "imessage_busy":
        fields.setdefault("retry_after_seconds", 2)
    after = fields.get("retry_after_seconds")
    headers = {"Retry-After": f"{after:g}"} if code in ("rate_limited", "imessage_busy") and after is not None else None
    return status, {"error": sentence, "code": code, **fields}, headers


def arrives(text):
    """Does a message with this text reach the API at all? iOS has no trigger
    for "any message": the phone's automation runs when the text holds a space,
    a Latin vowel (a e i o u y, in either case, with or without an accent) or a
    digit. A lone "Hmm" or "k", an emoji or a picture by itself does not, nor
    does one word in a script that is not Latin, nor text of any length in a
    script written without spaces (Chinese, Japanese, Thai) that holds none."""
    plain = "".join(c for c in unicodedata.normalize("NFD", text) if not unicodedata.combining(c))
    return re.search(r"[ aeiouyAEIOUY0-9]", plain) is not None


def recipient(to):
    """A recipient as the API reads it: a phone number in + form (a ten-digit
    one is read as a US number) or an email address. None for anything else."""
    if not isinstance(to, str):
        return None
    to = to.strip()
    if EMAIL.fullmatch(to):
        return to
    digits = re.sub(r"[\s().-]", "", to)
    if re.fullmatch(r"\+[1-9][0-9]{7,14}", digits):
        return digits
    if re.fullmatch(r"[2-9][0-9]{9}", digits):
        return "+1" + digits
    return None


def rid(n):
    return "rsv_" + f"{n:024x}"


def reservation(n, phone_type="iphone", plan="monthly", quantity=1, status="pending_payment", *,
                position=None, granted=0, paid_days_ago=None, intro=True, uid="u_1"):
    """One reservation as the API shows it, in whichever state `status` names. `uid` is the
    fake's own note of whose it is and is never sent."""
    standard, intro_cents = PRICES[(phone_type, plan)]
    lines = []
    if standard is not None:
        rest = quantity
        if intro and intro_cents is not None:
            lines.append({"tier": "intro", "quantity": 1, "unit_cents": intro_cents})
            rest -= 1
        if rest:
            lines.append({"tier": "standard", "quantity": rest, "unit_cents": standard})
    first = sum(line["quantity"] * line["unit_cents"] for line in lines) if lines else None
    total = DEPOSIT * quantity
    unpaid = status == "pending_payment" or (status == "cancelled" and paid_days_ago is None)
    credited = 0 if unpaid else DEPOSIT * granted
    held = total - credited if status in ("queued", "cancelling") else 0
    refunded = total - credited if status in ("cancelled", "granted", "ended") and not unpaid else 0
    pending = status == "pending_payment"
    return {
        "uid": uid, "reservation_id": rid(n), "status": status, "phone_type": phone_type, "plan": plan,
        "quantity": quantity, "created_at": time.time() - 86400 * (paid_days_ago or 0) - 60,
        "paid_at": None if unpaid else time.time() - 86400 * (paid_days_ago or 0),
        "position": position if status == "queued" else None,
        "queued": quantity - granted if status == "queued" else 0,
        "granted": 0 if unpaid else granted,
        "ended": granted if status == "ended" else 0,       # phones whose plan has since ended
        "deposit": {"paid_cents": 0 if unpaid else total, "refundable_cents": held,
                    "credited_cents": credited, "refunded_cents": refunded, "currency": "usd"},
        "can_cancel": status in ("pending_payment", "queued"),
        "checkout_url": CHECKOUT + f"{n:06d}" if pending else None,
        "expires_at": time.time() + 86400 if pending else None,
        "quote": {"currency": "usd", "interval": "month" if plan == "monthly" else "year",
                  "deposit": {"per_phone_cents": DEPOSIT, "phones": quantity, "total_cents": total,
                              "refundable": True},
                  "priced": standard is not None, "lines": lines, "first_period_cents": first,
                  "due_at_handover_cents": first - total if first is not None else None},
        "detail": NEVER_PAID if status == "cancelled" and unpaid else DETAIL[status],
    }


def solid_png(w, h, rgb=(240, 240, 245)):
    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data))
    row = b"\x00" + bytes(rgb) * w
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(row * h)) + chunk(b"IEND", b""))


class FakeCloud:
    def __init__(self, ready_after=1):
        self.ready_after = ready_after          # GETs of a provisioning session before it is ready
        self.tokens = {"pck_test": {"uid": "u_1", "email": "me@example.com"}}
        self.refresh_tokens = {"rt_old": ("at_new", "rt_new")}
        self.sessions = {}
        self.ops = []           # (sid, op, kw)
        self.requests = []      # (method, path, bearer)
        self.busy_times = 0     # the next N ops answer 409 busy
        self.outage_times = 0   # the next N ops answer 503
        self.lock = threading.Lock()
        self._png = base64.b64encode(solid_png(*CAPTURE_SIZE)).decode()
        self._png_wide = base64.b64encode(solid_png(CAPTURE_SIZE[1], CAPTURE_SIZE[0])).decode()
        self.turned = set()           # ids of sessions whose screen is on its side: a landscape app, a turned phone
        self.stale_bounds = False     # True: the size reported is the one the session started with, turned or not
        self._n = 0
        self._server = None
        self._thread = None
        self.me_patch = None          # merged over GET /me; None drops a key
        self.stealth_allowed = True
        self.session_mode = "normal"  # the mode saved for the account's iPhone
        self.switch_live = True       # False: a running session keeps its mode
        self.stealth_bodies = []      # each PUT, in order
        self.reservations = {}        # reservation_id -> reservation, in the order made
        self.reservation_keys = {}    # (uid, Idempotency-Key) -> (body, reservation_id)
        self.reservation_calls = []   # (method, path, headers with lowercase names, body)
        self.reservation_fail = None  # (status, body, headers): the next reservation request answers this
        self.reservation_drop = 0     # the next N creates are made, and then never answered
        self.account_name = "Ada King"  # the name on file; None for an account that has none
        self.reserved_names = {}      # reservation_id -> [first, last] as the API would store them
        self.reservations_live = True  # False: an API from before reservations; every route under it is a 404
        self.checkout = None          # set: every new reservation's checkout_url is this instead
        self.locked = set()           # ids of sessions whose iPhone shows its lock screen
        self.locked_code = False      # True: the route passes the host's `409 locked` on; False: its plain 502
        self.passcode = False         # True: a passcode was set on the phone, so a wake leaves it locked
        self.old_host = ()            # ops an iPhone's host does not have yet
        self.wake_answers = UNSET     # set: what `device.wake` answers, in place of the state it left
        self.not_served = ()          # ops this API's route does not serve yet: an API from before them
        self.app_turns = True         # False: the app in front supports one way up, and stays that way
        self.rotate_answers = UNSET   # set: what `device.rotate` answers, in place of the orientation reached
        self.fail_bounds = False      # True: the phone does not answer when asked its screen size
        self.fail_capture = False     # True: the phone does not answer when asked for a screenshot
        self.turn_lag = 0             # how many screenshots after a turn still show the old way up
        self.upright_lock = set()     # ids of sessions whose iPhone has Portrait Orientation Lock on
        self.home_turns = False       # True: a large iPhone, whose Home Screen turns with the phone
        self.imessage_live = True     # False: an API from before iMessage; its routes are 404 and /me says nothing
        self.imessage_state = {IPHONE: "ready"}   # each iPhone's: ready, not_enabled, needs_setup, paused, unavailable
        self.imessage_stops = None    # set: why a setup does not finish on the phone, in the API's sentence
        self.imessage_paired = {}     # device_id -> when setup last ran on it
        self.imessage_failures = {}   # device_id -> failed sends in a row
        self.messages = []            # every iPhone's history, oldest first
        self.imessage_calls = []      # (method, path, headers with lowercase names, body, query)
        self.imessage_keys = {}       # (uid, device_id, Idempotency-Key) -> (body, message id)
        self.imessage_answers = []    # (status, body, headers): what the next iMessage requests answer, in turn
        self.imessage_outcome = ("delivered", None)     # what becomes of a send: its status and reason
        self.imessage_drop = 0        # the next N sends or setups are made, and then never answered
        self.imessage_in_flight = None  # "queued" or "sending": how a send asked for again is found, still at it
        self._clock = 1765200090.12   # when the next message is created; each one is ten seconds on
        self.imessage_launch = True   # False: an API from before the launch: no request or test route, and a
                                      # status with no `request` or `sender`
        self.imessage_requests = {}   # device_id -> {requested_at, note}: asked for, and not answered yet
        self.imessage_sender = {IPHONE: APPLE_ID}   # device_id -> who its messages come from
        self.webhooks = {}            # device_id -> {"url", "secret"}
        self.webhook_test = dict(DELIVERED)     # what the next test event comes to
        self._secrets = 0             # how many signing secrets were made
        self.imessage_holds = True    # False: an API from before held reads, which refuses `wait`
        self.pass_time = None         # set: `pass_time(seconds, arrived)`, how a held read waits; unset, it does not

    # --- lifecycle --------------------------------------------------------------

    def start(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                fake.handle(self, "GET")

            def do_POST(self):
                fake.handle(self, "POST")

            def do_DELETE(self):
                fake.handle(self, "DELETE")

            def do_PUT(self):
                fake.handle(self, "PUT")

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        # A short poll, because `stop` waits one out and every test stops a server.
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02},
                                        daemon=True)
        self._thread.start()
        return self

    @property
    def url(self):
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def stop(self):
        self._server.shutdown()
        self._server.server_close()

    # --- plumbing ---------------------------------------------------------------

    @staticmethod
    def _send(h, status, body, headers=None):
        data = json.dumps(body).encode()
        h.send_response(status)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            h.send_header(k, str(v))
        h.end_headers()
        h.wfile.write(data)

    def _body(self, h):
        n = int(h.headers.get("Content-Length") or 0)
        raw = h.rfile.read(n) if n else b""
        if n > (1 << 20):
            raise _Reply(413, {"error": "body too large"})
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except ValueError:
            raise _Reply(400, {"error": "bad json"}) from None
        if not isinstance(data, dict):
            raise _Reply(400, {"error": "body must be an object"})
        return data

    def handle(self, h, method):
        path = urllib.parse.urlsplit(h.path).path
        auths = h.headers.get_all("Authorization") or []
        bearer = auths[0][7:] if auths and auths[0].lower().startswith("bearer ") else None
        with self.lock:
            self.requests.append((method, path, bearer))
        try:
            if path == "/oauth/token" and method == "POST":
                return self._token_endpoint(h)
            if path == "/health":
                return self._send(h, 200, {"ok": True})
            if len(auths) > 1:
                raise _Reply(400, {"error": "one Authorization header"})
            user = self.tokens.get(bearer) if bearer else None
            if not user:
                raise _Reply(401, {"error": "sign in"})
            status, body, headers = self.route(method, path, user, h)
            self._send(h, status, body, headers)
        except _Reply as r:
            self._send(h, r.status, r.body, r.headers)
        except _Dropped:
            h.close_connection = True       # the request was handled; its answer never arrives

    def _token_endpoint(self, h):
        n = int(h.headers.get("Content-Length") or 0)
        form = dict(urllib.parse.parse_qsl(h.rfile.read(n).decode()))
        if form.get("grant_type") != "refresh_token":
            return self._send(h, 400, {"error": "unsupported_grant_type"})
        grant = self.refresh_tokens.get(form.get("refresh_token"))
        if not grant or not form.get("client_id"):
            return self._send(h, 400, {"error": "invalid_grant"})
        access, refresh = grant
        self.tokens.setdefault(access, {"uid": "u_1", "email": "me@example.com"})
        return self._send(h, 200, {"access_token": access, "refresh_token": refresh, "expires_in": 3600})

    # --- routes -----------------------------------------------------------------

    def route(self, method, path, user, h):
        parts = path.strip("/").split("/")
        if path == "/me" and method == "GET":
            return 200, self.me(user), None
        if path == "/sessions" and method == "GET":
            return 200, [self.public(s) for s in self.sessions.values()
                         if s["uid"] == user["uid"] and s["state"] != "closed"], None
        if path == "/sessions" and method == "POST":
            return self.create(user, self._body(h))
        if parts[0] == "reservations":
            return self.reservation_route(method, path, parts, user, h)
        if parts[:2] == ["me", "devices"] and parts[3:] == ["stealth"] and method in ("GET", "PUT"):
            return self.stealth_route(method, parts[2], user, h)
        if parts[:2] == ["me", "devices"] and len(parts) >= 4 and parts[3] == "imessage":
            return self.imessage_route(method, path, parts, user, h)
        if len(parts) >= 2 and parts[0] == "sessions":
            s = self.sessions.get(parts[1])
            if not s or s["uid"] != user["uid"] or s["state"] == "closed":
                raise _Reply(404, {"error": "no such session"})
            if len(parts) == 2 and method == "GET":
                self.tick(s)
                return 200, self.public(s), None
            if len(parts) == 2 and method == "DELETE":
                s["state"] = "closed"
                return 200, {"released": True}, None
            if len(parts) == 3 and parts[2] == "ops" and method == "GET":
                if s["state"] != "ready":
                    raise _Reply(409, {"error": "the phone is not ready"})
                return 200, {"ops": [op for op in self.served() if op not in self.unsupported(s)]}, None
            if len(parts) == 3 and parts[2] == "op" and method == "POST":
                return self.run_op(s, self._body(h))
        raise _Reply(404, {"error": "not found"})

    def me(self, user):
        body = {"uid": user["uid"], "email": user["email"], "balance_cents": 1250, "price_cents_per_minute": 5,
                "billing_mode": "credits", "session_limit": 2,
                "unnamed": {"platform": "android", "kind": "emulator", "temporary": True},
                "available": [
                    {"platform": "android", "kind": "emulator", "label": "Saved phone", "id": "prof-1", "state": "stored"},
                    {"platform": "android", "kind": "emulator", "label": "Android emulator", "temporary": True},
                    {"platform": "ios", "kind": "device", "label": "My iPhone", "id": IPHONE,
                     "state": "available", "stealth_allowed": self.stealth_allowed,
                     "session_mode": self.session_mode, "stealth": self.session_mode == "stealth"},
                ]}
        for key, value in (self.me_patch or {}).items():
            if value is None:
                body.pop(key, None)
            else:
                body[key] = value
        if self.imessage_live and isinstance(body.get("available"), list):
            # An API that has iMessage says where each iPhone stands with it.
            body["available"] = [self.with_imessage(entry) for entry in body["available"]]
        return body

    def with_imessage(self, entry):
        state = self.imessage_state.get(entry.get("id")) if isinstance(entry, dict) else None
        if not state or entry.get("platform") != "ios":
            return entry
        return {**entry, "imessage": {"enabled": state != "not_enabled", "state": state}}

    def create(self, user, body):
        if "provider" in body:
            raise _Reply(400, {"error": "provider was replaced by platform and kind"})
        if ("platform" in body) != ("kind" in body):
            raise _Reply(400, {"error": "platform and kind go together"})
        platform, kind = body.get("platform", "android"), body.get("kind", "emulator")
        if (platform, kind) not in (("android", "emulator"), ("ios", "device")):
            raise _Reply(400, {"error": "no phone of that platform and kind is available to this account"})
        timeout = int(body.get("timeout_seconds") or 300)
        self._n += 1
        sid = f"s_{self._n:04d}"
        s = {"id": sid, "uid": user["uid"], "state": "provisioning", "platform": platform, "kind": kind,
             "device": "iPhone" if platform == "ios" else "Android emulator", "polls": 0,
             "timeout_seconds": timeout, "expires_at": time.time() + timeout, "created": body,
             "progress": {"phase": "booting"}}
        self.sessions[sid] = s
        return 202, self.public(s), None

    def running(self, platform="ios", uid="u_1"):
        """A phone that is already running, and its session id. A test about
        what a running phone does need not wait the two seconds a start takes."""
        self._n += 1
        sid = f"s_{self._n:04d}"
        self.sessions[sid] = {"id": sid, "uid": uid, "state": "ready", "platform": platform,
                              "kind": "device" if platform == "ios" else "emulator",
                              "device": "iPhone" if platform == "ios" else "Android emulator", "polls": 0,
                              "timeout_seconds": 1800, "expires_at": time.time() + 1800, "created": {}}
        return sid

    def tick(self, s):
        if s["state"] == "provisioning":
            s["polls"] += 1
            if s["polls"] >= self.ready_after:
                s["state"] = "ready"
                s.pop("progress", None)

    @staticmethod
    def public(s):
        out = {k: v for k, v in s.items() if k not in ("uid", "polls", "created")}
        out["screen"] = {"w": BOUNDS["w"], "h": BOUNDS["h"]} if s["state"] == "ready" else None
        return out

    def served(self):
        return [op for op in PUBLIC_OPS if op not in self.not_served]

    def unsupported(self, s):
        if s["platform"] == "ios":
            return {"nav.back", "apps.list", "tree"} | set(self.old_host)
        return {"nav.back", "device.wake", "device.rotate", "url.open"}      # the Android worker has none of these

    def run_op(self, s, body):
        if s["state"] != "ready":
            raise _Reply(409, {"error": "the phone is not ready"})
        op, kw = body.get("op"), body.get("kw") or {}
        if not isinstance(op, str) or op not in self.served():
            raise _Reply(400, {"error": "op must be one of: " + ", ".join(self.served())})
        if not isinstance(kw, dict) or not all(isinstance(k, str) for k in kw):
            raise _Reply(400, {"error": "kw must be an object with string keys"})
        if "op" in kw or "path" in kw:
            raise _Reply(400, {"error": "kw must not contain op or path"})
        with self.lock:
            if self.busy_times:
                self.busy_times -= 1
                raise _Reply(409, {"error": "the phone is busy with another operation", "retry_after_seconds": 0.2},
                             {"Retry-After": "1"})
            if self.outage_times:
                self.outage_times -= 1
                raise _Reply(503, {"error": "InputServiceDown"})
            self.ops.append((s["id"], op, kw))
        if op in self.unsupported(s):
            raise _Reply(400, {"error": f"this phone cannot {op!r}", "unsupported": True})
        # The API checks an iPhone's arguments before the phone's host is asked.
        if op == "device.wake" and kw:
            raise _Reply(400, {"error": "device.wake did not accept those arguments"})
        if op == "url.open" and not self.good_url(kw):
            raise _Reply(400, {"error": "url.open did not accept those arguments"})
        if op == "device.rotate" and (set(kw) != {"to"} or kw["to"] not in ORIENTATIONS):
            raise _Reply(400, {"error": "device.rotate did not accept those arguments"})
        if s["id"] in self.locked and op in GATED:
            if self.locked_code:
                raise _Reply(409, {"error": HOST_LOCKED, "code": "locked"})
            raise _Reply(502, {"error": NOT_DONE})
        return 200, {"result": self.answer(s, op, kw)}, None

    @staticmethod
    def good_url(kw):
        """phone-host's `checked_url`: https, one line of printable ASCII, at most URL_MAX."""
        url = kw.get("url")
        return (set(kw) == {"url"} and isinstance(url, str) and url.startswith("https://")
                and len(url) <= URL_MAX and all(33 <= ord(c) <= 126 for c in url))

    def landscape(self, s):
        """Is the screen on its side? A landscape app is (`turned`), and so is a
        phone that was turned, when the app in front turns with it."""
        shown = s.get("was", "portrait") if s.get("lag", 0) > 0 else s.get("orientation", "portrait")
        return s["id"] in self.turned or (shown != "portrait" and self.shows_turned(s))

    def shows_turned(self, s):
        """Does what is on screen turn with the phone? An app that supports it does.
        The Home Screen of a small iPhone does not, and that is where a turn that
        had to change Portrait Orientation Lock leaves the phone."""
        return self.app_turns and not (s.get("home") and not self.home_turns)

    def bounds(self, s):
        """The screen's size as the API reports it. phone-host keeps the size the
        session started with (`stale_bounds`); the screenshot itself always turns."""
        b = dict(BOUNDS)
        if self.landscape(s) and not self.stale_bounds:
            b["w"], b["h"] = BOUNDS["h"], BOUNDS["w"]
        return b

    def answer(self, s, op, kw):
        if op == "screen.capture":
            if self.fail_capture:
                raise _Reply(502, {"error": NOT_DONE})
            shot = {"png_b64": self._png_wide if self.landscape(s) else self._png, "bounds": self.bounds(s)}
            s["lag"] = max(0, s.get("lag", 0) - 1)          # a turn still being drawn is one screenshot nearer
            return shot
        if op in ("screen.bounds", "screen.require"):
            if self.fail_bounds:
                raise _Reply(502, {"error": NOT_DONE})
            return self.bounds(s)
        if op == "device.rotate":
            # phone-host's answer: how the phone is held now, how what is on screen is
            # drawn (an app that supports one way up stays upright), how many quarter
            # turns it took, and what it did to Portrait Orientation Lock.
            #
            # A phone with the lock on does not turn, so the host turns the lock
            # off first ("off"), through Settings, which ends on the Home Screen,
            # and notes that it did. The lock then stays off. The next turn to
            # portrait puts it back ("on"), only when that note is there. `lock`
            # is None when the call left the lock as it was.
            was = s.get("orientation", "portrait")
            lock = None
            if s["id"] in self.upright_lock and kw["to"] != was:
                self.upright_lock.discard(s["id"])
                lock, s["unlocked_by_a_turn"] = "off", True
            if kw["to"] == "portrait" and s.get("unlocked_by_a_turn"):
                self.upright_lock.add(s["id"])
                lock, s["unlocked_by_a_turn"] = "on", False
            if lock:
                s["home"] = True                    # where changing the lock leaves the phone
            s["was"], s["orientation"], s["lag"] = was, kw["to"], self.turn_lag
            if self.rotate_answers is not UNSET:
                return self.rotate_answers
            sides = {"landscape_left", "landscape_right"}
            return {"device": kw["to"], "orientation": kw["to"] if self.shows_turned(s) else "portrait",
                    "turned": 0 if was == kw["to"] else 2 if {was, kw["to"]} == sides else 1, "lock": lock}
        if op in ("screen.text", "screen.text_pixels"):
            return [dict(b) for b in TEXT]
        if op == "tree":
            return [{"text": b["text"], "x": b["x"], "y": b["y"], "w": b["w"], "h": b["h"]} for b in TEXT]
        if op == "apps.launch":
            if not kw.get("name"):
                raise _Reply(400, {"error": "apps.launch did not accept those arguments"})
            s["home"] = False                       # an app is in front again
            return "com.example." + str(kw["name"]).lower()
        if op == "apps.current":
            if s["platform"] == "ios":      # the iPhone host's own wording for an op it has but cannot do
                raise _Reply(400, {"error": "operation is unavailable on this phone"})
            return "com.example.mock"
        if op == "apps.list":
            return ["com.example.mock", "com.android.chrome"]
        if op == "device.wake":
            # phone-host's answer: the state it left the phone in, the state it
            # found, and whether it pressed anything. Home opens a phone that
            # has no passcode. One that has is left on its passcode page.
            was = "locked" if s["id"] in self.locked else "ready"
            if not self.passcode:
                self.locked.discard(s["id"])
            if self.wake_answers is not UNSET:
                return self.wake_answers
            woke = was != "ready"
            return {"state": "locked" if s["id"] in self.locked else "ready", "was": was, "woke": woke,
                    "through": "home" if woke else None}
        if op == "url.open":
            return SAFARI
        return None


    # --- reservations -----------------------------------------------------------

    @staticmethod
    def shown(row):
        return {k: v for k, v in row.items() if k != "uid"}

    def hold(self, *rows):
        """Put reservations on an account, oldest first."""
        for row in rows:
            self.reservations[row["reservation_id"]] = row
        return rows[0] if len(rows) == 1 else rows

    def reservation_route(self, method, path, parts, user, h):
        body = self._body(h) if method == "POST" else None
        with self.lock:
            self.reservation_calls.append((method, path, {k.lower(): v for k, v in h.headers.items()}, body))
            fail, self.reservation_fail = self.reservation_fail, None
        if fail:
            raise _Reply(*fail)
        if not self.reservations_live:
            raise _Reply(404, {"error": f"no route {method} {path}"})
        mine = [r for r in self.reservations.values() if r["uid"] == user["uid"]]
        if len(parts) == 1 and method == "POST":
            return self.reserve(user, body, h.headers.get("Idempotency-Key"))
        if len(parts) == 1 and method == "GET":
            return 200, {"reservations": [self.shown(r) for r in reversed(mine)]}, None
        row = next((r for r in mine if r["reservation_id"] == parts[1]), None) if len(parts) > 1 else None
        if row is None:
            raise _Reply(404, {"error": "No such reservation"})
        if len(parts) == 2 and method == "GET":
            return 200, self.shown(row), None
        if len(parts) == 3 and parts[2] == "cancel" and method == "POST":
            return self.cancel_reservation(row)
        raise _Reply(404, {"error": "not found"})

    def reserve(self, user, body, key):
        if set(body) - {"first_name", "last_name", "email", "use_case", "phone_type", "plan", "quantity"}:
            raise _Reply(400, {"error": "Unknown field"})
        if body.get("phone_type") == "android":
            raise _Reply(400, {"error": "Cloud Android cannot be reserved. Choose a phone: iphone, iphone_esim",
                               "code": "phone_not_reservable"})
        if (body.get("phone_type"), body.get("plan")) not in PRICES:
            raise _Reply(400, {"error": "Choose a phone: iphone, iphone_esim"})
        if type(body.get("quantity")) is not int or not 1 <= body["quantity"] <= 50:
            raise _Reply(400, {"error": "Choose between 1 and 50 phones"})
        known = self.reservation_keys.get((user["uid"], key)) if key else None
        if known:
            sent, made = known
            if sent != body:
                raise _Reply(409, {"error": "Idempotency-Key was already used with a different request",
                                   "code": "idempotency_conflict"})
            status, row = 200, self.reservations[made]
        else:
            row = reservation(len(self.reservations) + 1, body["phone_type"], body["plan"], body["quantity"],
                              uid=user["uid"])
            if self.checkout:
                row["checkout_url"] = self.checkout
            self.reservations[row["reservation_id"]] = row
            # A signed-in account need not say who it is: a name in the body is
            # used, else the one on file, else none at all.
            first, _, last = (self.account_name or "").partition(" ")
            self.reserved_names[row["reservation_id"]] = [body.get("first_name") or first or None,
                                                          body.get("last_name") or last or None]
            if key:
                self.reservation_keys[(user["uid"], key)] = (body, row["reservation_id"])
            status = 201
        if self.reservation_drop:
            self.reservation_drop -= 1
            raise _Dropped()
        return status, {**self.shown(row), "status_url": "https://phone-harness.com/reservation?id="
                                                          + row["reservation_id"]}, None

    def cancel_reservation(self, row):
        status, deposit = row["status"], row["deposit"]
        if status in ("granted", "ended"):
            raise _Reply(409, {"error": GRANTED_REFUSAL, "code": "already_granted"})
        refunded = 0
        if status in ("queued", "cancelling"):
            refunded = deposit["refundable_cents"]
            deposit.update(refundable_cents=0, refunded_cents=deposit["refunded_cents"] + refunded)
            handed = row["granted"]
            row.update(status="granted" if handed else "cancelled", position=None, queued=0, can_cancel=False,
                       detail=(f"{handed} phone handed over. You left the queue for the other "
                               f"{row['quantity'] - handed}, and that part of the deposit was refunded."
                               if handed else DETAIL["cancelled"]))
        elif status == "pending_payment":
            row.update(status="cancelled", can_cancel=False, checkout_url=None, expires_at=None, detail=NEVER_PAID)
        return 200, {**self.shown(row), "refunded_cents": refunded}, None


    def session_on(self, user, device):
        """This account's ready session on the iPhone, if any. A session started
        with no `device_id` is on the account's own iPhone."""
        return next((s for s in self.sessions.values()
                     if s["uid"] == user["uid"] and s["platform"] == "ios" and s["state"] == "ready"
                     and (s["created"].get("device_id") or IPHONE) == device), None)

    # --- Stealth mode -----------------------------------------------------------

    def stealth_route(self, method, device, user, h):
        if device != IPHONE:
            raise _Reply(404, {"error": "No such assigned iPhone"})
        session = self.session_on(user, device)
        active = session.get("session_mode", self.session_mode) if session else None
        result = {"device_id": device, "stealth_allowed": self.stealth_allowed,
                  "session_id": session["id"] if session else None}
        if method == "PUT":
            body = self._body(h)
            self.stealth_bodies.append(body)
            if not self.stealth_allowed:
                raise _Reply(403, {"error": "Forbidden"})
            mode = body.get("mode")
            if mode not in ("normal", "stealth"):
                raise _Reply(400, {"error": "invalid mode"})
            changed = mode != self.session_mode
            applied = "unchanged"
            if changed:
                self.session_mode = mode
                applied = "next_session"
                if session:
                    if self.switch_live:
                        active = mode
                        applied = "live"
                    session["session_mode"] = active
            result.update(applied=applied, changed=changed, message="Mode request processed.")
        result.update(mode=self.session_mode, next_mode=self.session_mode, active_mode=active,
                      pending=active is not None and active != self.session_mode)
        return 200, result, None

    # --- iMessage ---------------------------------------------------------------

    def imessage_route(self, method, path, parts, user, h):
        body = self._body(h) if method in ("POST", "PUT") else None
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(h.path).query, keep_blank_values=True))
        with self.lock:
            self.imessage_calls.append((method, path, {k.lower(): v for k, v in h.headers.items()}, body, query))
            scripted = self.imessage_answers.pop(0) if self.imessage_answers else None
        if scripted:
            raise _Reply(*scripted)
        if not self.imessage_live:
            raise _Reply(404, {"error": f"no route {method} {path}"})
        launched = self.imessage_launch
        if not launched and (parts[4:] in (["request"], ["webhook", "test"])):
            raise _Reply(404, {"error": "not found"})
        # The account's routes refuse a sign-in that may only drive phones before anything else is looked at.
        if user.get("limited") and ((parts[4:] == [] and method == "PUT")
                                    or (parts[4:] == ["webhook", "test"] and method == "POST")):
            raise _Reply(*refusal("scope_limited"))
        device = parts[2]
        if device not in self.imessage_state:
            raise _Reply(404, {"error": "No such assigned iPhone"})
        if parts[4:] == [] and method == "GET":
            return 200, self.imessage_status(device, whole=not user.get("limited")), None
        if parts[4:] == [] and method == "PUT":
            return self.imessage_settings(device, body)
        if parts[4:] == ["request"] and method == "POST":
            return self.imessage_request(device, body)
        if parts[4:] == ["webhook", "test"] and method == "POST":
            return self.imessage_webhook_test(device)
        if parts[4:] == ["messages"] and method == "POST":
            return self.imessage_send(user, device, body, h.headers.get("Idempotency-Key"))
        if parts[4:] == ["messages"] and method == "GET":
            return self.imessage_list(device, query)
        if parts[4:] == ["setup"] and method == "POST":
            return self.imessage_setup(user, device)
        raise _Reply(404, {"error": "not found"})

    def busy(self):
        """A phone in the middle of another operation refuses the next one, and says when to come back."""
        with self.lock:
            if self.busy_times:
                self.busy_times -= 1
                raise _Reply(409, {"error": "the phone is busy with another operation", "retry_after_seconds": 1})

    def imessage_status(self, device, *, whole=True):
        """The status object, as `GET` answers it and a setup, a request and a change of settings answer with it.
        `whole` is False for a sign-in that may only drive phones: the webhook's path may hold a secret, so it
        is shown only its host."""
        state, paired = self.imessage_state[device], self.imessage_paired.get(device)
        hook = self.webhooks.get(device) or {}
        url = hook.get("url")
        if url and not whole:
            url = f"https://{urllib.parse.urlsplit(url).hostname}/…"
        asked = self.imessage_requests.get(device) if state == "not_enabled" else None
        detail = IMESSAGE_REFUSALS[IMESSAGE_STATES[state]][1] if state != "ready" else None
        status = {"device_id": device, "enabled": state != "not_enabled", "state": state,
                  "detail": "iMessage was requested for this phone." if asked else detail,
                  "paused": {"at": self._clock, "reason": "failures"} if state == "paused" else None,
                  "setup": {"paired": paired is not None, "paired_at": paired, "last_heartbeat_at": None,
                            "last_inbound_at": None, "last_sent_at": None},
                  "webhook": {"url": url, "secret_set": bool(hook.get("secret"))}, "limits": dict(IMESSAGE_LIMITS),
                  "usage": {"sends_today": 0, "new_contacts_today": 0, "new_contacts_this_hour": 0},
                  "retention_days": 30}
        if self.imessage_launch:
            status["request"] = dict(asked) if asked else None
            status["sender"] = dict(self.imessage_sender.get(device) or APPLE_ID)
        return status

    def imessage_settings(self, device, body):
        """`PUT`: the webhook, its signing secret, and the rest of the phone's settings. Unless iMessage is
        switched on for the phone, only removing a webhook is taken. A signing secret is made with the first
        address and with each rotation, and is in this one answer and no other."""
        if not body or set(body) - {"webhook_url", "rotate_webhook_secret", "retention_days", "paused"}:
            raise _Reply(*refusal("bad_request"))
        if self.imessage_launch and self.imessage_state[device] == "not_enabled" and body != {"webhook_url": None}:
            raise _Reply(*refusal("imessage_not_enabled"))
        hook = dict(self.webhooks.get(device) or {})
        made = None
        if "webhook_url" in body:
            url = body["webhook_url"]
            if url is None:
                hook = {}
            else:
                split = urllib.parse.urlsplit(url) if isinstance(url, str) else None
                if (split is None or split.scheme != "https" or not split.hostname or len(url) > 2000
                        or split.username or split.fragment or any(not 33 <= ord(c) <= 126 for c in url)
                        or PRIVATE_HOSTS.fullmatch(split.hostname)):
                    raise _Reply(*refusal("bad_webhook_url"))
                hook["url"] = url
                if not hook.get("secret"):
                    made = hook["secret"] = self._new_secret()
        if body.get("rotate_webhook_secret") is True:
            if not hook.get("url"):
                raise _Reply(400, {"error": "set webhook_url before rotating its secret", "code": "bad_request"})
            made = hook["secret"] = self._new_secret()
        self.webhooks[device] = hook
        status = self.imessage_status(device)
        if made:
            status["webhook"]["secret"] = made
        return 200, status, None

    def _new_secret(self):
        self._secrets += 1
        return f"whsec_test_{self._secrets:04d}abcdefghijklmnopqrstuv"

    def imessage_request(self, device, body):
        """Ask Phone Harness to switch iMessage on: 202 for a new request, 200 for one already waiting."""
        if set(body) - {"note"}:
            raise _Reply(*refusal("bad_request"))
        note = body.get("note")
        if note is not None and (not isinstance(note, str) or len(note) > 500):
            raise _Reply(*refusal("bad_request"))
        state = self.imessage_state[device]
        if state == "unavailable":
            raise _Reply(*refusal("imessage_unavailable"))
        if state != "not_enabled":
            raise _Reply(*refusal("imessage_already_enabled"))
        if device in self.imessage_requests:
            return 200, self.imessage_status(device), None
        self.imessage_requests[device] = {"requested_at": self._clock, "note": note or None}
        return 202, self.imessage_status(device), None

    def imessage_webhook_test(self, device):
        """One signed test event to the phone's webhook, one attempt: what it came to, and the event."""
        if self.imessage_state[device] == "not_enabled":
            raise _Reply(*refusal("imessage_not_enabled"))
        if not (self.webhooks.get(device) or {}).get("url"):
            raise _Reply(*refusal("no_webhook"))
        event = {"id": "evt_test0001", "type": "webhook.test", "created_at": self._clock, "device_id": device,
                 "test": True, "message": {"id": "msg_test", "direction": "inbound", "from": "+15555550100",
                                           "text": "Phone Harness test event. Your code is 123456.",
                                           "characters": 47, "own": False, "received_at": self._clock}}
        return 200, {**self.webhook_test, "event": event}, None

    def imessage_setup(self, user, device):
        """The phone runs its setup shortcut, which pairs it with the service.
        Run again, the phone gets a new token and nothing else changes."""
        if self.imessage_state[device] in ("not_enabled", "unavailable"):
            raise _Reply(*refusal(IMESSAGE_STATES[self.imessage_state[device]]))
        if not self.session_on(user, device):
            raise _Reply(*refusal("no_session", device_id=device))
        self.busy()
        if self.imessage_stops:
            raise _Reply(*refusal("imessage_needs_setup", error=self.imessage_stops))
        self.imessage_paired[device] = self._clock
        if self.imessage_state[device] == "needs_setup":
            self.imessage_state[device] = "ready"
        if self.imessage_drop:
            self.imessage_drop -= 1
            raise _Dropped()
        return 200, self.imessage_status(device), None

    def imessage_send(self, user, device, body, key):
        known = self.imessage_keys.get((user["uid"], device, key)) if key else None
        if known:
            # A repeat is looked up before anything else is checked: it is answered with no session running
            # and whatever has become of the phone since, and it does not wait for a send that is not over.
            sent, made = known
            if sent != body:
                raise _Reply(*refusal("idempotency_conflict"))
            message = next(m for m in self.messages if m["id"] == made)
            if self.imessage_drop:
                self.imessage_drop -= 1
                raise _Dropped()
            return 200, self.as_it_stands(message, self.imessage_in_flight), None
        if set(body) - {"to", "text", "wait", "wait_seconds"}:
            raise _Reply(*refusal("bad_request"))
        to, text = recipient(body.get("to")), body.get("text")
        if to is None:
            raise _Reply(*refusal("bad_recipient"))
        if not isinstance(text, str) or not 1 <= len(text) <= 4000:
            raise _Reply(*refusal("bad_text"))
        # `wait` is "sent" (the default) or "delivered"; the older `wait_seconds` is 0 to answer at once, or a wait
        # for delivery of up to that many seconds. Not both.
        wait, seconds = body.get("wait", "sent"), body.get("wait_seconds")
        if ("wait" in body and "wait_seconds" in body) or wait not in ("sent", "delivered") or (
                "wait_seconds" in body and (isinstance(seconds, bool) or not isinstance(seconds, (int, float))
                                            or not 0 <= seconds <= 30)):
            raise _Reply(*refusal("bad_wait"))
        state = self.imessage_state[device]
        if state != "ready":
            raise _Reply(*refusal(IMESSAGE_STATES[state]))
        if not self.session_on(user, device):
            raise _Reply(*refusal("no_session", device_id=device))
        self.busy()
        message = self.sent(to, text, device=device)
        if key:
            self.imessage_keys[(user["uid"], device, key)] = (body, message["id"])
        failures = self.imessage_failures.get(device, 0) + 1 if message["status"] == "failed" else 0
        self.imessage_failures[device] = failures
        if failures >= PAUSE_AFTER:
            self.imessage_state[device] = "paused"
        if self.imessage_drop:
            self.imessage_drop -= 1
            raise _Dropped()
        if seconds == 0:
            # Nobody waited: the answer is from before the phone picked the message up.
            return 200, self.as_it_stands(message, "queued"), None
        if wait == "delivered" or seconds:
            return 200, message, None
        return 200, self.at_hand_off(message), None

    @staticmethod
    def at_hand_off(message):
        """A message as it stands when the phone has handed it to Messages: `sent`, when how it went (a delivery,
        or Messages showing Not Delivered) is only known after that. The history has it as it went."""
        if message["status"] == "delivered" or (message["status"] == "failed"
                                                and message["reason"] in ("not_imessage", "not_delivered")):
            return {**message, "status": "sent", "reason": None, "delivered_at": None,
                    "sent_at": message["sent_at"] or round(message["created_at"] + 1.18, 2)}
        return message

    @staticmethod
    def as_it_stands(message, status):
        """A message a send is not over with: `queued` or `sending`, and nothing yet about how it went."""
        if status is None:
            return message
        return {**message, "status": status, "reason": None, "sent_at": None, "delivered_at": None}

    def imessage_list(self, device, query):
        state = self.imessage_state[device]
        if state == "unavailable":
            raise _Reply(*refusal(IMESSAGE_STATES[state]))
        taken = {"limit", "cursor", "direction", "since"} | ({"wait"} if self.imessage_holds else set())
        if set(query) - taken:
            raise _Reply(400, {"error": HELD_QUERY if self.imessage_holds else OLD_QUERY, "code": "bad_request"})
        direction = query.get("direction")
        try:
            limit = int(query.get("limit", 50))
            since = float(query["since"]) if "since" in query else None
            start = int(query.get("cursor", "0"))
            wait = float(query["wait"]) if "wait" in query else None
        except ValueError:
            raise _Reply(*refusal("bad_request")) from None
        if not 1 <= limit <= 100 or start < 0 or direction not in (None, "inbound", "outbound"):
            raise _Reply(*refusal("bad_request"))
        if wait is not None:
            if "cursor" in query or not 0 <= wait <= MAX_HOLD:
                raise _Reply(400, {"error": "wait is 0 to 30 seconds, and a read that waits takes no cursor",
                                   "code": "bad_request"})
            return self.imessage_held(device, state, direction, limit, since, wait)
        # With the switch off the history is an empty list, and not an error.
        rows = [m for m in self.messages if m["device_id"] == device and state != "not_enabled"
                and direction in (None, m["direction"]) and (since is None or m["created_at"] > since)]
        rows.sort(key=lambda m: m["created_at"], reverse=True)
        more = start + limit < len(rows)
        return 200, {"messages": rows[start:start + limit], "next_cursor": str(start + limit) if more else None}, None

    def imessage_held(self, device, state, direction, limit, since, wait):
        """A read that waits: answered at once when a message newer than `since` is there, and otherwise held until
        one arrives or `wait` seconds are up. The page is the oldest `limit` of them, newest first, and `next_since`
        is the newest created_at in it, or the `since` used when it is empty. Without `since`, the read starts after
        the newest message there now (none, in an empty history)."""
        def matching():
            # With the switch off the history is an empty list, and not an error.
            return [m for m in self.messages if m["device_id"] == device and state != "not_enabled"
                    and direction in (None, m["direction"])]

        if since is None:
            since = max((m["created_at"] for m in matching()), default=None)

        def newer():
            return [m for m in matching() if since is None or m["created_at"] > since]

        if not newer() and wait and self.pass_time:
            self.pass_time(wait, lambda: bool(newer()))
        rows = sorted(newer(), key=lambda m: m["created_at"])[:limit][::-1]
        return 200, {"messages": rows, "next_cursor": None,
                     "next_since": rows[0]["created_at"] if rows else since}, None

    def _message(self, device, **fields):
        at, self._clock = self._clock, round(self._clock + 10, 2)
        message = {"id": f"msg_{len(self.messages) + 1:024x}", "device_id": device, **fields, "created_at": at}
        self.messages.append(message)
        return message

    def sent(self, to, text, *, device=IPHONE):
        """A message the phone was asked to send, in its history with what `.imessage_outcome` says became of it."""
        status, reason = self.imessage_outcome
        message = self._message(device, direction="outbound", to=to, text=text, characters=len(text),
                                status=status, reason=reason)
        at = message["created_at"]
        message["sent_at"] = round(at + 1.18, 2) if status in ("delivered", "sent") else None
        message["delivered_at"] = round(at + 2.88, 2) if status == "delivered" else None
        return message

    def received(self, text, sender="+14155550123", *, own=False, characters=None, device=IPHONE):
        """A message that reached the phone, as the API has it; None when the
        phone never reports it (see `arrives`). `own`: the phone's own message
        coming back. `characters`: how long the message was, when `text` is
        only the start the API kept of it."""
        if not arrives(text):
            return None
        message = self._message(device, direction="inbound", **{"from": sender}, text=text,
                                characters=characters or len(text), status="received", own=own)
        if characters:
            message["truncated"] = True
        message["received_at"] = message["created_at"]
        return message

    @staticmethod
    def erase(message):
        """What a message is once its retention time has passed: the times and the status, and nothing else."""
        message["text"] = None
        message["to" if message["direction"] == "outbound" else "from"] = None
        message["erased"] = True


class _Reply(Exception):
    def __init__(self, status, body, headers=None):
        self.status, self.body, self.headers = status, body, headers


class _Dropped(Exception):
    """Handled, and then the connection closes with no answer."""
