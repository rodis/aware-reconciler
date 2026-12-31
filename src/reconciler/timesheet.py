"""Cleaning hours: the calendar says which days were worked, the sheet says which have hours.

The rule, as a desired state (task `cleaning-hours-timesheet`):

    expected    = the work days inside the backfill window that have passed, plus today once it
                  is past `askAfterHour`
    outstanding = the expected days whose hours cell is empty        (`0` is a value)
    ask         = tell the agent once per evening, naming ALL outstanding days
    recap       = once per ended month, when it is complete or its gaps have aged out, and its
                  rate is there: the hours and the amount to pay, to the PAY topic
    pay ask     = once a day while a recapped month's `paid` cell is empty, naming all of them
    reset       = once per finished instance, per topic: the days asked about all have a value
                  (hours), the recapped months are all paid (pay). The last step, and silent

Two conversations, one rule (owner, 2026-12-28): the hours question goes to one agent route,
the recap and the pay question to two others. **There is no mail.** All three are POSTs to the
agent port, and the two pay bodies carry the sheet's figures as the sheet displays them, so an
amount is never composed here or by a model.

**The sheet is the only state.** There is no stored reply: a day is outstanding until its cell
has a value, so a hand-typed number simply answers it and a cleared cell is asked about again.
The one thing this tier remembers is in the `_agent` tab — when it last asked about a day,
that a month's recap went out, and when it last asked about that month's payment — and all
three are only ever used to NOT repeat something. That a month was PAID is not there: it is the
`paid` cell beside the month's amount, the owner's own record, and clearing it restarts the
question.

**A topic's session ends with the instance it served** (task `agent-topic-context-binding`).
A Telegram topic lives forever and its agent works better with a short log, so when an instance
of the work is finished the pass posts one more fact, to that topic's RESET route; a plugin on
the agent host resets the topic's session and drops the delivery — no model run, no message. It
is posted once per instance, and "once" is a fourth thing `_agent` remembers: one row per topic
(`reset:hours`, `reset:pay`) holding when its session was last reset. An instance is whatever
was asked or recapped SINCE then. A reset is never posted in a pass that also says something to
that topic, so it can never wipe a question the owner has yet to answer. The agent answers 202
whether or not anything was reset, so the record means "posted", not "reset".

**The tab is ours.** The controller creates one tab per year in the layout
`timesheet_layout` describes, and `_agent` beside it, when they do not exist — in one
all-or-nothing request, then reads the tab back and checks it. **A tab that exists is never
restructured**: not repaired, not re-headed, not extended. If its headers are missing the pass
fails and names them.

**Nothing before `startDate` exists.** No expected day, no ask, no recap, no tab.

**By header text in row 1, never by position.** A column is found by its header, a tab by its
name, a date by its value. A header that is not there is an error that names it; nothing here
ever falls back to "column C". A row whose date is not an expected work day is the owner's and
is ignored — the sheet's own totals count it, this rule does not.

**Dates are compared as dates.** The sheet is read unformatted, so a date cell arrives as a
serial number (days since 1899-12-30) whatever locale or display format the owner chose.

`plan()` reads and decides and performs nothing — it is what a dry run prints; where a tab
would have to be created it says so (`Plan.create`) and shows the pass as it would find that
tab, every day unanswered. `create_tabs()` creates them. `carry_out()` performs a plan in the
one order that is safe: each POST, then its record — the hours ask and its `asked_at`, a recap
and its `recap_sent_at`, the pay question and its `asked_at`, a reset and its topic's row. A record written before its act
would mint "the owner was told" for a message nobody received (ADR 0012's trip-wire 7).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

from reconciler import timesheet_layout as layout
from reconciler.timesheet_layout import SERIAL_EPOCH

logger = logging.getLogger("reconciler.timesheet")

AGENT_TAB = layout.AGENT_TAB
AGENT_HEADERS = {name: name for name in layout.AGENT_COLUMNS}

__all__ = ["SERIAL_EPOCH"]                        # re-exported: tests and fakes compute serials

WEEKDAYS = {"Mon": 0, "Tue": 1, "Wed": 2, "Thu": 3, "Fri": 4, "Sat": 5, "Sun": 6}

EVENT_OUTSTANDING = "hours_outstanding"
EVENT_RECAP = "month_recap"
EVENT_PAYMENT = "payment_outstanding"
EVENT_HOURS_COMPLETE = "hours_complete"
EVENT_PAYMENT_COMPLETE = "payment_complete"
NO_DAYS = "none"                                  # `unanswered` in a recap with none

DEFAULT_ROUTES = {"hours": "cleaning-hours", "recap": "cleaning-pay-recap",
                  "payAsk": "cleaning-pay-ask"}
# The reset routes have NO default: one that is not named means no reset is posted for that
# topic, which is how a topic is left out — and how this ships before the agent host has them.
RESET_ROUTES = ("hoursReset", "payReset")

# `_agent` keys of the two topics' reset rows. Neither is a date or a month, so nothing that
# reads the tab by date or by month ever meets them — including code from before they existed.
RESET_HOURS = "reset:hours"
RESET_PAY = "reset:pay"
# The column a reset row keeps its timestamp in. A live `_agent` tab has the headers it was
# created with and a tab that exists is never re-headed, so the record is a new ROW in a
# column every such tab already has, not a new column.
RESET_COLUMN = "asked_at"


class SheetError(RuntimeError):
    """The sheet does not have the shape the spec describes. The message names what is missing."""


class MissingTab(SheetError):
    """A tab that should exist does not."""

    def __init__(self, tab: str):
        super().__init__(f"tab {tab!r} not found in the spreadsheet")
        self.tab = tab


class Sheet(Protocol):
    """`adapters.sheets.GoogleSheets`. Rows and columns are 0-based throughout."""

    def values(self, tab: str, *, formatted: bool = False) -> list[list]:
        ...

    def write_cell(self, tab: str, row: int, col: int, value) -> None:
        ...

    def append_row(self, tab: str, values: list) -> None:
        ...

    def write_cells(self, tab: str, cells: list[tuple[int, int, object]]) -> None:
        ...

    def create_tab(self, tab: str, rows: list[list], *, header_rows: int = 1) -> None:
        ...


class Agent(Protocol):
    def notify(self, *, route: str, body: dict) -> None:
        ...


# --- the spec ---------------------------------------------------------------------------------

@dataclass(frozen=True)
class Routes:
    """The agent's webhook routes, one per message. Two topics: `hours` is a conversation the
    agent runs; `recap` and `pay_ask` are delivered as written, into the pay topic.
    `hours_reset` and `pay_reset` end each topic's session; None = that topic is never reset."""

    hours: str
    recap: str
    pay_ask: str
    hours_reset: str | None = None
    pay_reset: str | None = None

    @classmethod
    def from_dict(cls, routes) -> Routes:
        if not isinstance(routes, dict):
            raise ValueError(f"routes must be a mapping of {sorted(DEFAULT_ROUTES)}")
        known = [*DEFAULT_ROUTES, *RESET_ROUTES]
        unknown = sorted(set(routes) - set(known))
        if unknown:
            raise ValueError(f"routes has unknown key(s) {', '.join(unknown)}; "
                             f"expected {sorted(known)}")
        # A reset route that is NAMED must be a name: an empty one is a mistake, not "off".
        named = {**DEFAULT_ROUTES, **routes}
        empty = [key for key, value in named.items()
                 if not isinstance(value, str) or not value.strip()]
        if empty:
            raise ValueError(f"routes.{empty[0]} must be a route name")
        return cls(hours=named["hours"], recap=named["recap"], pay_ask=named["payAsk"],
                   hours_reset=named.get("hoursReset"), pay_reset=named.get("payReset"))


@dataclass(frozen=True)
class Spec:
    """`CleaningTimesheet.spec`, parsed once. The CRD is the schema; this only refuses what a
    hand-written YAML could still get wrong where no API server has checked it (the MCP tool
    reads the same object from a file)."""

    name: str
    start_date: date
    tab_pattern: str
    work_days: frozenset[int]
    ask_after_hour: int
    timezone: str
    backfill_days: int
    routes: Routes
    pay_after_hour: int = 9

    @classmethod
    def from_dict(cls, spec: dict, *, name: str) -> Spec:
        try:
            days = spec.get("workDays", ["Mon", "Tue"])
            unknown = [d for d in days if d not in WEEKDAYS]
            if unknown or not days:
                raise ValueError(f"workDays must be a non-empty list of {sorted(WEEKDAYS)}, "
                                 f"got {days!r}")
            hour = int(spec.get("askAfterHour", 18))
            if not 0 <= hour <= 23:
                raise ValueError("askAfterHour must be 0..23")
            backfill = int(spec.get("backfillDays", 14))
            if backfill < 1:
                raise ValueError("backfillDays must be at least 1")
            pay_hour = int(spec.get("payAfterHour", 9))
            if not 0 <= pay_hour <= 23:
                raise ValueError("payAfterHour must be 0..23")
            if "agentRoute" in spec:
                # Ignoring it would send the ask to the default route without a word.
                raise ValueError("agentRoute was replaced by routes.hours")
            start = spec["startDate"]
            if not isinstance(start, date):          # YAML reads an unquoted date as one
                try:
                    start = date.fromisoformat(str(start))
                except ValueError:
                    raise ValueError(f"startDate must be YYYY-MM-DD, got {start!r}") from None
            pattern = spec["tabPattern"]
            # Every year needs its own tab: a pattern without the year would have the next
            # January find "its" tab already there, full of last year's dates.
            if not isinstance(pattern, str) or "{year}" not in pattern:
                raise ValueError("tabPattern must contain {year}")
            if pattern.format(year=2000) == AGENT_TAB:
                raise ValueError(f"tabPattern must not name the {AGENT_TAB!r} tab")
            parsed = cls(
                name=name,
                start_date=start,
                tab_pattern=pattern,
                work_days=frozenset(WEEKDAYS[d] for d in days),
                ask_after_hour=hour,
                timezone=spec.get("timezone", "Europe/Zurich"),
                backfill_days=backfill,
                routes=Routes.from_dict(spec.get("routes") or {}),
                pay_after_hour=pay_hour,
            )
        except KeyError as exc:
            raise ValueError(f"CleaningTimesheet {name!r}: spec is missing {exc}") from exc
        parsed.tz                                   # an unknown zone fails here, not mid-pass
        return parsed

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def tab_for(self, year: int) -> str:
        return self.tab_pattern.format(year=year)


# --- the calendar -----------------------------------------------------------------------------

def _local(now: datetime, spec: Spec) -> datetime:
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    return now.astimezone(spec.tz)


def window(now: datetime, spec: Spec) -> tuple[date, date]:
    """`(first day still chased, today)`, both in the spec's zone."""
    today = _local(now, spec).date()
    return today - timedelta(days=spec.backfill_days), today


def asking_hour(now: datetime, spec: Spec) -> bool:
    """Past `askAfterHour` on the local wall clock — which is what DST moves, so it is read off
    the converted time and never computed as an offset from UTC."""
    return _local(now, spec).hour >= spec.ask_after_hour


def expected(now: datetime, spec: Spec) -> list[date]:
    """The days that should have hours by `now`. A pure function of the clock and the spec.
    Never a day before `startDate`."""
    start, today = window(now, spec)
    days = [start + timedelta(days=n) for n in range((today - start).days)]
    if asking_hour(now, spec):
        days.append(today)
    return [d for d in days if d.weekday() in spec.work_days and d >= spec.start_date]


def paying_hour(now: datetime, spec: Spec) -> bool:
    """Past `payAfterHour`, local time: the controller passes all night, and a recap must not
    arrive just after midnight on the 1st."""
    return _local(now, spec).hour >= spec.pay_after_hour


def previous_month(today: date) -> tuple[int, int]:
    end = today.replace(day=1) - timedelta(days=1)
    return end.year, end.month


def ended_months(today: date, spec: Spec) -> list[tuple[int, int]]:
    """Every month that has ended, from `startDate`'s month on, oldest first."""
    last = previous_month(today)
    year, month = spec.start_date.year, spec.start_date.month
    out = []
    while (year, month) <= last:
        out.append((year, month))
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return out


def month_key(year: int, month: int) -> str:
    return f"{year:04d}-{month:02d}"


def work_days_in(year: int, month: int, spec: Spec) -> list[date]:
    """The month's work days, from `startDate` on."""
    day, out = date(year, month, 1), []
    while day.month == month:
        if day.weekday() in spec.work_days and day >= spec.start_date:
            out.append(day)
        day += timedelta(days=1)
    return out


def tab_years(now: datetime, spec: Spec) -> list[int]:
    """The years whose tab a pass needs to exist: those the window touches, from `startDate`."""
    start, today = window(now, spec)
    start = max(start, spec.start_date)
    return list(range(start.year, today.year + 1)) if start <= today else []


# --- reading a grid ---------------------------------------------------------------------------

def cell(grid: list[list], row: int, col: int):
    """A cell, or "" where the API trimmed it: trailing empty cells and rows are not returned."""
    if row < len(grid) and col < len(grid[row]):
        return grid[row][col]
    return ""


def is_empty(value) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def to_date(value) -> date | None:
    """A cell as a date: a serial number, or ISO text. Anything else is not a date."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return SERIAL_EPOCH + timedelta(days=int(value))
        except OverflowError:
            return None
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip())
        except ValueError:
            return None
    return None


def _norm(value) -> str:
    return value.strip().casefold() if isinstance(value, str) else ""


def header_row(grid: list[list], headers: dict[str, str], tab: str) -> dict[str, int]:
    """Each header's column, found by its text in ROW 1 (case and surrounding space ignored),
    so a moved column is still found.

    Raises `SheetError` naming whatever is missing or duplicated — never a guess, and never a
    repair: a tab that exists is not restructured.
    """
    normed = [_norm(v) for v in (grid[0] if grid else [])]
    absent = [text for text in headers.values() if _norm(text) not in normed]
    if absent:
        raise SheetError(f"header {', '.join(repr(a) for a in absent)} not found in row 1 of "
                         f"tab {tab!r}")
    for text in headers.values():
        if normed.count(_norm(text)) > 1:
            raise SheetError(f"header {text!r} appears {normed.count(_norm(text))} times in "
                             f"row 1 of tab {tab!r}")
    return {label: normed.index(_norm(text)) for label, text in headers.items()}


@dataclass(frozen=True)
class Cell:
    """Where a day's hours live, and what is there now."""

    tab: str
    row: int
    col: int
    value: object
    note_col: int = -1
    note: object = ""

    @property
    def answered(self) -> bool:
        return not is_empty(self.value)

    @property
    def has_note(self) -> bool:
        return not is_empty(self.note)


class Reader:
    """Reads tabs through the port, each at most once per pass."""

    def __init__(self, sheet: Sheet):
        self._sheet = sheet
        self._grids: dict[tuple[str, bool], list[list]] = {}
        self.pretended: set[str] = set()

    def pretend(self, tab: str, grid: list[list]) -> None:
        """Stand `grid` in for a tab that does not exist yet, as it would read once created."""
        self._grids[tab, False] = grid
        self.pretended.add(tab)

    def grid(self, tab: str, *, formatted: bool = False) -> list[list]:
        if (tab, formatted) not in self._grids:
            self._grids[tab, formatted] = self._sheet.values(tab, formatted=formatted)
        return self._grids[tab, formatted]


def read_days(reader: Reader, spec: Spec, days: list[date]) -> dict[date, Cell | None]:
    """The hours cell of each day, or None where the per-year tab has no row for it.

    The tab is chosen by each date's own year, so a window that crosses New Year reads two.
    """
    found: dict[date, Cell | None] = {}
    for year in sorted({d.year for d in days}):
        tab = spec.tab_for(year)
        grid = reader.grid(tab)
        cols = header_row(grid, layout.DAY_HEADERS, tab)
        rows: dict[date, list[int]] = {}
        for index in range(1, len(grid)):
            when = to_date(cell(grid, index, cols["date"]))
            if when is not None:
                rows.setdefault(when, []).append(index)
        for day in days:
            if day.year != year:
                continue
            at = rows.get(day, [])
            if len(at) > 1:
                raise SheetError(f"tab {tab!r} has {len(at)} rows for {day.isoformat()} "
                                 f"(rows {', '.join(str(r + 1) for r in at)})")
            found[day] = (Cell(tab, at[0], cols["hours"], cell(grid, at[0], cols["hours"]),
                               cols["note"], cell(grid, at[0], cols["note"]))
                          if at else None)
    return found


# --- the `_agent` tab -------------------------------------------------------------------------

@dataclass
class AgentTab:
    """The tier's own bookkeeping: one row per date (`asked_at`: the hours ask), one per month
    (`recap_sent_at`, and `asked_at`: the last pay question), and one per topic (`reset:hours`,
    `reset:pay`: when its session was last reset, in `RESET_COLUMN`). Read by header like
    everything else."""

    cols: dict[str, int]
    width: int
    rows: dict[str, int] = field(default_factory=dict)
    cells: dict[str, dict[str, object]] = field(default_factory=dict)

    @classmethod
    def read(cls, reader: Reader) -> AgentTab:
        grid = reader.grid(AGENT_TAB)
        cols = header_row(grid, AGENT_HEADERS, AGENT_TAB)
        tab = cls(cols=cols, width=max(len(grid[0]), max(cols.values()) + 1))
        for index in range(1, len(grid)):
            raw = cell(grid, index, cols["key"])
            # A key typed by hand into a date-formatted cell comes back as a serial number.
            as_date = to_date(raw) if not isinstance(raw, str) else None
            key = as_date.isoformat() if as_date else str(raw).strip()
            if key and key not in tab.rows:
                tab.rows[key] = index
                tab.cells[key] = {name: cell(grid, index, col) for name, col in cols.items()}
        return tab

    def get(self, key: str, name: str) -> str | None:
        value = self.cells.get(key, {}).get(name)
        return None if is_empty(value) else str(value)

    def record(self, sheet: Sheet, key: str, name: str, value: str) -> None:
        if key in self.rows:
            sheet.write_cell(AGENT_TAB, self.rows[key], self.cols[name], value)
            return
        row = [""] * self.width
        row[self.cols["key"]] = key
        row[self.cols[name]] = value
        sheet.append_row(AGENT_TAB, row)


def _instant(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


# --- the plan ---------------------------------------------------------------------------------

RECAP_SENT = "sent"
RECAP_WAITING = "waiting"
RECAP_DUE = "due"
RECAP_BLOCKED = "blocked"                         # due, but the sheet cannot be quoted yet
RECAP_NO_TAB = "no tab"                           # its year's tab does not exist


@dataclass
class Recap:
    """Where one ended month stands: its recap, and whether it was paid."""

    month: str                                    # "2026-11"
    state: str                                    # sent | waiting | due | blocked | no tab
    sent_at: str | None = None
    # Unanswered days still inside the backfill window: the recap waits for them.
    waiting_on: list[date] = field(default_factory=list)
    # Unanswered days that aged out: the recap goes out and names them.
    unanswered: list[date] = field(default_factory=list)
    no_row: list[date] = field(default_factory=list)
    days: dict[date, object] = field(default_factory=dict)
    # Quoted from the month's row AS DISPLAYED. Never recomputed: money stays in one place.
    label: str | None = None                      # the `month` cell: "January 2027"
    hours: str | None = None
    rate: str | None = None
    amount: str | None = None
    # The `Total` row — the year's hours and amount so far, as displayed. In every recap.
    year_hours: str | None = None
    year_amount: str | None = None
    # The `paid` cell, unformatted. Empty = the owner has not said the month was paid.
    paid: object = ""
    asked_at: str | None = None                   # the last pay question, from `_agent`
    # Why the sheet could not be quoted for this month. A `blocked` recap fails the pass with
    # it; so does a sent month whose row cannot be read.
    problem: str | None = None
    tab_missing: bool = False

    @property
    def unpaid(self) -> bool:
        """Recapped, readable, and nobody has said it was paid."""
        return (self.state == RECAP_SENT and not self.tab_missing and self.problem is None
                and is_empty(self.paid))

    def body(self) -> dict:
        """The recap, as facts: every figure a string exactly as the sheet displays it.

        Every field is always there and never empty: the route's template is delivered as
        rendered, and a missing field would reach the owner as a literal `{name}`. So no
        unanswered days is the word `none`, which the sentence reads with.
        """
        unanswered = ", ".join(d.isoformat() for d in sorted(self.unanswered + self.no_row))
        return {"event": EVENT_RECAP, "month": self.label, "hours": self.hours,
                "rate": self.rate, "amount": self.amount,
                "unanswered": unanswered or NO_DAYS,
                "year_hours": self.year_hours, "year_amount": self.year_amount}


@dataclass
class Plan:
    """What a pass found, and what it would do. Returned rather than performed."""

    timesheet: str
    now: datetime
    window_start: date
    today: date
    expected: list[date]
    asking: bool = False                          # past `askAfterHour`, local time
    paying: bool = False                          # past `payAfterHour`, local time
    # False when the sheet could not be read at all (a dry run with no credentials): only the
    # calendar half is filled in, and nothing below it is a claim about the sheet.
    observed: bool = True
    # True before `startDate`: nothing is expected and the sheet was not touched.
    not_started: bool = False
    # Tabs that do not exist and would have to be created, with the year each is for (None
    # for `_agent`). While this is non-empty the plan shows those tabs as they WOULD read, and
    # `carry_out` refuses it.
    create: dict[str, int | None] = field(default_factory=dict)
    created: list[str] = field(default_factory=list)      # set by `create_tabs`
    values: dict[date, object] = field(default_factory=dict)
    notes: dict[date, str] = field(default_factory=dict)
    outstanding: list[date] = field(default_factory=list)
    missing_rows: list[date] = field(default_factory=list)
    # The dates one ask would name — every outstanding one — or empty when no ask is due.
    ask: list[date] = field(default_factory=list)
    # Every ended month from `startDate` on, oldest first.
    recaps: list[Recap] = field(default_factory=list)
    # The recaps this pass would send: complete, quotable, and past `payAfterHour`.
    recap_due: list[Recap] = field(default_factory=list)
    # The months one pay question would name — every unpaid one — or empty when none is due.
    pay_ask: list[Recap] = field(default_factory=list)
    # What the sheet would not let this pass quote. The pass FAILS with these, after it has
    # done everything it could: an empty rate must not hold up the hours ask.
    blocked: list[str] = field(default_factory=list)
    last_asked: datetime | None = None
    asked: bool = False                           # set by `carry_out`
    recaps_sent: list[str] = field(default_factory=list)  # set by `carry_out`
    pay_asked: bool = False                       # set by `carry_out`
    # A topic's instance is finished and its session has not been reset for it: this pass
    # would post to that topic's reset route. Never True beside a message to the same topic.
    hours_reset: bool = False
    pay_reset: bool = False
    hours_reset_posted: bool = False              # set by `carry_out`
    pay_reset_posted: bool = False                # set by `carry_out`
    agent_tab: AgentTab | None = None

    @property
    def recap(self) -> Recap | None:
        """The month that ended last."""
        return self.recaps[-1] if self.recaps else None

    @property
    def unpaid(self) -> list[Recap]:
        return [recap for recap in self.recaps if recap.unpaid]

    def ask_body(self) -> dict:
        """Facts, never prose. `dates` is a comma-joined STRING: whether a webhook route's
        prompt template renders a list is unproven, and a string is safe either way."""
        return {"event": EVENT_OUTSTANDING, "timesheet": self.timesheet,
                "dates": ", ".join(d.isoformat() for d in self.ask), "count": len(self.ask)}

    def pay_body(self) -> dict:
        """The pay question: the unpaid months and their amounts, as the sheet displays them,
        in the same order."""
        return {"event": EVENT_PAYMENT,
                "months": ", ".join(str(recap.label) for recap in self.pay_ask),
                "amounts": ", ".join(str(recap.amount) for recap in self.pay_ask)}


    def reset_body(self, event: str) -> dict:
        """A reset, as a fact: what finished and for which timesheet. No prose — nothing
        renders it and no model reads it. `event_type` repeats `event` because that is the
        key the agent's webhook reads the event from; `event` is what every body here names."""
        return {"event": event, "event_type": event, "timesheet": self.timesheet}


def calendar_only(now: datetime, spec: Spec) -> Plan:
    """The half of a plan that needs no sheet."""
    start, today = window(now, spec)
    return Plan(timesheet=spec.name, now=now, window_start=start, today=today,
                expected=expected(now, spec), asking=asking_hour(now, spec),
                paying=paying_hour(now, spec), observed=False)


def observe(reader: Reader, spec: Spec, now: datetime) -> Plan:
    """Expected days against the sheet. Shared by the controller and the MCP tool, so the two
    can never disagree about which days are expected or which are answered."""
    result = calendar_only(now, spec)
    result.observed = True
    for day, found in read_days(reader, spec, result.expected).items():
        if found is None:
            result.missing_rows.append(day)
            continue
        if found.answered:
            result.values[day] = found.value
        else:
            result.outstanding.append(day)
        if found.has_note:
            result.notes[day] = str(found.note)
    return result


def plan(now: datetime, spec: Spec, sheet: Sheet) -> Plan:
    """One pass, reads only."""
    if _local(now, spec).date() < spec.start_date:
        result = calendar_only(now, spec)
        result.observed, result.not_started = True, True
        return result

    reader = Reader(sheet)
    create: dict[str, int | None] = {}
    blocked: list[str] = []
    for year in tab_years(now, spec):
        tab = spec.tab_for(year)
        try:
            grid = reader.grid(tab)
        except MissingTab:
            create[tab] = year
            reader.pretend(tab, layout.as_blank_read(layout.year_tab(year, spec.work_days)))
            continue
        try:
            # Said as soon as the tab is read, not on the 1st when the first recap needs it:
            # a tab that exists is never re-headed, so someone has to be told.
            header_row(grid, layout.MONTH_HEADERS, tab)
        except SheetError as exc:
            blocked.append(str(exc))
    try:
        reader.grid(AGENT_TAB)
    except MissingTab:
        create[AGENT_TAB] = None
        reader.pretend(AGENT_TAB, layout.as_blank_read(layout.agent_tab()))

    agent_tab = AgentTab.read(reader)
    result = observe(reader, spec, now)
    result.agent_tab, result.create = agent_tab, create
    tz = spec.tz

    def today_local(text: str | None) -> bool:
        when = _instant(text)
        return when is not None and when.astimezone(tz).date() == result.today

    # Only the rows keyed by a date are hours asks; a month's `asked_at` is its pay question.
    asked = [when for key in agent_tab.rows
             if to_date(key) is not None and (when := _instant(agent_tab.get(key, "asked_at")))]
    result.last_asked = max(asked, default=None)

    # Once per local day, and only in the evening: without the hour a day still outstanding at
    # midnight would be asked about again at 00:00.
    if (result.outstanding and result.asking
            and not all(today_local(agent_tab.get(d.isoformat(), "asked_at"))
                        for d in result.outstanding)):
        result.ask = list(result.outstanding)

    result.recaps = [_month(reader, spec, agent_tab, result, year, month)
                     for year, month in ended_months(result.today, spec)]
    for recap in result.recaps:
        if recap.state == RECAP_BLOCKED:
            blocked.append(f"the {recap.month} recap was not sent: {recap.problem}")
        elif recap.state == RECAP_SENT and recap.problem and not recap.tab_missing:
            blocked.append(f"{recap.month}: {recap.problem}")
    result.blocked = list(dict.fromkeys(blocked))

    if result.paying:
        result.recap_due = [recap for recap in result.recaps if recap.state == RECAP_DUE]
        # A month is asked about from the pass AFTER its recap went out — it is `sent` only
        # once `recap_sent_at` is read back from the sheet — and then once a local day, with no
        # end: "till I reply yes".
        unpaid = result.unpaid
        if unpaid and not all(today_local(recap.asked_at) for recap in unpaid):
            result.pay_ask = unpaid

    result.hours_reset = bool(spec.routes.hours_reset) and _hours_finished(result, agent_tab)
    result.pay_reset = bool(spec.routes.pay_reset) and _pay_finished(result, agent_tab)
    return result


def _since(agent_tab: AgentTab, key: str, stamps) -> bool:
    """Whether any of `stamps` is later than the topic's last reset — or there was never one.
    A stamp that does not read as a time is nothing having happened."""
    reset_at = _instant(agent_tab.get(key, RESET_COLUMN))
    times = [when for text in stamps if (when := _instant(text))]
    return any(reset_at is None or when > reset_at for when in times)


def _hours_finished(result: Plan, agent_tab: AgentTab) -> bool:
    """The hours topic's instance is over: something was asked since its last reset and no
    expected day is waiting for an answer.

    While any day is outstanding there is no reset, asked today or not: the question is still
    open in the topic. A day that was asked about and aged out of the window unanswered is no
    longer chased, so it no longer holds the reset back. A day with no row was never asked
    about (`missing_rows`), so it does not either.
    """
    if result.outstanding:
        return False
    return _since(agent_tab, RESET_HOURS,
                  [agent_tab.get(key, "asked_at") for key in agent_tab.rows
                   if to_date(key) is not None])


def _pay_finished(result: Plan, agent_tab: AgentTab) -> bool:
    """The pay topic's instance is over: a month recapped or asked about since the topic's
    last reset has its `paid` cell filled, and no recapped month is left unpaid.

    Not in a pass that sends a recap: the reset would follow it into the topic and wipe the
    figures the owner is about to be asked about. And not while a recapped month's row cannot
    be read, because then nobody knows whether it is paid. A month whose tab is gone is left in
    peace, as everywhere else.
    """
    sent = [recap for recap in result.recaps
            if recap.state == RECAP_SENT and not recap.tab_missing]
    if result.recap_due or any(recap.problem or recap.unpaid for recap in sent):
        return False
    return _since(agent_tab, RESET_PAY,
                  [stamp for recap in sent for stamp in (recap.sent_at, recap.asked_at)])


def _month(reader: Reader, spec: Spec, agent_tab: AgentTab, current: Plan,
           year: int, month: int) -> Recap:
    key = month_key(year, month)
    sent_at = agent_tab.get(key, "recap_sent_at")
    recap = Recap(month=key, state=RECAP_SENT if sent_at else RECAP_DUE, sent_at=sent_at,
                  asked_at=agent_tab.get(key, "asked_at"))

    tab = spec.tab_for(year)
    try:
        reader.grid(tab)
        missing, yet = tab in reader.pretended, " yet"
    except MissingTab:
        missing, yet = True, ""
    if missing:
        # Never created here: a pass makes the tabs its window touches and no others. A month
        # recapped long ago whose tab the owner removed is left in peace.
        recap.tab_missing, recap.problem = True, f"tab {tab!r} does not exist{yet}"
        if not sent_at:
            recap.state = RECAP_NO_TAB
        return recap

    try:
        if not sent_at:
            for day, found in read_days(reader, spec, work_days_in(year, month, spec)).items():
                if found is not None and found.answered:
                    recap.days[day] = found.value
                elif day >= current.window_start:
                    recap.waiting_on.append(day)
                elif found is None:
                    recap.no_row.append(day)
                else:
                    recap.unanswered.append(day)
            if recap.waiting_on:
                recap.state = RECAP_WAITING
                return recap
        month_figures(reader, spec, year, month, recap)
    except SheetError as exc:
        recap.problem = str(exc)
        if not sent_at:
            recap.state = RECAP_BLOCKED
    return recap


class RateMissing(SheetError):
    """The month's `rate` cell is empty: an amount of 0 must not be sent as what to pay."""


def month_rows(grid: list[list], cols: dict[str, int]) -> dict[tuple[int, int], list[int]]:
    """The rows of the months table, by (year, month). A month row is one whose `month` cell
    is a DATE; the `Total` row's is text, so it is never one."""
    rows: dict[tuple[int, int], list[int]] = {}
    for index in range(1, len(grid)):
        value = cell(grid, index, cols["month"])
        if isinstance(value, str) or isinstance(value, bool):
            continue
        when = to_date(value)
        if when is not None:
            rows.setdefault((when.year, when.month), []).append(index)
    return rows


def total_row(grid: list[list], cols: dict[str, int]) -> int | None:
    label = layout.TOTAL_LABEL.casefold()
    found = [index for index in range(1, len(grid))
             if _norm(cell(grid, index, cols["month"])) == label]
    return found[0] if len(found) == 1 else None


@dataclass(frozen=True)
class MonthRow:
    """Where a month's row is in its year's tab, and what its `paid` cell holds."""

    tab: str
    row: int
    cols: dict[str, int]
    paid: object


def find_month(reader: Reader, spec: Spec, year: int, month: int) -> MonthRow | None:
    """The month's row in the months table, or None when the table has none for it. Raises
    `SheetError` for a missing header (naming it) or a month that appears twice."""
    tab = spec.tab_for(year)
    raw = reader.grid(tab)
    cols = header_row(raw, layout.MONTH_HEADERS, tab)
    at = month_rows(raw, cols).get((year, month), [])
    if not at:
        return None
    if len(at) > 1:
        raise SheetError(f"{len(at)} rows for {month_key(year, month)} under "
                         f"{layout.MONTH_HEADERS['month']!r} in tab {tab!r} "
                         f"(rows {', '.join(str(r + 1) for r in at)})")
    return MonthRow(tab, at[0], cols, cell(raw, at[0], cols["paid"]))


def month_figures(reader: Reader, spec: Spec, year: int, month: int, recap: Recap) -> None:
    """Fill a recap from the month's row, exactly as the sheet displays it: for a month whose
    recap is still to go out, the hours, the rate, the amount and the year's totals; for one
    already sent, what the pay question quotes — its name and its amount. And `paid`.

    Raises `RateMissing` when a recap is due and the rate is empty.
    """
    key = month_key(year, month)
    found = find_month(reader, spec, year, month)
    tab = spec.tab_for(year)
    if found is None:
        raise SheetError(f"no row for {key} under {layout.MONTH_HEADERS['month']!r} in "
                         f"tab {tab!r}")
    row, cols = found.row, found.cols
    recap.paid = found.paid
    to_send = recap.state != RECAP_SENT
    if not to_send and not is_empty(found.paid):
        return                                    # sent and paid: nothing left to quote
    raw, shown = reader.grid(tab), reader.grid(tab, formatted=True)
    if to_send:
        rate = cell(raw, row, cols["rate"])
        if is_empty(rate) or rate == 0:
            raise RateMissing(f"the rate for {key} is empty in tab {tab!r} (row {row + 1}, "
                              f"{layout.MONTH_HEADERS['rate']!r}); type it and the recap goes out")

    def quoted(at_row: int, name: str) -> str:
        text = str(cell(shown, at_row, cols[name])).strip()
        if not text:
            raise SheetError(f"{layout.MONTH_HEADERS[name]!r} is empty in row {at_row + 1} of "
                             f"tab {tab!r}")
        return text

    recap.label, recap.amount = quoted(row, "month"), quoted(row, "amount")
    if not to_send:
        return
    recap.hours, recap.rate = quoted(row, "total_hours"), quoted(row, "rate")
    total = total_row(raw, cols)
    if total is None:
        raise SheetError(f"no single {layout.TOTAL_LABEL!r} row under "
                         f"{layout.MONTH_HEADERS['month']!r} in tab {tab!r}")
    recap.year_hours, recap.year_amount = quoted(total, "total_hours"), quoted(total, "amount")


def unpaid_months(reader: Reader, spec: Spec, now: datetime) -> list[str]:
    """The months a "yes, I paid" could be about: recap sent, `paid` empty. For the agent's
    tool — the same rule the controller's pay question uses. Keys only (`2027-01`): an amount
    reaches the owner from the sheet through the controller's template, never through a model.

    With no `_agent` tab nothing was ever sent, so nothing is unpaid.
    """
    try:
        agent_tab = AgentTab.read(reader)
    except MissingTab:
        return []
    out = []
    for year, month in ended_months(_local(now, spec).date(), spec):
        key = month_key(year, month)
        if not agent_tab.get(key, "recap_sent_at"):
            continue
        try:
            found = find_month(reader, spec, year, month)
        except MissingTab:
            continue
        if found is not None and is_empty(found.paid):
            out.append(key)
    return out


# --- creating a tab ---------------------------------------------------------------------------

def _carried_rate(reader: Reader, spec: Spec, year: int):
    """December's rate from the previous year's tab, when that tab exists in this layout."""
    if year - 1 < spec.start_date.year:
        return None
    tab = spec.tab_for(year - 1)
    try:
        grid = reader.grid(tab)
        cols = header_row(grid, layout.MONTH_HEADERS, tab)
    except SheetError:
        return None
    at = month_rows(grid, cols).get((year - 1, 12), [])
    rate = cell(grid, at[0], cols["rate"]) if len(at) == 1 else None
    usable = isinstance(rate, (int, float)) and not isinstance(rate, bool) and rate > 0
    return rate if usable else None


def create_tabs(result: Plan, spec: Spec, sheet: Sheet) -> list[str]:
    """Create the tabs a plan found missing, each in one request, and read each back.

    Only ever called with writes on. A tab is created ONCE; if what comes back is not what was
    written the pass fails, naming it — the tab is then left as it is, like any tab that exists.
    """
    reader = Reader(sheet)
    created = []
    for tab, year in result.create.items():
        if year is None:
            sheet.create_tab(tab, layout.agent_tab())
            header_row(sheet.values(tab), AGENT_HEADERS, tab)
        else:
            rows = layout.year_tab(year, spec.work_days, _carried_rate(reader, spec, year))
            sheet.create_tab(tab, rows)
            problems = layout.year_tab_problems(sheet.values(tab), year, spec.work_days)
            if problems:
                raise SheetError(
                    f"tab {tab!r} was created but does not read back as written: "
                    f"{'; '.join(problems)}. It is not repaired: delete the tab and it is "
                    "created again")
        created.append(tab)
        logger.info("created tab %s", tab)
    return created


# --- performing a plan ------------------------------------------------------------------------

def carry_out(result: Plan, spec: Spec, *, sheet: Sheet, agent: Agent) -> Plan:
    """Perform a plan: the hours ask, then each recap that is due, then the pay question,
    then — last — the reset of a topic whose instance is finished. Raises on the first failure.

    A `blocked` recap is not sent and not recorded; the caller fails the pass with
    `Plan.blocked` AFTER this returns, so an empty rate never stops the ask.

    Each record is written only AFTER its act returned. `agent.notify` raises on refusal, so a
    failed POST leaves no `asked_at`, no `recap_sent_at` and no reset row, and the next pass
    tries again.
    """
    if result.create:
        # The plan was drawn against tabs that do not exist. Acting on it would ask about a
        # sheet nobody can fill in, and `asked_at` would have nowhere to go.
        raise RuntimeError(f"tab(s) {', '.join(repr(t) for t in result.create)} do not exist; "
                           "create them and plan again")
    stamp = result.now.astimezone(spec.tz).isoformat(timespec="seconds")
    if result.ask:
        agent.notify(route=spec.routes.hours, body=result.ask_body())
        result.asked = True
        for day in result.ask:
            result.agent_tab.record(sheet, day.isoformat(), "asked_at", stamp)
        result.last_asked = result.now
        logger.info("asked about %s", result.ask_body()["dates"])

    for recap in result.recap_due:
        agent.notify(route=spec.routes.recap, body=recap.body())
        result.agent_tab.record(sheet, recap.month, "recap_sent_at", stamp)
        recap.state, recap.sent_at = RECAP_SENT, stamp
        result.recaps_sent.append(recap.month)
        logger.info("sent the %s recap", recap.month)

    if result.pay_ask:
        agent.notify(route=spec.routes.pay_ask, body=result.pay_body())
        result.pay_asked = True
        for recap in result.pay_ask:
            result.agent_tab.record(sheet, recap.month, "asked_at", stamp)
        logger.info("asked about the payment for %s",
                    ", ".join(recap.month for recap in result.pay_ask))

    # Last, and never beside a message to the same topic (`plan` saw to that; checked again
    # here because a reset after a question would wipe the question).
    if result.hours_reset and spec.routes.hours_reset and not result.asked:
        agent.notify(route=spec.routes.hours_reset,
                     body=result.reset_body(EVENT_HOURS_COMPLETE))
        result.hours_reset_posted = True
        result.agent_tab.record(sheet, RESET_HOURS, RESET_COLUMN, stamp)
        logger.info("posted the hours topic's session reset")
    if (result.pay_reset and spec.routes.pay_reset
            and not result.recaps_sent and not result.pay_asked):
        agent.notify(route=spec.routes.pay_reset,
                     body=result.reset_body(EVENT_PAYMENT_COMPLETE))
        result.pay_reset_posted = True
        result.agent_tab.record(sheet, RESET_PAY, RESET_COLUMN, stamp)
        logger.info("posted the pay topic's session reset")
    return result
