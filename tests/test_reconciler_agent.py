"""The outbound port: `agent.notify` and the Hermes webhook adapter.

Two properties carry the weight here, and both are about NOT lying:

1. The signed bytes are the bytes sent. A re-serialised body validates in a unit test and fails
   on the wire, which is the worst kind of bug to find in production.
2. A failed send never records a milestone. The stage writes "the agent was told" on success, so
   a swallowed error would mint that for a message nobody received — the silent stall ADR 0012's
   trip-wire 7 exists to prevent.
"""

import hashlib
import hmac
import json
import urllib.error

import pytest

from reconciler.actions import ActionContext, Services
from reconciler.actions.agent import notify as notify_action
from reconciler.adapters.agent import ConsoleAgent, HermesWebhook
from reconciler.core import Cycle

SECRET = "s" * 40


def _cycle():
    return Cycle(key="dh_invoice_2026_012", process="dreamhost_invoice", user_id="rods",
                 opened_at=1764547405)


class _Captured:
    """Stands in for urlopen, keeping the request exactly as it was built."""

    def __init__(self):
        self.request = None

    def __call__(self, request, timeout=None):
        self.request = request

        class _Response:
            status = 202

            def __enter__(self_inner):
                return self_inner

            def __exit__(self_inner, *exc):
                return False
        return _Response()


# --- the adapter ---------------------------------------------------------------------------

def test_the_signature_covers_timestamp_and_the_exact_body(monkeypatch):
    captured = _Captured()
    monkeypatch.setattr("urllib.request.urlopen", captured)

    HermesWebhook(base_url="http://agent:8644", secret=SECRET).notify(
        route="invoice-closed", body={"cycle_key": "dh_invoice_2026_012", "event": "cycle_completed"})

    request = captured.request
    assert request.full_url == "http://agent:8644/webhooks/invoice-closed"
    stamp = request.get_header("X-webhook-timestamp")
    signature = request.get_header("X-webhook-signature-v2")

    # Recomputed over the bytes that were actually sent, not over a re-serialised dict.
    expected = hmac.new(SECRET.encode(), stamp.encode() + b"." + request.data,
                        hashlib.sha256).hexdigest()
    assert signature == expected
    # Upstream rejects body-only V1 as replayable, so the timestamp is not optional.
    assert stamp.isdigit()


def test_the_body_sent_is_the_body_signed(monkeypatch):
    """The failure this prevents: signing `json.dumps(body)` and sending a second dump."""
    captured = _Captured()
    monkeypatch.setattr("urllib.request.urlopen", captured)
    body = {"zebra": 1, "alpha": 2, "cycle_key": "c"}
    HermesWebhook(base_url="http://agent:8644", secret=SECRET).notify(route="r", body=body)
    assert json.loads(captured.request.data) == body


@pytest.mark.parametrize("body, said", [
    ({"cycle_key": "dh_invoice_2026_012", "event": "cycle_completed"}, "dh_invoice_2026_012"),
    # A service's post has no cycle: it used to be logged as "told the agent about None".
    ({"event": "hours_complete", "event_type": "hours_complete", "timesheet": "home"},
     "hours_complete"),
    ({"amount": "625"}, "a fact"),
])
def test_the_log_line_names_what_was_sent_and_its_route_never_none(monkeypatch, caplog, body,
                                                                   said):
    monkeypatch.setattr("urllib.request.urlopen", _Captured())
    with caplog.at_level("INFO", logger="reconciler.adapters.agent"):
        HermesWebhook(base_url="http://agent:8644", secret=SECRET).notify(
            route="cleaning-hours-reset", body=body)
    (line,) = [record.getMessage() for record in caplog.records]
    assert line == f"told the agent about {said} on route cleaning-hours-reset (HTTP 202)"
    assert "None" not in line and "625" not in line


def test_an_http_refusal_raises_rather_than_recording_a_lie(monkeypatch):
    def refuse(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 401, "Unauthorized", {},
                                     __import__("io").BytesIO(b"bad signature"))

    monkeypatch.setattr("urllib.request.urlopen", refuse)
    with pytest.raises(RuntimeError, match="refused the notification"):
        HermesWebhook(base_url="http://agent:8644", secret=SECRET).notify(route="r", body={})


def test_an_unreachable_agent_raises(monkeypatch):
    def unreachable(request, timeout=None):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr("urllib.request.urlopen", unreachable)
    with pytest.raises(RuntimeError, match="unreachable"):
        HermesWebhook(base_url="http://agent:8644", secret=SECRET).notify(route="r", body={})


# --- the action ----------------------------------------------------------------------------

class _Recorder:
    def __init__(self):
        self.calls = []

    def notify(self, *, route, body):
        self.calls.append((route, body))


def test_the_action_sends_a_fact_and_no_prose():
    recorder = _Recorder()
    ctx = ActionContext(cycle=_cycle(), milestones={},
                        config={"route": "invoice-closed", "event": "cycle_completed"},
                        services=Services(agent=recorder))
    result = notify_action(ctx)

    route, body = recorder.calls[0]
    assert route == "invoice-closed"
    assert body == {"event": "cycle_completed", "process": "dreamhost_invoice",
                    "cycle_key": "dh_invoice_2026_012", "user_id": "rods"}
    # Composition belongs to the agent. Any free text here would move it back to the reconciler
    # and undo ADR 0012's second amendment.
    assert not any(isinstance(v, str) and " " in v for v in body.values())
    assert result["delivered"] is True


def test_the_action_refuses_without_a_channel():
    """Loud, not silent: a completion announced to nobody is invisible, which is worse."""
    ctx = ActionContext(cycle=_cycle(), milestones={}, config={"route": "r"},
                        services=Services())
    with pytest.raises(RuntimeError, match="no agent channel"):
        notify_action(ctx)


def test_the_action_refuses_without_a_route():
    ctx = ActionContext(cycle=_cycle(), milestones={}, config={},
                        services=Services(agent=_Recorder()))
    with pytest.raises(ValueError, match="route"):
        notify_action(ctx)


def test_a_dry_run_sends_nothing(monkeypatch):
    called = []
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: called.append(1))
    ConsoleAgent().notify(route="invoice-closed", body={"cycle_key": "c"})
    assert called == []


# --- the definition ------------------------------------------------------------------------

def test_the_announcement_precedes_housekeeping():
    """Guards the DAG, and this is the assertion that corrected the design.

    The announcement first sat AFTER the archive stages, which reads as "announce when
    everything is done" and is wrong: a pass ends at the first raise, and the archives are last
    precisely so they can never stop the invoice. After them, a label-relay outage would
    silently cost the owner the one message they want. The fact they care about — the money
    arrived — is true at `payment_processed`.
    """
    import pathlib

    from reconciler.definition import load_definitions

    processes = pathlib.Path(__file__).resolve().parents[1] / "processes"
    invoice = next(d for d in load_definitions(processes) if d.name == "dreamhost_invoice")
    order = [s.name for s in invoice.stages]
    announce = next(s for s in invoice.stages if s.name == "completion_announced")

    assert announce.action == "agent.notify"
    assert announce.after == ["payment_processed"]
    archives = [s.name for s in invoice.stages if s.action == "gmail.archive"]
    assert all(order.index("completion_announced") < order.index(a) for a in archives), (
        "housekeeping must not be able to block the announcement")
