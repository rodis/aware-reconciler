"""`agent.notify` — tell the counterparty a stage happened.

A STAGE, not a controller hook, and that is the design rather than an implementation detail.
Being a stage means it is recorded, so `PRIMARY KEY (cycle_key, stage)` makes it fire exactly
once however many passes run; it is visible to the MCP reader, so the agent can see that it was
told; and it is ordered by the DAG, so "announce completion" genuinely happens after the work.
A controller-level "if complete, send" would have none of those properties.

**It sends a fact, never a sentence.** `config` names the route; the body carries the cycle, the
process and the stage. Composition belongs to the agent, which has the conversation and the
context; a body with prose in it would quietly move that back here.
"""

import logging

from reconciler.actions import ActionContext, register_action

logger = logging.getLogger("reconciler.actions.agent")


@register_action("agent.notify")
def notify(ctx: ActionContext) -> dict:
    route = ctx.config.get("route")
    if not route:
        # Config errors are the author's, and they surface the moment a cycle reaches the stage.
        raise ValueError("agent.notify needs a `route` in its config")
    if ctx.services.agent is None:
        # The same loud stop as a missing mailer, never a silent skip that looks like progress:
        # a process whose completion is announced to nobody is worse than one that fails here,
        # because the first kind is invisible.
        raise RuntimeError(
            "no agent channel is wired (AGENT_WEBHOOK_URL / AGENT_WEBHOOK_SECRET); "
            "refusing to record that the agent was told")

    body = {
        "event": ctx.config.get("event", "stage_reached"),
        "process": ctx.cycle.process,
        "cycle_key": ctx.cycle.key,
        "user_id": ctx.cycle.user_id,
    }
    ctx.services.agent.notify(route=route, body=body)
    # What goes in the milestone is what we DID — which route, which fact. Not the agent's
    # reply, which does not exist: delivery is not acknowledgement, and a payload implying
    # otherwise would be read as "the owner knows".
    return {"route": route, "event": body["event"], "delivered": True}
