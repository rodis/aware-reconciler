"""What the agent can do — the whole list, one import per service.

Importing a service's tools module registers its tools (`registry.register_tool`); this file
is where that happens for the running server, exactly as `controllers/entrypoint.py` is for
the operator. Explicit, not discovered: every tool the agent holds is readable here and a new
one arrives in a reviewed diff.

To add a service's tools: write `agent_tools/<service>.py`, add its import below. See
"Adding a service" in the README.
"""

from reconciler.agent_tools import cleaning_timesheet  # noqa: F401
from reconciler.agent_tools import invoice  # noqa: F401
