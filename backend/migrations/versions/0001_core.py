"""Ideas, batches, task queue, executions, commands and ordered events."""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE DOMAIN sha256_hex AS text CHECK (VALUE ~ '^[0-9a-f]{64}$')")
    op.execute("""
        CREATE TYPE task_stage AS ENUM
          ('evaluate','plan','assets','develop','test','judge','package','verify')
    """)
    op.execute("""
        CREATE TABLE ideas (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          title text NOT NULL,
          description text NOT NULL CHECK (btrim(description) <> ''),
          fingerprint sha256_hex NOT NULL UNIQUE,
          tags text[] NOT NULL DEFAULT '{}',
          created_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute("""
        CREATE TABLE idea_sources (
          source_key text NOT NULL,
          source_kind text NOT NULL CHECK (source_kind IN ('csv','json','manual','ai')),
          origin jsonb NOT NULL DEFAULT '{}',
          source_no text NOT NULL,
          idea_id uuid NOT NULL REFERENCES ideas,
          raw_description text NOT NULL,
          prior_uses integer NOT NULL DEFAULT 0 CHECK (prior_uses >= 0),
          imported_at timestamptz NOT NULL DEFAULT now(),
          PRIMARY KEY (source_key, source_no)
        )
    """)
    op.execute("CREATE INDEX sources_by_idea ON idea_sources (idea_id)")
    op.execute("CREATE INDEX ideas_by_tag ON ideas USING gin (tags)")
    op.execute("""
        CREATE TABLE batches (
          id uuid PRIMARY KEY,
          request_hash sha256_hex NOT NULL,
          mode text NOT NULL DEFAULT 'interactive'
            CHECK (mode IN ('interactive','automatic','staged')),
          gates task_stage[] NOT NULL DEFAULT '{}',
          selection_limit integer CHECK (selection_limit > 0),
          budget numeric(18,6) CHECK (budget >= 0),
          currency text,
          created_at timestamptz NOT NULL DEFAULT now(),
          CHECK (budget IS NULL OR currency IS NOT NULL),
          CHECK ((mode = 'staged') = (cardinality(gates) > 0)),
          CHECK (gates <@ ARRAY['plan','test','judge']::task_stage[])
        )
    """)
    op.execute("""
        CREATE TABLE games (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          idea_id uuid NOT NULL REFERENCES ideas,
          title text NOT NULL,
          created_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute("CREATE INDEX games_by_idea ON games (idea_id)")
    op.execute("""
        CREATE TABLE tasks (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          batch_id uuid NOT NULL REFERENCES batches,
          game_id uuid NOT NULL REFERENCES games,
          status text NOT NULL DEFAULT 'queued' CHECK (status IN
            ('queued','running','waiting_selection','waiting_approval','paused',
             'needs_review','skipped','shelved','delivered','cancelled','failed')),
          stage task_stage NOT NULL DEFAULT 'evaluate',
          phase text NOT NULL DEFAULT 'prototype' CHECK (phase IN ('prototype','polish')),
          req_no integer NOT NULL DEFAULT 1 CHECK (req_no > 0),
          step_no bigint NOT NULL DEFAULT 1 CHECK (step_no > 0),
          active_run_id uuid,
          lease_until timestamptz,
          ready_at timestamptz NOT NULL DEFAULT now(),
          admitted_at timestamptz,
          reason text,
          resume_data jsonb NOT NULL DEFAULT '{}',
          event_seq bigint NOT NULL DEFAULT 0 CHECK (event_seq >= 0),
          created_at timestamptz NOT NULL DEFAULT now(),
          UNIQUE (batch_id, game_id), UNIQUE (id, game_id),
          CHECK ((status = 'running') = (active_run_id IS NOT NULL)),
          CHECK ((status = 'running') = (lease_until IS NOT NULL))
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX one_open_task_per_game ON tasks (game_id)
          WHERE status NOT IN ('skipped','shelved','delivered','cancelled','failed')
    """)
    op.execute("CREATE INDEX queue_ready ON tasks (ready_at, id) WHERE status = 'queued'")
    op.execute("CREATE INDEX queue_expired ON tasks (lease_until) WHERE status = 'running'")
    op.execute("CREATE INDEX batch_progress ON tasks (batch_id, status)")
    op.execute("""
        CREATE TABLE requirements (
          task_id uuid NOT NULL,
          game_id uuid NOT NULL,
          req_no integer NOT NULL CHECK (req_no > 0),
          user_text text NOT NULL,
          constraints_json jsonb NOT NULL DEFAULT '[]',
          created_at timestamptz NOT NULL DEFAULT now(),
          PRIMARY KEY (task_id, req_no),
          FOREIGN KEY (task_id, game_id) REFERENCES tasks (id, game_id)
        )
    """)
    op.execute("""
        ALTER TABLE tasks ADD CONSTRAINT fk_task_requirement FOREIGN KEY (id, req_no)
          REFERENCES requirements (task_id, req_no) DEFERRABLE INITIALLY DEFERRED
    """)
    op.execute("""
        CREATE TABLE runs (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          task_id uuid NOT NULL,
          req_no integer NOT NULL,
          step_no bigint NOT NULL CHECK (step_no > 0),
          stage task_stage NOT NULL,
          phase text NOT NULL CHECK (phase IN ('prototype','polish')),
          worker_id text NOT NULL,
          status text NOT NULL DEFAULT 'running' CHECK (status IN
            ('running','completed','interrupted','expired','obsolete','error')),
          thread_id text NOT NULL,
          checkpoint_id text,
          result jsonb,
          started_at timestamptz NOT NULL DEFAULT now(),
          finished_at timestamptz,
          FOREIGN KEY (task_id, req_no) REFERENCES requirements,
          UNIQUE (task_id, id), UNIQUE (task_id, req_no, id),
          UNIQUE (task_id, req_no, step_no, id),
          CHECK ((status = 'running') = (finished_at IS NULL))
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX one_running_attempt ON runs (task_id) WHERE status = 'running'
    """)
    op.execute("""
        ALTER TABLE tasks ADD CONSTRAINT fk_task_active_run FOREIGN KEY (id, req_no, step_no, active_run_id)
          REFERENCES runs (task_id, req_no, step_no, id) DEFERRABLE INITIALLY DEFERRED
    """)
    op.execute("""
        CREATE TABLE decisions (
          run_id uuid PRIMARY KEY REFERENCES runs,
          kind text NOT NULL,
          outcome text NOT NULL,
          rationale text NOT NULL,
          evidence jsonb NOT NULL DEFAULT '{}',
          CHECK ((kind = 'selection' AND outcome IN ('recommend','skip')) OR
                 (kind = 'prototype' AND outcome IN ('polish','adjust','shelve')))
        )
    """)
    op.execute("""
        CREATE TABLE operations (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          task_id uuid NOT NULL,
          req_no integer NOT NULL,
          step_no bigint NOT NULL,
          first_run_id uuid NOT NULL,
          op_key text NOT NULL,
          input_hash sha256_hex NOT NULL,
          provider text NOT NULL,
          external_id text,
          status text NOT NULL CHECK (status IN
            ('reserved','submitted','unknown','succeeded','failed','cancelled')),
          reserved_cost numeric(18,6) NOT NULL DEFAULT 0 CHECK (reserved_cost >= 0),
          actual_cost numeric(18,6) CHECK (actual_cost >= 0),
          result jsonb,
          updated_at timestamptz NOT NULL DEFAULT now(),
          UNIQUE (task_id, req_no, step_no, op_key),
          UNIQUE (provider, external_id),
          FOREIGN KEY (task_id, req_no, step_no, first_run_id)
            REFERENCES runs (task_id, req_no, step_no, id)
        )
    """)
    op.execute("""
        CREATE TABLE commands (
          task_id uuid NOT NULL REFERENCES tasks,
          command_id uuid NOT NULL,
          kind text NOT NULL CHECK (kind IN
            ('change','rollback','pause','resume','approve','cancel','resolve')),
          payload jsonb NOT NULL,
          status text NOT NULL CHECK (status IN ('received','applied','rejected')),
          receipt jsonb NOT NULL,
          created_at timestamptz NOT NULL DEFAULT now(),
          PRIMARY KEY (task_id, command_id)
        )
    """)
    op.execute("""
        CREATE TABLE events (
          task_id uuid NOT NULL REFERENCES tasks,
          seq bigint NOT NULL CHECK (seq > 0),
          run_id uuid,
          kind text NOT NULL,
          payload jsonb NOT NULL,
          created_at timestamptz NOT NULL DEFAULT now(),
          PRIMARY KEY (task_id, seq),
          FOREIGN KEY (task_id, run_id) REFERENCES runs (task_id, id)
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE events, commands, operations, decisions")
    op.execute("ALTER TABLE tasks DROP CONSTRAINT fk_task_active_run")
    op.execute("DROP TABLE runs")
    op.execute("ALTER TABLE tasks DROP CONSTRAINT fk_task_requirement")
    op.execute("DROP TABLE requirements, tasks, games, batches, idea_sources, ideas")
    op.execute("DROP TYPE task_stage")
    op.execute("DROP DOMAIN sha256_hex")
