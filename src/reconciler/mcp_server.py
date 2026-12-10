"""Read this tier's recorded state over MCP — the agent's eyes on a running process.

ADR 0012's second amendment makes the agent a **counterparty**, not a parser: the owner asks
"why 21 days?" or "what is invoice 12 waiting on?", and a parser can never answer either. Those
are questions about recorded milestones, so the agent needs a way to read them.

**This replaces a fixture.** The fit test (2026-12-09) proved the shape with a hand-written
server whose state was a Python dict — real figures, read out once, frozen. It answered
fluently and went stale the same day: it still said `waiting_on: invoice_approved` after the
owner had approved. A confident wrong answer is worse than an error, which is the whole reason
this module exists.

**Read-only by construction, three ways.**

1. It imports `MysqlMilestones` and never `MysqlWriter`. `core.MilestoneStore` is the read half
   of "a run is a pure function of what is already recorded", and a milestone is written by
   POSTing it at the ingest gateway (`World.record`), never by a store port.
2. It exposes no write tool. Recording a conversation's outcome is a different port with a
   different hazard, and it is deliberately not here.
3. The DSN it is given should name a **read-only database user**. 1 and 2 are properties of this
   file, which an edit can undo; 3 is a property of the credential, which an edit here cannot
   touch. The role that deploys this says the same thing.

**Why it lives in this repo rather than beside the agent.** It reads the tier's schema, and the
schema is this package's. The aware-split project's standing warning is that every repo crossing
is a contract that "needs an owner and a drift check or it rots silently" — shipping the reader
as part of the same artifact means there is no crossing to drift.

The protocol is stdio JSON-RPC: `initialize`, `tools/list`, `tools/call`. No SDK, because the
dependency would buy nothing a sixty-line loop does not already do.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import pathlib
import sys

from reconciler.adapters.mysql import MysqlMilestones
from reconciler.core import Cycle, Milestone
from reconciler.definition import ProcessDefinition, load_definitions

logger = logging.getLogger("reconciler.mcp")

SERVER_NAME = "reconciler"
SERVER_VERSION = "1.0.0"
PROTOCOL_VERSION = "2025-06-18"


def _iso(epoch: int | None) -> str | None:
    """Epoch seconds as UTC ISO-8601. The store keeps ints; a model reads a date better."""
    if epoch is None:
        return None
    return datetime.datetime.fromtimestamp(int(epoch), datetime.UTC).isoformat(timespec="seconds")


def stage_report(definition: ProcessDefinition,
                 milestones: dict[str, Milestone]) -> dict:
    """Split a definition's stages into recorded / ready / blocked, against what is recorded.

    **This is derived, not guessed, and the distinction is the point of the module.**
    `ProcessDefinition._stages_form_an_ordered_dag` validates that every `after` names an
    EARLIER stage, so `definition.stages` is already a topological order and a single pass is a
    valid walk — the same property that lets `core.reconcile` scan linearly. There are no
    conditional stages, so "every dependency recorded and itself unrecorded" is exactly the set
    the reconciler would consider on its next pass.

    What it still does NOT claim: that a ready `act` will succeed, or that a ready `await` will
    find its signal. `waiting_on` below therefore names the stages a pass would LOOK at, not an
    outcome. Reporting more than that would be the fixture's sin in a new costume.
    """
    recorded = {s.name for s in definition.stages if s.name in milestones}
    ready, blocked = [], []
    for stage in definition.stages:
        if stage.name in recorded:
            continue
        missing = [dep for dep in stage.after if dep not in recorded]
        (blocked if missing else ready).append(
            {"stage": stage.name, "kind": stage.kind}
            | ({"blocked_by": missing} if missing else {})
        )
    return {
        "recorded": [
            {"stage": s.name, "kind": s.kind, "at": _iso(milestones[s.name].timestamp)}
            for s in definition.stages if s.name in recorded
        ],
        "waiting_on": ready,
        "blocked": blocked,
        "complete": not ready and not blocked,
    }


def cycle_view(definition: ProcessDefinition, cycle: Cycle,
               milestones: dict[str, Milestone]) -> dict:
    """Everything a conversation needs about one cycle, and nothing it does not."""
    report = stage_report(definition, milestones)
    return {
        "cycle_key": cycle.key,
        "process": cycle.process,
        "user_id": cycle.user_id,
        "opened_at": _iso(cycle.opened_at),
        # Whatever `cycle_opened` carried — the worked period, the day rate, the currency.
        # Passed through rather than modelled: the definition decides what a cycle context
        # holds, and a reader that re-declared those fields would need editing for process #2.
        "context": cycle.context,
        **report,
        # The payloads are where the numbers live (lines, totals, message ids). Included whole
        # for the stages that have them, because "why is it 21 days?" is answered by the
        # `computed_lines` payload and by nothing else.
        "milestone_payloads": {
            name: m.payload for name, m in sorted(milestones.items()) if m.payload
        },
    }


def summary_view(definition: ProcessDefinition, cycle: Cycle,
                 milestones: dict[str, Milestone]) -> dict:
    """One line per cycle for the list tool — enough to choose which one to ask about."""
    report = stage_report(definition, milestones)
    last = max(milestones.values(), key=lambda m: m.timestamp, default=None)
    return {
        "cycle_key": cycle.key,
        "process": cycle.process,
        "opened_at": _iso(cycle.opened_at),
        "last_recorded": {"stage": last.stage, "at": _iso(last.timestamp)} if last else None,
        "waiting_on": [r["stage"] for r in report["waiting_on"]],
        "complete": report["complete"],
    }


LIST_TOOL = {
    "name": "list_cycles",
    "description": (
        "List the recorded cycles of a process — their keys, when they opened, the last "
        "milestone recorded and what each is waiting on. Call this to find a cycle_key before "
        "asking about one, or to answer 'is anything outstanding?'. Returns live state read "
        "from the reconciler's store at call time."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "process": {"type": "string",
                        "description": "Process name, e.g. dreamhost_invoice. Omit for all."},
            "include_complete": {"type": "boolean",
                                 "description": "Include cycles with every stage recorded "
                                                "(default false)."},
        },
        "additionalProperties": False,
    },
}

GET_TOOL = {
    # `get_cycle_state`, NOT `get_cycle`, and the name is load-bearing rather than cosmetic.
    # The fit-test fixture called it `get_cycle_state`, and the agent's persistent memory
    # outlived the fixture: after this server replaced it, every detail lookup failed with
    # "'mcp__reconciler__get_cycle_state' is not a known tool name" while `list_cycles` — a name
    # it had never learned and therefore looked up — worked fine. The owner saw "The detail
    # lookup is unavailable to me right now".
    #
    # The same reasoning that kept the SERVER name stable applies one level down, and was missed:
    # memory that survives restarts is the feature (fit-test criterion 4), so a renamed tool is a
    # breaking change to something that remembers. Rename a tool only with a reason worth a
    # broken session.
    "name": "get_cycle_state",
    "description": (
        "Read one cycle in full: its context (worked period, day rate, currency), every "
        "milestone with its timestamp and payload, which stages are recorded, which the next "
        "pass would look at, and which are still blocked. Call this before answering any "
        "question about why a figure is what it is — the numbers are in the milestone payloads. "
        "Never answer from memory or from an earlier conversation: cycles move between sessions."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {"cycle_key": {"type": "string"}},
        "required": ["cycle_key"],
        "additionalProperties": False,
    },
}

TOOLS = [LIST_TOOL, GET_TOOL]


class Reader:
    """The two tools, over a `core.MilestoneStore` and the loaded definitions.

    Takes the store rather than building one so the views can be tested without a database —
    and so the only place a DSN is read stays `main`.
    """

    def __init__(self, store, definitions: list[ProcessDefinition]):
        self._store = store
        self._definitions = {d.name: d for d in definitions}

    def _definitions_for(self, process: str | None) -> list[ProcessDefinition]:
        if process is None:
            return list(self._definitions.values())
        found = self._definitions.get(process)
        return [found] if found else []

    def list_cycles(self, process: str | None = None,
                    include_complete: bool = False) -> dict:
        wanted = self._definitions_for(process)
        if process is not None and not wanted:
            return {"error": "no such process: %s" % process,
                    "known": sorted(self._definitions)}
        out = []
        for definition in wanted:
            for cycle in self._store.cycles(definition):
                view = summary_view(definition, cycle,
                                    self._store.milestones(definition, cycle))
                if view["complete"] and not include_complete:
                    continue
                out.append(view)
        out.sort(key=lambda v: v["cycle_key"])
        return {"cycles": out, "count": len(out),
                "note": ("complete cycles omitted; pass include_complete to see them"
                         if not include_complete else None)}

    def get_cycle(self, cycle_key: str) -> dict:
        for definition in self._definitions.values():
            for cycle in self._store.cycles(definition):
                if cycle.key == cycle_key:
                    return cycle_view(definition, cycle,
                                      self._store.milestones(definition, cycle))
        return {"error": "no such cycle: %s" % cycle_key}

    def call(self, name: str, args: dict) -> dict:
        if name == LIST_TOOL["name"]:
            return self.list_cycles(process=args.get("process"),
                                    include_complete=bool(args.get("include_complete")))
        if name == GET_TOOL["name"]:
            key = args.get("cycle_key")
            if not key:
                return {"error": "cycle_key is required"}
            return self.get_cycle(key)
        raise KeyError(name)


def _reply(msg_id, result) -> None:
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg_id, "result": result}) + "\n")
    sys.stdout.flush()


def serve(reader: Reader, stdin=None) -> None:
    """The stdio JSON-RPC loop. Separated from `main` so a test can drive it over a pipe."""
    for line in (stdin if stdin is not None else sys.stdin):
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        method, msg_id = msg.get("method"), msg.get("id")

        if method == "initialize":
            _reply(msg_id, {
                "protocolVersion": msg.get("params", {}).get("protocolVersion",
                                                             PROTOCOL_VERSION),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION}})
        elif method == "tools/list":
            _reply(msg_id, {"tools": TOOLS})
        elif method == "tools/call":
            params = msg.get("params", {})
            name, args = params.get("name"), params.get("arguments") or {}
            try:
                result = reader.call(name, args)
            except KeyError:
                _reply(msg_id, {"content": [{"type": "text", "text": "no such tool: %s" % name}],
                                "isError": True})
                continue
            except Exception as exc:                                      # noqa: BLE001
                # A failed read is an answer ("I could not reach the store"), not a crash: the
                # gateway would otherwise drop the whole session over one bad query.
                logger.warning("tool %s failed: %s", name, exc)
                _reply(msg_id, {"content": [{"type": "text",
                                             "text": "read failed: %s" % exc}],
                                "isError": True})
                continue
            _reply(msg_id, {"content": [{"type": "text",
                                         "text": json.dumps(result, indent=2, default=str)}]})
        elif msg_id is not None:
            _reply(msg_id, {})


def main(argv=None) -> int:
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    dsn = os.environ.get("RECONCILER_MYSQL_DSN") or ""
    if not dsn:
        sys.stderr.write("RECONCILER_MYSQL_DSN is not set\n")
        return 2
    ssl_ca = os.environ.get("MYSQL_SSL_CA") or None
    processes_dir = os.environ.get("RECONCILER_PROCESSES_DIR")
    definitions = load_definitions(
        pathlib.Path(processes_dir) if processes_dir else _default_processes_dir())
    serve(Reader(MysqlMilestones(dsn, ssl_ca=ssl_ca), definitions))
    return 0


def _default_processes_dir() -> pathlib.Path:
    from reconciler.app import DEFAULT_PROCESSES_DIR
    return DEFAULT_PROCESSES_DIR


if __name__ == "__main__":
    raise SystemExit(main())
