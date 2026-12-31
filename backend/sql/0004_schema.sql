BEGIN;

CREATE TABLE alembic_version (
    version_num VARCHAR(32) NOT NULL, 
    CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num)
);

-- Running upgrade  -> 0001

CREATE DOMAIN sha256_hex AS text CHECK (VALUE ~ '^[0-9a-f]{64}$');

CREATE TYPE task_stage AS ENUM
          ('evaluate','plan','assets','develop','test','judge','package','verify');

CREATE TABLE ideas (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          title text NOT NULL,
          description text NOT NULL CHECK (btrim(description) <> ''),
          fingerprint sha256_hex NOT NULL UNIQUE,
          tags text[] NOT NULL DEFAULT '{}',
          created_at timestamptz NOT NULL DEFAULT now()
        );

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
        );

CREATE INDEX sources_by_idea ON idea_sources (idea_id);

CREATE INDEX ideas_by_tag ON ideas USING gin (tags);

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
        );

CREATE TABLE games (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          idea_id uuid NOT NULL REFERENCES ideas,
          title text NOT NULL,
          created_at timestamptz NOT NULL DEFAULT now()
        );

CREATE INDEX games_by_idea ON games (idea_id);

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
        );

CREATE UNIQUE INDEX one_open_task_per_game ON tasks (game_id)
          WHERE status NOT IN ('skipped','shelved','delivered','cancelled','failed');

CREATE INDEX queue_ready ON tasks (ready_at, id) WHERE status = 'queued';

CREATE INDEX queue_expired ON tasks (lease_until) WHERE status = 'running';

CREATE INDEX batch_progress ON tasks (batch_id, status);

CREATE TABLE requirements (
          task_id uuid NOT NULL,
          game_id uuid NOT NULL,
          req_no integer NOT NULL CHECK (req_no > 0),
          user_text text NOT NULL,
          constraints_json jsonb NOT NULL DEFAULT '[]',
          created_at timestamptz NOT NULL DEFAULT now(),
          PRIMARY KEY (task_id, req_no),
          FOREIGN KEY (task_id, game_id) REFERENCES tasks (id, game_id)
        );

ALTER TABLE tasks ADD CONSTRAINT fk_task_requirement FOREIGN KEY (id, req_no)
          REFERENCES requirements (task_id, req_no) DEFERRABLE INITIALLY DEFERRED;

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
        );

CREATE UNIQUE INDEX one_running_attempt ON runs (task_id) WHERE status = 'running';

ALTER TABLE tasks ADD CONSTRAINT fk_task_active_run FOREIGN KEY (id, req_no, step_no, active_run_id)
          REFERENCES runs (task_id, req_no, step_no, id) DEFERRABLE INITIALLY DEFERRED;

CREATE TABLE decisions (
          run_id uuid PRIMARY KEY REFERENCES runs,
          kind text NOT NULL,
          outcome text NOT NULL,
          rationale text NOT NULL,
          evidence jsonb NOT NULL DEFAULT '{}',
          CHECK ((kind = 'selection' AND outcome IN ('recommend','skip')) OR
                 (kind = 'prototype' AND outcome IN ('polish','adjust','shelve')))
        );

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
        );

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
        );

CREATE TABLE events (
          task_id uuid NOT NULL REFERENCES tasks,
          seq bigint NOT NULL CHECK (seq > 0),
          run_id uuid,
          kind text NOT NULL,
          payload jsonb NOT NULL,
          created_at timestamptz NOT NULL DEFAULT now(),
          PRIMARY KEY (task_id, seq),
          FOREIGN KEY (task_id, run_id) REFERENCES runs (task_id, id)
        );

INSERT INTO alembic_version (version_num) VALUES ('0001') RETURNING alembic_version.version_num;

-- Running upgrade 0001 -> 0002

ALTER TABLE games ADD COLUMN playable_build_id uuid;

ALTER TABLE requirements ADD COLUMN base_build_id uuid;

ALTER TABLE tasks ADD COLUMN plan_id uuid, ADD COLUMN candidate_build_id uuid,
            ADD CHECK (candidate_build_id IS NULL OR plan_id IS NOT NULL);

CREATE TABLE plans (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          task_id uuid NOT NULL,
          req_no integer NOT NULL,
          run_id uuid NOT NULL,
          body jsonb NOT NULL,
          frozen_at timestamptz,
          UNIQUE (task_id, req_no, id),
          FOREIGN KEY (task_id, req_no, run_id) REFERENCES runs (task_id, req_no, id)
        );

CREATE TABLE test_cases (
          plan_id uuid NOT NULL REFERENCES plans,
          case_key text NOT NULL,
          scope text NOT NULL CHECK (scope IN ('all','prototype','polish','package')),
          required boolean NOT NULL DEFAULT true,
          scenario jsonb NOT NULL,
          PRIMARY KEY (plan_id, case_key)
        );

CREATE TABLE assets (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          path text NOT NULL,
          digest sha256_hex NOT NULL,
          source text NOT NULL,
          usage_terms text NOT NULL,
          permitted boolean NOT NULL DEFAULT false,
          operation_id uuid REFERENCES operations,
          created_at timestamptz NOT NULL DEFAULT now()
        );

CREATE INDEX assets_by_digest ON assets (digest);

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
        );

ALTER TABLE builds ADD CONSTRAINT fk_build_preview FOREIGN KEY (task_id, req_no, plan_id, source_preview_id)
          REFERENCES builds (task_id, req_no, plan_id, id);

CREATE INDEX builds_by_source ON builds (source_preview_id) WHERE kind = 'zip';

CREATE TABLE build_assets (
          build_id uuid NOT NULL REFERENCES builds,
          package_path text NOT NULL,
          asset_id uuid NOT NULL REFERENCES assets,
          PRIMARY KEY (build_id, package_path)
        );

CREATE INDEX asset_usage ON build_assets (asset_id);

ALTER TABLE requirements ADD CONSTRAINT fk_requirement_base FOREIGN KEY (game_id, base_build_id)
          REFERENCES builds (game_id, id);

ALTER TABLE tasks ADD CONSTRAINT fk_task_plan FOREIGN KEY (id, req_no, plan_id)
          REFERENCES plans (task_id, req_no, id);

ALTER TABLE tasks ADD CONSTRAINT fk_task_candidate FOREIGN KEY (id, req_no, plan_id, candidate_build_id)
          REFERENCES builds (task_id, req_no, plan_id, id);

ALTER TABLE games ADD CONSTRAINT fk_game_playable FOREIGN KEY (id, playable_build_id)
          REFERENCES builds (game_id, id);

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
        );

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
        );

ALTER TABLE builds ADD CONSTRAINT fk_build_source_test FOREIGN KEY (source_preview_id, source_test_run_id)
          REFERENCES test_runs (build_id, id);

UPDATE alembic_version SET version_num='0002' WHERE alembic_version.version_num = '0001';

-- Running upgrade 0002 -> 0003

ALTER TABLE games ADD COLUMN accepted_build_id uuid;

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
          );

CREATE TABLE releases (
          build_id uuid PRIMARY KEY,
          game_id uuid NOT NULL,
          test_run_id uuid NOT NULL UNIQUE,
          accepted_at timestamptz NOT NULL DEFAULT now(),
          FOREIGN KEY (game_id, build_id) REFERENCES builds (game_id, id),
          FOREIGN KEY (build_id, test_run_id) REFERENCES test_runs (build_id, id),
          UNIQUE (game_id, build_id)
        );

CREATE INDEX library_recent ON releases (accepted_at DESC, build_id);

ALTER TABLE games ADD CONSTRAINT fk_game_accepted FOREIGN KEY (id, accepted_build_id)
          REFERENCES releases (game_id, build_id);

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
        $$;

CREATE TRIGGER protect_snapshot BEFORE UPDATE OR DELETE ON plans FOR EACH ROW EXECUTE FUNCTION protect_snapshot();

CREATE TRIGGER protect_snapshot BEFORE UPDATE OR DELETE ON test_runs FOR EACH ROW EXECUTE FUNCTION protect_snapshot();

CREATE TRIGGER protect_snapshot BEFORE INSERT OR UPDATE OR DELETE ON test_cases FOR EACH ROW EXECUTE FUNCTION protect_snapshot();

CREATE TRIGGER protect_snapshot BEFORE INSERT OR UPDATE OR DELETE ON test_results FOR EACH ROW EXECUTE FUNCTION protect_snapshot();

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
        $$;

CREATE TRIGGER require_verified_zip BEFORE INSERT OR UPDATE ON releases
          FOR EACH ROW EXECUTE FUNCTION require_verified_zip();

UPDATE alembic_version SET version_num='0003' WHERE alembic_version.version_num = '0002';

-- Running upgrade 0003 -> 0004

CREATE TABLE task_settings (
          task_id uuid PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
          protected bytea NOT NULL CHECK (octet_length(protected) BETWEEN 1 AND 262144),
          created_at timestamptz NOT NULL DEFAULT now()
        );

UPDATE alembic_version SET version_num='0004' WHERE alembic_version.version_num = '0003';

COMMIT;

