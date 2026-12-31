# aware-reconciler

A **process tier**: long-running, multi-step processes described as data and advanced by a
reconciler that is a *pure function of the milestones recorded so far*.

It is the scheduling and reconciliation half of [Aware](https://github.com/rodis/inference), split
out into its own repo. The other half — the inference engine that derives high-level events from
sensor data — stays there.

## The idea

A process is a YAML file. Each stage is either something the tier **does** (`act`) or something it
**waits for** (`await`):

```yaml
stages:
  - name: computed_lines
    kind: act
    action: lines.worked_days

  - name: invoice_approved
    kind: await
    after: [approval_requested]
    signal:
      source: classify
      from: accounting@example.com
      classify: >-
        Does this email approve the invoice?
```

`after` is a list, so a process is a DAG rather than a chain.

**The reconciler never remembers where it got to.** On every run it reads the milestones already
recorded, works out the frontier, and acts on it. That is the whole design, and most of what this
repo is worth reading for:

- **No resume tokens, no correlation IDs, no suspended-run state.** The saga problem is avoided
  rather than solved.
- **Every run is safe to repeat.** Re-running advances nothing that has already advanced, so a
  missed schedule is a latency problem, never a correctness one.
- **A missed `await` is self-healing.** If the fact it waits for shows up late, the next run sees it.

The one act that is *not* idempotent is opening a cycle — a second open mints a second cycle — so
opening is deliberately kept on a separate runner, and no schedule in this repo can do it.

## What it runs on

Argo Workflows `CronWorkflow`s on Kubernetes, invoking a plain CLI:

```
reconciler reconcile --process <name> [--dry-run]
reconciler sweep-tasks [--dry-run]
```

`--dry-run` writes nothing and sends nothing, and prints exactly what would have happened. It is
the intended way to read a process's current state.

State lives in MySQL (`migrations/*.sql`, applied in order by `scripts/mysql_migrate.py` — four
tables, no framework). A Postgres
adapter is also present; the two are interchangeable behind one `Store` seam, selected by
`RECONCILER_STORE`.

## The invoice asks in a topic, and the answer comes back through a tool

The DreamHost invoice asks the owner two things — are these figures right, is this PDF right —
and sends no mail to do it. Each question is posted to one of the agent's webhook routes
(`invoice-figures`, `invoice-pdf`), which deliver a fixed template into the invoice's own
Telegram topic: an amount the system computed is never composed by the agent. The owner then
answers the agent in plain words. The agent records each answer through the invoice tools — a
line added, a line withdrawn, the figures approved, the PDF approved — as one row in the
append-only `owner_answers` table (`migrations/002_owner_answers.sql`). On its next pass the
reconciler finds the recorded approval (`source: owner_answer`), records the stage itself,
stamped with the answer's time, and carries on. Every write names a `cycle_key` and is refused
unless that cycle is waiting at that gate, which is what keeps two open invoices apart.

## Observation is separate from action

The tier records what it does by POSTing milestones at an ingest gateway, the same way any other
producer does. It does not write to the timeline database and nothing downstream has to know it
exists. *The reconciler acts; Aware observes.*

That is what keeps this repo independent: the only coupling left to the rest of Aware is
`contracts/processes.json`, a generated projection of the definitions that the dashboard renders.
Producer renders it here, consumer verifies its copy.

## Layout

| path | |
| :-- | :-- |
| `processes/` | the definitions — data, not code |
| `src/reconciler/core.py` | `Cycle`, `Milestone`, and the ports. Imports nothing |
| `src/reconciler/adapters/` | the outside world: MySQL, Postgres, Gmail, the agent's webhook, LLM, PDF |
| `src/reconciler/actions/` | what an `act` stage can do |
| `src/reconciler/controllers/` | the operator: one Kopf controller per kind, listed in `entrypoint.py` |
| `src/reconciler/agent_tools/` | the agent-tools service: what the agent may call, listed in `entrypoint.py` |
| `migrations/` | numbered SQL, applied in order |
| `deploy/` | kustomize + the CronWorkflows |

```bash
uv sync --extra dev
uv run pytest
```

## Adding a service

Not everything here is a `processes/*.yml`. A **service** is a small rule of its own — the
cleaning timesheet asks how many hours were worked and records the answer in a spreadsheet — and
this repo is built so that adding one is code, not infrastructure. Two things run in the cluster
and both are shared:

| host | what a service registers with it | where |
| :-- | :-- | :-- |
| the operator | its controller | a line in `src/reconciler/controllers/entrypoint.py` |
| the agent-tools service | the tools the agent may call for it | a line in `src/reconciler/agent_tools/entrypoint.py` |

The agent-tools service is one Deployment (`aware-agent-tools`), one hostname, one bearer token
(`AGENT_TOOLS_TOKEN`) and one registration on the agent's side, speaking MCP over HTTP. Every
service's tools are in its one list.

The whole checklist, with the cleaning timesheet as the worked example:

1. **Its rule module, with tests.** Ports injected, returns a plan, performs nothing.
   *`src/reconciler/timesheet.py`, `tests/test_timesheet.py`.* An adapter beside it if it talks
   to something new (*`adapters/sheets.py`*).
2. **If it reconciles:** a controller module and a line in `controllers/entrypoint.py`; a CRD;
   the resource and its `/status` in the Role in `deploy/operator/rbac.yml`; the CRD and a sample
   object in `deploy/kustomization.yml`.
   *`controllers/cleaning_timesheet.py`, `deploy/crds/cleaningtimesheet.yml`,
   `deploy/operator/cleaningtimesheet-home.yml`.*
3. **If the agent acts for it:** a tools module and a line in `agent_tools/entrypoint.py`.
   *`agent_tools/cleaning_timesheet.py`, `agent_tools/invoice.py`.*
4. **Its secrets:** keys in Doppler (`kafka-aiven-credentials/reconciler`). The operator gets
   them by `envFrom` with no manifest change; the tools pod gets **one `secretKeyRef`
   each, `optional: true`,** in `deploy/operator/agent-tools.yml` — by name because it is the
   one pod the internet can reach, optional so a missing key cannot stop the other services. *`GOOGLE_SHEETS_SA_JSON`,
   `CLEANING_SPREADSHEET_ID`, `AGENT_TOOLS_MYSQL_DATABASE_URL`.*
5. **If it asks the owner something:** one route entry with its prompt in `infra-automation`'s
   `hermes_webhook_routes`, and one AWX run. This is the only step outside this repo.
   *The `cleaning-hours` route, and the two `cleaning-pay-*` routes.*
6. **If it talks in a long-lived topic:** a reset route for that topic, also in
   `hermes_webhook_routes`, and one post to it as the last step of an instance, so the topic's
   agent session ends with the work it served. Once per instance, recorded like every other
   act, and never in a pass that says something to the same topic.
   *`cleaning-hours-reset` and `cleaning-pay-reset`; the `reset:hours` and `reset:pay` rows of
   `_agent`.*

No new pod, hostname, token, image, pipeline or agent registration.

### Rules for a tools module

They are what keep one shared service from becoming one shared failure. Tests hold each of them
for the modules that exist; a new module should arrive with the same.

- **Register with `@register_tool(name, description, input_schema)`**
  (`agent_tools/registry.py`). The function takes the call's arguments as a `dict` and returns a
  `dict`.
- **The name carries the service's noun** — `record_cleaning_hours`, not `record_hours`. All
  tools share one list, and a duplicate name stops the process at import.
- **Pin the arguments in the schema** (`type`, `pattern`, `minimum`, `required`,
  `additionalProperties: false`) and check them again in the function. A description is not a
  constraint.
- **Resolve config and secrets on call, never at import.** If something is missing, raise
  `Unavailable` naming it — never its value. The tool still lists, and every other service's
  tools keep working. The only thing that stops the server starting is its own token.
- **Fail closed, and say so.** Raise `Refusal` with words the agent can relay to the owner; never
  return quietly having done nothing. One token opens every tool, so a tool's own refusals are
  what that token is worth — write them down in the module's docstring.
- **A tool is a function of its arguments and recorded state.** No session, nothing remembered
  between calls.
- **Import the rule; never a controller, never the reader** (`mcp_server.py`, which stays
  read-only by construction), never the server.
- **If it writes to MySQL, it has its own user and its own DSN**, never the operator's
  (`MYSQL_DATABASE_URL` can rewrite every milestone). The invoice's user holds SELECT and
  INSERT, no UPDATE or DELETE. DreamHost grants per database, not per table, so that INSERT
  reaches every table: the user cannot change or remove a recorded row, but the database would
  let it insert a milestone. The code is what does not — a tool never writes a milestone, it
  records what the owner said, and the reconciler decides what that means on its next pass.
- **If it needs the operator's object** (work days, the start date), mount that object as a file —
  a `configMapGenerator` entry in `deploy/kustomization.yml` over the same YAML the operator
  applies — rather than reading the Kubernetes API. The pod has no service-account token.

## A note on the example process

`processes/dreamhost_invoice.yml` is the real shape of a working process, with **placeholders where
the original carried commercial values** — the day rate and the template id in particular. It is
here to show what a non-trivial definition looks like, not to be run as-is: `lines.worked_days`
treats `day_rate` as required and never defaults it, so a wrong value produces a wrong invoice
rather than an error.

## Background

The design and the reasoning behind it are in ADR 0012 in the
[Aware repo](https://github.com/rodis/inference). Worth knowing before reading the code:

- **LLM classification lives here, not in the inference runtime.** Blocking I/O and
  non-determinism do not belong in a single-partition stream router.
- **Correction is re-run, never amend.** Voiding a cycle is terminal; the replacement takes a new
  key and inherits the number.
- **Every line-producing stage may produce zero lines**, or the definition language grows
  conditionals.
