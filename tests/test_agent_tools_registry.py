"""`register_tool`: one list of tools for every service, and no silent shadowing in it."""

import importlib
import sys

import pytest

from reconciler.agent_tools import registry
from reconciler.agent_tools.registry import Registry

SCHEMA = {"type": "object", "properties": {}, "additionalProperties": False}


def test_a_registered_tool_is_listed_with_what_it_was_registered_with():
    tools = Registry()

    @tools.register_tool("read_some_thing", "Reads the thing.", SCHEMA)
    def read(arguments):
        return {"read": True}

    assert tools.names() == ["read_some_thing"]
    tool = tools.get("read_some_thing")
    assert tool.listing() == {"name": "read_some_thing", "description": "Reads the thing.",
                              "inputSchema": SCHEMA}
    assert tool.fn is read and read({}) == {"read": True}          # the function is untouched
    assert tools.get("write_some_thing") is None and tools.get(None) is None
    assert tools.get(["read_some_thing"]) is None


def test_tools_are_listed_in_registration_order():
    tools = Registry()
    for name in ("zeta_tool", "alpha_tool", "mid_tool"):
        tools.register_tool(name, "x", SCHEMA)(lambda arguments: {})
    assert [t.name for t in tools.tools()] == ["zeta_tool", "alpha_tool", "mid_tool"]


def test_a_duplicate_name_is_refused_and_the_first_registration_stands():
    tools = Registry()

    @tools.register_tool("record_some_hours", "The first service's.", SCHEMA)
    def first(arguments):
        return {}

    with pytest.raises(ValueError, match="'record_some_hours' is already registered") as caught:
        @tools.register_tool("record_some_hours", "A second service's.", SCHEMA)
        def second(arguments):
            return {}

    assert "first" in str(caught.value)                  # names who holds it
    assert tools.get("record_some_hours").fn is first
    assert len(tools.tools()) == 1


def test_a_duplicate_tool_name_fails_at_import(tmp_path, monkeypatch):
    """The real registry, and a module that would shadow a real tool: importing it raises, so
    the server process — which imports every tools module before it listens — never starts."""
    from reconciler.agent_tools import cleaning_timesheet

    held = registry.DEFAULT.get("record_cleaning_hours")
    assert held.fn is cleaning_timesheet.record_cleaning_hours
    (tmp_path / "shadowing_tools.py").write_text(
        "from reconciler.agent_tools.registry import register_tool\n"
        "@register_tool('record_cleaning_hours', 'Another service, same name.',\n"
        "               {'type': 'object'})\n"
        "def record_cleaning_hours(arguments):\n"
        "    return {'recorded': 'somewhere else'}\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "shadowing_tools", raising=False)
    with pytest.raises(ValueError, match="already registered by "
                                         "reconciler.agent_tools.cleaning_timesheet"):
        importlib.import_module("shadowing_tools")
    assert registry.DEFAULT.get("record_cleaning_hours") is held
    assert registry.DEFAULT.names()[:3] == ["get_cleaning_timesheet", "record_cleaning_hours",
                                            "record_cleaning_payment"]
    assert len(registry.DEFAULT.names()) == len(set(registry.DEFAULT.names()))


@pytest.mark.parametrize("name", ["", "x", "Record_Hours", "record-hours", "record hours",
                                  "1record", None, "a" * 65])
def test_a_name_an_mcp_client_might_reject_fails_at_registration(name):
    with pytest.raises(ValueError, match="tool name"):
        Registry().register_tool(name, "x", SCHEMA)


@pytest.mark.parametrize("description, schema", [("", SCHEMA), ("   ", SCHEMA), (None, SCHEMA),
                                                 ("x", None), ("x", {}), ("x", {"type": "array"})])
def test_a_tool_needs_a_description_and_an_object_schema(description, schema):
    with pytest.raises(ValueError):
        Registry().register_tool("some_tool", description, schema)


def test_the_two_ways_a_tool_says_no_are_distinct():
    assert not issubclass(registry.Refusal, registry.Unavailable)
    assert not issubclass(registry.Unavailable, registry.Refusal)
    assert registry.register_tool == registry.DEFAULT.register_tool
