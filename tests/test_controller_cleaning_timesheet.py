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
from reconciler.app import ConfigurationError, RunOptions
from reconciler.controllers import cleaning_timesheet
from reconciler import timesheet_layout as layout
from timesheet_fakes import SPEC, FakeAgent, FakeSheet, agent_tab, d, serial, year_tab, zurich

ROOT = pathlib.Path(__file__).resolve().parents[1]
CRD = yaml.safe_load((ROOT / "deploy/crds/cleaningtimesheet.yml").read_text())
SCHEMA = CRD["spec"]["versions"][0]["schema"]["openAPIV3Schema"]
OBJECT = yaml.safe_load((ROOT / "deploy/operator/cleaningtimesheet-home.yml").read_text())

NOV = {"2026-11-02": 3, "2026-11-03": 3, "2026-11-09": 3, "2026-11-10": 0, "2026-11-16": 3,
       "2026-11-17": 3, "2026-11-23": 3, "2026-11-24": 3, "2026-11-30": 4}
DEC = {"2026-12-14": 3, "2026-12-15": 3.5, "2026-12-21": "", "2026-12-22": ""}
MONTHS = {11: (25, 25, 625)}
EVENING = zurich(2026, 12, 27, 19)
# The real object's start, for the passes around the first January.
SPEC_2027 = {**SPEC, "startDate": "2027-01-01"}
FIRST_TUESDAY = zurich(2027, 1, 5, 19)


NOV_PAID = {11: serial(d("2026-12-03"))}


def sheet(hours=None, agent=None, months=MONTHS, paid=None):
    return FakeSheet({"2026": year_tab({**NOV, **DEC} if hours is None else hours, months,
                                       paid=paid),
                      "_agent": agent_tab(agent)})


def run(spec, book, *, dry_run, now):
    return app.cleaning_timesheet(spec, name="home", options=RunOptions(dry_run=dry_run),
                                  now=now, sheet=book)


@pytest.fixture
def ports(monkeypatch):
    """A wired agent, so a non-dry pass can run with no environment — and a mail port that
    blows up if anything so much as asks for it: this service sends no mail."""
    agent, asked_for = FakeAgent(), []

    def no_mail(options):
        asked_for.append(options)
        raise AssertionError("the cleaning timesheet constructed a mail port")

    monkeypatch.setattr(app, "agent_for", lambda options: agent)
    monkeypatch.setattr(app, "mailer_for", no_mail)
    return agent, asked_for


# --- the composition ------------------------------------------------------------------------

def test_a_dry_run_reads_and_performs_nothing(ports):
    agent, _ = ports
    book = sheet()
    plan = app.cleaning_timesheet(SPEC, name="home", options=RunOptions(dry_run=True),
                                  now=EVENING, sheet=book)
    # It SAW everything a real pass would act on ...
    assert plan.ask and plan.recap_due and plan.recap.state == timesheet.RECAP_DUE
    # ... and did none of it: no ask, no `_agent` write, no recap.
    assert agent.calls == [] and book.untouched
    assert not plan.asked and plan.recaps_sent == [] and not plan.pay_asked

    # The same for the pay question.
    unpaid = sheet(agent={"2026-11": ("", "2026-12-01T09:00:00+01:00")})
    plan = app.cleaning_timesheet(SPEC, name="home", options=RunOptions(dry_run=True),
                                  now=EVENING, sheet=unpaid)
    assert plan.pay_ask and agent.calls == [] and unpaid.untouched


def test_a_real_pass_asks_then_recaps_and_records_each_after_its_act(ports):
    agent, _ = ports
    book = sheet()
    plan = app.cleaning_timesheet(SPEC, name="home", options=RunOptions(dry_run=False),
                                  now=EVENING, sheet=book)
    assert [route for route, _ in agent.calls] == ["cleaning-hours", "cleaning-pay-recap"]
    assert [row[0] for _, row in book.appended] == ["2026-12-21", "2026-12-22", "2026-11"]
    assert plan.asked and plan.recaps_sent == ["2026-11"]
    # Only `_agent` was touched: the controller never writes the owner's tab.
    assert {tab for tab, _ in book.appended} == {"_agent"} and book.written == []


def test_a_failed_ask_ends_the_pass_with_nothing_recorded(monkeypatch, ports):
    monkeypatch.setattr(app, "agent_for", lambda options: FakeAgent(fail=True))
    book = sheet()
    with pytest.raises(RuntimeError, match="unreachable"):
        app.cleaning_timesheet(SPEC, name="home", options=RunOptions(dry_run=False),
                               now=EVENING, sheet=book)
    assert book.untouched


def test_no_mail_port_is_constructed_and_a_missing_mail_transport_fails_nothing(
        monkeypatch, ports):
    """The recap used to be a mail, and a pass with no transport configured was refused.
    Everything now goes to the agent: the mail port is not looked at, wired or not."""
    for name in ("MAIL_RELAY_URL", "MAIL_RELAY_TOKEN", "SMTP_HOST", "MAIL_TO"):
        monkeypatch.delenv(name, raising=False)
    agent, mail_asked_for = ports
    for dry_run in (True, False):
        plan = run(SPEC, sheet(), dry_run=dry_run, now=EVENING)
    assert mail_asked_for == [] and plan.recaps_sent == ["2026-11"]
    assert [route for route, _ in agent.calls] == ["cleaning-hours", "cleaning-pay-recap"]

    import inspect
    assert "mailer" not in inspect.signature(timesheet.carry_out).parameters
    assert not hasattr(timesheet, "Mailer") and not hasattr(timesheet, "recap_mail")
    source = inspect.getsource(app.cleaning_timesheet)
    assert "mailer_for" not in source and "Mailer" not in source


def test_the_pass_after_a_recap_asks_about_the_payment_and_a_paid_month_is_left_alone(ports):
    agent, _ = ports
    sent = {"2026-11": ("", "2026-12-27T09:00:00+01:00")}
    done = {**DEC, "2026-12-21": 3, "2026-12-22": 0}
    book = sheet(done, sent)
    plan = run(SPEC, book, dry_run=False, now=EVENING)
    assert agent.calls == [("cleaning-pay-ask", {
        "event": "payment_outstanding", "months": str(serial(d("2026-11-01"))),
        "amounts": "625"})]
    assert book.written == [("_agent", 1, 1, "2026-12-27T19:00:00+01:00")] and plan.pay_asked
    status = cleaning_timesheet._status(plan, dry_run=False)
    assert status["unpaid"] == ["2026-11"] and status["recap"] == "2026-11 sent 2026-12-27, not paid"
    assert "1 month(s) not paid; asked about the payment" in status["message"]

    agent.calls.clear()
    paid = sheet(done, sent, paid=NOV_PAID)
    plan = run(SPEC, paid, dry_run=False, now=EVENING)
    assert agent.calls == [] and paid.untouched
    status = cleaning_timesheet._status(plan, dry_run=False)
    assert status["unpaid"] == [] and status["recap"] == "2026-11 sent 2026-12-27, paid"
    assert status["phase"] == "InSync" and "not paid" not in status["message"]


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


def test_writes_on_without_an_agent_fails_before_anything_is_sent(monkeypatch):
    book = sheet()
    monkeypatch.setattr(app, "agent_for", lambda options: None)
    with pytest.raises(ConfigurationError, match="AGENT_WEBHOOK_URL"):
        app.cleaning_timesheet(SPEC, name="home", options=RunOptions(dry_run=False),
                               now=EVENING, sheet=book)
    assert book.untouched


# --- creating the tabs ----------------------------------------------------------------------

def test_a_dry_run_creates_nothing_and_says_what_it_would(ports):
    agent, _ = ports
    book = FakeSheet({})
    plan = run(SPEC_2027, book, dry_run=True, now=FIRST_TUESDAY)
    assert plan.create == {"2027": 2027, "_agent": None} and plan.created == []
    assert book.untouched and agent.calls == []

    status = cleaning_timesheet._status(plan, dry_run=True)
    assert status["phase"] == "Outstanding"
    assert status["outstanding"] == ["2027-01-04", "2027-01-05"]
    assert "would create tab '2027', '_agent'" in status["message"]
    assert "would ask" in status["message"]
    assert status["message"].endswith("(dry run, nothing written)")


def test_with_writes_on_missing_tabs_are_created_before_reading_then_the_pass_goes_on(ports):
    agent, _ = ports
    book = FakeSheet({})
    plan = run(SPEC_2027, book, dry_run=False, now=FIRST_TUESDAY)

    # One creating call per tab, each the whole tab.
    assert [tab for tab, _ in book.created] == ["2027", "_agent"]
    assert book.created[0][1] == layout.year_tab(2027, frozenset({0, 1}))
    assert plan.created == ["2027", "_agent"] and plan.create == {}
    # Then the same pass asks, against the tab that now exists, and records it in `_agent`.
    assert agent.calls[0][1]["dates"] == "2027-01-04, 2027-01-05"
    assert [row[0] for _, row in book.appended] == ["2027-01-04", "2027-01-05"]
    # After creation the controller never writes the year tab again.
    assert book.written == [] and book.written_together == []
    assert plan.recap is None and plan.recaps == []

    status = cleaning_timesheet._status(plan, dry_run=False)
    assert status["message"].startswith("created tab '2027', '_agent'; 2 of 2 outstanding; asked")


def test_the_next_pass_creates_nothing_more(ports):
    book = FakeSheet({})
    run(SPEC_2027, book, dry_run=False, now=FIRST_TUESDAY)
    again = run(SPEC_2027, book, dry_run=False, now=zurich(2027, 1, 5, 19, 10))
    assert len(book.created) == 2 and again.created == []
    assert "created" not in cleaning_timesheet._status(again, dry_run=False)["message"]


def test_a_tab_that_exists_is_never_recreated_or_repaired_even_when_broken(ports):
    agent, _ = ports
    broken = [["Data", "Ore"], ["04/01/2027", 3]]
    book = FakeSheet({"2027": [row[:] for row in broken], "_agent": agent_tab()})
    with pytest.raises(timesheet.SheetError, match="not found in row 1 of tab '2027'") as caught:
        run(SPEC_2027, book, dry_run=False, now=FIRST_TUESDAY)
    assert book.untouched and book.tabs["2027"] == broken and agent.calls == []
    assert cleaning_timesheet._failed(caught.value)["phase"] == "Failed"


def test_a_created_tab_that_reads_back_wrong_fails_the_pass_before_any_ask(ports):
    agent, _ = ports
    book = FakeSheet({}, read_back=lambda rows: [["" for _ in row] for row in rows])
    with pytest.raises(timesheet.SheetError, match="does not read back as written"):
        run(SPEC_2027, book, dry_run=False, now=FIRST_TUESDAY)
    assert agent.calls == [] and book.appended == []


def test_configuration_is_checked_before_a_tab_is_created(monkeypatch):
    monkeypatch.setattr(app, "agent_for", lambda options: None)
    book = FakeSheet({})
    with pytest.raises(ConfigurationError, match="AGENT_WEBHOOK_URL"):
        run(SPEC_2027, book, dry_run=False, now=FIRST_TUESDAY)
    assert book.created == []


def test_before_start_date_a_pass_does_nothing_at_all_even_with_writes_on(ports):
    agent, _ = ports
    book = FakeSheet({})
    plan = run(SPEC_2027, book, dry_run=False, now=zurich(2026, 12, 29, 19))
    assert book.untouched and book.reads == [] and agent.calls == []
    status = cleaning_timesheet._status(plan, dry_run=False)
    assert status["phase"] == "InSync" and status["expected"] == 0
    assert "nothing is expected before startDate" in status["message"]


def test_new_years_day_creates_the_new_tab_and_carries_the_rate(ports):
    spec_2026 = SPEC                                          # started a year ago
    months = {m: (0, 21, 0) for m in range(1, 13)}
    dec = {"2026-12-21": 3, "2026-12-22": 3, "2026-12-28": 3, "2026-12-29": ""}
    book = FakeSheet({"2026": year_tab(dec, months), "_agent": agent_tab()})
    plan = run(spec_2026, book, dry_run=False, now=zurich(2027, 1, 1, 9))
    ((tab, rows),) = book.created
    assert tab == "2027" and rows[1][layout.RATE] == 21
    assert plan.created == ["2027"]
    # December's recap waits on the 29th, which is still being chased.
    assert plan.recap.waiting_on == [d("2026-12-29")]


# --- the rate -------------------------------------------------------------------------------

def test_an_empty_rate_fails_the_pass_after_the_ask_and_sends_no_recap(ports):
    agent, _ = ports
    book = sheet(months={11: (25, "", 0)})
    with pytest.raises(timesheet.SheetError) as caught:
        run(SPEC, book, dry_run=False, now=EVENING)
    # The ask went out and was recorded: an empty rate does not stop the daily question.
    assert [route for route, _ in agent.calls] == ["cleaning-hours"]
    assert [row[0] for _, row in book.appended] == ["2026-12-21", "2026-12-22"]

    status = cleaning_timesheet._failed(caught.value)
    assert status["phase"] == "Failed"
    assert "asked about 2026-12-21, 2026-12-22" in status["message"]
    assert "the 2026-11 recap was not sent" in status["message"]
    assert "the rate for 2026-11 is empty" in status["message"]


def test_an_empty_rate_fails_a_dry_run_too_and_touches_nothing(ports):
    book = sheet(months={11: (25, "", 0)})
    with pytest.raises(timesheet.SheetError, match="the rate for 2026-11 is empty"):
        run(SPEC, book, dry_run=True, now=EVENING)
    assert book.untouched and ports[0].calls == []


# --- the `paid` header ----------------------------------------------------------------------

def test_an_existing_tab_without_a_paid_header_is_failed_naming_it_and_is_not_altered(ports):
    """The controller never restructures a tab. The owner types the header, or deletes the
    tab and lets it be created again; until then every pass says so."""
    agent, _ = ports
    grid = year_tab({**NOV, **DEC}, MONTHS, paid_header=False)
    before = [row[:] for row in grid]
    book = FakeSheet({"2026": grid, "_agent": agent_tab()})
    with pytest.raises(timesheet.SheetError) as caught:
        run(SPEC, book, dry_run=False, now=EVENING)
    status = cleaning_timesheet._failed(caught.value)
    assert status["phase"] == "Failed"
    assert "header 'paid' not found in row 1 of tab '2026'" in status["message"]
    # The hours question is not held up; the tab is exactly as it was.
    assert status["message"].startswith("asked about 2026-12-21, 2026-12-22; ")
    assert [route for route, _ in agent.calls] == ["cleaning-hours"]
    assert book.tabs["2026"] == before and book.written == [] and book.created == []

    dry = FakeSheet({"2026": [row[:] for row in before], "_agent": agent_tab()})
    with pytest.raises(timesheet.SheetError, match="header 'paid' not found"):
        run(SPEC, dry, dry_run=True, now=EVENING)
    assert dry.untouched


def test_a_tab_the_controller_creates_has_the_paid_header(ports):
    book = FakeSheet({})
    run(SPEC_2027, book, dry_run=False, now=FIRST_TUESDAY)
    assert book.tabs["2027"][0][layout.PAID] == "paid"
    run(SPEC_2027, book, dry_run=False, now=zurich(2027, 1, 5, 19, 10))    # and passes after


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
    assert status["recap"] == "2026-11 sent 2026-12-27, not paid"
    assert status["unpaid"] == ["2026-11"]
    assert status["lastAsked"] == "2026-12-27T18:00:00+00:00"


def test_everything_answered_is_in_sync_with_the_count_it_checked():
    done = {"2026-11": ("", "2026-12-01T09:10:00+01:00")}
    status = status_of(sheet({**DEC, "2026-12-21": 3, "2026-12-22": 0}, done, paid=NOV_PAID),
                       dry_run=True)
    assert status["phase"] == "InSync" and status["expected"] == 4
    assert status["outstanding"] == [] and status["recap"] == "2026-11 sent 2026-12-01, paid"
    assert status["unpaid"] == []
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
    assert status["recap"] == "2026-11 waiting on 2026-11-30" and status["unpaid"] == []


def test_a_recap_due_before_the_pay_hour_says_it_waits_for_the_hour():
    status = status_of(sheet(NOV), dry_run=True, now=zurich(2026, 12, 1, 8))
    assert status["recap"] == "2026-11 due, sent after the hour"
    assert "would send" not in status["message"]
    later = status_of(sheet(NOV), dry_run=True, now=zurich(2026, 12, 1, 9))
    assert later["recap"] == "2026-11 due (dry run, not sent)"
    assert "would send the 2026-11 recap" in later["message"]


def test_a_failure_is_a_status_with_a_timestamp_naming_what_is_missing():
    try:
        status_of(FakeSheet({"2026": [["date", "day", "hours"]], "_agent": agent_tab()}),
                  dry_run=True)
    except timesheet.SheetError as exc:
        status = cleaning_timesheet._failed(exc)
    assert status["phase"] == "Failed" and status["lastPass"]
    assert status["message"] == "header 'note' not found in row 1 of tab '2026'"


def test_a_recap_that_cannot_be_read_says_why_in_the_status():
    plan = run(SPEC_2027, FakeSheet({}), dry_run=True, now=zurich(2027, 2, 2, 19))
    status = cleaning_timesheet._status(plan, dry_run=True)
    assert status["recap"] == "2027-01 not sent: tab '2027' does not exist yet"


def test_every_phase_and_status_key_exists_in_the_crd(ports):
    """Unknown status keys are PRUNED on a status patch and the write still succeeds (measured
    2026-10-21, see the TaskSweep test) — so a key the CRD lacks vanishes silently."""
    declared = SCHEMA["properties"]["status"]["properties"]
    allowed = set(declared["phase"]["enum"])
    unread = timesheet.calendar_only(EVENING, timesheet.Spec.from_dict(SPEC, name="home"))
    samples = [status_of(sheet(), dry_run=True), status_of(sheet(), dry_run=False),
               status_of(sheet({**DEC, "2026-12-21": 1, "2026-12-22": 1},
                               {"2026-11": ("", "2026-12-01T09:10:00+01:00")}, paid=NOV_PAID),
                         dry_run=True),
               cleaning_timesheet._status(unread), cleaning_timesheet._failed(RuntimeError("x"))]
    assert {s["phase"] for s in samples} == allowed
    for s in samples:
        assert set(s) <= set(declared), f"written but not declared: {set(s) - set(declared)}"
    assert declared["outstanding"]["type"] == "array" and declared["expected"]["type"] == "integer"
    assert all("unpaid" in s for s in samples[:4]) and declared["unpaid"]["type"] == "array"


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
    required = {name: SPEC[name] for name in SCHEMA["properties"]["spec"]["required"]}
    assert set(required) == {"startDate", "tabPattern"}
    bare = timesheet.Spec.from_dict(required, name="home")
    assert sorted(bare.work_days) == [timesheet.WEEKDAYS[x] for x in crd["workDays"]["default"]]
    assert bare.ask_after_hour == crd["askAfterHour"]["default"]
    assert bare.timezone == crd["timezone"]["default"]
    assert bare.backfill_days == crd["backfillDays"]["default"]
    assert bare.pay_after_hour == crd["payAfterHour"]["default"]
    routes = crd["routes"]["properties"]
    assert (bare.routes.hours, bare.routes.recap, bare.routes.pay_ask) == (
        routes["hours"]["default"], routes["recap"]["default"], routes["payAsk"]["default"])
    # The reset routes are declared and have no default: not naming one is how a topic is
    # left out, so neither the API server nor the rule may fill one in.
    assert set(routes) == {*timesheet.DEFAULT_ROUTES, *timesheet.RESET_ROUTES}
    assert not any("default" in routes[name] for name in timesheet.RESET_ROUTES)
    assert (bare.routes.hours_reset, bare.routes.pay_reset) == (None, None)
    # An object with no `routes` at all still gets each route's default from the API server.
    assert crd["routes"]["default"] == {}
    assert set(crd["workDays"]["items"]["enum"]) == set(timesheet.WEEKDAYS)


HOME_NOV = ["2026-11-02", "2026-11-03", "2026-11-09", "2026-11-10", "2026-11-16", "2026-11-17",
            "2026-11-23", "2026-11-24", "2026-11-30"]
HOME_DEC = ["2026-12-01", "2026-12-07", "2026-12-08", "2026-12-14", "2026-12-15", "2026-12-21",
            "2026-12-22", "2026-12-28", "2026-12-29"]


def _owner_types(book, hours, rate=None):
    """The owner fills cells of the created 2026 tab; the sheet's formulas are stood in for."""
    grid = book.tabs["2026"]
    by_date = {row[layout.DATE]: row for row in grid[1:]}
    for day, value in hours.items():
        by_date[serial(d(day))][layout.HOURS] = value
    for month in range(1, 13):
        total = sum(row[layout.HOURS] for row in grid[1:]
                    if isinstance(row[layout.HOURS], (int, float))
                    and timesheet.to_date(row[layout.DATE]).month == month)
        grid[month][layout.TOTAL_HOURS] = total
        grid[month][layout.RATE] = "" if rate is None else rate
        grid[month][layout.AMOUNT] = 0 if rate is None else total * rate
    grid[13][layout.TOTAL_HOURS] = sum(grid[m][layout.TOTAL_HOURS] for m in range(1, 13))
    grid[13][layout.AMOUNT] = sum(grid[m][layout.AMOUNT] for m in range(1, 13))


def test_the_home_object_as_it_is_deployed_from_its_first_pass_to_new_year(ports):
    """`home` says `dryRun: false` and starts on 2026-11-01, in the past: what the cluster does
    with it, pass by pass — the object itself, through the controller's own driver setting."""
    agent, _ = ports
    spec, dry_run = OBJECT["spec"], OBJECT["spec"].get("dryRun", True)
    assert dry_run is False and spec["startDate"] == "2026-11-01"

    # The first pass: the 2026 tab and `_agent` are created. The tab holds the whole year;
    # nothing before startDate is ever expected. November is over and its days are past the
    # backfill window, so its recap is due at once — and the rate is empty: Failed, naming it.
    book = FakeSheet({})
    with pytest.raises(timesheet.SheetError, match="the rate for 2026-11 is empty") as failed:
        run(spec, book, dry_run=dry_run, now=zurich(2026, 12, 29, 15))
    assert [tab for tab, _ in book.created] == ["2026", "_agent"]
    assert timesheet.to_date(book.tabs["2026"][1][layout.DATE]) == d("2026-01-05")
    assert agent.calls == [] and cleaning_timesheet._failed(failed.value)["phase"] == "Failed"

    # 18:00: the hours question names the work days of the last 14 days, and no others. It
    # goes out although the pass is Failed. November and early December are never asked about.
    with pytest.raises(timesheet.SheetError, match="^asked about 2026-12-15, "):
        run(spec, book, dry_run=dry_run, now=zurich(2026, 12, 29, 18))
    assert agent.calls == [("cleaning-hours", {
        "event": "hours_outstanding", "timesheet": "home",
        "dates": "2026-12-15, 2026-12-21, 2026-12-22, 2026-12-28, 2026-12-29", "count": 5})]
    assert len(book.created) == 2
    agent.calls.clear()

    # Hours typed, rate still empty: nothing is sent. The rate is what releases the recap.
    _owner_types(book, {day: 3 for day in HOME_NOV + HOME_DEC})
    with pytest.raises(timesheet.SheetError, match="the rate for 2026-11 is empty"):
        run(spec, book, dry_run=dry_run, now=zurich(2026, 12, 30, 20))
    assert agent.calls == []

    # The rate typed: November's recap goes in the next pass (it is past 09:00), once.
    _owner_types(book, {}, rate=20)
    plan = run(spec, book, dry_run=dry_run, now=zurich(2026, 12, 30, 20, 10))
    ((route, body),) = agent.calls
    assert route == "cleaning-pay-recap" and plan.recaps_sent == ["2026-11"]
    assert (body["hours"], body["rate"], body["amount"], body["unanswered"]) == (
        "27", "20", "540", "none")
    # "Year so far" is the Total row as it is NOW: December's typed hours are already in it.
    assert (body["year_hours"], body["year_amount"]) == ("54", "1080")
    agent.calls.clear()

    # New Year (the fake sheet keeps no appended row, so `_agent` is set as that pass left it,
    # and November marked paid). The 2027 tab is created with December's rate carried over;
    # at 09:00 December's recap goes out.
    book.tabs["_agent"].append(["2026-11", "2026-12-30T20:20:00+01:00",
                                "2026-12-30T20:10:00+01:00"])
    book.tabs["2026"][11][layout.PAID] = serial(d("2026-12-31"))
    plan = run(spec, book, dry_run=dry_run, now=zurich(2027, 1, 1, 0, 5))
    assert plan.created == ["2027"] and book.created[-1][1][1][layout.RATE] == 20
    # Nothing is SAID before payAfterHour. November is paid and no recapped month is left
    # unpaid, so the pay topic's session is reset — silently, and before December's recap
    # arrives in it, not after.
    assert agent.calls == [("cleaning-pay-reset", {
        "event": "payment_complete", "event_type": "payment_complete", "timesheet": "home"})]
    assert book.appended[-1] == ("_agent", ["reset:pay", "2027-01-01T00:05:00+01:00", ""])
    book.tabs["_agent"].append(["reset:pay", "2027-01-01T00:05:00+01:00", ""])
    agent.calls.clear()
    plan = run(spec, book, dry_run=dry_run, now=zurich(2027, 1, 1, 9))
    assert [route for route, _ in agent.calls] == ["cleaning-pay-recap"]
    assert plan.recaps_sent == ["2026-12"] and agent.calls[0][1]["hours"] == "27"


def test_typing_the_rate_before_the_hours_sends_novembers_recap_with_none():
    """A trap of starting in the past, pinned so it is known: November's days are older than
    `backfillDays`, so nothing waits for them. The moment the month has a rate its recap goes
    out — once — with whatever hours are in the sheet. Hours first, rate last."""
    spec = OBJECT["spec"]
    book = FakeSheet({})
    parsed = timesheet.Spec.from_dict(spec, name="home")
    timesheet.create_tabs(timesheet.plan(zurich(2026, 12, 29, 15), parsed, book), parsed, book)
    _owner_types(book, {}, rate=20)
    plan = timesheet.plan(zurich(2026, 12, 30, 9), parsed, book)
    (due,) = plan.recap_due
    assert due.month == "2026-11" and due.body()["hours"] == "0" and due.body()["amount"] == "0"
    assert due.body()["unanswered"] == ", ".join(HOME_NOV)


def test_an_existing_2026_tab_in_another_layout_fails_every_pass_and_is_never_touched(ports):
    agent, _ = ports
    old = [["Data", "Ore", "Totale"], ["02/11/2026", 3, ""]]
    book = FakeSheet({"2026": [row[:] for row in old]})
    for now in (zurich(2026, 12, 29, 18), zurich(2027, 1, 1, 9)):
        with pytest.raises(timesheet.SheetError,
                           match="header 'date', 'hours', 'note' not found in row 1 of tab '2026'"):
            run(OBJECT["spec"], book, dry_run=False, now=now)
    # Nothing asked, nothing created — not even `_agent` — and the tab is as it was.
    assert agent.calls == [] and book.untouched and book.tabs["2026"] == old

    # Once the window has left 2026 the 2027 tab is made and the hours question goes out, but
    # the two 2026 months can never be quoted: the pass stays Failed until the tab is renamed.
    with pytest.raises(timesheet.SheetError, match="the 2026-11 recap was not sent"):
        run(OBJECT["spec"], book, dry_run=False, now=zurich(2027, 1, 20, 18))
    assert [tab for tab, _ in book.created] == ["2027", "_agent"] and book.tabs["2026"] == old
    assert [route for route, _ in agent.calls] == ["cleaning-hours"]


def test_the_home_object_acts_parses_and_names_no_spreadsheet():
    assert OBJECT["kind"] == CRD["spec"]["names"]["kind"]
    # Go-live: the object asks to act. The CRD's default stays dry-run (pinned above), so an
    # object that does not say so still cannot.
    assert OBJECT["spec"]["dryRun"] is False
    assert OBJECT["metadata"]["annotations"]["argocd.argoproj.io/sync-options"] == (
        "SkipDryRunOnMissingResource=true")
    timesheet.Spec.from_dict(OBJECT["spec"], name=OBJECT["metadata"]["name"])
    declared = set(SCHEMA["properties"]["spec"]["properties"])
    assert set(OBJECT["spec"]) <= declared
    assert OBJECT["spec"]["startDate"] == "2026-11-01"
    # This repo is public: the id is an env var, and no field exists that could carry it.
    assert not any("spreadsheet" in key.lower() for key in declared)


def test_the_header_fields_are_deleted_not_left_optional():
    """The controller creates the tab, so there is no header for anyone to configure — in the
    CRD, the object, or the rule."""
    declared = set(SCHEMA["properties"]["spec"]["properties"])
    assert declared == {"startDate", "tabPattern", "workDays", "askAfterHour", "timezone",
                        "backfillDays", "payAfterHour", "routes", "dryRun"}
    assert "agentRoute" not in OBJECT["spec"]
    assert OBJECT["spec"]["routes"] == {"hours": "cleaning-hours", "recap": "cleaning-pay-recap",
                                        "payAsk": "cleaning-pay-ask",
                                        "hoursReset": "cleaning-hours-reset",
                                        "payReset": "cleaning-pay-reset"}
    assert not {"headers", "summary"} & (declared | set(OBJECT["spec"]))
    text = (ROOT / "deploy/operator/cleaningtimesheet-home.yml").read_text()
    assert "REPLACE-ME" not in text and "monthNames" not in text
    start = SCHEMA["properties"]["spec"]["properties"]["startDate"]
    import re
    assert re.match(start["pattern"], OBJECT["spec"]["startDate"])
    assert re.match(SCHEMA["properties"]["spec"]["properties"]["tabPattern"]["pattern"],
                    OBJECT["spec"]["tabPattern"])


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


# --- the reset, through the composition ------------------------------------------------------

RESET_SPEC = {**SPEC, "routes": {**SPEC["routes"], "hoursReset": "cleaning-hours-reset",
                                 "payReset": "cleaning-pay-reset"}}
ANSWERED = {**DEC, "2026-12-21": 3, "2026-12-22": 0}
ASKED = {"2026-12-21": ("2026-12-22T18:00:00+01:00", ""),
         "2026-12-22": ("2026-12-22T18:00:00+01:00", ""),
         "2026-11": ("2026-12-02T09:00:00+01:00", "2026-12-01T09:00:00+01:00")}


def test_a_dry_run_posts_no_reset_and_says_it_would(ports):
    agent, _ = ports
    book = sheet(ANSWERED, ASKED, paid=NOV_PAID)
    plan = run(RESET_SPEC, book, dry_run=True, now=EVENING)
    assert plan.hours_reset and plan.pay_reset
    assert agent.calls == [] and book.untouched
    message = cleaning_timesheet._status(plan, dry_run=True)["message"]
    assert "would post the hours topic's session reset" in message
    assert "would post the pay topic's session reset" in message


def test_a_real_pass_posts_each_reset_and_records_it_and_the_status_says_posted(ports):
    agent, _ = ports
    book = sheet(ANSWERED, ASKED, paid=NOV_PAID)
    plan = run(RESET_SPEC, book, dry_run=False, now=EVENING)
    assert [route for route, _ in agent.calls] == ["cleaning-hours-reset", "cleaning-pay-reset"]
    assert [row[0] for _, row in book.appended] == ["reset:hours", "reset:pay"]
    assert book.written == [] and {tab for tab, _ in book.appended} == {"_agent"}
    status = cleaning_timesheet._status(plan, dry_run=False)
    assert status["phase"] == "InSync"
    assert "posted the hours topic's session reset" in status["message"]
    assert "posted the pay topic's session reset" in status["message"]
    # A 202 says nothing about the plugin, so the status never claims the session WAS reset.
    assert "would" not in status["message"]


def test_a_blocked_pass_still_resets_the_hours_topic_and_says_so_in_the_failure(ports):
    """An empty rate fails the pass after everything that could be done was done; the hours
    topic's reset is one of those things."""
    agent, _ = ports
    book = sheet(ANSWERED, {k: v for k, v in ASKED.items() if k != "2026-11"},
                 months={11: (25, "", 0)})
    with pytest.raises(timesheet.SheetError) as caught:
        run(RESET_SPEC, book, dry_run=False, now=EVENING)
    assert [route for route, _ in agent.calls] == ["cleaning-hours-reset"]
    message = str(caught.value)
    assert message.startswith("posted the hours topic's session reset; ")
    assert "the rate for 2026-11 is empty" in message


def test_the_objects_reset_routes_are_the_two_the_agent_host_declares():
    routes = timesheet.Spec.from_dict(OBJECT["spec"], name="home").routes
    assert (routes.hours_reset, routes.pay_reset) == ("cleaning-hours-reset",
                                                      "cleaning-pay-reset")
    import re
    declared = SCHEMA["properties"]["spec"]["properties"]["routes"]["properties"]
    for key in timesheet.RESET_ROUTES:
        assert re.match(declared[key]["pattern"], OBJECT["spec"]["routes"][key])
