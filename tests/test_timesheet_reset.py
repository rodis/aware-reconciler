"""The last step of an instance: a topic's agent session is reset when its work is finished.

Task `agent-topic-context-binding`. The rule is in `reconciler/timesheet.py`; these tests hold
what it promises: once per instance, never beside a message to the same topic, recorded only
after the POST returned — and in an `_agent` tab that was created BEFORE any of this existed,
without that tab being re-headed or extended.

`timesheet_fakes.agent_tab` builds exactly that older tab: three headers, `key`, `asked_at`,
`recap_sent_at`. Every test here runs against it. Every hour, rate and amount is invented.
"""

import pytest

from reconciler import timesheet
from reconciler import timesheet_layout as layout
from timesheet_fakes import FakeAgent, FakeSheet, agent_tab, d, serial, spec, year_tab, zurich

HOURS_RESET, PAY_RESET = "cleaning-hours-reset", "cleaning-pay-reset"
ROUTES = {"hours": "cleaning-hours", "recap": "cleaning-pay-recap", "payAsk": "cleaning-pay-ask",
          "hoursReset": HOURS_RESET, "payReset": PAY_RESET}
BOTH = spec(routes=ROUTES)
ONLY_HOURS = spec(routes={"hoursReset": HOURS_RESET})
ONLY_PAY = spec(routes={"payReset": PAY_RESET})

# Sunday evening. The window's work days are 12-14, 12-15, 12-21 and 12-22; November has ended.
EVENING = zurich(2026, 12, 27, 19)
STAMP = "2026-12-27T19:00:00+01:00"
OPEN = {"2026-12-14": 3, "2026-12-15": 3.5, "2026-12-21": "", "2026-12-22": ""}
DONE = {**OPEN, "2026-12-21": 3, "2026-12-22": 0}
MONTHS = {11: (25, 25, 625), 12: (9.5, 25, 237.5)}
PAID_ON = serial(d("2026-12-03"))

ASKED_AT = "2026-12-22T18:00:00+01:00"
ASKED = {"2026-12-21": (ASKED_AT, ""), "2026-12-22": (ASKED_AT, "")}
RECAP_AT, PAY_ASKED_AT = "2026-12-01T09:00:00+01:00", "2026-12-02T09:00:00+01:00"
NOV_SENT = {"2026-11": (PAY_ASKED_AT, RECAP_AT)}


def book(hours=DONE, agent=None, *, paid=None, months=MONTHS, more=None):
    return FakeSheet({"2026": year_tab(hours, months, paid=paid, year=2026),
                      "_agent": agent_tab(agent), **(more or {})})


def hours_book(hours=DONE, agent=None):
    """For the tests about the hours topic: November recapped and paid, in the LAST row of
    `_agent`, so nothing about pay is said and the rows before it keep their numbers."""
    return book(hours, {**(agent or {}), **NOV_SENT}, paid={11: PAID_ON})


def carry(sheet, parsed, *, now=EVENING, agent=None):
    agent = agent or FakeAgent()
    plan = timesheet.plan(now, parsed, sheet)
    timesheet.carry_out(plan, parsed, sheet=sheet, agent=agent)
    return plan, agent


# --- the routes -----------------------------------------------------------------------------

def test_a_reset_route_has_no_default_and_a_named_one_must_be_a_name():
    bare = spec()
    assert (bare.routes.hours_reset, bare.routes.pay_reset) == (None, None)
    assert (BOTH.routes.hours_reset, BOTH.routes.pay_reset) == (HOURS_RESET, PAY_RESET)
    # The three message routes keep their defaults beside a named reset route.
    assert ONLY_PAY.routes.hours == "cleaning-hours" and ONLY_PAY.routes.hours_reset is None
    for key in ("hoursReset", "payReset"):
        with pytest.raises(ValueError, match=f"routes.{key} must be a route name"):
            spec(routes={key: ""})
        with pytest.raises(ValueError, match=f"routes.{key} must be a route name"):
            spec(routes={key: None})
    with pytest.raises(ValueError, match="unknown key"):
        spec(routes={"reset": "x"})


def test_a_route_that_is_not_named_means_no_reset_for_that_topic_and_no_error():
    """Both instances are finished. Each topic is reset only if its route is named."""
    agent_rows = {**ASKED, **NOV_SENT}
    for parsed, posted in ((spec(), []), (ONLY_HOURS, [HOURS_RESET]), (ONLY_PAY, [PAY_RESET]),
                           (BOTH, [HOURS_RESET, PAY_RESET])):
        sheet = book(agent=agent_rows, paid={11: PAID_ON})
        _, agent = carry(sheet, parsed)
        assert [route for route, _ in agent.calls] == posted
        assert len(sheet.appended) == len(posted)


# --- the hours topic ------------------------------------------------------------------------

def test_the_hours_reset_is_posted_when_the_days_asked_about_all_have_a_value():
    sheet = hours_book(agent=ASKED)
    plan, agent = carry(sheet, ONLY_HOURS)
    # A fact and nothing else: what finished, and for which timesheet. `event_type` is the key
    # the agent's webhook reads the event from; `event` is what every body here carries.
    assert agent.calls == [(HOURS_RESET, {"event": "hours_complete",
                                          "event_type": "hours_complete", "timesheet": "home"})]
    assert plan.hours_reset_posted and not plan.asked
    # Recorded after the POST: one row for the TOPIC, in a column the tab already had.
    assert sheet.appended == [("_agent", ["reset:hours", STAMP, ""])]
    assert sheet.written == [] and sheet.created == [] and sheet.written_together == []


@pytest.mark.parametrize("now", [zurich(2026, 12, 27, 9), EVENING, zurich(2026, 12, 28, 0, 5)])
def test_while_any_day_is_outstanding_there_is_no_hours_reset(now):
    """One of the two days asked about has been answered. Asked today or not, before the hour
    or after it: the question is still open in the topic."""
    for agent_rows in (ASKED, {"2026-12-21": (STAMP, ""), "2026-12-22": (STAMP, "")}):
        sheet = hours_book({**OPEN, "2026-12-21": 3}, agent_rows)
        plan = timesheet.plan(now, ONLY_HOURS, sheet)
        assert plan.outstanding == [d("2026-12-22")] and not plan.hours_reset
        _, agent = carry(sheet, ONLY_HOURS, now=now)
        assert HOURS_RESET not in [route for route, _ in agent.calls]
        assert not any(row[0] == "reset:hours" for _, row in sheet.appended)


def test_a_pass_never_asks_and_resets_the_hours_topic_together():
    """The reset is posted in a pass after the answer was recorded, never with a question: a
    reset behind a question would wipe it before the owner replied."""
    sheet = hours_book(OPEN)                                        # never asked: this pass asks
    plan, agent = carry(sheet, BOTH)
    assert plan.asked and not plan.hours_reset and not plan.hours_reset_posted
    assert [route for route, _ in agent.calls][0] == "cleaning-hours"
    assert HOURS_RESET not in [route for route, _ in agent.calls]

    # Even a plan tampered into saying both does not post the reset behind the ask.
    sheet = hours_book(OPEN)
    plan = timesheet.plan(EVENING, ONLY_HOURS, sheet)
    plan.hours_reset = True
    agent = FakeAgent()
    timesheet.carry_out(plan, ONLY_HOURS, sheet=sheet, agent=agent)
    assert [route for route, _ in agent.calls] == ["cleaning-hours"]


def test_nothing_asked_means_no_instance_and_no_reset():
    """Hours typed before the evening question ever went out: the topic was never spoken in."""
    sheet = hours_book(agent=None)
    assert not timesheet.plan(EVENING, ONLY_HOURS, sheet).hours_reset
    blank = hours_book(agent={"2026-12-21": ("", ""), "2026-12-22": ("not a time", "")})
    assert not timesheet.plan(EVENING, ONLY_HOURS, blank).hours_reset


def test_the_hours_reset_is_once_per_instance():
    recorded = {**ASKED, "reset:hours": (STAMP, "")}
    sheet = hours_book(agent=recorded)
    plan, agent = carry(sheet, ONLY_HOURS, now=zurich(2026, 12, 27, 19, 10))
    assert not plan.hours_reset and agent.calls == [] and sheet.untouched
    # Nor the next day, nor days later.
    for now in (zurich(2026, 12, 28, 9), zurich(2026, 12, 31, 12)):
        assert not timesheet.plan(now, ONLY_HOURS, hours_book(agent=recorded)).hours_reset


def test_the_next_ask_opens_the_next_instance_and_its_record_updates_the_topics_row():
    """Reset on the 27th; a day cleared and asked about again on the 28th; answered. The
    topic's row exists, so its cell is rewritten in place — the tab does not grow a row per
    instance."""
    again = {"2026-12-21": (ASKED_AT, ""), "2026-12-22": ("2026-12-28T18:00:00+01:00", ""),
             "reset:hours": (STAMP, "")}
    still_open = hours_book({**DONE, "2026-12-22": ""}, again)
    assert not timesheet.plan(zurich(2026, 12, 28, 18, 10), ONLY_HOURS, still_open).hours_reset

    sheet = hours_book(agent=again)
    plan, agent = carry(sheet, ONLY_HOURS, now=zurich(2026, 12, 28, 18, 20))
    assert [route for route, _ in agent.calls] == [HOURS_RESET]
    assert sheet.written == [("_agent", 3, 1, "2026-12-28T18:20:00+01:00")]
    assert sheet.appended == []


def test_a_failed_hours_reset_records_nothing_and_the_next_pass_posts_it_again():
    sheet = hours_book(agent=ASKED)
    plan = timesheet.plan(EVENING, ONLY_HOURS, sheet)
    with pytest.raises(RuntimeError, match="unreachable"):
        timesheet.carry_out(plan, ONLY_HOURS, sheet=sheet, agent=FakeAgent(fail=True))
    assert sheet.untouched and not plan.hours_reset_posted
    assert timesheet.plan(zurich(2026, 12, 27, 19, 10), ONLY_HOURS, sheet).hours_reset


def test_a_day_asked_about_that_aged_out_unanswered_does_not_hold_the_reset_back():
    """Asked on 12-08, never answered, and now older than `backfillDays`: nobody is chasing it
    and nothing more will be said about it, so the conversation it belonged to is over."""
    hours = {"2026-12-08": "", **DONE}
    sheet = hours_book(hours, {"2026-12-08": ("2026-12-10T18:00:00+01:00", ""), **ASKED})
    plan = timesheet.plan(EVENING, ONLY_HOURS, sheet)
    assert plan.outstanding == [] and plan.hours_reset


def test_a_day_with_no_row_is_not_an_open_question():
    hours = {key: value for key, value in DONE.items() if key != "2026-12-15"}
    plan = timesheet.plan(EVENING, ONLY_HOURS, hours_book(hours, ASKED))
    assert plan.missing_rows == [d("2026-12-15")] and plan.hours_reset


def test_a_reset_row_that_does_not_read_as_a_time_is_no_reset_and_is_written_over():
    sheet = hours_book(agent={**ASKED, "reset:hours": ("yes", "")})
    _, agent = carry(sheet, ONLY_HOURS)
    assert [route for route, _ in agent.calls] == [HOURS_RESET]
    assert sheet.written == [("_agent", 3, 1, STAMP)]


# --- the pay topic --------------------------------------------------------------------------

def test_the_pay_reset_is_posted_when_the_recapped_month_is_paid():
    sheet = book(agent=NOV_SENT, paid={11: PAID_ON})
    plan, agent = carry(sheet, ONLY_PAY)
    assert agent.calls == [(PAY_RESET, {"event": "payment_complete",
                                        "event_type": "payment_complete", "timesheet": "home"})]
    assert plan.pay_reset_posted and sheet.appended == [("_agent", ["reset:pay", STAMP, ""])]
    assert sheet.written == []


def test_a_month_paid_before_it_was_ever_asked_about_still_ends_the_instance():
    """The recap itself was a message in the topic."""
    sheet = book(agent={"2026-11": ("", RECAP_AT)}, paid={11: PAID_ON})
    assert timesheet.plan(EVENING, ONLY_PAY, sheet).pay_reset


def test_no_pay_reset_while_a_recapped_month_is_unpaid():
    sheet = book(agent=NOV_SENT)
    plan, agent = carry(sheet, ONLY_PAY, now=zurich(2026, 12, 27, 8))    # before the pay hour
    assert plan.unpaid and not plan.pay_reset and agent.calls == []
    plan, agent = carry(book(agent=NOV_SENT), ONLY_PAY)                  # and after: it asks
    assert [route for route, _ in agent.calls] == ["cleaning-pay-ask"]
    assert plan.pay_asked and not plan.pay_reset_posted


def test_one_paid_month_is_not_enough_while_another_recapped_month_is_unpaid():
    january = zurich(2027, 1, 20, 12)
    rows = {"2026-11": (PAY_ASKED_AT, RECAP_AT),
            "2026-12": ("2027-01-20T09:00:00+01:00", "2027-01-13T09:00:00+01:00")}
    more = {"2027": year_tab({}, year=2027)}
    plan = timesheet.plan(january, ONLY_PAY, book(agent=rows, paid={11: PAID_ON}, more=more))
    assert [r.month for r in plan.unpaid] == ["2026-12"] and not plan.pay_reset
    # Both paid: one reset for the instance, not one per month.
    sheet = book(agent=rows, paid={11: PAID_ON, 12: serial(d("2027-01-20"))}, more=more)
    _, agent = carry(sheet, ONLY_PAY, now=january)
    assert [route for route, _ in agent.calls] == [PAY_RESET]
    assert [row[0] for _, row in sheet.appended] == ["reset:pay"]


def test_the_pay_reset_is_once_per_instance_and_a_later_month_is_the_next_one():
    rows = {**NOV_SENT, "reset:pay": (STAMP, "")}
    sheet = book(agent=rows, paid={11: PAID_ON})
    plan, agent = carry(sheet, ONLY_PAY, now=zurich(2026, 12, 28, 9))
    assert not plan.pay_reset and agent.calls == [] and sheet.untouched

    # December is recapped in January — after the reset — and then paid.
    january = zurich(2027, 1, 20, 12)
    rows["2026-12"] = ("", "2027-01-13T09:00:00+01:00")
    more = {"2027": year_tab({}, year=2027)}
    unpaid = book(agent=rows, paid={11: PAID_ON}, more=more)
    assert not timesheet.plan(january, ONLY_PAY, unpaid).pay_reset
    sheet = book(agent=rows, paid={11: PAID_ON, 12: serial(d("2027-01-20"))}, more=more)
    _, agent = carry(sheet, ONLY_PAY, now=january)
    assert [route for route, _ in agent.calls] == [PAY_RESET]
    # The topic's row is rewritten in place (row 2: after the header and November's).
    assert sheet.written == [("_agent", 2, 1, "2027-01-20T12:00:00+01:00")]
    assert sheet.appended == []


def test_clearing_paid_after_a_reset_reopens_the_instance():
    """`paid` cleared: the pay question starts again, and that question is a new conversation
    to end. Without a question since the reset there is nothing to end."""
    quiet = {**NOV_SENT, "reset:pay": (STAMP, "")}
    assert not timesheet.plan(zurich(2026, 12, 29, 12), ONLY_PAY,
                              book(agent=quiet, paid={11: PAID_ON})).pay_reset
    asked_again = {"2026-11": ("2026-12-28T09:00:00+01:00", RECAP_AT), "reset:pay": (STAMP, "")}
    assert timesheet.plan(zurich(2026, 12, 29, 12), ONLY_PAY,
                          book(agent=asked_again, paid={11: PAID_ON})).pay_reset


def test_no_pay_reset_in_the_pass_that_sends_a_recap_but_one_before_it():
    """November is paid; December's recap is due on the 13th of January at 09:00. A reset in
    the pass that sends it would land behind the recap and wipe the figures the owner is about
    to be asked about. A reset in the night before it is exactly what is wanted."""
    december = {"2026-12-07": 3, "2026-12-08": 3, "2026-12-14": 3, "2026-12-15": 3,
                "2026-12-21": 3, "2026-12-22": 3, "2026-12-28": 3, "2026-12-29": 3}
    more = {"2027": year_tab({}, year=2027)}

    def january(hour):
        return zurich(2027, 1, 13, hour)

    night = book(december, NOV_SENT, paid={11: PAID_ON}, more=more)
    plan, agent = carry(night, ONLY_PAY, now=january(3))
    assert plan.recap.state == timesheet.RECAP_DUE and plan.recap_due == []
    assert [route for route, _ in agent.calls] == [PAY_RESET]

    morning = book(december, NOV_SENT, paid={11: PAID_ON}, more=more)
    plan, agent = carry(morning, ONLY_PAY, now=january(9))
    assert [route for route, _ in agent.calls] == ["cleaning-pay-recap"]
    assert plan.recaps_sent == ["2026-12"] and not plan.pay_reset_posted
    assert not any(row[0] == "reset:pay" for _, row in morning.appended)


def test_a_failed_pay_reset_records_nothing_and_the_next_pass_posts_it_again():
    sheet = book(agent=NOV_SENT, paid={11: PAID_ON})
    plan = timesheet.plan(EVENING, ONLY_PAY, sheet)
    with pytest.raises(RuntimeError, match="unreachable"):
        timesheet.carry_out(plan, ONLY_PAY, sheet=sheet, agent=FakeAgent(fail=True))
    assert sheet.untouched and not plan.pay_reset_posted
    assert timesheet.plan(zurich(2026, 12, 27, 19, 10), ONLY_PAY, sheet).pay_reset


def test_a_recapped_month_whose_row_cannot_be_read_holds_the_pay_reset_back():
    """Nobody knows whether it is paid. (The pass is failed for it anyway.)"""
    grid = year_tab(DONE, MONTHS, paid={11: PAID_ON}, year=2026)
    grid[11][layout.MONTH] = "November"                       # no longer a date: no row for it
    sheet = FakeSheet({"2026": grid, "_agent": agent_tab(NOV_SENT)})
    plan = timesheet.plan(EVENING, ONLY_PAY, sheet)
    assert plan.blocked and not plan.pay_reset


def test_a_recapped_month_whose_tab_is_gone_neither_resets_nor_blocks_a_reset():
    january = zurich(2027, 2, 20, 12)
    rows = {**NOV_SENT, "2026-12": ("", "2027-01-13T09:00:00+01:00"),
            "2027-01": ("", "2027-02-17T09:00:00+01:00")}
    gone = FakeSheet({"2027": year_tab({}, year=2027), "_agent": agent_tab(rows)})
    assert not timesheet.plan(january, ONLY_PAY, gone).pay_reset     # January is unpaid
    paid = FakeSheet({"2027": year_tab({}, year=2027, paid={1: serial(d("2027-02-18"))}),
                      "_agent": agent_tab(rows)})
    assert timesheet.plan(january, ONLY_PAY, paid).pay_reset


# --- both, and the order --------------------------------------------------------------------

def test_the_resets_come_last_and_each_is_recorded_before_the_next_is_attempted():
    """Hours finished, pay not: the pay question goes out, then the hours reset. And a pay
    reset that fails leaves the hours reset recorded."""
    sheet = book(agent={**ASKED, **NOV_SENT})
    _, agent = carry(sheet, BOTH)
    assert [route for route, _ in agent.calls] == ["cleaning-pay-ask", HOURS_RESET]

    class RefusingPayReset(FakeAgent):
        def notify(self, *, route, body):
            if route == PAY_RESET:
                raise RuntimeError("the agent refused the notification: HTTP 404")
            super().notify(route=route, body=body)

    sheet = book(agent={**ASKED, **NOV_SENT}, paid={11: PAID_ON})
    plan = timesheet.plan(EVENING, BOTH, sheet)
    with pytest.raises(RuntimeError, match="HTTP 404"):
        timesheet.carry_out(plan, BOTH, sheet=sheet, agent=RefusingPayReset())
    assert sheet.appended == [("_agent", ["reset:hours", STAMP, ""])]
    assert plan.hours_reset_posted and not plan.pay_reset_posted


def test_planning_a_reset_writes_and_posts_nothing():
    sheet = book(agent={**ASKED, **NOV_SENT}, paid={11: PAID_ON})
    plan = timesheet.plan(EVENING, BOTH, sheet)
    assert plan.hours_reset and plan.pay_reset and sheet.untouched
    assert not plan.hours_reset_posted and not plan.pay_reset_posted


def test_tabs_that_do_not_exist_yet_mean_no_reset():
    plan = timesheet.plan(EVENING, BOTH, FakeSheet({}))
    assert plan.create and not plan.hours_reset and not plan.pay_reset


# --- an `_agent` tab that predates the change ------------------------------------------------

def test_a_live_agent_tab_from_before_the_change_takes_the_record_without_being_altered():
    """The tab as the controller created it before resets existed, with what it had recorded
    by then. Its first qualifying pass posts each reset once; the record is an appended row as
    wide as the tab, and row 1 is not written, not extended and not re-created."""
    grid = agent_tab({**ASKED, **NOV_SENT})
    assert grid[0] == ["key", "asked_at", "recap_sent_at"]
    before = [row[:] for row in grid]
    sheet = FakeSheet({"2026": year_tab(DONE, MONTHS, paid={11: PAID_ON}, year=2026),
                       "_agent": grid})
    _, agent = carry(sheet, BOTH)
    assert [route for route, _ in agent.calls] == [HOURS_RESET, PAY_RESET]
    assert sheet.appended == [("_agent", ["reset:hours", STAMP, ""]),
                              ("_agent", ["reset:pay", STAMP, ""])]
    assert sheet.written == [] and sheet.written_together == [] and sheet.created == []
    assert sheet.tabs["_agent"] == before
    # The tab a NEW spreadsheet gets is the same three headers: there is one shape, not two.
    assert layout.agent_tab() == [before[0]]


def test_the_record_follows_the_headers_wherever_an_owner_moved_them():
    grid = [["recap_sent_at", "note", "key", "asked_at"],
            ["", "", "2026-12-21", ASKED_AT], ["", "", "2026-12-22", ASKED_AT]]
    grid.append([RECAP_AT, "", "2026-11", PAY_ASKED_AT])
    sheet = FakeSheet({"2026": year_tab(DONE, MONTHS, paid={11: PAID_ON}, year=2026),
                       "_agent": grid})
    carry(sheet, BOTH)
    assert sheet.appended == [("_agent", ["", "", "reset:hours", STAMP]),
                              ("_agent", ["", "", "reset:pay", STAMP])]


def test_the_reset_rows_are_invisible_to_everything_that_read_the_tab_before():
    """A reset row is keyed by neither a date nor a month. The hours ask, the last-asked time,
    the recaps and the agent tool's list of unpaid months read the tab exactly as they did —
    which is also what the code deployed BEFORE this change does with a tab that has them."""
    resets = {"reset:hours": ("2026-12-27T23:00:00+01:00", ""),
              "reset:pay": ("2026-12-27T23:00:00+01:00", "")}
    for hours, paid in ((OPEN, None), (DONE, {11: PAID_ON})):
        plain = timesheet.plan(EVENING, spec(), book(hours, {**ASKED, **NOV_SENT}, paid=paid))
        with_rows = timesheet.plan(EVENING, spec(),
                                   book(hours, {**ASKED, **NOV_SENT, **resets}, paid=paid))
        for name in ("outstanding", "ask", "last_asked", "recap_due", "blocked"):
            assert getattr(with_rows, name) == getattr(plain, name), name
        assert [r.month for r in with_rows.pay_ask] == [r.month for r in plain.pay_ask]
        assert [(r.month, r.state, r.sent_at, r.asked_at) for r in with_rows.recaps] == [
            (r.month, r.state, r.sent_at, r.asked_at) for r in plain.recaps]

    sheet = book(DONE, {**NOV_SENT, **resets})
    assert timesheet.unpaid_months(timesheet.Reader(sheet), spec(), EVENING) == ["2026-11"]
