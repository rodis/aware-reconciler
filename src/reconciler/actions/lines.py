"""Line-producing actions (ADR 0012).

Every producer here may contribute **zero** lines, and nothing downstream branches on that.
A regular month yields one computed line and zero-to-two manual ones; a Christmas bonus
yields no computed line and one manual one. Keeping absence ordinary is what stops the
definition language from growing conditionals (trip-wire 7).

The two producers differ in where their facts come from, not in kind: `worked_days` computes
from the cycle's own period, `from_answers` reads the lines the owner added before approving
the figures. Neither knows about the other, and `compute.total` sums whatever they both emit.
"""

import logging
from datetime import date, timedelta

from reconciler.actions import ActionContext, register_action
from reconciler.money import Line, parse_amount
from reconciler.owner_answers import MANUAL_KIND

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


@register_action("lines.from_answers")
def from_answers(ctx: ActionContext) -> dict:
    """The lines the owner added in the invoice topic, as they stood when the figures were approved.

    ADR 0012's open question 8, answered a second time. The lines first lived in an n8n Data
    Table (filled in before the draft was seen, and silently emptied by a padding mismatch),
    then in an `Expenses` block typed into the approving mail. Since 2026-12-31 the owner says
    them to the agent in plain words, the agent records each through a tool that checks the
    amount (`agent_tools/invoice.py`), and nothing here parses text.

    **Read off the gate's own milestone, not out of the store.** The `owner_answer` finder that
    closed the gate carried the standing lines with it (`owner_lines`), so the milestone is
    self-contained evidence of what was approved and this action stays a pure function of
    recorded milestones.
    """
    stage = ctx.config.get("evidence_of")
    if not stage:
        raise ValueError("lines.from_answers needs `evidence_of`: the gate the lines closed with")
    # `after` guarantees the stage is recorded; a KeyError here is a definition bug.
    rows = ctx.milestones[stage].payload.get("owner_lines") or []
    lines = [Line(description=row["description"], amount=parse_amount(row["amount"]),
                  kind=MANUAL_KIND).as_payload() for row in rows]
    logger.info("cycle %s: %d line(s) added by the owner", ctx.cycle.key, len(lines))
    return {"lines": lines}
