"""merge alembic heads

Revision ID: 20261130_170000
Revises: 20261130_165259, dd74cf0c1b96
Create Date: 2026-11-30 17:00:00.000000

Merges the two divergent heads (whatsapp contract tables and buyer_phone)
into a single head so `alembic upgrade head` works.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa  # noqa: F401

# revision identifiers, used by Alembic.
revision: str = '20261130_170000'
down_revision: Union[str, Sequence[str], None] = ('20261130_165259', 'dd74cf0c1b96')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
