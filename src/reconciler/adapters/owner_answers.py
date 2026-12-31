"""The `owner_answers` table (migrations/002) — read by the reconciler, appended to by the tools.

Two classes, split the way `adapters.mysql` splits its readers from `MysqlWriter`: the
reconciler is handed `MysqlOwnerAnswers` and cannot write an answer with it; the agent-tools
service is handed `MysqlOwnerAnswerLog`, which can append one and can do nothing else to the
table. There is no UPDATE and no DELETE in this module, and the tools' MySQL user could not run
one: it holds SELECT and INSERT and nothing more.

**Those two privileges are on the whole database, not on this table** — DreamHost grants per
database. So the database does NOT stop that user inserting a row into `milestones` or `cycles`
(it cannot change or remove an existing one). This module is what stops it: its one INSERT
names `owner_answers`, and `tests/test_mysql_migrate.py` fails if a second write appears here.

What the rows mean is `reconciler.owner_answers`; this is only how they travel.
"""

from __future__ import annotations

import logging
from decimal import Decimal

from reconciler.adapters.mysql import _MILESTONES_SQL, _Reader
from reconciler.core import Milestone
from reconciler.owner_answers import Answer

logger = logging.getLogger("reconciler.adapters.owner_answers")

_ANSWERS_SQL = """
    SELECT id, cycle_key, kind, recorded_at, description, amount, withdraws
      FROM owner_answers
     WHERE cycle_key = %(cycle_key)s
     ORDER BY id
"""

# A plain INSERT, deliberately not the upsert every statement in `adapters.mysql` is: there is
# no key to collide on, and an answer recorded twice is two rows, which is what happened.
_ADD_ANSWER_SQL = """
    INSERT INTO owner_answers (cycle_key, kind, recorded_at, description, amount, withdraws)
    VALUES (%(cycle_key)s, %(kind)s, %(recorded_at)s, %(description)s, %(amount)s,
            %(withdraws)s)
"""


# The cycles of one process that none of the given stages has been recorded for — "not finished
# with the owner, and not voided". One query, so reading the open invoices does not cost a
# connection per cycle the process has ever had.
_UNFINISHED_SQL = """
    SELECT cycle_key
      FROM cycles
     WHERE process = %(process)s
       AND NOT EXISTS (SELECT 1 FROM milestones
                        WHERE milestones.cycle_key = cycles.cycle_key
                          AND milestones.stage IN %(stages)s)
     ORDER BY opened_at
"""


class MysqlOwnerAnswers(_Reader):
    """The answers recorded for one cycle, oldest first."""

    def answers(self, cycle_key: str) -> list[Answer]:
        return [
            Answer(id=int(row_id), cycle_key=key, kind=kind, recorded_at=int(recorded_at),
                   description=description,
                   amount=None if amount is None else Decimal(str(amount)),
                   withdraws=None if withdraws is None else int(withdraws))
            for row_id, key, kind, recorded_at, description, amount, withdraws
            in self._query(_ANSWERS_SQL, {"cycle_key": cycle_key})
        ]


class MysqlOwnerAnswerLog(MysqlOwnerAnswers):
    """Reads, and appends. The agent-tools service's half."""

    def add(self, *, cycle_key: str, kind: str, recorded_at: int,
            description: str | None = None, amount: Decimal | None = None,
            withdraws: int | None = None) -> Answer:
        import pymysql      # lazily, for the reason given in `adapters.mysql._Reader._query`

        connection = pymysql.connect(**self._args)
        try:
            with connection.cursor() as cur:
                cur.execute(_ADD_ANSWER_SQL, {
                    "cycle_key": cycle_key, "kind": kind, "recorded_at": int(recorded_at),
                    "description": description,
                    # As text: the driver must never see a float on its way to a DECIMAL.
                    "amount": None if amount is None else str(amount),
                    "withdraws": withdraws})
                row_id = int(cur.lastrowid)
            connection.commit()
        finally:
            connection.close()
        logger.info("recorded %s for %s (answer %d)", kind, cycle_key, row_id)
        return Answer(id=row_id, cycle_key=cycle_key, kind=kind, recorded_at=int(recorded_at),
                      description=description, amount=amount, withdraws=withdraws)


class MysqlInvoiceDesk(MysqlOwnerAnswerLog):
    """Everything the invoice tools need of the store, and all of it: read which cycles are
    unfinished, read one cycle's milestones, read and append its answers.

    Its own small reader rather than `MysqlMilestones`, which wants a loaded process definition
    — the tools pod has no reason to parse one.
    """

    def unfinished(self, process: str, finished_by: tuple[str, ...]) -> list[str]:
        rows = self._query(_UNFINISHED_SQL, {"process": process, "stages": tuple(finished_by)})
        return [cycle_key for (cycle_key,) in rows]

    def milestones(self, cycle_key: str) -> dict[str, Milestone]:
        return {
            stage: Milestone(stage=stage, timestamp=int(occurred_at),
                             payload=self._json(payload))
            for stage, occurred_at, payload
            in self._query(_MILESTONES_SQL, {"cycle_key": cycle_key})
        }
