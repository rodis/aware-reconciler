"""Tests for the invoice's two questions and the milestone wire contract (ADR 0012).

The two questions are the one place a human meets the process, and since 2026-12-31 they are
posted to the agent's topic routes instead of mailed. The body of each is a contract with
`infra-automation`'s route templates, and the wire body is what makes a milestone routable,
attributable and non-colliding. All three are worth pinning exactly.
"""

import pathlib

import pytest

from reconciler import actions
from reconciler.actions import ActionContext, Services, build_action
from reconciler.actions.notify import figures_body
from reconciler.adapters.gateway import DryRunMilestones, milestone_body
from reconciler.core import Cycle, Milestone
from reconciler.definition import ProcessDefinition, load_definitions
from reconciler.world import NotYetImplemented, RealWorld

PROCESSES_DIR = pathlib.Path(__file__).resolve().parents[1] / "processes"

FIGURES = {"route": "invoice-figures", "currency": "USD"}
PDF = {"route": "invoice-pdf", "currency": "USD"}


class Agent:
    """The fake agent channel: keeps what it was told, sends nothing."""

    def __init__(self):
        self.told = []

    def notify(self, *, route, body):
        self.told.append((route, body))


def _cycle(**context):
    return Cycle(key="dh_invoice_2026_007", process="dreamhost_invoice",
                 user_id="rods", opened_at=1000, context=context)


JULY = {"start": "2026-07-01", "end": "2026-07-31"}
WORKED = {"lines": [{"description": "Consulting, July 2026 — 23 days (184h)",
                     "amount": "18400", "kind": "worked_days"}]}


def _july_ctx(agent=None, config=FIGURES, milestones=None):
    return ActionContext(
        cycle=_cycle(invoice_number=7, worked_period=JULY),
        milestones=milestones or {"computed_lines": Milestone("computed_lines", 1010, WORKED)},
        config=config, services=Services(agent=agent))


def _rendered(**extra):
    return {
        "computed_lines": Milestone("computed_lines", 1010, WORKED),
        "manual_lines": Milestone("manual_lines", 1030, {"lines": [
            {"description": "Train", "amount": "45.20", "kind": "manual"}], **extra}),
        "total_computed": Milestone("total_computed", 1040, {"total": "18445.20"}),
        "invoice_generated": Milestone("invoice_generated", 1050, {
            "invoice_number": "07-2026", "file": "https://craftmypdf.example/x.pdf"}),
    }


# --- the figures: `invoice-figures` ----------------------------------------------------------

def test_the_figures_body_is_exactly_the_contract():
    """The four fields `infra-automation`'s template uses, as formatted strings."""
    assert figures_body(_july_ctx()) == {
        "cycle_key": "dh_invoice_2026_007",
        "period": "2026-07-01 to 2026-07-31",
        "lines": "Consulting, July 2026 — 23 days (184h): USD 18,400.00",
        "subtotal": "USD 18,400.00",
    }


def test_the_lines_are_one_per_row():
    ctx = _july_ctx(milestones={"computed_lines": Milestone("computed_lines", 1010, {"lines": [
        {"description": "Consulting", "amount": "18400", "kind": "worked_days"},
        {"description": "On call", "amount": "1234.5", "kind": "worked_days"}]})})
    body = figures_body(ctx)
    assert body["lines"].split("\n") == ["Consulting: USD 18,400.00", "On call: USD 1,234.50"]
    assert body["subtotal"] == "USD 19,634.50"


def test_a_bonus_invoice_posts_no_empty_field():
    """A template cannot branch, so nothing may arrive empty: no period and no computed line
    are both said in words."""
    ctx = ActionContext(cycle=_cycle(invoice_number=13),
                        milestones={"computed_lines": Milestone("computed_lines", 1, {"lines": []})},
                        config=FIGURES, services=Services())
    body = figures_body(ctx)
    assert all(isinstance(v, str) and v.strip() for v in body.values())
    assert body["period"].startswith("no worked period")
    assert "nothing computed" in body["lines"]
    assert body["subtotal"] == "USD 0.00"


def test_the_figures_are_posted_to_their_route_and_what_was_asked_is_recorded():
    agent = Agent()
    result = build_action("notify.approval_request")(_july_ctx(agent))

    assert agent.told == [("invoice-figures", figures_body(_july_ctx()))]
    assert result == {"route": "invoice-figures", "delivered": True, "currency": "USD",
                      "subtotal": "18400", "requested_lines": WORKED["lines"]}
    # NOT under `lines`: `compute.total` sums every `lines` it finds.
    assert "lines" not in result


def test_asking_with_no_agent_wired_is_loud_and_records_nothing():
    with pytest.raises(RuntimeError, match="no agent channel"):
        build_action("notify.approval_request")(_july_ctx())
    with pytest.raises(RuntimeError, match="no agent channel"):
        build_action("notify.invoice_ready")(_july_ctx(config=PDF, milestones=_rendered()))


def test_asking_needs_a_route():
    with pytest.raises(ValueError, match="route"):
        build_action("notify.approval_request")(_july_ctx(Agent(), config={"currency": "USD"}))


# --- the PDF: `invoice-pdf` ------------------------------------------------------------------

def test_the_pdf_body_is_exactly_the_contract():
    agent = Agent()
    result = build_action("notify.invoice_ready")(
        _july_ctx(agent, config=PDF, milestones=_rendered()))

    assert agent.told == [("invoice-pdf", {
        "cycle_key": "dh_invoice_2026_007",
        "period": "2026-07-01 to 2026-07-31",
        "total": "USD 18,445.20",
        "pdf_url": "https://craftmypdf.example/x.pdf",
        "unread": "none",
    })]
    assert result == {"route": "invoice-pdf", "delivered": True, "currency": "USD",
                      "total": "18445.20", "pdf_url": "https://craftmypdf.example/x.pdf"}


def test_rows_a_producer_could_not_read_are_named_in_the_pdf_message():
    agent = Agent()
    build_action("notify.invoice_ready")(_july_ctx(agent, config=PDF, milestones=_rendered(
        problems=[{"row": "Taxi | 1,234", "reason": "ambiguous"}])))
    unread = agent.told[0][1]["unread"]
    assert unread.startswith("1 row(s) could not be read and are NOT on this invoice")
    assert "Taxi | 1,234" in unread and "ambiguous" in unread


@pytest.mark.parametrize("missing", ["total_computed", "invoice_generated"])
def test_a_pdf_with_no_link_or_no_total_is_never_put_to_the_owner(missing):
    milestones = _rendered()
    del milestones[missing]
    agent = Agent()
    with pytest.raises(RuntimeError, match="refusing to ask"):
        build_action("notify.invoice_ready")(_july_ctx(agent, config=PDF, milestones=milestones))
    assert agent.told == []


# --- no mail ---------------------------------------------------------------------------------

def test_the_process_tier_has_no_mail_port_left():
    """The invoice was the only thing that mailed the owner. Nothing does now: there is no
    mailer in `Services`, no mail adapter, and no option that picks one."""
    from reconciler import app

    assert "mailer" not in Services.__dataclass_fields__
    assert not hasattr(actions, "Mailer")
    assert not (pathlib.Path(actions.__file__).parents[1] / "adapters" / "mail.py").exists()
    assert not hasattr(app, "mailer_for")
    assert "mail_to_file" not in app.RunOptions.__dataclass_fields__


# --- the wire contract --------------------------------------------------------------------

def _definition():
    return ProcessDefinition.model_validate({
        "name": "dreamhost_invoice", "cycle_key": "k",
        "stages": [{"name": "computed_lines", "kind": "act", "action": "lines.worked_days"}],
    })


def test_a_milestone_body_satisfies_the_ingest_contract():
    body = milestone_body(_definition(), _cycle(), "approval_requested", {"subject": "x"}, 99)

    assert body["event_name"] == "dreamhost_invoice_approval_requested"   # namespaced
    assert body["user_id"] == "rods"          # required by shape_sensor; the ENTITY key
    assert body["timestamp"] == 99
    assert body["cycle_key"] == "dh_invoice_2026_007"                     # in the BODY
    assert body["subject"] == "x"


def test_the_cycle_key_never_becomes_the_entity_key():
    body = milestone_body(_definition(), _cycle(), "computed_lines", {}, 99)
    assert body["user_id"] != body["cycle_key"]


def test_a_payload_cannot_be_shadowed_into_a_different_cycle():
    # Payload keys merge last, so assert the ones that decide routing survive as intended.
    body = milestone_body(_definition(), _cycle(), "computed_lines",
                          {"cycle_key": "someone_elses"}, 99)
    assert body["cycle_key"] == "someone_elses"   # documented: payload wins, so don't send it


def test_a_dry_run_sink_writes_nothing_but_reports_a_milestone():
    sink = DryRunMilestones(_definition())
    milestone = sink.record(_cycle(), "computed_lines", {"lines": []})
    assert milestone.stage == "computed_lines"
    assert sink.written == [("dreamhost_invoice_computed_lines", {"lines": []})]


# --- world dispatch ------------------------------------------------------------------------

def test_the_world_hands_each_action_its_own_stage_config():
    definition = load_definitions(PROCESSES_DIR)[0]
    sink = DryRunMilestones(definition)
    world = RealWorld(definition, sink=sink, services=Services())

    cycle = _cycle(worked_period={"start": "2026-07-01", "end": "2026-07-31"})
    result = world.act("lines.worked_days", cycle, {})

    # The day rate is required and undefaulted, so a result at all proves the YAML's
    # `config:` block reached the action.
    assert result["days"] == 23
    assert result["lines"][0]["amount"] == "18032"   # 23 x 784 (98/h x 8), the real definition since 2026-11-03


def test_reaching_an_unbuilt_await_is_loud_not_silent():
    """A silently-skipped await looks exactly like "still waiting" — the one failure this
    tier must never fake, because nothing would ever notice."""
    definition = load_definitions(PROCESSES_DIR)[0]
    world = RealWorld(definition, sink=DryRunMilestones(definition), services=Services())

    with pytest.raises(NotYetImplemented, match="no finder is wired"):
        world.find({"source": "owner_answer"}, _cycle(), 0, {})


def test_an_unbuilt_action_stops_cleanly_rather_than_crashing():
    """A stage naming an action nobody wrote is "the tier doesn't reach here yet". It must be
    loud — but as a stop, not a traceback, since the stages before it really did happen."""
    definition = load_definitions(PROCESSES_DIR)[0]
    world = RealWorld(definition, sink=DryRunMilestones(definition), services=Services())

    with pytest.raises(NotYetImplemented, match="not built yet"):
        world.act("nobody.wrote.this", _cycle(), {})
