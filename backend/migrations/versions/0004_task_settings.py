"""Pin an encrypted provider snapshot to an executing task, independent of its steps."""

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE task_settings (
          task_id uuid PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
          protected bytea NOT NULL CHECK (octet_length(protected) BETWEEN 1 AND 262144),
          created_at timestamptz NOT NULL DEFAULT now()
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE task_settings")
