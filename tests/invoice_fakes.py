"""An in-memory stand-in for the store the invoice tools and the owner-answer gate read.

One object plays both `agent_tools.invoice.InvoiceStore` and `finder.AnswerStore`, so a test
can run the reconciler and the tools against the same recorded state — which is the whole
point of the design: they meet in the store and nowhere else.
"""

from reconciler.core import Cycle, Milestone
from reconciler.definition import GENESIS_STAGE
from reconciler.owner_answers import Answer

PROCESS = "dreamhost_invoice"


class FakeDesk:
    def __init__(self):
        self.cycles: dict[str, dict[str, Milestone]] = {}
        self.rows: list[Answer] = []

    # --- arranging ----------------------------------------------------------------------------

    def open_cycle(self, cycle: Cycle) -> None:
        """As `MysqlWriter.put_cycle` stores it: the genesis body carries the context."""
        self.cycles[cycle.key] = {GENESIS_STAGE: Milestone(GENESIS_STAGE, cycle.opened_at, {
            "process": cycle.process, "cycle_key": cycle.key, "user_id": cycle.user_id,
            **cycle.context})}

    def put(self, cycle_key: str, stage: str, payload: dict | None = None, ts: int = 2000):
        self.cycles[cycle_key][stage] = Milestone(stage, ts, payload or {})

    # --- the ports ----------------------------------------------------------------------------

    def unfinished(self, process, finished_by):
        return [key for key, recorded in self.cycles.items()
                if recorded[GENESIS_STAGE].payload.get("process") == process
                and not any(stage in recorded for stage in finished_by)]

    def milestones(self, cycle_key):
        return dict(self.cycles.get(cycle_key, {}))

    def answers(self, cycle_key):
        return [row for row in self.rows if row.cycle_key == cycle_key]

    def add(self, *, cycle_key, kind, recorded_at, description=None, amount=None,
            withdraws=None):
        row = Answer(id=len(self.rows) + 1, cycle_key=cycle_key, kind=kind,
                     recorded_at=recorded_at, description=description, amount=amount,
                     withdraws=withdraws)
        self.rows.append(row)
        return row


class DeskSink:
    """A milestone sink that records into the desk, so the tools see what a pass recorded."""

    def __init__(self, desk: FakeDesk, downstream):
        self._desk, self._downstream = desk, downstream

    def record(self, cycle, stage, payload):
        milestone = self._downstream.record(cycle, stage, payload)
        self._desk.cycles[cycle.key][stage] = milestone
        return milestone
