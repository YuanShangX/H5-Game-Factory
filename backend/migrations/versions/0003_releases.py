"""Verified test reports and the release library."""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE games ADD COLUMN accepted_build_id uuid")
    op.execute("""
        -- 只有已封存、覆盖适用必测项且无阻断问题的报告才进入此视图。
        CREATE VIEW passed_tests AS
        SELECT tr.*
        FROM test_runs tr
        JOIN plans p ON p.id = tr.plan_id
        JOIN builds b ON b.id = tr.build_id
        JOIN runs r0 ON r0.id = tr.run_id
        WHERE tr.sealed_at IS NOT NULL AND p.frozen_at IS NOT NULL
          AND r0.status IN ('running','completed','interrupted')
          AND b.boot_ok AND tr.observed_digest = b.digest AND tr.blockers = '[]'::jsonb
          AND ((b.kind = 'zip' AND tr.scope = 'package'
                AND r0.stage = 'verify' AND r0.phase = 'polish') OR
               (b.kind = 'preview' AND tr.scope = r0.phase AND r0.stage = 'test'))
          AND NOT EXISTS (
            SELECT 1 FROM (VALUES ('load'),('play'),('finish'),('restart')) base(k)
            WHERE NOT EXISTS (
              SELECT 1 FROM test_cases c WHERE c.plan_id = p.id AND c.case_key = base.k
                AND c.required AND c.scope = 'all'
            )
          )
          AND NOT EXISTS (
            SELECT 1 FROM test_cases c WHERE c.plan_id = p.id AND c.required
              AND c.scope IN ('all',tr.scope) AND NOT EXISTS (
                SELECT 1 FROM test_results r WHERE r.test_run_id = tr.id
                  AND r.case_key = c.case_key AND r.outcome = 'pass'
              )
          )
    """)
    op.execute("""
        CREATE TABLE releases (
          build_id uuid PRIMARY KEY,
          game_id uuid NOT NULL,
          test_run_id uuid NOT NULL UNIQUE,
          accepted_at timestamptz NOT NULL DEFAULT now(),
          FOREIGN KEY (game_id, build_id) REFERENCES builds (game_id, id),
          FOREIGN KEY (build_id, test_run_id) REFERENCES test_runs (build_id, id),
          UNIQUE (game_id, build_id)
        )
    """)
    op.execute("CREATE INDEX library_recent ON releases (accepted_at DESC, build_id)")
    op.execute("""
        ALTER TABLE games ADD CONSTRAINT fk_game_accepted FOREIGN KEY (id, accepted_build_id)
          REFERENCES releases (game_id, build_id)
    """)
    # A late test process must not change evidence already used by a release.
    op.execute("""
        CREATE FUNCTION protect_snapshot() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE closed_at timestamptz;
        BEGIN
          IF TG_TABLE_NAME = 'plans' THEN
            closed_at := OLD.frozen_at;
          ELSIF TG_TABLE_NAME = 'test_runs' THEN
            closed_at := OLD.sealed_at;
          ELSIF TG_TABLE_NAME = 'test_cases' THEN
            IF TG_OP = 'UPDATE' AND OLD.plan_id IS DISTINCT FROM NEW.plan_id THEN
              RAISE EXCEPTION 'cannot reassign a test case' USING ERRCODE = '23514';
            END IF;
            SELECT frozen_at INTO closed_at FROM plans
              WHERE id = coalesce(NEW.plan_id, OLD.plan_id) FOR UPDATE;
          ELSIF TG_TABLE_NAME = 'test_results' THEN
            IF TG_OP = 'UPDATE' AND OLD.test_run_id IS DISTINCT FROM NEW.test_run_id THEN
              RAISE EXCEPTION 'cannot reassign a test result' USING ERRCODE = '23514';
            END IF;
            SELECT sealed_at INTO closed_at FROM test_runs
              WHERE id = coalesce(NEW.test_run_id, OLD.test_run_id) FOR UPDATE;
          END IF;
          IF closed_at IS NOT NULL THEN
            RAISE EXCEPTION 'snapshot is closed: %', TG_TABLE_NAME USING ERRCODE = '23514';
          END IF;
          IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
          RETURN NEW;
        END;
        $$
    """)
    for table in ("plans", "test_runs", "test_cases", "test_results"):
        actions = "UPDATE OR DELETE"
        if table in ("test_cases", "test_results"):
            actions = "INSERT OR UPDATE OR DELETE"
        op.execute(
            f"CREATE TRIGGER protect_snapshot BEFORE {actions} ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION protect_snapshot()"
        )
    # Composite foreign keys alone also match failed reports and preview builds.
    op.execute("""
        CREATE FUNCTION require_verified_zip() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF NOT EXISTS (
            SELECT 1 FROM builds b
            JOIN passed_tests tr ON tr.build_id = b.id AND tr.id = NEW.test_run_id
            JOIN builds src ON src.id = b.source_preview_id AND src.git_commit = b.git_commit
            JOIN passed_tests prior ON prior.build_id = src.id AND prior.id = b.source_test_run_id
            WHERE b.id = NEW.build_id AND b.game_id = NEW.game_id
              AND tr.scope = 'package' AND prior.scope = 'polish'
              AND NOT EXISTS (
                SELECT 1 FROM build_assets ba JOIN assets a ON a.id = ba.asset_id
                WHERE ba.build_id = b.id AND NOT a.permitted
              )
          ) THEN
            RAISE EXCEPTION 'release requires a verified ZIP' USING ERRCODE = '23514';
          END IF;
          RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER require_verified_zip BEFORE INSERT OR UPDATE ON releases
          FOR EACH ROW EXECUTE FUNCTION require_verified_zip()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER require_verified_zip ON releases")
    op.execute("DROP FUNCTION require_verified_zip()")
    for table in ("plans", "test_runs", "test_cases", "test_results"):
        op.execute(f"DROP TRIGGER protect_snapshot ON {table}")
    op.execute("DROP FUNCTION protect_snapshot()")
    op.execute("ALTER TABLE games DROP COLUMN accepted_build_id")
    op.execute("DROP TABLE releases")
    op.execute("DROP VIEW passed_tests")
