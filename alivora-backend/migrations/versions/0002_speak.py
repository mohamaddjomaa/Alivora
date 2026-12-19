"""Dynamic speech routes, retention classes and daily counters."""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade():
    constraint = "ck_routes_feature"
    allowed = "feature IN ('chat','name_tts','speak')"
    if op.get_bind().dialect.name == "sqlite":
        # SQLite cannot alter a CHECK. Explicitly replace just the anonymous
        # feature constraint from 0001 when copying the existing routes.
        routes = sa.Table("routes", sa.MetaData(), autoload_with=op.get_bind())
        old = next(
            c
            for c in routes.constraints
            if isinstance(c, sa.CheckConstraint) and "feature" in str(c.sqltext)
        )
        routes.constraints.remove(old)
        with op.batch_alter_table(
            "routes", recreate="always", copy_from=routes
        ) as batch:
            batch.create_check_constraint(constraint, allowed)
    else:
        checks = sa.inspect(op.get_bind()).get_check_constraints("routes")
        old = next(c for c in checks if "feature" in c["sqltext"])
        op.drop_constraint(old["name"], "routes", type_="check")
        op.create_check_constraint(constraint, "routes", allowed)
    op.add_column(
        "name_lines",
        sa.Column("kind", sa.String(8), nullable=False, server_default="name"),
    )
    op.create_index("ix_recording_expiry", "name_lines", ["kind", "created_at"])
    for column in ("speak_requests", "speak_chars"):
        op.add_column(
            "usage_daily",
            sa.Column(column, sa.Integer(), nullable=False, server_default="0"),
        )


def downgrade():
    raise RuntimeError("Additive schema. Restore a backup to roll back.")
