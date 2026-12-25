"""add link project_id index

Revision ID: 51b0d418d0cc
Revises: 542e545d6aca
Create Date: 2026-12-25 06:21:21.815325

"""

from alembic import op

# revision identifiers, used by Alembic.
revision = "51b0d418d0cc"
down_revision = "542e545d6aca"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_link_project_created", "link", ["project_id", "created_at"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_link_project_created", table_name="link")
