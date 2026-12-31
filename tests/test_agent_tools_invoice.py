"""The invoice's agent tools: what they show, what they record, and everything they refuse.

One token opens every tool on the service, so the refusals ARE the security model: these
tests are the statement of what that token is worth against the invoice. Every refusal is
checked twice over — that it is raised, and that nothing was recorded.
"""

import pathlib
from decimal import Decimal

import pytest

from invoice_fakes import FakeDesk
from reconciler.agent_tools import entrypoint, invoice, registry  # noqa: F401
from reconciler.agent_tools.invoice import Invoices
from reconciler.agent_tools.registry import Refusal, Unavailable
from reconciler.agent_tools.server import handle
from reconciler.core import Cycle
from reconciler.definition import load_definitions

ROOT = pathlib.Path(__file__).resolve().parents[1]
KEY = "dh_invoice_2027_001"
BONUS = "dh_invoice_2027_002"
NOVEMBER = {"start": "2026-12-01", "end": "2026-12-31"}
WORKED = [{"description": "Consulting, December 2026 — 23 days (184h)",
           "amount": "18032", "kind": "worked_days"}]


def _open(desk, key=KEY, period=NOVEMBER, process="dreamhost_invoice"):
    context = {"invoice_number": 1, **({"worked_period": period} if period else {})}
    desk.open_cycle(Cycle(key=key, process=process, user_id="rods", opened_at=1000,
                          context=context))


def _asked(desk, key=KEY, lines=WORKED, **kw):
    """A cycle whose figures were posted: waiting at gate ①."""
    _open(desk, key, **kw)
    desk.put(key, "computed_lines", {"lines": lines})
    desk.put(key, "approval_requested", {"route": "invoice-figures", "currency": "USD",
                                         "requested_lines": lines})


def _pdf_posted(desk, key=KEY):
    """…and on to gate ②, as the reconciler would have recorded it."""
    desk.put(key, "data_approved", {"answer": "figures_approved"})
    desk.put(key, "total_computed", {"total": "18077.20", "currency": "USD"})
    desk.put(key, "invoice_emailed", {"route": "invoice-pdf", "currency": "USD",
                                      "total": "18077.20",
                                      "pdf_url": "https://craftmypdf.example/x.pdf"})


@pytest.fixture
def desk():
    return FakeDesk()


@pytest.fixture
def tools(desk):
    return Invoices(desk, clock=lambda: 5000)


def _refused(desk, match, call):
    before = list(desk.rows)
    with pytest.raises(Refusal, match=match) as refusal:
        call()
    assert desk.rows == before, "a refused call recorded something"
    assert "Nothing recorded" in str(refusal.value)


# --- reading ------------------------------------------------------------------------------------

def test_nothing_open_reads_as_nothing_open(tools):
    assert tools.open()["open_invoices"] == []


def test_an_invoice_waiting_for_its_figures_shows_lines_and_subtotal_formatted(desk, tools):
    _asked(desk)
    tools.add_line(KEY, "Train", "45.20")

    (entry,) = tools.open()["open_invoices"]
    assert entry == {
        "cycle_key": KEY,
        "period": "2026-12-01 to 2026-12-31",
        "waiting_for": "the figures to be approved",
        "computed_lines": "Consulting, December 2026 — 23 days (184h): USD 18,032.00",
        "added_lines": [{"line_id": 1, "description": "Train", "amount": "USD 45.20"}],
        "lines": ("Consulting, December 2026 — 23 days (184h): USD 18,032.00\n"
                  "Train: USD 45.20"),
        "line_count": 2,
        "subtotal": "USD 18,077.20",
    }


def test_an_invoice_waiting_for_its_pdf_shows_the_total_and_the_link(desk, tools):
    _asked(desk)
    _pdf_posted(desk)
    (entry,) = tools.open()["open_invoices"]
    assert entry["waiting_for"] == "the PDF to be approved"
    assert entry["total"] == "USD 18,077.20"
    assert entry["pdf_url"] == "https://craftmypdf.example/x.pdf"


def test_two_open_invoices_are_both_listed_each_under_its_own_key(desk, tools):
    _asked(desk)
    _asked(desk, BONUS, lines=[], period=None)
    tools.add_line(BONUS, "Christmas bonus", 2000)

    listed = {e["cycle_key"]: e for e in tools.open()["open_invoices"]}
    assert set(listed) == {KEY, BONUS}
    assert listed[KEY]["added_lines"] == []
    assert listed[BONUS]["subtotal"] == "USD 2,000.00"
    assert listed[BONUS]["period"] == "no worked period"
    assert listed[BONUS]["computed_lines"] == "(none)"


def test_finished_voided_unasked_and_foreign_cycles_are_not_open(desk, tools):
    _asked(desk, "dh_invoice_2026_011")
    _pdf_posted(desk, "dh_invoice_2026_011")
    desk.put("dh_invoice_2026_011", "invoice_approved")          # waiting on payment mails
    _asked(desk, "dh_invoice_2026_012")
    desk.put("dh_invoice_2026_012", "cycle_voided")
    _open(desk, "dh_invoice_2026_013")                           # figures not posted yet
    _asked(desk, "other_2027_001", process="some_other_process")

    answer = tools.open()
    assert answer["open_invoices"] == [] and answer["not_waiting_on_the_owner"] == []


def test_an_approved_invoice_the_reconciler_has_not_advanced_yet_is_not_waiting(desk, tools):
    """Between the owner's yes and the next pass the milestone is not recorded yet. The
    answer is, and it closes the gate at once."""
    _asked(desk)
    tools.approve_figures(KEY)
    answer = tools.open()
    assert answer["open_invoices"] == []
    assert answer["not_waiting_on_the_owner"] == [{
        "cycle_key": KEY,
        "state": "its figures are already approved and the PDF has not been posted yet; it "
                 "arrives on the system's next pass"}]


# --- adding a line ------------------------------------------------------------------------------

def test_adding_a_line_records_one_row_and_returns_the_updated_figures(desk, tools):
    _asked(desk)
    answer = tools.add_line(KEY, "  Train to Bern ", "45.20")

    (row,) = desk.rows
    assert (row.cycle_key, row.kind, row.recorded_at) == (KEY, "line_added", 5000)
    assert (row.description, row.amount) == ("Train to Bern", Decimal("45.20"))
    assert answer["recorded"] == {"line_id": 1, "description": "Train to Bern",
                                  "amount": "USD 45.20"}
    assert answer["lines"].split("\n")[-1] == "Train to Bern: USD 45.20"
    assert answer["subtotal"] == "USD 18,077.20"
    assert answer["approved"] is False


@pytest.mark.parametrize("given, stored", [
    ("45.20", "45.20"), (45.2, "45.20"), (45, "45.00"), ("$45.20", "45.20"),
    ("45,20", "45.20"), ("1,234.50", "1234.50"), ("1.234,50", "1234.50"),
    (-120, "-120.00"), ("2000", "2000.00"),
])
def test_amounts_are_parsed_exactly_by_the_tiers_own_parser(desk, tools, given, stored):
    _asked(desk)
    tools.add_line(KEY, "x", given)
    assert str(desk.rows[0].amount) == stored


@pytest.mark.parametrize("amount, why", [
    ("1,234", "could be"),                 # ambiguous: never guessed
    ("forty", "not an amount"),
    ("", "empty amount"),
    (None, "amount is required"),
    (True, "not an amount"),
    ([45], "not an amount"),
    ("nan", "not an amount"),
    ("inf", "not an amount"),
    (0, "zero"),
    ("0.00", "zero"),
    (45.205, "more than two decimal places"),
    ("1.2345", "more than two decimal places"),
    ("45.205", "could be"),                # three digits after one separator: ambiguous too
    ("9999999999999", "too large"),
])
def test_an_amount_that_cannot_be_read_is_refused_never_guessed(desk, tools, amount, why):
    _asked(desk)
    _refused(desk, why, lambda: tools.add_line(KEY, "Train", amount))


@pytest.mark.parametrize("description, why", [
    (None, "description is required"), ("", "description is required"),
    ("   ", "description is required"), (42, "description is required"),
    ("Train\nand a second row | 999", "one line"), ("x" * 201, "at most 200"),
])
def test_a_description_must_be_one_short_line_of_text(desk, tools, description, why):
    _asked(desk)
    _refused(desk, why, lambda: tools.add_line(KEY, description, "45.20"))


# --- every write is refused unless THAT cycle is waiting at THAT gate ---------------------------

def _not_asked(desk):
    _open(desk)


def _voided(desk):
    _asked(desk)
    desk.put(KEY, "cycle_voided")


def _figures_answered(desk):
    _asked(desk)
    desk.add(cycle_key=KEY, kind="figures_approved", recorded_at=4000)


def _at_pdf(desk):
    _asked(desk)
    _pdf_posted(desk)


def _pdf_answered(desk):
    _at_pdf(desk)
    desk.add(cycle_key=KEY, kind="pdf_approved", recorded_at=4000)


def _past_both(desk):
    _at_pdf(desk)
    desk.put(KEY, "invoice_approved")


def _another_process(desk):
    _asked(desk, process="some_other_process")


FIGURES_CLOSED = [
    (lambda desk: None, "no DreamHost invoice with that cycle_key"),
    (_another_process, "no DreamHost invoice with that cycle_key"),
    (_not_asked, "figures have not been posted yet"),
    (_voided, "was voided"),
    (_figures_answered, "figures are already approved"),
    (_at_pdf, "waiting for its PDF to be approved"),
    (_pdf_answered, "PDF is already approved"),
    (_past_both, "PDF is already approved"),
]


@pytest.mark.parametrize("arrange, why", FIGURES_CLOSED)
def test_a_line_is_refused_unless_the_figures_are_waiting(desk, tools, arrange, why):
    arrange(desk)
    _refused(desk, why, lambda: tools.add_line(KEY, "Train", "45.20"))


@pytest.mark.parametrize("arrange, why", FIGURES_CLOSED)
def test_a_withdrawal_is_refused_unless_the_figures_are_waiting(desk, tools, arrange, why):
    arrange(desk)
    _refused(desk, why, lambda: tools.withdraw_line(KEY, 1))


@pytest.mark.parametrize("arrange, why", FIGURES_CLOSED)
def test_approving_the_figures_is_refused_unless_they_are_waiting(desk, tools, arrange, why):
    arrange(desk)
    _refused(desk, why, lambda: tools.approve_figures(KEY))


@pytest.mark.parametrize("arrange, why", [
    (lambda desk: None, "no DreamHost invoice with that cycle_key"),
    (_another_process, "no DreamHost invoice with that cycle_key"),
    (_not_asked, "figures have not been posted yet"),
    (_voided, "was voided"),
    (_asked, "waiting for its figures to be approved"),
    (_figures_answered, "PDF has not been posted yet"),
    (_pdf_answered, "PDF is already approved"),
    (_past_both, "PDF is already approved"),
])
def test_approving_the_pdf_is_refused_unless_the_pdf_is_waiting(desk, tools, arrange, why):
    arrange(desk)
    _refused(desk, why, lambda: tools.approve_pdf(KEY))


@pytest.mark.parametrize("cycle_key", [None, "", 7, "dh invoice", "x; DROP TABLE cycles",
                                       "k" * 65, ["dh_invoice_2027_001"]])
def test_every_write_needs_a_wellformed_cycle_key(desk, tools, cycle_key):
    _asked(desk)
    for call in (lambda: tools.add_line(cycle_key, "Train", "45.20"),
                 lambda: tools.withdraw_line(cycle_key, 1),
                 lambda: tools.approve_figures(cycle_key),
                 lambda: tools.approve_pdf(cycle_key)):
        _refused(desk, "cycle_key is required", call)


def test_a_write_lands_only_on_the_cycle_it_names(desk, tools):
    """Two invoices open at once: the key is all that separates them."""
    _asked(desk)
    _asked(desk, BONUS, lines=[], period=None)
    tools.add_line(BONUS, "Christmas bonus", 2000)
    tools.approve_figures(BONUS)

    assert {row.cycle_key for row in desk.rows} == {BONUS}
    (still_open,) = tools.open()["open_invoices"]
    assert still_open["cycle_key"] == KEY and still_open["added_lines"] == []


# --- withdrawing --------------------------------------------------------------------------------

def test_withdrawing_adds_a_row_and_never_removes_one(desk, tools):
    _asked(desk)
    tools.add_line(KEY, "Train", "45.20")
    tools.add_line(KEY, "Hotel", "230.50")
    answer = tools.withdraw_line(KEY, 1)

    assert [(r.kind, r.withdraws) for r in desk.rows] == [
        ("line_added", None), ("line_added", None), ("line_withdrawn", 1)]
    assert answer["withdrawn"] == {"line_id": 1}
    assert answer["added_lines"] == [{"line_id": 2, "description": "Hotel",
                                      "amount": "USD 230.50"}]
    assert answer["subtotal"] == "USD 18,262.50"


def test_a_corrected_amount_is_a_withdrawal_and_a_new_line(desk, tools):
    _asked(desk)
    tools.add_line(KEY, "Train", "54.20")
    tools.withdraw_line(KEY, 1)
    answer = tools.add_line(KEY, "Train", "45.20")
    assert answer["added_lines"] == [{"line_id": 3, "description": "Train",
                                      "amount": "USD 45.20"}]
    assert answer["subtotal"] == "USD 18,077.20"


def test_only_a_standing_added_line_of_this_invoice_can_be_withdrawn(desk, tools):
    _asked(desk)
    _asked(desk, BONUS, lines=[], period=None)
    tools.add_line(KEY, "Train", "45.20")            # 1
    tools.add_line(BONUS, "Christmas bonus", 2000)   # 2
    tools.withdraw_line(KEY, 1)                      # 3

    _refused(desk, "already withdrawn", lambda: tools.withdraw_line(KEY, 1))
    _refused(desk, "no added line with that id", lambda: tools.withdraw_line(KEY, 2))
    _refused(desk, "no added line with that id", lambda: tools.withdraw_line(KEY, 3))
    _refused(desk, "no added line with that id", lambda: tools.withdraw_line(KEY, 99))


@pytest.mark.parametrize("line_id", [None, "1", 1.0, True, 0, -1])
def test_a_line_id_is_a_positive_whole_number(desk, tools, line_id):
    _asked(desk)
    tools.add_line(KEY, "Train", "45.20")
    _refused(desk, "line_id is required", lambda: tools.withdraw_line(KEY, line_id))


def test_computed_lines_cannot_be_changed(desk, tools):
    """They have no id: there is nothing to name. The refusal says so."""
    _asked(desk)
    _refused(desk, "computed lines cannot be changed", lambda: tools.withdraw_line(KEY, 1))


# --- approving ----------------------------------------------------------------------------------

def test_approving_the_figures_records_one_row_and_says_what_was_approved(desk, tools):
    _asked(desk)
    tools.add_line(KEY, "Train", "45.20")
    answer = tools.approve_figures(KEY)

    assert [(r.kind, r.cycle_key, r.recorded_at) for r in desk.rows[1:]] == [
        ("figures_approved", KEY, 5000)]
    assert answer["approved"] == "figures"
    assert answer["subtotal"] == "USD 18,077.20"
    assert "next pass" in answer["next"]


def test_the_figures_are_approved_once_and_then_nothing_can_change(desk, tools):
    _asked(desk)
    tools.add_line(KEY, "Train", "45.20")
    tools.approve_figures(KEY)

    _refused(desk, "already approved", lambda: tools.approve_figures(KEY))
    _refused(desk, "already approved", lambda: tools.add_line(KEY, "Late", "1"))
    _refused(desk, "already approved", lambda: tools.withdraw_line(KEY, 1))


def test_an_invoice_with_no_lines_at_all_cannot_be_approved(desk, tools):
    _asked(desk, lines=[], period=None)
    _refused(desk, "no lines at all", lambda: tools.approve_figures(KEY))
    tools.add_line(KEY, "Christmas bonus", 2000)
    tools.withdraw_line(KEY, 1)
    _refused(desk, "no lines at all", lambda: tools.approve_figures(KEY))


def test_approving_the_pdf_records_one_row_once(desk, tools):
    _at_pdf(desk)
    answer = tools.approve_pdf(KEY)

    assert [(r.kind, r.cycle_key) for r in desk.rows] == [("pdf_approved", KEY)]
    assert answer["approved"] == "pdf" and answer["total"] == "USD 18,077.20"
    _refused(desk, "already approved", lambda: tools.approve_pdf(KEY))


def test_approving_the_figures_never_approves_the_pdf(desk, tools):
    _asked(desk)
    tools.approve_figures(KEY)
    assert [r.kind for r in desk.rows] == ["figures_approved"]
    _refused(desk, "PDF has not been posted yet", lambda: tools.approve_pdf(KEY))


def test_no_tool_ever_writes_a_milestone(desk, tools):
    """The agent records answers. The reconciler records stages."""
    _asked(desk)
    before = {key: dict(recorded) for key, recorded in desk.cycles.items()}
    tools.add_line(KEY, "Train", "45.20")
    tools.withdraw_line(KEY, 1)
    tools.add_line(KEY, "Train", "45.20")
    tools.approve_figures(KEY)
    assert desk.cycles == before
    assert not hasattr(invoice.InvoiceStore, "put_milestone")


# --- as registered: what the agent actually holds ----------------------------------------------

NAMES = ["get_open_invoices", "add_invoice_line", "withdraw_invoice_line",
         "approve_invoice_figures", "approve_invoice_pdf"]


def _call(name, arguments, msg_id=1):
    return handle(registry.DEFAULT, {"jsonrpc": "2.0", "id": msg_id, "method": "tools/call",
                                     "params": {"name": name, "arguments": arguments}})["result"]


@pytest.fixture
def wired(desk, monkeypatch):
    monkeypatch.setattr(invoice, "_resolved", Invoices(desk, clock=lambda: 5000))
    return desk


def test_the_five_tools_are_in_the_services_one_list_beside_the_cleaning_ones():
    names = registry.DEFAULT.names()
    assert [n for n in names if n in NAMES] == NAMES
    assert "get_cleaning_timesheet" in names
    assert [tool["name"] for tool in invoice.TOOLS] == NAMES


def test_the_descriptions_carry_the_rules_the_agent_must_follow():
    """A description is all the agent is told."""
    described = {tool["name"]: " ".join(tool["description"].split()) for tool in invoice.TOOLS}
    for name, text in described.items():
        assert "Cleaning hours" in text and "never go on an invoice" in text, name
    for name in NAMES[1:]:
        assert "get_open_invoices" in described[name], name          # read first
        assert "refus" in described[name], name                      # refusals are relayed
    assert "Call this FIRST" in described["get_open_invoices"]
    assert "more than one invoice is open" in described["get_open_invoices"]
    assert "never invent" in described["add_invoice_line"]
    for name in ("add_invoice_line", "approve_invoice_figures", "approve_invoice_pdf"):
        assert "ASK" in described[name], name                        # which invoice
    for name in ("approve_invoice_figures", "approve_invoice_pdf"):
        assert "ONLY on a clear yes" in described[name], name


def test_every_write_schema_requires_the_cycle_key_and_allows_nothing_extra():
    for tool in invoice.TOOLS[1:]:
        schema = tool["inputSchema"]
        assert "cycle_key" in schema["required"], tool["name"]
        assert schema["additionalProperties"] is False, tool["name"]


def test_a_whole_conversation_through_the_server(wired):
    _asked(wired)
    assert KEY in _call("get_open_invoices", {})["content"][0]["text"]

    added = _call("add_invoice_line", {"cycle_key": KEY, "description": "Train",
                                       "amount": 45.2})
    assert "isError" not in added and "USD 18,077.20" in added["content"][0]["text"]

    approved = _call("approve_invoice_figures", {"cycle_key": KEY})
    assert "isError" not in approved
    assert [r.kind for r in wired.rows] == ["line_added", "figures_approved"]


def test_a_refusal_reaches_the_agent_as_an_error_it_can_relay(wired):
    _asked(wired)
    refused = _call("approve_invoice_pdf", {"cycle_key": KEY})
    assert refused["isError"] is True
    assert refused["content"][0]["text"].startswith(
        f"refused: cannot approve the PDF of {KEY}: it is waiting for its figures")
    assert wired.rows == []


@pytest.mark.parametrize("name, arguments", [
    ("add_invoice_line", {"cycle_key": KEY, "description": "Train", "amount": 1,
                          "approve": True}),
    ("withdraw_invoice_line", {"cycle_key": KEY, "line_id": 1, "amount": 5}),
    ("approve_invoice_figures", {"cycle_key": KEY, "subtotal": "1"}),
    ("approve_invoice_pdf", {"cycle_key": KEY, "stage": "invoice_approved"}),
])
def test_an_argument_the_schema_does_not_name_is_refused(wired, name, arguments):
    _asked(wired)
    refused = _call(name, arguments)
    assert refused["isError"] is True and "unknown argument" in refused["content"][0]["text"]
    assert wired.rows == []


# --- configuration, resolved on call ------------------------------------------------------------

def test_without_the_dsn_the_tools_list_and_answer_unavailable(monkeypatch):
    """Never a server that will not start: that would take the cleaning tools down too."""
    monkeypatch.setattr(invoice, "_resolved", None)
    monkeypatch.delenv(invoice.ENV_DSN, raising=False)
    for name in NAMES:
        answer = _call(name, {"cycle_key": KEY})
        assert answer["isError"] is True
        assert answer["content"][0]["text"] == (
            "unavailable, nothing was done: the invoice tools are not configured: "
            "AGENT_TOOLS_MYSQL_DATABASE_URL not set")
    assert invoice._resolved is None            # a failure is not remembered


def test_a_dsn_that_cannot_be_used_is_unavailable_and_never_quoted():
    secret = "s3cr3t-pa55"
    for environ in (
        {invoice.ENV_DSN: f"mysql://tools:{secret}@mysql.example.com:3306/rods_reconciler"},
        {invoice.ENV_DSN: f"postgres://tools:{secret}@db/x", invoice.ENV_CA: "/ca.pem"},
        {invoice.ENV_DSN: f"mysql://tools:{secret}@mysql.example.com:3306/",
         invoice.ENV_CA: "/ca.pem"},
    ):
        with pytest.raises(Unavailable) as missing:
            invoice.from_env(environ)
        assert "AGENT_TOOLS_MYSQL_DATABASE_URL" in str(missing.value)
        assert secret not in str(missing.value)


def test_the_tools_use_their_own_dsn_and_never_the_operators():
    """The operator's `MYSQL_DATABASE_URL` can rewrite every milestone. This pod is the one the
    internet can reach, so the tools must not read it even if it is present."""
    source = (ROOT / "src/reconciler/agent_tools/invoice.py").read_text()
    assert invoice.ENV_DSN == "AGENT_TOOLS_MYSQL_DATABASE_URL"
    assert '"MYSQL_DATABASE_URL"' not in source and "MysqlWriter" not in source
    with pytest.raises(Unavailable):
        invoice.from_env({"MYSQL_DATABASE_URL": "mysql://rods_reconciler:x@h/db",
                          invoice.ENV_CA: "/ca.pem"})


# --- the names this module shares with the process definition ---------------------------------

def test_the_stage_names_the_tools_gate_on_exist_in_the_shipped_process():
    definition = next(d for d in load_definitions(ROOT / "processes")
                      if d.name == invoice.PROCESS)
    stages = {s.name: s for s in definition.stages}
    for name in (invoice.FIGURES_ASKED, invoice.FIGURES_GATE, invoice.TOTAL_STAGE,
                 invoice.PDF_ASKED, invoice.PDF_GATE):
        assert name in stages, name
    assert stages[invoice.FIGURES_GATE].signal["answer"] == "figures_approved"
    assert stages[invoice.PDF_GATE].signal["answer"] == "pdf_approved"
    assert stages[invoice.FIGURES_GATE].after == [invoice.FIGURES_ASKED]
    assert stages[invoice.PDF_GATE].after == [invoice.PDF_ASKED]
