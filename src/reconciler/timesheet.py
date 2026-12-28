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
tab, every day unanswered. `create_tabs()` creates them. `carry_out()` performs a plan in the one order that is safe: the ask, then its `asked_at`; the mail, then its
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

from reconciler import timesheet_layout as layout
from reconciler.timesheet_layout import SERIAL_EPOCH

logger = logging.getLogger("reconciler.timesheet")

AGENT_TAB = layout.AGENT_TAB
AGENT_HEADERS = {name: name for name in layout.AGENT_COLUMNS}

__all__ = ["SERIAL_EPOCH"]                        # re-exported: tests and fakes compute serials

WEEKDAYS = {"Mon": 0, "Tue": 1, "Wed": 2, "Thu": 3, "Fri": 4, "Sat": 5, "Sun": 6}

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

    def write_cells(self, tab: str, cells: list[tuple[int, int, object]]) -> None:
        ...

    def create_tab(self, tab: str, rows: list[list], *, header_rows: int = 1) -> None:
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
    start_date: date
    tab_pattern: str
    work_days: frozenset[int]
    ask_after_hour: int
    timezone: str
    backfill_days: int
    agent_route: str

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


def previous_month(today: date) -> tuple[int, int]:
    end = today.replace(day=1) - timedelta(days=1)
    return end.year, end.month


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
    """The tier's own bookkeeping: one row per date (`asked_at`), one per month
    (`recap_sent_at`). Read by header like everything else."""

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
    # Quoted from the month's row AS DISPLAYED. Never recomputed: money stays in one place.
    hours: str | None = None
    rate: str | None = None
    amount: str | None = None
    # December only: the `Total` row — the year's hours and the year's amount, as displayed.
    year: int | None = None
    year_hours: str | None = None
    year_amount: str | None = None
    # Why a `blocked` recap cannot go out. The pass fails with this.
    problem: str | None = None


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
    for year in tab_years(now, spec):
        tab = spec.tab_for(year)
        try:
            reader.grid(tab)
        except MissingTab:
            create[tab] = year
            reader.pretend(tab, layout.as_blank_read(layout.year_tab(year, spec.work_days)))
    try:
        reader.grid(AGENT_TAB)
    except MissingTab:
        create[AGENT_TAB] = None
        reader.pretend(AGENT_TAB, layout.as_blank_read(layout.agent_tab()))

    agent_tab = AgentTab.read(reader)
    result = observe(reader, spec, now)
    result.agent_tab, result.create = agent_tab, create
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


def _recap(reader: Reader, spec: Spec, agent_tab: AgentTab, current: Plan) -> Recap | None:
    year, month = previous_month(current.today)
    if (year, month) < (spec.start_date.year, spec.start_date.month):
        return None                               # that month is before the service began
    key = month_key(year, month)
    sent_at = agent_tab.get(key, "recap_sent_at")
    if sent_at:
        return Recap(month=key, state=RECAP_SENT, sent_at=sent_at)

    tab = spec.tab_for(year)
    try:
        reader.grid(tab)
    except MissingTab:
        return Recap(month=key, state=RECAP_NO_TAB, problem=f"tab {tab!r} does not exist")
    if tab in reader.pretended:
        return Recap(month=key, state=RECAP_NO_TAB, problem=f"tab {tab!r} does not exist yet")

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
    try:
        month_figures(reader, spec, year, month, recap)
    except RateMissing as exc:
        recap.state, recap.problem = RECAP_BLOCKED, str(exc)
    return recap


class RateMissing(SheetError):
    """The month's `rate` cell is empty: an amount of 0 must not be mailed as what to wire."""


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


def month_figures(reader: Reader, spec: Spec, year: int, month: int, recap: Recap) -> None:
    """Fill a recap with the month's total hours, rate and amount — and in December the year's
    — exactly as the sheet displays them. Raises `RateMissing` when the rate is empty."""
    tab = spec.tab_for(year)
    raw, shown = reader.grid(tab), reader.grid(tab, formatted=True)
    cols = header_row(raw, layout.MONTH_HEADERS, tab)
    key = month_key(year, month)
    at = month_rows(raw, cols).get((year, month), [])
    if not at:
        raise SheetError(f"no row for {key} under {layout.MONTH_HEADERS['month']!r} in "
                         f"tab {tab!r}")
    if len(at) > 1:
        raise SheetError(f"{len(at)} rows for {key} under {layout.MONTH_HEADERS['month']!r} in "
                         f"tab {tab!r} (rows {', '.join(str(r + 1) for r in at)})")
    row = at[0]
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

    recap.hours, recap.rate, recap.amount = (quoted(row, "total_hours"), quoted(row, "rate"),
                                             quoted(row, "amount"))
    if month == 12:
        total = total_row(raw, cols)
        if total is None:
            raise SheetError(f"no single {layout.TOTAL_LABEL!r} row under "
                             f"{layout.MONTH_HEADERS['month']!r} in tab {tab!r}")
        recap.year = year
        recap.year_hours, recap.year_amount = quoted(total, "total_hours"), quoted(total, "amount")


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


# --- the recap mail ---------------------------------------------------------------------------

def _shown(value) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def recap_mail(recap: Recap) -> dict[str, str]:
    """`subject`, `text` and `html` for the mail port."""
    lines = [f"Cleaning hours for {recap.month}", "",
             f"Total hours: {recap.hours}",
             f"Rate:        {recap.rate}",
             f"To wire:     {recap.amount}", ""]
    if recap.year is not None:
        lines += [f"The year {recap.year}",
                  f"Total hours: {recap.year_hours}",
                  f"Total paid:  {recap.year_amount}", ""]
    if recap.days:
        lines.append("Recorded:")
        lines += [f"  {d.isoformat()}  {_shown(v)}" for d, v in sorted(recap.days.items())]
    if recap.unanswered:
        lines += ["", "Never answered — no hours were recorded for:"]
        lines += [f"  {d.isoformat()}" for d in recap.unanswered]
    if recap.no_row:
        lines += ["", "No row in the sheet for:"]
        lines += [f"  {d.isoformat()}" for d in recap.no_row]
    lines += ["", "Every figure is quoted from the sheet as it displays it; "
                  "the wire itself is yours."]
    text = "\n".join(lines)
    return {"subject": f"Cleaning hours {recap.month}: {recap.hours} h, {recap.amount}",
            "text": text,
            "html": f"<pre>{html.escape(text)}</pre>"}


# --- performing a plan ------------------------------------------------------------------------

def carry_out(result: Plan, spec: Spec, *, sheet: Sheet, agent: Agent, mailer: Mailer) -> Plan:
    """Perform a plan: the ask, then the recap. Raises on the first failure.

    A `blocked` recap is not sent and not recorded; the caller fails the pass with its
    `problem` AFTER this returns, so an empty rate never stops the ask.

    Each record is written only AFTER its act returned. `agent.notify` and `mailer.send` raise
    on refusal, so a failed ask leaves no `asked_at` and a failed mail no `recap_sent_at`, and
    the next pass tries again.
    """
    if result.create:
        # The plan was drawn against tabs that do not exist. Acting on it would ask about a
        # sheet nobody can fill in, and `asked_at` would have nowhere to go.
        raise RuntimeError(f"tab(s) {', '.join(repr(t) for t in result.create)} do not exist; "
                           "create them and plan again")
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
