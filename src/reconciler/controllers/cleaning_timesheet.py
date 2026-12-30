"""`CleaningTimesheet` — hold a spreadsheet to the calendar, and ask about the gaps.

Read `deploy/crds/cleaningtimesheet.yml` and `reconciler/timesheet.py` first. This module is only
the driver, and the same two rules as the other controllers hold:

- **Writes follow `spec.dryRun`, and a missing field means dry-run.** An object that does not say
  `dryRun: false` reads the sheet and reports; it never creates a tab, never tells the agent
  and never writes `_agent`. (`dryRun` governs THIS controller only. Whether the agent can
  write the hours cell is the MCP tool's own flag, on the agent host.)
- **It never reads `.status` to decide.** What is outstanding is a pure function of the clock
  and the sheet, and the things worth remembering — asked today, recap sent, asked about the
  payment today — are in the sheet's `_agent` tab, not here. That a month was paid is the
  `paid` cell beside it.

**Two conversations, three routes, no mail.** The hours question goes to `spec.routes.hours`;
the month's recap (once) and "did you make the payment?" (once a day while `paid` is empty)
go to `spec.routes.recap` and `spec.routes.payAsk`, neither before `spec.payAfterHour`.

**And each conversation's session ends with the instance it served.** When the days asked
about all have a value, and when the recapped months are all paid, the pass posts one fact to
`spec.routes.hoursReset` / `spec.routes.payReset` — once per instance, recorded in `_agent`,
never in a pass that says something to the same topic. A route that is not named is a topic
that is never reset. Nothing appears in the topic; see `reconciler/timesheet.py`.

**The controller creates the year's tab and `_agent` when they do not exist** — with writes on,
before reading, once, in one request each — and after that only reads the year tab. A tab that
exists is never restructured. Nothing happens before `spec.startDate`.

**Order within a pass:** create what is missing, read, ask about hours (then write
`asked_at`), each due recap (then its `recap_sent_at`), the pay question (then the months'
`asked_at`), a finished topic's reset (then its row), status. A pass that fails part-way is a `Failed` status with a timestamp; whatever it did not
record, the next pass does again.

**Being asked about the same day three evenings running is the alarm.** A 2xx from the agent is
"accepted", never "the owner knows", so nothing here waits on a reply: the day stays outstanding
until its cell has a value.
"""

from __future__ import annotations

import datetime
import logging

from reconciler import app, timesheet
from reconciler.app import RunOptions

log = logging.getLogger(__name__)

GROUP, VERSION, PLURAL = "aware.rods.me", "v1", "cleaningtimesheets"
INTERVAL_SECONDS = 600


def plan(spec: dict, name: str) -> timesheet.Plan:
    """One pass. Reads; creates, asks and records only when `spec.dryRun` is false."""
    return app.cleaning_timesheet(
        spec, name=name,
        # `True` when absent, matching the CRD default: acting must be asked for explicitly.
        options=RunOptions(dry_run=spec.get("dryRun", True)),
    )


def _now() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")


def _dates(days) -> list[str]:
    return [d.isoformat() for d in days]


def _recap(recap: timesheet.Recap | None, *, dry_run: bool, paying: bool = True) -> str | None:
    """The month that ended last."""
    if recap is None:
        return None
    if recap.state == timesheet.RECAP_SENT:
        said = f"{recap.month} sent {(recap.sent_at or '')[:10]}"
        if recap.tab_missing or recap.problem:
            return f"{said}; {recap.problem}"[:200]
        return said + (", not paid" if recap.unpaid else ", paid")
    if recap.state == timesheet.RECAP_WAITING:
        return f"{recap.month} waiting on {', '.join(_dates(recap.waiting_on))}"
    if recap.state in (timesheet.RECAP_NO_TAB, timesheet.RECAP_BLOCKED):
        return f"{recap.month} not sent: {recap.problem}"[:200]
    if not paying:
        return f"{recap.month} due, sent after the hour"
    return f"{recap.month} due" + (" (dry run, not sent)" if dry_run else "")


def _status(result: timesheet.Plan, *, dry_run: bool = True) -> dict:
    """Counts, not just the difference (the trip-wire 5 lesson): `expected` says how many days
    the calendar asked for, so "0 outstanding of 4" and "0 outstanding of 0" read differently."""
    status: dict = {
        "lastPass": _now(),
        "window": f"{result.window_start.isoformat()}..{result.today.isoformat()}",
        "expected": len(result.expected),
        "outstanding": _dates(result.outstanding),
        "missingRows": _dates(result.missing_rows),
        # None deletes the key on a merge patch, so a stale value never outlives its pass.
        "lastAsked": (result.last_asked.astimezone(datetime.UTC).isoformat(timespec="seconds")
                      if result.last_asked else None),
        "recap": _recap(result.recap, dry_run=dry_run, paying=result.paying),
        # Recapped months whose `paid` cell is empty. Always written, so a paid month leaves.
        "unpaid": [recap.month for recap in result.unpaid],
    }
    if not result.observed:
        # A dry run with no sheet configured. Nothing was read, so nothing is claimed.
        status["phase"] = "Failed"
        status["message"] = (f"the sheet is not configured, nothing was read; the calendar "
                             f"expects {len(result.expected)} day(s) (dry run)")
        return status

    if result.not_started:
        status["phase"] = "InSync"
        status["message"] = "nothing is expected before startDate; the sheet was not read"
        return status

    def named(tabs) -> str:
        return ", ".join(repr(t) for t in tabs)

    parts = []
    if result.created:
        parts.append(f"created tab {named(result.created)}")
    if result.create:
        parts.append(f"would create tab {named(result.create)}")
    if result.outstanding:
        parts.append(f"{len(result.outstanding)} of {len(result.expected)} outstanding")
        if result.asked:
            parts.append("asked")
        elif result.ask:
            parts.append("would ask")
        else:
            parts.append("already asked today" if result.asking else "asks after the hour")
    else:
        parts.append(f"all {len(result.expected)} expected day(s) have hours")
    if result.missing_rows:
        parts.append(f"{len(result.missing_rows)} with no row in the sheet")
    if result.recaps_sent:
        parts.append(f"sent the {', '.join(result.recaps_sent)} recap")
    elif result.recap_due:
        parts.append(f"would send the {', '.join(r.month for r in result.recap_due)} recap")
    if result.unpaid:
        parts.append(f"{len(result.unpaid)} month(s) not paid")
        if result.pay_asked:
            parts.append("asked about the payment")
        elif result.pay_ask:
            parts.append("would ask about the payment")
    for topic, due, posted in (("hours", result.hours_reset, result.hours_reset_posted),
                               ("pay", result.pay_reset, result.pay_reset_posted)):
        if posted:
            # "posted", never "reset": the agent answers 202 whether or not anything was reset.
            parts.append(f"posted the {topic} topic's session reset")
        elif due:
            parts.append(f"would post the {topic} topic's session reset")
    status["phase"] = "Outstanding" if result.outstanding or result.missing_rows else "InSync"
    status["message"] = "; ".join(parts) + (" (dry run, nothing written)" if dry_run else "")
    return status


def _failed(exc: Exception) -> dict:
    return {"phase": "Failed", "lastPass": _now(), "message": str(exc)[:200]}


def register() -> None:
    """Attach the handler. Called by the operator entrypoint, never at import."""
    import kopf                                  # lazy — see task_sweep's docstring

    @kopf.timer(GROUP, VERSION, PLURAL, id="timesheet", interval=INTERVAL_SECONDS,
                initial_delay=45)
    def reconcile(spec, patch, name, **_):
        try:
            result = plan(spec, name)
        except Exception as exc:                 # noqa: BLE001 — a failed pass is a status, not a crash
            log.warning("timesheet %s failed: %s", name, exc)
            patch.status.update(_failed(exc))
            return
        patch.status.update(_status(result, dry_run=spec.get("dryRun", True)))
