import sqlalchemy as sa
from alembic import op

revision = "20261129_0036"
down_revision = "20261127_0035"
branch_labels = None
depends_on = None

SIZE_ERROR = "The sample could not be encoded within the cartoon picture allowance."


def upgrade() -> None:
    db = op.get_bind()
    if "size_limited" not in {column["name"] for column in sa.inspect(db).get_columns("animation_sorts")}:
        op.add_column("animation_sorts", sa.Column("size_limited", sa.Boolean()))
    db.execute(sa.text("""
        UPDATE animation_sorts AS a SET hdr = 0, size_limited = 1
        WHERE a.hdr IS NULL AND a.median_score IS NULL AND EXISTS (
            SELECT 1 FROM library_item_evidence_state AS e
            JOIN library_items AS i ON i.id = e.library_item_id
            WHERE e.library_item_id = a.item_id AND e.evidence_kind = 'animation_picture'
                AND e.work_status = 'failed' AND e.last_error = :error
                AND e.work_source_fingerprint = a.source
                AND a.source = coalesce(i.content_version_fingerprint, i.fingerprint))
    """), {"error": SIZE_ERROR})
    db.execute(sa.text("""
        UPDATE library_item_evidence_state AS e SET state = 'current', work_status = 'completed',
            last_error = NULL, attempt_count = 0, retry_not_before = NULL
        WHERE e.evidence_kind = 'animation_picture' AND e.work_status = 'failed' AND e.last_error = :error
            AND EXISTS (SELECT 1 FROM animation_sorts AS a WHERE a.size_limited = 1
                AND a.item_id = e.library_item_id AND a.source = e.work_source_fingerprint)
    """), {"error": SIZE_ERROR})
    db.execute(sa.text("""
        DELETE FROM library_item_evidence_state WHERE evidence_kind = 'animation_picture'
            AND work_status = 'failed' AND (last_error = :error OR last_error LIKE 'Cadence is unresolved:%')
    """), {"error": SIZE_ERROR})


def downgrade() -> None:
    op.execute("UPDATE animation_sorts SET hdr = NULL WHERE size_limited = 1")
    op.execute("""DELETE FROM library_item_evidence_state WHERE evidence_kind = 'animation_picture'
        AND library_item_id IN (SELECT item_id FROM animation_sorts WHERE size_limited = 1)""")
    op.drop_column("animation_sorts", "size_limited")
