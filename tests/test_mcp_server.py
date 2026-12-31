"""The MCP read server: derived state, and the read-only guarantee.

Driven against the REAL `processes/dreamhost_invoice.yml` rather than a toy definition, because
the property worth pinning is the one a toy chain would hide: the invoice is a DAG with parallel
branches (`payment_submitted_mail_archived` hangs off `payment_submitted`, not off the main
line), so "what is this waiting on" is a set, not a next-step pointer.
"""

import io
import json
import pathlib

import pytest

from reconciler.core import Cycle, Milestone
from reconciler.definition import load_definitions
from reconciler.mcp_server import (
    GET_TOOL,
    LIST_TOOL,
    Reader,
    cycle_view,
    serve,
    stage_report,
    summary_view,
)

PROCESSES = pathlib.Path(__file__).resolve().parents[1] / "processes"


@pytest.fixture
def invoice():
    return next(d for d in load_definitions(PROCESSES) if d.name == "dreamhost_invoice")


def _milestones(*pairs):
    return {name: Milestone(stage=name, timestamp=ts, payload=payload)
            for name, ts, payload in pairs}


def _emailed(invoice):
    """Milestones through `invoice_emailed` — invoice 12's real shape on 2026-12-08."""
    base = 1764000000
    stages = ["computed_lines", "approval_requested", "data_approved", "manual_lines",
              "total_computed", "invoice_generated", "invoice_emailed"]
    return _milestones(*[(name, base + i * 60,
                          {"days": 21, "hours": 168} if name == "computed_lines" else {})
                         for i, name in enumerate(stages)])


def _cycle():
    return Cycle(key="dh_invoice_2026_012", process="dreamhost_invoice", user_id="rods",
                 opened_at=1763990000,
                 context={"worked_period": {"start": "2026-11-01", "end": "2026-11-30"}})


class FakeStore:
    """A `core.MilestoneStore`. Deliberately has no write method at all."""

    def __init__(self, cycles, milestones):
        self._cycles, self._milestones = cycles, milestones

    def cycles(self, definition):
        return [c for c in self._cycles if c.process == definition.name]

    def milestones(self, definition, cycle):
        return self._milestones.get(cycle.key, {})


# --- the derivation ---------------------------------------------------------------------

def test_stage_report_splits_recorded_ready_and_blocked(invoice):
    report = stage_report(invoice, _emailed(invoice))
    recorded = [r["stage"] for r in report["recorded"]]
    ready = [r["stage"] for r in report["waiting_on"]]
    blocked = {r["stage"]: r["blocked_by"] for r in report["blocked"]}

    assert recorded[-1] == "invoice_emailed"
    # The await the owner is actually sitting on.
    assert "invoice_approved" in ready
    # The only thing ready: since 2026-12-31 nothing hangs off the approval gates.
    assert ready == ["invoice_approved"]
    # Downstream of an unrecorded await, and it says so rather than appearing ready.
    assert blocked["payment_submitted"] == ["invoice_approved"]
    assert not report["complete"]


def test_stage_report_names_every_ready_branch_not_only_the_next_step(invoice):
    """The PARALLEL branch: once `payment_submitted` is recorded, both the next await and the
    archiving of that mail are ready. A chain-shaped reader would report only one of them."""
    recorded = _emailed(invoice)
    for i, name in enumerate(("invoice_approved", "payment_submitted")):
        recorded[name] = Milestone(stage=name, timestamp=1764001000 + i, payload={})
    ready = {r["stage"] for r in stage_report(invoice, recorded)["waiting_on"]}
    assert ready == {"payment_processed", "payment_submitted_mail_archived"}


def test_stage_report_is_complete_only_when_nothing_remains(invoice):
    every = _milestones(*[(s.name, 1764000000, {}) for s in invoice.stages])
    report = stage_report(invoice, every)
    assert report["complete"] and not report["waiting_on"] and not report["blocked"]


def test_stage_report_on_a_fresh_cycle_offers_only_the_entry_stage(invoice):
    report = stage_report(invoice, {})
    assert [r["stage"] for r in report["waiting_on"]] == ["computed_lines"]


def test_cycle_view_carries_context_and_payloads(invoice):
    view = cycle_view(invoice, _cycle(), _emailed(invoice))
    assert view["cycle_key"] == "dh_invoice_2026_012"
    assert view["context"]["worked_period"]["start"] == "2026-11-01"
    # "Why 21 days?" is answerable only from the payload, so the payload must survive.
    assert view["milestone_payloads"]["computed_lines"]["days"] == 21
    assert view["opened_at"].startswith("20") and view["opened_at"].endswith("+00:00")


def test_summary_view_names_the_latest_milestone(invoice):
    view = summary_view(invoice, _cycle(), _emailed(invoice))
    assert view["last_recorded"]["stage"] == "invoice_emailed"
    assert "invoice_approved" in view["waiting_on"]


# --- the tools --------------------------------------------------------------------------

def test_list_cycles_hides_complete_cycles_unless_asked(invoice):
    done = Cycle(key="dh_invoice_2026_011", process="dreamhost_invoice", user_id="rods",
                 opened_at=1760000000)
    every = _milestones(*[(s.name, 1760000001, {}) for s in invoice.stages])
    store = FakeStore([_cycle(), done],
                      {"dh_invoice_2026_012": _emailed(invoice),
                       "dh_invoice_2026_011": every})
    reader = Reader(store, [invoice])

    open_only = reader.list_cycles()
    assert [c["cycle_key"] for c in open_only["cycles"]] == ["dh_invoice_2026_012"]

    everything = reader.list_cycles(include_complete=True)
    assert len(everything["cycles"]) == 2


def test_unknown_process_and_cycle_say_so_rather_than_returning_empty(invoice):
    reader = Reader(FakeStore([], {}), [invoice])
    assert "no such process" in reader.list_cycles(process="nope")["error"]
    assert "no such cycle" in reader.get_cycle("dh_invoice_1999_001")["error"]


def test_get_cycle_reads_the_store_every_call(invoice):
    """The fixture's failure mode: answering from a snapshot taken once."""
    store = FakeStore([_cycle()], {"dh_invoice_2026_012": _emailed(invoice)})
    reader = Reader(store, [invoice])
    assert "invoice_approved" in [r["stage"] for r in
                                  reader.get_cycle("dh_invoice_2026_012")["waiting_on"]]

    store._milestones["dh_invoice_2026_012"]["invoice_approved"] = Milestone(
        stage="invoice_approved", timestamp=1764100000, payload={})
    again = reader.get_cycle("dh_invoice_2026_012")
    assert "invoice_approved" in [r["stage"] for r in again["recorded"]]
    assert "payment_submitted" in [r["stage"] for r in again["waiting_on"]]


# --- the protocol -----------------------------------------------------------------------

def _drive(reader, *messages):
    pipe = io.StringIO("".join(json.dumps(m) + "\n" for m in messages))
    import contextlib
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        serve(reader, stdin=pipe)
    return [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]


def test_serve_handles_initialize_list_and_call(invoice):
    reader = Reader(FakeStore([_cycle()], {"dh_invoice_2026_012": _emailed(invoice)}), [invoice])
    replies = _drive(
        reader,
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {"name": GET_TOOL["name"],
                    "arguments": {"cycle_key": "dh_invoice_2026_012"}}},
    )
    assert replies[0]["result"]["serverInfo"]["name"] == "reconciler"
    assert {t["name"] for t in replies[1]["result"]["tools"]} == {
        LIST_TOOL["name"], GET_TOOL["name"]}
    body = json.loads(replies[2]["result"]["content"][0]["text"])
    assert body["cycle_key"] == "dh_invoice_2026_012"


def test_a_failing_read_is_an_error_result_not_a_dead_session(invoice):
    class Broken(FakeStore):
        def cycles(self, definition):
            raise RuntimeError("store unreachable")

    reader = Reader(Broken([], {}), [invoice])
    replies = _drive(reader,
                     {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                      "params": {"name": LIST_TOOL["name"], "arguments": {}}},
                     {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert replies[0]["result"]["isError"] is True
    assert "store unreachable" in replies[0]["result"]["content"][0]["text"]
    # The loop survived it — the second message still got an answer.
    assert replies[1]["result"]["tools"]


def test_unknown_tool_is_refused(invoice):
    reader = Reader(FakeStore([], {}), [invoice])
    replies = _drive(reader, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                              "params": {"name": "record_outcome", "arguments": {}}})
    assert replies[0]["result"]["isError"] is True


# --- the guarantee ----------------------------------------------------------------------

def test_the_server_exposes_only_read_tools():
    """A write tool added here would be a second writer wearing a reader's name.

    The exact NAMES are pinned too, not just the count. An agent's memory survives gateway
    restarts and outlived the fit-test fixture: renaming `get_cycle_state` to `get_cycle` broke
    every detail lookup in a live conversation while leaving `list_cycles` working, because the
    agent reached for the name it remembered. A rename here is a breaking change.
    """
    assert {t["name"] for t in __import__(
        "reconciler.mcp_server", fromlist=["TOOLS"]).TOOLS} == {"list_cycles", "get_cycle_state"}


def test_the_module_never_reaches_a_writer():
    """Structural, not stylistic: a writer reachable from here would let the agent mint a
    milestone, which ADR 0012 reserves for `World.record` via the ingest gateway.

    Parsed rather than grepped. The module's own docstring NAMES `MysqlWriter` to say it is
    absent, so a substring scan fails on the explanation of the very property it is checking —
    and, worse, would pass on `getattr(mod, "Mysql" + "Writer")`. The AST sees identifiers.
    """
    import ast

    source = (pathlib.Path(__file__).resolve().parents[1]
              / "src" / "reconciler" / "mcp_server.py").read_text()
    tree = ast.parse(source)

    imported = {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in node.names
    }
    assert "MysqlWriter" not in imported
    assert "MysqlMilestones" in imported, "the read port should still be the one it uses"

    used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {
        n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    for forbidden in ("MysqlWriter", "put_milestone", "put_cycle", "open_task", "close_task",
                      "_execute"):
        assert forbidden not in used, f"{forbidden} is reachable from the read server"
