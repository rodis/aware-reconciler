"""The cleaning-hours rule: the calendar, the sheet read by header, the ask and the recap.

No kopf, no cluster, no network — the sheet is a dict of grids (`timesheet_fakes.FakeSheet`).
The dates are real 2026 ones: 2026-12-21 is a Monday, 2026-11-30 is a Monday (a month that ENDS
on a work day, which is the case the recap was moved to the 1st for), and Zurich's clocks change
on 2026-03-29 and 2026-10-25.
"""

from datetime import UTC, datetime

import pytest

from reconciler import timesheet
from timesheet_fakes import (
    FakeAgent,
    FakeMailer,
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
SUMMARY = [["Novembre", 25, 625], ["Dicembre", 6.5, 162.5]]
RECAP_DONE = {"2026-11": ("", "2026-12-01T09:10:00+01:00")}


def sheet_2026(hours, agent=None, summary=SUMMARY):
    return FakeSheet({"2026": year_tab(hours, summary), "_agent": agent_tab(agent)})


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
    today = utc.astimezone(spec().tz).date()
    assert (today in timesheet.expected(utc, spec())) is is_expected
    assert timesheet.asking_hour(utc, spec()) is is_expected


def test_the_local_date_not_the_utc_date_decides_what_today_is():
    # 23:30 UTC on Sunday is already 00:30 Monday in Zurich: Monday is today, and not yet due.
    now = datetime(2026, 12, 20, 23, 30, tzinfo=UTC)
    assert timesheet.window(now, spec())[1] == d("2026-12-21")
    assert d("2026-12-21") not in timesheet.expected(now, spec())


def test_a_naive_clock_is_refused():
    with pytest.raises(ValueError):
        timesheet.expected(datetime(2026, 12, 27, 12), spec())


def test_a_spec_missing_a_header_or_naming_a_bad_day_is_refused():
    with pytest.raises(ValueError, match="headers"):
        timesheet.Spec.from_dict({"tabPattern": "{year}", "summary": {}}, name="home")
    with pytest.raises(ValueError, match="workDays"):
        spec(workDays=["Monday"])


# --- reading by header ----------------------------------------------------------------------

def test_zero_is_an_answer_and_empty_is_outstanding():
    hours = {"2026-12-14": 0, "2026-12-15": 3.5, "2026-12-21": "", "2026-12-22": "  "}
    plan = timesheet.plan(zurich(2026, 12, 27), spec(), sheet_2026(hours, RECAP_DONE))
    assert plan.values == {d("2026-12-14"): 0, d("2026-12-15"): 3.5}
    assert plan.outstanding == [d("2026-12-21"), d("2026-12-22")]
    assert plan.missing_rows == []


def test_a_hand_typed_note_in_the_hours_cell_counts_as_answered():
    hours = {**DEC, "2026-12-21": "malata", "2026-12-22": 2}
    plan = timesheet.plan(zurich(2026, 12, 27), spec(), sheet_2026(hours, RECAP_DONE))
    assert plan.outstanding == []


def test_a_moved_column_is_still_found_by_its_header():
    # Hours moved to column A, date to column F, header row pushed down, different capitals.
    grid = [[], [], ["ORE ", "", "", "", "", " data"]]
    for day, value in DEC.items():
        grid.append([value, "", "", "", "", serial(d(day))])
    sheet = FakeSheet({"2026": grid, "_agent": agent_tab(RECAP_DONE)})
    plan = timesheet.plan(zurich(2026, 12, 27), spec(), sheet)
    assert plan.values == {d("2026-12-14"): 3, d("2026-12-15"): 3.5}
    assert plan.outstanding == [d("2026-12-21"), d("2026-12-22")]


def test_a_missing_header_is_an_error_that_names_it():
    grid = [["", "Data", "Note", "Hours"], ["", serial(d("2026-12-21")), "", 3]]
    sheet = FakeSheet({"2026": grid, "_agent": agent_tab()})
    with pytest.raises(timesheet.SheetError, match=r"header 'Ore' not found in tab '2026'"):
        timesheet.plan(zurich(2026, 12, 27), spec(), sheet)


def test_a_header_that_appears_twice_in_its_row_is_refused_rather_than_guessed():
    grid = [["Data", "Ore", "Ore"], [serial(d("2026-12-21")), 3, 4]]
    sheet = FakeSheet({"2026": grid, "_agent": agent_tab()})
    with pytest.raises(timesheet.SheetError, match="appears 2 times"):
        timesheet.plan(zurich(2026, 12, 27), spec(), sheet)


def test_a_missing_year_tab_is_an_error_that_names_the_tab():
    sheet = FakeSheet({"_agent": agent_tab()})
    with pytest.raises(timesheet.MissingTab, match="'2026'"):
        timesheet.plan(zurich(2026, 12, 27), spec(), sheet)


def test_a_missing_agent_tab_or_agent_header_is_an_error_too():
    with pytest.raises(timesheet.MissingTab, match="'_agent'"):
        timesheet.plan(zurich(2026, 12, 27), spec(), FakeSheet({"2026": year_tab(DEC)}))
    sheet = FakeSheet({"2026": year_tab(DEC), "_agent": [["key", "asked_at"]]})
    with pytest.raises(timesheet.SheetError, match="'recap_sent_at' not found in tab '_agent'"):
        timesheet.plan(zurich(2026, 12, 27), spec(), sheet)


def test_an_expected_date_with_no_row_is_reported_and_not_chased():
    hours = {k: v for k, v in DEC.items() if k != "2026-12-22"}
    plan = timesheet.plan(zurich(2026, 12, 27, 19), spec(), sheet_2026(hours, RECAP_DONE))
    assert plan.missing_rows == [d("2026-12-22")]
    assert plan.outstanding == [d("2026-12-21")]
    assert plan.ask == [d("2026-12-21")]


def test_two_rows_for_one_date_are_refused():
    grid = year_tab(DEC) + [["", serial(d("2026-12-21")), "", 5]]
    sheet = FakeSheet({"2026": grid, "_agent": agent_tab()})
    with pytest.raises(timesheet.SheetError, match="2 rows for 2026-12-21"):
        timesheet.plan(zurich(2026, 12, 27), spec(), sheet)


def test_a_window_spanning_new_year_reads_both_year_tabs():
    sheet = FakeSheet({
        "2026": year_tab({"2026-12-22": 3, "2026-12-28": "", "2026-12-29": 3},
                         [["Dicembre", 6, 150]]),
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
    timesheet.carry_out(plan, spec(), sheet=sheet, agent=agent, mailer=FakeMailer())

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
                        sheet=sheet, agent=FakeAgent(), mailer=FakeMailer())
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
        timesheet.carry_out(plan, spec(), sheet=sheet, agent=FakeAgent(fail=True),
                            mailer=FakeMailer())
    assert sheet.written == [] and sheet.appended == [] and not plan.asked


def test_clearing_a_cell_makes_the_day_outstanding_again():
    answered = sheet_2026({**DEC, "2026-12-21": 3, "2026-12-22": 3}, RECAP_DONE)
    assert timesheet.plan(zurich(2026, 12, 27, 19), spec(), answered).outstanding == []
    cleared = sheet_2026({**DEC, "2026-12-21": 3, "2026-12-22": ""}, RECAP_DONE)
    assert timesheet.plan(zurich(2026, 12, 27, 19), spec(), cleared).ask == [d("2026-12-22")]


def test_planning_writes_nothing():
    sheet = sheet_2026({**NOV, **DEC})
    plan = timesheet.plan(zurich(2026, 12, 27, 19), spec(), sheet)
    assert plan.ask and plan.recap.state == timesheet.RECAP_DUE
    assert sheet.written == [] and sheet.appended == []


# --- the recap ------------------------------------------------------------------------------

def formatted_2026(hours):
    """What the owner sees: the summary row with its units and currency."""
    shown = [[str(v) for v in row] for row in year_tab(hours, SUMMARY)]
    shown[-2] = ["Novembre", "25,00", "CHF 625.00"]
    return {"2026": shown}


def test_a_month_ending_on_a_work_day_waits_for_that_days_answer():
    hours = {**NOV, "2026-11-30": ""}
    sheet = sheet_2026(hours)
    mailer = FakeMailer()
    # 09:00 on the 1st: Monday the 30th has not been answered and is still being chased.
    plan = timesheet.plan(zurich(2026, 12, 1, 9), spec(), sheet)
    assert plan.recap.state == timesheet.RECAP_WAITING
    assert plan.recap.waiting_on == [d("2026-11-30")]
    timesheet.carry_out(plan, spec(), sheet=sheet, agent=FakeAgent(), mailer=mailer)
    assert mailer.sent == [] and sheet.appended == []


def test_a_complete_month_is_recapped_once_quoting_the_summary_row_as_displayed():
    sheet = FakeSheet({"2026": year_tab(NOV, SUMMARY), "_agent": agent_tab()},
                      formatted=formatted_2026(NOV))
    mailer = FakeMailer()
    plan = timesheet.plan(zurich(2026, 12, 1, 9), spec(), sheet)
    assert plan.recap.state == timesheet.RECAP_DUE
    timesheet.carry_out(plan, spec(), sheet=sheet, agent=FakeAgent(), mailer=mailer)

    (mail,) = mailer.sent
    # As displayed — comma decimal, currency and all. Nothing recomputed.
    assert "25,00" in mail["text"] and "CHF 625.00" in mail["text"]
    assert "CHF 625.00" in mail["subject"] and "2026-11" in mail["subject"]
    assert "2026-11-10  0" in mail["text"]
    assert "Never answered" not in mail["text"]
    # Recorded after the send, on the month's own row.
    assert sheet.appended == [("_agent", ["2026-11", "", "2026-12-01T09:00:00+01:00"])]
    assert plan.recap_sent and plan.recap.state == timesheet.RECAP_SENT


def test_a_recorded_recap_is_never_sent_again_and_the_month_is_not_even_read():
    sheet = sheet_2026(DEC, RECAP_DONE)
    plan = timesheet.plan(zurich(2026, 12, 27), spec(), sheet)
    assert plan.recap.state == timesheet.RECAP_SENT
    assert plan.recap.sent_at == "2026-12-01T09:10:00+01:00"
    assert ("2026", True) not in sheet.reads


def test_unanswered_days_that_aged_out_let_the_recap_go_and_it_names_them():
    hours = {**NOV, "2026-11-30": "", **DEC}
    del hours["2026-11-24"]                       # and one day the sheet has no row for
    sheet = sheet_2026(hours)
    mailer = FakeMailer()
    # 2026-12-15: the window starts 2026-12-01, so the 30th is no longer chased.
    plan = timesheet.plan(zurich(2026, 12, 15, 9), spec(), sheet)
    assert d("2026-11-30") not in plan.expected
    assert plan.recap.state == timesheet.RECAP_DUE
    assert plan.recap.unanswered == [d("2026-11-30")] and plan.recap.no_row == [d("2026-11-24")]
    timesheet.carry_out(plan, spec(), sheet=sheet, agent=FakeAgent(), mailer=mailer)
    text = mailer.sent[0]["text"]
    assert "Never answered" in text and "2026-11-30" in text
    assert "No row in the sheet" in text and "2026-11-24" in text


def test_a_failed_mail_records_nothing_so_the_next_pass_sends_it():
    sheet = sheet_2026(NOV)
    plan = timesheet.plan(zurich(2026, 12, 1, 9), spec(), sheet)
    with pytest.raises(RuntimeError, match="relay"):
        timesheet.carry_out(plan, spec(), sheet=sheet, agent=FakeAgent(),
                            mailer=FakeMailer(fail=True))
    assert sheet.appended == [] and sheet.written == [] and not plan.recap_sent
    assert timesheet.plan(zurich(2026, 12, 1, 9, 10), spec(), sheet).recap.state == "due"


def test_the_ask_is_recorded_before_the_recap_is_attempted():
    """Order within a pass: ask, its `asked_at`, then the mail. A mail that fails must not lose
    the fact that the agent was told."""
    sheet = sheet_2026({**NOV, **DEC})
    plan = timesheet.plan(zurich(2026, 12, 27, 19), spec(), sheet)
    with pytest.raises(RuntimeError):
        timesheet.carry_out(plan, spec(), sheet=sheet, agent=FakeAgent(),
                            mailer=FakeMailer(fail=True))
    assert [row[0] for _, row in sheet.appended] == ["2026-12-21", "2026-12-22"]


def test_the_summary_row_is_found_by_a_real_date_or_by_name_and_refused_when_ambiguous():
    hours = dict(NOV)
    by_date = sheet_2026(hours, summary=[[serial(d("2026-11-01")), 25, 625]])
    assert timesheet.plan(zurich(2026, 12, 1, 9), spec(), by_date).recap.hours == "25"

    by_key = sheet_2026(hours, summary=[["2026-11", 25, 625]])
    assert timesheet.plan(zurich(2026, 12, 1, 9), spec(), by_key).recap.amount == "625"

    absent = sheet_2026(hours, summary=[["Ottobre", 25, 625]])
    with pytest.raises(timesheet.SheetError, match="no summary row for 2026-11"):
        timesheet.plan(zurich(2026, 12, 1, 9), spec(), absent)

    twice = sheet_2026(hours, summary=[["Novembre", 25, 625], ["novembre 2026", 1, 2]])
    with pytest.raises(timesheet.SheetError, match="2 summary rows match 2026-11"):
        timesheet.plan(zurich(2026, 12, 1, 9), spec(), twice)

    blank = sheet_2026(hours, summary=[["Novembre", 25, ""]])
    with pytest.raises(timesheet.SheetError, match="empty 'Da pagare' cell"):
        timesheet.plan(zurich(2026, 12, 1, 9), spec(), blank)


def test_a_missing_summary_header_is_an_error_that_names_it():
    grid = year_tab(NOV) + [[], ["Mese", "Totale ore", "Importo"], ["Novembre", 25, 625]]
    sheet = FakeSheet({"2026": grid, "_agent": agent_tab()})
    with pytest.raises(timesheet.SheetError, match="header 'Da pagare' not found"):
        timesheet.plan(zurich(2026, 12, 1, 9), spec(), sheet)


def test_january_recaps_december_from_last_years_tab():
    sheet = FakeSheet({
        "2026": year_tab({"2026-12-07": 3, "2026-12-08": 3, "2026-12-14": 3, "2026-12-15": 3,
                          "2026-12-21": 3, "2026-12-22": 3, "2026-12-28": 3, "2026-12-29": 3},
                         [["Dicembre", 24, 600]]),
        "2027": year_tab({}),
        "_agent": agent_tab(),
    })
    plan = timesheet.plan(zurich(2027, 1, 1, 9), spec(), sheet)
    assert plan.recap.month == "2026-12" and plan.recap.state == timesheet.RECAP_DUE
    assert plan.recap.hours == "24"
