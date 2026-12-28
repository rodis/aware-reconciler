"""The agent-tools service: every tool the agent may call, served from one place.

One Deployment, one hostname, one token and one registration on the agent's side — paid for
once (owner, 2026-12-28). A service adds its tools the way it adds its controller to the
operator: a module, and a line in `entrypoint.py`.

- `registry.py` — `register_tool`, and the two errors a tool raises to say no.
- `server.py` — the transport and nothing else. It knows no service.
- `entrypoint.py` — the list of services, one import each.
- every other module here — one service's tools.

Importing this package registers nothing; importing `entrypoint` registers everything.
"""
