"""The agent-tools server: MCP over HTTP (and stdio), for whatever is registered.

**The transport and nothing else.** It serves the tools in a `registry.Registry` and knows no
service: nothing here names a timesheet, a spreadsheet or a secret other than its own token.
`main` loads `agent_tools.entrypoint`, which is the one file that says what the agent can do.

**It runs in the cluster, not beside the agent** (owner, 2026-12-27): the agent only talks.
`--http HOST:PORT` serves MCP's Streamable HTTP transport in its stateless form — one JSON-RPC
message per `POST /mcp`, answered as `application/json`; no SSE, no session id, no SDK. The
agent host holds a URL and one token.

**The endpoint is on the internet, so it is never open.** Every `/mcp` request must carry
`Authorization: Bearer <AGENT_TOOLS_TOKEN>`, compared in constant time BEFORE the body is
read, and the server refuses to START without a token of at least 32 characters — an endpoint
that comes up open because a secret was missing is the failure ruled out here. The token and
the `Authorization` header are never logged.

**That token is the ONLY thing that stops the process starting.** A tool whose own config is
absent still lists, and answers a call with an error naming what is missing
(`registry.Unavailable`); the other tools go on working. One token opens every tool, so each
tool fails closed on its own terms and does not lean on this guard.

The protocol is `initialize`, `tools/list`, `tools/call`. One function, `handle`, answers a
message; the stdio loop (tests and local use) and the HTTP listener both call it, so the two
transports cannot drift.
"""

from __future__ import annotations

import argparse
import hmac
import http.server
import importlib
import json
import logging
import os
import sys
import threading

from reconciler.agent_tools import registry as registry_module
from reconciler.agent_tools.registry import Refusal, Registry, Unavailable

logger = logging.getLogger("reconciler.agent_tools")

SERVER_NAME = "reconciler-agent-tools"
SERVER_VERSION = "1.0.0"
PROTOCOL_VERSION = "2025-06-18"

# The one module that says which services' tools exist. Imported by `main`, by name, so that
# importing THIS module registers nothing and reaches no service.
ENTRYPOINT = "reconciler.agent_tools.entrypoint"

ENV_TOKEN = "AGENT_TOOLS_TOKEN"
MIN_TOKEN_LENGTH = 32
MCP_PATH = "/mcp"
HEALTH_PATH = "/healthz"
# A tool call is a handful of small arguments. Anything near this size is not one.
MAX_BODY_BYTES = 64 * 1024
SOCKET_TIMEOUT_SECONDS = 30


def _result(msg_id, result) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _error(msg_id, text: str) -> dict:
    return _result(msg_id, {"content": [{"type": "text", "text": text}], "isError": True})


def handle(tools: Registry, msg) -> dict | None:
    """Answer ONE JSON-RPC message: the response to send, or None when none is owed.

    The whole protocol, with no transport in it — stdio and HTTP both call this. A message
    with no `id` is a notification: it gets no response and is never dispatched to a tool, so
    nothing can be done without an answer saying what was done.
    """
    if not isinstance(msg, dict) or msg.get("id") is None or "method" not in msg:
        return None
    method, msg_id = msg["method"], msg["id"]
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

    if method == "initialize":
        return _result(msg_id, {
            "protocolVersion": params.get("protocolVersion", PROTOCOL_VERSION),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION}})
    if method == "tools/list":
        # Every registered tool, configured or not: what the agent can do does not change with
        # which secrets happen to be present.
        return _result(msg_id, {"tools": [tool.listing() for tool in tools.tools()]})
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        tool = tools.get(name)
        if tool is None:
            return _error(msg_id, "no such tool: %s" % name)
        if not isinstance(args, dict):
            return _error(msg_id, "refused: arguments must be an object")
        try:
            result = tool.fn(args)
        except Refusal as refusal:
            return _error(msg_id, "refused: %s" % refusal)
        except Unavailable as missing:
            logger.warning("tool %s is unavailable: %s", name, missing)
            return _error(msg_id, "unavailable, nothing was done: %s" % missing)
        except Exception as exc:                                          # noqa: BLE001
            # A failed call is an answer the agent relays ("I could not reach the sheet"), not
            # a dead session — and not a dead server for every other tool. It never reads as
            # success: a call that raised is reported as failed.
            logger.warning("tool %s failed: %s", name, exc)
            return _error(msg_id, "failed: %s" % exc)
        return _result(msg_id, {"content": [{"type": "text",
                                             "text": json.dumps(result, indent=2, default=str)}]})
    return _result(msg_id, {})


def serve(tools: Registry, stdin=None) -> None:
    """The stdio loop: one JSON-RPC message per line. For tests and local use."""
    for line in (stdin if stdin is not None else sys.stdin):
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        response = handle(tools, msg)
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()


# --- http ---------------------------------------------------------------------------------------

def check_token(token: str | None) -> str:
    """The configured token, or a `ValueError` — which is what stops the server starting."""
    if not token:
        raise ValueError(f"{ENV_TOKEN} is not set; refusing to serve without it")
    if len(token) < MIN_TOKEN_LENGTH:
        raise ValueError(f"{ENV_TOKEN} is shorter than {MIN_TOKEN_LENGTH} characters; "
                         "refusing to serve")
    return token


def authorized(header: str | None, token: str) -> bool:
    """`Authorization: Bearer <token>`, compared in constant time."""
    scheme, _, presented = (header or "").partition(" ")
    return scheme.lower() == "bearer" and hmac.compare_digest(
        presented.strip().encode("utf-8", "replace"), token.encode())


def http_server(address: tuple[str, int], tools: Registry,
                token: str | None) -> http.server.ThreadingHTTPServer:
    """The listener, not yet serving. Raises `ValueError` on a missing or short token, so
    there is no way to construct one that is open."""
    token = check_token(token)
    # One call at a time, across every tool. A write tool reads and then writes; two calls
    # arriving together must not both find the same thing undone. The price is that a slow
    # tool holds the others up — acceptable for one agent talking to one owner.
    lock = threading.Lock()

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = SOCKET_TIMEOUT_SECONDS

        def version_string(self) -> str:
            # The default names the Python version to anyone who asks, unauthenticated.
            return SERVER_NAME

        def _send(self, status: int, body: dict | None = None, **headers) -> None:
            raw = json.dumps(body).encode() if body is not None else b""
            self.send_response(status)
            if raw:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            for name, value in headers.items():
                self.send_header(name.replace("_", "-"), value)
            self.end_headers()
            self.wfile.write(raw)

        def _path(self) -> str:
            return self.path.split("?", 1)[0]

        def _guard(self) -> bool:
            """True when this `/mcp` request may proceed. Otherwise 401, and the connection is
            closed with whatever body it carried left unread."""
            if authorized(self.headers.get("Authorization"), token):
                return True
            self.close_connection = True
            self._send(401, {"error": "unauthorized"}, WWW_Authenticate="Bearer",
                       Connection="close")
            return False

        def do_GET(self) -> None:                                         # noqa: N802
            path = self._path()
            if path == HEALTH_PATH:
                # The process is up. Says nothing about any tool or what stands behind it: it
                # is the one route that needs no token.
                self._send(200, {"status": "ok"})
            elif path == MCP_PATH:
                if self._guard():
                    # No SSE stream to open: this server only ever answers a POST.
                    self._send(405, {"error": "method not allowed"}, Allow="POST")
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self) -> None:                                        # noqa: N802
            if self._path() != MCP_PATH:
                self.close_connection = True
                self._send(404, {"error": "not found"}, Connection="close")
                return
            if not self._guard():                 # BEFORE the body is read
                return
            try:
                length = int(self.headers.get("Content-Length") or "")
            except ValueError:
                self.close_connection = True
                self._send(411, {"error": "Content-Length is required"}, Connection="close")
                return
            if not 0 < length <= MAX_BODY_BYTES:
                self.close_connection = True
                self._send(413, {"error": "body too large or empty"}, Connection="close")
                return
            try:
                msg = json.loads(self.rfile.read(length))
            except ValueError:
                self._send(400, {"jsonrpc": "2.0", "id": None,
                                 "error": {"code": -32700, "message": "parse error"}})
                return
            if not isinstance(msg, dict):
                self._send(400, {"jsonrpc": "2.0", "id": None,
                                 "error": {"code": -32600,
                                           "message": "one JSON-RPC message per request"}})
                return
            with lock:
                response = handle(tools, msg)
            if response is None:
                self._send(202)                   # a notification: accepted, nothing to say
            else:
                self._send(200, response)

        def _refuse_method(self) -> None:
            if self._path() == MCP_PATH and not self._guard():
                return
            self.close_connection = True
            self._send(405, {"error": "method not allowed"}, Allow="POST", Connection="close")

        do_PUT = do_DELETE = do_PATCH = _refuse_method                    # noqa: N815

        def log_message(self, format, *args) -> None:                     # noqa: A002
            """Deliberately NOT the default, and never a header: method, path without its
            query, status and where the call came from. The forwarded address is logged
            because whether the ingress passes the real one decides if an allow-list is
            possible."""
            status = args[1] if len(args) > 1 else "-"
            logger.info("%s %s %s from %s (forwarded-for %s)",
                        getattr(self, "command", "-"),
                        self._path() if getattr(self, "path", None) else "-", status,
                        self.client_address[0], self.headers.get("X-Forwarded-For", "-")
                        if getattr(self, "headers", None) else "-")

    server = http.server.ThreadingHTTPServer(address, Handler)
    server.daemon_threads = True
    return server


def _address(text: str) -> tuple[str, int]:
    host, sep, port = text.rpartition(":")
    if not sep or not host or not port.isdigit():
        raise argparse.ArgumentTypeError("expected HOST:PORT, e.g. 0.0.0.0:8080")
    return host, int(port)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="reconciler-agent-tools",
        description="The agent-tools MCP server. stdio by default.")
    parser.add_argument("--http", metavar="HOST:PORT", type=_address,
                        help=f"serve MCP over HTTP on this address (needs {ENV_TOKEN})")
    options = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO if options.http else logging.WARNING,
                        stream=sys.stderr, format="%(asctime)s %(name)s %(message)s")
    # Registers every service's tools. A duplicate name raises here, and that is meant to stop
    # the process: which of two tools the agent would get is not something to leave to chance.
    importlib.import_module(ENTRYPOINT)
    tools = registry_module.DEFAULT

    if not options.http:
        serve(tools)
        return 0
    try:
        server = http_server(options.http, tools, os.environ.get(ENV_TOKEN))
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"{exc}\n")
        return 2
    logger.info("serving %d tool(s) on %s:%d: %s", len(tools.names()), *options.http,
                ", ".join(tools.names()))
    with server:
        server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
