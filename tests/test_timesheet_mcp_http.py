"""The timesheet MCP server over HTTP: the token guard, the transport, and the manifests.

A real listener on loopback (port 0), driven with `http.client` — no network beyond that. The
guard is tested for the thing that matters about it: an unauthorised request calls NOTHING,
which is asserted on the sheet (no read, no write), not just on the status code.
"""

import http.client
import json
import logging
import pathlib
import shutil
import subprocess
import threading

import pytest
import yaml

from reconciler import timesheet_mcp
from reconciler.timesheet_mcp import Timesheet, handle, http_server
from timesheet_fakes import FakeSheet, spec, year_tab, zurich

ROOT = pathlib.Path(__file__).resolve().parents[1]
TOKEN = "t0ken-" + "x" * 34                       # 40 characters
DEC = {"2026-12-14": 3, "2026-12-15": 0, "2026-12-21": "", "2026-12-22": ""}
NOW = zurich(2026, 12, 27, 19)


@pytest.fixture
def service():
    sheet = FakeSheet({"2026": year_tab(DEC)})
    tools = Timesheet(spec(), sheet, clock=lambda: NOW)
    server = http_server(("127.0.0.1", 0), tools, TOKEN)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01},
                              daemon=True)
    thread.start()
    try:
        yield server.server_address[1], sheet, tools
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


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
    assert timesheet_mcp.authorized("bearer " + TOKEN, TOKEN)
    assert timesheet_mcp.authorized("Bearer " + TOKEN, TOKEN)
    assert not timesheet_mcp.authorized("Bearer " + TOKEN.upper(), TOKEN)
    assert not timesheet_mcp.authorized(None, TOKEN)
    assert not timesheet_mcp.authorized("Bearer " + "é" * 40, TOKEN)      # never raises


def test_the_comparison_is_constant_time():
    """Structural: the token is compared with `hmac.compare_digest`, never `==`."""
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(timesheet_mcp.authorized))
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
    tools = Timesheet(spec(), FakeSheet({}), clock=lambda: NOW)
    with pytest.raises(ValueError, match="TIMESHEET_MCP_TOKEN"):
        http_server(("127.0.0.1", 0), tools, token)


def test_thirty_two_characters_is_enough():
    tools = Timesheet(spec(), FakeSheet({}), clock=lambda: NOW)
    http_server(("127.0.0.1", 0), tools, "x" * 32).server_close()


@pytest.mark.parametrize("token", [None, "too-short-secret"])
def test_main_refuses_to_start_http_without_a_usable_token(monkeypatch, capsys, token):
    monkeypatch.setenv("GOOGLE_SHEETS_SA_JSON",
                       json.dumps({"client_email": "a@b", "private_key": "k"}))
    monkeypatch.setenv("CLEANING_SPREADSHEET_ID", "x")
    monkeypatch.delenv("CLEANING_TIMESHEET_OBJECT", raising=False)
    if token is None:
        monkeypatch.delenv("TIMESHEET_MCP_TOKEN", raising=False)
    else:
        monkeypatch.setenv("TIMESHEET_MCP_TOKEN", token)

    def never(*args, **kwargs):
        raise AssertionError("the listener must not be created")

    monkeypatch.setattr(timesheet_mcp.http.server, "ThreadingHTTPServer", never)
    assert timesheet_mcp.main(["--http", "127.0.0.1:0"]) == 2
    err = capsys.readouterr().err
    assert "TIMESHEET_MCP_TOKEN" in err and "refusing to serve" in err
    assert "too-short-secret" not in err


def test_the_http_address_must_be_host_and_port():
    with pytest.raises(SystemExit):
        timesheet_mcp.main(["--http", "8080"])


# --- the transport --------------------------------------------------------------------------

def test_initialize_list_and_both_tools_give_over_http_what_stdio_gives(service):
    port, sheet, tools = service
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
    assert sheet.written == [("2026", 5, 3, 3.5)]

    twin_sheet = FakeSheet({"2026": year_tab(DEC)})
    twin = Timesheet(spec(), twin_sheet, clock=lambda: NOW)
    assert over_http == [handle(twin, message) for message in messages]
    assert twin_sheet.written == sheet.written

    assert over_http[0]["result"]["serverInfo"]["name"] == "reconciler-timesheet"
    assert [t["name"] for t in over_http[1]["result"]["tools"]] == [
        "get_cleaning_timesheet", "record_cleaning_hours"]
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
    # Nothing about the timesheet, the sheet, the token or the interpreter; and no read of
    # Google behind it.
    assert set(headers) == {"Server", "Date", "Content-Type", "Content-Length"}
    assert headers["Server"] == "reconciler-timesheet-mcp"            # no interpreter version
    everything = (text + headers["Server"] + headers["Content-Type"]).lower()
    for leak in (TOKEN.lower(), "home", "2026", "ore", "python", "spreadsheet"):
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

    for function in (timesheet_mcp.serve, timesheet_mcp.http_server):
        names = {n.id for n in ast.walk(ast.parse(inspect.getsource(function)))
                 if isinstance(n, ast.Name)}
        assert "handle" in names, f"{function.__name__} does not go through handle()"


# --- the manifests --------------------------------------------------------------------------

DOCS = {doc["kind"]: doc for doc in
        yaml.safe_load_all((ROOT / "deploy/operator/timesheet-mcp.yml").read_text())}
KUSTOMIZATION = yaml.safe_load((ROOT / "deploy/kustomization.yml").read_text())
POD = DOCS["Deployment"]["spec"]["template"]["spec"]
CONTAINER = POD["containers"][0]
ENV = {e["name"]: e for e in CONTAINER["env"]}


def test_the_service_is_its_own_deployment_in_the_same_app():
    assert set(DOCS) == {"Deployment", "Service", "Ingress"}
    assert all(doc["metadata"]["namespace"] == "aware-reconciler" for doc in DOCS.values())
    assert "operator/timesheet-mcp.yml" in KUSTOMIZATION["resources"]
    assert DOCS["Deployment"]["spec"]["replicas"] == 1
    assert CONTAINER["image"] == "ghcr.io/rodis/aware-reconciler"
    assert POD["securityContext"] == {"runAsNonRoot": True, "runAsUser": 1000}


def test_the_command_runs_a_module_the_image_actually_has():
    """The image copies `src/` onto PYTHONPATH and never installs the project, so there is no
    console script in it: the command must be `python -m`, and must parse."""
    assert CONTAINER["command"] == ["python", "-m", "reconciler.timesheet_mcp",
                                    "--http", "0.0.0.0:8080"]
    dockerfile = (ROOT / "workers/reconciler/Dockerfile").read_text()
    assert "COPY src/reconciler/ ./src/reconciler/" in dockerfile
    assert "pip install --no-cache-dir -r requirements.txt" in dockerfile
    assert timesheet_mcp._address(CONTAINER["command"][-1]) == ("0.0.0.0", 8080)
    assert CONTAINER["ports"] == [{"name": "http", "containerPort": 8080}]


def test_exactly_three_secrets_by_key_and_no_env_from():
    """`reconciler-credentials` also holds the MySQL DSN and the relay token. This is the one
    pod the internet can reach, so it gets the three keys it uses and nothing else."""
    assert "envFrom" not in CONTAINER
    secrets = {name: e["valueFrom"]["secretKeyRef"] for name, e in ENV.items()
               if "valueFrom" in e}
    assert secrets == {
        name: {"name": "reconciler-credentials", "key": name}
        for name in ("GOOGLE_SHEETS_SA_JSON", "CLEANING_SPREADSHEET_ID", "TIMESHEET_MCP_TOKEN")}
    # The names the manifest sets are the names the code reads.
    from reconciler.adapters import sheets
    assert {sheets.ENV_KEY, sheets.ENV_SPREADSHEET, timesheet_mcp.ENV_TOKEN} == set(secrets)
    # And no secret is ever written into the manifest itself.
    assert all("value" not in ENV[name] for name in secrets)


def test_the_pod_has_no_service_account_token():
    assert POD["automountServiceAccountToken"] is False
    assert "serviceAccountName" not in POD


def test_the_probes_are_on_healthz():
    for probe in ("livenessProbe", "readinessProbe"):
        assert CONTAINER[probe]["httpGet"] == {"path": timesheet_mcp.HEALTH_PATH, "port": "http"}


def test_the_object_is_mounted_at_the_path_the_env_names():
    generator = next(g for g in KUSTOMIZATION["configMapGenerator"]
                     if g["name"] == "cleaningtimesheet-home")
    assert generator["namespace"] == "aware-reconciler"
    (entry,) = generator["files"]
    key, source = entry.split("=")
    # The SAME file the operator applies as an object: one authored copy.
    assert source == "operator/cleaningtimesheet-home.yml"
    assert source in KUSTOMIZATION["resources"]

    (volume,) = POD["volumes"]
    assert volume["configMap"]["name"] == generator["name"]
    (mount,) = CONTAINER["volumeMounts"]
    assert mount["name"] == volume["name"] and mount["readOnly"] is True
    assert ENV[timesheet_mcp.ENV_OBJECT]["value"] == f"{mount['mountPath']}/{key}"
    # And what is mounted is something the server can load.
    assert timesheet_mcp.load_spec(ROOT / "deploy" / source).name == "home"


def test_only_mcp_is_routed_outside_over_tls():
    ingress = DOCS["Ingress"]
    assert ingress["spec"]["ingressClassName"] == "nginx"
    assert ingress["metadata"]["annotations"] == {
        "cert-manager.io/cluster-issuer": "letsencrypt-prod"}
    (rule,) = ingress["spec"]["rules"]
    assert rule["host"] == "timesheet-mcp.prod.rods.me"
    assert ingress["spec"]["tls"][0]["hosts"] == [rule["host"]]
    (path,) = rule["http"]["paths"]
    assert (path["path"], path["pathType"]) == (timesheet_mcp.MCP_PATH, "Exact")
    assert path["backend"]["service"] == {"name": "timesheet-mcp", "port": {"name": "http"}}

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
                      and d["metadata"]["name"] == "timesheet-mcp")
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
    # The image tag transformer reached this Deployment too.
    assert container["image"].startswith("ghcr.io/rodis/aware-reconciler:")
