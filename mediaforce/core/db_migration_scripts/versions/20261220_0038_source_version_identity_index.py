import sqlalchemy as sa
from alembic import op

revision = "20261220_0038"
down_revision = "20261130_0037"
branch_labels = None
depends_on = None

INDEX_NAME = "idx_source_versions_size_sample"


def upgrade() -> None:
    if INDEX_NAME not in {index["name"] for index in sa.inspect(op.get_bind()).get_indexes("source_versions")}:
        op.create_index(INDEX_NAME, "source_versions", ["size_bytes", "sample_fingerprint"])


def downgrade() -> None:
    op.drop_index(INDEX_NAME, table_name="source_versions")
