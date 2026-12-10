"""Count import rows that name rooms gone from their hotel

Revision ID: e3a9c6d2f714
Revises: 7b2e5c1a9d40
Create Date: 2026-12-09 12:00:00.000000
"""


# revision identifiers, used by Alembic.
revision = 'e3a9c6d2f714'
down_revision = '7b2e5c1a9d40'
branch_labels = None
depends_on = None

from alembic import op
import sqlalchemy as sa


def upgrade():
    op.add_column('hotel_import_file', sa.Column('deleted_count', sa.Integer(), server_default='0', nullable=False))


def downgrade():
    op.drop_column('hotel_import_file', 'deleted_count')
