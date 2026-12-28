"""The cleaning timesheet's agent tools — the first real write tool the agent holds.

ADR 0012's second amendment: the reconciler tells the agent, the agent talks to the owner, and
the conversation's outcome comes back through an MCP write tool. Until this module that last
step existed only as a fixture. Here it is one cell of one spreadsheet.

**Three tools, registered with the agent-tools service** (`registry.register_tool`), and listed
in `agent_tools/entrypoint.py`. This module holds what the tools DO; how they are served — the
HTTP listener, the bearer token — is `agent_tools/server.py`, which knows nothing of this.

**Not tools added to `mcp_server.py`.** The reader is read-only by construction and a test
keeps it so. This module imports its rule (`timesheet`) and its adapter, never a controller and
never the reader.

**It fails closed, and every refusal is an error the agent can relay — never a silent no-op.**
One token opens every tool on the service, so what that token is worth here is exactly this
and no more: a number from 0 to 24 into an empty hours cell of an expected work day, at most 80
characters of plain text into that row's empty note cell, today's date into the empty `paid`
cell of a month whose recap was sent, and reading that window.

1. the date is not one the calendar expects (the same `timesheet.observe` the controller uses);
2. the sheet has no row for that date — a row is NEVER appended;
3. the cell already holds something, `0` included — the tool never overwrites, a correction is
   made by hand in the sheet;
4. otherwise it writes that ONE cell, as a number, and says what it wrote.

**An optional note rides with the hours** (`holiday`): one line, 80 characters at most,
written `RAW` so text starting `=`, `+`, `-` or `@` stays text, into the same row's `note` cell
in the same request — and only if that cell is empty. A note cell that already holds something
is left alone: the hours are still recorded and the answer says the note was not. The hours
rules above alone decide whether anything is written at all.

**The yes to "did you make the payment?" is the third tool** (`record_cleaning_payment`), as
closed as the first. It takes a month, `YYYY-MM`, and NOTHING else: no amount and no date — the
tool stamps today, in the timesheet's zone, and the amount is whatever the sheet says. It
refuses a month that has not ended or is before `startDate`, a month whose recap was never sent
(nothing was asked), a month with no row in the months table, and a `paid` cell that already
holds something. Otherwise it writes that one cell. An amount never passes through here in
either direction: `get` lists unpaid months by key and quotes no money.

**A date is required, so a guess cannot be recorded.** Working out which day an answer is about,
and turning "3h30" or "she didn't come" into a number, is the agent's; the schema pins a
`YYYY-MM-DD` string and a number in `0..24`, and this module checks both again itself rather
than trusting whatever enforced the schema upstream.

**Its config and credentials are resolved ON CALL, not at import.** A missing
`GOOGLE_SHEETS_SA_JSON` is an `Unavailable` error from these tools, naming the variable —
not a server that will not start, which would take every other service's tools down too.

**Its configuration is `deploy/operator/cleaningtimesheet-home.yml`** — the same object the
operator runs, mounted into the pod from a generated ConfigMap (`CLEANING_TIMESHEET_OBJECT`) —
so there is one authored copy of the work days, the zone and the start date. Which column is
which is `timesheet_layout`, shared with the controller that creates the tab. It is read from
a file and not from the Kubernetes API, which would put a ServiceAccount with RBAC on the one
pod in the namespace the internet can reach. `spec.dryRun` is deliberately NOT read here: it
governs the controller; whether the agent holds these tools at all is the agent host's own flag.
"""

from __future__ import annotations

import datetime
import logging
import math
import os
import pathlib
import re

import yaml

from reconciler import timesheet
from reconciler import timesheet_layout as layout
from reconciler.adapters.sheets import ENV_KEY, ENV_SPREADSHEET, GoogleSheets
from reconciler.agent_tools.registry import Refusal, Unavailable, register_tool

logger = logging.getLogger("reconciler.agent_tools.cleaning_timesheet")

ENV_OBJECT = "CLEANING_TIMESHEET_OBJECT"
DEFAULT_OBJECT = (pathlib.Path(__file__).resolve().parents[3]
                  / "deploy" / "operator" / "cleaningtimesheet-home.yml")
KIND = "CleaningTimesheet"

DATE_PATTERN = r"^\d{4}-\d{2}-\d{2}$"
MONTH_PATTERN = r"^\d{4}-(0[1-9]|1[0-2])$"
MIN_HOURS, MAX_HOURS = 0, 24
MAX_NOTE_LENGTH = 80
NOTE_PATTERN = r"^[^\r\n]*$"
# Everything `str.splitlines` breaks on: a note is one line in one cell.
LINE_BREAKS = "\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"

GET_TOOL = {
    "name": "get_cleaning_timesheet",
    "description": (
        "Read the cleaning timesheet as it is in the spreadsheet right now: the window of days "
        "being tracked, which work days are expected, which still have no hours (outstanding), "
        "the hours already recorded and any notes beside them. "
        "Call this FIRST whenever the owner mentions cleaning hours or the cleaner, or gives "
        "hours for a day — even if nobody asked about it in this conversation. The question "
        "about outstanding days may have been sent in another conversation that you cannot "
        "see, so a message like 'she did 3 hours' can be the answer to it; and the owner may "
        "have typed hours into the sheet by hand. You do not remember what was asked earlier: "
        "the outstanding days here are the only record of what still needs an answer. Call it "
        "before asking the owner anything and again before recording, then use "
        "record_cleaning_hours. Never answer from memory. "
        "Cleaning hours have nothing to do with invoices or reconciler cycles: do not look "
        "for them with the cycle or invoice tools (list_cycles and the like), and never offer "
        "to put them on an invoice. These two tools are the only ones for cleaning hours. "
        "It also returns unpaid_months: the months whose recap was sent and whose payment the "
        "owner has not confirmed yet. Call it first as well when the owner says they paid the "
        "cleaner, to see which month that can be about, then use record_cleaning_payment."
    ),
    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
}

RECORD_TOOL = {
    "name": "record_cleaning_hours",
    "description": (
        "Record the hours the cleaner worked on ONE day, into that day's cell in the "
        "spreadsheet. ALWAYS call get_cleaning_timesheet first, in this conversation, to see "
        "which days are outstanding — also when the owner's message looks like the answer to a "
        "question you do not remember asking: it may have been asked in another conversation. `date` is the day worked, YYYY-MM-DD, and must be one of the outstanding "
        "dates from get_cleaning_timesheet. `hours` is a number: 3.5 for three and a half hours, "
        "0 if she did not come (0 is a real answer). `note` is optional: a few words the owner "
        "gave about that day (for example 'holiday'), one line, at most 80 characters; leave it "
        "out when the owner said nothing more. Only record what the owner actually said. "
        "If it is not clear which day the answer is about and more than one day is "
        "outstanding, ASK which day — never guess a date and never invent a number. The tool refuses a date that is "
        "not expected, a date with no row in the sheet, and a day that already has a value (it "
        "never overwrites: tell the owner to correct the sheet by hand). A refusal comes back as "
        "an error; tell the owner what it said. If the answer says the note was not written, "
        "tell the owner that too. "
        "Cleaning hours have nothing to do with invoices or reconciler cycles: they go into "
        "the spreadsheet through this tool and nowhere else — never onto an invoice, and "
        "never through the cycle or invoice tools."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "date": {"type": "string", "pattern": DATE_PATTERN,
                     "description": "The day worked, YYYY-MM-DD."},
            "hours": {"type": "number", "minimum": MIN_HOURS, "maximum": MAX_HOURS,
                      "description": "Hours worked that day, 0 to 24. 0 means she did not come."},
            "note": {"type": "string", "maxLength": MAX_NOTE_LENGTH, "pattern": NOTE_PATTERN,
                     "description": "Optional. A short note for that day, one line."},
        },
        "required": ["date", "hours"],
        "additionalProperties": False,
    },
}

PAYMENT_TOOL = {
    "name": "record_cleaning_payment",
    "description": (
        "Record that the owner PAID the cleaner for ONE month, by writing today's date into "
        "that month's `paid` cell in the spreadsheet. Use it ONLY when the owner clearly "
        "confirms they made the payment — for example a plain 'yes' to the question 'Did you "
        "make the payment?'. 'Not yet', 'later', silence or anything unclear records nothing. "
        "ALWAYS call get_cleaning_timesheet first, in this conversation, and read "
        "unpaid_months: `month` is YYYY-MM and must be one of them. If more than one month is "
        "unpaid and the owner does not say which, ASK which month — never guess a month. To "
        "confirm several months, call this once per month. The tool takes no amount and no "
        "date: it stamps today itself, and the amount is whatever the spreadsheet says — never "
        "state, compute or correct an amount yourself. It refuses a month that has not ended, "
        "a month whose recap was not sent yet, a month with no row in the sheet, and a month "
        "already marked paid (it never overwrites: tell the owner to correct the sheet by "
        "hand). A refusal comes back as an error; tell the owner what it said. This is a "
        "record of what the owner said, not a payment: it moves no money, and it has nothing "
        "to do with invoices or reconciler cycles."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "month": {"type": "string", "pattern": MONTH_PATTERN,
                      "description": "The month that was paid, YYYY-MM."},
        },
        "required": ["month"],
        "additionalProperties": False,
    },
}

TOOLS = [GET_TOOL, RECORD_TOOL, PAYMENT_TOOL]


def _dates(days) -> list[str]:
    return [d.isoformat() for d in days]


class Timesheet:
    """The three tools, over a `timesheet.Sheet` port and a parsed spec.

    Takes the port and the clock rather than building them, so every refusal is tested without
    a network — and so the only place a credential is read stays `from_env`.
    """

    def __init__(self, spec: timesheet.Spec, sheet, clock=None):
        self._spec = spec
        self._sheet = sheet
        self._clock = clock or (lambda: datetime.datetime.now(datetime.UTC))

    def get(self) -> dict:
        now = self._clock()
        reader = timesheet.Reader(self._sheet)
        state = timesheet.observe(reader, self._spec, now)
        payment: dict = {}
        try:
            payment["unpaid_months"] = timesheet.unpaid_months(reader, self._spec, now)
        except timesheet.SheetError as exc:
            # The hours half must keep answering when the months table cannot be read.
            payment = {"unpaid_months": [], "payment_problem": str(exc)}
        return {
            "timesheet": self._spec.name,
            "timezone": self._spec.timezone,
            "window": {"from": state.window_start.isoformat(), "to": state.today.isoformat()},
            "expected": _dates(state.expected),
            "outstanding": _dates(state.outstanding),
            "recorded": {d.isoformat(): v for d, v in sorted(state.values.items())},
            "notes": {d.isoformat(): n for d, n in sorted(state.notes.items())},
            "missing_rows": _dates(state.missing_rows),
            **payment,
            "note": ("outstanding = expected days with an empty hours cell. missing_rows = "
                     "expected days the sheet has no row for; those cannot be recorded here. "
                     "unpaid_months = months (YYYY-MM) whose recap was sent and whose payment "
                     "the owner has not confirmed."),
        }

    def record(self, date, hours, note=None) -> dict:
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
        if note is not None:
            if not isinstance(note, str):
                raise Refusal("note must be text")
            if any(ch in note for ch in LINE_BREAKS):
                raise Refusal("note must be one line, with no line breaks; nothing written")
            note = note.strip()
            if len(note) > MAX_NOTE_LENGTH:
                raise Refusal(f"note must be at most {MAX_NOTE_LENGTH} characters, got "
                              f"{len(note)}; nothing written")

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
        answer: dict = {"recorded": {"date": date, "hours": value}}
        if note and found.has_note:
            # The hours rules decided the write; an occupied note cell only loses the note.
            answer["note_not_written"] = (f"the note cell for {date} already has "
                                          f"{str(found.note)!r}; it was left as it is")
            note = None
        if note:
            # Both cells in ONE request, raw: text starting `=` stays text.
            self._sheet.write_cells(found.tab, [(found.row, found.col, value),
                                                (found.row, found.note_col, note)])
            answer["recorded"]["note"] = note
        else:
            self._sheet.write_cell(found.tab, found.row, found.col, value)
        logger.info("recorded %s h for %s%s", value, date, " with a note" if note else "")
        return answer


    def record_payment(self, month) -> dict:
        if not isinstance(month, str) or not re.match(MONTH_PATTERN, month):
            raise Refusal("month is required and must be YYYY-MM")
        year, number = int(month[:4]), int(month[5:])
        now = self._clock()
        today = now.astimezone(self._spec.tz).date()
        start = self._spec.start_date
        if (year, number) < (start.year, start.month):
            raise Refusal(f"{month} is before the timesheet starts ({start.isoformat()}); "
                          "nothing written")
        if (year, number) not in timesheet.ended_months(today, self._spec):
            raise Refusal(f"{month} has not ended yet; nothing written")
        # Read fresh, immediately before the write.
        reader = timesheet.Reader(self._sheet)
        try:
            sent = timesheet.AgentTab.read(reader).get(month, "recap_sent_at")
        except timesheet.MissingTab:
            sent = None
        if not sent:
            raise Refusal(f"the recap for {month} has not been sent, so no payment was asked "
                          "for; nothing written")
        found = timesheet.find_month(reader, self._spec, year, number)
        if found is None:
            raise Refusal(f"the sheet has no row for {month} in its months table; a row is "
                          "never added here. Nothing written")
        if not timesheet.is_empty(found.paid):
            raise Refusal(f"{month} is already marked paid; this tool never overwrites — a "
                          "correction is made by hand in the sheet. Nothing written")
        # A date, as the sheet keeps dates: a serial number, raw. Never text from the agent.
        self._sheet.write_cell(found.tab, found.row, found.cols["paid"], layout.serial(today))
        logger.info("recorded %s as paid on %s", month, today.isoformat())
        return {"recorded": {"month": month, "paid": today.isoformat()}}


# --- configuration, resolved on call --------------------------------------------------------

def load_spec(path: pathlib.Path) -> timesheet.Spec:
    """The spec out of the operator's own object file."""
    doc = yaml.safe_load(path.read_text())
    if not isinstance(doc, dict) or doc.get("kind") != KIND:
        raise ValueError(f"{path} is not a {KIND} object")
    return timesheet.Spec.from_dict(doc.get("spec") or {},
                                    name=(doc.get("metadata") or {}).get("name", "timesheet"))


def from_env(environ=None) -> Timesheet:
    """The tools over the real sheet, or `Unavailable` naming what is missing.

    Never a secret's VALUE in the message: it goes to the agent, and from there to a chat.
    """
    environ = os.environ if environ is None else environ
    missing = [v for v in (ENV_KEY, ENV_SPREADSHEET) if not environ.get(v)]
    if missing:
        raise Unavailable(f"the cleaning timesheet is not configured: "
                          f"{' and '.join(missing)} not set")
    path = pathlib.Path(environ.get(ENV_OBJECT) or DEFAULT_OBJECT)
    try:
        return Timesheet(load_spec(path), GoogleSheets.from_env(environ))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise Unavailable(f"the cleaning timesheet is not configured: {exc}") from None


_resolved: Timesheet | None = None


def tools() -> Timesheet:
    """The configured tools, built on the first call that finds everything present and kept
    (the Google access token is cached on the adapter). A failure is not remembered: the next
    call tries again."""
    global _resolved
    if _resolved is None:
        _resolved = from_env()
    return _resolved


# --- registration ---------------------------------------------------------------------------

@register_tool(GET_TOOL["name"], GET_TOOL["description"], GET_TOOL["inputSchema"])
def get_cleaning_timesheet(arguments: dict) -> dict:
    return tools().get()


@register_tool(RECORD_TOOL["name"], RECORD_TOOL["description"], RECORD_TOOL["inputSchema"])
def record_cleaning_hours(arguments: dict) -> dict:
    extra = sorted(set(arguments) - {"date", "hours", "note"})
    if extra:
        raise Refusal(f"unknown argument(s): {', '.join(extra)}")
    if "hours" not in arguments:
        raise Refusal("hours is required")
    return tools().record(arguments.get("date"), arguments["hours"], arguments.get("note"))


@register_tool(PAYMENT_TOOL["name"], PAYMENT_TOOL["description"], PAYMENT_TOOL["inputSchema"])
def record_cleaning_payment(arguments: dict) -> dict:
    # No amount and no date can be passed, even by a caller that ignores the schema.
    extra = sorted(set(arguments) - {"month"})
    if extra:
        raise Refusal(f"unknown argument(s): {', '.join(extra)}; this tool takes only month")
    return tools().record_payment(arguments.get("month"))
