"""The year tab as the controller creates it: every work day, twelve months, one Total.

The layout is constants in one module, used by the creator, the reader and the tool — so these
tests also hold the three to each other: what `year_tab` writes is what the rule finds.
"""

import ast
import pathlib
from datetime import date

import pytest

from reconciler import timesheet
from reconciler import timesheet_layout as layout
from reconciler.timesheet_layout import DateValue, Formula
from timesheet_fakes import FakeSheet, agent_tab, computed, spec, zurich

ROOT = pathlib.Path(__file__).resolve().parents[1]
MON_TUE = frozenset({0, 1})


def column(rows, col, start=1, stop=None):
    return [row[col] for row in rows[start:stop]]


@pytest.mark.parametrize("year, days", [
    (2027, 104),          # 1 January is a Friday
    (2028, 104),          # a LEAP year; 1 January is a Saturday, 29 February a Tuesday
    (2029, 105),          # 1 January is a Monday — a work day, and the first row
    (2030, 105),          # 1 January is a Tuesday
])
def test_the_tab_has_every_work_day_of_the_year_and_no_other(year, days):
    rows = layout.year_tab(year, MON_TUE)
    dates = [cell.day for cell in column(rows, layout.DATE) if cell is not None]
    assert len(dates) == days
    assert dates == sorted(set(dates))                                  # ascending, no repeats
    assert all(day.year == year and day.weekday() in MON_TUE for day in dates)
    # None missing: every Monday and Tuesday of the year is one of them.
    every = [date.fromordinal(n) for n in range(date(year, 1, 1).toordinal(),
                                                date(year + 1, 1, 1).toordinal())]
    assert dates == [day for day in every if day.weekday() in MON_TUE]


def test_a_leap_years_29_february_is_there_when_it_is_a_work_day():
    dates = [c.day for c in column(layout.year_tab(2028, MON_TUE), layout.DATE) if c]
    assert date(2028, 2, 29) in dates                                   # a Tuesday
    assert date(2027, 2, 28) not in [c.day for c in
                                     column(layout.year_tab(2027, MON_TUE), layout.DATE) if c]


def test_a_year_whose_first_of_january_is_a_work_day_starts_with_it():
    rows = layout.year_tab(2029, MON_TUE)
    assert rows[1][layout.DATE] == DateValue(date(2029, 1, 1))
    assert rows[1][layout.DAY] == layout.day_formula(1)


def test_other_work_days_make_other_rows():
    rows = layout.year_tab(2027, frozenset({2}))                         # Wednesdays
    dates = [c.day for c in column(rows, layout.DATE) if c]
    assert len(dates) == 52 and {day.weekday() for day in dates} == {2}
    # Fewer days than months-table rows would still leave the months table whole.
    assert len(layout.year_tab(2027, frozenset())) == 14


def test_the_headers_are_row_1_in_the_documented_order():
    rows = layout.year_tab(2027, MON_TUE)
    assert rows[0] == ["date", "day", "hours", "note", None, "month", "total hours", "rate",
                       "amount", "paid"]
    assert [layout.COLUMNS[i] for i in (layout.DATE, layout.DAY, layout.HOURS, layout.NOTE,
                                        layout.MONTH, layout.TOTAL_HOURS, layout.RATE,
                                        layout.AMOUNT, layout.PAID)] == [
        "date", "day", "hours", "note", "month", "total hours", "rate", "amount", "paid"]
    assert set(layout.DAY_HEADERS.values()) | set(layout.MONTH_HEADERS.values()) < set(
        layout.COLUMNS)


def test_hours_and_notes_start_empty():
    rows = layout.year_tab(2027, MON_TUE)
    assert all(v is None for v in column(rows, layout.HOURS))
    assert all(v is None for v in column(rows, layout.NOTE))


def test_there_are_twelve_month_rows_and_a_total():
    rows = layout.year_tab(2027, MON_TUE)
    months = column(rows, layout.MONTH, 1, 13)
    assert months == [DateValue(date(2027, m, 1), "mmmm yyyy") for m in range(1, 13)]
    assert rows[13][layout.MONTH] == "Total"
    assert all(row[layout.MONTH] is None for row in rows[14:])

    assert rows[1][layout.TOTAL_HOURS] == Formula(
        '=SUMIFS(C:C,A:A,">="&F2,A:A,"<"&EDATE(F2,1))')
    assert rows[12][layout.TOTAL_HOURS] == Formula(
        '=SUMIFS(C:C,A:A,">="&F13,A:A,"<"&EDATE(F13,1))')
    assert rows[1][layout.AMOUNT] == Formula("=G2*H2")
    assert rows[13][layout.TOTAL_HOURS] == Formula("=SUM(G2:G13)")
    assert rows[13][layout.AMOUNT] == Formula("=SUM(I2:I13)")
    assert rows[13][layout.RATE] is None


def test_the_rate_is_typed_once_and_each_later_month_follows_the_one_above():
    rows = layout.year_tab(2027, MON_TUE)
    assert rows[1][layout.RATE] is None                                  # the owner's to type
    assert column(rows, layout.RATE, 2, 13) == [Formula(f"=H{r}") for r in range(2, 13)]
    assert layout.year_tab(2028, MON_TUE, rate=22.5)[1][layout.RATE] == 22.5
    # Only a positive number is ever carried in: never text, never a formula.
    for bad in ("=1+1", "20", True, 0, -3, None):
        assert layout.year_tab(2028, MON_TUE, rate=bad)[1][layout.RATE] is None


def test_dates_are_real_dates_with_an_explicit_display_format():
    """A serial number with a number format — not text for the spreadsheet's locale to parse —
    and the display format is ONE constant."""
    rows = layout.year_tab(2027, MON_TUE)
    assert rows[1][layout.DATE] == DateValue(date(2027, 1, 4), layout.DATE_PATTERN)
    assert layout.DATE_PATTERN == "mm/dd/yyyy" and layout.MONTH_PATTERN == "mmmm yyyy"
    source = (ROOT / "src/reconciler/timesheet_layout.py").read_text()
    assert source.count('"mm/dd/yyyy"') == 1 and source.count('"mmmm yyyy"') == 1
    assert layout.serial(date(2027, 1, 4)) == 46391
    assert layout.serial(date(1899, 12, 31)) == 1


def test_the_day_formula_does_not_depend_on_the_spreadsheets_language():
    assert layout.day_formula(1) == Formula(
        '=CHOOSE(WEEKDAY(A2,2),"Mon","Tue","Wed","Thu","Fri","Sat","Sun")')


def test_every_formula_is_built_from_row_numbers_only():
    """Structural: `Formula(...)` is constructed in the layout module and nowhere else, so no
    text from the owner or the agent can reach the one path that writes a formula."""
    for path in (ROOT / "src/reconciler").rglob("*.py"):
        calls = [n for n in ast.walk(ast.parse(path.read_text()))
                 if isinstance(n, ast.Call) and getattr(n.func, "id", getattr(n.func, "attr", ""))
                 == "Formula"]
        if path.name != "timesheet_layout.py":
            assert calls == [], f"{path.name} builds a Formula"
    for row in layout.year_tab(2027, MON_TUE, rate=20):
        for value in row:
            if isinstance(value, Formula):
                assert value.text.startswith("=")
                assert set(value.text) <= set('=ABCDEFGHISUMIFSCHOOSEWEEKDAYEDATE'
                                              '0123456789:,()"&<>*MonTueWedThuFriSatSun')


def test_the_layout_module_imports_nothing_of_the_reconciler():
    tree = ast.parse((ROOT / "src/reconciler/timesheet_layout.py").read_text())
    imported = [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
    imported += [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
    assert not any(name.startswith("reconciler") for name in imported)


# --- the creator, the reader and the check agree --------------------------------------------

def test_what_is_created_is_what_the_rule_reads():
    start = spec(startDate="2027-01-01")
    sheet = FakeSheet({"2027": computed(layout.year_tab(2027, start.work_days)),
                       "_agent": computed(layout.agent_tab())})
    plan = timesheet.plan(zurich(2027, 1, 12, 19), start, sheet)
    assert plan.create == {} and plan.missing_rows == []
    assert [day.isoformat() for day in plan.outstanding] == ["2027-01-04", "2027-01-05",
                                                             "2027-01-11", "2027-01-12"]
    grid = sheet.tabs["2027"]
    cols = timesheet.header_row(grid, layout.MONTH_HEADERS, "2027")
    assert sorted(timesheet.month_rows(grid, cols)) == [(2027, m) for m in range(1, 13)]
    assert timesheet.total_row(grid, cols) == 13
    assert timesheet.AGENT_HEADERS == {"key": "key", "asked_at": "asked_at",
                                       "recap_sent_at": "recap_sent_at"}


def test_a_blank_read_shows_every_day_unanswered():
    blank = layout.as_blank_read(layout.year_tab(2027, MON_TUE))
    assert blank[0][:4] == ["date", "day", "hours", "note"]
    assert blank[1][layout.DATE] == layout.serial(date(2027, 1, 4))
    assert blank[1][layout.HOURS] == "" and blank[13][layout.MONTH] == "Total"


def test_a_tab_read_back_as_written_has_no_problems():
    for year in (2027, 2028, 2029):
        assert layout.year_tab_problems(computed(layout.year_tab(year, MON_TUE)), year,
                                        MON_TUE) == []


def break_cell(row, col, value):
    def breaker(grid):
        grid[row][col] = value
        return grid
    return breaker


@pytest.mark.parametrize("breaker, said", [
    (break_cell(1, layout.DATE, "2027-01-04"), "`date` cell(s) did not come back as the date"),
    (break_cell(1, layout.DATE, "01/04/2027"), "`date` cell(s) did not come back as the date"),
    (break_cell(5, layout.DATE, 46000), "`date` cell(s) did not come back as the date"),
    (break_cell(1, layout.DAY, "#NAME?"), "`day` formula(s) did not compute"),
    (break_cell(1, layout.DAY, "lun"), "`day` formula(s) did not compute"),
    (break_cell(3, layout.MONTH, "March 2027"), "`month` in row 4 read 'March 2027'"),
    (break_cell(2, layout.TOTAL_HOURS, "#ERROR!"), "`total hours` in row 3 read '#ERROR!'"),
    (break_cell(13, layout.TOTAL_HOURS, ""), "`total hours` in row 14"),
    (break_cell(13, layout.MONTH, ""), "the 'Total' row is not in row 14"),
    (break_cell(2, layout.AMOUNT, "#VALUE!"), "`amount` in row 3 read '#VALUE!'"),
    (break_cell(2, layout.RATE, "=H2"), "`rate` in row 3 read '=H2'"),
    (break_cell(0, layout.HOURS, "ore"), "row 1 is"),
])
def test_the_read_back_names_what_did_not_come_back(breaker, said):
    grid = breaker(computed(layout.year_tab(2027, MON_TUE)))
    problems = layout.year_tab_problems(grid, 2027, MON_TUE)
    assert problems and any(said in problem for problem in problems), problems


def test_an_empty_or_short_read_back_is_a_problem_not_a_crash():
    assert layout.year_tab_problems([], 2027, MON_TUE)
    assert layout.year_tab_problems([list(layout.COLUMNS)], 2027, MON_TUE)
    assert agent_tab() == computed(layout.agent_tab())


def test_paid_is_the_tenth_column_empty_and_already_a_date_for_each_month_only():
    """The payment tool writes a serial number raw; the cell must already be a date for the
    owner to read it as one. Nothing is in it when the tab is created."""
    rows = layout.year_tab(2027, MON_TUE)
    assert layout.PAID == 9 and layout.MONTH_HEADERS["paid"] == "paid"
    paid = column(rows, layout.PAID)
    assert paid[:12] == [layout.EmptyDate(layout.DATE_PATTERN)] * 12
    assert all(value is None for value in paid[12:])          # `Total` and below: nothing
    # As a plan reads a tab that does not exist yet: empty, so every month is unpaid.
    blank = layout.as_blank_read(rows)
    assert all(row[layout.PAID] == "" for row in blank[1:])


def test_a_tab_read_back_without_the_paid_header_is_not_as_written():
    grid = layout.as_blank_read(layout.year_tab(2027, MON_TUE))
    grid[0][layout.PAID] = ""
    assert "not the headers" in layout.year_tab_problems(grid, 2027, MON_TUE)[0]
