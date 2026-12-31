"""Tests for the stage actions (ADR 0012).

Both money bugs in the prior art lived here — the LLM weekday count and the decimal parse —
so these are the assertions that say the rebuild is actually better, not merely different.
"""

from datetime import date

import pytest

from reconciler.actions import (
    ActionContext,
    Services,
    build_action,
    register_action,
    registered_actions,
)
from reconciler.actions.lines import business_days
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
    assert {"lines.worked_days", "lines.from_answers", "compute.total"} <= set(registered_actions())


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


# --- lines.from_answers: the lines the owner added before approving ------------------------

def _approved(*rows):
    return {"data_approved": Milestone("data_approved", 1, {"owner_lines": list(rows)})}


def _from_answers(*rows):
    return build_action("lines.from_answers")(
        _ctx(milestones=_approved(*rows), config={"evidence_of": "data_approved"}))


def test_an_approval_with_no_added_lines_contributes_none():
    assert _from_answers() == {"lines": []}


def test_added_lines_become_manual_lines_in_order():
    result = _from_answers({"id": 4, "description": "Train", "amount": "45.20", "kind": "manual"},
                           {"id": 6, "description": "Bonus", "amount": "2000.00"})
    assert result["lines"] == [
        {"description": "Train", "amount": "45.20", "kind": "manual"},
        {"description": "Bonus", "amount": "2000.00", "kind": "manual"}]


def test_the_lines_are_summed_by_the_total_and_only_once():
    """The gate's milestone carries them under `owner_lines`, NOT `lines`: `compute.total`
    sums every `lines` it finds, so the same rows under both names would be billed twice."""
    gate = _approved({"id": 4, "description": "Train", "amount": "45.20"})
    milestones = {**gate, "manual_lines": Milestone("manual_lines", 2, build_action(
        "lines.from_answers")(_ctx(milestones=gate, config={"evidence_of": "data_approved"})))}
    assert build_action("compute.total")(_ctx(milestones=milestones))["total"] == "45.20"


def test_a_gate_recorded_without_lines_is_no_lines_not_a_crash():
    milestones = {"data_approved": Milestone("data_approved", 1, {"answer": "figures_approved"})}
    assert build_action("lines.from_answers")(
        _ctx(milestones=milestones, config={"evidence_of": "data_approved"})) == {"lines": []}


def test_from_answers_needs_to_be_told_which_gate():
    with pytest.raises(ValueError, match="evidence_of"):
        build_action("lines.from_answers")(_ctx(milestones=_approved(), config={}))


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
