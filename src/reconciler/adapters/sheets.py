"""Google Sheets, called directly with a service account (task `cleaning-hours-timesheet`).

The first adapter here that is not behind an n8n relay, and deliberately so: n8n is being
removed, and a service account shared on ONE spreadsheet is a grant of exactly that file.

**Five calls, and no more than the timesheet needs:** read a tab's values, write one cell,
write a few named cells in one request, append one row, and create a NEW tab with its cells.
There is no clear, no delete and no call that reshapes a tab that exists, so nothing reachable
from here can rewrite the owner's tab wholesale.

**Writes to an existing tab are `RAW`.** `USER_ENTERED` would parse what is sent the way typing
does, so a string starting `=` would become a live formula in someone's spreadsheet. `RAW` with
a JSON number stores a number (it sums); `RAW` with a string stores that string.

**`create_tab` is the one place a formula is written**, and only for a cell handed to it as a
`timesheet_layout.Formula` — a type built from constants in that module. A `str` handed to it
is stored as a string whatever it starts with. It is ONE `spreadsheets.batchUpdate`: the sheet
is added and every cell filled in the same request, which the API applies all-or-nothing, so a
half-built tab cannot exist.

**Reads are unformatted by default** — numbers as numbers, dates as serial numbers — so the
sheet's locale and display format cannot change what is read. `formatted=True` returns what the
owner sees, and is used only to quote the month rows for the recap.

**`google-auth` is imported lazily**, inside the one method that signs, for the reason
`adapters/mysql.py` imports pymysql lazily: the suite must collect without it. It is here only
because a service account authenticates with an RS256-signed JWT and the stdlib cannot sign
RSA. The HTTP is plain `urllib`, like every other adapter.

Every HTTP failure raises. A read that failed must never look like an empty sheet — an empty
sheet means "every day is outstanding".
"""

from __future__ import annotations

import base64
import json
import logging
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from reconciler.timesheet import MissingTab
from reconciler.timesheet_layout import DateValue, EmptyDate, Formula, serial

logger = logging.getLogger("reconciler.adapters.sheets")

API = "https://sheets.googleapis.com/v4/spreadsheets"
SCOPE = "https://www.googleapis.com/auth/spreadsheets"
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"
JWT_GRANT = "urn:ietf:params:oauth:grant-type:jwt-bearer"
TIMEOUT_SECONDS = 30
# Refresh this long before the token's own expiry, so a pass never starts with a token that
# dies half-way through it.
TOKEN_MARGIN_SECONDS = 120

ENV_KEY = "GOOGLE_SHEETS_SA_JSON"
ENV_SPREADSHEET = "CLEANING_SPREADSHEET_ID"

_RANGE_START = re.compile(r"!\$?([A-Za-z]+)\$?(\d+)")


def column_letter(col: int) -> str:
    """0 -> A, 25 -> Z, 26 -> AA."""
    if col < 0:
        raise ValueError("column must be 0 or more")
    letters = ""
    col += 1
    while col:
        col, rest = divmod(col - 1, 26)
        letters = chr(ord("A") + rest) + letters
    return letters


def quoted(tab: str) -> str:
    """A tab name as A1 notation wants it: single-quoted, inner quotes doubled."""
    return "'" + tab.replace("'", "''") + "'"


def a1(tab: str, row: int, col: int) -> str:
    """One cell, from 0-based coordinates."""
    return f"{quoted(tab)}!{column_letter(col)}{row + 1}"


class GoogleSheets:
    """One spreadsheet, through the Sheets v4 REST API."""

    def __init__(self, *, spreadsheet_id: str, service_account: dict,
                 timeout: int = TIMEOUT_SECONDS):
        self._id = spreadsheet_id
        self._account = service_account
        self._timeout = timeout
        self._token: str | None = None
        self._token_expires = 0.0

    @classmethod
    def from_env(cls, environ) -> GoogleSheets | None:
        """Built from `GOOGLE_SHEETS_SA_JSON` + `CLEANING_SPREADSHEET_ID`, or None when either
        is unset. Raises `ValueError` — never echoing the value — when the key is not JSON."""
        key, spreadsheet = environ.get(ENV_KEY), environ.get(ENV_SPREADSHEET)
        if not key or not spreadsheet:
            return None
        # Raw JSON, or base64 of it. Doppler hands the pod the JSON as it is; base64 is accepted
        # for anywhere the value has to pass through a shell or an env file, where a key full of
        # quotes and `\n` escapes is one quoting mistake from a corrupted private key. Told
        # apart by the first byte: JSON starts `{`, and base64 never contains one.
        text = key.strip()
        try:
            if not text.startswith("{"):
                text = base64.b64decode(text, validate=True).decode("utf-8")
            account = json.loads(text)
        except ValueError:
            raise ValueError(f"{ENV_KEY} is neither JSON nor base64 of JSON") from None
        if not isinstance(account, dict) or not account.get("client_email") \
                or not account.get("private_key"):
            raise ValueError(f"{ENV_KEY} is not a service-account key "
                             "(needs client_email and private_key)")
        return cls(spreadsheet_id=spreadsheet.strip(), service_account=account)

    # --- auth -------------------------------------------------------------------------------

    def _assertion(self, now: int) -> str:
        """The signed JWT Google exchanges for an access token."""
        from google.auth import crypt, jwt         # lazy — see the module docstring

        token_uri = self._account.get("token_uri") or DEFAULT_TOKEN_URI
        signer = crypt.RSASigner.from_service_account_info(self._account)
        claims = {"iss": self._account["client_email"], "scope": SCOPE, "aud": token_uri,
                  "iat": now, "exp": now + 3600}
        signed = jwt.encode(signer, claims)
        return signed.decode() if isinstance(signed, bytes) else signed

    def _access_token(self) -> str:
        now = time.time()
        if self._token and now < self._token_expires - TOKEN_MARGIN_SECONDS:
            return self._token
        body = urllib.parse.urlencode({"grant_type": JWT_GRANT,
                                       "assertion": self._assertion(int(now))}).encode()
        request = urllib.request.Request(
            self._account.get("token_uri") or DEFAULT_TOKEN_URI, data=body, method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"})
        answer = self._send(request, "token request")
        if not answer.get("access_token"):
            raise RuntimeError("google sheets token request: no access_token in the answer")
        self._token = answer["access_token"]
        self._token_expires = now + float(answer.get("expires_in", 3600))
        return self._token

    # --- http -------------------------------------------------------------------------------

    def _send(self, request: urllib.request.Request, what: str) -> dict:
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read()[:300].decode("utf-8", "replace")
            raise SheetsHttpError(what, exc.code, detail) from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"google sheets {what}: unreachable: {exc.reason}") from exc
        try:
            return json.loads(raw) if raw else {}
        except ValueError as exc:
            raise RuntimeError(f"google sheets {what}: the answer is not JSON") from exc

    def _call(self, method: str, path: str, query: dict, what: str, body: dict | None = None):
        return self._request(method, "/values/" + urllib.parse.quote(path, safe=""), query,
                             what, body)

    def _request(self, method: str, suffix: str, query: dict, what: str,
                 body: dict | None = None):
        url = f"{API}/{urllib.parse.quote(self._id, safe='')}{suffix}"
        if query:
            url += "?" + urllib.parse.urlencode(query)
        headers = {"Authorization": f"Bearer {self._access_token()}"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        return self._send(urllib.request.Request(url, data=data, method=method, headers=headers),
                          what)

    # --- the port ---------------------------------------------------------------------------

    def values(self, tab: str, *, formatted: bool = False) -> list[list]:
        """Every row of a tab, from A1. Trailing empty cells and rows are not returned."""
        query = {"majorDimension": "ROWS",
                 "valueRenderOption": "FORMATTED_VALUE" if formatted else "UNFORMATTED_VALUE",
                 "dateTimeRenderOption": "FORMATTED_STRING" if formatted else "SERIAL_NUMBER"}
        try:
            answer = self._call("GET", quoted(tab), query, f"read of tab {tab!r}")
        except SheetsHttpError as exc:
            # The API has no "no such sheet": a tab that does not exist is a range it cannot
            # parse, answered 400.
            if exc.code == 400 and "Unable to parse range" in exc.detail:
                raise MissingTab(tab) from exc
            raise
        # Coordinates are computed from the row and column index, so the grid MUST start at A1.
        # It does for a whole-tab range; refuse rather than write one row off if it ever does not.
        start = _RANGE_START.search(answer.get("range", ""))
        if start and (start.group(1).upper(), start.group(2)) != ("A", "1"):
            raise RuntimeError(f"google sheets read of tab {tab!r}: the answer starts at "
                               f"{start.group(1)}{start.group(2)}, not A1")
        return answer.get("values", [])

    def write_cell(self, tab: str, row: int, col: int, value) -> None:
        """Write ONE cell, raw."""
        target = a1(tab, row, col)
        answer = self._call("PUT", target, {"valueInputOption": "RAW"},
                            f"write of {target}",
                            {"range": target, "majorDimension": "ROWS", "values": [[value]]})
        if answer.get("updatedCells") != 1:
            raise RuntimeError(f"google sheets write of {target}: expected 1 updated cell, "
                               f"got {answer.get('updatedCells')!r}")
        logger.info("wrote %s", target)

    def append_row(self, tab: str, values: list) -> None:
        """Append one row after the tab's last one, raw.

        `:append` is the METHOD, not part of the range: it goes on the URL after the encoded
        range, as a literal colon. Encoded with the range (`%3Aappend`) the API does not see
        a method at all and answers 400 with an HTML page.
        """
        target = urllib.parse.quote(f"{quoted(tab)}!A1", safe="")
        self._request("POST", f"/values/{target}:append",
                      {"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"},
                      f"append to tab {tab!r}",
                      {"majorDimension": "ROWS", "values": [list(values)]})
        logger.info("appended a row to %s", tab)


    def write_cells(self, tab: str, cells: list[tuple[int, int, object]]) -> None:
        """Write a few cells of one tab — `(row, col, value)` each — raw, in ONE request, so
        they are all written or none is."""
        if not cells:
            raise ValueError("no cells to write")
        targets = [a1(tab, row, col) for row, col, _ in cells]
        answer = self._request(
            "POST", "/values:batchUpdate", {}, f"write of {', '.join(targets)}",
            {"valueInputOption": "RAW",
             "data": [{"range": target, "majorDimension": "ROWS", "values": [[value]]}
                      for target, (_, _, value) in zip(targets, cells, strict=True)]})
        if answer.get("totalUpdatedCells") != len(cells):
            raise RuntimeError(f"google sheets write of {', '.join(targets)}: expected "
                               f"{len(cells)} updated cells, got "
                               f"{answer.get('totalUpdatedCells')!r}")
        logger.info("wrote %s", ", ".join(targets))

    def create_tab(self, tab: str, rows: list[list], *, header_rows: int = 1) -> None:
        """Add a NEW tab and fill it, in one all-or-nothing request. Fails if the name exists.

        The first `header_rows` rows are frozen and bold. Never called for a tab that exists:
        there is no request here that could restructure one.
        """
        # The id is ours to choose, which is what lets the cells go in the same request as the
        # sheet. A collision with an existing sheet fails the whole request; the next pass
        # draws another.
        sheet_id = random.SystemRandom().randrange(1, 2**31 - 1)
        requests = [
            {"addSheet": {"properties": {
                "sheetId": sheet_id, "title": tab,
                "gridProperties": {"frozenRowCount": header_rows}}}},
            {"updateCells": {
                "start": {"sheetId": sheet_id, "rowIndex": 0, "columnIndex": 0},
                "rows": [{"values": [cell_data(value, bold=index < header_rows)
                                     for value in row]}
                         for index, row in enumerate(rows)],
                "fields": "userEnteredValue,userEnteredFormat.numberFormat,"
                          "userEnteredFormat.textFormat.bold"}},
        ]
        try:
            answer = self._request("POST", ":batchUpdate", {}, f"creation of tab {tab!r}",
                                   {"requests": requests})
        except SheetsHttpError as exc:
            if exc.code == 400 and "already exists" in exc.detail:
                raise RuntimeError(f"google sheets creation of tab {tab!r}: a tab of that "
                                   "name already exists; it was not touched") from exc
            raise
        added = ((answer.get("replies") or [{}])[0].get("addSheet") or {}).get("properties", {})
        if added.get("title") != tab:
            raise RuntimeError(f"google sheets creation of tab {tab!r}: the answer does not "
                               "confirm the tab")
        logger.info("created tab %s (%d rows)", tab, len(rows))


def cell_data(value, *, bold: bool = False) -> dict:
    """One cell of an `updateCells` request. A formula ONLY from a `Formula`; a `str` is a
    string, never parsed."""
    data: dict = {}
    if isinstance(value, Formula):
        if not value.text.startswith("="):
            raise ValueError("a Formula must start with =")
        data["userEnteredValue"] = {"formulaValue": value.text}
    elif isinstance(value, DateValue):
        data["userEnteredValue"] = {"numberValue": serial(value.day)}
        data["userEnteredFormat"] = {"numberFormat": {"type": "DATE", "pattern": value.pattern}}
    elif isinstance(value, EmptyDate):
        data["userEnteredFormat"] = {"numberFormat": {"type": "DATE", "pattern": value.pattern}}
    elif isinstance(value, bool):
        data["userEnteredValue"] = {"boolValue": value}
    elif isinstance(value, (int, float)):
        data["userEnteredValue"] = {"numberValue": value}
    elif isinstance(value, str):
        if value:
            data["userEnteredValue"] = {"stringValue": value}
    elif value is not None:
        raise TypeError(f"cannot write a {type(value).__name__} to a cell")
    if bold:
        data.setdefault("userEnteredFormat", {})["textFormat"] = {"bold": True}
    return data


class SheetsHttpError(RuntimeError):
    """The API answered with an error status."""

    def __init__(self, what: str, code: int, detail: str):
        super().__init__(f"google sheets {what}: HTTP {code} {detail}")
        self.code = code
        self.detail = detail
