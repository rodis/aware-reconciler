"""Line-producing actions (ADR 0012).

Every producer here may contribute **zero** lines, and nothing downstream branches on that.
A regular month yields one computed line and zero-to-two manual ones; a Christmas bonus
yields no computed line and one manual one. Keeping absence ordinary is what stops the
definition language from growing conditionals (trip-wire 7).

The two producers differ in where their facts come from, not in kind: `worked_days` computes
from the cycle's own period, `from_reply` reads what a human typed into the mail that approved
the draft. Neither knows about the other, and `compute.total` sums whatever they both emit.
"""

import logging
import re
from datetime import date, timedelta

from reconciler.actions import ActionContext, register_action
from reconciler.money import Line, parse_amount

logger = logging.getLogger("reconciler.actions.lines")


def business_days(start: date, end: date) -> int:
    """Weekdays between `start` and `end`, both inclusive.

    The prior art asked Gemini 2.5 Flash *"Excluding Saturdays and Sundays, how many days
    there are in the month of April 2026"* and multiplied the answer by the rate. That is
    arithmetic, and delegating it bought non-determinism, latency and a bill in exchange for
    an answer that could simply be wrong — while being the only reason the stage existed as
    a workflow rather than a line of code.

    Note this counts weekdays, not *worked* days: public holidays and leave are not modelled,
    exactly as they were not before. They belong in a manual line, where a human states them.
    """
    if end < start:
        return 0
    weeks, remainder = divmod((end - start).days + 1, 7)
    count = weeks * 5
    for offset in range(remainder):
        if (start + timedelta(days=weeks * 7 + offset)).weekday() < 5:
            count += 1
    return count


@register_action("lines.worked_days")
def worked_days(ctx: ActionContext) -> dict:
    """One line for the period worked — or none at all.

    The period comes from the cycle, not from the clock: a scheduled open stamps the month
    it covers, and a manual open (a bonus) simply does not, which is precisely how a bonus
    invoice ends up with no worked-days line without anything branching. The reference period
    is a property of *this line*, not of the invoice — which is why a bonus invoice, having
    no such line, needs no period at all.
    """
    period = ctx.cycle.context.get("worked_period")
    if not period:
        logger.info("cycle %s carries no worked period; contributing no lines", ctx.cycle.key)
        return {"lines": []}

    start = date.fromisoformat(period["start"])
    end = date.fromisoformat(period["end"])
    days = business_days(start, end)

    hours_per_day = int(ctx.config.get("hours_per_day", 8))
    day_rate = parse_amount(ctx.config["day_rate"])          # required — never a default
    hours = days * hours_per_day
    amount = day_rate * days

    line = Line(
        description=ctx.config.get(
            "description_template", "Consulting, {start:%B %Y} — {days} days ({hours}h)"
        ).format(start=start, end=end, days=days, hours=hours),
        amount=amount,
        kind="worked_days",
    )
    return {
        "lines": [line.as_payload()],
        "period": {"start": start.isoformat(), "end": end.isoformat()},
        "days": days,
        "hours": hours,
    }


# --- expenses typed into the approval reply -----------------------------------------------
#
# The format, and the one constraint it buys: a row is `description | amount`, so a pipe is
# never part of a description. Chosen (owner, 2026-12-08) over aligned columns, which a mail
# client re-wraps into nothing, and over `name: value`, which collides with ordinary prose.
# `parse_amount` strips only whitespace and `€ $ £`, so a pipe can never be read as part of a
# number either.
#
# `notify.render_approval` PRINTS these constants rather than re-typing the format, for the
# reason stated beside `approve_hint`: an instruction that drifts from the mechanism it
# describes is worse than no instruction at all.

EXPENSES_HEADER = re.compile(r"^\s*expenses\s*:?\s*$", re.IGNORECASE)
ROW_SEPARATOR = "|"
EXPENSES_EXAMPLE = "Expenses\nFlight to Zurich | 420\nHotel | 230.50"

_QUOTED_LINE = re.compile(r"^\s*>")
_ATTRIBUTION = re.compile(
    r"^\s*(-{2,}\s*(original|forwarded)\s+message"
    r"|on\b.*\bwrote:\s*$"
    r"|il giorno\b.*\bha scritto:\s*$"
    r"|am\b.*\bschrieb:\s*$)",
    re.IGNORECASE,
)


def typed_lines(text: str) -> list[str]:
    """Only what the human typed: quoted lines dropped, the attribution line ends it.

    Not tidiness — correctness. Every reply quotes the one before it, so a parser that read
    quoted text would bill the second reply for the first reply's expenses as well, and read
    the draft table it is all quoted under for good measure.
    """
    kept: list[str] = []
    for line in text.splitlines():
        if _ATTRIBUTION.match(line):
            break
        if _QUOTED_LINE.match(line):
            continue
        kept.append(line)
    return kept


def _expense_row(row: str) -> tuple[Line | None, dict | None]:
    """One `description | amount` row, or the reason it could not be read."""
    description, _, amount = row.partition(ROW_SEPARATOR)
    if ROW_SEPARATOR in amount:
        return None, {"row": row, "reason": f"more than one {ROW_SEPARATOR!r}"}
    description = description.strip()
    if not description:
        return None, {"row": row, "reason": "no description"}
    try:
        # `AmbiguousAmountError` is a `ValueError`: `1,234` is refused rather than guessed,
        # which is the same refusal that keeps a 1,234.50 expense from becoming 1.23.
        value = parse_amount(amount)
    except ValueError as e:
        return None, {"row": row, "reason": str(e)}
    return Line(description=description, amount=value, kind="manual"), None


def parse_expenses(text: str) -> tuple[list[Line], list[dict]]:
    """Every `Expenses` block in one reply: the lines read, and the rows that would not read.

    Problems are **returned, never raised**. A raise inside an `act` ends the whole pass — the
    reason housekeeping sits last in the process file — so a single mistyped amount would stall
    the invoice, and stall it in the one way nothing downstream can tell apart from legitimately
    waiting. Returned, the good rows still land and the bad ones travel to the PDF mail.
    """
    rows = typed_lines(text)
    lines: list[Line] = []
    problems: list[dict] = []

    i = 0
    while i < len(rows):
        if not EXPENSES_HEADER.match(rows[i]):
            i += 1
            continue
        i += 1
        started = False
        while i < len(rows):
            row = rows[i].strip()
            if not row:
                if started:
                    break                 # a blank line after the rows closes the section
                i += 1                    # one between header and first row is just typing
                continue
            if ROW_SEPARATOR not in row:
                break                     # prose, a signature, the next heading
            started = True
            line, problem = _expense_row(row)
            if line is not None:
                lines.append(line)
            else:
                problems.append(problem)
            i += 1
    return lines, problems


@register_action("lines.from_reply")
def from_reply(ctx: ActionContext) -> dict:
    """Expense lines the human typed into the replies that closed a gate.

    This is ADR 0012's open question 8 answered: manual lines live **in the approval itself**.
    The prior art kept them in an n8n Data Table, which had to be filled in before you had seen
    the draft, and whose per-month name silently emptied it the month the zero-padding did not
    match (`dh_invoice_4_2026` against `dh_invoice_04_2026`). A reply has neither failure mode:
    there is one place, and it is the mail you were already reading.

    **Every reply in the thread is read, not only the approving one.** A reply whose first word
    is not in `accept` leaves the gate open (`finder.SignalFinder`) — it always did — so you can
    answer "no" with an `Expenses` block, correct it in a second mail, and approve at the end.
    Nothing new happens on the gate; this only decides which mails are read once it closes.
    """
    stage = ctx.config.get("evidence_of")
    if not stage:
        raise ValueError("lines.from_reply needs `evidence_of`: the gate whose replies to read")
    # `after` guarantees the stage is recorded; a KeyError here is a definition bug.
    payload = ctx.milestones[stage].payload
    replies = payload.get("thread_replies") or []

    lines: list[dict] = []
    problems: list[dict] = []
    seen: set = set()
    for reply in replies:
        message_id = reply.get("upstream_id")
        # One mail read once, however often it appears: a resent request can put the same
        # message in the thread listing twice, and an expense billed twice is the failure
        # this whole stage exists to avoid.
        if message_id is not None and message_id in seen:
            continue
        seen.add(message_id)
        found, bad = parse_expenses(reply.get("body") or "")
        lines.extend(line.as_payload() for line in found)
        problems.extend({**problem, "message_id": message_id} for problem in bad)

    if problems:
        logger.warning("cycle %s: %d expense row(s) could not be read: %s",
                       ctx.cycle.key, len(problems),
                       "; ".join(f"{p['row']!r} ({p['reason']})" for p in problems))
    logger.info("cycle %s: %d expense line(s) from %d reply/replies",
                ctx.cycle.key, len(lines), len(seen))
    # `problems` travels WITH the lines, so the milestone is self-contained evidence and the
    # PDF mail can say what it could not read — rather than a row vanishing into a log.
    return {"lines": lines, "problems": problems}
