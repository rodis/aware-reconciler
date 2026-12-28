"""Shared fakes for the cleaning-timesheet tests: a spreadsheet that is a dict of grids.

Every figure in these tests is invented. Nothing here comes from a real spreadsheet.
"""

from datetime import date, datetime
from zoneinfo import ZoneInfo

from reconciler import timesheet
from reconciler import timesheet_layout as layout

ZURICH = ZoneInfo("Europe/Zurich")

# `startDate` two months before the real object's, so the tests can use late-2026 and 2027
# dates freely — and no earlier: every ended month from `startDate` on is a month to recap.
SPEC = {
    "startDate": "2026-11-01",
    "tabPattern": "{year}",
    "workDays": ["Mon", "Tue"],
    "askAfterHour": 18,
    "timezone": "Europe/Zurich",
    "backfillDays": 14,
    "payAfterHour": 9,
    "routes": {"hours": "cleaning-hours", "recap": "cleaning-pay-recap",
               "payAsk": "cleaning-pay-ask"},
}


def spec(**changes) -> timesheet.Spec:
    return timesheet.Spec.from_dict({**SPEC, **changes}, name="home")


def zurich(y, m, d, hour=12, minute=0) -> datetime:
    return datetime(y, m, d, hour, minute, tzinfo=ZURICH)


def serial(day: date) -> int:
    return layout.serial(day)


def d(text: str) -> date:
    return date.fromisoformat(text)


def year_tab(hours: dict[str, object], months: dict[int, tuple] | None = None, *,
             notes: dict[str, str] | None = None, year: int | None = None,
             total: tuple | None = (0, 0), paid: dict[int, object] | None = None,
             paid_header: bool = True) -> list[list]:
    """A year tab in the real layout, as an unformatted read returns it.

    Only the dates given get a row (the reader must not need the others). The months table is
    always there: `months` is `{month: (total hours, rate, amount)}`, and a month not named
    reads `(0, 10, 0)`. `total=None` leaves the `Total` row out. `paid` is `{month: value}`
    for the `paid` cells; `paid_header=False` is a tab from before the column existed.
    """
    notes = notes or {}
    if year is None:
        year = d(next(iter(hours))).year if hours else 2026
    grid = [[""] * len(layout.COLUMNS) for _ in range(max(len(hours), 13) + 1)]
    grid[0] = list(layout.COLUMNS)
    for index, (day, value) in enumerate(hours.items(), start=1):
        grid[index][layout.DATE] = serial(d(day))
        grid[index][layout.DAY] = d(day).strftime("%a")
        grid[index][layout.HOURS] = value
        grid[index][layout.NOTE] = notes.get(day, "")
    for month in range(1, 13):
        hours_total, rate, amount = (months or {}).get(month, (0, 10, 0))
        grid[month][layout.MONTH] = serial(date(year, month, 1))
        grid[month][layout.TOTAL_HOURS] = hours_total
        grid[month][layout.RATE] = rate
        grid[month][layout.AMOUNT] = amount
        grid[month][layout.PAID] = (paid or {}).get(month, "")
    if total is not None:
        grid[13][layout.MONTH] = layout.TOTAL_LABEL
        grid[13][layout.TOTAL_HOURS], grid[13][layout.AMOUNT] = total
    if not paid_header:
        grid = [row[:layout.PAID] for row in grid]
    return grid


def agent_tab(rows: dict[str, tuple[str, str]] | None = None) -> list[list]:
    grid = [["key", "asked_at", "recap_sent_at"]]
    for key, (asked, recap) in (rows or {}).items():
        grid.append([key, asked, recap])
    return grid


def computed(rows: list[list]) -> list[list]:
    """What Sheets would hand back, unformatted, for rows written by `create_tab` — in a
    spreadsheet that took every date and formula as meant."""
    out = []
    for row in rows:
        read = []
        for col, value in enumerate(row):
            if isinstance(value, layout.DateValue):
                read.append(serial(value.day))
            elif isinstance(value, layout.EmptyDate):
                read.append("")
            elif isinstance(value, layout.Formula):
                if col == layout.DAY:
                    read.append(row[layout.DATE].day.strftime("%a"))
                elif col == layout.RATE:
                    read.append(out[-1][layout.RATE] if out else "")
                else:
                    read.append(0)
            else:
                read.append("" if value is None else value)
        out.append(read)
    return out


class FakeSheet:
    """A `timesheet.Sheet`. Records every write and applies none of them — except a created
    tab, which exists afterwards (reading it back is part of creating it)."""

    def __init__(self, tabs: dict[str, list[list]], formatted: dict[str, list[list]] | None = None,
                 read_back=computed):
        self.tabs = tabs
        self.formatted = formatted or {}
        self.read_back = read_back
        self.written: list[tuple] = []
        self.written_together: list[tuple] = []
        self.appended: list[tuple] = []
        self.created: list[tuple] = []
        self.reads: list[tuple] = []

    def values(self, tab, *, formatted=False):
        self.reads.append((tab, formatted))
        if tab not in self.tabs:
            raise timesheet.MissingTab(tab)
        if formatted:
            return self.formatted.get(tab) or [[str(v) for v in row] for row in self.tabs[tab]]
        return self.tabs[tab]

    def write_cell(self, tab, row, col, value):
        self.written.append((tab, row, col, value))

    def write_cells(self, tab, cells):
        self.written_together.append((tab, list(cells)))

    def append_row(self, tab, values):
        self.appended.append((tab, list(values)))

    def create_tab(self, tab, rows, *, header_rows=1):
        if tab in self.tabs:
            raise RuntimeError(f"a tab named {tab!r} already exists")
        self.created.append((tab, rows))
        self.tabs[tab] = self.read_back(rows)

    @property
    def untouched(self) -> bool:
        return not (self.written or self.written_together or self.appended or self.created)


class FakeAgent:
    def __init__(self, fail: bool = False):
        self.fail, self.calls = fail, []

    def notify(self, *, route, body):
        if self.fail:
            raise RuntimeError("the agent is unreachable: connection refused")
        self.calls.append((route, body))
