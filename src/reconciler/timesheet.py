"""Cleaning hours: the calendar says which days were worked, the sheet says which have hours.

The rule, as a desired state (task `cleaning-hours-timesheet`):

    expected    = the work days inside the backfill window that have passed, plus today once it
                  is past `askAfterHour`
    outstanding = the expected days whose hours cell is empty        (`0` is a value)
    ask         = tell the agent once per evening, naming ALL outstanding days
    recap       = once a month, when the month that ended is complete or its gaps have aged out

**The sheet is the only state.** There is no stored reply: a day is outstanding until its cell
has a value, so a hand-typed number simply answers it and a cleared cell is asked about again.
The one thing this tier remembers is in the `_agent` tab — when it last asked, and that a
month's recap went out — and both are only ever used to NOT repeat something.

**By header text, never by position.** A column is found by the text above it, a tab by its
name, a date by its value. A header that is not there is an error that names it; nothing here
ever falls back to "column B".

**Dates are compared as dates.** The sheet is read unformatted, so a date cell arrives as a
serial number (days since 1899-12-30) whatever locale or display format the owner chose.

`plan()` reads and decides and performs nothing — it is what a dry run prints. `carry_out()`
performs a plan in the one order that is safe: the ask, then its `asked_at`; the mail, then its
`recap_sent_at`. A record written before its act would mint "the owner was told" for a message
nobody received (ADR 0012's trip-wire 7).
"""

from __future__ import annotations

import html
import logging
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

logger = logging.getLogger("reconciler.timesheet")

AGENT_TAB = "_agent"
AGENT_HEADERS = {"key": "key", "asked_at": "asked_at", "recap_sent_at": "recap_sent_at"}

# Day 0 of a spreadsheet serial date. Not 1900-01-01: Sheets keeps Lotus 1-2-3's convention.
SERIAL_EPOCH = date(1899, 12, 30)

WEEKDAYS = {"Mon": 0, "Tue": 1, "Wed": 2, "Thu": 3, "Fri": 4, "Sat": 5, "Sun": 6}
ENGLISH_MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August",
                  "September", "October", "November", "December"]

EVENT_OUTSTANDING = "hours_outstanding"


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


class Agent(Protocol):
    def notify(self, *, route: str, body: dict) -> None:
        ...


class Mailer(Protocol):
    def send(self, *, subject: str, html: str, text: str) -> None:
        ...


# --- the spec ---------------------------------------------------------------------------------

@dataclass(frozen=True)
class Spec:
    """`CleaningTimesheet.spec`, parsed once. The CRD is the schema; this only refuses what a
    hand-written YAML could still get wrong where no API server has checked it (the MCP tool
    reads the same object from a file)."""

    name: str
    tab_pattern: str
    date_header: str
    hours_header: str
    summary_tab: str
    summary_month: str
    summary_hours: str
    summary_amount: str
    month_names: tuple[str, ...]
    work_days: frozenset[int]
    ask_after_hour: int
    timezone: str
    backfill_days: int
    agent_route: str

    @classmethod
    def from_dict(cls, spec: dict, *, name: str) -> Spec:
        try:
            headers, summary = spec["headers"], spec["summary"]
            days = spec.get("workDays", ["Mon", "Tue"])
            unknown = [d for d in days if d not in WEEKDAYS]
            if unknown or not days:
                raise ValueError(f"workDays must be a non-empty list of {sorted(WEEKDAYS)}, "
                                 f"got {days!r}")
            names = tuple(summary.get("monthNames") or ENGLISH_MONTHS)
            if len(names) != 12:
                raise ValueError("summary.monthNames must list exactly 12 names")
            hour = int(spec.get("askAfterHour", 18))
            if not 0 <= hour <= 23:
                raise ValueError("askAfterHour must be 0..23")
            backfill = int(spec.get("backfillDays", 14))
            if backfill < 1:
                raise ValueError("backfillDays must be at least 1")
            parsed = cls(
                name=name,
                tab_pattern=spec["tabPattern"],
                date_header=headers["date"],
                hours_header=headers["hours"],
                summary_tab=summary["tab"],
                summary_month=summary["month"],
                summary_hours=summary["hours"],
                summary_amount=summary["amount"],
                month_names=names,
                work_days=frozenset(WEEKDAYS[d] for d in days),
                ask_after_hour=hour,
                timezone=spec.get("timezone", "Europe/Zurich"),
                backfill_days=backfill,
                agent_route=spec.get("agentRoute", "cleaning-hours"),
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

    def summary_tab_for(self, year: int) -> str:
        return self.summary_tab.format(year=year)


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
    """The days that should have hours by `now`. A pure function of the clock and the spec."""
    start, today = window(now, spec)
    days = [start + timedelta(days=n) for n in range((today - start).days)]
    if asking_hour(now, spec):
        days.append(today)
    return [d for d in days if d.weekday() in spec.work_days]


def previous_month(today: date) -> tuple[int, int]:
    end = today.replace(day=1) - timedelta(days=1)
    return end.year, end.month


def month_key(year: int, month: int) -> str:
    return f"{year:04d}-{month:02d}"


def work_days_in(year: int, month: int, spec: Spec) -> list[date]:
    day, out = date(year, month, 1), []
    while day.month == month:
        if day.weekday() in spec.work_days:
            out.append(day)
        day += timedelta(days=1)
    return out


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


def header_row(grid: list[list], headers: dict[str, str], tab: str) -> tuple[int, dict[str, int]]:
    """Find the first row that holds every header text, and each one's column in it.

    Matched on the text (case and surrounding space ignored), so a moved column is still found.
    Raises `SheetError` naming whatever is not there — never a guess.
    """
    wanted = {label: _norm(text) for label, text in headers.items()}
    for index, row in enumerate(grid):
        normed = [_norm(v) for v in row]
        if not all(text in normed for text in wanted.values()):
            continue
        for label, text in wanted.items():
            if normed.count(text) > 1:
                raise SheetError(f"header {headers[label]!r} appears {normed.count(text)} times "
                                 f"in row {index + 1} of tab {tab!r}")
        return index, {label: normed.index(text) for label, text in wanted.items()}

    everywhere = {_norm(v) for row in grid for v in row}
    absent = [headers[label] for label, text in wanted.items() if text not in everywhere]
    if absent:
        raise SheetError(f"header {', '.join(repr(a) for a in absent)} not found in tab {tab!r}")
    raise SheetError(f"headers {', '.join(repr(h) for h in headers.values())} are never in the "
                     f"same row of tab {tab!r}")


@dataclass(frozen=True)
class Cell:
    """Where a day's hours live, and what is there now."""

    tab: str
    row: int
    col: int
    value: object

    @property
    def answered(self) -> bool:
        return not is_empty(self.value)


class Reader:
    """Reads tabs through the port, each at most once per pass."""

    def __init__(self, sheet: Sheet):
        self._sheet = sheet
        self._grids: dict[tuple[str, bool], list[list]] = {}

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
        top, cols = header_row(grid, {"date": spec.date_header, "hours": spec.hours_header}, tab)
        rows: dict[date, list[int]] = {}
        for index in range(top + 1, len(grid)):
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
            found[day] = (Cell(tab, at[0], cols["hours"], cell(grid, at[0], cols["hours"]))
                          if at else None)
    return found


# --- the `_agent` tab -------------------------------------------------------------------------

@dataclass
class AgentTab:
    """The tier's own bookkeeping: one row per date (`asked_at`), one per month
    (`recap_sent_at`). Read by header like everything else."""

    cols: dict[str, int]
    width: int
    rows: dict[str, int] = field(default_factory=dict)
    cells: dict[str, dict[str, object]] = field(default_factory=dict)

    @classmethod
    def read(cls, reader: Reader) -> AgentTab:
        grid = reader.grid(AGENT_TAB)
        top, cols = header_row(grid, AGENT_HEADERS, AGENT_TAB)
        tab = cls(cols=cols, width=max(len(grid[top]), max(cols.values()) + 1))
        for index in range(top + 1, len(grid)):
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


@dataclass
class Recap:
    """Where last month's recap stands."""

    month: str                                    # "2026-11"
    state: str                                    # sent | waiting | due
    sent_at: str | None = None
    # Unanswered days still inside the backfill window: the recap waits for them.
    waiting_on: list[date] = field(default_factory=list)
    # Unanswered days that aged out: the recap goes out and names them.
    unanswered: list[date] = field(default_factory=list)
    no_row: list[date] = field(default_factory=list)
    days: dict[date, object] = field(default_factory=dict)
    # Quoted from the summary row AS DISPLAYED. Never recomputed: money stays in one place.
    hours: str | None = None
    amount: str | None = None


@dataclass
class Plan:
    """What a pass found, and what it would do. Returned rather than performed."""

    timesheet: str
    now: datetime
    window_start: date
    today: date
    expected: list[date]
    asking: bool = False                          # past `askAfterHour`, local time
    # False when the sheet could not be read at all (a dry run with no credentials): only the
    # calendar half is filled in, and nothing below it is a claim about the sheet.
    observed: bool = True
    values: dict[date, object] = field(default_factory=dict)
    outstanding: list[date] = field(default_factory=list)
    missing_rows: list[date] = field(default_factory=list)
    # The dates one ask would name — every outstanding one — or empty when no ask is due.
    ask: list[date] = field(default_factory=list)
    recap: Recap | None = None
    last_asked: datetime | None = None
    asked: bool = False                           # set by `carry_out`
    recap_sent: bool = False                      # set by `carry_out`
    agent_tab: AgentTab | None = None

    def ask_body(self) -> dict:
        """Facts, never prose. `dates` is a comma-joined STRING: whether a webhook route's
        prompt template renders a list is unproven, and a string is safe either way."""
        return {"event": EVENT_OUTSTANDING, "timesheet": self.timesheet,
                "dates": ", ".join(d.isoformat() for d in self.ask), "count": len(self.ask)}


def calendar_only(now: datetime, spec: Spec) -> Plan:
    """The half of a plan that needs no sheet."""
    start, today = window(now, spec)
    return Plan(timesheet=spec.name, now=now, window_start=start, today=today,
                expected=expected(now, spec), asking=asking_hour(now, spec), observed=False)


def observe(reader: Reader, spec: Spec, now: datetime) -> Plan:
    """Expected days against the sheet. Shared by the controller and the MCP tool, so the two
    can never disagree about which days are expected or which are answered."""
    result = calendar_only(now, spec)
    result.observed = True
    for day, found in read_days(reader, spec, result.expected).items():
        if found is None:
            result.missing_rows.append(day)
        elif found.answered:
            result.values[day] = found.value
        else:
            result.outstanding.append(day)
    return result


def plan(now: datetime, spec: Spec, sheet: Sheet) -> Plan:
    """One pass, reads only."""
    reader = Reader(sheet)
    agent_tab = AgentTab.read(reader)
    result = observe(reader, spec, now)
    result.agent_tab = agent_tab
    tz = spec.tz

    asked = {key: when for key in agent_tab.rows
             if (when := _instant(agent_tab.get(key, "asked_at")))}
    result.last_asked = max(asked.values(), default=None)

    # Once per local day, and only in the evening: without the hour a day still outstanding at
    # midnight would be asked about again at 00:00.
    def asked_today(day: date) -> bool:
        when = asked.get(day.isoformat())
        return when is not None and when.astimezone(tz).date() == result.today

    if (result.outstanding and result.asking
            and not all(asked_today(d) for d in result.outstanding)):
        result.ask = list(result.outstanding)

    result.recap = _recap(reader, spec, agent_tab, result)
    return result


def _recap(reader: Reader, spec: Spec, agent_tab: AgentTab, current: Plan) -> Recap:
    year, month = previous_month(current.today)
    key = month_key(year, month)
    sent_at = agent_tab.get(key, "recap_sent_at")
    if sent_at:
        return Recap(month=key, state=RECAP_SENT, sent_at=sent_at)

    recap = Recap(month=key, state=RECAP_DUE)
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
    recap.hours, recap.amount = summary_row(reader, spec, year, month)
    return recap


def summary_row(reader: Reader, spec: Spec, year: int, month: int) -> tuple[str, str]:
    """The month's total hours and amount to wire, exactly as the sheet displays them.

    The row is found by its month cell: a real date inside that month, or text that is the
    month's name (`summary.monthNames`), optionally followed by the year, or `YYYY-MM`.
    """
    tab = spec.summary_tab_for(year)
    raw, shown = reader.grid(tab), reader.grid(tab, formatted=True)
    top, cols = header_row(raw, {"month": spec.summary_month, "hours": spec.summary_hours,
                                 "amount": spec.summary_amount}, tab)
    name = spec.month_names[month - 1].casefold()
    texts = {name, f"{name} {year}", month_key(year, month)}
    matches = []
    for index in range(top + 1, len(raw)):
        value = cell(raw, index, cols["month"])
        if isinstance(value, str):
            hit = _norm(value) in texts
        else:
            when = to_date(value)
            hit = when is not None and (when.year, when.month) == (year, month)
        if hit:
            matches.append(index)
    key = month_key(year, month)
    if not matches:
        raise SheetError(f"no summary row for {key} under {spec.summary_month!r} in tab {tab!r}")
    if len(matches) > 1:
        raise SheetError(f"{len(matches)} summary rows match {key} in tab {tab!r} "
                         f"(rows {', '.join(str(r + 1) for r in matches)})")
    hours = str(cell(shown, matches[0], cols["hours"])).strip()
    amount = str(cell(shown, matches[0], cols["amount"])).strip()
    if not hours or not amount:
        raise SheetError(f"the summary row for {key} in tab {tab!r} has an empty "
                         f"{spec.summary_hours if not hours else spec.summary_amount!r} cell")
    return hours, amount


# --- the recap mail ---------------------------------------------------------------------------

def _shown(value) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def recap_mail(recap: Recap) -> dict[str, str]:
    """`subject`, `text` and `html` for the mail port."""
    lines = [f"Cleaning hours for {recap.month}", "",
             f"Total hours: {recap.hours}",
             f"To wire:     {recap.amount}", ""]
    if recap.days:
        lines.append("Recorded:")
        lines += [f"  {d.isoformat()}  {_shown(v)}" for d, v in sorted(recap.days.items())]
    if recap.unanswered:
        lines += ["", "Never answered — no hours were recorded for:"]
        lines += [f"  {d.isoformat()}" for d in recap.unanswered]
    if recap.no_row:
        lines += ["", "No row in the sheet for:"]
        lines += [f"  {d.isoformat()}" for d in recap.no_row]
    lines += ["", "The total and the amount are quoted from the sheet's summary row; "
                  "the wire itself is yours."]
    text = "\n".join(lines)
    return {"subject": f"Cleaning hours {recap.month}: {recap.hours} h, {recap.amount}",
            "text": text,
            "html": f"<pre>{html.escape(text)}</pre>"}


# --- performing a plan ------------------------------------------------------------------------

def carry_out(result: Plan, spec: Spec, *, sheet: Sheet, agent: Agent, mailer: Mailer) -> Plan:
    """Perform a plan: the ask, then the recap. Raises on the first failure.

    Each record is written only AFTER its act returned. `agent.notify` and `mailer.send` raise
    on refusal, so a failed ask leaves no `asked_at` and a failed mail no `recap_sent_at`, and
    the next pass tries again.
    """
    stamp = result.now.astimezone(spec.tz).isoformat(timespec="seconds")
    if result.ask:
        agent.notify(route=spec.agent_route, body=result.ask_body())
        result.asked = True
        for day in result.ask:
            result.agent_tab.record(sheet, day.isoformat(), "asked_at", stamp)
        result.last_asked = result.now
        logger.info("asked about %s", result.ask_body()["dates"])

    recap = result.recap
    if recap is not None and recap.state == RECAP_DUE:
        mailer.send(**recap_mail(recap))
        result.recap_sent = True
        result.agent_tab.record(sheet, recap.month, "recap_sent_at", stamp)
        recap.state, recap.sent_at = RECAP_SENT, stamp
        logger.info("sent the %s recap", recap.month)
    return result
