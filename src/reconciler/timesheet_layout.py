"""The year tab's layout — the one place that says what is in which column.

The controller CREATES the tab (owner, 2026-12-28), so the header texts, the column order and
the formulas are constants here, used by the creator (`year_tab`), the reader
(`timesheet.py`) and the agent's tool. Nothing about the layout is configuration: there is
nothing for anyone to fill in and nothing that can drift between the code that writes a header
and the code that looks for it.

One tab per year, two tables side by side, headers in row 1:

    A           B     C       D        E   F              G             H      I        J
    date        day   hours   note         month          total hours   rate   amount   paid
    01/04/2027  Mon   4                    January 2027   8             10     80       02/03/2027
    01/05/2027  Tue   0       holiday      February 2027  12            10     120
    ...                                    Total          20                   200

(The figures are made up.)

- **The days** (A–D): one row per work-day date of the year. `date` is a real date, `day` a
  formula on it, `hours` and `note` start empty. Empty hours = not answered; `0` = did not come.
- **The months** (F–J): twelve rows. `month` is a real date (the 1st) shown as month and year;
  `total hours` sums `hours` BY DATE over whole columns, so there are no ranges to maintain and
  a row added by hand is counted; `rate` is typed once in the first row and each later row
  defaults to the one above, so a raise changes later months and not earlier ones; `amount` is
  `total hours × rate`. `paid` is the date the owner said the month was paid: empty when the
  tab is created (and formatted as a date, so a date written there reads as one), filled by
  the agent's payment tool or by hand. Empty = not paid. Nothing observes a bank.
- **`Total`** under the twelve: the year's hours and the year's amount. Its `month` cell is
  TEXT, which is how a reader tells it from a month row.

**Formulas are written only from here.** They are built from row numbers and nothing else — no
text from the owner or the agent is ever part of one.

This module imports nothing of the reconciler.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

# Day 0 of a spreadsheet serial date. Not 1900-01-01: Sheets keeps Lotus 1-2-3's convention.
SERIAL_EPOCH = date(1899, 12, 30)

# Header text by role. The reader finds columns by these texts in row 1, never by position.
DAY_HEADERS = {"date": "date", "hours": "hours", "note": "note"}
MONTH_HEADERS = {"month": "month", "total_hours": "total hours", "rate": "rate",
                 "amount": "amount", "paid": "paid"}
TOTAL_LABEL = "Total"

# Column order as created. Index = column, "" = the gap between the two tables.
COLUMNS = ["date", "day", "hours", "note", "", "month", "total hours", "rate", "amount",
           "paid"]
DATE, DAY, HOURS, NOTE, _GAP, MONTH, TOTAL_HOURS, RATE, AMOUNT, PAID = range(len(COLUMNS))

# How a `date` cell is displayed (owner, 2026-12-28: month first, locale United States). The
# cell itself is a serial number, so this is display only and nothing reads it.
DATE_PATTERN = "mm/dd/yyyy"
MONTH_PATTERN = "mmmm yyyy"

AGENT_TAB = "_agent"
AGENT_COLUMNS = ["key", "asked_at", "recap_sent_at"]

_LETTERS = "ABCDEFGHIJ"
_DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


@dataclass(frozen=True)
class Formula:
    """A cell written as a formula. Constructed only in this module."""

    text: str


@dataclass(frozen=True)
class DateValue:
    """A cell written as a real date: a serial number with a date format, so it is a date
    whatever the spreadsheet's locale makes of typed text."""

    day: date
    pattern: str = DATE_PATTERN


@dataclass(frozen=True)
class EmptyDate:
    """An empty cell that is already formatted as a date, so a serial number written into it
    later (raw) is displayed as one."""

    pattern: str = DATE_PATTERN


def serial(day: date) -> int:
    return (day - SERIAL_EPOCH).days


def work_dates(year: int, work_days) -> list[date]:
    """Every date of `year` that falls on one of `work_days` (0 = Monday), ascending."""
    day, out = date(year, 1, 1), []
    while day.year == year:
        if day.weekday() in work_days:
            out.append(day)
        day += timedelta(days=1)
    return out


def _ref(col: int, row: int) -> str:
    """A1 reference from a 0-based column and a 0-based row."""
    return f"{_LETTERS[col]}{row + 1}"


def _whole(col: int) -> str:
    return f"{_LETTERS[col]}:{_LETTERS[col]}"


def day_formula(row: int) -> Formula:
    # Spelled out rather than TEXT(…,"ddd"), which would follow the spreadsheet's locale.
    names = ",".join(f'"{name}"' for name in _DAY_NAMES)
    return Formula(f"=CHOOSE(WEEKDAY({_ref(DATE, row)},2),{names})")


def total_hours_formula(row: int) -> Formula:
    """The month's hours: every `hours` whose `date` is in [this 1st, next month's 1st)."""
    month = _ref(MONTH, row)
    return Formula(f'=SUMIFS({_whole(HOURS)},{_whole(DATE)},">="&{month},'
                   f'{_whole(DATE)},"<"&EDATE({month},1))')


def year_tab(year: int, work_days, rate=None) -> list[list]:
    """The whole tab as rows of cells to write: `str`, numbers, `DateValue`, `Formula`, or
    None for an empty cell. `rate` goes in January's rate cell when it is a number."""
    days = work_dates(year, work_days)
    height = max(len(days), 13) + 1
    rows: list[list] = [[None] * len(COLUMNS) for _ in range(height)]
    rows[0] = [text or None for text in COLUMNS]

    for index, day in enumerate(days, start=1):
        rows[index][DATE] = DateValue(day)
        rows[index][DAY] = day_formula(index)

    for month in range(1, 13):
        row = month                                  # January is row index 1
        rows[row][MONTH] = DateValue(date(year, month, 1), MONTH_PATTERN)
        rows[row][TOTAL_HOURS] = total_hours_formula(row)
        if month == 1:
            usable = isinstance(rate, (int, float)) and not isinstance(rate, bool) and rate > 0
            rows[row][RATE] = rate if usable else None
        else:
            rows[row][RATE] = Formula(f"={_ref(RATE, row - 1)}")
        rows[row][AMOUNT] = Formula(f"={_ref(TOTAL_HOURS, row)}*{_ref(RATE, row)}")
        rows[row][PAID] = EmptyDate()

    first, last = _ref(TOTAL_HOURS, 1), _ref(TOTAL_HOURS, 12)
    rows[13][MONTH] = TOTAL_LABEL
    rows[13][TOTAL_HOURS] = Formula(f"=SUM({first}:{last})")
    rows[13][AMOUNT] = Formula(f"=SUM({_ref(AMOUNT, 1)}:{_ref(AMOUNT, 12)})")
    return rows


def agent_tab() -> list[list]:
    """The bookkeeping tab: its header row and nothing else."""
    return [list(AGENT_COLUMNS)]


def as_blank_read(rows: list[list]) -> list[list]:
    """What an unformatted read of a just-created tab holds, as far as a plan needs it: dates
    as serial numbers, text as text, everything computed or empty as "". Used to show, in a dry
    run, what a pass would find in a tab that does not exist yet."""
    def one(value):
        if isinstance(value, DateValue):
            return serial(value.day)
        if isinstance(value, str):
            return value
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return value
        return ""
    return [[one(value) for value in row] for row in rows]


def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _at(grid: list[list], row: int, col: int):
    return grid[row][col] if row < len(grid) and col < len(grid[row]) else ""


def year_tab_problems(grid: list[list], year: int, work_days) -> list[str]:
    """Read a just-created year tab back (unformatted) and say what is not as written.

    The check that the spreadsheet's locale took the request the way it was meant: `date` and
    `month` are dates, the totals are numbers, and no formula came back as an error or as its
    own text. Empty when all is well.
    """
    problems: list[str] = []
    header = [str(v).strip() for v in (grid[0] if grid else [])]
    header += [""] * (len(COLUMNS) - len(header))
    if header[:len(COLUMNS)] != COLUMNS:
        problems.append(f"row 1 is {header[:len(COLUMNS)]!r}, not the headers")
        return problems

    days = work_dates(year, work_days)
    bad = [d.isoformat() for i, d in enumerate(days, start=1)
           if not _number(_at(grid, i, DATE)) or int(_at(grid, i, DATE)) != serial(d)]
    if bad:
        problems.append(f"{len(bad)} `date` cell(s) did not come back as the date written "
                        f"(first: {bad[0]}, read {_at(grid, days.index(date.fromisoformat(bad[0])) + 1, DATE)!r})")
    wrong_day = [i + 1 for i, d in enumerate(days, start=1)
                 if _at(grid, i, DAY) != _DAY_NAMES[d.weekday()]]
    if wrong_day:
        problems.append(f"{len(wrong_day)} `day` formula(s) did not compute "
                        f"(row {wrong_day[0]}: {_at(grid, wrong_day[0] - 1, DAY)!r})")
    for month in range(1, 13):
        value = _at(grid, month, MONTH)
        if not _number(value) or int(value) != serial(date(year, month, 1)):
            problems.append(f"`month` in row {month + 1} read {value!r}, not a date")
            break
    not_numbers = [row + 1 for row in range(1, 14) if not _number(_at(grid, row, TOTAL_HOURS))]
    if not_numbers:
        problems.append(f"`total hours` in row {not_numbers[0]} read "
                        f"{_at(grid, not_numbers[0] - 1, TOTAL_HOURS)!r}, not a number")
    if str(_at(grid, 13, MONTH)).strip() != TOTAL_LABEL:
        problems.append(f"the {TOTAL_LABEL!r} row is not in row 14")
    errors = [(row + 1, COLUMNS[col]) for row in range(1, 14) for col in (RATE, AMOUNT)
              if isinstance(_at(grid, row, col), str) and _at(grid, row, col).startswith(("#", "="))]
    if errors:
        problems.append(f"`{errors[0][1]}` in row {errors[0][0]} read "
                        f"{_at(grid, errors[0][0] - 1, COLUMNS.index(errors[0][1]))!r}")
    return problems
