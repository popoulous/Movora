"""media_file missing_since and missing_mount

Revision ID: a9b0c1d2e3f4
Revises: a3b4c5d6e7f8
Create Date: 2026-11-29 14:00:00.000000

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a9b0c1d2e3f4'
down_revision: str | None = 'a3b4c5d6e7f8'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Native ADD COLUMN only: an in-place ALTER that keeps every row and foreign key as it
    # is (a batch table copy would rebuild media_file under its variants and tasks).
    op.add_column('media_file', sa.Column('missing_since', sa.DateTime(), nullable=True))
    op.add_column('media_file', sa.Column('missing_mount', sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column('media_file', 'missing_mount')
    op.drop_column('media_file', 'missing_since')
