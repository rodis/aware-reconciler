"""The Google Sheets adapter: what goes on the wire, and that every failure raises.

`urllib.request.urlopen` is replaced, so nothing here reaches a network. The token's signature
is the one part that needs `google-auth`; that test skips without it and every other test
replaces the signing step, which is the CI contract the lazy import exists for.
"""

import base64
import io
import json
import urllib.error
import urllib.parse

import pytest

from reconciler import timesheet
from reconciler.adapters import sheets
from reconciler.adapters.sheets import GoogleSheets, a1, column_letter

ACCOUNT = {"client_email": "timesheet@example.iam.gserviceaccount.com",
           "private_key": "-----BEGIN PRIVATE KEY-----\nnot-a-key\n-----END PRIVATE KEY-----\n",
           "token_uri": "https://oauth2.googleapis.com/token"}


class Wire:
    """Stands in for urlopen: answers the token request, then whatever was queued."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        if request.full_url == ACCOUNT["token_uri"]:
            return _Response({"access_token": "tok-1", "expires_in": 3600})
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return _Response(answer)

    @property
    def api(self):
        return [r for r in self.requests if r.full_url != ACCOUNT["token_uri"]]


class _Response:
    def __init__(self, body):
        self._raw = json.dumps(body).encode()

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def http_error(code, body):
    return urllib.error.HTTPError("https://sheets.googleapis.com/x", code, "err", {},
                                  io.BytesIO(json.dumps(body).encode()))


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(GoogleSheets, "_assertion", lambda self, now: "signed.jwt.here")
    return GoogleSheets(spreadsheet_id="SHEET-ID", service_account=ACCOUNT)


def wire(monkeypatch, *answers) -> Wire:
    fake = Wire(*answers)
    monkeypatch.setattr("urllib.request.urlopen", fake)
    return fake


def _query(request):
    return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(request.full_url).query))


# --- coordinates ----------------------------------------------------------------------------

def test_column_letters_and_a1():
    assert [column_letter(n) for n in (0, 25, 26, 27, 701, 702)] == [
        "A", "Z", "AA", "AB", "ZZ", "AAA"]
    assert a1("2026", 16, 3) == "'2026'!D17"
    assert a1("l'anno", 0, 0) == "'l''anno'!A1"


# --- reading --------------------------------------------------------------------------------

def test_a_read_is_unformatted_with_serial_dates(client, monkeypatch):
    fake = wire(monkeypatch, {"range": "'2026'!A1:Z1000", "values": [["Data", "Ore"], [46377, 3]]})
    assert client.values("2026") == [["Data", "Ore"], [46377, 3]]

    (request,) = fake.api
    assert request.get_method() == "GET"
    assert urllib.parse.unquote(urllib.parse.urlsplit(request.full_url).path).endswith(
        "/spreadsheets/SHEET-ID/values/'2026'")
    assert _query(request) == {"majorDimension": "ROWS",
                               "valueRenderOption": "UNFORMATTED_VALUE",
                               "dateTimeRenderOption": "SERIAL_NUMBER"}
    assert request.get_header("Authorization") == "Bearer tok-1"


def test_a_formatted_read_asks_for_what_the_owner_sees(client, monkeypatch):
    fake = wire(monkeypatch, {"values": [["CHF 625.00"]]})
    assert client.values("2026", formatted=True) == [["CHF 625.00"]]
    assert _query(fake.api[0])["valueRenderOption"] == "FORMATTED_VALUE"


def test_an_empty_tab_reads_as_no_rows(client, monkeypatch):
    wire(monkeypatch, {"range": "'_agent'!A1:Z1000"})
    assert client.values("_agent") == []


def test_a_tab_that_does_not_exist_is_a_missing_tab_naming_it(client, monkeypatch):
    wire(monkeypatch, http_error(400, {"error": {"message": "Unable to parse range: '2027'"}}))
    with pytest.raises(timesheet.MissingTab, match="'2027'") as caught:
        client.values("2027")
    assert caught.value.tab == "2027"


@pytest.mark.parametrize("failure, message", [
    (http_error(403, {"error": {"message": "The caller does not have permission"}}), "HTTP 403"),
    (http_error(400, {"error": {"message": "Invalid value"}}), "HTTP 400"),
    (http_error(500, {}), "HTTP 500"),
    (urllib.error.URLError("timed out"), "unreachable"),
])
def test_a_failed_read_raises_and_never_looks_like_an_empty_sheet(client, monkeypatch, failure,
                                                                  message):
    wire(monkeypatch, failure)
    with pytest.raises(RuntimeError, match=message) as caught:
        client.values("2026")
    assert not isinstance(caught.value, timesheet.MissingTab)


def test_a_grid_that_does_not_start_at_a1_is_refused(client, monkeypatch):
    """Cell coordinates are computed from row and column indexes, so an offset answer would
    put a write one row off in the owner's sheet."""
    wire(monkeypatch, {"range": "'2026'!B2:Z1000", "values": [[1]]})
    with pytest.raises(RuntimeError, match="not A1"):
        client.values("2026")


# --- writing --------------------------------------------------------------------------------

def test_a_cell_write_is_one_cell_raw_and_a_json_number(client, monkeypatch):
    fake = wire(monkeypatch, {"updatedCells": 1})
    client.write_cell("2026", 16, 3, 3.5)

    (request,) = fake.api
    assert request.get_method() == "PUT"
    assert urllib.parse.unquote(urllib.parse.urlsplit(request.full_url).path).endswith(
        "/values/'2026'!D17")
    # RAW: nothing sent can become a formula, and a number is stored as a number.
    assert _query(request) == {"valueInputOption": "RAW"}
    body = json.loads(request.data)
    assert body == {"range": "'2026'!D17", "majorDimension": "ROWS", "values": [[3.5]]}
    assert isinstance(body["values"][0][0], float)


def test_a_write_that_did_not_update_exactly_one_cell_raises(client, monkeypatch):
    wire(monkeypatch, {"updatedCells": 0})
    with pytest.raises(RuntimeError, match="expected 1 updated cell"):
        client.write_cell("2026", 16, 3, 3)


def test_a_refused_write_raises(client, monkeypatch):
    wire(monkeypatch, http_error(403, {"error": {"message": "no permission"}}))
    with pytest.raises(RuntimeError, match="HTTP 403"):
        client.write_cell("2026", 16, 3, 3)


def test_an_append_is_one_raw_row(client, monkeypatch):
    fake = wire(monkeypatch, {"updates": {"updatedRows": 1}})
    client.append_row("_agent", ["2026-12-22", "2026-12-27T18:05:00+01:00", ""])

    (request,) = fake.api
    assert request.get_method() == "POST"
    assert urllib.parse.unquote(urllib.parse.urlsplit(request.full_url).path).endswith(
        "/values/'_agent'!A1:append")
    assert _query(request) == {"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"}
    assert json.loads(request.data)["values"] == [
        ["2026-12-22", "2026-12-27T18:05:00+01:00", ""]]


def test_the_port_has_no_way_to_clear_or_batch_write():
    """The reach of the credential, as code: read, one cell, one appended row."""
    public = {n for n in vars(GoogleSheets) if not n.startswith("_")}
    assert public == {"from_env", "values", "write_cell", "append_row"}


# --- the token ------------------------------------------------------------------------------

def test_the_token_is_requested_once_and_reused(client, monkeypatch):
    fake = wire(monkeypatch, {"values": []}, {"values": []})
    client.values("2026")
    client.values("_agent")
    tokens = [r for r in fake.requests if r.full_url == ACCOUNT["token_uri"]]
    assert len(tokens) == 1
    form = dict(urllib.parse.parse_qsl(tokens[0].data.decode()))
    assert form == {"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                    "assertion": "signed.jwt.here"}


def test_a_refused_token_raises(client, monkeypatch):
    def refuse(request, timeout=None):
        raise http_error(400, {"error": "invalid_grant"})

    monkeypatch.setattr("urllib.request.urlopen", refuse)
    with pytest.raises(RuntimeError, match="token request: HTTP 400"):
        client.values("2026")


def test_the_assertion_is_an_rs256_jwt_for_the_sheets_scope():
    pytest.importorskip("google.auth", reason="needs google-auth")
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    client = GoogleSheets(spreadsheet_id="SHEET-ID",
                          service_account={**ACCOUNT, "private_key": pem, "private_key_id": "k1"})
    header, claims, signature = client._assertion(1_800_000_000).split(".")

    def unb64(part):
        return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))

    assert json.loads(unb64(header))["alg"] == "RS256"
    assert json.loads(unb64(claims)) == {
        "iss": ACCOUNT["client_email"], "scope": "https://www.googleapis.com/auth/spreadsheets",
        "aud": ACCOUNT["token_uri"], "iat": 1_800_000_000, "exp": 1_800_003_600}
    # Raises if the signature does not verify under the key's public half.
    key.public_key().verify(unb64(signature), f"{header}.{claims}".encode(),
                            padding.PKCS1v15(), hashes.SHA256())


# --- configuration --------------------------------------------------------------------------

def test_from_env_is_none_unless_both_variables_are_set():
    raw = json.dumps(ACCOUNT)
    assert GoogleSheets.from_env({}) is None
    assert GoogleSheets.from_env({sheets.ENV_KEY: raw}) is None
    assert GoogleSheets.from_env({sheets.ENV_SPREADSHEET: "x"}) is None
    assert isinstance(GoogleSheets.from_env({sheets.ENV_KEY: raw, sheets.ENV_SPREADSHEET: "x"}),
                      GoogleSheets)


def test_the_key_is_read_as_raw_json_or_as_base64_of_it():
    """Base64 because the agent host's env file is sourced by sh, where the raw key's quotes
    and `\\n` escapes are one quoting mistake from a corrupted private key."""
    raw = json.dumps(ACCOUNT)
    encoded = base64.b64encode(raw.encode()).decode()
    for value in (raw, "  " + raw + "\n", encoded, encoded + "\n"):
        client = GoogleSheets.from_env({sheets.ENV_KEY: value, sheets.ENV_SPREADSHEET: "x"})
        assert client._account == ACCOUNT


@pytest.mark.parametrize("value", ["not json", "{broken", base64.b64encode(b"[1]").decode(),
                                   json.dumps({"client_email": "a@b"})])
def test_an_unreadable_key_is_refused_without_echoing_it(value):
    with pytest.raises(ValueError) as caught:
        GoogleSheets.from_env({sheets.ENV_KEY: value, sheets.ENV_SPREADSHEET: "x"})
    assert value not in str(caught.value)


def test_the_module_imports_without_google_auth(monkeypatch):
    import importlib
    import sys

    for name in [n for n in sys.modules if n == "google" or n.startswith("google.")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setitem(sys.modules, "google.auth", None)
    # Registered first so teardown puts the ORIGINAL module object back on the package too.
    import reconciler.adapters as package
    monkeypatch.setattr(package, "sheets", package.sheets)
    monkeypatch.delitem(sys.modules, "reconciler.adapters.sheets")
    importlib.import_module("reconciler.adapters.sheets")
