"""The invoice's agent tools — how the owner's answers in the invoice topic get recorded.

Since 2026-12-31 the DreamHost invoice asks its two questions in its own Telegram topic: are
these figures right, and is this PDF right. The first message of each is a fixed template the
reconciler posts (`actions/notify.py`). Everything after it is the agent's: the owner answers
in free text — "add the train, 45.20", a bonus, "yes" — and the agent turns that into calls
to the five tools here. No keyword and no format is parsed anywhere; reading the owner is the
agent's job, and committing what it read is a tool call with typed arguments.

**What the tools write is one row per answer, in `owner_answers`** (migrations/002): a line
added, a line withdrawn, the figures approved, the PDF approved. Append-only — nothing is
updated or deleted, a correction is a new row. **The agent never writes a milestone:** the
reconciler finds the recorded approval on its next pass and records the stage itself
(`finder.OwnerAnswerFinder`).

**That last rule is held by this code, not by the database.** The service has its own MySQL
user with SELECT and INSERT and no UPDATE or DELETE — but DreamHost grants per database, so
the INSERT covers `milestones` too. The user cannot alter a recorded milestone; it could insert
one that is not recorded yet. No tool here does, and the adapter's only INSERT is into
`owner_answers`.

**It fails closed, and every refusal is an error the agent relays.** One token opens every tool
on the service, so what that token is worth here is exactly this:

1. every write names a `cycle_key`, and is refused unless THAT cycle is waiting at THAT gate —
   a line can be added or withdrawn only while the figures are waiting to be approved, the
   figures approved only then, the PDF approved only while the PDF is. An unknown cycle, a
   voided one, one already approved, one not asked about yet: all refused, saying which;
2. an amount goes through `money.parse_amount`, the same parser the rest of the tier uses, so
   `1,234` is refused as ambiguous rather than guessed; zero, a third decimal place and
   anything that is not a number are refused too;
3. computed lines cannot be changed. Only a line the owner added can be withdrawn, by the id
   the tools gave it, once;
4. an invoice with no lines at all cannot be approved.

**Amounts come back formatted.** Add and withdraw return the updated lines and subtotal as
strings for the agent to show as they are — an amount the system computed is never composed by
the agent (owner, 2026-12-28).

**Its credential is resolved ON CALL.** A missing `AGENT_TOOLS_MYSQL_DATABASE_URL` is an
`Unavailable` error from these tools, naming the variable — never a server that will not start,
which would take the cleaning tools down with it.
"""

from __future__ import annotations

import logging
import os
import re
import time
from decimal import Decimal
from typing import Protocol

from reconciler.agent_tools.registry import Refusal, Unavailable, register_tool
from reconciler.core import Milestone
from reconciler.definition import GENESIS_STAGE, VOID_STAGE
from reconciler.money import Line, lines_from, parse_amount
from reconciler.owner_answers import (
    FIGURES_APPROVED,
    LINE_ADDED,
    LINE_WITHDRAWN,
    PDF_APPROVED,
    Answer,
    first,
    format_lines,
    format_money,
    standing_lines,
    subtotal,
)

logger = logging.getLogger("reconciler.agent_tools.invoice")

PROCESS = "dreamhost_invoice"

# The process's own stage names (processes/dreamhost_invoice.yml). A test checks each against
# the shipped definition, so a renamed stage fails there and not as a gate nobody can pass.
FIGURES_ASKED = "approval_requested"
FIGURES_GATE = "data_approved"
TOTAL_STAGE = "total_computed"
PDF_ASKED = "invoice_emailed"
PDF_GATE = "invoice_approved"

ENV_DSN = "AGENT_TOOLS_MYSQL_DATABASE_URL"
ENV_CA = "MYSQL_SSL_CA"

WAITING_FIGURES = "figures"
WAITING_PDF = "pdf"

CYCLE_KEY_PATTERN = r"^[A-Za-z0-9_]{1,64}$"
MAX_DESCRIPTION_LENGTH = 200
# What `DECIMAL(14,2)` holds.
MAX_AMOUNT = Decimal("999999999999.99")
LINE_BREAKS = "\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"
DEFAULT_CURRENCY = "USD"

_NOT_CLEANING = (
    "This is the DreamHost invoice only. Cleaning hours and the cleaner's pay have nothing to "
    "do with it: they have their own tools (get_cleaning_timesheet and the like) and never go "
    "on an invoice.")

_CYCLE_KEY_SCHEMA = {
    "type": "string", "pattern": CYCLE_KEY_PATTERN,
    "description": "The invoice's cycle_key exactly as get_open_invoices or the invoice "
                   "message shows it, e.g. dh_invoice_2027_001."}

GET_TOOL = {
    "name": "get_open_invoices",
    "description": (
        "Read the DreamHost invoices that are waiting for the owner right now: for each one its "
        "cycle_key, what it is waiting for (the figures to be approved, or the PDF), the "
        "computed lines, the lines the owner has added so far, the subtotal, and the PDF link "
        "when there is one. Call this FIRST whenever the owner says anything about an invoice "
        "— an expense, a bonus, a correction, a yes — even if nobody asked in this "
        "conversation: the question was posted by the system and may not be in what you can "
        "see, and you do not remember earlier conversations. Never answer from memory. "
        "Show the lines and amounts exactly as returned; never work out, round or restate an "
        "amount yourself. If more than one invoice is open and the owner did not say which one "
        "they mean, ASK which — never guess. " + _NOT_CLEANING
    ),
    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
}

ADD_TOOL = {
    "name": "add_invoice_line",
    "description": (
        "Add ONE line (an expense, a bonus, a deduction) to a DreamHost invoice whose figures "
        "are waiting to be approved. Call get_open_invoices first, in this conversation. "
        "`cycle_key` is the invoice; if two are open and the owner did not say which, ASK. "
        "`description` is a few words for the line as it will print on the invoice. `amount` is "
        "the number the owner gave, in the invoice's currency — never invent, estimate or "
        "convert one, and if the owner gave no amount, ASK for it. Write it with a decimal "
        "point and no thousands separator (1234.50); a negative amount is a deduction. "
        "One call per line. The answer is the updated list of lines and the new subtotal: show "
        "them to the owner as returned and ask whether to add anything else or approve. "
        "Adding a line does NOT approve anything. The tool refuses an invoice that is not "
        "waiting for its figures to be approved and an amount it cannot read; a refusal comes "
        "back as an error — tell the owner what it said. " + _NOT_CLEANING
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "cycle_key": _CYCLE_KEY_SCHEMA,
            "description": {"type": "string", "minLength": 1,
                            "maxLength": MAX_DESCRIPTION_LENGTH,
                            "description": "The line as it prints on the invoice, one line."},
            "amount": {"type": ["number", "string"],
                       "description": "The amount the owner gave, e.g. 45.20. Negative for a "
                                      "deduction."},
        },
        "required": ["cycle_key", "description", "amount"],
        "additionalProperties": False,
    },
}

WITHDRAW_TOOL = {
    "name": "withdraw_invoice_line",
    "description": (
        "Take back ONE line the owner added to a DreamHost invoice, while its figures are still "
        "waiting to be approved — when the owner says a line was wrong or should not be there. "
        "`line_id` is the id get_open_invoices or add_invoice_line showed for that line. To "
        "correct an amount, withdraw the line and add it again with the right one. Computed "
        "lines (the worked days) have no id and cannot be changed here: if one is wrong, tell "
        "the owner the invoice has to be voided and re-run. The answer is the updated list of "
        "lines and subtotal: show them as returned. A refusal comes back as an error — tell "
        "the owner what it said. " + _NOT_CLEANING
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "cycle_key": _CYCLE_KEY_SCHEMA,
            "line_id": {"type": "integer", "minimum": 1,
                        "description": "The id of the added line to take back."},
        },
        "required": ["cycle_key", "line_id"],
        "additionalProperties": False,
    },
}

APPROVE_FIGURES_TOOL = {
    "name": "approve_invoice_figures",
    "description": (
        "Record that the owner approved the FIGURES of a DreamHost invoice: the lines and the "
        "subtotal are right and nothing more is to be added. Call this ONLY on a clear yes "
        "from the owner to the figures as they stand now — after get_open_invoices in this "
        "conversation, and after every line they asked for has been added and shown back. A "
        "question, a maybe, a new expense, or a yes to something else is NOT an approval: add "
        "the line or ask. If two invoices are open and it is not clear which the yes is for, "
        "ASK. This cannot be taken back: after it, no line can be added or withdrawn, the PDF "
        "is rendered, and a mistake means voiding the invoice and re-running it. The PDF link "
        "arrives in this topic later, on the system's next pass — say so, do not invent one. "
        "A refusal comes back as an error — tell the owner what it said. " + _NOT_CLEANING
    ),
    "inputSchema": {
        "type": "object",
        "properties": {"cycle_key": _CYCLE_KEY_SCHEMA},
        "required": ["cycle_key"],
        "additionalProperties": False,
    },
}

APPROVE_PDF_TOOL = {
    "name": "approve_invoice_pdf",
    "description": (
        "Record that the owner approved the rendered PDF of a DreamHost invoice: they opened "
        "it, it is right, and they are submitting it. Call this ONLY on a clear yes from the "
        "owner to the PDF, after get_open_invoices in this conversation shows that invoice "
        "waiting for its PDF to be approved. It is a different approval from the figures: a "
        "yes given before the PDF link was posted is not this one. If the owner says the PDF "
        "is wrong, do NOT call this — nothing here can change a rendered invoice; tell them it "
        "has to be voided and re-run. If two invoices are open and it is not clear which the "
        "yes is for, ASK. This cannot be taken back. A refusal comes back as an error — tell "
        "the owner what it said. " + _NOT_CLEANING
    ),
    "inputSchema": {
        "type": "object",
        "properties": {"cycle_key": _CYCLE_KEY_SCHEMA},
        "required": ["cycle_key"],
        "additionalProperties": False,
    },
}

TOOLS = [GET_TOOL, ADD_TOOL, WITHDRAW_TOOL, APPROVE_FIGURES_TOOL, APPROVE_PDF_TOOL]


class InvoiceStore(Protocol):
    """What the tools need of the store. `adapters.owner_answers.MysqlInvoiceDesk` in the pod."""

    def unfinished(self, process: str, finished_by: tuple[str, ...]) -> list[str]: ...

    def milestones(self, cycle_key: str) -> dict[str, Milestone]: ...

    def answers(self, cycle_key: str) -> list[Answer]: ...

    def add(self, *, cycle_key: str, kind: str, recorded_at: int,
            description: str | None = None, amount: Decimal | None = None,
            withdraws: int | None = None) -> Answer: ...


class _Standing:
    """Where one cycle stands with the owner, read fresh from the store."""

    def __init__(self, cycle_key: str, milestones: dict[str, Milestone],
                 answers: list[Answer]):
        self.cycle_key = cycle_key
        self.milestones = milestones
        self.answers = answers

    @property
    def exists(self) -> bool:
        genesis = self.milestones.get(GENESIS_STAGE)
        return genesis is not None and genesis.payload.get("process", PROCESS) == PROCESS

    @property
    def waiting_for(self) -> str | None:
        """`figures`, `pdf`, or None when nothing is waiting on the owner.

        A recorded approval closes the gate HERE at once, although the reconciler records the
        stage only on its next pass: between the two, the owner has answered, and a second
        approval or a late line must be refused rather than land after the fact.
        """
        ms = self.milestones
        if not self.exists or VOID_STAGE in ms or FIGURES_ASKED not in ms:
            return None
        if FIGURES_GATE not in ms and first(self.answers, FIGURES_APPROVED) is None:
            return WAITING_FIGURES
        if (PDF_ASKED in ms and PDF_GATE not in ms
                and first(self.answers, PDF_APPROVED) is None):
            return WAITING_PDF
        return None

    def why_not(self) -> str:
        """In the owner's words, why this cycle is not waiting — for a refusal."""
        ms = self.milestones
        if not self.exists:
            return "there is no DreamHost invoice with that cycle_key"
        if VOID_STAGE in ms:
            return "that invoice was voided"
        if FIGURES_ASKED not in ms:
            return "its figures have not been posted yet"
        if PDF_GATE in ms or first(self.answers, PDF_APPROVED) is not None:
            return "its PDF is already approved; nothing is waiting on the owner"
        if PDF_ASKED in ms:
            return "it is waiting for its PDF to be approved"
        return ("its figures are already approved and the PDF has not been posted yet; it "
                "arrives on the system's next pass")

    @property
    def currency(self) -> str:
        for stage in (PDF_ASKED, TOTAL_STAGE, FIGURES_ASKED):
            found = self.milestones.get(stage)
            if found and found.payload.get("currency"):
                return found.payload["currency"]
        return DEFAULT_CURRENCY

    @property
    def period(self) -> str | None:
        period = self.milestones[GENESIS_STAGE].payload.get("worked_period")
        return f"{period['start']} to {period['end']}" if period else None

    def computed(self) -> list[Line]:
        """The lines the owner was shown — what was asked, off the asking stage's milestone."""
        asked = self.milestones[FIGURES_ASKED].payload
        return lines_from({"lines": asked.get("requested_lines") or []})

    def added(self) -> list[Answer]:
        return standing_lines(self.answers, until=first(self.answers, FIGURES_APPROVED))

    def figures(self) -> dict:
        """Computed and added lines, and their subtotal, formatted for the agent to show."""
        currency = self.currency
        computed, added = self.computed(), self.added()
        every = computed + [a.as_line() for a in added]
        return {
            "cycle_key": self.cycle_key,
            "computed_lines": format_lines(computed, currency, empty="(none)"),
            "added_lines": [{"line_id": a.id, "description": a.description,
                             "amount": format_money(a.amount, currency)} for a in added],
            "lines": format_lines(every, currency),
            "line_count": len(every),
            "subtotal": format_money(subtotal(every), currency),
        }


class Invoices:
    """The five tools, over an `InvoiceStore` port and a clock.

    Takes the port rather than building it, so every refusal is tested without a database —
    and so the only place a credential is read stays `from_env`.
    """

    def __init__(self, store: InvoiceStore, clock=None):
        self._store = store
        self._clock = clock or (lambda: int(time.time()))

    def _standing(self, cycle_key) -> _Standing:
        if not isinstance(cycle_key, str) or not re.match(CYCLE_KEY_PATTERN, cycle_key):
            raise Refusal("cycle_key is required: the invoice's key as get_open_invoices "
                          "shows it, e.g. dh_invoice_2027_001. Nothing recorded")
        return _Standing(cycle_key, self._store.milestones(cycle_key),
                         self._store.answers(cycle_key))

    def _waiting_at(self, cycle_key, gate: str, to_do: str) -> _Standing:
        """The cycle, read fresh immediately before a write — or a refusal saying why not."""
        standing = self._standing(cycle_key)
        if standing.waiting_for != gate:
            why = ("it is waiting for its figures to be approved"
                   if standing.waiting_for == WAITING_FIGURES else standing.why_not())
            raise Refusal(f"cannot {to_do} {cycle_key}: {why}. Nothing recorded")
        return standing

    # --- read ---------------------------------------------------------------------------------

    def open(self) -> dict:
        waiting, other = [], []
        for cycle_key in self._store.unfinished(PROCESS, (PDF_GATE, VOID_STAGE)):
            standing = _Standing(cycle_key, self._store.milestones(cycle_key),
                                 self._store.answers(cycle_key))
            gate = standing.waiting_for
            if gate is None:
                if FIGURES_ASKED in standing.milestones:
                    other.append({"cycle_key": cycle_key, "state": standing.why_not()})
                continue
            entry = {**standing.figures(), "period": standing.period or "no worked period",
                     "waiting_for": ("the figures to be approved" if gate == WAITING_FIGURES
                                     else "the PDF to be approved")}
            if gate == WAITING_PDF:
                asked = standing.milestones[PDF_ASKED].payload
                entry["total"] = format_money(asked["total"], standing.currency)
                entry["pdf_url"] = asked.get("pdf_url")
            waiting.append(entry)
        return {
            "open_invoices": waiting,
            "not_waiting_on_the_owner": other,
            "note": ("open_invoices = invoices waiting for the owner's answer now. While the "
                     "figures are waiting, lines can be added (add_invoice_line) or an added "
                     "line taken back (withdraw_invoice_line, by line_id), then the figures "
                     "approved (approve_invoice_figures). While the PDF is waiting it can only "
                     "be approved (approve_invoice_pdf). Amounts are already formatted: show "
                     "them as they are."),
        }

    # --- write --------------------------------------------------------------------------------

    def add_line(self, cycle_key, description, amount) -> dict:
        description = _description(description)
        value = _amount(amount)
        standing = self._waiting_at(cycle_key, WAITING_FIGURES, "add a line to")
        added = self._store.add(cycle_key=cycle_key, kind=LINE_ADDED,
                                recorded_at=self._clock(), description=description,
                                amount=value)
        standing.answers = [*standing.answers, added]
        return {"recorded": {"line_id": added.id, "description": description,
                             "amount": format_money(value, standing.currency)},
                **standing.figures(),
                "approved": False}

    def withdraw_line(self, cycle_key, line_id) -> dict:
        if isinstance(line_id, bool) or not isinstance(line_id, int) or line_id < 1:
            raise Refusal("line_id is required: the id of the added line, a whole number. "
                          "Nothing recorded")
        standing = self._waiting_at(cycle_key, WAITING_FIGURES, "withdraw a line from")
        if line_id not in {a.id for a in standing.added()}:
            taken_back = any(a.kind == LINE_WITHDRAWN and a.withdraws == line_id
                             for a in standing.answers)
            why = ("that line was already withdrawn" if taken_back else
                   "it has no added line with that id (computed lines cannot be changed "
                   "here)")
            raise Refusal(f"cannot withdraw line {line_id} from {cycle_key}: {why}. "
                          "Nothing recorded")
        row = self._store.add(cycle_key=cycle_key, kind=LINE_WITHDRAWN,
                              recorded_at=self._clock(), withdraws=line_id)
        standing.answers = [*standing.answers, row]
        return {"withdrawn": {"line_id": line_id}, **standing.figures(), "approved": False}

    def approve_figures(self, cycle_key) -> dict:
        standing = self._waiting_at(cycle_key, WAITING_FIGURES, "approve the figures of")
        figures = standing.figures()
        if not figures["line_count"]:
            raise Refusal(f"cannot approve the figures of {cycle_key}: the invoice has no "
                          "lines at all. Add at least one line first. Nothing recorded")
        self._store.add(cycle_key=cycle_key, kind=FIGURES_APPROVED, recorded_at=self._clock())
        logger.info("figures of %s approved (%s)", cycle_key, figures["subtotal"])
        return {"approved": "figures", **figures,
                "next": "The PDF is rendered and its link posted in this topic on the "
                        "system's next pass. No line can be added or withdrawn any more."}

    def approve_pdf(self, cycle_key) -> dict:
        standing = self._waiting_at(cycle_key, WAITING_PDF, "approve the PDF of")
        asked = standing.milestones[PDF_ASKED].payload
        self._store.add(cycle_key=cycle_key, kind=PDF_APPROVED, recorded_at=self._clock())
        logger.info("PDF of %s approved", cycle_key)
        return {"approved": "pdf", "cycle_key": cycle_key,
                "total": format_money(asked["total"], standing.currency),
                "next": "Recorded. The invoice now waits for DreamHost's payment mails; "
                        "nothing more is needed from the owner."}


def _description(value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise Refusal("description is required: a few words for the line. Nothing recorded")
    if any(ch in value for ch in LINE_BREAKS):
        raise Refusal("description must be one line, with no line breaks. Nothing recorded")
    value = value.strip()
    if len(value) > MAX_DESCRIPTION_LENGTH:
        raise Refusal(f"description must be at most {MAX_DESCRIPTION_LENGTH} characters, got "
                      f"{len(value)}. Nothing recorded")
    return value


def _amount(value) -> Decimal:
    """An exact amount, or a refusal. Never a guess, and never a float."""
    if value is None:
        raise Refusal("amount is required: the number the owner gave. Nothing recorded")
    try:
        amount = parse_amount(value)
    except ValueError as exc:      # includes `AmbiguousAmountError`: 1,234 is not guessed
        raise Refusal(f"{exc}. Nothing recorded") from None
    if not amount.is_finite():
        raise Refusal(f"not an amount: {value!r}. Nothing recorded")
    if amount == 0:
        raise Refusal("amount is zero; a line needs an amount. Nothing recorded")
    if amount != amount.quantize(Decimal("0.01")):
        raise Refusal(f"amount {value!r} has more than two decimal places. Nothing recorded")
    if abs(amount) > MAX_AMOUNT:
        raise Refusal(f"amount {value!r} is too large. Nothing recorded")
    return amount.quantize(Decimal("0.01"))


# --- configuration, resolved on call --------------------------------------------------------

def from_env(environ=None) -> Invoices:
    """The tools over the real store, or `Unavailable` naming what is missing.

    Never a secret's VALUE in the message: it goes to the agent, and from there to a chat. The
    `ValueError`s `connection_args` raises name the fault and never quote the DSN.
    """
    from reconciler.adapters.owner_answers import MysqlInvoiceDesk

    environ = os.environ if environ is None else environ
    dsn = environ.get(ENV_DSN)
    if not dsn:
        raise Unavailable(f"the invoice tools are not configured: {ENV_DSN} not set")
    try:
        return Invoices(MysqlInvoiceDesk(dsn, ssl_ca=environ.get(ENV_CA) or None))
    except ValueError as exc:
        raise Unavailable(f"the invoice tools are not configured: {ENV_DSN}: {exc}") from None


_resolved: Invoices | None = None


def tools() -> Invoices:
    """The configured tools, built on the first call that finds everything present and kept.
    No connection is held: the store opens one per query. A failure is not remembered."""
    global _resolved
    if _resolved is None:
        _resolved = from_env()
    return _resolved


# --- registration ---------------------------------------------------------------------------

def _only(arguments: dict, *allowed: str) -> None:
    extra = sorted(set(arguments) - set(allowed))
    if extra:
        raise Refusal(f"unknown argument(s): {', '.join(extra)}. Nothing recorded")


@register_tool(GET_TOOL["name"], GET_TOOL["description"], GET_TOOL["inputSchema"])
def get_open_invoices(arguments: dict) -> dict:
    return tools().open()


@register_tool(ADD_TOOL["name"], ADD_TOOL["description"], ADD_TOOL["inputSchema"])
def add_invoice_line(arguments: dict) -> dict:
    _only(arguments, "cycle_key", "description", "amount")
    return tools().add_line(arguments.get("cycle_key"), arguments.get("description"),
                            arguments.get("amount"))


@register_tool(WITHDRAW_TOOL["name"], WITHDRAW_TOOL["description"],
               WITHDRAW_TOOL["inputSchema"])
def withdraw_invoice_line(arguments: dict) -> dict:
    _only(arguments, "cycle_key", "line_id")
    return tools().withdraw_line(arguments.get("cycle_key"), arguments.get("line_id"))


@register_tool(APPROVE_FIGURES_TOOL["name"], APPROVE_FIGURES_TOOL["description"],
               APPROVE_FIGURES_TOOL["inputSchema"])
def approve_invoice_figures(arguments: dict) -> dict:
    _only(arguments, "cycle_key")
    return tools().approve_figures(arguments.get("cycle_key"))


@register_tool(APPROVE_PDF_TOOL["name"], APPROVE_PDF_TOOL["description"],
               APPROVE_PDF_TOOL["inputSchema"])
def approve_invoice_pdf(arguments: dict) -> dict:
    _only(arguments, "cycle_key")
    return tools().approve_pdf(arguments.get("cycle_key"))
