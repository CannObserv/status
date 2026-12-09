"""monitor_events redeliver_at

Revision ID: 7d3f2b9c41e8
Revises: 4c1e9a7d2b60
Create Date: 2026-12-09 15:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '7d3f2b9c41e8'
down_revision: Union[str, Sequence[str], None] = '4c1e9a7d2b60'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # When the sweep next redelivers an accepted, undelivered recovery or
    # cleared notice (#175). Expand-only: the previous release neither reads
    # nor writes it, and rows from before stay null, so they are never
    # redelivered. Not CONCURRENTLY, which cannot run in the migration's
    # transaction: the index starts empty.
    op.add_column(
        'monitor_events', sa.Column('redeliver_at', sa.DateTime(timezone=True), nullable=True)
    )
    op.create_index(
        'ix_monitor_events_redeliver',
        'monitor_events',
        ['at'],
        unique=False,
        postgresql_where=sa.text('redeliver_at IS NOT NULL'),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(
        'ix_monitor_events_redeliver',
        table_name='monitor_events',
        postgresql_where=sa.text('redeliver_at IS NOT NULL'),
    )
    op.drop_column('monitor_events', 'redeliver_at')
