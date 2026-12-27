"""Record cleaning hours over MCP — the first real write tool the agent holds.

ADR 0012's second amendment: the reconciler tells the agent, the agent talks to the owner, and
the conversation's outcome comes back through an MCP write tool. Until this module that last
step existed only as a fixture. Here it is one cell of one spreadsheet.

**A second server, not a tool added to `mcp_server.py`.** The reader is read-only by
construction and a test keeps it so; this is a separate process with a separate credential,
registered on the agent host under its own flag. Neither module imports the other.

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

**Its configuration is the checked-out `deploy/operator/cleaningtimesheet-home.yml`** — the same
object the operator runs — so there is one authored copy of the work days, the zone and the
header names. `spec.dryRun` is deliberately NOT read here: it governs the controller; whether
this tool exists at all is the agent host's own flag.

The protocol is the same stdio JSON-RPC loop as the reader: `initialize`, `tools/list`,
`tools/call`.
"""

from __future__ import annotations

import datetime
import json
import logging
import math
import os
import pathlib
import re
import sys

import yaml

from reconciler import timesheet
from reconciler.adapters.sheets import ENV_KEY, ENV_SPREADSHEET, GoogleSheets

logger = logging.getLogger("reconciler.timesheet_mcp")

SERVER_NAME = "reconciler-timesheet"
SERVER_VERSION = "1.0.0"
PROTOCOL_VERSION = "2025-06-18"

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


def _reply(msg_id, result) -> None:
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg_id, "result": result}) + "\n")
    sys.stdout.flush()


def _error(msg_id, text: str) -> None:
    _reply(msg_id, {"content": [{"type": "text", "text": text}], "isError": True})


def serve(tools: Timesheet, stdin=None) -> None:
    """The stdio JSON-RPC loop. Separated from `main` so a test can drive it over a pipe."""
    for line in (stdin if stdin is not None else sys.stdin):
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        method, msg_id = msg.get("method"), msg.get("id")

        if method == "initialize":
            _reply(msg_id, {
                "protocolVersion": msg.get("params", {}).get("protocolVersion",
                                                             PROTOCOL_VERSION),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION}})
        elif method == "tools/list":
            _reply(msg_id, {"tools": TOOLS})
        elif method == "tools/call":
            params = msg.get("params", {})
            name, args = params.get("name"), params.get("arguments") or {}
            try:
                result = tools.call(name, args)
            except KeyError:
                _error(msg_id, "no such tool: %s" % name)
            except Refusal as refusal:
                _error(msg_id, "refused: %s" % refusal)
            except Exception as exc:                                      # noqa: BLE001
                # A failed call is an answer the agent relays ("I could not reach the sheet"),
                # not a dead session. It also never reads as success: a write that raised is
                # reported as not done.
                logger.warning("tool %s failed: %s", name, exc)
                _error(msg_id, "failed, nothing recorded: %s" % exc)
            else:
                _reply(msg_id, {"content": [{"type": "text",
                                             "text": json.dumps(result, indent=2, default=str)}]})
        elif msg_id is not None:
            _reply(msg_id, {})


def load_spec(path: pathlib.Path) -> timesheet.Spec:
    """The spec out of the operator's own object file."""
    doc = yaml.safe_load(path.read_text())
    if not isinstance(doc, dict) or doc.get("kind") != KIND:
        raise ValueError(f"{path} is not a {KIND} object")
    return timesheet.Spec.from_dict(doc.get("spec") or {},
                                    name=(doc.get("metadata") or {}).get("name", "timesheet"))


def main(argv=None) -> int:
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    missing = [v for v in (ENV_KEY, ENV_SPREADSHEET) if not os.environ.get(v)]
    if missing:
        sys.stderr.write(f"{' and '.join(missing)} not set\n")
        return 2
    path = pathlib.Path(os.environ.get(ENV_OBJECT) or DEFAULT_OBJECT)
    try:
        spec = load_spec(path)
        sheet = GoogleSheets.from_env(os.environ)
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"{exc}\n")
        return 2
    serve(Timesheet(spec, sheet))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
