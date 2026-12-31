"""The owner's answers: what a list of rows means, and how the rows travel to and from MySQL.

The rule (`reconciler.owner_answers`) is read by both sides — the tools, to show where an
invoice stands, and the reconciler, to collect the lines an approval closed with — so it is
pinned on its own here, apart from either.
"""

import pathlib
import sys
import types
from decimal import Decimal

import pytest

from reconciler import app
from reconciler.adapters.owner_answers import (
    MysqlInvoiceDesk,
    MysqlOwnerAnswerLog,
    MysqlOwnerAnswers,
)
from reconciler.finder import OwnerAnswerFinder
from reconciler.money import Line
from reconciler.owner_answers import (
    KINDS,
    Answer,
    first,
    format_lines,
    format_money,
    standing_lines,
)

CA = str(pathlib.Path(__file__).resolve().parent / "fixtures" / "mysql-auto-generated-ca.pem")
DSN = f"mysql://tools:pw@mysql.example.com:3306/rods_reconciler?ssl_ca={CA}"
KEY = "dh_invoice_2027_001"


def _row(row_id, kind, **fields):
    return Answer(id=row_id, cycle_key=KEY, kind=kind, recorded_at=1000 + row_id, **fields)


def _added(row_id, description="Train", amount="45.20"):
    return _row(row_id, "line_added", description=description, amount=Decimal(amount))


# --- the rule -----------------------------------------------------------------------------------

def test_the_four_kinds_are_the_ones_the_migration_names():
    migration = (pathlib.Path(__file__).resolve().parents[1]
                 / "migrations" / "002_owner_answers.sql").read_text()
    assert all(f"`{kind}`" in migration for kind in KINDS) and len(KINDS) == 4


def test_standing_lines_are_the_added_ones_not_withdrawn_in_order():
    rows = [_added(1, "Train"), _added(2, "Hotel"), _row(3, "line_withdrawn", withdraws=1),
            _added(4, "Bonus")]
    assert [a.description for a in standing_lines(rows)] == ["Hotel", "Bonus"]


def test_order_is_by_id_whatever_order_the_rows_arrive_in():
    rows = [_added(4, "Bonus"), _row(3, "line_withdrawn", withdraws=1), _added(1, "Train")]
    assert [a.id for a in standing_lines(rows)] == [4]


def test_until_reads_only_what_was_recorded_before_that_answer():
    approval = _row(3, "figures_approved")
    rows = [_added(1, "Train"), _added(2, "Hotel"), approval,
            _row(4, "line_withdrawn", withdraws=1), _added(5, "Late")]
    assert [a.description for a in standing_lines(rows, until=approval)] == ["Train", "Hotel"]
    assert [a.description for a in standing_lines(rows)] == ["Hotel", "Late"]


def test_a_withdrawal_naming_nothing_real_changes_nothing():
    assert [a.id for a in standing_lines([_added(1), _row(2, "line_withdrawn", withdraws=9)])] \
        == [1]


def test_first_is_the_earliest_of_its_kind_or_none():
    rows = [_row(5, "figures_approved"), _row(2, "figures_approved"), _added(1)]
    assert first(rows, "figures_approved").id == 2
    assert first(rows, "pdf_approved") is None


@pytest.mark.parametrize("amount, shown", [
    ("16128", "USD 16,128.00"), ("45.2", "USD 45.20"), (Decimal("-120"), "USD -120.00"),
    ("0", "USD 0.00"), ("1234567.891", "USD 1,234,567.89"),
])
def test_money_is_shown_one_way_everywhere(amount, shown):
    assert format_money(amount, "USD") == shown


def test_lines_are_one_per_row_and_never_an_empty_string():
    lines = [Line("Consulting", Decimal("18032"), "worked_days"),
             Line("Train", Decimal("45.2"), "manual")]
    assert format_lines(lines, "USD") == "Consulting: USD 18,032.00\nTrain: USD 45.20"
    assert format_lines([], "USD") == "(no lines)"
    assert format_lines([], "USD", empty="(nothing computed)") == "(nothing computed)"


# --- the adapter --------------------------------------------------------------------------------

def test_answers_come_back_typed_whatever_the_driver_returns():
    reader = MysqlOwnerAnswers(DSN)
    asked = []
    reader._query = lambda sql, params: asked.append(params) or [      # noqa: SLF001
        (1, KEY, "line_added", 1001, "Train", Decimal("45.20"), None),
        (2, KEY, "line_withdrawn", 1002, None, None, 1),
        (3, KEY, "figures_approved", 1003, None, None, None)]

    rows = reader.answers(KEY)
    assert asked == [{"cycle_key": KEY}]
    assert rows[0] == Answer(1, KEY, "line_added", 1001, "Train", Decimal("45.20"), None)
    assert rows[1].withdraws == 1 and rows[1].amount is None
    assert [r.kind for r in rows] == ["line_added", "line_withdrawn", "figures_approved"]


def test_the_reader_the_reconciler_holds_cannot_append():
    assert not hasattr(MysqlOwnerAnswers(DSN), "add")
    assert hasattr(MysqlOwnerAnswerLog(DSN), "add")


class _FakeConnection:
    def __init__(self):
        self.executed, self.committed, self.closed = [], False, False

    def cursor(self):
        connection = self

        class Cursor:
            lastrowid = 41

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, params):
                connection.executed.append((sql, params))

        return Cursor()

    def commit(self):
        self.committed = True

    def close(self):
        self.closed = True


def test_appending_is_one_insert_with_the_amount_as_text(monkeypatch):
    connection = _FakeConnection()
    monkeypatch.setitem(sys.modules, "pymysql",
                        types.SimpleNamespace(connect=lambda **kwargs: connection))

    row = MysqlOwnerAnswerLog(DSN).add(cycle_key=KEY, kind="line_added", recorded_at=5000,
                                       description="Train", amount=Decimal("45.20"))

    ((sql, params),) = connection.executed
    assert sql.strip().startswith("INSERT INTO owner_answers")
    assert params == {"cycle_key": KEY, "kind": "line_added", "recorded_at": 5000,
                      "description": "Train", "amount": "45.20", "withdraws": None}
    assert connection.committed and connection.closed
    assert row == Answer(41, KEY, "line_added", 5000, "Train", Decimal("45.20"), None)


def test_the_desk_asks_for_unfinished_cycles_in_one_query():
    desk = MysqlInvoiceDesk(DSN)
    asked = []
    desk._query = lambda sql, params: asked.append((sql, params)) or [(KEY,)]   # noqa: SLF001

    assert desk.unfinished("dreamhost_invoice", ("invoice_approved", "cycle_voided")) == [KEY]
    ((sql, params),) = asked
    assert "NOT EXISTS" in sql and "FROM cycles" in sql
    assert params == {"process": "dreamhost_invoice",
                      "stages": ("invoice_approved", "cycle_voided")}


def test_the_desk_reads_a_cycles_milestones_by_key():
    desk = MysqlInvoiceDesk(DSN)
    desk._query = lambda sql, params: [                                # noqa: SLF001
        ("cycle_opened", 1000, '{"process": "dreamhost_invoice"}'),
        ("approval_requested", 1010, b'{"currency": "USD"}')]
    found = desk.milestones(KEY)
    assert found["approval_requested"].payload == {"currency": "USD"}
    assert found["cycle_opened"].timestamp == 1000


# --- wiring -------------------------------------------------------------------------------------

@pytest.fixture
def env(monkeypatch):
    for var in ("RECONCILER_STORE", "NEON_DATABASE_URL", "MYSQL_DATABASE_URL", "MYSQL_SSL_CA",
                "GMAIL_QUERY_URL", "LLM_RELAY_URL"):
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


def test_the_owner_answer_gate_is_wired_on_mysql_with_the_operators_dsn(env):
    env.setenv("RECONCILER_STORE", "mysql")
    env.setenv("MYSQL_DATABASE_URL", "mysql://rods_reconciler:pw@mysql.example.com/rods_reconciler")
    env.setenv("MYSQL_SSL_CA", CA)
    built = app.finders()
    assert isinstance(built["owner_answer"], OwnerAnswerFinder)
    # No Gmail relay configured: the mail finders are absent, and the gate does not need them.
    assert set(built) == {"owner_answer"}


def test_without_the_mysql_store_the_gate_is_absent_so_a_cycle_stops_loudly(env):
    """The answers live in MySQL and nowhere else. Absent, `world.find` raises
    `NotYetImplemented` naming the source — never a gate that silently waits forever."""
    assert app.finders() == {}
    env.setenv("RECONCILER_STORE", "mysql")
    assert app.finders() == {}
