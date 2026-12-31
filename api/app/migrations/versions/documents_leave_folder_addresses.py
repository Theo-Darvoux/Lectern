"""Rename the documents that share their address with a folder.

A folder and a document of one directory could have the same slug. The address then
opened the folder, and the document could not be reached.

Revision ID: documents_leave_folder_addresses
Revises: attachments_follow_document
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "documents_leave_folder_addresses"
down_revision: str | None = "attachments_follow_document"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    connection = op.get_bind()
    # A deleted folder hides no live document, whose address must not change. Two deleted
    # rows count: a revert can bring them back together.
    hidden = connection.execute(
        sa.text(
            """
            SELECT DISTINCT document.id, document.slug, document.directory_id
            FROM materials document
            JOIN directories folder
              ON folder.slug = document.slug
             AND folder.parent_id IS NOT DISTINCT FROM document.directory_id
            WHERE document.parent_material_id IS NULL
              AND (folder.deleted_at IS NULL OR document.deleted_at IS NOT NULL)
            ORDER BY document.id
            """
        )
    ).all()
    for document_id, slug, directory_id in hidden:
        taken = set(
            connection.execute(
                sa.text(
                    """
                    SELECT slug FROM materials
                    WHERE directory_id IS NOT DISTINCT FROM CAST(:directory_id AS uuid)
                    UNION
                    SELECT slug FROM directories
                    WHERE parent_id IS NOT DISTINCT FROM CAST(:directory_id AS uuid)
                    """
                ),
                {"directory_id": directory_id},
            ).scalars()
        )
        new_slug, suffix = slug, 2
        while new_slug in taken:
            ending = f"-{suffix}"
            new_slug, suffix = slug[: 300 - len(ending)] + ending, suffix + 1
        connection.execute(
            sa.text("UPDATE materials SET slug = :slug WHERE id = :id"),
            {"slug": new_slug, "id": document_id},
        )


def downgrade() -> None:
    """Nothing to undo: the previous version accepts these slugs."""
