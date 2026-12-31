"""The agent-tools server over HTTP: the token guard, the transport, and the manifests.

A real listener on loopback (port 0), driven with `http.client` — no network beyond that. The
guard is tested for the thing that matters about it: an unauthorised request calls NOTHING,
which is asserted on the sheet (no read, no write), not just on the status code.

Most of it runs the REAL registry — the tools `entrypoint` registers — with the timesheet tools
resolved to a fake sheet. What must hold for any service (one tool's missing config leaves the
others working) is tested on a registry built here, with no service in it.
"""

import contextlib
import http.client
import io
import json
import logging
import pathlib
import shutil
import subprocess
import sys
import threading

import pytest
import yaml

from reconciler.agent_tools import cleaning_timesheet, entrypoint, registry, server as agent_server
from reconciler.agent_tools.cleaning_timesheet import Timesheet
from reconciler.agent_tools.registry import Refusal, Registry, Unavailable
from reconciler.agent_tools.server import handle, http_server
from timesheet_fakes import FakeSheet, spec, year_tab, zurich

# Every tool the service lists, in `entrypoint` order: one service after another.
ALL_TOOLS = ["get_cleaning_timesheet", "record_cleaning_hours", "record_cleaning_payment",
             "get_open_invoices", "add_invoice_line", "withdraw_invoice_line",
             "approve_invoice_figures", "approve_invoice_pdf"]

ROOT = pathlib.Path(__file__).resolve().parents[1]
TOKEN = "t0ken-" + "x" * 34                       # 40 characters
DEC = {"2026-12-14": 3, "2026-12-15": 0, "2026-12-21": "", "2026-12-22": ""}
NOW = zurich(2026, 12, 27, 19)


TOOLS = registry.DEFAULT                          # what `entrypoint` registered
assert entrypoint


@contextlib.contextmanager
def listening(tools, token=TOKEN):
    server = http_server(("127.0.0.1", 0), tools, token)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01},
                              daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def service(monkeypatch):
    sheet = FakeSheet({"2026": year_tab(DEC)})
    timesheet_tools = Timesheet(spec(), sheet, clock=lambda: NOW)
    monkeypatch.setattr(cleaning_timesheet, "_resolved", timesheet_tools)
    with listening(TOOLS) as port:
        yield port, sheet, timesheet_tools


def request(port, method, path, body=None, token=TOKEN, headers=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    sent = dict(headers or {})
    if token is not None:
        sent.setdefault("Authorization", f"Bearer {token}")
    raw = None
    if body is not None:
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        sent["Content-Type"] = "application/json"
    try:
        connection.request(method, path, body=raw, headers=sent)
        response = connection.getresponse()
        text = response.read().decode()
        return response.status, dict(response.getheaders()), text
    finally:
        connection.close()


def rpc(method, params=None, msg_id=1):
    msg = {"jsonrpc": "2.0", "method": method}
    if msg_id is not None:
        msg["id"] = msg_id
    if params is not None:
        msg["params"] = params
    return msg


def call(name, arguments, msg_id=1):
    return rpc("tools/call", {"name": name, "arguments": arguments}, msg_id)


def drive_stdio(tools, *messages):
    pipe = io.StringIO("".join(json.dumps(m) + "\n" for m in messages))
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        agent_server.serve(tools, stdin=pipe)
    return [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]


RECORD = call("record_cleaning_hours", {"date": "2026-12-22", "hours": 3.5})


# --- the guard ------------------------------------------------------------------------------

@pytest.mark.parametrize("headers", [
    {},                                                   # no header at all
    {"Authorization": "Bearer " + "y" * 40},              # wrong token, right length
    {"Authorization": "Bearer short"},                    # short token
    {"Authorization": "Bearer " + TOKEN[:-1]},            # one character missing
    {"Authorization": "Bearer " + TOKEN + "x"},           # one character extra
    {"Authorization": "Bearer "},                         # empty token
    {"Authorization": TOKEN},                             # no scheme
    {"Authorization": "Basic " + TOKEN},                  # wrong scheme
    {"X-Api-Key": TOKEN},                                 # wrong header
])
def test_anything_but_the_right_bearer_token_is_401_and_calls_nothing(service, headers):
    port, sheet, _ = service
    status, answered, text = request(port, "POST", "/mcp", RECORD, token=None, headers=headers)
    assert status == 401
    assert answered.get("WWW-Authenticate") == "Bearer"
    assert json.loads(text) == {"error": "unauthorized"}
    # Nothing was read and nothing was written: the request never reached a tool.
    assert sheet.reads == [] and sheet.written == [] and sheet.appended == []


def test_the_guard_runs_before_the_body_is_read(service):
    """A body that is not even JSON still gets 401, not a parse error: the server gives an
    unauthenticated caller nothing to probe."""
    port, sheet, _ = service
    status, _, _ = request(port, "POST", "/mcp", b"{not json", token=None)
    assert status == 401 and sheet.reads == []
    status, _, _ = request(port, "POST", "/mcp", b"{not json")
    assert status == 400


def test_an_unauthorised_get_is_401_too(service):
    port, _, _ = service
    assert request(port, "GET", "/mcp", token=None)[0] == 401
    assert request(port, "DELETE", "/mcp", token=None)[0] == 401


def test_the_bearer_scheme_is_case_insensitive_and_the_token_is_not():
    assert agent_server.authorized("bearer " + TOKEN, TOKEN)
    assert agent_server.authorized("Bearer " + TOKEN, TOKEN)
    assert not agent_server.authorized("Bearer " + TOKEN.upper(), TOKEN)
    assert not agent_server.authorized(None, TOKEN)
    assert not agent_server.authorized("Bearer " + "é" * 40, TOKEN)      # never raises


def test_the_comparison_is_constant_time():
    """Structural: the token is compared with `hmac.compare_digest`, never `==`."""
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(agent_server.authorized))
    calls = {n.func.attr for n in ast.walk(tree)
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    assert "compare_digest" in calls
    compared = [n for n in ast.walk(tree) if isinstance(n, ast.Compare)
                and any(isinstance(side, ast.Name) and side.id in ("token", "presented")
                        for side in [n.left, *n.comparators])]
    assert compared == []


# --- startup --------------------------------------------------------------------------------

@pytest.mark.parametrize("token", [None, "", "short", "x" * 31])
def test_a_missing_or_short_configured_token_cannot_build_a_server(token):
    with pytest.raises(ValueError, match="AGENT_TOOLS_TOKEN"):
        http_server(("127.0.0.1", 0), TOOLS, token)


def test_thirty_two_characters_is_enough():
    http_server(("127.0.0.1", 0), TOOLS, "x" * 32).server_close()


@pytest.mark.parametrize("token", [None, "too-short-secret"])
def test_main_refuses_to_start_http_without_a_usable_token(monkeypatch, capsys, token):
    if token is None:
        monkeypatch.delenv("AGENT_TOOLS_TOKEN", raising=False)
    else:
        monkeypatch.setenv("AGENT_TOOLS_TOKEN", token)

    def never(*args, **kwargs):
        raise AssertionError("the listener must not be created")

    monkeypatch.setattr(agent_server.http.server, "ThreadingHTTPServer", never)
    assert agent_server.main(["--http", "127.0.0.1:0"]) == 2
    err = capsys.readouterr().err
    assert "AGENT_TOOLS_TOKEN" in err and "refusing to serve" in err
    assert "too-short-secret" not in err


def test_the_token_is_the_only_thing_that_stops_the_process_starting(monkeypatch):
    """No Google key, no spreadsheet id, no object file: the server still starts, with every
    tool listed. One service's missing config must not take the others down."""
    for name in ("GOOGLE_SHEETS_SA_JSON", "CLEANING_SPREADSHEET_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLEANING_TIMESHEET_OBJECT", "/nonexistent/object.yml")
    monkeypatch.setenv("AGENT_TOOLS_TOKEN", TOKEN)
    started = []

    class Listener:
        def __init__(self, address, handler):
            started.append(address)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def serve_forever(self):
            started.append("serving")

    monkeypatch.setattr(agent_server.http.server, "ThreadingHTTPServer", Listener)
    assert agent_server.main(["--http", "127.0.0.1:0"]) == 0
    assert started == [("127.0.0.1", 0), "serving"]


def test_the_http_address_must_be_host_and_port():
    with pytest.raises(SystemExit):
        agent_server.main(["--http", "8080"])


# --- the transport --------------------------------------------------------------------------

def test_initialize_list_and_both_tools_give_over_http_what_stdio_gives(service):
    port, sheet, _ = service
    messages = [rpc("initialize", {"protocolVersion": "2025-06-18"}, 1),
                rpc("tools/list", None, 2),
                call("get_cleaning_timesheet", {}, 3),
                call("record_cleaning_hours", {"date": "2026-12-22", "hours": 3.5}, 4)]
    over_http = []
    for message in messages:
        status, headers, text = request(port, "POST", "/mcp", message)
        assert status == 200 and headers["Content-Type"] == "application/json"
        # Stateless: no session is minted, so there is none to lose on a pod restart.
        assert "Mcp-Session-Id" not in headers
        over_http.append(json.loads(text))
    assert sheet.written == [("2026", 4, 2, 3.5)]

    twin_sheet = FakeSheet({"2026": year_tab(DEC)})
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(cleaning_timesheet, "_resolved",
                      Timesheet(spec(), twin_sheet, clock=lambda: NOW))
        over_stdio = drive_stdio(TOOLS, *messages)
    assert over_http == over_stdio
    assert twin_sheet.written == sheet.written

    assert over_http[0]["result"]["serverInfo"]["name"] == "reconciler-agent-tools"
    assert [t["name"] for t in over_http[1]["result"]["tools"]] == ALL_TOOLS
    assert json.loads(over_http[3]["result"]["content"][0]["text"]) == {
        "recorded": {"date": "2026-12-22", "hours": 3.5}}


def test_a_refusal_over_http_is_a_200_carrying_an_error_the_agent_can_relay(service):
    port, sheet, _ = service
    status, _, text = request(port, "POST", "/mcp",
                              call("record_cleaning_hours", {"date": "2026-12-15", "hours": 2}))
    result = json.loads(text)["result"]
    assert status == 200 and result["isError"] is True
    assert "already has a value (0)" in result["content"][0]["text"] and sheet.written == []


def test_a_notification_is_202_with_no_body(service):
    port, _, _ = service
    status, headers, text = request(port, "POST", "/mcp",
                                    rpc("notifications/initialized", None, msg_id=None))
    assert (status, text, headers["Content-Length"]) == (202, "", "0")


def test_a_tool_call_sent_as_a_notification_writes_nothing(service):
    """No id means no answer — so it must also mean no write, or a cell could be filled with
    nobody told what went into it."""
    port, sheet, _ = service
    message = {k: v for k, v in RECORD.items() if k != "id"}
    assert request(port, "POST", "/mcp", message)[0] == 202
    assert sheet.written == [] and sheet.reads == []


def test_get_mcp_is_405(service):
    port, _, _ = service
    status, headers, _ = request(port, "GET", "/mcp")
    assert status == 405 and headers["Allow"] == "POST"
    assert request(port, "DELETE", "/mcp")[0] == 405


@pytest.mark.parametrize("body, status", [(b"{not json", 400), (b"[]", 400), (b'"x"', 400),
                                          (b"x" * (64 * 1024 + 1), 413)])
def test_a_malformed_or_oversized_body_is_refused(service, body, status):
    port, sheet, _ = service
    assert request(port, "POST", "/mcp", body)[0] == status
    assert sheet.reads == []


def test_other_paths_do_not_exist(service):
    port, sheet, _ = service
    assert request(port, "GET", "/")[0] == 404
    assert request(port, "GET", "/mcp/anything")[0] == 404
    assert request(port, "POST", "/healthz", RECORD)[0] == 404
    assert request(port, "POST", "/", RECORD)[0] == 404
    assert sheet.written == []


def test_healthz_needs_no_token_and_leaks_nothing(service):
    port, sheet, _ = service
    status, headers, text = request(port, "GET", "/healthz", token=None)
    assert status == 200 and json.loads(text) == {"status": "ok"}
    # Nothing about any tool, the sheet, the token or the interpreter; and no read of Google
    # behind it.
    assert set(headers) == {"Server", "Date", "Content-Type", "Content-Length"}
    assert headers["Server"] == "reconciler-agent-tools"              # no interpreter version
    everything = (text + headers["Server"] + headers["Content-Type"]).lower()
    for leak in (TOKEN.lower(), "home", "2026", "ore", "python", "spreadsheet", "cleaning",
                 "timesheet"):
        assert leak not in everything
    assert sheet.reads == []


def test_neither_the_token_nor_the_authorization_header_is_ever_logged(service, caplog):
    port, _, _ = service
    wrong = "wrong-" + "z" * 34
    with caplog.at_level(logging.DEBUG):
        request(port, "POST", "/mcp?token=" + TOKEN, RECORD)
        request(port, "POST", "/mcp", RECORD, token=wrong)
        request(port, "GET", "/healthz", token=None)
        request(port, "GET", "/mcp", headers={"X-Forwarded-For": "203.0.113.9"})
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "POST /mcp 200" in logged and "POST /mcp 401" in logged
    assert TOKEN not in logged and wrong not in logged
    assert "Bearer" not in logged and "Authorization" not in logged
    # What IS logged: where the call came from, as seen directly and as forwarded.
    assert "from 127.0.0.1" in logged and "forwarded-for 203.0.113.9" in logged


def test_stdio_and_http_share_one_dispatch_function():
    import ast
    import inspect

    for function in (agent_server.serve, agent_server.http_server):
        names = {n.id for n in ast.walk(ast.parse(inspect.getsource(function)))
                 if isinstance(n, ast.Name)}
        assert "handle" in names, f"{function.__name__} does not go through handle()"


# --- any service: one tool's trouble is its own ----------------------------------------------

def toy_registry():
    """Two services' worth of tools with no service in them: one whose config is absent, one
    that works, one that refuses and one that blows up."""
    tools, calls = Registry(), []
    schema = {"type": "object", "properties": {}, "additionalProperties": False}

    @tools.register_tool("read_absent_ledger", "A tool whose secret is not there.", schema)
    def absent(arguments):
        raise Unavailable("LEDGER_KEY not set")

    @tools.register_tool("echo_working_thing", "A tool that works.", schema)
    def echo(arguments):
        calls.append(arguments)
        return {"echo": arguments}

    @tools.register_tool("refuse_working_thing", "A tool that says no.", schema)
    def refuse(arguments):
        raise Refusal("not on a Sunday")

    @tools.register_tool("break_working_thing", "A tool that raises.", schema)
    def broken(arguments):
        raise RuntimeError("backend HTTP 503")

    return tools, calls


def test_a_tool_with_missing_config_lists_and_errors_on_call_while_another_still_works():
    tools, calls = toy_registry()
    with listening(tools) as port:
        def post(message):
            status, _, text = request(port, "POST", "/mcp", message)
            assert status == 200
            return json.loads(text)["result"]

        listed = [t["name"] for t in post(rpc("tools/list"))["tools"]]
        assert listed == ["read_absent_ledger", "echo_working_thing", "refuse_working_thing",
                          "break_working_thing"]

        absent = post(call("read_absent_ledger", {}))
        assert absent["isError"] is True
        assert absent["content"][0]["text"] == "unavailable, nothing was done: LEDGER_KEY not set"

        assert post(call("break_working_thing", {}))["content"][0]["text"] == \
            "failed: backend HTTP 503"
        assert post(call("refuse_working_thing", {}))["content"][0]["text"] == \
            "refused: not on a Sunday"

        # After all three, the working tool works — and so does the listing.
        working = post(call("echo_working_thing", {"a": 1}))
        assert "isError" not in working
        assert json.loads(working["content"][0]["text"]) == {"echo": {"a": 1}}
        assert calls == [{"a": 1}]
        assert len(post(rpc("tools/list"))["tools"]) == 4


def test_the_real_timesheet_tools_list_and_answer_unavailable_without_their_secrets(monkeypatch):
    """The same rule on the real registry: no Google key in the pod is an error FROM the
    timesheet tools, naming the variable — over a server that is up."""
    monkeypatch.setattr(cleaning_timesheet, "_resolved", None)
    monkeypatch.delenv("GOOGLE_SHEETS_SA_JSON", raising=False)
    monkeypatch.setenv("CLEANING_SPREADSHEET_ID", "x")
    with listening(TOOLS) as port:
        _, _, text = request(port, "POST", "/mcp", rpc("tools/list"))
        assert [t["name"] for t in json.loads(text)["result"]["tools"]] == ALL_TOOLS
        for message in (call("get_cleaning_timesheet", {}), RECORD):
            status, _, text = request(port, "POST", "/mcp", message)
            result = json.loads(text)["result"]
            assert status == 200 and result["isError"] is True
            said = result["content"][0]["text"]
            assert said.startswith("unavailable") and "GOOGLE_SHEETS_SA_JSON not set" in said


def test_an_unknown_tool_and_non_object_arguments_are_errors_not_calls():
    tools, calls = toy_registry()
    unknown = handle(tools, call("delete_everything", {}))["result"]
    assert unknown["isError"] is True and "no such tool" in unknown["content"][0]["text"]
    bad = handle(tools, call("echo_working_thing", ["a"]))["result"]
    assert bad["isError"] is True and calls == []
    assert handle(tools, call(["echo_working_thing"], {}))["result"]["isError"] is True


# --- what imports what ----------------------------------------------------------------------

def _imports(path):
    import ast

    found = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            found.add(node.module or "")
            found |= {f"{node.module}.{alias.name}" for alias in node.names}
    return found


def test_the_server_module_imports_no_service():
    """Structural, anywhere in the file: of the reconciler, the server reaches the registry
    and nothing else. The services arrive through `entrypoint`, loaded by name in `main`."""
    package = ROOT / "src/reconciler/agent_tools"
    ours = {name for name in _imports(package / "server.py") if name.startswith("reconciler")}
    assert ours == {"reconciler.agent_tools", "reconciler.agent_tools.registry"} | {
        f"reconciler.agent_tools.registry.{n}" for n in ("Refusal", "Registry", "Unavailable")}
    assert agent_server.ENTRYPOINT == "reconciler.agent_tools.entrypoint"
    assert not any(name.startswith("reconciler") for name in _imports(package / "registry.py"))
    source = (package / "server.py").read_text()
    code = "\n".join(line.split("#")[0] for line in source.split('"""', 2)[2].splitlines())
    for word in ("timesheet", "cleaning", "sheets", "GOOGLE", "SPREADSHEET"):
        assert word not in code, f"the server names a service: {word}"


def test_importing_the_server_loads_no_service_and_registers_nothing():
    """The same claim at runtime, in a fresh interpreter: after `import server` no tools
    module, rule or adapter is loaded and the registry is empty; after `entrypoint` it holds
    exactly what `entrypoint` lists."""
    script = (
        "import sys\n"
        "import reconciler.agent_tools.server\n"
        "from reconciler.agent_tools import registry\n"
        "loaded = sorted(m for m in sys.modules if m.startswith('reconciler'))\n"
        "assert loaded == ['reconciler', 'reconciler.agent_tools',"
        " 'reconciler.agent_tools.registry', 'reconciler.agent_tools.server'], loaded\n"
        "assert registry.DEFAULT.names() == []\n"
        "import reconciler.agent_tools.entrypoint\n"
        "print(','.join(registry.DEFAULT.names()))\n"
        "assert 'google' not in sys.modules and 'kopf' not in sys.modules\n"
        "assert not any('controllers' in m or 'mcp_server' in m for m in sys.modules)\n")
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True,
                          env={"PYTHONPATH": str(ROOT / "src"), "PATH": ""})
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == ",".join(ALL_TOOLS)


def test_the_entrypoint_is_one_explicit_import_per_service():
    package = ROOT / "src/reconciler/agent_tools"
    services = sorted(p.stem for p in package.glob("*.py")
                      if p.stem not in ("__init__", "registry", "server", "entrypoint"))
    assert services == ["cleaning_timesheet", "invoice"]
    imported = _imports(package / "entrypoint.py")
    for service in services:
        assert f"reconciler.agent_tools.{service}" in imported, f"{service} is not registered"
    assert "importlib" not in imported and "pkgutil" not in imported       # not discovered


# --- the manifests --------------------------------------------------------------------------

DOCS = {doc["kind"]: doc for doc in
        yaml.safe_load_all((ROOT / "deploy/operator/agent-tools.yml").read_text())}
KUSTOMIZATION = yaml.safe_load((ROOT / "deploy/kustomization.yml").read_text())
POD = DOCS["Deployment"]["spec"]["template"]["spec"]
CONTAINER = POD["containers"][0]
ENV = {e["name"]: e for e in CONTAINER["env"]}


def test_the_service_is_its_own_deployment_in_the_same_app():
    assert set(DOCS) == {"Deployment", "Service", "Ingress"}
    assert all(doc["metadata"]["namespace"] == "aware-reconciler" for doc in DOCS.values())
    assert "operator/agent-tools.yml" in KUSTOMIZATION["resources"]
    assert not (ROOT / "deploy/operator/timesheet-mcp.yml").exists()
    assert {doc["metadata"]["name"] for doc in DOCS.values()} == {"aware-agent-tools"}
    assert DOCS["Deployment"]["spec"]["replicas"] == 1
    assert CONTAINER["image"] == "ghcr.io/rodis/aware-reconciler"
    assert POD["securityContext"] == {"runAsNonRoot": True, "runAsUser": 1000}


def test_the_command_runs_a_module_the_image_actually_has():
    """The image copies `src/` onto PYTHONPATH and never installs the project, so there is no
    console script in it: the command must be `python -m`, and must parse."""
    assert CONTAINER["command"] == ["python", "-m", "reconciler.agent_tools.server",
                                    "--http", "0.0.0.0:8080"]
    dockerfile = (ROOT / "workers/reconciler/Dockerfile").read_text()
    assert "COPY src/reconciler/ ./src/reconciler/" in dockerfile
    assert "pip install --no-cache-dir -r requirements.txt" in dockerfile
    assert agent_server._address(CONTAINER["command"][-1]) == ("0.0.0.0", 8080)
    assert (ROOT / "src/reconciler/agent_tools/server.py").exists()
    assert 'if __name__ == "__main__":' in (ROOT / "src/reconciler/agent_tools/server.py").read_text()
    assert CONTAINER["ports"] == [{"name": "http", "containerPort": 8080}]


def test_secrets_by_key_one_line_each_and_no_env_from():
    """`reconciler-credentials` also holds the MySQL DSN and the relay token. This is the one
    pod the internet can reach, so it gets the keys its tools use and nothing else."""
    assert "envFrom" not in CONTAINER
    secrets = {name: e["valueFrom"]["secretKeyRef"] for name, e in ENV.items()
               if "valueFrom" in e}
    assert {name: (ref["name"], ref["key"]) for name, ref in secrets.items()} == {
        name: ("reconciler-credentials", name)
        for name in ("GOOGLE_SHEETS_SA_JSON", "CLEANING_SPREADSHEET_ID", "AGENT_TOOLS_TOKEN",
                     "AGENT_TOOLS_MYSQL_DATABASE_URL")}
    # The names the manifest sets are the names the code reads.
    from reconciler.adapters import sheets
    from reconciler.agent_tools import invoice
    assert {sheets.ENV_KEY, sheets.ENV_SPREADSHEET, agent_server.ENV_TOKEN,
            invoice.ENV_DSN} == set(secrets)
    # The operator's own DSN can rewrite every milestone: it is in the same Secret and must
    # never be handed to this pod.
    assert "MYSQL_DATABASE_URL" not in ENV
    # And no secret is ever written into the manifest itself.
    assert all("value" not in ENV[name] for name in secrets)


def test_only_the_token_can_stop_the_pod_starting():
    """A `secretKeyRef` to a key the Secret lacks is CreateContainerConfigError: the container
    never runs. So every TOOL secret is optional — its absence is that tool answering
    "unavailable" — and the service's own token is not, because without it the server would
    refuse to start anyway and a pod that says so plainly is better."""
    secrets = {name: e["valueFrom"]["secretKeyRef"] for name, e in ENV.items()
               if "valueFrom" in e}
    assert "optional" not in secrets.pop(agent_server.ENV_TOKEN)
    assert secrets and all(ref.get("optional") is True for ref in secrets.values())


def test_the_pod_has_no_service_account_token():
    assert POD["automountServiceAccountToken"] is False
    assert "serviceAccountName" not in POD


def test_the_probes_are_on_healthz():
    for probe in ("livenessProbe", "readinessProbe"):
        assert CONTAINER[probe]["httpGet"] == {"path": agent_server.HEALTH_PATH, "port": "http"}


def test_the_object_is_mounted_at_the_path_the_env_names():
    generator = next(g for g in KUSTOMIZATION["configMapGenerator"]
                     if g["name"] == "cleaningtimesheet-home")
    assert generator["namespace"] == "aware-reconciler"
    (entry,) = generator["files"]
    key, source = entry.split("=")
    # The SAME file the operator applies as an object: one authored copy.
    assert source == "operator/cleaningtimesheet-home.yml"
    assert source in KUSTOMIZATION["resources"]

    (volume,) = [v for v in POD["volumes"] if v["name"] == "cleaning-timesheet-object"]
    assert volume["configMap"]["name"] == generator["name"]
    (mount,) = [m for m in CONTAINER["volumeMounts"] if m["name"] == volume["name"]]
    assert mount["name"] == volume["name"] and mount["readOnly"] is True
    assert ENV[cleaning_timesheet.ENV_OBJECT]["value"] == f"{mount['mountPath']}/{key}"
    # And what is mounted is something the server can load.
    assert cleaning_timesheet.load_spec(ROOT / "deploy" / source).name == "home"


def test_only_mcp_is_routed_outside_over_tls():
    ingress = DOCS["Ingress"]
    assert ingress["spec"]["ingressClassName"] == "nginx"
    assert ingress["metadata"]["annotations"] == {
        "cert-manager.io/cluster-issuer": "letsencrypt-prod"}
    (rule,) = ingress["spec"]["rules"]
    assert rule["host"] == "agent-tools.prod.rods.me"
    assert ingress["spec"]["tls"][0]["hosts"] == [rule["host"]]
    (path,) = rule["http"]["paths"]
    assert (path["path"], path["pathType"]) == (agent_server.MCP_PATH, "Exact")
    assert path["backend"]["service"] == {"name": "aware-agent-tools", "port": {"name": "http"}}

    service = DOCS["Service"]
    assert service["spec"]["selector"] == DOCS["Deployment"]["spec"]["selector"]["matchLabels"]
    assert service["spec"]["ports"] == [{"name": "http", "port": 80, "targetPort": "http"}]


def test_the_rendered_kustomization_mounts_the_object_at_the_path_the_env_names():
    """The same claim against what Argo CD would apply, where the generated name carries a
    hash and the reference must have been rewritten to it. Skipped where no kustomize exists."""
    if shutil.which("kustomize"):
        command = ["kustomize", "build", str(ROOT / "deploy")]
    elif shutil.which("kubectl"):
        command = ["kubectl", "kustomize", str(ROOT / "deploy")]
    else:
        pytest.skip("needs kustomize or kubectl")
    rendered = list(yaml.safe_load_all(
        subprocess.run(command, check=True, capture_output=True, text=True).stdout))

    deployment = next(d for d in rendered if d["kind"] == "Deployment"
                      and d["metadata"]["name"] == "aware-agent-tools")
    pod = deployment["spec"]["template"]["spec"]
    container = pod["containers"][0]
    mounted = pod["volumes"][0]["configMap"]["name"]
    assert mounted.startswith("cleaningtimesheet-home-")               # hashed, and rewritten

    config = next(d for d in rendered if d["kind"] == "ConfigMap"
                  and d["metadata"]["name"] == mounted)
    env = {e["name"]: e.get("value") for e in container["env"]}
    path = pathlib.PurePosixPath(env["CLEANING_TIMESHEET_OBJECT"])
    assert str(path.parent) == container["volumeMounts"][0]["mountPath"]
    assert path.name in config["data"]

    # The mounted file IS the applied object.
    applied = next(d for d in rendered if d["kind"] == "CleaningTimesheet")
    assert yaml.safe_load(config["data"][path.name])["spec"] == applied["spec"]
    # Optional survives rendering on the tool secrets, and is not on the token.
    optional = {e["name"]: e["valueFrom"]["secretKeyRef"].get("optional", False)
                for e in container["env"] if "valueFrom" in e}
    assert optional == {"AGENT_TOOLS_TOKEN": False, "GOOGLE_SHEETS_SA_JSON": True,
                        "CLEANING_SPREADSHEET_ID": True,
                        "AGENT_TOOLS_MYSQL_DATABASE_URL": True}
    # The invoice tools' CA: the operator's own ConfigMap, hashed and rewritten here too, at
    # the path the env names.
    ca = next(v for v in pod["volumes"] if v["name"] == "mysql-ca")["configMap"]["name"]
    assert ca.startswith("reconciler-mysql-ca-")
    ca_mount = next(m for m in container["volumeMounts"] if m["name"] == "mysql-ca")
    ca_path = pathlib.PurePosixPath(env["MYSQL_SSL_CA"])
    assert str(ca_path.parent) == ca_mount["mountPath"] and ca_mount["readOnly"] is True
    assert ca_path.name in next(d for d in rendered if d["kind"] == "ConfigMap"
                                and d["metadata"]["name"] == ca)["data"]
    # The image tag transformer reached this Deployment too.
    assert container["image"].startswith("ghcr.io/rodis/aware-reconciler:")


def test_the_invoice_tools_get_the_mysql_ca_the_operator_uses():
    """`connection_args` refuses to connect without a CA, so a pod with the DSN and no mounted
    CA would answer "unavailable" on every invoice call. Same ConfigMap, same path, as the
    operator's Deployment."""
    operator = next(d for d in yaml.safe_load_all(
        (ROOT / "deploy/operator/deployment.yml").read_text()) if d and d["kind"] == "Deployment")
    theirs = operator["spec"]["template"]["spec"]
    their_env = {e["name"]: e.get("value") for e in theirs["containers"][0]["env"]}

    (volume,) = [v for v in POD["volumes"] if v["name"] == "mysql-ca"]
    assert volume in theirs["volumes"]
    (mount,) = [m for m in CONTAINER["volumeMounts"] if m["name"] == "mysql-ca"]
    assert mount in theirs["containers"][0]["volumeMounts"]
    assert ENV["MYSQL_SSL_CA"]["value"] == their_env["MYSQL_SSL_CA"]
    assert ENV["MYSQL_SSL_CA"]["value"].startswith(mount["mountPath"] + "/")
