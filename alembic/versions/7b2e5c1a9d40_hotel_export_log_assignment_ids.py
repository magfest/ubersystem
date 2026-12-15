"""Record which rooms each hotel export listed

Revision ID: 7b2e5c1a9d40
Revises: c4d7a1e93b52
Create Date: 2026-12-02 12:00:00.000000
"""


# revision identifiers, used by Alembic.
revision = '7b2e5c1a9d40'
down_revision = 'c4d7a1e93b52'
branch_labels = None
depends_on = None

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


def upgrade():
    op.add_column('hotel_export_log', sa.Column('assignment_ids', postgresql.JSONB(), nullable=True))
    op.create_index('ix_hotel_export_log_assignment_ids', 'hotel_export_log', ['assignment_ids'],
                    postgresql_using='gin')


def downgrade():
    op.drop_index('ix_hotel_export_log_assignment_ids', table_name='hotel_export_log')
    op.drop_column('hotel_export_log', 'assignment_ids')
