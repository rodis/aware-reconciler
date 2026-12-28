"""The cleaning-hours rule: the calendar, the sheet read by header, the ask and the recap.

No kopf, no cluster, no network — the sheet is a dict of grids (`timesheet_fakes.FakeSheet`).
The dates are real calendar ones: 2026-12-21 is a Monday, 2026-11-30 is a Monday (a month that
ENDS on a work day, which is the case the recap was moved to the 1st for), and Zurich's clocks
change on 2026-03-29 and 2026-10-25. Every hour, rate and amount is invented.
"""

from datetime import UTC, date, datetime

import pytest

from reconciler import timesheet
from reconciler import timesheet_layout as layout
from timesheet_fakes import (
    SPEC,
    FakeAgent,
    FakeSheet,
    agent_tab,
    d,
    serial,
    spec,
    year_tab,
    zurich,
)

DEC = {"2026-12-14": 3, "2026-12-15": 3.5, "2026-12-21": "", "2026-12-22": ""}
NOV = {"2026-11-02": 3, "2026-11-03": 3, "2026-11-09": 3, "2026-11-10": 0, "2026-11-16": 3,
       "2026-11-17": 3, "2026-11-23": 3, "2026-11-24": 3, "2026-11-30": 4}
MONTHS = {11: (25, 25, 625), 12: (6.5, 25, 162.5)}
RECAP_DONE = {"2026-11": ("", "2026-12-01T09:10:00+01:00")}
# November marked paid on 2026-12-03, so the tests about hours are not also about pay.
NOV_PAID = {11: serial(d("2026-12-03"))}


def sheet_2026(hours, agent=None, months=MONTHS, paid=NOV_PAID, **more):
    return FakeSheet({"2026": year_tab(hours, months, paid=paid, **more),
                      "_agent": agent_tab(agent)})


# --- the calendar ---------------------------------------------------------------------------

def test_expected_is_the_work_days_in_the_window_that_have_passed():
    days = timesheet.expected(zurich(2026, 12, 27), spec())
    assert days == [d("2026-12-14"), d("2026-12-15"), d("2026-12-21"), d("2026-12-22")]
    assert timesheet.window(zurich(2026, 12, 27), spec()) == (d("2026-12-13"), d("2026-12-27"))


def test_today_is_expected_only_once_past_the_asking_hour():
    assert d("2026-12-21") not in timesheet.expected(zurich(2026, 12, 21, 17, 59), spec())
    assert d("2026-12-21") in timesheet.expected(zurich(2026, 12, 21, 18, 0), spec())


@pytest.mark.parametrize("utc, is_expected", [
    # Monday 2026-03-23, winter time (UTC+1): 18:00 Zurich is 17:00 UTC.
    (datetime(2026, 3, 23, 16, 59, tzinfo=UTC), False),
    (datetime(2026, 3, 23, 17, 0, tzinfo=UTC), True),
    # Monday 2026-03-30, the day after the clocks went FORWARD (UTC+2): 18:00 is 16:00 UTC.
    (datetime(2026, 3, 30, 15, 59, tzinfo=UTC), False),
    (datetime(2026, 3, 30, 16, 0, tzinfo=UTC), True),
    # Monday 2026-10-19, still summer time: 16:00 UTC.
    (datetime(2026, 10, 19, 15, 59, tzinfo=UTC), False),
    (datetime(2026, 10, 19, 16, 0, tzinfo=UTC), True),
    # Monday 2026-10-26, the day after the clocks went BACK: 17:00 UTC again.
    (datetime(2026, 10, 26, 16, 59, tzinfo=UTC), False),
    (datetime(2026, 10, 26, 17, 0, tzinfo=UTC), True),
])
def test_the_asking_hour_is_wall_clock_across_dst_in_both_directions(utc, is_expected):
    all_year = spec(startDate="2026-01-01")
    today = utc.astimezone(all_year.tz).date()
    assert (today in timesheet.expected(utc, all_year)) is is_expected
    assert timesheet.asking_hour(utc, all_year) is is_expected


def test_the_local_date_not_the_utc_date_decides_what_today_is():
    # 23:30 UTC on Sunday is already 00:30 Monday in Zurich: Monday is today, and not yet due.
    now = datetime(2026, 12, 20, 23, 30, tzinfo=UTC)
    assert timesheet.window(now, spec())[1] == d("2026-12-21")
    assert d("2026-12-21") not in timesheet.expected(now, spec())


def test_a_naive_clock_is_refused():
    with pytest.raises(ValueError):
        timesheet.expected(datetime(2026, 12, 27, 12), spec())


def test_a_spec_must_say_when_it_starts_and_name_a_tab_per_year():
    with pytest.raises(ValueError, match="startDate"):
        timesheet.Spec.from_dict({"tabPattern": "{year}"}, name="home")
    with pytest.raises(ValueError, match="startDate must be YYYY-MM-DD"):
        spec(startDate="January 2027")
    with pytest.raises(ValueError, match="tabPattern"):
        timesheet.Spec.from_dict({"startDate": "2027-01-01"}, name="home")
    # One tab for every year would have next January find "its" tab full of last year's dates.
    with pytest.raises(ValueError, match=r"must contain \{year\}"):
        spec(tabPattern="Hours")
    with pytest.raises(ValueError, match="workDays"):
        spec(workDays=["Monday"])
    # YAML reads an unquoted date as a date; both spellings are the same spec.
    assert spec(startDate=d("2027-01-01")).start_date == spec(startDate="2027-01-01").start_date


def test_the_old_header_fields_are_gone_from_the_rule():
    fields = set(timesheet.Spec.__dataclass_fields__)
    assert fields == {"name", "start_date", "tab_pattern", "work_days", "ask_after_hour",
                      "timezone", "backfill_days", "routes", "pay_after_hour"}
    assert not hasattr(timesheet, "ENGLISH_MONTHS") and not hasattr(timesheet, "summary_row")


# --- nothing before startDate ---------------------------------------------------------------

START_2027 = {"startDate": "2027-01-01"}


def test_before_start_date_nothing_is_expected_and_the_sheet_is_not_touched():
    sheet = FakeSheet({})
    plan = timesheet.plan(zurich(2026, 12, 29, 19), spec(**START_2027), sheet)
    assert plan.not_started and plan.expected == [] and plan.outstanding == []
    assert plan.ask == [] and plan.recap is None and plan.create == {}
    assert sheet.reads == [] and sheet.untouched


def test_the_first_window_holds_no_day_before_start_date():
    """Tuesday 2027-01-05, evening. The window reaches back to 2026-12-22, but December's
    Mondays and Tuesdays are not the service's."""
    plan_spec = spec(**START_2027)
    assert timesheet.expected(zurich(2027, 1, 5, 19), plan_spec) == [d("2027-01-04"),
                                                                    d("2027-01-05")]
    assert timesheet.tab_years(zurich(2027, 1, 5, 19), plan_spec) == [2027]
    sheet = FakeSheet({"2027": year_tab({"2027-01-04": 4, "2027-01-05": ""}),
                       "_agent": agent_tab()})
    plan = timesheet.plan(zurich(2027, 1, 5, 19), plan_spec, sheet)
    assert plan.ask == [d("2027-01-05")]
    # No December 2026 recap, and the 2026 tab is never asked for.
    assert plan.recap is None
    assert "2026" not in {tab for tab, _ in sheet.reads}


def test_the_first_recap_is_the_first_month_of_the_service():
    hours = {"2027-01-04": 3, "2027-01-05": 3, "2027-01-11": 3, "2027-01-12": 3,
             "2027-01-18": 3, "2027-01-19": 3, "2027-01-25": 3, "2027-01-26": 3}
    sheet = FakeSheet({"2027": year_tab(hours, {1: (24, 10, 240)}), "_agent": agent_tab()})
    plan = timesheet.plan(zurich(2027, 2, 1, 9), spec(**START_2027), sheet)
    assert plan.recap.month == "2027-01" and plan.recap.state == timesheet.RECAP_DUE


def test_a_start_date_inside_a_month_recaps_only_the_days_from_it():
    hours = {"2026-11-16": 3, "2026-11-17": 3, "2026-11-23": 3, "2026-11-24": 3, "2026-11-30": 4}
    sheet = sheet_2026(hours)
    plan = timesheet.plan(zurich(2026, 12, 1, 9), spec(startDate="2026-11-15"), sheet)
    assert sorted(plan.recap.days) == [d(day) for day in hours]
    assert plan.recap.no_row == [] and plan.recap.unanswered == []


# --- reading by header ----------------------------------------------------------------------

def test_zero_is_an_answer_and_empty_is_outstanding():
    hours = {"2026-12-14": 0, "2026-12-15": 3.5, "2026-12-21": "", "2026-12-22": "  "}
    plan = timesheet.plan(zurich(2026, 12, 27), spec(), sheet_2026(hours, RECAP_DONE))
    assert plan.values == {d("2026-12-14"): 0, d("2026-12-15"): 3.5}
    assert plan.outstanding == [d("2026-12-21"), d("2026-12-22")]
    assert plan.missing_rows == []


def test_text_typed_into_the_hours_cell_counts_as_answered():
    hours = {**DEC, "2026-12-21": "sick", "2026-12-22": 2}
    plan = timesheet.plan(zurich(2026, 12, 27), spec(), sheet_2026(hours, RECAP_DONE))
    assert plan.outstanding == []


def test_notes_are_read_beside_the_hours_and_do_not_answer_a_day():
    notes = {"2026-12-15": "half day", "2026-12-22": "holiday"}
    plan = timesheet.plan(zurich(2026, 12, 27), spec(), sheet_2026(DEC, RECAP_DONE, notes=notes))
    assert plan.notes == {d("2026-12-15"): "half day", d("2026-12-22"): "holiday"}
    # A note without hours is still an unanswered day.
    assert d("2026-12-22") in plan.outstanding


def test_a_moved_column_is_still_found_by_its_header():
    # Hours moved to column A, date to column F, different capitals and stray spaces.
    grid = [["HOURS ", "", "", "note", "", " Date"]]
    for day, value in DEC.items():
        grid.append([value, "", "", "", "", serial(d(day))])
    sheet = FakeSheet({"2026": grid, "_agent": agent_tab(RECAP_DONE)})
    plan = timesheet.plan(zurich(2026, 12, 27), spec(), sheet)
    assert plan.values == {d("2026-12-14"): 3, d("2026-12-15"): 3.5}
    assert plan.outstanding == [d("2026-12-21"), d("2026-12-22")]


def test_headers_are_looked_for_in_row_1_only():
    grid = [["Cleaning"], ["date", "day", "hours", "note"], [serial(d("2026-12-21")), "", 3, ""]]
    sheet = FakeSheet({"2026": grid, "_agent": agent_tab()})
    with pytest.raises(timesheet.SheetError, match="not found in row 1 of tab '2026'"):
        timesheet.plan(zurich(2026, 12, 27), spec(), sheet)


def test_a_missing_header_is_an_error_that_names_it():
    grid = [["date", "day", "ore", "note"], [serial(d("2026-12-21")), "Mon", 3, ""]]
    sheet = FakeSheet({"2026": grid, "_agent": agent_tab()})
    with pytest.raises(timesheet.SheetError, match=r"header 'hours' not found in row 1 of "
                                                   r"tab '2026'"):
        timesheet.plan(zurich(2026, 12, 27), spec(), sheet)


def test_total_hours_is_not_mistaken_for_hours():
    grid = [["date", "day", "note", "", "month", "total hours"],
            [serial(d("2026-12-21")), "Mon", "", "", serial(d("2026-12-01")), 3]]
    sheet = FakeSheet({"2026": grid, "_agent": agent_tab()})
    with pytest.raises(timesheet.SheetError, match="header 'hours' not found"):
        timesheet.plan(zurich(2026, 12, 27), spec(), sheet)


def test_a_header_that_appears_twice_is_refused_rather_than_guessed():
    grid = [["date", "hours", "hours", "note"], [serial(d("2026-12-21")), 3, 4, ""]]
    sheet = FakeSheet({"2026": grid, "_agent": agent_tab()})
    with pytest.raises(timesheet.SheetError, match="appears 2 times"):
        timesheet.plan(zurich(2026, 12, 27), spec(), sheet)


def test_a_broken_agent_tab_is_an_error_and_is_not_repaired():
    sheet = FakeSheet({"2026": year_tab(DEC), "_agent": [["key", "asked_at"]]})
    with pytest.raises(timesheet.SheetError, match="'recap_sent_at' not found in row 1 of "
                                                   "tab '_agent'"):
        timesheet.plan(zurich(2026, 12, 27), spec(), sheet)
    assert sheet.untouched


def test_an_expected_date_with_no_row_is_reported_and_not_chased():
    hours = {k: v for k, v in DEC.items() if k != "2026-12-22"}
    plan = timesheet.plan(zurich(2026, 12, 27, 19), spec(), sheet_2026(hours, RECAP_DONE))
    assert plan.missing_rows == [d("2026-12-22")]
    assert plan.outstanding == [d("2026-12-21")]
    assert plan.ask == [d("2026-12-21")]


def test_a_hand_added_row_on_another_weekday_is_ignored_by_the_rule():
    """Wednesday 2026-12-23, added by the owner with no hours yet. The sheet's own totals will
    count it; the rule neither expects it nor asks about it."""
    hours = {**DEC, "2026-12-21": 3, "2026-12-22": 3, "2026-12-23": ""}
    plan = timesheet.plan(zurich(2026, 12, 27, 19), spec(), sheet_2026(hours, RECAP_DONE))
    assert d("2026-12-23") not in plan.expected
    assert plan.outstanding == [] and plan.ask == [] and plan.missing_rows == []
    answered = sheet_2026({**hours, "2026-12-23": 2}, RECAP_DONE)
    assert d("2026-12-23") not in timesheet.plan(zurich(2026, 12, 27, 19), spec(), answered).values


def test_two_rows_for_one_date_are_refused():
    hours = dict(DEC)
    grid = year_tab(hours)
    grid.append([serial(d("2026-12-21")), "Mon", 5, ""])
    sheet = FakeSheet({"2026": grid, "_agent": agent_tab()})
    with pytest.raises(timesheet.SheetError, match="2 rows for 2026-12-21"):
        timesheet.plan(zurich(2026, 12, 27), spec(), sheet)


def test_a_window_spanning_new_year_reads_both_year_tabs():
    sheet = FakeSheet({
        "2026": year_tab({"2026-12-22": 3, "2026-12-28": "", "2026-12-29": 3}),
        "2027": year_tab({"2027-01-04": 3, "2027-01-05": ""}),
        "_agent": agent_tab({"2026-12": ("", "2027-01-01T08:00:00+01:00")}),
    })
    plan = timesheet.plan(zurich(2027, 1, 5, 19), spec(), sheet)
    assert plan.expected == [d("2026-12-22"), d("2026-12-28"), d("2026-12-29"),
                             d("2027-01-04"), d("2027-01-05")]
    assert plan.outstanding == [d("2026-12-28"), d("2027-01-05")]
    assert {tab for tab, _ in sheet.reads} == {"_agent", "2026", "2027"}
    # One ask, naming a day from each year.
    assert plan.ask_body()["dates"] == "2026-12-28, 2027-01-05"


def test_serial_dates_and_iso_text_both_read_as_dates():
    assert timesheet.to_date(serial(d("2026-12-22"))) == d("2026-12-22")
    assert timesheet.to_date(float(serial(d("2026-12-22"))) + 0.75) == d("2026-12-22")
    assert timesheet.to_date("2026-12-22") == d("2026-12-22")
    assert timesheet.to_date("22/12/2026") is None
    assert timesheet.to_date(True) is None and timesheet.to_date("") is None


# --- the ask --------------------------------------------------------------------------------

def test_two_outstanding_days_are_one_ask_naming_both():
    sheet = sheet_2026(DEC, RECAP_DONE)
    agent = FakeAgent()
    plan = timesheet.plan(zurich(2026, 12, 27, 18, 5), spec(), sheet)
    timesheet.carry_out(plan, spec(), sheet=sheet, agent=agent)

    assert agent.calls == [("cleaning-hours", {
        "event": "hours_outstanding", "timesheet": "home",
        "dates": "2026-12-21, 2026-12-22", "count": 2})]
    # `dates` is a string, not a list: whether a route prompt renders a list is unproven.
    assert isinstance(agent.calls[0][1]["dates"], str)
    # Then, and only then, one `asked_at` per date — appended, since neither had a row.
    assert [row[0] for _, row in sheet.appended] == ["2026-12-21", "2026-12-22"]
    assert all(row[1] == "2026-12-27T18:05:00+01:00" and row[2] == "" for _, row in sheet.appended)
    assert sheet.written == [] and plan.asked


def test_asked_at_updates_the_existing_agent_row_in_its_own_column():
    yesterday = "2026-12-26T18:10:00+01:00"
    sheet = sheet_2026(DEC, {**RECAP_DONE, "2026-12-21": (yesterday, ""),
                             "2026-12-22": (yesterday, "")})
    timesheet.carry_out(timesheet.plan(zurich(2026, 12, 27, 18, 5), spec(), sheet), spec(),
                        sheet=sheet, agent=FakeAgent())
    # Rows 2 and 3 of `_agent` (0-based), column 1 (`asked_at`). No append: the keys exist.
    assert sheet.written == [("_agent", 2, 1, "2026-12-27T18:05:00+01:00"),
                             ("_agent", 3, 1, "2026-12-27T18:05:00+01:00")]
    assert sheet.appended == []


def test_already_asked_today_means_no_second_ask():
    today = "2026-12-27T18:05:00+01:00"
    sheet = sheet_2026(DEC, {**RECAP_DONE, "2026-12-21": (today, ""), "2026-12-22": (today, "")})
    plan = timesheet.plan(zurich(2026, 12, 27, 21, 0), spec(), sheet)
    assert plan.outstanding and plan.ask == []
    assert plan.last_asked == datetime.fromisoformat(today)


def test_a_newly_outstanding_day_reopens_the_ask_and_it_names_all_of_them():
    today = "2026-12-27T18:05:00+01:00"
    sheet = sheet_2026(DEC, {**RECAP_DONE, "2026-12-21": (today, "")})
    plan = timesheet.plan(zurich(2026, 12, 27, 21, 0), spec(), sheet)
    assert plan.ask == [d("2026-12-21"), d("2026-12-22")]


def test_yesterdays_ask_does_not_count_and_the_next_one_waits_for_the_evening():
    """Level-triggered: asked about the same Monday every evening until it is answered — but
    in the evening, not at 00:00 when the local date rolls over."""
    yesterday = "2026-12-26T18:05:00+01:00"
    asked = {**RECAP_DONE, "2026-12-21": (yesterday, ""), "2026-12-22": (yesterday, "")}
    assert timesheet.plan(zurich(2026, 12, 27, 0, 10), spec(), sheet_2026(DEC, asked)).ask == []
    assert timesheet.plan(zurich(2026, 12, 27, 18, 0), spec(), sheet_2026(DEC, asked)).ask


def test_a_failed_ask_writes_no_asked_at():
    sheet = sheet_2026(DEC, RECAP_DONE)
    plan = timesheet.plan(zurich(2026, 12, 27, 18, 5), spec(), sheet)
    with pytest.raises(RuntimeError, match="unreachable"):
        timesheet.carry_out(plan, spec(), sheet=sheet, agent=FakeAgent(fail=True))
    assert sheet.untouched and not plan.asked


def test_clearing_a_cell_makes_the_day_outstanding_again():
    answered = sheet_2026({**DEC, "2026-12-21": 3, "2026-12-22": 3}, RECAP_DONE)
    assert timesheet.plan(zurich(2026, 12, 27, 19), spec(), answered).outstanding == []
    cleared = sheet_2026({**DEC, "2026-12-21": 3, "2026-12-22": ""}, RECAP_DONE)
    assert timesheet.plan(zurich(2026, 12, 27, 19), spec(), cleared).ask == [d("2026-12-22")]


def test_planning_writes_nothing():
    sheet = sheet_2026({**NOV, **DEC})
    plan = timesheet.plan(zurich(2026, 12, 27, 19), spec(), sheet)
    assert plan.ask and plan.recap.state == timesheet.RECAP_DUE
    assert sheet.untouched


# --- the recap ------------------------------------------------------------------------------

def shown(grid, cells):
    """What the owner sees: `grid` as text, with the given `(row, col)` cells as displayed."""
    out = [[str(v) for v in row] for row in grid]
    for (row, col), text in cells.items():
        out[row][col] = text
    return out


NOV_ROW, DEC_ROW, TOTAL_ROW = 11, 12, 13
F, G, H, I, J = (layout.MONTH, layout.TOTAL_HOURS, layout.RATE,    # noqa: E741
                 layout.AMOUNT, layout.PAID)
FIRST = zurich(2026, 12, 1, 9)                    # 09:00 on the 1st: `payAfterHour`
SENT = {"2026-11": ("", "2026-12-01T09:00:00+01:00")}


def book(hours, agent=None, months=MONTHS, *, total=(31.5, 787.5), paid=None, cells=None,
         more=None):
    """The 2026 tab with its month cells displayed as the layout formats them."""
    grid = year_tab(hours, months, total=total, paid=paid, year=2026)
    names = {(m, F): date(2026, m, 1).strftime("%B %Y") for m in range(1, 13)}
    return FakeSheet({"2026": grid, "_agent": agent_tab(agent), **(more or {})},
                     formatted={"2026": shown(grid, {**names, **(cells or {})})})


class Refusing(FakeAgent):
    """An agent that refuses one route and takes the others."""

    def __init__(self, route):
        super().__init__()
        self.route = route

    def notify(self, *, route, body):
        if route == self.route:
            raise RuntimeError(f"the agent refused {route}: 502")
        super().notify(route=route, body=body)


def test_a_month_ending_on_a_work_day_waits_for_that_days_answer():
    sheet = book({**NOV, "2026-11-30": ""})
    agent = FakeAgent()
    # 09:00 on the 1st: Monday the 30th has not been answered and is still being chased.
    plan = timesheet.plan(FIRST, spec(), sheet)
    assert plan.recap.state == timesheet.RECAP_WAITING
    assert plan.recap.waiting_on == [d("2026-11-30")] and plan.recap_due == []
    timesheet.carry_out(plan, spec(), sheet=sheet, agent=agent)
    assert agent.calls == [] and sheet.untouched


def test_a_complete_month_is_recapped_once_with_the_sheets_displayed_strings_unchanged():
    sheet = book(NOV, cells={
        (NOV_ROW, G): "25.00", (NOV_ROW, H): "CHF 25.00", (NOV_ROW, I): "CHF 625.00",
        (TOTAL_ROW, G): "31.50", (TOTAL_ROW, I): "CHF 787.50"})
    agent = FakeAgent()
    plan = timesheet.plan(FIRST, spec(), sheet)
    assert plan.recap.state == timesheet.RECAP_DUE and plan.recap_due == [plan.recap]
    timesheet.carry_out(plan, spec(), sheet=sheet, agent=agent)

    # One POST, to the recap route. As displayed — decimals, currency and all; nothing
    # recomputed, and nothing that is not a string.
    assert agent.calls == [("cleaning-pay-recap", {
        "event": "month_recap", "month": "November 2026", "hours": "25.00",
        "rate": "CHF 25.00", "amount": "CHF 625.00", "unanswered": "none",
        "year_hours": "31.50", "year_amount": "CHF 787.50"})]
    assert all(isinstance(value, str) for value in agent.calls[0][1].values())
    # Recorded after the POST, on the month's own row; the owner's tab is not written.
    assert sheet.appended == [("_agent", ["2026-11", "", "2026-12-01T09:00:00+01:00"])]
    assert sheet.written == [] and sheet.written_together == []
    assert plan.recaps_sent == ["2026-11"] and plan.recap.state == timesheet.RECAP_SENT
    # The pay question is the NEXT pass's: this one planned before the recap had gone.
    assert plan.pay_ask == [] and not plan.pay_asked


def test_a_recap_field_is_never_missing_or_empty():
    """The route delivers its template as rendered: a missing field would reach the owner as
    a literal `{name}`."""
    sheet = book(NOV)
    plan = timesheet.plan(FIRST, spec(), sheet)
    body = plan.recap.body()
    assert set(body) == {"event", "month", "hours", "rate", "amount", "unanswered",
                         "year_hours", "year_amount"}
    assert all(isinstance(v, str) and v.strip() for v in body.values())


@pytest.mark.parametrize("hour, sent", [(0, False), (8, False), (9, True), (23, True)])
def test_nothing_about_pay_goes_out_before_pay_after_hour(hour, sent):
    sheet = book(NOV)
    agent = FakeAgent()
    plan = timesheet.plan(zurich(2026, 12, 2, hour, 30), spec(), sheet)
    assert plan.recap.state == timesheet.RECAP_DUE and plan.paying is sent
    timesheet.carry_out(plan, spec(), sheet=sheet, agent=agent)
    assert bool(agent.calls) is sent and bool(sheet.appended) is sent

    unpaid = book(NOV, SENT)
    plan = timesheet.plan(zurich(2026, 12, 2, hour, 30), spec(), unpaid)
    assert bool(plan.pay_ask) is sent and [r.month for r in plan.unpaid] == ["2026-11"]


def test_pay_after_hour_is_the_specs_and_defaults_to_nine():
    assert spec().pay_after_hour == 9
    assert timesheet.Spec.from_dict({"startDate": "2027-01-01", "tabPattern": "{year}"},
                                    name="home").pay_after_hour == 9
    late = spec(payAfterHour=11)
    assert timesheet.plan(zurich(2026, 12, 1, 10), late, book(NOV)).recap_due == []
    assert timesheet.plan(zurich(2026, 12, 1, 11), late, book(NOV)).recap_due
    with pytest.raises(ValueError, match="payAfterHour must be 0..23"):
        spec(payAfterHour=24)


def test_a_recorded_recap_is_never_sent_again():
    sheet = book(DEC, RECAP_DONE, paid=NOV_PAID)
    agent = FakeAgent()
    plan = timesheet.plan(zurich(2026, 12, 27), spec(), sheet)
    assert plan.recap.state == timesheet.RECAP_SENT and plan.recap_due == []
    assert plan.recap.sent_at == "2026-12-01T09:10:00+01:00"
    timesheet.carry_out(plan, spec(), sheet=sheet, agent=agent)
    assert agent.calls == [] and sheet.untouched
    # Sent and paid: its days are not gone through and nothing of it is quoted, so the tab
    # is not read a second time as displayed.
    assert ("2026", True) not in sheet.reads and plan.recap.amount is None


def test_unanswered_days_that_aged_out_let_the_recap_go_and_it_names_them():
    hours = {**NOV, "2026-11-30": "", **DEC}
    del hours["2026-11-24"]                       # and one day the sheet has no row for
    sheet = book(hours)
    agent = FakeAgent()
    # 2026-12-15: the window starts 2026-12-01, so the 30th is no longer chased.
    plan = timesheet.plan(zurich(2026, 12, 15, 9), spec(), sheet)
    assert d("2026-11-30") not in plan.expected
    assert plan.recap.state == timesheet.RECAP_DUE
    assert plan.recap.unanswered == [d("2026-11-30")] and plan.recap.no_row == [d("2026-11-24")]
    timesheet.carry_out(plan, spec(), sheet=sheet, agent=agent)
    assert agent.calls[0][1]["unanswered"] == "2026-11-24, 2026-11-30"


def test_a_failed_recap_post_records_nothing_so_the_next_pass_sends_it():
    sheet = book(NOV)
    plan = timesheet.plan(FIRST, spec(), sheet)
    with pytest.raises(RuntimeError, match="unreachable"):
        timesheet.carry_out(plan, spec(), sheet=sheet, agent=FakeAgent(fail=True))
    assert sheet.untouched and plan.recaps_sent == []
    assert timesheet.plan(zurich(2026, 12, 1, 9, 10), spec(), sheet).recap.state == "due"


def test_the_ask_is_recorded_before_the_recap_is_attempted():
    """Order within a pass: the hours ask, its `asked_at`, then the recap. A recap that fails
    must not lose the fact that the agent was told."""
    sheet = book({**NOV, **DEC})
    agent = Refusing("cleaning-pay-recap")
    plan = timesheet.plan(zurich(2026, 12, 27, 19), spec(), sheet)
    with pytest.raises(RuntimeError, match="refused cleaning-pay-recap"):
        timesheet.carry_out(plan, spec(), sheet=sheet, agent=agent)
    assert [route for route, _ in agent.calls] == ["cleaning-hours"]
    assert [row[0] for _, row in sheet.appended] == ["2026-12-21", "2026-12-22"]


def test_each_message_goes_to_its_own_route():
    routes = {"hours": "h", "recap": "r", "payAsk": "p"}
    custom = spec(routes=routes)
    assert (custom.routes.hours, custom.routes.recap, custom.routes.pay_ask) == ("h", "r", "p")
    agent = FakeAgent()
    sheet = book({**NOV, **DEC})
    timesheet.carry_out(timesheet.plan(zurich(2026, 12, 27, 19), custom, sheet), custom,
                        sheet=sheet, agent=agent)
    unpaid = book({**NOV, "2026-12-14": 3, "2026-12-15": 3, "2026-12-21": 1, "2026-12-22": 1},
                  SENT)
    timesheet.carry_out(timesheet.plan(zurich(2026, 12, 27, 19), custom, unpaid), custom,
                        sheet=unpaid, agent=agent)
    assert [(route, body["event"]) for route, body in agent.calls] == [
        ("h", "hours_outstanding"), ("r", "month_recap"), ("p", "payment_outstanding")]


def test_routes_default_one_by_one_and_agent_route_is_refused_not_ignored():
    bare = timesheet.Spec.from_dict({"startDate": "2027-01-01", "tabPattern": "{year}"},
                                    name="home")
    assert bare.routes == timesheet.Routes("cleaning-hours", "cleaning-pay-recap",
                                           "cleaning-pay-ask")
    assert spec(routes={"recap": "other"}).routes == timesheet.Routes(
        "cleaning-hours", "other", "cleaning-pay-ask")
    with pytest.raises(ValueError, match="agentRoute was replaced by routes.hours"):
        spec(agentRoute="cleaning-hours")
    with pytest.raises(ValueError, match="unknown key"):
        spec(routes={"pay": "x"})
    with pytest.raises(ValueError, match="routes.payAsk must be a route name"):
        spec(routes={"payAsk": ""})


def test_a_month_row_is_one_whose_month_cell_is_a_date_so_total_is_never_one():
    grid = year_tab(NOV, MONTHS, total=(31.5, 787.5))
    cols = timesheet.header_row(grid, layout.MONTH_HEADERS, "2026")
    rows = timesheet.month_rows(grid, cols)
    assert sorted(rows) == [(2026, m) for m in range(1, 13)]
    assert TOTAL_ROW not in [r for at in rows.values() for r in at]
    assert timesheet.total_row(grid, cols) == TOTAL_ROW
    # The recap for November quotes November's row, and the year from the row under the twelve.
    plan = timesheet.plan(FIRST, spec(), book(NOV))
    assert (plan.recap.hours, plan.recap.rate, plan.recap.amount) == ("25", "25", "625")
    assert (plan.recap.year_hours, plan.recap.year_amount) == ("31.5", "787.5")


def test_the_month_row_is_found_wherever_it_is_and_blocks_when_absent_or_doubled():
    grid = year_tab(NOV, MONTHS)
    grid[NOV_ROW], grid[3] = grid[3], grid[NOV_ROW]        # the owner re-sorted the table
    for row in (3, NOV_ROW):                                # (only the months half moved)
        grid[row][:4], grid[14 - row][:4] = grid[14 - row][:4], grid[row][:4]
    moved = FakeSheet({"2026": grid, "_agent": agent_tab()})
    assert timesheet.plan(FIRST, spec(), moved).recap.amount == "625"

    absent = year_tab(NOV, MONTHS)
    absent[NOV_ROW][layout.MONTH] = "November"              # text, not a date
    plan = timesheet.plan(FIRST, spec(), FakeSheet({"2026": absent, "_agent": agent_tab()}))
    assert plan.recap.state == timesheet.RECAP_BLOCKED and plan.recap_due == []
    assert plan.blocked == ["the 2026-11 recap was not sent: no row for 2026-11 under 'month' "
                            "in tab '2026'"]

    twice = year_tab(NOV, MONTHS)
    twice[10][layout.MONTH] = serial(d("2026-11-15"))
    plan = timesheet.plan(FIRST, spec(), FakeSheet({"2026": twice, "_agent": agent_tab()}))
    assert plan.recap.state == timesheet.RECAP_BLOCKED
    assert "2 rows for 2026-11" in plan.blocked[0]


def test_a_missing_months_header_blocks_the_pass_naming_it_and_not_the_hours_ask():
    grid = year_tab({**NOV, **DEC}, MONTHS)
    grid[0][layout.AMOUNT] = "to pay"
    sheet = FakeSheet({"2026": grid, "_agent": agent_tab()})
    plan = timesheet.plan(zurich(2026, 12, 27, 19), spec(), sheet)
    assert plan.blocked[0] == "header 'amount' not found in row 1 of tab '2026'"
    assert plan.ask == [d("2026-12-21"), d("2026-12-22")] and plan.recap_due == []


@pytest.mark.parametrize("rate", ["", "  ", 0, None])
def test_an_empty_rate_blocks_the_recap_and_nothing_is_sent_for_it(rate):
    sheet = book({**NOV, **DEC}, months={11: (25, rate, 0)})
    agent = FakeAgent()
    plan = timesheet.plan(zurich(2026, 12, 27, 19), spec(), sheet)
    assert plan.recap.state == timesheet.RECAP_BLOCKED
    assert "the rate for 2026-11 is empty in tab '2026'" in plan.recap.problem
    assert "row 12" in plan.recap.problem
    assert plan.blocked == [f"the 2026-11 recap was not sent: {plan.recap.problem}"]
    # The hours ask is not held up by it; the recap does not go, and is not recorded as gone.
    timesheet.carry_out(plan, spec(), sheet=sheet, agent=agent)
    assert [route for route, _ in agent.calls] == ["cleaning-hours"]
    assert [row[0] for _, row in sheet.appended] == ["2026-12-21", "2026-12-22"]
    assert plan.recap.state == timesheet.RECAP_BLOCKED and plan.recaps_sent == []


def test_a_recap_still_waiting_on_days_does_not_look_at_the_rate():
    sheet = book({**NOV, "2026-11-30": ""}, months={11: (21, "", 0)})
    plan = timesheet.plan(FIRST, spec(), sheet)
    assert plan.recap.state == "waiting" and plan.blocked == []


DEC_FULL = {"2026-12-07": 3, "2026-12-08": 3, "2026-12-14": 3, "2026-12-15": 3,
            "2026-12-21": 3, "2026-12-22": 3, "2026-12-28": 3, "2026-12-29": 3}
BOTH = {11: (25, 25, 625), 12: (24, 25, 600)}
JANUARY = zurich(2027, 1, 13, 9)


def test_every_recap_carries_the_year_figures_from_the_total_row():
    """Not only December's: the owner needs the yearly total, and a template cannot say
    "only in December"."""
    for now, agent_rows, month in ((FIRST, None, "November 2026"),
                                   (JANUARY, RECAP_DONE, "December 2026")):
        sheet = book(DEC_FULL if agent_rows else NOV, agent_rows, BOTH, total=(180, 4500),
                     paid=NOV_PAID, more={"2027": year_tab({}, year=2027)},
                     cells={(TOTAL_ROW, G): "180.00", (TOTAL_ROW, I): "CHF 4,500.00"})
        agent = FakeAgent()
        timesheet.carry_out(timesheet.plan(now, spec(), sheet), spec(), sheet=sheet, agent=agent)
        ((route, body),) = agent.calls
        assert route == "cleaning-pay-recap" and body["month"] == month
        assert (body["year_hours"], body["year_amount"]) == ("180.00", "CHF 4,500.00")


def test_a_tab_without_its_total_row_blocks_the_recap_naming_it():
    sheet = book(NOV, total=None)
    plan = timesheet.plan(FIRST, spec(), sheet)
    assert plan.recap.state == timesheet.RECAP_BLOCKED
    assert "no single 'Total' row under 'month'" in plan.blocked[0]


def test_january_recaps_december_from_last_years_tab():
    sheet = book(DEC_FULL, RECAP_DONE, BOTH, paid=NOV_PAID,
                 more={"2027": year_tab({}, year=2027)})
    plan = timesheet.plan(JANUARY, spec(), sheet)
    assert [r.month for r in plan.recaps] == ["2026-11", "2026-12"]
    assert plan.recap.month == "2026-12" and plan.recap.hours == "24"
    assert plan.recap_due == [plan.recap]


def test_every_ended_month_from_start_date_is_looked_at_and_none_before():
    assert timesheet.ended_months(d("2026-12-01"), spec()) == [(2026, 11)]
    assert timesheet.ended_months(d("2027-02-01"), spec()) == [(2026, 11), (2026, 12), (2027, 1)]
    assert timesheet.ended_months(d("2026-11-30"), spec()) == []
    assert timesheet.ended_months(d("2027-01-31"), spec(startDate="2027-01-01")) == []
    # A start inside a month still counts that month.
    assert timesheet.ended_months(d("2026-12-01"), spec(startDate="2026-11-15")) == [(2026, 11)]


def test_two_recaps_due_at_once_are_two_posts_oldest_first():
    """The controller was off over a month end."""
    sheet = book(DEC_FULL, None, BOTH, more={"2027": year_tab({}, year=2027)})
    agent = FakeAgent()
    plan = timesheet.plan(JANUARY, spec(), sheet)
    timesheet.carry_out(plan, spec(), sheet=sheet, agent=agent)
    assert [body["month"] for _, body in agent.calls] == ["November 2026", "December 2026"]
    assert [row[0] for _, row in sheet.appended] == ["2026-11", "2026-12"]
    assert plan.recaps_sent == ["2026-11", "2026-12"]


# --- the pay question -----------------------------------------------------------------------

YESTERDAY = "2026-12-01T09:10:00+01:00"
SECOND = zurich(2026, 12, 2, 9)


def test_the_first_pay_question_follows_the_recap_in_the_next_pass_the_same_day():
    sheet = book(NOV, cells={(NOV_ROW, I): "CHF 625.00"})
    agent = FakeAgent()
    timesheet.carry_out(timesheet.plan(FIRST, spec(), sheet), spec(), sheet=sheet, agent=agent)
    (_, recorded), = sheet.appended                           # what pass 1 left in `_agent`

    after = book(NOV, {recorded[0]: (recorded[1], recorded[2])},
                 cells={(NOV_ROW, I): "CHF 625.00"})
    plan = timesheet.plan(zurich(2026, 12, 1, 9, 10), spec(), after)
    assert [r.month for r in plan.pay_ask] == ["2026-11"] and plan.recap_due == []
    timesheet.carry_out(plan, spec(), sheet=after, agent=agent)

    assert [route for route, _ in agent.calls] == ["cleaning-pay-recap", "cleaning-pay-ask"]
    assert agent.calls[1][1] == {"event": "payment_outstanding", "months": "November 2026",
                                 "amounts": "CHF 625.00"}
    # `asked_at` on the MONTH's row, in its own column, after the POST. Nothing else.
    assert after.written == [("_agent", 1, 1, "2026-12-01T09:10:00+01:00")]
    assert after.appended == [] and plan.pay_asked


def test_then_once_a_local_day_and_not_twice():
    asked_today = book(NOV, {"2026-11": ("2026-12-02T09:00:00+01:00", SENT["2026-11"][1])})
    assert timesheet.plan(zurich(2026, 12, 2, 15), spec(), asked_today).pay_ask == []
    asked_yesterday = book(NOV, {"2026-11": (YESTERDAY, SENT["2026-11"][1])})
    assert timesheet.plan(SECOND, spec(), asked_yesterday).pay_ask
    assert timesheet.plan(zurich(2026, 12, 2, 8, 59), spec(), asked_yesterday).pay_ask == []


def test_it_never_gives_up_unlike_the_hours_question():
    """Three and a half months on, far past `backfillDays`: still asked. "Till I reply yes"."""
    months = {m: (0, 10, 0) for m in range(1, 13)}
    done = {"2026-11": (YESTERDAY, SENT["2026-11"][1]),
            **{f"{y}-{m:02d}": ("", "2027-01-01T09:00:00+01:00")
               for y, m in ((2026, 12), (2027, 1), (2027, 2))}}
    paid_later = {m: serial(d("2027-03-01")) for m in (1, 2)}
    sheet = book({}, done, paid={12: serial(d("2027-01-05"))},
                 more={"2027": year_tab({}, months, year=2027, paid=paid_later)})
    plan = timesheet.plan(zurich(2027, 3, 15, 9), spec(), sheet)
    assert [r.month for r in plan.pay_ask] == ["2026-11"]


def test_no_question_once_paid_has_a_value_and_clearing_it_restarts_the_question():
    asked = {"2026-11": (YESTERDAY, SENT["2026-11"][1])}
    for value in (serial(d("2026-12-01")), "yes", "2026-12-01", 0):
        plan = timesheet.plan(SECOND, spec(), book(NOV, asked, paid={11: value}))
        assert plan.pay_ask == [] and plan.unpaid == [], value
    for cleared in ("", "   ", None):
        plan = timesheet.plan(SECOND, spec(), book(NOV, asked, paid={11: cleared}))
        assert [r.month for r in plan.pay_ask] == ["2026-11"], repr(cleared)


def test_two_unpaid_months_are_one_question_naming_both():
    sent = "2027-01-12T09:00:00+01:00"
    sheet = book(DEC_FULL, {"2026-11": ("2027-01-13T09:00:00+01:00", YESTERDAY),
                            "2026-12": ("", sent)}, BOTH,
                 more={"2027": year_tab({}, year=2027)})
    agent = FakeAgent()
    plan = timesheet.plan(zurich(2027, 1, 13, 9, 20), spec(), sheet)
    timesheet.carry_out(plan, spec(), sheet=sheet, agent=agent)
    # November was asked about today already; December never. One question, both months, in
    # the same order as their amounts.
    assert agent.calls == [("cleaning-pay-ask", {
        "event": "payment_outstanding", "months": "November 2026, December 2026",
        "amounts": "625, 600"})]
    stamp = "2027-01-13T09:20:00+01:00"
    assert sheet.written == [("_agent", 1, 1, stamp), ("_agent", 2, 1, stamp)]


def test_a_failed_pay_post_writes_no_bookkeeping():
    sheet = book(NOV, {"2026-11": (YESTERDAY, SENT["2026-11"][1])})
    plan = timesheet.plan(SECOND, spec(), sheet)
    with pytest.raises(RuntimeError, match="unreachable"):
        timesheet.carry_out(plan, spec(), sheet=sheet, agent=FakeAgent(fail=True))
    assert sheet.untouched and not plan.pay_asked
    assert timesheet.plan(SECOND, spec(), sheet).pay_ask


def test_the_pay_question_does_not_count_as_the_last_hours_ask():
    sheet = book(DEC, {"2026-11": ("2026-12-27T09:00:00+01:00", SENT["2026-11"][1]),
                       "2026-12-21": ("2026-12-26T18:05:00+01:00", "")})
    plan = timesheet.plan(zurich(2026, 12, 27, 12), spec(), sheet)
    assert plan.last_asked.isoformat() == "2026-12-26T18:05:00+01:00"


def test_an_existing_tab_without_a_paid_header_blocks_the_pass_naming_it_and_is_not_altered():
    """A tab from before the column existed. It is never re-headed: the pass says what is
    missing, every pass, from the first read — not only on the 1st."""
    grid = year_tab({**NOV, **DEC}, MONTHS, paid_header=False)
    before = [row[:] for row in grid]
    sheet = FakeSheet({"2026": grid, "_agent": agent_tab()})
    agent = FakeAgent()
    plan = timesheet.plan(zurich(2026, 12, 27, 19), spec(), sheet)
    assert plan.blocked == [
        "header 'paid' not found in row 1 of tab '2026'",
        "the 2026-11 recap was not sent: header 'paid' not found in row 1 of tab '2026'"]
    timesheet.carry_out(plan, spec(), sheet=sheet, agent=agent)
    # The hours question still went; nothing about pay did; the tab is as it was.
    assert [route for route, _ in agent.calls] == ["cleaning-hours"]
    assert sheet.tabs["2026"] == before and sheet.written == [] and sheet.created == []
    assert {tab for tab, _ in sheet.appended} == {"_agent"}

    # And with no month ended yet, it is still said.
    early = timesheet.plan(zurich(2026, 11, 10, 19), spec(),
                           FakeSheet({"2026": grid, "_agent": agent_tab()}))
    assert early.recaps == [] and early.blocked == [
        "header 'paid' not found in row 1 of tab '2026'"]


def test_a_recapped_month_whose_row_cannot_be_read_blocks_instead_of_asking():
    grid = year_tab(NOV, MONTHS, paid_header=False)
    sheet = FakeSheet({"2026": grid, "_agent": agent_tab(SENT)})
    plan = timesheet.plan(SECOND, spec(), sheet)
    assert plan.pay_ask == [] and plan.unpaid == []
    assert "2026-11: header 'paid' not found in row 1 of tab '2026'" in plan.blocked


def test_a_recapped_month_whose_tab_was_removed_is_left_in_peace():
    """Years on, the owner archives an old tab. Nothing can be quoted from it, so nothing is
    asked and nothing fails; a tab outside the window is never created."""
    months = {m: (0, 10, 0) for m in range(1, 13)}
    done = {key: ("", "2027-01-02T09:00:00+01:00") for key in ("2026-11", "2026-12")}
    sheet = FakeSheet({"2027": year_tab({}, months, year=2027), "_agent": agent_tab(done)})
    plan = timesheet.plan(zurich(2027, 1, 20, 9), spec(), sheet)
    assert plan.create == {} and plan.blocked == []
    assert plan.unpaid == [] and plan.pay_ask == []
    assert plan.recaps[0].tab_missing and plan.recaps[0].state == timesheet.RECAP_SENT


# --- a tab that does not exist --------------------------------------------------------------

def test_a_plan_says_which_tabs_must_be_created_and_shows_them_as_they_would_read():
    sheet = FakeSheet({})
    plan = timesheet.plan(zurich(2027, 1, 5, 19), spec(**START_2027), sheet)
    assert plan.create == {"2027": 2027, "_agent": None}
    # As the new tab would read: both days there, neither answered.
    assert plan.expected == plan.outstanding == [d("2027-01-04"), d("2027-01-05")]
    assert plan.missing_rows == [] and plan.ask == plan.outstanding
    assert sheet.untouched                               # planning created nothing


def test_only_the_missing_tab_is_named():
    sheet = FakeSheet({"_agent": agent_tab()})
    assert timesheet.plan(zurich(2027, 1, 5, 19), spec(**START_2027), sheet).create == {
        "2027": 2027}
    sheet = FakeSheet({"2027": year_tab({"2027-01-04": 3, "2027-01-05": 3})})
    assert timesheet.plan(zurich(2027, 1, 5, 19), spec(**START_2027), sheet).create == {
        "_agent": None}


def test_a_plan_with_tabs_to_create_cannot_be_carried_out():
    sheet, agent = FakeSheet({}), FakeAgent()
    plan = timesheet.plan(zurich(2027, 1, 5, 19), spec(**START_2027), sheet)
    with pytest.raises(RuntimeError, match="do not exist"):
        timesheet.carry_out(plan, spec(**START_2027), sheet=sheet, agent=agent)
    assert agent.calls == [] and sheet.untouched


def test_a_new_years_tab_is_wanted_from_the_first_of_january():
    sheet = FakeSheet({"2027": year_tab({"2027-12-27": 3, "2027-12-28": 3}), "_agent": agent_tab(
        {"2027-11": ("", "2027-12-01T09:00:00+01:00")})})
    eve = timesheet.plan(zurich(2027, 12, 31, 19), spec(**START_2027), sheet)
    assert eve.create == {}
    new_year = timesheet.plan(zurich(2028, 1, 1, 9), spec(**START_2027), sheet)
    assert new_year.create == {"2028": 2028}


def test_a_recap_whose_tab_does_not_exist_is_reported_not_guessed():
    """A dry run in February with no 2027 tab yet: January cannot be quoted from a tab that is
    only imagined."""
    plan = timesheet.plan(zurich(2027, 2, 2, 19), spec(**START_2027), FakeSheet({}))
    assert plan.recap.state == timesheet.RECAP_NO_TAB
    assert "'2027' does not exist yet" in plan.recap.problem
    assert plan.outstanding                                # the days are still shown


def test_creating_makes_each_missing_tab_in_one_call_and_reads_it_back():
    sheet = FakeSheet({})
    start = spec(**START_2027)
    plan = timesheet.plan(zurich(2027, 1, 5, 19), start, sheet)
    before = len(sheet.reads)
    assert timesheet.create_tabs(plan, start, sheet) == ["2027", "_agent"]

    assert [tab for tab, _ in sheet.created] == ["2027", "_agent"]      # one call per tab
    assert sheet.created[0][1] == layout.year_tab(2027, start.work_days)
    assert sheet.created[1][1] == [["key", "asked_at", "recap_sent_at"]]
    # Nothing else was written, and each tab was read back once.
    assert sheet.written == [] and sheet.written_together == [] and sheet.appended == []
    assert sheet.reads[before:] == [("2027", False), ("_agent", False)]

    after = timesheet.plan(zurich(2027, 1, 5, 19), start, sheet)
    assert after.create == {} and after.outstanding == [d("2027-01-04"), d("2027-01-05")]


def test_a_tab_that_does_not_read_back_as_written_fails_the_pass_and_says_how():
    """A spreadsheet that kept the dates as text: found at once, not on the first ask."""
    def as_text(rows):
        return [[v.day.isoformat() if isinstance(v, layout.DateValue) else ""
                 if v is None or isinstance(v, layout.Formula) else v for v in row]
                for row in rows]

    sheet = FakeSheet({"_agent": agent_tab()}, read_back=as_text)
    start = spec(**START_2027)
    plan = timesheet.plan(zurich(2027, 1, 5, 19), start, sheet)
    with pytest.raises(timesheet.SheetError) as caught:
        timesheet.create_tabs(plan, start, sheet)
    said = str(caught.value)
    assert "tab '2027' was created but does not read back as written" in said
    assert "`date` cell(s) did not come back as the date written" in said
    assert "not repaired" in said and "delete the tab" in said
    assert len(sheet.created) == 1                          # no second attempt


def test_the_new_years_rate_is_carried_from_decembers_row():
    months = {m: (0, 10, 0) for m in range(1, 13)} | {12: (24, 22.5, 540)}
    sheet = FakeSheet({"2027": year_tab({"2027-12-27": 3, "2027-12-28": 3}, months),
                       "_agent": agent_tab({"2027-11": ("", "x")})})
    start = spec(**START_2027)
    plan = timesheet.plan(zurich(2028, 1, 1, 9), start, sheet)
    timesheet.create_tabs(plan, start, sheet)
    (_, rows), = sheet.created
    assert rows[1][layout.RATE] == 22.5
    assert rows[2][layout.RATE] == layout.Formula("=H2")


@pytest.mark.parametrize("previous", [
    None,                                                   # no tab for last year
    [["something", "else"]],                               # a tab, but not this layout
    year_tab({"2027-12-27": 3}, {12: (24, "", 0)}),        # this layout, rate never typed
    year_tab({"2027-12-27": 3}, {12: (24, "=IMPORT()", 0)}),   # text where a number belongs
])
def test_without_a_usable_rate_to_carry_the_cell_is_left_for_the_owner(previous):
    tabs = {"_agent": agent_tab()}
    if previous is not None:
        tabs["2027"] = previous
    start = spec(**START_2027)
    sheet = FakeSheet(tabs)
    timesheet.create_tabs(timesheet.Plan(
        timesheet="home", now=zurich(2028, 1, 1), window_start=d("2027-12-18"),
        today=d("2028-01-01"), expected=[], create={"2028": 2028}), start, sheet)
    assert sheet.created[0][1][1][layout.RATE] is None


def test_the_first_year_never_looks_for_a_tab_before_start_date():
    sheet = FakeSheet({"2026": [["an", "old", "sheet"]]})
    start = spec(**START_2027)
    plan = timesheet.plan(zurich(2027, 1, 5, 19), start, sheet)
    timesheet.create_tabs(plan, start, sheet)
    assert "2026" not in {tab for tab, _ in sheet.reads}
    assert sheet.tabs["2026"] == [["an", "old", "sheet"]]


def test_an_existing_tab_is_never_touched_including_a_broken_one():
    broken = [["Date", "Ore"], ["2027-01-04", 3]]
    sheet = FakeSheet({"2027": [row[:] for row in broken], "_agent": agent_tab()})
    start = spec(**START_2027)
    with pytest.raises(timesheet.SheetError, match="header 'hours', 'note' not found"):
        timesheet.plan(zurich(2027, 1, 5, 19), start, sheet)
    assert sheet.untouched and sheet.tabs["2027"] == broken

    # A healthy one: planned, acted on, and still no write to the year tab.
    healthy = FakeSheet({"2027": year_tab({"2027-01-04": 3, "2027-01-05": ""}),
                         "_agent": agent_tab()})
    plan = timesheet.plan(zurich(2027, 1, 5, 19), start, healthy)
    assert plan.create == {}
    timesheet.carry_out(plan, start, sheet=healthy, agent=FakeAgent())
    assert healthy.created == [] and healthy.written == [] and healthy.written_together == []
    assert {tab for tab, _ in healthy.appended} == {"_agent"}


def test_the_spec_fixture_is_not_the_real_objects_start():
    assert SPEC["startDate"] < "2027-01-01"
