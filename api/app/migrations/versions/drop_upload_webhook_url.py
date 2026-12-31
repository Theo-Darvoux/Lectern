"""Drop uploads.webhook_url: no route ever let a client set it.

Revision ID: drop_upload_webhook_url
Revises: drop_text_thumbnails
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "drop_upload_webhook_url"
down_revision: str | None = "drop_text_thumbnails"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_column("uploads", "webhook_url")


def downgrade() -> None:
    op.add_column("uploads", sa.Column("webhook_url", sa.Text(), nullable=True))
