"""Preserve complete section headings from managed documents."""

import sqlalchemy as sa

from alembic import op

revision = "20261204_0039"
down_revision = "20261017_0038"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        op.alter_column("document_chunks", "section", existing_type=sa.String(256), type_=sa.Text())


def downgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute(
            "DO $$ BEGIN IF EXISTS (SELECT 1 FROM document_chunks WHERE length(section)>256) "
            "THEN RAISE EXCEPTION 'Retained document headings exceed 256 characters'; "
            "END IF; END $$"
        )
        op.alter_column("document_chunks", "section", existing_type=sa.Text(), type_=sa.String(256))
