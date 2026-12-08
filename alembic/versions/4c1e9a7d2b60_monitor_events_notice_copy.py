"""monitor_events notice copy

Revision ID: 4c1e9a7d2b60
Revises: 83d7ac98f78d
Create Date: 2026-12-08 19:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = '4c1e9a7d2b60'
down_revision: Union[str, Sequence[str], None] = '83d7ac98f78d'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # What the sweep resends a notice notifier never took with (#169).
    # Expand-only: the previous release neither reads nor writes them, and
    # rows from before stay null, so they are never resent. Not CONCURRENTLY,
    # which cannot run in the migration's transaction: the index starts empty.
    op.add_column('monitor_events', sa.Column('idempotency_key', sa.String(), nullable=True))
    op.add_column(
        'monitor_events',
        sa.Column('notice', postgresql.JSONB(none_as_null=True, astext_type=sa.Text()), nullable=True),
    )
    op.create_index(
        'ix_monitor_events_notice_copy',
        'monitor_events',
        ['at'],
        unique=False,
        postgresql_where=sa.text('notice IS NOT NULL'),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(
        'ix_monitor_events_notice_copy',
        table_name='monitor_events',
        postgresql_where=sa.text('notice IS NOT NULL'),
    )
    op.drop_column('monitor_events', 'notice')
    op.drop_column('monitor_events', 'idempotency_key')
