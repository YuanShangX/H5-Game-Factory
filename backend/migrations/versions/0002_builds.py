"""Plan snapshots, builds, assets and test evidence."""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE games ADD COLUMN playable_build_id uuid")
    op.execute("ALTER TABLE requirements ADD COLUMN base_build_id uuid")
    op.execute("""
        ALTER TABLE tasks ADD COLUMN plan_id uuid, ADD COLUMN candidate_build_id uuid,
            ADD CHECK (candidate_build_id IS NULL OR plan_id IS NOT NULL)
    """)
    op.execute("""
        CREATE TABLE plans (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          task_id uuid NOT NULL,
          req_no integer NOT NULL,
          run_id uuid NOT NULL,
          body jsonb NOT NULL,
          frozen_at timestamptz,
          UNIQUE (task_id, req_no, id),
          FOREIGN KEY (task_id, req_no, run_id) REFERENCES runs (task_id, req_no, id)
        )
    """)
    op.execute("""
        CREATE TABLE test_cases (
          plan_id uuid NOT NULL REFERENCES plans,
          case_key text NOT NULL,
          scope text NOT NULL CHECK (scope IN ('all','prototype','polish','package')),
          required boolean NOT NULL DEFAULT true,
          scenario jsonb NOT NULL,
          PRIMARY KEY (plan_id, case_key)
        )
    """)
    op.execute("""
        CREATE TABLE assets (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          path text NOT NULL,
          digest sha256_hex NOT NULL,
          source text NOT NULL,
          usage_terms text NOT NULL,
          permitted boolean NOT NULL DEFAULT false,
          operation_id uuid REFERENCES operations,
          created_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute("CREATE INDEX assets_by_digest ON assets (digest)")
    op.execute("""
        CREATE TABLE builds (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          game_id uuid NOT NULL,
          version_no integer NOT NULL CHECK (version_no > 0),
          task_id uuid NOT NULL,
          req_no integer NOT NULL,
          plan_id uuid NOT NULL,
          run_id uuid NOT NULL,
          kind text NOT NULL CHECK (kind IN ('preview','zip')),
          source_preview_id uuid,
          source_test_run_id uuid,
          CHECK ((kind = 'zip') = (source_test_run_id IS NOT NULL)),
          CHECK ((kind = 'zip') = (source_preview_id IS NOT NULL)),
          CHECK (source_preview_id IS DISTINCT FROM id),
          git_commit text NOT NULL,
          path text NOT NULL UNIQUE,
          digest sha256_hex NOT NULL,
          boot_ok boolean NOT NULL DEFAULT false,
          created_at timestamptz NOT NULL DEFAULT now(),
          FOREIGN KEY (task_id, game_id) REFERENCES tasks (id, game_id),
          FOREIGN KEY (task_id, req_no, plan_id) REFERENCES plans (task_id, req_no, id),
          FOREIGN KEY (task_id, req_no, run_id) REFERENCES runs (task_id, req_no, id),
          UNIQUE (game_id, version_no), UNIQUE (game_id, id),
          UNIQUE (task_id, req_no, plan_id, id),
          UNIQUE (task_id, req_no, plan_id, id, digest)
        )
    """)
    op.execute("""
        ALTER TABLE builds ADD CONSTRAINT fk_build_preview FOREIGN KEY (task_id, req_no, plan_id, source_preview_id)
          REFERENCES builds (task_id, req_no, plan_id, id)
    """)
    op.execute("""
        CREATE INDEX builds_by_source ON builds (source_preview_id) WHERE kind = 'zip'
    """)
    op.execute("""
        CREATE TABLE build_assets (
          build_id uuid NOT NULL REFERENCES builds,
          package_path text NOT NULL,
          asset_id uuid NOT NULL REFERENCES assets,
          PRIMARY KEY (build_id, package_path)
        )
    """)
    op.execute("CREATE INDEX asset_usage ON build_assets (asset_id)")
    op.execute("""
        ALTER TABLE requirements ADD CONSTRAINT fk_requirement_base FOREIGN KEY (game_id, base_build_id)
          REFERENCES builds (game_id, id)
    """)
    op.execute("""
        ALTER TABLE tasks ADD CONSTRAINT fk_task_plan FOREIGN KEY (id, req_no, plan_id)
          REFERENCES plans (task_id, req_no, id)
    """)
    op.execute("""
        ALTER TABLE tasks ADD CONSTRAINT fk_task_candidate FOREIGN KEY (id, req_no, plan_id, candidate_build_id)
          REFERENCES builds (task_id, req_no, plan_id, id)
    """)
    op.execute("""
        ALTER TABLE games ADD CONSTRAINT fk_game_playable FOREIGN KEY (id, playable_build_id)
          REFERENCES builds (game_id, id)
    """)
    op.execute("""
        CREATE TABLE test_runs (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          task_id uuid NOT NULL,
          req_no integer NOT NULL,
          plan_id uuid NOT NULL,
          build_id uuid NOT NULL,
          run_id uuid NOT NULL UNIQUE,
          observed_digest sha256_hex NOT NULL,
          scope text NOT NULL CHECK (scope IN ('prototype','polish','package')),
          environment jsonb NOT NULL,
          blockers jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(blockers) = 'array'),
          report_path text,
          sealed_at timestamptz,
          FOREIGN KEY (task_id, req_no, run_id) REFERENCES runs (task_id, req_no, id),
          FOREIGN KEY (task_id, req_no, plan_id, build_id, observed_digest)
            REFERENCES builds (task_id, req_no, plan_id, id, digest),
          UNIQUE (plan_id, id), UNIQUE (build_id, id),
          CHECK (sealed_at IS NULL OR report_path IS NOT NULL)
        )
    """)
    op.execute("""
        CREATE TABLE test_results (
          test_run_id uuid NOT NULL,
          plan_id uuid NOT NULL,
          case_key text NOT NULL,
          outcome text NOT NULL CHECK (outcome IN ('pass','fail','unknown')),
          actual jsonb NOT NULL,
          evidence_path text NOT NULL,
          PRIMARY KEY (test_run_id, case_key),
          FOREIGN KEY (plan_id, test_run_id) REFERENCES test_runs (plan_id, id),
          FOREIGN KEY (plan_id, case_key) REFERENCES test_cases (plan_id, case_key)
        )
    """)
    op.execute("""
        ALTER TABLE builds ADD CONSTRAINT fk_build_source_test FOREIGN KEY (source_preview_id, source_test_run_id)
          REFERENCES test_runs (build_id, id)
    """)


def downgrade() -> None:
    op.execute("ALTER TABLE games DROP COLUMN playable_build_id")
    op.execute("ALTER TABLE tasks DROP COLUMN candidate_build_id, DROP COLUMN plan_id")
    op.execute("ALTER TABLE requirements DROP COLUMN base_build_id")
    op.execute("ALTER TABLE builds DROP CONSTRAINT fk_build_source_test")
    op.execute("""
        DROP TABLE test_results, test_runs, build_assets, builds, assets, test_cases, plans
    """)
