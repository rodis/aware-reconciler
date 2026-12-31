"""Tests for resolving `await` signals (ADR 0012).

Correlation is the whole risk here. A finder that matches too loosely lets one cycle's
approval close another's gate — and with a monthly invoice and an ad-hoc bonus able to be
open at once, that is not hypothetical.
"""

from decimal import Decimal

import pytest

from reconciler.core import EVIDENCE_TIME_KEY, Cycle, Milestone
from reconciler.finder import NeonEvents, OwnerAnswerFinder, SignalFinder
from reconciler.owner_answers import Answer

APPROVED = "email_labeled_invoice_approved"


class FakeSignals:
    """Answers `signals(name, since)` from a scripted list of (ts, body)."""

    def __init__(self, events):
        self.events = events
        self.asked: list[tuple[str, int]] = []

    def signals(self, name, since):
        self.asked.append((name, since))
        return [(ts, body) for ts, body in self.events
                if body.get("name", name) == name and ts >= since]


def _finder(source):
    """A finder over recorded events — the matcher is shared with the Gmail source."""
    return SignalFinder(NeonEvents(source))


def _cycle(key="dh_invoice_2026_007"):
    return Cycle(key=key, process="dreamhost_invoice", user_id="rods", opened_at=1000)


def _requested(subject, ts=2000):
    return {"approval_requested": Milestone("approval_requested", ts, {"subject": subject})}


def _mail(ts, subject, **extra):
    return (ts, {"subject": subject, "label": "aware/invoice-approved", **extra})


# --- the happy path -----------------------------------------------------------------------

def test_a_labelled_mail_satisfies_the_gate():
    signals = FakeSignals([_mail(2100, "Invoice 7 — please check and approve")])
    finder = _finder(signals)

    found = finder.find(
        {"event": APPROVED, "correlate_on": "subject"},
        _cycle(), 2000, _requested("Invoice 7 — please check and approve"))

    assert found["matched_at"] == 2100
    assert found["evidence"]["label"] == "aware/invoice-approved"


def test_nothing_labelled_means_still_waiting():
    finder = _finder(FakeSignals([]))
    found = finder.find({"event": APPROVED, "correlate_on": "subject"},
                        _cycle(), 2000, _requested("Invoice 7"))
    assert found is None


# --- correlation keeps concurrent cycles apart ---------------------------------------------

def test_another_cycles_approval_does_not_close_this_gate():
    """A monthly invoice and a Christmas bonus can be open at once. The bonus being approved
    must not advance the monthly one."""
    signals = FakeSignals([_mail(2100, "Invoice 12 — please check and approve")])
    finder = _finder(signals)

    found = finder.find({"event": APPROVED, "correlate_on": "subject"},
                        _cycle(), 2000, _requested("Invoice 7 — please check and approve"))

    assert found is None


def test_the_right_mail_is_picked_out_of_several():
    signals = FakeSignals([
        _mail(2100, "Invoice 12 — please check and approve"),
        _mail(2200, "Invoice 7 — please check and approve"),
        _mail(2300, "Invoice 13 — please check and approve"),
    ])
    found = _finder(signals).find(
        {"event": APPROVED, "correlate_on": "subject"},
        _cycle(), 2000, _requested("Invoice 7 — please check and approve"))

    assert found["matched_at"] == 2200


def test_without_something_to_correlate_against_nothing_matches():
    """Fail closed. Matching on "any approval at all" is exactly the bug this guards."""
    signals = FakeSignals([_mail(2100, "Invoice 7")])
    found = _finder(signals).find(
        {"event": APPROVED, "correlate_on": "subject"}, _cycle(), 2000, {})
    assert found is None


def test_correlation_uses_the_most_recent_request():
    """A resent request must correlate against what it last said, not what it first said."""
    milestones = {
        "approval_requested": Milestone("approval_requested", 2000, {"subject": "Invoice 7 v1"}),
        "approval_resent": Milestone("approval_resent", 3000, {"subject": "Invoice 7 v2"}),
    }
    signals = FakeSignals([_mail(3100, "Invoice 7 v1"), _mail(3200, "Invoice 7 v2")])

    found = _finder(signals).find(
        {"event": APPROVED, "correlate_on": "subject"}, _cycle(), 3000, milestones)

    assert found["evidence"]["subject"] == "Invoice 7 v2"


# --- the time window ------------------------------------------------------------------------

def test_slack_lets_the_mail_we_sent_ourselves_match():
    """The connector's event time is the mail's `Date` header — roughly when the request went
    out, not when the label was applied. A strict `>= since` would never match it."""
    signals = FakeSignals([_mail(1995, "Invoice 7")])   # 5s BEFORE the milestone

    found = _finder(signals).find(
        {"event": APPROVED, "correlate_on": "subject", "slack_seconds": 900},
        _cycle(), 2000, _requested("Invoice 7"))

    assert found is not None
    assert signals.asked == [(APPROVED, 1100)]          # 2000 - 900


def test_slack_never_produces_a_negative_lower_bound():
    signals = FakeSignals([])
    _finder(signals).find(
        {"event": APPROVED, "slack_seconds": 900}, _cycle(), 100, {})
    assert signals.asked == [(APPROVED, 0)]


def test_evidence_older_than_the_window_is_not_matched():
    signals = FakeSignals([_mail(500, "Invoice 7")])
    found = _finder(signals).find(
        {"event": APPROVED, "correlate_on": "subject", "slack_seconds": 60},
        _cycle(), 2000, _requested("Invoice 7"))
    assert found is None


# --- plain field filters ---------------------------------------------------------------------

def test_where_filters_on_equality():
    signals = FakeSignals([
        _mail(2100, "s", from_domain="spam.example"),
        _mail(2200, "s", from_domain="dreamhost.com"),
    ])
    found = _finder(signals).find(
        {"event": APPROVED, "where": {"from_domain": "dreamhost.com"}}, _cycle(), 2000, {})
    assert found["matched_at"] == 2200


def test_where_and_correlation_both_apply():
    signals = FakeSignals([
        _mail(2100, "Invoice 7", from_domain="spam.example"),
        _mail(2200, "Invoice 9", from_domain="dreamhost.com"),
        _mail(2300, "Invoice 7", from_domain="dreamhost.com"),
    ])
    found = _finder(signals).find(
        {"event": APPROVED, "correlate_on": "subject",
         "where": {"from_domain": "dreamhost.com"}},
        _cycle(), 2000, _requested("Invoice 7"))
    assert found["matched_at"] == 2300


# --- event time is the evidence's, not the run's ------------------------------------------

def test_a_satisfied_await_is_stamped_with_the_evidence_time():
    """Load-bearing, not tidiness. DreamHost's payment mails arrive ~3h apart (submitted
    15:17, processed 18:12) — both between two runs of a daily reconciler. If the submitted
    milestone carried the RUN's clock, the processed stage would look from the next morning
    and never see the 18:12 mail, stalling in a way that looks like patient waiting."""
    from reconciler.adapters.gateway import event_time

    submitted_at = 1784301420          # 2026-07-15 15:17
    noticed_at = submitted_at + 60_000  # the run that noticed, next day

    found = _finder(FakeSignals([(submitted_at, {"subject": "Invoice 7"})])).find(
        {"event": APPROVED, "correlate_on": "subject"},
        _cycle(), submitted_at - 100, _requested("Invoice 7"))

    assert event_time(found, noticed_at) == submitted_at


def test_an_act_payload_is_stamped_with_now():
    from reconciler.adapters.gateway import event_time
    assert event_time({"lines": []}, 4242) == 4242


# --- owner answers: the invoice's two gates ---------------------------------------------------

class FakeAnswers:
    """An `AnswerStore` answering from scripted rows, recording which cycle it was asked for."""

    def __init__(self, *rows, fail=None):
        self.rows = list(rows)
        self.asked = []
        self.fail = fail

    def answers(self, cycle_key):
        self.asked.append(cycle_key)
        if self.fail:
            raise self.fail
        return [row for row in self.rows if row.cycle_key == cycle_key]


KEY = "dh_invoice_2026_007"
FIGURES = {"source": "owner_answer", "answer": "figures_approved"}
PDF_SIGNAL = {"source": "owner_answer", "answer": "pdf_approved"}


def _answer(row_id, kind, recorded_at=5000, cycle_key=KEY, **fields):
    return Answer(id=row_id, cycle_key=cycle_key, kind=kind, recorded_at=recorded_at, **fields)


def _added(row_id, description, amount, **kw):
    return _answer(row_id, "line_added", description=description, amount=Decimal(amount), **kw)


def _find(signal, *rows, since=10**12, cycle_key=KEY):
    return OwnerAnswerFinder(FakeAnswers(*rows)).find(signal, _cycle(cycle_key), since, {})


def test_nothing_recorded_means_still_waiting():
    assert _find(FIGURES) is None
    assert _find(FIGURES, _added(1, "Train", "45.20")) is None


def test_a_recorded_approval_closes_its_gate_stamped_with_the_answers_time():
    """Not the pass's time: the fact happened when the owner said yes. And `since` plays no
    part — it is far in the future here and the approval is still found."""
    found = _find(FIGURES, _answer(3, "figures_approved", recorded_at=5000))
    assert found == {"matched": "owner_answer", "matched_at": 5000,
                     "answer": "figures_approved", "answer_id": 3, "owner_lines": []}
    assert EVIDENCE_TIME_KEY == "matched_at"


def test_each_gate_is_closed_only_by_its_own_answer():
    assert _find(PDF_SIGNAL, _answer(3, "figures_approved")) is None
    assert _find(FIGURES, _answer(3, "pdf_approved")) is None
    assert _find(PDF_SIGNAL, _answer(3, "figures_approved"), _answer(9, "pdf_approved", 7000)) == {
        "matched": "owner_answer", "matched_at": 7000, "answer": "pdf_approved", "answer_id": 9}


def test_an_approval_for_another_cycle_never_closes_this_one():
    """Two invoices open at once — a monthly and a bonus — share the topic. The cycle key is
    the whole tie."""
    other = _answer(3, "figures_approved", cycle_key="dh_invoice_2026_013")
    store = FakeAnswers(other)
    assert OwnerAnswerFinder(store).find(FIGURES, _cycle(KEY), 0, {}) is None
    assert store.asked == [KEY]
    assert _find(FIGURES, other, cycle_key="dh_invoice_2026_013") is not None


def test_the_figures_approval_carries_the_lines_standing_when_it_was_given():
    found = _find(FIGURES,
                  _added(1, "Train", "45.20"),
                  _added(2, "Hotel", "230.50"),
                  _answer(3, "line_withdrawn", withdraws=2),
                  _added(4, "Bonus", "2000"),
                  _answer(5, "figures_approved", recorded_at=6000))
    assert found["owner_lines"] == [
        {"id": 1, "description": "Train", "amount": "45.20", "kind": "manual"},
        {"id": 4, "description": "Bonus", "amount": "2000", "kind": "manual"}]
    # Not under `lines`: `compute.total` sums every `lines` it finds.
    assert "lines" not in found


def test_a_line_recorded_after_the_approval_is_not_part_of_it():
    """The tools refuse one; if a row lands anyway it must not reach an invoice whose figures
    were approved without it. The same holds for a late withdrawal."""
    found = _find(FIGURES,
                  _added(1, "Train", "45.20"),
                  _answer(2, "figures_approved"),
                  _added(3, "Late", "999"),
                  _answer(4, "line_withdrawn", withdraws=1))
    assert [line["description"] for line in found["owner_lines"]] == ["Train"]


def test_the_first_approval_is_the_one_that_counts():
    found = _find(FIGURES, _answer(2, "figures_approved", 5000), _added(3, "Late", "1"),
                  _answer(4, "figures_approved", 9000))
    assert (found["answer_id"], found["matched_at"], found["owner_lines"]) == (2, 5000, [])


def test_an_unreachable_store_raises_rather_than_reading_as_not_answered():
    finder = OwnerAnswerFinder(FakeAnswers(fail=RuntimeError("mysql is down")))
    with pytest.raises(RuntimeError, match="mysql is down"):
        finder.find(FIGURES, _cycle(), 0, {})


@pytest.mark.parametrize("answer", [None, "yes", "line_added", "approved"])
def test_a_gate_waiting_for_an_answer_nobody_can_record_is_a_definition_error(answer):
    signal = {"source": "owner_answer", **({"answer": answer} if answer else {})}
    with pytest.raises(ValueError, match="figures_approved"):
        _find(signal, _answer(1, "figures_approved"))


def test_the_reply_gate_is_gone():
    """A `reply:` block used to make `SignalFinder` search Sent mail for a yes. It is not read
    any more; nothing in the shipped process carries one."""
    import inspect

    from reconciler import finder

    source = inspect.getsource(finder.SignalFinder)
    assert "reply" not in source and "thread_replies" not in source
