"""The cleaning timesheet's agent tools: the first real write tool, and what it refuses.

Every refusal is tested for two things at once — that the agent is TOLD (an error it can relay,
never a quiet success) and that NOTHING was written.
"""

import ast
import contextlib
import io
import json
import pathlib
import re

import pytest

from reconciler import timesheet
from reconciler.agent_tools import cleaning_timesheet, registry
from reconciler.agent_tools.cleaning_timesheet import GET_TOOL, RECORD_TOOL, Timesheet
from reconciler.agent_tools.registry import Refusal, Unavailable
from reconciler.agent_tools.server import serve
from reconciler import timesheet_layout as layout
from timesheet_fakes import FakeSheet, d, serial, spec, year_tab, zurich

ROOT = pathlib.Path(__file__).resolve().parents[1]
DEC = {"2026-12-14": 3, "2026-12-15": 0, "2026-12-21": "", "2026-12-22": ""}
NOW = zurich(2026, 12, 27, 19)


def tools(hours=DEC, now=NOW, notes=None, **tabs):
    sheet = FakeSheet({"2026": year_tab(hours, notes=notes), **tabs})
    return Timesheet(spec(), sheet, clock=lambda: now), sheet


# --- get ------------------------------------------------------------------------------------

def test_get_reports_the_window_the_outstanding_days_and_what_is_recorded():
    server, sheet = tools()
    view = server.get()
    assert view["window"] == {"from": "2026-12-13", "to": "2026-12-27"}
    assert view["expected"] == ["2026-12-14", "2026-12-15", "2026-12-21", "2026-12-22"]
    assert view["outstanding"] == ["2026-12-21", "2026-12-22"]
    assert view["recorded"] == {"2026-12-14": 3, "2026-12-15": 0}
    assert view["missing_rows"] == [] and view["timezone"] == "Europe/Zurich"
    assert view["notes"] == {}
    assert sheet.untouched


def test_get_returns_the_notes_beside_the_recorded_values():
    server, sheet = tools(notes={"2026-12-15": "holiday", "2026-12-21": "to confirm"})
    view = server.get()
    assert view["recorded"] == {"2026-12-14": 3, "2026-12-15": 0}
    assert view["notes"] == {"2026-12-15": "holiday", "2026-12-21": "to confirm"}
    assert sheet.untouched


def test_get_needs_no_agent_tab_and_reads_the_sheet_every_call():
    """A session with no memory of the ask rebuilds its picture from the sheet — and must not
    answer from a snapshot (the fit-test fixture's failure)."""
    server, sheet = tools()
    assert "2026-12-21" in server.get()["outstanding"]
    sheet.tabs["2026"] = year_tab({**DEC, "2026-12-21": 4})
    assert "2026-12-21" not in server.get()["outstanding"]
    assert "_agent" not in {tab for tab, _ in sheet.reads}


def test_the_tool_and_the_controller_agree_on_what_is_expected():
    server, _ = tools()
    assert server.get()["expected"] == [x.isoformat() for x in timesheet.expected(NOW, spec())]


# --- record: the write ----------------------------------------------------------------------

def test_record_writes_a_number_into_exactly_one_cell():
    server, sheet = tools()
    assert server.record("2026-12-22", 3.5) == {"recorded": {"date": "2026-12-22", "hours": 3.5}}
    # Row 4 (0-based) is 2026-12-22 in `year_tab`; `hours` is column C. One write, no append.
    assert sheet.written == [("2026", 4, layout.HOURS, 3.5)]
    assert sheet.appended == [] and sheet.written_together == [] and sheet.created == []
    assert isinstance(sheet.written[0][3], float)


def test_zero_is_recorded_as_a_number_not_skipped():
    server, sheet = tools()
    server.record("2026-12-21", 0)
    assert sheet.written == [("2026", 3, 2, 0)]
    assert sheet.written[0][3] == 0 and isinstance(sheet.written[0][3], int)


def test_whole_hours_are_written_as_integers():
    server, sheet = tools()
    server.record("2026-12-21", 4.0)
    assert sheet.written[0][3] == 4 and isinstance(sheet.written[0][3], int)


def test_the_hours_column_is_found_by_header_when_writing_too():
    grid = [["note", "hours", "date"], ["", "", serial(d("2026-12-21"))],
            ["", "", serial(d("2026-12-22"))]]
    sheet = FakeSheet({"2026": grid})
    Timesheet(spec(), sheet, clock=lambda: NOW).record("2026-12-22", 2, "late")
    assert sheet.written_together == [("2026", [(2, 1, 2), (2, 0, "late")])]


# --- record: the note -----------------------------------------------------------------------

def test_a_note_is_written_with_the_hours_in_one_request():
    server, sheet = tools()
    assert server.record("2026-12-22", 0, "holiday") == {
        "recorded": {"date": "2026-12-22", "hours": 0, "note": "holiday"}}
    # ONE call carrying both cells of the same row — never two writes that could half-land.
    assert sheet.written_together == [("2026", [(4, layout.HOURS, 0), (4, layout.NOTE, "holiday")])]
    assert sheet.written == [] and sheet.appended == []


@pytest.mark.parametrize("note", [None, "", "   "])
def test_no_note_means_the_one_cell_write_as_before(note):
    server, sheet = tools()
    assert server.record("2026-12-22", 3, note) == {"recorded": {"date": "2026-12-22",
                                                                 "hours": 3}}
    assert sheet.written == [("2026", 4, layout.HOURS, 3)] and sheet.written_together == []


@pytest.mark.parametrize("note", ["=HYPERLINK(\"http://x\")", "+41 79 000 00 00", "-2h", "@home"])
def test_a_note_that_looks_like_a_formula_is_written_as_the_text_it_is(note):
    """The tool hands the port the string unchanged and the port writes it RAW (see
    `test_sheets_adapter`): nothing is stripped, escaped or evaluated."""
    server, sheet = tools()
    server.record("2026-12-22", 3, note)
    ((_, cells),) = sheet.written_together
    assert cells[1] == (4, layout.NOTE, note) and isinstance(cells[1][2], str)


def test_a_note_is_trimmed_and_may_be_exactly_eighty_characters():
    server, sheet = tools()
    server.record("2026-12-22", 3, "  " + "n" * 80 + " ")
    assert sheet.written_together[0][1][1][2] == "n" * 80


@pytest.mark.parametrize("note, said", [
    ("n" * 81, "at most 80 characters, got 81"),
    ("first\nsecond", "one line"),
    ("first\r\nsecond", "one line"),
    ("first\u2028second", "one line"),
    ("trailing\n", "one line"),
    (42, "note must be text"),
    (["holiday"], "note must be text"),
])
def test_a_note_too_long_or_with_a_line_break_refuses_the_whole_call(note, said):
    server, sheet = tools()
    with pytest.raises(Refusal, match=said):
        server.record("2026-12-22", 3, note)
    assert sheet.untouched                                 # not even the hours


def test_a_note_cell_that_already_has_something_is_left_and_the_answer_says_so():
    server, sheet = tools(notes={"2026-12-22": "Easter"})
    answer = server.record("2026-12-22", 0, "holiday")
    # The hours rules decided the write: the hours go in, alone.
    assert sheet.written == [("2026", 4, layout.HOURS, 0)] and sheet.written_together == []
    assert answer["recorded"] == {"date": "2026-12-22", "hours": 0}
    assert "already has 'Easter'" in answer["note_not_written"]


def test_a_note_never_rescues_a_refused_record():
    server, sheet = tools()
    for date_, hours in (("2026-12-15", 2), ("2026-12-23", 2), ("2026-12-22", 30)):
        with pytest.raises(Refusal):
            server.record(date_, hours, "a note")
    assert sheet.untouched


# --- record: the refusals -------------------------------------------------------------------

def refused(server, sheet, date, hours, match):
    with pytest.raises(Refusal, match=match):
        server.record(date, hours)
    assert sheet.written == [] and sheet.appended == []


@pytest.mark.parametrize("date", ["2026-12-23",       # a Wednesday
                                  "2026-12-07",       # a Monday, but aged out of the window
                                  "2026-12-28",       # a Monday that has not happened yet
                                  "2025-12-22"])
def test_a_date_that_is_not_expected_is_refused(date):
    server, sheet = tools()
    refused(server, sheet, date, 3, "not an expected work day")


def test_today_is_refused_before_the_asking_hour_and_accepted_after():
    monday = {"2026-12-21": ""}
    server, sheet = tools(monday, now=zurich(2026, 12, 21, 12))
    refused(server, sheet, "2026-12-21", 3, "not an expected work day")
    server, sheet = tools(monday, now=zurich(2026, 12, 21, 18))
    server.record("2026-12-21", 3)
    assert len(sheet.written) == 1


def test_a_date_with_no_row_is_refused_and_no_row_is_ever_appended():
    server, sheet = tools({k: v for k, v in DEC.items() if k != "2026-12-22"})
    refused(server, sheet, "2026-12-22", 3, "no row for 2026-12-22")


@pytest.mark.parametrize("existing", [3, 0, 0.0, "sick"])
def test_a_cell_that_already_has_a_value_is_never_overwritten(existing):
    server, sheet = tools({**DEC, "2026-12-22": existing})
    with pytest.raises(Refusal, match="already has a value") as caught:
        server.record("2026-12-22", 5)
    assert repr(existing) in str(caught.value)       # the refusal reports the value
    assert sheet.written == []


@pytest.mark.parametrize("hours", [-1, 24.5, 100, "3.5", "three", None, True, float("nan"),
                                   float("inf"), [3]])
def test_hours_must_be_a_number_in_range(hours):
    server, sheet = tools()
    refused(server, sheet, "2026-12-22", hours, "hours must be")


@pytest.mark.parametrize("date", [None, "", "22/12/2026", "2026-12-22T00:00", "tuesday",
                                  20261222, "2026-13-45"])
def test_a_date_is_required_and_must_be_a_real_iso_date(date):
    server, sheet = tools()
    refused(server, sheet, date, 3, "date")


def test_a_missing_tab_or_header_is_an_error_not_a_write():
    server = Timesheet(spec(), FakeSheet({}), clock=lambda: NOW)
    with pytest.raises(timesheet.MissingTab):
        server.record("2026-12-22", 3)
    sheet = FakeSheet({"2026": [["date", "ore", "note"], [serial(d("2026-12-22")), "", ""]]})
    with pytest.raises(timesheet.SheetError, match="'hours' not found"):
        Timesheet(spec(), sheet, clock=lambda: NOW).record("2026-12-22", 3)
    assert sheet.untouched


def test_the_tool_never_creates_a_tab_and_nothing_before_start_date_is_recordable():
    """Creating a tab is the controller's. Before the tab exists the tool fails, loudly."""
    late = Timesheet(spec(startDate="2027-01-01"), FakeSheet({}), clock=lambda: NOW)
    assert late.get()["expected"] == []
    with pytest.raises(Refusal, match="not an expected work day"):
        late.record("2026-12-22", 3)
    sheet = FakeSheet({})
    first = Timesheet(spec(startDate="2027-01-01"), sheet, clock=lambda: zurich(2027, 1, 5, 19))
    with pytest.raises(timesheet.MissingTab, match="'2027'"):
        first.record("2027-01-05", 3)
    assert sheet.untouched


# --- the schema -----------------------------------------------------------------------------

def test_the_schema_pins_both_fields_rather_than_describing_them():
    """The 2026-12-09 fit test's one defect was a tool that DESCRIBED a field."""
    schema = RECORD_TOOL["inputSchema"]
    assert schema["required"] == ["date", "hours"] and schema["additionalProperties"] is False
    assert schema["properties"]["date"]["type"] == "string"
    pattern = re.compile(schema["properties"]["date"]["pattern"])
    assert pattern.match("2026-12-22") and not pattern.match("22.12.2026")
    hours = schema["properties"]["hours"]
    assert (hours["type"], hours["minimum"], hours["maximum"]) == ("number", 0, 24)
    assert GET_TOOL["inputSchema"]["properties"] == {}


def test_the_schema_pins_the_note_too_and_it_is_optional():
    schema = RECORD_TOOL["inputSchema"]
    note = schema["properties"]["note"]
    assert (note["type"], note["maxLength"]) == ("string", 80)
    pattern = re.compile(note["pattern"])
    assert pattern.match("holiday") and pattern.match("")
    assert not pattern.match("two\nlines") and not pattern.match("two\rlines")
    assert "note" not in schema["required"]
    assert set(schema["properties"]) == {"date", "hours", "note"}


def test_the_tool_names_are_pinned():
    """An agent's memory outlives a rename (see `mcp_server.GET_TOOL`)."""
    assert [t["name"] for t in cleaning_timesheet.TOOLS] == ["get_cleaning_timesheet",
                                                             "record_cleaning_hours"]


def _said(tool) -> str:
    return " ".join(tool["description"].split())


def test_the_descriptions_alone_tell_a_session_that_never_saw_the_question_what_to_do():
    """The question lands in General; the owner may answer in another topic, which is another
    session with no memory of it. The descriptions are all that session is given, so the
    phrases that carry the procedure are pinned: when to start, with which tool, and why."""
    get, record = _said(GET_TOOL), _said(RECORD_TOOL)

    # What sets it off: the three things the owner may say.
    assert "Call this FIRST whenever the owner mentions cleaning hours or the cleaner, " \
           "or gives hours for a day" in get
    # Without having seen the question.
    assert "even if nobody asked about it in this conversation" in get
    assert "another conversation that you cannot see" in get
    assert "You do not remember what was asked earlier" in get
    assert "Never answer from memory" in get
    # The order: read, then record.
    assert "then use record_cleaning_hours" in get
    assert "ALWAYS call get_cleaning_timesheet first" in record
    assert "a question you do not remember asking" in record
    assert "must be one of the outstanding dates from get_cleaning_timesheet" in record
    # And never a guess.
    assert "ASK which day" in record
    assert "never guess a date and never invent a number" in record


def test_both_descriptions_keep_cleaning_hours_away_from_invoices_and_cycles():
    """Found on the host: given cleaning hours, the agent called the invoice reader
    (`list_cycles`) and offered to put the hours on an invoice."""
    get, record = _said(GET_TOOL), _said(RECORD_TOOL)
    for said in (get, record):
        assert "Cleaning hours have nothing to do with invoices or reconciler cycles" in said
    assert "do not look for them with the cycle or invoice tools (list_cycles" in get
    assert "never offer to put them on an invoice" in get
    assert "These two tools are the only ones for cleaning hours" in get
    assert "never onto an invoice" in record
    assert "never through the cycle or invoice tools" in record


def test_each_description_names_the_other_tool_exactly_as_it_is_registered():
    assert RECORD_TOOL["name"] in _said(GET_TOOL)
    assert GET_TOOL["name"] in _said(RECORD_TOOL)
    assert registry.DEFAULT.get(GET_TOOL["name"]).listing()["description"] \
        == GET_TOOL["description"]
    assert registry.DEFAULT.get(RECORD_TOOL["name"]).listing()["description"] \
        == RECORD_TOOL["description"]


def test_both_tools_are_registered_with_the_schemas_this_module_declares():
    for declared in (GET_TOOL, RECORD_TOOL):
        assert registry.DEFAULT.get(declared["name"]).listing() == declared


# --- the protocol ---------------------------------------------------------------------------

def drive(server, *messages):
    """Through the real registry and the real stdio loop, with `server` as what the two
    registered functions resolve to."""
    pipe = io.StringIO("".join(json.dumps(m) + "\n" for m in messages))
    out = io.StringIO()
    with pytest.MonkeyPatch.context() as patch, contextlib.redirect_stdout(out):
        patch.setattr(cleaning_timesheet, "_resolved", server)
        serve(registry.DEFAULT, stdin=pipe)
    return [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]


def call(name, arguments, msg_id=1):
    return {"jsonrpc": "2.0", "id": msg_id, "method": "tools/call",
            "params": {"name": name, "arguments": arguments}}


def test_serve_handles_initialize_list_and_both_tools():
    server, sheet = tools()
    replies = drive(
        server,
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        call("get_cleaning_timesheet", {}, 3),
        call("record_cleaning_hours", {"date": "2026-12-22", "hours": 3.5}, 4),
    )
    assert [r["id"] for r in replies] == [1, 2, 3, 4]
    assert replies[0]["result"]["serverInfo"]["name"] == "reconciler-agent-tools"
    assert len(replies[1]["result"]["tools"]) == 2
    assert json.loads(replies[2]["result"]["content"][0]["text"])["outstanding"]
    assert "isError" not in replies[3]["result"]
    assert json.loads(replies[3]["result"]["content"][0]["text"]) == {
        "recorded": {"date": "2026-12-22", "hours": 3.5}}
    assert sheet.written == [("2026", 4, 2, 3.5)]


@pytest.mark.parametrize("arguments, said", [
    ({"date": "2026-12-23", "hours": 3}, "not an expected work day"),
    ({"date": "2026-12-15", "hours": 3}, "already has a value (0)"),
    ({"date": "2026-12-22", "hours": "3"}, "hours must be a number"),
    ({"date": "2026-12-22"}, "hours is required"),
    ({"hours": 3}, "date is required"),
    ({"date": "2026-12-22", "hours": 3, "overwrite": True}, "unknown argument"),
    ({"date": "2026-12-22", "hours": 3, "note": "x" * 81}, "at most 80 characters"),
    ({"date": "2026-12-22", "hours": 3, "note": "a\nb"}, "one line"),
])
def test_every_refusal_reaches_the_agent_as_an_error(arguments, said):
    server, sheet = tools()
    (reply,) = drive(server, call("record_cleaning_hours", arguments))
    assert reply["result"]["isError"] is True
    assert said in reply["result"]["content"][0]["text"]
    assert sheet.written == []


def test_a_note_goes_through_the_protocol_and_comes_back_in_the_answer():
    server, sheet = tools()
    (reply,) = drive(server, call("record_cleaning_hours",
                                  {"date": "2026-12-22", "hours": 0, "note": "holiday"}))
    assert json.loads(reply["result"]["content"][0]["text"]) == {
        "recorded": {"date": "2026-12-22", "hours": 0, "note": "holiday"}}
    assert sheet.written_together == [("2026", [(4, 2, 0), (4, 3, "holiday")])]


def test_a_failed_write_is_an_error_result_and_the_session_survives():
    class Broken(FakeSheet):
        def write_cell(self, *args):
            raise RuntimeError("google sheets write of '2026'!D6: HTTP 403 no permission")

    server = Timesheet(spec(), Broken({"2026": year_tab(DEC)}), clock=lambda: NOW)
    replies = drive(server, call("record_cleaning_hours", {"date": "2026-12-22", "hours": 3}),
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert replies[0]["result"]["isError"] is True
    assert replies[0]["result"]["content"][0]["text"].startswith("failed: ")
    assert "HTTP 403" in replies[0]["result"]["content"][0]["text"]
    assert replies[1]["result"]["tools"]


def test_an_unknown_tool_is_refused():
    server, _ = tools()
    (reply,) = drive(server, call("clear_cleaning_hours", {}))
    assert reply["result"]["isError"] is True


# --- configuration, resolved on call ---------------------------------------------------------

def test_the_spec_is_read_from_the_operators_own_object_file():
    """One authored copy: the file the tool reads is the object the operator runs."""
    loaded = cleaning_timesheet.load_spec(ROOT / "deploy/operator/cleaningtimesheet-home.yml")
    assert loaded.name == "home" and loaded.timezone == "Europe/Zurich"
    assert sorted(loaded.work_days) == [0, 1]
    assert cleaning_timesheet.DEFAULT_OBJECT == ROOT / "deploy/operator/cleaningtimesheet-home.yml"


def test_a_file_that_is_not_a_cleaning_timesheet_is_refused(tmp_path):
    other = tmp_path / "x.yml"
    other.write_text("kind: SenderPurge\nspec: {}\n")
    with pytest.raises(ValueError, match="not a CleaningTimesheet"):
        cleaning_timesheet.load_spec(other)


KEY = json.dumps({"client_email": "a@b", "private_key": "k"})


def test_missing_config_is_unavailable_naming_whatever_is_missing(tmp_path):
    with pytest.raises(Unavailable, match="GOOGLE_SHEETS_SA_JSON and CLEANING_SPREADSHEET_ID"):
        cleaning_timesheet.from_env({})
    with pytest.raises(Unavailable, match="GOOGLE_SHEETS_SA_JSON not set") as caught:
        cleaning_timesheet.from_env({"CLEANING_SPREADSHEET_ID": "x"})
    assert "CLEANING_SPREADSHEET_ID" not in str(caught.value)

    # A key that will not parse is named, and never echoed: this text goes to the agent.
    with pytest.raises(Unavailable, match="neither JSON nor base64") as caught:
        cleaning_timesheet.from_env({"GOOGLE_SHEETS_SA_JSON": "not-json-secret",
                                     "CLEANING_SPREADSHEET_ID": "x"})
    assert "not-json-secret" not in str(caught.value)

    env = {"GOOGLE_SHEETS_SA_JSON": KEY, "CLEANING_SPREADSHEET_ID": "x"}
    with pytest.raises(Unavailable, match="/nonexistent/object.yml"):
        cleaning_timesheet.from_env({**env, "CLEANING_TIMESHEET_OBJECT": "/nonexistent/object.yml"})
    broken = tmp_path / "broken.yml"
    broken.write_text("kind: [unclosed\n")
    with pytest.raises(Unavailable, match="not configured"):
        cleaning_timesheet.from_env({**env, "CLEANING_TIMESHEET_OBJECT": str(broken)})

    assert isinstance(cleaning_timesheet.from_env(env), Timesheet)        # the default object


def test_config_is_resolved_on_call_not_at_import_and_a_failure_is_not_remembered(monkeypatch):
    """The module is already imported and registered — with nothing configured. The error
    arrives when a tool is called, and the next call tries again."""
    monkeypatch.setattr(cleaning_timesheet, "_resolved", None)
    monkeypatch.delenv("GOOGLE_SHEETS_SA_JSON", raising=False)
    monkeypatch.delenv("CLEANING_SPREADSHEET_ID", raising=False)
    get = registry.DEFAULT.get("get_cleaning_timesheet").fn
    with pytest.raises(Unavailable, match="GOOGLE_SHEETS_SA_JSON"):
        get({})
    with pytest.raises(Unavailable):
        registry.DEFAULT.get("record_cleaning_hours").fn({"date": "2026-12-22", "hours": 3})

    monkeypatch.setenv("GOOGLE_SHEETS_SA_JSON", KEY)
    monkeypatch.setenv("CLEANING_SPREADSHEET_ID", "x")
    monkeypatch.delenv("CLEANING_TIMESHEET_OBJECT", raising=False)
    first = cleaning_timesheet.tools()
    assert isinstance(first, Timesheet) and cleaning_timesheet.tools() is first   # then kept


# --- the guarantees -------------------------------------------------------------------------

def _names(path):
    tree = ast.parse(path.read_text())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
            imported |= {alias.name for alias in node.names}
    used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {
        n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    return imported, used


def test_the_writer_can_only_write_the_hours_cell_and_its_note():
    """Structural: the only write methods this module reaches are `write_cell` and
    `write_cells`. It never appends (a row is never added), never creates a tab, and never
    touches the reconciler's store."""
    imported, used = _names(ROOT / "src/reconciler/agent_tools/cleaning_timesheet.py")
    assert "write_cell" in used and "write_cells" in used
    for forbidden in ("append_row", "create_tab", "create_tabs", "Formula", "carry_out", "record_agent", "MysqlWriter", "MysqlMilestones",
                      "notify", "send"):
        assert forbidden not in used, f"{forbidden} is reachable from the timesheet tool"
    assert not any("mcp_server" in name or "mysql" in name for name in imported)


def test_the_tools_module_imports_its_rule_never_a_controller_the_reader_or_the_server():
    imported, _ = _names(ROOT / "src/reconciler/agent_tools/cleaning_timesheet.py")
    assert "reconciler.timesheet" in imported or "timesheet" in imported
    for name in imported:
        assert "controllers" not in name, f"imports a controller: {name}"
        assert "mcp_server" not in name, f"imports the reader: {name}"
        assert name not in ("reconciler.agent_tools.server", "server", "reconciler.app", "app")


def test_the_reader_does_not_import_the_writer():
    """The read server stays read-only by construction: nothing of the timesheet or of the
    sheets adapter is reachable from it."""
    imported, used = _names(ROOT / "src/reconciler/mcp_server.py")
    assert not any("timesheet" in name or "sheets" in name or "agent_tools" in name
                   for name in imported)
    assert "write_cell" not in used and "append_row" not in used


def test_the_console_script_is_declared():
    import tomllib

    scripts = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["scripts"]
    assert scripts["reconciler-agent-tools"] == "reconciler.agent_tools.server:main"
    assert "reconciler-timesheet-mcp" not in scripts          # the standalone server is gone
    assert not (ROOT / "src/reconciler/timesheet_mcp.py").exists()
    assert scripts["reconciler-mcp"] == "reconciler.mcp_server:main"
