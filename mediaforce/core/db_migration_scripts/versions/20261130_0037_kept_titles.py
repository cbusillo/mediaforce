import sqlalchemy as sa
from alembic import op

revision = "20261130_0037"
down_revision = "20261129_0036"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table("kept_titles"):
        op.create_table("kept_titles", sa.Column("prefix", sa.Text(), primary_key=True),
                        sa.Column("kept_at", sa.Text(), nullable=False))


def downgrade() -> None:
    op.drop_table("kept_titles")
