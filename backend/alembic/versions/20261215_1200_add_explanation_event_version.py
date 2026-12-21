"""add_explanation_event_version

Teacher direct-instruction version (/teacher-di): explanation events are tagged
with the app version they happened in, so its runs don't count as progress in
the direct-instruction version (/direct) or the other way round.

Revision ID: 4e7a2c9b1d53
Revises: 9d4b6f1a2c38
Create Date: 2026-12-15 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '4e7a2c9b1d53'
down_revision = '9d4b6f1a2c38'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Existing events all come from the direct-instruction version
    op.add_column(
        'explanation_events',
        sa.Column('version', sa.String(), nullable=False, server_default='direct'),
    )


def downgrade() -> None:
    op.drop_column('explanation_events', 'version')
