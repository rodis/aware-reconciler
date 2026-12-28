"""`register_tool` — how a service hands the agent something it can do.

The same idea as `actions.register_action`: a decorator, a name, and a refusal to register the
same name twice. Every service's tools end up in ONE list the agent reads, so:

- **a duplicate name is an error at import**, never a silent shadowing of one service's tool by
  another's — the process does not start, and the traceback names the tool;
- **a tool's name carries its service's noun** (`record_cleaning_hours`, not `record_hours`).

A tool is a function of its arguments and recorded state: `fn(arguments: dict) -> dict`. No
session, nothing remembered between calls. It says no in one of two ways, and the server turns
both into an error the agent can relay:

- `Refusal` — the tool will not do THIS (a bad argument, a rule of the service);
- `Unavailable` — the tool cannot do ANYTHING right now, because its own config or secrets are
  absent. That is raised on call, never at import: one service's missing secret must not stop
  the process, or it takes every other service's tools down with it.

This module imports nothing of the reconciler. It knows no service and no transport.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Callable

ToolFunction = Callable[[dict], dict]

# What MCP clients accept without argument. Checked here so a bad name fails at import too.
NAME_PATTERN = r"^[a-z][a-z0-9_]{2,63}$"


class Refusal(Exception):
    """The tool will not do this, and the message says why in words the agent can relay."""


class Unavailable(Exception):
    """The tool cannot run at all: its config or secrets are missing. The message names what."""


@dataclasses.dataclass(frozen=True)
class Tool:
    name: str
    description: str
    input_schema: dict
    fn: ToolFunction

    def listing(self) -> dict:
        """The entry `tools/list` returns."""
        return {"name": self.name, "description": self.description,
                "inputSchema": self.input_schema}


class Registry:
    """A set of tools, in registration order. The process uses `DEFAULT`; tests build their own."""

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register_tool(self, name: str, description: str,
                      input_schema: dict) -> Callable[[ToolFunction], ToolFunction]:
        if not isinstance(name, str) or not re.match(NAME_PATTERN, name):
            raise ValueError(f"tool name {name!r} must match {NAME_PATTERN}")
        if not isinstance(description, str) or not description.strip():
            raise ValueError(f"tool {name!r} needs a description: it is all the agent is told")
        if not isinstance(input_schema, dict) or input_schema.get("type") != "object":
            raise ValueError(f"tool {name!r}: input_schema must be a JSON Schema of type object")

        def wrap(fn: ToolFunction) -> ToolFunction:
            if name in self._tools:
                other = self._tools[name].fn
                raise ValueError(
                    f"tool {name!r} is already registered by {other.__module__}.{other.__name__}; "
                    "tool names share one list, so each carries its service's noun")
            self._tools[name] = Tool(name, description, input_schema, fn)
            return fn
        return wrap

    def tools(self) -> list[Tool]:
        return list(self._tools.values())

    def names(self) -> list[str]:
        return list(self._tools)

    def get(self, name) -> Tool | None:
        return self._tools.get(name) if isinstance(name, str) else None


DEFAULT = Registry()
register_tool = DEFAULT.register_tool
