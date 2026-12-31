-- What the owner answered about a cycle, as the agent recorded it (2026-12-31).
--
-- The invoice asks the owner twice — are these figures right, is this PDF right — and since
-- this migration it asks in a Telegram topic, where the owner answers the agent in plain
-- words. The agent turns each answer into ONE row here through the agent-tools service
-- (src/reconciler/agent_tools/invoice.py). The reconciler reads the rows back on its next
-- pass: the two approval gates are satisfied by them, and `manual_lines` is made of them.
--
-- APPEND-ONLY, and that is the whole design. Nothing here is ever updated or deleted: a
-- correction is a new row. A line added by mistake is not removed, it is WITHDRAWN by a later
-- row that names it. So the table is the conversation's outcome in the order it happened, and
-- the service that writes it needs INSERT and no UPDATE or DELETE.
--
-- WHAT THAT SERVICE'S MYSQL USER CAN DO, stated as it is and not as it was wished. It is the
-- one pod in the namespace the internet can reach, so it has a user of its own. DreamHost
-- grants privileges per DATABASE, not per table, so that user holds SELECT and INSERT on every
-- table of this database and no UPDATE or DELETE. It can therefore change or remove nothing
-- that is recorded — but it CAN insert a row anywhere, `milestones` and `cycles` included: a
-- milestone no stage has recorded yet (an approval, a `cycle_voided`) is within its reach.
-- Nothing in the database prevents that. What does is the code: the service's only INSERT is
-- the one into this table (src/reconciler/adapters/owner_answers.py, and a test holds it).
--
-- THIS IS NOT A MILESTONE, and the agent never writes one. A row says what the owner said; the
-- reconciler decides what that means for the process and records the milestone itself,
-- stamped with this row's `recorded_at` (core.EVIDENCE_TIME_KEY).
--
-- NOT MIRRORED TO THE EVENT LOG. Milestones also reach Neon through the gateway, which is what
-- keeps `milestones` reconstructible; these rows do not. What a cycle needs of them survives
-- anyway, because the gate's milestone carries the lines it was approved with.

CREATE TABLE owner_answers (
    -- The order answers were recorded in, and what a withdrawal names. Server-assigned.
    id           BIGINT        NOT NULL AUTO_INCREMENT,
    cycle_key    VARCHAR(64)   NOT NULL COLLATE utf8mb4_bin,
    -- One of: `line_added`, `line_withdrawn`, `figures_approved`, `pdf_approved`. A string and
    -- not an ENUM, so a fifth kind is a code change and not a schema change.
    kind         VARCHAR(32)   NOT NULL COLLATE utf8mb4_bin,
    -- Epoch seconds, as everywhere else in this schema (see 001).
    recorded_at  BIGINT        NOT NULL,
    -- `line_added` only. Prose, so the default collation.
    description  VARCHAR(255)  NULL,
    -- `line_added` only. Exact; may be negative (a deduction is a line like any other).
    amount       DECIMAL(14,2) NULL,
    -- `line_withdrawn` only: the `id` of the `line_added` row it takes back.
    withdraws    BIGINT        NULL,

    PRIMARY KEY (id),
    -- Every read is "the answers for this cycle, in order".
    KEY owner_answers_by_cycle (cycle_key, id),

    -- An answer about a cycle that does not exist is corrupt. CASCADE for the same reason as
    -- `milestones`: a purged cycle leaves no orphans.
    CONSTRAINT owner_answers_cycle FOREIGN KEY (cycle_key)
        REFERENCES cycles (cycle_key) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
