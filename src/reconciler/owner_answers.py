"""What the owner answered about a cycle — the rule, with no store and no transport in it.

Since 2026-12-31 the invoice asks the owner in a Telegram topic and the owner answers the agent
in plain words. The agent records each answer as ONE row (`agent_tools/invoice.py`,
`migrations/002_owner_answers.sql`); this module says what a list of those rows MEANS. Both
sides read it — the tools, to show the owner where an invoice stands, and the reconciler, to
close a gate and collect the lines — so the two cannot disagree about which lines stand.

**Append-only.** A row is never changed. A line added by mistake is withdrawn by a later row
naming it, so "the lines" is always a fold over the rows in order (`standing_lines`).

**An approval closes what came before it.** The lines an invoice carries are the ones standing
when the figures were approved; a row recorded after that approval is not part of it. The tools
refuse to record one, and `standing_lines(until=...)` does not read one if it exists anyway.

Imports `money` and nothing else of the reconciler.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from reconciler.money import Line

LINE_ADDED = "line_added"
LINE_WITHDRAWN = "line_withdrawn"
FIGURES_APPROVED = "figures_approved"
PDF_APPROVED = "pdf_approved"
KINDS = (LINE_ADDED, LINE_WITHDRAWN, FIGURES_APPROVED, PDF_APPROVED)

# The `kind` an owner-added line carries on the invoice, as it did when it was typed in a mail.
MANUAL_KIND = "manual"

_CENTS = Decimal("0.01")


@dataclass(frozen=True)
class Answer:
    """One recorded answer. `id` orders them; `recorded_at` is epoch seconds."""

    id: int
    cycle_key: str
    kind: str
    recorded_at: int
    description: str | None = None      # `line_added` only
    amount: Decimal | None = None       # `line_added` only
    withdraws: int | None = None        # `line_withdrawn` only: the id of the line taken back

    def as_line(self) -> Line:
        return Line(description=self.description or "", amount=self.amount or Decimal(0),
                    kind=MANUAL_KIND)


def first(answers: list[Answer], kind: str) -> Answer | None:
    """The earliest answer of `kind`. Earliest, because an approval is given once: a second
    row of the same kind changes nothing about when the gate closed."""
    found = [a for a in answers if a.kind == kind]
    return min(found, key=lambda a: a.id) if found else None


def standing_lines(answers: list[Answer], until: Answer | None = None) -> list[Answer]:
    """The added lines that were not withdrawn, in the order they were added.

    With `until`, only rows recorded BEFORE that answer are read — both the additions and the
    withdrawals — which is "the lines as they stood when the figures were approved".
    """
    rows = sorted((a for a in answers if until is None or a.id < until.id),
                  key=lambda a: a.id)
    withdrawn = {a.withdraws for a in rows if a.kind == LINE_WITHDRAWN}
    return [a for a in rows if a.kind == LINE_ADDED and a.id not in withdrawn]


# --- how an amount and a list of lines are SHOWN ----------------------------------------------
#
# One formatter for the message the reconciler posts and for what the tools hand the agent, so
# the owner reads the same figures in the same shape from both. An amount the system computed
# is never composed by the agent (owner, 2026-12-28): it relays these strings.

def format_money(amount, currency: str) -> str:
    """`USD 16,128.00`."""
    value = Decimal(str(amount)).quantize(_CENTS, rounding=ROUND_HALF_UP)
    return f"{currency} {value:,}"


def format_lines(lines: list[Line], currency: str, empty: str = "(no lines)") -> str:
    """One line per row, newline separated; `empty` when there are none — never ""."""
    if not lines:
        return empty
    return "\n".join(f"{line.description}: {format_money(line.amount, currency)}"
                     for line in lines)


def subtotal(lines: list[Line]) -> Decimal:
    return sum((line.amount for line in lines), Decimal(0))
