"""Notification actions (ADR 0012).

The approval request is the process's one *conversational* stage: it shows a human what was
computed and asks them to add anything the system cannot know. Its contract with the reader
is stated in the mail itself — **add your lines, then approve** — because `manual_lines` is
collected when the approval gate closes, so anything added afterwards is missed.
"""

import logging
from decimal import ROUND_HALF_UP, Decimal
from html import escape
from typing import Protocol

from reconciler.actions import ActionContext, register_action
from reconciler.actions.lines import EXPENSES_EXAMPLE
from reconciler.money import lines_from

logger = logging.getLogger("reconciler.actions.notify")

_CENTS = Decimal("0.01")

# The gate is closed by replying "yes" to the mail itself — see the `data_approved` stage.
DEFAULT_APPROVE_HINT = 'To approve, reply "yes" to this email.'


class Mailer(Protocol):
    """Sending mail, as a port.

    A port because the transport is genuinely open — stdlib SMTP against any provider's app
    password, or a hosted API later — and because a console implementation lets the rendered
    mail be reviewed without sending anything at all.
    """

    def send(self, *, subject: str, html: str, text: str) -> None: ...


def _money(value: Decimal) -> str:
    return f"{value.quantize(_CENTS, rounding=ROUND_HALF_UP):,}"


def render_approval(ctx: ActionContext) -> tuple[str, str, str]:
    """Render (subject, html, text) for the approval request.

    Split out from the action so the exact mail a cycle would send can be rendered and read
    without a mailer wired — which is how this gets reviewed before it is ever sent.
    """
    cycle = ctx.cycle
    lines = [line for milestone in ctx.milestones.values()
             for line in lines_from(milestone.payload)]
    subtotal = sum((line.amount for line in lines), Decimal(0))
    currency = ctx.config.get("currency", "EUR")
    number = cycle.context.get("invoice_number", cycle.key)
    period = cycle.context.get("worked_period")

    subject = f"Invoice {number} — please check and approve"

    period_line = (
        f"Period: {period['start']} to {period['end']}" if period
        else "No worked period — this invoice is manual lines only."
    )
    # The format is PRINTED FROM THE PARSER'S OWN CONSTANT, never re-typed here — same rule
    # as `approve_hint` below, and for the same reason: the instruction a human follows and
    # the code that reads the result back cannot drift if there is only one of them.
    hint = ctx.config.get(
        "extras_hint",
        "To add an expense, put a section like this anywhere in your reply:",
    )
    # How to approve is CONFIG, not prose: the gate is closed by a reply, and if the
    # accepted answer in the definition ever changes, the mail telling you what to reply must
    # change with it. An instruction that drifts from the mechanism is worse than none.
    approve = ctx.config.get("approve_hint", DEFAULT_APPROVE_HINT)

    if lines:
        rows = "".join(
            f"<tr><td style='padding:8px 12px;border-bottom:1px solid #e5e5e5'>"
            f"{escape(line.description)}</td>"
            f"<td style='padding:8px 12px;border-bottom:1px solid #e5e5e5;"
            f"text-align:right;white-space:nowrap'>{currency} {_money(line.amount)}</td></tr>"
            for line in lines
        )
    else:
        rows = ("<tr><td colspan='2' style='padding:8px 12px;color:#888'>"
                "Nothing computed — every line on this invoice will be one you add.</td></tr>")

    html = f"""<div style="font-family:-apple-system,Segoe UI,sans-serif;font-size:14px;
 color:#222;max-width:560px">
  <h2 style="margin:0 0 4px">Invoice {escape(str(number))}</h2>
  <p style="margin:0 0 16px;color:#666">{escape(period_line)}</p>
  <table style="width:100%;border-collapse:collapse;border-top:1px solid #e5e5e5">
    {rows}
    <tr>
      <td style="padding:10px 12px;font-weight:600">Subtotal</td>
      <td style="padding:10px 12px;text-align:right;font-weight:600;white-space:nowrap">
        {currency} {_money(subtotal)}</td>
    </tr>
  </table>
  <p style="margin:16px 0 4px"><strong>Add your expenses, then approve.</strong></p>
  <p style="margin:0 0 8px;color:#666">{escape(hint)}</p>
  <pre style="margin:0 0 12px;padding:10px 12px;background:#f6f6f6;border-radius:6px;
 font-family:ui-monospace,Menlo,monospace;font-size:13px;white-space:pre">{escape(EXPENSES_EXAMPLE)}</pre>
  <p style="margin:0;color:#666">You can reply more than once — any answer that is not a
  "yes" leaves this invoice open, so corrections can go in their own mail. Every reply you
  send <em>before</em> the "yes" is read; anything after it is not.</p>
  <p style="margin:16px 0 0;color:#999;font-size:12px">{escape(approve)} Cycle
  {escape(cycle.key)}.</p>
</div>"""

    text_rows = "\n".join(f"  {line.description}: {currency} {_money(line.amount)}"
                          for line in lines) or "  (nothing computed)"
    text = (
        f"Invoice {number}\n{period_line}\n\n{text_rows}\n\n"
        f"  Subtotal: {currency} {_money(subtotal)}\n\n"
        f"Add your expenses, then approve. {hint}\n\n"
        + "\n".join(f"  {line}" for line in EXPENSES_EXAMPLE.splitlines()) + "\n\n"
        "You can reply more than once — any answer that is not a \"yes\" leaves this invoice "
        "open, so corrections can go in their own mail. Every reply sent before the \"yes\" "
        "is read; anything after it is not.\n\n"
        f"{approve} Cycle {cycle.key}.\n"
    )
    return subject, html, text


def _unread_rows(ctx: ActionContext) -> str:
    """One line naming the expense rows that would not parse, or "" when there were none.

    Surfaced HERE rather than raised in `lines.from_reply`, because a raise inside an `act`
    ends the pass and stalls the invoice indistinguishably from waiting. This is the moment
    the figures are being checked anyway, so it is where a dropped row has to be visible.
    """
    problems = [p for milestone in ctx.milestones.values()
                for p in (milestone.payload.get("problems") or [])]
    if not problems:
        return ""
    rows = "; ".join(f"{p.get('row', '?')!r} ({p.get('reason', 'unreadable')})"
                     for p in problems)
    return (f"{len(problems)} expense row(s) could not be read and are NOT on this "
            f"invoice: {rows}")


@register_action("notify.invoice_ready")
def invoice_ready(ctx: ActionContext) -> dict:
    """Mail the rendered PDF back for a second look, before it is submitted.

    A separate gate from the figures check because they catch different mistakes: gate ① is
    "are these the right numbers", gate ② is "did the template render them correctly". The
    subject deliberately differs from gate ①'s, which is what lets both use ONE Gmail label —
    the finder correlates on subject, so neither mail can close the other's gate.
    """
    total = None
    pdf_url = None
    number = None
    for milestone in ctx.milestones.values():
        if "total" in milestone.payload:
            total = milestone.payload["total"]
        # The rendered PDF's link. It is a presigned URL with a 7-day life, which is why the
        # mail says so: a reader who files this away and comes back next month will find a
        # dead link, and should re-run rather than wonder.
        if milestone.payload.get("file"):
            pdf_url = milestone.payload["file"]
        if milestone.payload.get("invoice_number"):
            number = milestone.payload["invoice_number"]
    number = number or ctx.cycle.context.get("invoice_number", ctx.cycle.key)
    currency = ctx.config.get("currency", "EUR")

    approve_hint = ctx.config.get("approve_hint", DEFAULT_APPROVE_HINT)
    subject = f"Invoice {number} — PDF ready to submit"
    link_text = (f"  {pdf_url}\n\n  (this link expires 7 days after rendering)\n"
                 if pdf_url else "  [no PDF link recorded — check the render milestone]\n")
    unread = _unread_rows(ctx)
    body = (f"Invoice {number} is rendered and ready.\n\n"
            f"  Total: {currency} {total}\n\n"
            + (f"  !! {unread}\n\n" if unread else "")
            + f"{link_text}\n"
            f"Check the PDF. {approve_hint}\n"
            "If anything is wrong, void the cycle and re-run rather than editing the invoice.\n"
            f"\nCycle {ctx.cycle.key}.\n")
    html = (f"<div style=\"font-family:-apple-system,Segoe UI,sans-serif;font-size:14px\">"
            f"<h2 style=\"margin:0 0 8px\">Invoice {escape(str(number))} — ready to submit</h2>"
            f"<p style=\"margin:0 0 12px\">Total: <strong>{currency} {escape(str(total))}"
            f"</strong></p>"
            + (f"<p style=\"margin:0 0 4px\"><a href=\"{escape(pdf_url)}\" "
               "style=\"display:inline-block;padding:10px 16px;background:#222;color:#fff;"
               "border-radius:6px;text-decoration:none\">Open the invoice PDF</a></p>"
               "<p style=\"margin:0 0 12px;color:#999;font-size:12px\">Link expires 7 days "
               "after rendering.</p>" if pdf_url else
               "<p style=\"margin:0 0 12px;color:#c00\">No PDF link was recorded.</p>")
            + (f"<p style=\"margin:0 0 12px;padding:8px 12px;background:#fff4f4;color:#c00;"
               f"border-radius:6px\">{escape(unread)}</p>" if unread else "")
            + f"<p style=\"margin:0 0 12px\">Check the PDF. "
            f"{escape(approve_hint)}</p>"
            "<p style=\"margin:0;color:#666\">If anything is wrong, void the cycle and "
            "re-run rather than editing the invoice.</p>"
            f"<p style=\"margin:16px 0 0;color:#999;font-size:12px\">Cycle "
            f"{escape(ctx.cycle.key)}.</p></div>")

    mailer = ctx.services.mailer
    if mailer is None:
        raise RuntimeError("notify.invoice_ready needs a mailer; none configured.")
    mailer.send(subject=subject, html=html, text=body)
    logger.info("cycle %s: invoice mailed for check (%s)", ctx.cycle.key, subject)
    return {"subject": subject, "total": total, "pdf_url": pdf_url}


@register_action("notify.approval_request")
def approval_request(ctx: ActionContext) -> dict:
    """Send the human the figures and ask them to approve.

    Its own stage rather than a side effect of computing, because the recorded milestone is
    what stops the reconciler re-sending this mail every single day until it is answered.
    """
    subject, html, text = render_approval(ctx)

    mailer = ctx.services.mailer
    if mailer is None:
        raise RuntimeError(
            "notify.approval_request needs a mailer; none configured. "
            "Wire one in Services, or run with the console mailer to preview."
        )
    mailer.send(subject=subject, html=html, text=text)
    logger.info("cycle %s: approval requested (%s)", ctx.cycle.key, subject)

    # Record what was asked, not just that something was. A reader of the milestone should
    # be able to see the figures the human actually approved against.
    return {"subject": subject, "requested_lines": [
        line.as_payload()
        for milestone in ctx.milestones.values()
        for line in lines_from(milestone.payload)
    ]}
