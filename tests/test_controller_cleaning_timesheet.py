"""`CleaningTimesheet` as a controller: the composition, the write guard, the status, the CRD.

Same split as the other controller tests: the rule is tested in `test_timesheet.py` with no
driver at all; this file tests what the composition and the controller add — above all that an
object which does not say `dryRun: false` performs nothing.
"""

import contextlib
import pathlib

import pytest
import yaml

from reconciler import app, timesheet
from reconciler.adapters.mail import ConsoleMailer
from reconciler.app import ConfigurationError, RunOptions
from reconciler.controllers import cleaning_timesheet
from timesheet_fakes import SPEC, FakeAgent, FakeMailer, FakeSheet, agent_tab, year_tab, zurich

ROOT = pathlib.Path(__file__).resolve().parents[1]
CRD = yaml.safe_load((ROOT / "deploy/crds/cleaningtimesheet.yml").read_text())
SCHEMA = CRD["spec"]["versions"][0]["schema"]["openAPIV3Schema"]
OBJECT = yaml.safe_load((ROOT / "deploy/operator/cleaningtimesheet-home.yml").read_text())

NOV = {"2026-11-02": 3, "2026-11-03": 3, "2026-11-09": 3, "2026-11-10": 0, "2026-11-16": 3,
       "2026-11-17": 3, "2026-11-23": 3, "2026-11-24": 3, "2026-11-30": 4}
DEC = {"2026-12-14": 3, "2026-12-15": 3.5, "2026-12-21": "", "2026-12-22": ""}
SUMMARY = [["Novembre", 25, 625]]
EVENING = zurich(2026, 12, 27, 19)


def sheet(hours=None, agent=None):
    return FakeSheet({"2026": year_tab({**NOV, **DEC} if hours is None else hours, SUMMARY),
                      "_agent": agent_tab(agent)})


@pytest.fixture
def ports(monkeypatch):
    """A wired agent and mailer, so a non-dry pass can run with no environment."""
    agent, mailer = FakeAgent(), FakeMailer()
    monkeypatch.setattr(app, "agent_for", lambda options: agent)
    monkeypatch.setattr(app, "mailer_for", lambda options: mailer)
    return agent, mailer


# --- the composition ------------------------------------------------------------------------

def test_a_dry_run_reads_and_performs_nothing(ports):
    agent, mailer = ports
    book = sheet()
    plan = app.cleaning_timesheet(SPEC, name="home", options=RunOptions(dry_run=True),
                                  now=EVENING, sheet=book)
    # It SAW everything a real pass would act on ...
    assert plan.ask and plan.recap.state == timesheet.RECAP_DUE
    # ... and did none of it: no ask, no `_agent` write, no recap.
    assert agent.calls == [] and mailer.sent == []
    assert book.written == [] and book.appended == []
    assert not plan.asked and not plan.recap_sent


def test_a_real_pass_asks_then_recaps_and_records_each_after_its_act(ports):
    agent, mailer = ports
    book = sheet()
    plan = app.cleaning_timesheet(SPEC, name="home", options=RunOptions(dry_run=False),
                                  now=EVENING, sheet=book)
    assert [route for route, _ in agent.calls] == ["cleaning-hours"]
    assert len(mailer.sent) == 1
    assert [row[0] for _, row in book.appended] == ["2026-12-21", "2026-12-22", "2026-11"]
    assert plan.asked and plan.recap_sent
    # Only `_agent` was touched: the controller never writes the owner's tab.
    assert {tab for tab, _ in book.appended} == {"_agent"} and book.written == []


def test_a_failed_ask_ends_the_pass_with_nothing_recorded(monkeypatch, ports):
    monkeypatch.setattr(app, "agent_for", lambda options: FakeAgent(fail=True))
    book = sheet()
    with pytest.raises(RuntimeError, match="unreachable"):
        app.cleaning_timesheet(SPEC, name="home", options=RunOptions(dry_run=False),
                               now=EVENING, sheet=book)
    assert book.appended == [] and ports[1].sent == []


def test_writes_on_without_the_sheet_is_a_configuration_error(monkeypatch, ports):
    monkeypatch.delenv("GOOGLE_SHEETS_SA_JSON", raising=False)
    monkeypatch.delenv("CLEANING_SPREADSHEET_ID", raising=False)
    with pytest.raises(ConfigurationError, match="GOOGLE_SHEETS_SA_JSON and "
                                                 "CLEANING_SPREADSHEET_ID"):
        app.cleaning_timesheet(SPEC, name="home", options=RunOptions(dry_run=False), now=EVENING)

    monkeypatch.setenv("GOOGLE_SHEETS_SA_JSON", '{"client_email": "a@b", "private_key": "k"}')
    with pytest.raises(ConfigurationError, match="^CLEANING_SPREADSHEET_ID not set"):
        app.cleaning_timesheet(SPEC, name="home", options=RunOptions(dry_run=False), now=EVENING)


def test_a_dry_run_without_the_sheet_reports_the_calendar_and_claims_nothing(monkeypatch):
    monkeypatch.delenv("GOOGLE_SHEETS_SA_JSON", raising=False)
    monkeypatch.delenv("CLEANING_SPREADSHEET_ID", raising=False)
    plan = app.cleaning_timesheet(SPEC, name="home", options=RunOptions(dry_run=True),
                                  now=EVENING)
    assert not plan.observed and len(plan.expected) == 4 and plan.outstanding == []
    status = cleaning_timesheet._status(plan, dry_run=True)
    # Not `InSync`: nothing was read, so agreement is not something this pass can claim.
    assert status["phase"] == "Failed" and "not configured" in status["message"]
    assert status["expected"] == 4


def test_an_unreadable_key_is_a_configuration_error_even_in_a_dry_run(monkeypatch):
    monkeypatch.setenv("GOOGLE_SHEETS_SA_JSON", "garbage")
    monkeypatch.setenv("CLEANING_SPREADSHEET_ID", "x")
    with pytest.raises(ConfigurationError, match="neither JSON nor base64"):
        app.cleaning_timesheet(SPEC, name="home", options=RunOptions(dry_run=True), now=EVENING)


def test_writes_on_without_an_agent_or_a_mail_transport_fails_before_anything_is_sent(
        monkeypatch):
    agent = FakeAgent()
    book = sheet()
    monkeypatch.setattr(app, "agent_for", lambda options: None)
    with pytest.raises(ConfigurationError, match="AGENT_WEBHOOK_URL"):
        app.cleaning_timesheet(SPEC, name="home", options=RunOptions(dry_run=False),
                               now=EVENING, sheet=book)

    # `mailer_for` falls back to printing when nothing is configured; that must not count as
    # a recap sent — and must be found BEFORE the ask goes out.
    monkeypatch.setattr(app, "agent_for", lambda options: agent)
    monkeypatch.setattr(app, "mailer_for", lambda options: ConsoleMailer())
    with pytest.raises(ConfigurationError, match="no mail transport"):
        app.cleaning_timesheet(SPEC, name="home", options=RunOptions(dry_run=False),
                               now=EVENING, sheet=book)
    assert agent.calls == [] and book.appended == []


# --- the guard that matters most ------------------------------------------------------------

def _capture(monkeypatch) -> dict:
    seen = {}

    def fake(spec, *, name, options):
        seen.update(name=name, dry_run=options.dry_run)
        return timesheet.calendar_only(EVENING, timesheet.Spec.from_dict(SPEC, name=name))

    monkeypatch.setattr(cleaning_timesheet.app, "cleaning_timesheet", fake)
    return seen


def test_an_object_that_does_not_ask_to_act_cannot(monkeypatch):
    seen = _capture(monkeypatch)
    cleaning_timesheet.plan({k: v for k, v in SPEC.items()}, "home")
    assert seen == {"name": "home", "dry_run": True}


@pytest.mark.parametrize("dry_run", [True, False])
def test_acting_follows_spec_dry_run(monkeypatch, dry_run):
    seen = _capture(monkeypatch)
    cleaning_timesheet.plan({**SPEC, "dryRun": dry_run}, "home")
    assert seen["dry_run"] is dry_run


# --- the status projection ------------------------------------------------------------------

def status_of(book, *, dry_run, now=EVENING, ports=None):
    plan = app.cleaning_timesheet(SPEC, name="home", options=RunOptions(dry_run=dry_run),
                                  now=now, sheet=book)
    return cleaning_timesheet._status(plan, dry_run=dry_run)


def test_a_dry_run_status_says_what_it_would_do():
    status = status_of(sheet(), dry_run=True)
    assert status["phase"] == "Outstanding"
    assert status["window"] == "2026-12-13..2026-12-27" and status["expected"] == 4
    assert status["outstanding"] == ["2026-12-21", "2026-12-22"]
    assert status["missingRows"] == [] and status["lastAsked"] is None
    assert status["recap"] == "2026-11 due (dry run, not sent)"
    assert "2 of 4 outstanding" in status["message"] and "would ask" in status["message"]
    assert status["message"].endswith("(dry run, nothing written)") and status["lastPass"]


def test_a_real_pass_status_says_what_it_did(ports):
    status = status_of(sheet(), dry_run=False)
    assert status["phase"] == "Outstanding"
    assert "asked" in status["message"] and "would" not in status["message"]
    assert "sent the 2026-11 recap" in status["message"]
    assert status["recap"] == "2026-11 sent 2026-12-27"
    assert status["lastAsked"] == "2026-12-27T18:00:00+00:00"


def test_everything_answered_is_in_sync_with_the_count_it_checked():
    done = {"2026-11": ("", "2026-12-01T09:10:00+01:00")}
    status = status_of(sheet({**DEC, "2026-12-21": 3, "2026-12-22": 0}, done), dry_run=True)
    assert status["phase"] == "InSync" and status["expected"] == 4
    assert status["outstanding"] == [] and status["recap"] == "2026-11 sent 2026-12-01"
    assert "all 4 expected day(s) have hours" in status["message"]


def test_a_missing_row_is_not_in_sync_and_is_listed():
    done = {"2026-11": ("", "2026-12-01T09:10:00+01:00")}
    hours = {"2026-12-14": 3, "2026-12-15": 3, "2026-12-21": 3}
    status = status_of(sheet(hours, done), dry_run=True)
    assert status["phase"] == "Outstanding" and status["outstanding"] == []
    assert status["missingRows"] == ["2026-12-22"] and "no row" in status["message"]


def test_the_status_says_why_nothing_was_asked():
    done = {"2026-11": ("", "2026-12-01T09:10:00+01:00")}
    morning = status_of(sheet(DEC, done), dry_run=True, now=zurich(2026, 12, 27, 9))
    assert "asks after the hour" in morning["message"]
    asked = {**done, "2026-12-21": ("2026-12-27T18:05:00+01:00", ""),
             "2026-12-22": ("2026-12-27T18:05:00+01:00", "")}
    evening = status_of(sheet(DEC, asked), dry_run=True)
    assert "already asked today" in evening["message"]
    assert evening["lastAsked"] == "2026-12-27T17:05:00+00:00"


def test_a_waiting_recap_names_the_days_it_waits_for():
    status = status_of(sheet({**NOV, "2026-11-30": ""}), dry_run=True, now=zurich(2026, 12, 1, 9))
    assert status["recap"] == "2026-11 waiting on 2026-11-30"


def test_a_failure_is_a_status_with_a_timestamp_naming_what_is_missing():
    try:
        status_of(FakeSheet({"_agent": agent_tab()}), dry_run=True)
    except timesheet.SheetError as exc:
        status = cleaning_timesheet._failed(exc)
    assert status["phase"] == "Failed" and status["lastPass"]
    assert status["message"] == "tab '2026' not found in the spreadsheet"


def test_every_phase_and_status_key_exists_in_the_crd(ports):
    """Unknown status keys are PRUNED on a status patch and the write still succeeds (measured
    2026-10-21, see the TaskSweep test) — so a key the CRD lacks vanishes silently."""
    declared = SCHEMA["properties"]["status"]["properties"]
    allowed = set(declared["phase"]["enum"])
    unread = timesheet.calendar_only(EVENING, timesheet.Spec.from_dict(SPEC, name="home"))
    samples = [status_of(sheet(), dry_run=True), status_of(sheet(), dry_run=False),
               status_of(sheet({**DEC, "2026-12-21": 1, "2026-12-22": 1},
                               {"2026-11": ("", "2026-12-01T09:10:00+01:00")}), dry_run=True),
               cleaning_timesheet._status(unread), cleaning_timesheet._failed(RuntimeError("x"))]
    assert {s["phase"] for s in samples} == allowed
    for s in samples:
        assert set(s) <= set(declared), f"written but not declared: {set(s) - set(declared)}"
    assert declared["outstanding"]["type"] == "array" and declared["expected"]["type"] == "integer"


# --- the CRD and the object -----------------------------------------------------------------

def test_the_crd_defaults_to_dry_run_and_has_the_printer_columns():
    spec = SCHEMA["properties"]["spec"]["properties"]
    assert spec["dryRun"]["default"] is True
    assert "status" in CRD["spec"]["versions"][0]["subresources"]
    columns = {c["name"]: c["jsonPath"] for c in
               CRD["spec"]["versions"][0]["additionalPrinterColumns"]}
    assert columns["Phase"] == ".status.phase"
    assert columns["Outstanding"] == ".status.outstanding"
    assert columns["Last"] == ".status.lastPass"


def test_the_crd_and_the_rule_agree_on_the_defaults():
    """The tool reads the object as a FILE, where no API server has applied the CRD's defaults —
    so the rule's own defaults must be the same ones."""
    crd = SCHEMA["properties"]["spec"]["properties"]
    required = {"tabPattern": "{year}", "headers": SPEC["headers"],
                "summary": {k: v for k, v in SPEC["summary"].items() if k != "monthNames"}}
    bare = timesheet.Spec.from_dict(required, name="home")
    assert sorted(bare.work_days) == [timesheet.WEEKDAYS[x] for x in crd["workDays"]["default"]]
    assert bare.ask_after_hour == crd["askAfterHour"]["default"]
    assert bare.timezone == crd["timezone"]["default"]
    assert bare.backfill_days == crd["backfillDays"]["default"]
    assert bare.agent_route == crd["agentRoute"]["default"]
    assert set(crd["workDays"]["items"]["enum"]) == set(timesheet.WEEKDAYS)


def test_the_sample_object_is_dry_run_parses_and_names_no_spreadsheet():
    assert OBJECT["kind"] == CRD["spec"]["names"]["kind"]
    assert OBJECT["spec"]["dryRun"] is True
    assert OBJECT["metadata"]["annotations"]["argocd.argoproj.io/sync-options"] == (
        "SkipDryRunOnMissingResource=true")
    timesheet.Spec.from_dict(OBJECT["spec"], name=OBJECT["metadata"]["name"])
    declared = set(SCHEMA["properties"]["spec"]["properties"])
    assert set(OBJECT["spec"]) <= declared
    # This repo is public: the id is an env var, and no field exists that could carry it.
    assert not any("spreadsheet" in key.lower() for key in declared)


def test_the_kind_is_wired_in_all_four_places():
    kustomization = yaml.safe_load((ROOT / "deploy/kustomization.yml").read_text())
    assert "crds/cleaningtimesheet.yml" in kustomization["resources"]
    assert "operator/cleaningtimesheet-home.yml" in kustomization["resources"]

    role = next(doc for doc in yaml.safe_load_all((ROOT / "deploy/operator/rbac.yml").read_text())
                if doc["kind"] == "Role")
    granted = {r for rule in role["rules"] for r in rule["resources"]}
    assert {"cleaningtimesheets", "cleaningtimesheets/status"} <= granted

    entrypoint = (ROOT / "src/reconciler/controllers/entrypoint.py").read_text()
    assert "cleaning_timesheet.register()" in entrypoint


def test_the_image_and_the_project_both_carry_google_auth():
    """The image installs a requirements list, the agent host installs the project: a
    dependency added to one and not the other passes CI and fails in one of the two places."""
    import tomllib

    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["dependencies"]
    image = (ROOT / "workers/reconciler/requirements.txt").read_text()
    assert any(dep.startswith("google-auth") for dep in project)
    assert any(line.startswith("google-auth") for line in image.splitlines())


# --- the driver, when the operator extra is installed ---------------------------------------

def test_register_attaches_a_ten_minute_timer_that_matches_the_crd():
    kopf = pytest.importorskip("kopf", reason="needs the `operator` extra")

    registry = kopf.OperatorRegistry()
    with _swap_default_registry(kopf, registry):
        cleaning_timesheet.register()

    (handler,) = list(registry._spawning.get_all_handlers())
    assert handler.selector.group == CRD["spec"]["group"]
    assert handler.selector.version == CRD["spec"]["versions"][0]["name"]
    assert handler.selector.any_name == CRD["spec"]["names"]["plural"]
    assert handler.id == "timesheet"
    assert handler.interval == 600


@contextlib.contextmanager
def _swap_default_registry(kopf, registry):
    previous = kopf.get_default_registry()
    kopf.set_default_registry(registry)
    try:
        yield
    finally:
        kopf.set_default_registry(previous)
