"""Put every attachment in the directory of its document.

A move used to leave the attachments behind, and those sent in the `attachments` field had
no directory. Deleting the old directory then deleted them.

Revision ID: attachments_follow_document
Revises: drop_upload_webhook_url
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "attachments_follow_document"
down_revision: str | None = "drop_upload_webhook_url"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    connection = op.get_bind()
    misplaced = connection.execute(
        sa.text(
            """
            SELECT attachment.id, attachment.slug, document.directory_id
            FROM materials attachment
            JOIN materials document ON document.id = attachment.parent_material_id
            WHERE attachment.directory_id IS DISTINCT FROM document.directory_id
            ORDER BY attachment.id
            """
        )
    ).all()
    for attachment_id, slug, directory_id in misplaced:
        # Deleted rows count too: a revert can bring them back next to this one.
        taken = set(
            connection.execute(
                sa.text(
                    """
                    SELECT slug FROM materials
                    WHERE directory_id IS NOT DISTINCT FROM CAST(:directory_id AS uuid)
                      AND id <> :id
                    """
                ),
                {"directory_id": directory_id, "id": attachment_id},
            ).scalars()
        )
        new_slug, suffix = slug, 2
        while new_slug in taken:
            ending = f"-{suffix}"
            new_slug, suffix = slug[: 300 - len(ending)] + ending, suffix + 1
        connection.execute(
            sa.text(
                "UPDATE materials SET directory_id = :directory_id, slug = :slug WHERE id = :id"
            ),
            {"directory_id": directory_id, "slug": new_slug, "id": attachment_id},
        )


def downgrade() -> None:
    """Nothing to undo: the previous version accepts attachments in any directory."""
