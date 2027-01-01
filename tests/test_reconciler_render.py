"""Tests for the invoice PDF payload (ADR 0012).

The template's field names and formats are a contract with a document a human signs and sends,
so they are pinned exactly. Getting `invoice_number` or `currency` wrong produces a plausible,
wrong invoice — the worst kind.
"""

import json

import pytest

from reconciler.actions import ActionContext, Services, build_action
from reconciler.actions.render import build_invoice_data, output_file_name
from reconciler.adapters.craftmypdf import CraftMyPdf
from reconciler.core import Cycle, Milestone

CONFIG = {"template_id": "tmpl_example", "currency": "USD", "rate_per_hour": 100,
          "worked_item_name": "Amount"}


def _cycle(**context):
    base = {"invoice_number": 8,
            "worked_period": {"start": "2026-07-01", "end": "2026-07-31"}}
    base.update(context)
    return Cycle(key="dh_invoice_2026_008", process="dreamhost_invoice", user_id="rods",
                 opened_at=1786883655, context=base)


TEMPLATE = "dh_invoice_{year}_{seq:03d}"


def _ctx(cycle=None, lines=None, hours=184, services=None, config=None, template=TEMPLATE):
    payload = {"lines": lines if lines is not None else [
        {"description": "Consulting, July 2026", "amount": "18400", "kind": "worked_days"}]}
    if hours is not None:
        payload["hours"] = hours
    return ActionContext(cycle=cycle or _cycle(),
                         milestones={"computed_lines": Milestone("computed_lines", 1, payload)},
                         config=config or CONFIG,
                         services=services or Services(),
                         cycle_key_template=template)


# --- the fields the template prints ---------------------------------------------------------

def test_the_invoice_number_is_zero_padded_and_year_suffixed():
    """Sequence 8 prints as 08-2026. It LOOKS month-shaped, which is how the old design got
    confused — the sequence is per-year, and the format is presentation only."""
    assert build_invoice_data(_ctx())["invoice_number"] == "08-2026"


# 2027-01-01 09:00 UTC, when the schedule opens the cycle that bills December.
JANUARY_FIRST = 1798794000


def _december_opened_in_january(key="dh_invoice_2027_001", seq=1, opened_at=JANUARY_FIRST):
    return Cycle(key=key, process="dreamhost_invoice", user_id="rods", opened_at=opened_at,
                 context={"invoice_number": seq,
                          "worked_period": {"start": "2026-12-01", "end": "2026-12-31"}})


def test_december_invoiced_in_january_is_numbered_in_the_new_year():
    """The live bug of 2027-01-01: `dh_invoice_2027_001` printed 01-2026, the year of the
    worked period. The number belongs to the year in the cycle key; only the DATE and the
    month are December's."""
    data = build_invoice_data(_ctx(cycle=_december_opened_in_january()))

    assert data["invoice_number"] == "01-2027"
    assert data["invoice_date"] == "Thursday, 31 December 2026"
    assert data["month"] == "December 2026"


def test_the_year_is_the_keys_even_when_the_cycle_is_opened_late_or_by_hand():
    """Not the open date either: a 2026 key opened by hand in January is still a 2026 number."""
    late = _december_opened_in_january(key="dh_invoice_2026_099", seq=99)
    assert build_invoice_data(_ctx(cycle=late))["invoice_number"] == "99-2026"


def test_a_key_the_template_cannot_reproduce_is_loud():
    """A plausible wrong number is the worst outcome, so no year is guessed."""
    odd = _december_opened_in_january(key="dh_invoice_2027_001", seq=2)
    with pytest.raises(RuntimeError, match="which year"):
        build_invoice_data(_ctx(cycle=odd))


def test_the_real_world_hands_the_action_the_key_template():
    """The whole path for the live cycle: definition -> RealWorld -> the number rendered."""
    from pathlib import Path

    from reconciler.definition import load_definitions
    from reconciler.world import RealWorld
    processes = Path(__file__).resolve().parents[1] / "processes"
    definition = next(d for d in load_definitions(processes) if d.name == "dreamhost_invoice")
    sent = {}

    class Pdf:
        def render(self, *, template_id, data, output_file=None):
            sent.update(data=data, output_file=output_file)
            return LIVE_SHAPE

    world = RealWorld(definition, sink=None, services=Services(pdf=Pdf()))
    lines = Milestone("computed_lines", 1, {"hours": 184, "lines": [
        {"description": "Consulting, December 2026", "amount": "18032", "kind": "worked_days"}]})
    result = world.act("craftmypdf.render", _december_opened_in_january(),
                       {"computed_lines": lines}, stage="invoice_generated")

    assert result["invoice_number"] == "01-2027"
    assert sent["data"]["invoice_number"] == "01-2027"
    assert sent["output_file"] == "Inv. n. 1 - The DreamHost, Inc.pdf"


def test_the_invoice_is_dated_to_the_end_of_the_worked_period():
    """Not to the render day: a re-run weeks later must print the date it replaced."""
    assert build_invoice_data(_ctx())["invoice_date"] == "Friday, 31 July 2026"


def test_the_month_comes_from_the_period_not_the_render_day():
    assert build_invoice_data(_ctx())["month"] == "July 2026"


def test_hours_and_rate_travel_as_their_own_fields():
    data = build_invoice_data(_ctx())
    assert data["worked_hours"] == 184
    assert data["rate_per_hour"] == "100.00"


def test_the_rate_can_be_derived_from_the_day_rate():
    config = {**CONFIG}
    del config["rate_per_hour"]
    config.update({"day_rate": 800, "hours_per_day": 8})
    assert build_invoice_data(_ctx(config=config))["rate_per_hour"] == "100.00"


# --- items -----------------------------------------------------------------------------------

def test_the_computed_line_prints_as_a_bare_amount():
    # Its description would only repeat what the template already says in prose.
    items = build_invoice_data(_ctx())["items"]
    assert items[0] == {"name": "Amount", "currency": "USD", "value": "18,400.00"}


def test_manual_lines_keep_their_own_descriptions():
    items = build_invoice_data(_ctx(lines=[
        {"description": "Consulting, July 2026", "amount": "18400", "kind": "worked_days"},
        {"description": "Coursera Annual sbscription", "amount": "239.4", "kind": "manual"},
    ]))["items"]
    assert [i["name"] for i in items] == ["Amount", "Coursera Annual sbscription", "VAT"]


def test_vat_is_always_present_and_always_zero():
    """Exempt as an export of services, but the template requires the row."""
    for lines in ([], [{"description": "Bonus", "amount": "2000", "kind": "manual"}]):
        items = build_invoice_data(_ctx(lines=lines))["items"]
        assert items[-1] == {"name": "VAT", "currency": "USD", "value": "0.00"}


def test_vat_is_not_a_process_line_and_does_not_reach_the_total():
    """It is a rendering requirement, not a fact. A zero VAT *line* would inflate line_count
    and put a spurious row in the approval mail."""
    data = build_invoice_data(_ctx())
    assert data["grand_total"] == "18,400.00"
    assert data["items"][-1]["value"] == "0.00"     # VAT contributes nothing


def test_a_bonus_invoice_renders_with_no_worked_period():
    cycle = Cycle(key="dh_invoice_2026_009", process="dreamhost_invoice", user_id="rods",
                  opened_at=1786883655, context={"invoice_number": 9})
    data = build_invoice_data(_ctx(
        cycle=cycle, hours=None,
        lines=[{"description": "Christmas bonus", "amount": "2000", "kind": "manual"}]))

    assert data["invoice_number"] == "09-2026"
    assert data["worked_hours"] == 0
    assert [i["name"] for i in data["items"]] == ["Christmas bonus", "VAT"]
    assert data["invoice_date"].endswith("2026")     # falls back to the cycle open date


def test_money_crosses_the_wire_as_a_formatted_string():
    """JSON numbers drop trailing zeros, so 18400.00 printed as "18400", 239.40 as "239.4" and
    0.00 as "0" — three shapes in one column of a document a client reads. Formatting here also
    means the Decimal never becomes a float, so exactness survives to the page."""
    data = build_invoice_data(_ctx(lines=[
        {"description": "Conference", "amount": "1,234.50", "kind": "manual"},
        {"description": "Rounding", "amount": "0.1", "kind": "manual"}]))

    assert [i["value"] for i in data["items"]] == ["1,234.50", "0.10", "0.00"]
    assert data["grand_total"] == "1,234.60"
    assert json.dumps(data)          # must be serialisable — Decimal would not be


def test_hours_stay_a_number():
    # A count, not money. Formatting it would print "184.00" hours.
    assert build_invoice_data(_ctx())["worked_hours"] == 184


# --- the API adapter ---------------------------------------------------------------------------

class _Response:
    def __init__(self, payload):
        self._payload = json.dumps(payload).encode()

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


LIVE_SHAPE = {"status": "success", "file": "https://s3/output.pdf?X-Amz-Expires=604800",
              "transaction_ref": "75e710a8", "total_pages": 1, "file_size": 69353,
              "template_id": "tmpl_example"}


def test_the_request_carries_a_seven_day_expiration(monkeypatch):
    """The API default is 300 SECONDS — a link dead before the approval mail is read."""
    import urllib.request
    seen = {}

    def fake(request, timeout=None):
        seen["body"] = json.loads(request.data)
        seen["headers"] = dict(request.headers)
        return _Response(LIVE_SHAPE)

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    CraftMyPdf(api_key="k").render(template_id="t", data={"a": 1})

    assert seen["body"]["expiration"] == 10080          # minutes = 7 days
    assert seen["body"]["export_type"] == "json"
    assert seen["headers"]["X-api-key"] == "k"
    # Cloudflare 403s urllib's default UA with error code 1010 — see adapters.craftmypdf.
    assert "urllib" not in seen["headers"]["User-agent"]


def test_the_render_action_records_what_it_sent(monkeypatch):
    """The URL expires; the payload does not. A disputed invoice is only explicable if what
    was sent is stored beside what came back."""
    class FakePdf:
        def render(self, *, template_id, data, output_file=None):
            return LIVE_SHAPE

    result = build_action("craftmypdf.render")(_ctx(services=Services(pdf=FakePdf())))

    assert result["invoice_number"] == "08-2026"
    assert result["transaction_ref"] == "75e710a8"
    assert result["sent"]["grand_total"] == "18,400.00"
    assert "output_file" not in result


# --- the name the PDF downloads under --------------------------------------------------------

NAMED = {**CONFIG, "output_file": "Inv. n. {number} - The DreamHost, Inc.pdf"}


class _NamedPdf:
    def __init__(self):
        self.calls = []

    def render(self, *, template_id, data, output_file=None):
        self.calls.append(output_file)
        return LIVE_SHAPE


def test_the_pdf_is_named_after_the_plain_invoice_number():
    """A plain integer: no leading zero and no year, unlike the 08-2026 the template prints."""
    pdf = _NamedPdf()
    result = build_action("craftmypdf.render")(_ctx(services=Services(pdf=pdf), config=NAMED))

    assert pdf.calls == ["Inv. n. 8 - The DreamHost, Inc.pdf"]
    assert result["output_file"] == "Inv. n. 8 - The DreamHost, Inc.pdf"
    assert result["invoice_number"] == "08-2026"          # the printed number is untouched


@pytest.mark.parametrize("number, name", [
    (1, "Inv. n. 1 - The DreamHost, Inc.pdf"),
    ("01", "Inv. n. 1 - The DreamHost, Inc.pdf"),
    (12, "Inv. n. 12 - The DreamHost, Inc.pdf"),
])
def test_the_file_name_never_carries_a_leading_zero(number, name):
    assert output_file_name(_ctx(cycle=_cycle(invoice_number=number), config=NAMED)) == name


def test_no_configured_name_leaves_the_api_default():
    """Nothing is sent, so the API keeps its own `output.pdf`."""
    pdf = _NamedPdf()
    build_action("craftmypdf.render")(_ctx(services=Services(pdf=pdf)))
    assert pdf.calls == [None]


def test_a_pattern_naming_an_unknown_field_is_loud():
    """Not a file called `Inv {year}.pdf` — and no render is spent finding out."""
    pdf = _NamedPdf()
    with pytest.raises(KeyError):
        build_action("craftmypdf.render")(
            _ctx(services=Services(pdf=pdf), config={**CONFIG, "output_file": "Inv {year}.pdf"}))
    assert pdf.calls == []


def test_a_name_with_a_path_in_it_is_refused():
    with pytest.raises(ValueError, match="not a file name"):
        output_file_name(_ctx(config={**CONFIG, "output_file": "invoices/{number}.pdf"}))


def test_the_request_carries_the_file_name_only_when_one_is_given(monkeypatch):
    import urllib.request
    bodies = []

    def fake(request, timeout=None):
        bodies.append(json.loads(request.data))
        return _Response(LIVE_SHAPE)

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    CraftMyPdf(api_key="k").render(template_id="t", data={},
                                   output_file="Inv. n. 1 - The DreamHost, Inc.pdf")
    CraftMyPdf(api_key="k").render(template_id="t", data={})

    assert bodies[0]["output_file"] == "Inv. n. 1 - The DreamHost, Inc.pdf"
    assert "output_file" not in bodies[1]


def test_the_real_definition_names_the_invoice_pdf():
    from pathlib import Path

    import yaml
    path = Path(__file__).resolve().parents[1] / "processes" / "dreamhost_invoice.yml"
    stages = {s["name"]: s for s in yaml.safe_load(path.read_text())["stages"]}
    config = stages["invoice_generated"]["config"]
    ctx = _ctx(cycle=_cycle(invoice_number=1), config=config)
    assert output_file_name(ctx) == "Inv. n. 1 - The DreamHost, Inc.pdf"


def test_a_missing_template_id_is_loud():
    class FakePdf:
        def render(self, **kw):
            raise AssertionError("must not be called")

    with pytest.raises(KeyError):
        build_action("craftmypdf.render")(
            _ctx(services=Services(pdf=FakePdf()), config={"currency": "USD"}))


def test_an_api_error_status_raises(monkeypatch):
    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda r, timeout=None: _Response({"status": "error",
                                                           "message": "bad template"}))
    with pytest.raises(RuntimeError, match="refused"):
        CraftMyPdf(api_key="k").render(template_id="t", data={})


def test_an_http_error_is_never_retried(monkeypatch):
    """A response means the API answered and a render may already be billed. Only
    connect-level failures — where nothing arrived — are safe to repeat."""
    import urllib.error
    import urllib.request
    calls = {"n": 0}

    def refused(request, timeout=None):
        calls["n"] += 1
        raise urllib.error.HTTPError(request.full_url, 402, "Payment Required", {}, None)

    monkeypatch.setattr(urllib.request, "urlopen", refused)
    with pytest.raises(RuntimeError, match="402"):
        CraftMyPdf(api_key="k").render(template_id="t", data={})
    assert calls["n"] == 1
