"""Asking the owner — the invoice's two questions, posted to the agent's topic routes.

Until 2026-12-31 these two stages sent mail and the owner answered by replying to it. They now
post to two of the agent's webhook routes, which deliver into the invoice's own Telegram topic,
and the owner answers the agent there (`agent_tools/invoice.py` records the answer, the
`owner_answer` signal finds it). No mail is sent to the owner by this process any more, and
there is no mail port in `Services`.

**These are not `agent.notify`, and the difference is the point.** `agent.notify` sends a fact
and lets the agent compose. These two send FIGURES, and an amount the system computed is never
composed by the agent (owner, 2026-12-28, the same rule as cleaning pay): the routes are
`deliver_only`, so the text below reaches the owner through a fixed template with no model run.
What follows the first message — a line added in plain words, the yes — is the agent's.

**The body is a contract with `infra-automation`'s route templates** (role `hermes_agent`):
every value is a formatted string and none is ever empty, because a template cannot branch.

    invoice-figures:  cycle_key, period, lines (one per row, newline separated), subtotal
    invoice-pdf:      cycle_key, period, total, pdf_url, unread ("none" when nothing is unread)

**The stage names did not change** (`approval_requested`, `invoice_emailed`), and neither did
the action names: a renamed stage is one every completed cycle never recorded, so the next pass
would run it on all of them.
"""

import logging

from reconciler.actions import ActionContext, register_action
from reconciler.money import lines_from
from reconciler.owner_answers import format_lines, format_money, subtotal

logger = logging.getLogger("reconciler.actions.notify")

NO_PERIOD = "no worked period (manual lines only)"
NOTHING_COMPUTED = "(nothing computed: every line on this invoice will be one you add)"
NOTHING_UNREAD = "none"


def period_text(ctx: ActionContext) -> str:
    period = ctx.cycle.context.get("worked_period")
    return f"{period['start']} to {period['end']}" if period else NO_PERIOD


def _channel(ctx: ActionContext, action: str):
    route = ctx.config.get("route")
    if not route:
        raise ValueError(f"{action} needs a `route` in its config")
    if ctx.services.agent is None:
        # Loud, never a skip: the milestone this stage records is what stops the question being
        # asked again, so recording it for a question nobody was sent would end the invoice in
        # a wait that looks exactly like the owner not having answered.
        raise RuntimeError(
            "no agent channel is wired (AGENT_WEBHOOK_URL / AGENT_WEBHOOK_SECRET); "
            f"{action} refuses to record that the owner was asked")
    return route, ctx.services.agent


def figures_body(ctx: ActionContext) -> dict:
    """What `invoice-figures` is sent. Split out so the exact body a cycle would post can be
    read without an agent wired."""
    currency = ctx.config.get("currency", "EUR")
    lines = [line for milestone in ctx.milestones.values()
             for line in lines_from(milestone.payload)]
    return {
        "cycle_key": ctx.cycle.key,
        "period": period_text(ctx),
        "lines": format_lines(lines, currency, empty=NOTHING_COMPUTED),
        "subtotal": format_money(subtotal(lines), currency),
    }


@register_action("notify.approval_request")
def approval_request(ctx: ActionContext) -> dict:
    """Post the computed figures to the invoice topic and ask the owner to check them.

    Its own stage rather than a side effect of computing, because the recorded milestone is
    what stops the reconciler asking again on every pass until it is answered.
    """
    route, agent = _channel(ctx, "notify.approval_request")
    currency = ctx.config.get("currency", "EUR")
    lines = [line for milestone in ctx.milestones.values()
             for line in lines_from(milestone.payload)]

    agent.notify(route=route, body=figures_body(ctx))
    logger.info("cycle %s: figures posted to %s", ctx.cycle.key, route)

    # Record what was asked, not just that something was: the figures the owner approved
    # against, which is also where the tools read the computed lines from. Under
    # `requested_lines`, NOT `lines` — `compute.total` sums every `lines` it finds.
    # `delivered` means the agent's webhook accepted it (a 202), never that the owner saw it.
    return {
        "route": route,
        "delivered": True,
        "currency": currency,
        "subtotal": str(subtotal(lines)),
        "requested_lines": [line.as_payload() for line in lines],
    }


def _unread_rows(ctx: ActionContext) -> str:
    """The lines a producer could not read, in one line — or "none".

    A producer reports them under `problems` rather than raising, because a raise inside an
    `act` ends the pass and stalls the invoice indistinguishably from waiting. This is the
    moment the result is being checked, so it is where a dropped row has to be visible.
    """
    problems = [p for milestone in ctx.milestones.values()
                for p in (milestone.payload.get("problems") or [])]
    if not problems:
        return NOTHING_UNREAD
    rows = "; ".join(f"{p.get('row', '?')!r} ({p.get('reason', 'unreadable')})"
                     for p in problems)
    return f"{len(problems)} row(s) could not be read and are NOT on this invoice: {rows}"


@register_action("notify.invoice_ready")
def invoice_ready(ctx: ActionContext) -> dict:
    """Post the rendered PDF's link and the total to the invoice topic, for a second look.

    A separate gate from the figures check because they catch different mistakes: gate ① is
    "are these the right numbers", gate ② is "did the template render them correctly".

    The link is CraftMyPDF's presigned URL and expires 7 days after rendering; saying so is the
    route template's job.
    """
    route, agent = _channel(ctx, "notify.invoice_ready")
    currency = ctx.config.get("currency", "EUR")
    total = None
    pdf_url = None
    for milestone in ctx.milestones.values():
        if "total" in milestone.payload:
            total = milestone.payload["total"]
        if milestone.payload.get("file"):
            pdf_url = milestone.payload["file"]
    if total is None or not pdf_url:
        # The question is "is this PDF right": without the link or the total there is nothing
        # to be right about, and the owner must not be asked to approve it.
        missing = " and ".join(name for name, value in (("a total", total), ("a PDF link", pdf_url))
                               if not value)
        raise RuntimeError(f"cycle {ctx.cycle.key}: no milestone recorded {missing}; "
                           "refusing to ask the owner to approve the PDF")

    agent.notify(route=route, body={
        "cycle_key": ctx.cycle.key,
        "period": period_text(ctx),
        "total": format_money(total, currency),
        "pdf_url": pdf_url,
        "unread": _unread_rows(ctx),
    })
    logger.info("cycle %s: PDF link posted to %s", ctx.cycle.key, route)
    return {"route": route, "delivered": True, "currency": currency,
            "total": total, "pdf_url": pdf_url}
