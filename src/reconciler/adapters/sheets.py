"""Google Sheets, called directly with a service account (task `cleaning-hours-timesheet`).

The first adapter here that is not behind an n8n relay, and deliberately so: n8n is being
removed, and a service account shared on ONE spreadsheet is a grant of exactly that file.

**Three calls, and no more than the timesheet needs:** read a tab's values, write one cell,
append one row. There is no batch write, no clear and no formatting call, so nothing reachable
from here can rewrite the owner's tab wholesale.

**Writes are `RAW`.** `USER_ENTERED` would parse what is sent the way typing does, so a string
starting `=` would become a live formula in someone's spreadsheet. `RAW` with a JSON number
stores a number (it sums); `RAW` with a string stores that string.

**Reads are unformatted by default** — numbers as numbers, dates as serial numbers — so the
sheet's locale and display format cannot change what is read. `formatted=True` returns what the
owner sees, and is used only to quote the summary row.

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
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from reconciler.timesheet import MissingTab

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
        # Raw JSON, or base64 of it. Both, because the two hosts differ: Doppler hands the pod
        # the JSON as it is, while the agent host's env file is SOURCED BY sh, where a key full
        # of quotes and `\n` escapes is one quoting mistake from a corrupted private key.
        # Base64 has no character sh interprets. Told apart by the first byte: JSON starts `{`,
        # and base64 never contains one.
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
        url = (f"{API}/{urllib.parse.quote(self._id, safe='')}/values/"
               f"{urllib.parse.quote(path, safe='')}?{urllib.parse.urlencode(query)}")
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
        """Append one row after the tab's last one, raw."""
        self._call("POST", f"{quoted(tab)}!A1:append",
                   {"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"},
                   f"append to tab {tab!r}",
                   {"majorDimension": "ROWS", "values": [list(values)]})
        logger.info("appended a row to %s", tab)


class SheetsHttpError(RuntimeError):
    """The API answered with an error status."""

    def __init__(self, what: str, code: int, detail: str):
        super().__init__(f"google sheets {what}: HTTP {code} {detail}")
        self.code = code
        self.detail = detail
