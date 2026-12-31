"""Telling the agent something happened — the reconciler's one outbound word to its counterparty.

ADR 0012's second amendment: the owner talks to an agent, the agent talks to the reconciler, and
the reconciler awaits the conversation's outcome. This is the other direction, and it is
deliberately the duller one. **The reconciler never composes prose.** It names a cycle and a
stage; the agent, which holds the context, decides what to say and where to say it. A body
carrying a sentence would move composition back out of the agent and undo the amendment.

It is also not a request. There is no return value to wait for: the agent answers in chat, and
anything it decides is recorded through its own MCP write tool and found by a later pass. A 202
here means "accepted for delivery", never "the human knows".

**Signature: generic V2, and the scheme is not ours to choose.** Hermes verifies a hex
HMAC-SHA256 over ``<timestamp>.<body>`` under ``X-Webhook-Signature-V2``, with
``X-Webhook-Timestamp`` required. Body-only V1 exists and is *rejected* by upstream as
replayable, so there is no simpler option to fall back to — read out of
`gateway/platforms/webhook.py` on the host rather than guessed.

The signed bytes are the bytes sent. `json.dumps` twice can differ (key order, separators), and a
re-serialised body is the classic way to produce a signature that validates in a unit test and
fails on the wire.
"""

import hashlib
import hmac
import json
import logging
import time
import urllib.error
import urllib.request

logger = logging.getLogger("reconciler.adapters.agent")

TIMEOUT_SECONDS = 15


class HermesWebhook:
    """POST a fact to one of the agent's webhook routes."""

    def __init__(self, *, base_url: str, secret: str, timeout: int = TIMEOUT_SECONDS):
        self._base = base_url.rstrip("/")
        self._secret = secret
        self._timeout = timeout

    def notify(self, *, route: str, body: dict) -> None:
        # Serialise ONCE. These exact bytes are both signed and sent.
        raw = json.dumps(body, separators=(",", ":"), sort_keys=True).encode()
        stamp = str(int(time.time()))
        signature = hmac.new(self._secret.encode(), stamp.encode() + b"." + raw,
                             hashlib.sha256).hexdigest()
        request = urllib.request.Request(
            f"{self._base}/webhooks/{route}", data=raw, method="POST",
            headers={"Content-Type": "application/json",
                     "X-Webhook-Timestamp": stamp,
                     "X-Webhook-Signature-V2": signature})
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                # A cycle's stage names its cycle; a service's post (the cleaning timesheet's
                # questions and resets) has no cycle and names its event. Never the whole
                # body: a recap's carries amounts.
                subject = body.get("cycle_key") or body.get("event") or "a fact"
                logger.info("told the agent about %s on route %s (HTTP %s)", subject, route,
                            response.status)
        except urllib.error.HTTPError as exc:
            # Raise, never swallow. The stage that calls this records a milestone on success, so
            # a swallowed failure would mint "the owner was told" for a message nobody sent —
            # precisely the silence ADR 0012's trip-wire 7 forbids. A raised error ends the pass
            # and the next one retries, because the milestone was never written.
            detail = exc.read()[:200].decode("utf-8", "replace")
            raise RuntimeError(
                f"the agent refused the notification: HTTP {exc.code} {detail}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"the agent is unreachable: {exc.reason}") from exc


class ConsoleAgent:
    """Dry-run stand-in: prints what would be sent and sends nothing."""

    def notify(self, *, route: str, body: dict) -> None:
        logger.info("[dry run] would tell the agent on route %r: %s", route,
                    json.dumps(body, sort_keys=True))
