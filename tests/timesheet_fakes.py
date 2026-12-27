"""Shared fakes for the cleaning-timesheet tests: a spreadsheet that is a dict of grids."""

from datetime import date, datetime
from zoneinfo import ZoneInfo

from reconciler import timesheet

ZURICH = ZoneInfo("Europe/Zurich")

SPEC = {
    "tabPattern": "{year}",
    "headers": {"date": "Data", "hours": "Ore"},
    "summary": {"tab": "{year}", "month": "Mese", "hours": "Totale ore", "amount": "Da pagare",
                "monthNames": ["Gennaio", "Febbraio", "Marzo", "Aprile", "Maggio", "Giugno",
                               "Luglio", "Agosto", "Settembre", "Ottobre", "Novembre",
                               "Dicembre"]},
    "workDays": ["Mon", "Tue"],
    "askAfterHour": 18,
    "timezone": "Europe/Zurich",
    "backfillDays": 14,
    "agentRoute": "cleaning-hours",
}


def spec(**changes) -> timesheet.Spec:
    return timesheet.Spec.from_dict({**SPEC, **changes}, name="home")


def zurich(y, m, d, hour=12, minute=0) -> datetime:
    return datetime(y, m, d, hour, minute, tzinfo=ZURICH)


def serial(day: date) -> int:
    return (day - timesheet.SERIAL_EPOCH).days


def d(text: str) -> date:
    return date.fromisoformat(text)


def year_tab(hours: dict[str, object], summary: list[list] | None = None) -> list[list]:
    """A per-year tab: a title row, the header row, one row per date; then the summary table.

    The date column is B and hours is D, with a notes column between, so nothing passes by
    assuming A and B.
    """
    grid = [["Pulizie"], ["", "Data", "Note", "Ore"]]
    for day, value in hours.items():
        grid.append(["", serial(d(day)), "", value])
    if summary is not None:
        grid += [[], ["Mese", "Totale ore", "Da pagare"], *summary]
    return grid


def agent_tab(rows: dict[str, tuple[str, str]] | None = None) -> list[list]:
    grid = [["key", "asked_at", "recap_sent_at"]]
    for key, (asked, recap) in (rows or {}).items():
        grid.append([key, asked, recap])
    return grid


class FakeSheet:
    """A `timesheet.Sheet`. Records every write, and applies none of them unless told to."""

    def __init__(self, tabs: dict[str, list[list]], formatted: dict[str, list[list]] | None = None):
        self.tabs = tabs
        self.formatted = formatted or {}
        self.written: list[tuple] = []
        self.appended: list[tuple] = []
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

    def append_row(self, tab, values):
        self.appended.append((tab, list(values)))


class FakeAgent:
    def __init__(self, fail: bool = False):
        self.fail, self.calls = fail, []

    def notify(self, *, route, body):
        if self.fail:
            raise RuntimeError("the agent is unreachable: connection refused")
        self.calls.append((route, body))


class FakeMailer:
    def __init__(self, fail: bool = False):
        self.fail, self.sent = fail, []

    def send(self, *, subject, html, text):
        if self.fail:
            raise RuntimeError("mail relay unreachable")
        self.sent.append({"subject": subject, "html": html, "text": text})
