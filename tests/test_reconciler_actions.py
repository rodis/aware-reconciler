"""Tests for the stage actions (ADR 0012).

Both money bugs in the prior art lived here — the LLM weekday count and the decimal parse —
so these are the assertions that say the rebuild is actually better, not merely different.
"""

from datetime import date
from decimal import Decimal

import pytest

from reconciler.actions import (
    ActionContext,
    Services,
    build_action,
    register_action,
    registered_actions,
)
from reconciler.actions.lines import business_days, parse_expenses
from reconciler.core import Cycle, Milestone


def _cycle(**context):
    return Cycle(key="dh_invoice_2026_004", process="dreamhost_invoice",
                 user_id="u", opened_at=1000, context=context)


def _ctx(cycle=None, milestones=None, config=None, services=None):
    return ActionContext(
        cycle=cycle or _cycle(),
        milestones=milestones or {},
        config=config or {},
        services=services or Services(),
    )


# --- the registry ------------------------------------------------------------------------

def test_the_builtin_actions_are_registered():
    assert {"lines.worked_days", "lines.from_reply", "compute.total"} <= set(registered_actions())


def test_an_unknown_action_names_what_is_available():
    with pytest.raises(KeyError, match="registered:"):
        build_action("lines.invented")


def test_registering_a_duplicate_is_refused():
    with pytest.raises(ValueError, match="already registered"):
        register_action("compute.total")(lambda ctx: {})


# --- business_days: arithmetic, not an LLM -----------------------------------------------

@pytest.mark.parametrize("year,month,day,expected", [
    (2026, 4, 30, 22),    # April 2026 — starts Wednesday
    (2026, 3, 31, 22),    # March 2026 — starts Sunday
    (2026, 2, 28, 20),    # February 2026 — starts Sunday
    (2026, 8, 31, 21),    # August 2026 — starts Saturday
])
def test_weekday_counts_for_whole_months(year, month, day, expected):
    assert business_days(date(year, month, 1), date(year, month, day)) == expected


def test_a_single_weekend_day_counts_nothing():
    assert business_days(date(2026, 4, 4), date(2026, 4, 4)) == 0


def test_a_single_weekday_counts_one():
    assert business_days(date(2026, 4, 6), date(2026, 4, 6)) == 1


def test_an_inverted_range_is_zero_not_negative():
    assert business_days(date(2026, 4, 10), date(2026, 4, 1)) == 0


# --- lines.worked_days --------------------------------------------------------------------

def test_a_bonus_cycle_produces_no_worked_days_line():
    """The Christmas bonus: no worked period, so no line — and nothing branches on it."""
    result = build_action("lines.worked_days")(_ctx(config={"day_rate": 800}))
    assert result == {"lines": []}


def test_a_monthly_cycle_produces_one_priced_line():
    cycle = _cycle(worked_period={"start": "2026-04-01", "end": "2026-04-30"})
    result = build_action("lines.worked_days")(
        _ctx(cycle=cycle, config={"day_rate": 800, "hours_per_day": 8})
    )

    assert result["days"] == 22
    assert result["hours"] == 176
    (line,) = result["lines"]
    assert line["amount"] == "17600"          # 22 x 800, exact
    assert line["kind"] == "worked_days"
    assert "April 2026" in line["description"]


def test_the_day_rate_is_required_never_defaulted():
    # A silently-defaulted rate would produce a plausible, wrong invoice.
    cycle = _cycle(worked_period={"start": "2026-04-01", "end": "2026-04-30"})
    with pytest.raises(KeyError):
        build_action("lines.worked_days")(_ctx(cycle=cycle))


# --- lines.from_reply: expenses typed into the approval reply ------------------------------

def _approved(*bodies):
    """A `data_approved` milestone carrying the thread the gate matched, oldest reply first."""
    return {"data_approved": Milestone("data_approved", 1, {"thread_replies": [
        {"upstream_id": f"r{i}", "body": body} for i, body in enumerate(bodies)]})}


def _from_reply(*bodies):
    return build_action("lines.from_reply")(
        _ctx(milestones=_approved(*bodies), config={"evidence_of": "data_approved"}))


def test_an_approval_carrying_no_expenses_contributes_nothing():
    assert _from_reply("yes")["lines"] == []


def test_an_expenses_section_becomes_lines():
    result = _from_reply("yes\n\nExpenses\nFlight to Zurich | 420\nHotel | 230.50\n")

    assert result["lines"] == [
        {"description": "Flight to Zurich", "amount": "420", "kind": "manual"},
        {"description": "Hotel", "amount": "230.50", "kind": "manual"},
    ]
    assert result["problems"] == []


def test_expenses_sent_in_an_earlier_no_reply_still_count():
    """The reason the whole thread is read: you answer "no" with a correction and approve
    later. A non-yes reply never closed the gate, and still does not."""
    result = _from_reply("no\n\nExpenses\nTaxi | 20\n", "yes")
    assert [line["description"] for line in result["lines"]] == ["Taxi"]


def test_a_quoted_earlier_reply_is_not_billed_twice():
    """Mail clients quote. Read the quoted text and the second reply re-bills the first
    reply's rows — the one failure mode thread-wide parsing introduces."""
    result = _from_reply(
        "no\n\nExpenses\nTaxi | 20\n",
        ("yes\n\n"
         "On Mon, 1 Dec 2026 at 09:23, Aware <aware@example.com> wrote:\n"
         "> no\n>\n> Expenses\n> Taxi | 20\n"),
    )
    assert [line["amount"] for line in result["lines"]] == ["20"]


def test_an_outlook_style_quote_block_is_cut_too():
    result = _from_reply("yes\n\n-----Original Message-----\nExpenses\nTaxi | 20\n")
    assert result["lines"] == []


def test_the_same_message_listed_twice_is_read_once():
    milestones = {"data_approved": Milestone("data_approved", 1, {"thread_replies": [
        {"upstream_id": "r1", "body": "Expenses\nTaxi | 20\n"},
        {"upstream_id": "r1", "body": "Expenses\nTaxi | 20\n"}]})}
    result = build_action("lines.from_reply")(
        _ctx(milestones=milestones, config={"evidence_of": "data_approved"}))
    assert len(result["lines"]) == 1


def test_two_rows_with_the_same_description_both_survive():
    """The prior art wrote `invoice_amount_extra_<description>` as a Redis key, so two rows
    described "travel" silently overwrote each other — and the prefix-sum never noticed."""
    result = _from_reply("Expenses\ntravel | 40.00\ntravel | 60.00\n")
    assert [line["amount"] for line in result["lines"]] == ["40.00", "60.00"]


def test_an_unreadable_amount_is_reported_rather_than_raised():
    """A raise inside an `act` ends the pass, stalling the invoice in the one way nothing
    downstream can tell apart from legitimately waiting."""
    result = _from_reply("Expenses\nFlight | 420\nTaxi | 1,234\n")

    assert [line["description"] for line in result["lines"]] == ["Flight"]
    (problem,) = result["problems"]
    assert problem["row"] == "Taxi | 1,234"
    assert problem["message_id"] == "r0"


def test_a_row_with_no_description_is_reported():
    result = _from_reply("Expenses\n | 420\n")
    assert result["lines"] == []
    assert result["problems"][0]["reason"] == "no description"


def test_a_second_separator_is_refused_rather_than_guessed():
    result = _from_reply("Expenses\nFlight | Zurich | 420\n")
    assert result["lines"] == []
    assert "more than one" in result["problems"][0]["reason"]


def test_the_evidence_stage_is_required():
    with pytest.raises(ValueError, match="evidence_of"):
        build_action("lines.from_reply")(_ctx(milestones=_approved("yes"), config={}))


# --- parse_expenses ------------------------------------------------------------------------

@pytest.mark.parametrize("header", ["Expenses", "expenses", "EXPENSES", "Expenses:"])
def test_the_header_is_matched_leniently(header):
    lines, _ = parse_expenses(f"{header}\nTaxi | 20\n")
    assert [line.description for line in lines] == ["Taxi"]


def test_a_blank_line_between_the_header_and_the_rows_is_tolerated():
    lines, _ = parse_expenses("Expenses\n\nTaxi | 20\n")
    assert len(lines) == 1


def test_the_section_ends_at_the_first_line_that_is_not_a_row():
    lines, problems = parse_expenses("Expenses\nTaxi | 20\n\nThanks!\nsent from my phone\n")
    assert [line.description for line in lines] == ["Taxi"]
    assert problems == []


def test_a_negative_amount_is_a_credit_not_an_error():
    lines, problems = parse_expenses("Expenses\nRefund | -45\n")
    assert problems == []
    assert lines[0].amount == Decimal("-45")


def test_a_currency_symbol_in_the_amount_is_stripped():
    lines, _ = parse_expenses("Expenses\nHotel | $230.50\n")
    assert lines[0].amount == Decimal("230.50")


def test_prose_with_no_header_yields_nothing():
    assert parse_expenses("yes, looks right to me | thanks") == ([], [])


# --- compute.total ------------------------------------------------------------------------

def _milestone(stage, lines):
    return Milestone(stage=stage, timestamp=1, payload={"lines": lines})


def test_the_total_sums_lines_from_every_producer():
    milestones = {
        "computed_lines": _milestone("computed_lines", [
            {"description": "Consulting", "amount": "18400", "kind": "worked_days"}]),
        "manual_lines": _milestone("manual_lines", [
            {"description": "Coursera", "amount": "239.4", "kind": "manual"},
            {"description": "Travel", "amount": "340.00", "kind": "manual"}]),
    }

    result = build_action("compute.total")(_ctx(milestones=milestones))

    assert result["total"] == "18979.40"
    assert result["line_count"] == 3
    assert result["currency"] == "EUR"


def test_a_bonus_invoice_totals_its_single_line():
    milestones = {
        "computed_lines": _milestone("computed_lines", []),
        "manual_lines": _milestone("manual_lines", [
            {"description": "Christmas bonus", "amount": "2000", "kind": "manual"}]),
    }
    result = build_action("compute.total")(_ctx(milestones=milestones))
    assert result["total"] == "2000.00"
    assert result["line_count"] == 1


def test_an_invoice_with_no_lines_totals_zero():
    result = build_action("compute.total")(_ctx(milestones={}))
    assert result["total"] == "0.00"
    assert result["line_count"] == 0


def test_grouped_amounts_are_not_truncated_by_the_total():
    """End-to-end guard on the €1,234.50 → €1.23 bug."""
    milestones = {"manual_lines": _milestone("manual_lines", [
        {"description": "Conference", "amount": "1,234.50", "kind": "manual"}])}

    result = build_action("compute.total")(_ctx(milestones=milestones))

    assert result["total"] == "1234.50"


def test_the_total_echoes_its_lines_without_inviting_double_counting():
    """`summed_lines`, not `lines` — the total is itself a milestone, and a second
    aggregator scanning for `lines` would count everything twice."""
    milestones = {"manual_lines": _milestone("manual_lines", [
        {"description": "A", "amount": "10.00", "kind": "manual"}])}

    result = build_action("compute.total")(_ctx(milestones=milestones))

    assert "lines" not in result
    assert len(result["summed_lines"]) == 1

    # Re-summing a set of milestones that already contains a total must not change it.
    milestones["total_computed"] = Milestone("total_computed", 2, result)
    again = build_action("compute.total")(_ctx(milestones=milestones))
    assert again["total"] == "10.00"
