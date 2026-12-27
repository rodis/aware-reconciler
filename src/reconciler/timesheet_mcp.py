"""Record cleaning hours over MCP — the first real write tool the agent holds.

ADR 0012's second amendment: the reconciler tells the agent, the agent talks to the owner, and
the conversation's outcome comes back through an MCP write tool. Until this module that last
step existed only as a fixture. Here it is one cell of one spreadsheet.

**A second server, not a tool added to `mcp_server.py`.** The reader is read-only by
construction and a test keeps it so; this is a separate process with a separate credential.
Neither module imports the other.

**It runs in the cluster, not beside the agent** (owner, 2026-12-27): the agent only talks.
`--http HOST:PORT` serves MCP's Streamable HTTP transport in its stateless form — one JSON-RPC
message per `POST /mcp`, answered as `application/json`; no SSE, no session id, no SDK. The
agent host holds a URL and one token, and nothing of Google's.

**The endpoint is on the internet, so it is never open.** Every `/mcp` request must carry
`Authorization: Bearer <TIMESHEET_MCP_TOKEN>`, compared in constant time BEFORE the body is
read, and the server refuses to START without a token of at least 32 characters — an endpoint
that comes up open because a secret was missing is the failure ruled out here. What the token
is worth if stolen is exactly the four rules below: a number from 0 to 24 into an empty hours
cell of an expected work day, and reading that window. The token and the `Authorization`
header are never logged.

**It fails closed, and every refusal is an error the agent can relay — never a silent no-op:**

1. the date is not one the calendar expects (the same `timesheet.observe` the controller uses);
2. the sheet has no row for that date — a row is NEVER appended;
3. the cell already holds something, `0` included — the tool never overwrites, a correction is
   made by hand in the sheet;
4. otherwise it writes that ONE cell, as a number, and says what it wrote.

**A date is required, so a guess cannot be recorded.** Working out which day an answer is about,
and turning "3h30" or "she didn't come" into a number, is the agent's; the schema pins a
`YYYY-MM-DD` string and a number in `0..24`, and this module checks both again itself rather
than trusting whatever enforced the schema upstream.

**Its configuration is `deploy/operator/cleaningtimesheet-home.yml`** — the same object the
operator runs, mounted into the pod from a generated ConfigMap (`CLEANING_TIMESHEET_OBJECT`) —
so there is one authored copy of the work days, the zone and the header names. It is read from
a file and not from the Kubernetes API, which would put a ServiceAccount with RBAC on the one
pod in the namespace the internet can reach. `spec.dryRun` is deliberately NOT read here: it governs the controller; whether
this tool exists at all is the agent host's own flag.

The protocol is `initialize`, `tools/list`, `tools/call`. One function, `handle`, answers a
message; the stdio loop (tests and local use) and the HTTP listener both call it, so the two
transports cannot drift.
"""

from __future__ import annotations

import argparse
import datetime
import hmac
import http.server
import json
import logging
import math
import os
import pathlib
import re
import sys
import threading

import yaml

from reconciler import timesheet
from reconciler.adapters.sheets import ENV_KEY, ENV_SPREADSHEET, GoogleSheets

logger = logging.getLogger("reconciler.timesheet_mcp")

SERVER_NAME = "reconciler-timesheet"
SERVER_VERSION = "1.0.0"
PROTOCOL_VERSION = "2025-06-18"

ENV_TOKEN = "TIMESHEET_MCP_TOKEN"
MIN_TOKEN_LENGTH = 32
MCP_PATH = "/mcp"
HEALTH_PATH = "/healthz"
# A tool call is a date and a number. Anything near this size is not one.
MAX_BODY_BYTES = 64 * 1024
SOCKET_TIMEOUT_SECONDS = 30

ENV_OBJECT = "CLEANING_TIMESHEET_OBJECT"
DEFAULT_OBJECT = (pathlib.Path(__file__).resolve().parents[2]
                  / "deploy" / "operator" / "cleaningtimesheet-home.yml")
KIND = "CleaningTimesheet"

DATE_PATTERN = r"^\d{4}-\d{2}-\d{2}$"
MIN_HOURS, MAX_HOURS = 0, 24

GET_TOOL = {
    "name": "get_cleaning_timesheet",
    "description": (
        "Read the cleaning timesheet as it is in the spreadsheet right now: the window of days "
        "being tracked, which work days are expected, which still have no hours (outstanding), "
        "and the hours already recorded. Call this whenever cleaning hours come up — before "
        "asking the owner, and again before recording — because you do not remember what was "
        "asked earlier and the owner may have typed hours into the sheet by hand. Never answer "
        "from memory."
    ),
    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
}

RECORD_TOOL = {
    "name": "record_cleaning_hours",
    "description": (
        "Record the hours the cleaner worked on ONE day, into that day's cell in the "
        "spreadsheet. `date` is the day worked, YYYY-MM-DD, and must be one of the outstanding "
        "dates from get_cleaning_timesheet. `hours` is a number: 3.5 for three and a half hours, "
        "0 if she did not come (0 is a real answer). Only record what the owner actually said. "
        "If the answer does not say which day and more than one day is outstanding, ASK which "
        "day — never guess a date and never invent a number. The tool refuses a date that is "
        "not expected, a date with no row in the sheet, and a day that already has a value (it "
        "never overwrites: tell the owner to correct the sheet by hand). A refusal comes back as "
        "an error; tell the owner what it said."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "date": {"type": "string", "pattern": DATE_PATTERN,
                     "description": "The day worked, YYYY-MM-DD."},
            "hours": {"type": "number", "minimum": MIN_HOURS, "maximum": MAX_HOURS,
                      "description": "Hours worked that day, 0 to 24. 0 means she did not come."},
        },
        "required": ["date", "hours"],
        "additionalProperties": False,
    },
}

TOOLS = [GET_TOOL, RECORD_TOOL]


class Refusal(Exception):
    """The tool will not do this, and the message says why in words the agent can relay."""


def _dates(days) -> list[str]:
    return [d.isoformat() for d in days]


class Timesheet:
    """The two tools, over a `timesheet.Sheet` port and a parsed spec.

    Takes the port and the clock rather than building them, so every refusal is tested without
    a network — and so the only place a credential is read stays `main`.
    """

    def __init__(self, spec: timesheet.Spec, sheet, clock=None):
        self._spec = spec
        self._sheet = sheet
        self._clock = clock or (lambda: datetime.datetime.now(datetime.UTC))

    def get(self) -> dict:
        state = timesheet.observe(timesheet.Reader(self._sheet), self._spec, self._clock())
        return {
            "timesheet": self._spec.name,
            "timezone": self._spec.timezone,
            "window": {"from": state.window_start.isoformat(), "to": state.today.isoformat()},
            "expected": _dates(state.expected),
            "outstanding": _dates(state.outstanding),
            "recorded": {d.isoformat(): v for d, v in sorted(state.values.items())},
            "missing_rows": _dates(state.missing_rows),
            "note": ("outstanding = expected days with an empty hours cell. missing_rows = "
                     "expected days the sheet has no row for; those cannot be recorded here."),
        }

    def record(self, date, hours) -> dict:
        if not isinstance(date, str) or not re.match(DATE_PATTERN, date):
            raise Refusal("date is required and must be YYYY-MM-DD")
        try:
            day = datetime.date.fromisoformat(date)
        except ValueError:
            raise Refusal(f"{date} is not a real date") from None
        # `bool` is an `int` in Python; `true` must not be recorded as 1 hour.
        if isinstance(hours, bool) or not isinstance(hours, (int, float)) \
                or not math.isfinite(hours):
            raise Refusal("hours must be a number, e.g. 3.5 — not text")
        if not MIN_HOURS <= hours <= MAX_HOURS:
            raise Refusal(f"hours must be between {MIN_HOURS} and {MAX_HOURS}, got {hours}")

        now = self._clock()
        expected = timesheet.expected(now, self._spec)
        if day not in expected:
            raise Refusal(f"{date} is not an expected work day in the current window "
                          f"(expected: {', '.join(_dates(expected)) or 'none'}); nothing written")
        # Read fresh, immediately before the write: the cell is checked against the sheet as
        # it is now, not against an earlier get.
        found = timesheet.read_days(timesheet.Reader(self._sheet), self._spec, [day])[day]
        if found is None:
            raise Refusal(f"the sheet has no row for {date}; a row is never added here — "
                          "the owner must add it in the sheet. Nothing written")
        if found.answered:
            raise Refusal(f"{date} already has a value ({found.value!r}); this tool never "
                          "overwrites — a correction is made by hand in the sheet. Nothing written")

        value = int(hours) if float(hours).is_integer() else float(hours)
        self._sheet.write_cell(found.tab, found.row, found.col, value)
        logger.info("recorded %s h for %s", value, date)
        return {"recorded": {"date": date, "hours": value}}

    def call(self, name: str, args: dict) -> dict:
        if name == GET_TOOL["name"]:
            return self.get()
        if name == RECORD_TOOL["name"]:
            extra = sorted(set(args) - {"date", "hours"})
            if extra:
                raise Refusal(f"unknown argument(s): {', '.join(extra)}")
            if "hours" not in args:
                raise Refusal("hours is required")
            return self.record(args.get("date"), args["hours"])
        raise KeyError(name)


def _result(msg_id, result) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _error(msg_id, text: str) -> dict:
    return _result(msg_id, {"content": [{"type": "text", "text": text}], "isError": True})


def handle(tools: Timesheet, msg) -> dict | None:
    """Answer ONE JSON-RPC message: the response to send, or None when none is owed.

    The whole protocol, with no transport in it — stdio and HTTP both call this. A message
    with no `id` is a notification: it gets no response and is never dispatched to a tool, so
    nothing can be written without an answer saying what was written.
    """
    if not isinstance(msg, dict) or msg.get("id") is None or "method" not in msg:
        return None
    method, msg_id = msg["method"], msg["id"]
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

    if method == "initialize":
        return _result(msg_id, {
            "protocolVersion": params.get("protocolVersion", PROTOCOL_VERSION),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION}})
    if method == "tools/list":
        return _result(msg_id, {"tools": TOOLS})
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        if not isinstance(args, dict):
            return _error(msg_id, "refused: arguments must be an object")
        try:
            result = tools.call(name, args)
        except KeyError:
            return _error(msg_id, "no such tool: %s" % name)
        except Refusal as refusal:
            return _error(msg_id, "refused: %s" % refusal)
        except Exception as exc:                                          # noqa: BLE001
            # A failed call is an answer the agent relays ("I could not reach the sheet"), not
            # a dead session. It also never reads as success: a write that raised is reported
            # as not done.
            logger.warning("tool %s failed: %s", name, exc)
            return _error(msg_id, "failed, nothing recorded: %s" % exc)
        return _result(msg_id, {"content": [{"type": "text",
                                             "text": json.dumps(result, indent=2, default=str)}]})
    return _result(msg_id, {})


def serve(tools: Timesheet, stdin=None) -> None:
    """The stdio loop: one JSON-RPC message per line. For tests and local use."""
    for line in (stdin if stdin is not None else sys.stdin):
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        response = handle(tools, msg)
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()


# --- http ---------------------------------------------------------------------------------------

def check_token(token: str | None) -> str:
    """The configured token, or a `ValueError` — which is what stops the server starting."""
    if not token:
        raise ValueError(f"{ENV_TOKEN} is not set; refusing to serve without it")
    if len(token) < MIN_TOKEN_LENGTH:
        raise ValueError(f"{ENV_TOKEN} is shorter than {MIN_TOKEN_LENGTH} characters; "
                         "refusing to serve")
    return token


def authorized(header: str | None, token: str) -> bool:
    """`Authorization: Bearer <token>`, compared in constant time."""
    scheme, _, presented = (header or "").partition(" ")
    return scheme.lower() == "bearer" and hmac.compare_digest(
        presented.strip().encode("utf-8", "replace"), token.encode())


def http_server(address: tuple[str, int], tools: Timesheet,
                token: str | None) -> http.server.ThreadingHTTPServer:
    """The listener, not yet serving. Raises `ValueError` on a missing or short token, so
    there is no way to construct one that is open."""
    token = check_token(token)
    # One call at a time. `record` reads the cell and then writes it; two answers for the same
    # day arriving together must not both find it empty.
    lock = threading.Lock()

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = SOCKET_TIMEOUT_SECONDS

        def version_string(self) -> str:
            # The default names the Python version to anyone who asks, unauthenticated.
            return "reconciler-timesheet-mcp"

        def _send(self, status: int, body: dict | None = None, **headers) -> None:
            raw = json.dumps(body).encode() if body is not None else b""
            self.send_response(status)
            if raw:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            for name, value in headers.items():
                self.send_header(name.replace("_", "-"), value)
            self.end_headers()
            self.wfile.write(raw)

        def _path(self) -> str:
            return self.path.split("?", 1)[0]

        def _guard(self) -> bool:
            """True when this `/mcp` request may proceed. Otherwise 401, and the connection is
            closed with whatever body it carried left unread."""
            if authorized(self.headers.get("Authorization"), token):
                return True
            self.close_connection = True
            self._send(401, {"error": "unauthorized"}, WWW_Authenticate="Bearer",
                       Connection="close")
            return False

        def do_GET(self) -> None:                                         # noqa: N802
            path = self._path()
            if path == HEALTH_PATH:
                # The process is up and its config parsed. Says nothing about Google, and
                # nothing about the timesheet: it is the one route that needs no token.
                self._send(200, {"status": "ok"})
            elif path == MCP_PATH:
                if self._guard():
                    # No SSE stream to open: this server only ever answers a POST.
                    self._send(405, {"error": "method not allowed"}, Allow="POST")
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self) -> None:                                        # noqa: N802
            if self._path() != MCP_PATH:
                self.close_connection = True
                self._send(404, {"error": "not found"}, Connection="close")
                return
            if not self._guard():                 # BEFORE the body is read
                return
            try:
                length = int(self.headers.get("Content-Length") or "")
            except ValueError:
                self.close_connection = True
                self._send(411, {"error": "Content-Length is required"}, Connection="close")
                return
            if not 0 < length <= MAX_BODY_BYTES:
                self.close_connection = True
                self._send(413, {"error": "body too large or empty"}, Connection="close")
                return
            try:
                msg = json.loads(self.rfile.read(length))
            except ValueError:
                self._send(400, {"jsonrpc": "2.0", "id": None,
                                 "error": {"code": -32700, "message": "parse error"}})
                return
            if not isinstance(msg, dict):
                self._send(400, {"jsonrpc": "2.0", "id": None,
                                 "error": {"code": -32600,
                                           "message": "one JSON-RPC message per request"}})
                return
            with lock:
                response = handle(tools, msg)
            if response is None:
                self._send(202)                   # a notification: accepted, nothing to say
            else:
                self._send(200, response)

        def _refuse_method(self) -> None:
            if self._path() == MCP_PATH and not self._guard():
                return
            self.close_connection = True
            self._send(405, {"error": "method not allowed"}, Allow="POST", Connection="close")

        do_PUT = do_DELETE = do_PATCH = _refuse_method                    # noqa: N815

        def log_message(self, format, *args) -> None:                     # noqa: A002
            """Deliberately NOT the default, and never a header: method, path without its
            query, status and where the call came from. The forwarded address is logged
            because whether the ingress passes the real one decides if an allow-list is
            possible."""
            status = args[1] if len(args) > 1 else "-"
            logger.info("%s %s %s from %s (forwarded-for %s)",
                        getattr(self, "command", "-"),
                        self._path() if getattr(self, "path", None) else "-", status,
                        self.client_address[0], self.headers.get("X-Forwarded-For", "-")
                        if getattr(self, "headers", None) else "-")

    server = http.server.ThreadingHTTPServer(address, Handler)
    server.daemon_threads = True
    return server


def _address(text: str) -> tuple[str, int]:
    host, sep, port = text.rpartition(":")
    if not sep or not host or not port.isdigit():
        raise argparse.ArgumentTypeError("expected HOST:PORT, e.g. 0.0.0.0:8080")
    return host, int(port)


def load_spec(path: pathlib.Path) -> timesheet.Spec:
    """The spec out of the operator's own object file."""
    doc = yaml.safe_load(path.read_text())
    if not isinstance(doc, dict) or doc.get("kind") != KIND:
        raise ValueError(f"{path} is not a {KIND} object")
    return timesheet.Spec.from_dict(doc.get("spec") or {},
                                    name=(doc.get("metadata") or {}).get("name", "timesheet"))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="reconciler-timesheet-mcp",
        description="The cleaning timesheet's MCP server. stdio by default.")
    parser.add_argument("--http", metavar="HOST:PORT", type=_address,
                        help=f"serve MCP over HTTP on this address (needs {ENV_TOKEN})")
    options = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO if options.http else logging.WARNING,
                        stream=sys.stderr, format="%(asctime)s %(name)s %(message)s")
    missing = [v for v in (ENV_KEY, ENV_SPREADSHEET) if not os.environ.get(v)]
    if missing:
        sys.stderr.write(f"{' and '.join(missing)} not set\n")
        return 2
    path = pathlib.Path(os.environ.get(ENV_OBJECT) or DEFAULT_OBJECT)
    try:
        spec = load_spec(path)
        sheet = GoogleSheets.from_env(os.environ)
        tools = Timesheet(spec, sheet)
        if not options.http:
            serve(tools)
            return 0
        server = http_server(options.http, tools, os.environ.get(ENV_TOKEN))
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"{exc}\n")
        return 2
    logger.info("serving timesheet %r on %s:%d", spec.name, *options.http)
    with server:
        server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
