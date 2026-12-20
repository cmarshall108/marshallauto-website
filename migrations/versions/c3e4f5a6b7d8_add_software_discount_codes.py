"""Add discount codes for the diagnostic software, and note on an order which one it used.

The new column of software_orders has no foreign key in the database: SQLite would have to copy the whole
table for it, and copying software_licenses once lost a default (6308042502d3).
"""

from alembic import op
import sqlalchemy as sa

from migrations.compat import add_column_if_missing, create_index_if_missing, create_table_if_missing


revision = 'c3e4f5a6b7d8'
down_revision = '6308042502d3'
branch_labels = None
depends_on = None


def upgrade():
    create_table_if_missing(
        'software_discount_codes',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('code', sa.String(32), nullable=False),
        sa.Column('price_cents', sa.Integer(), nullable=False),
        sa.Column('email', sa.String(254), nullable=True),
        sa.Column('max_uses', sa.Integer(), nullable=False, server_default='1'),
        sa.Column('ends_at', sa.DateTime(), nullable=True),
        sa.Column('withdrawn', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('note', sa.String(255), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
    )
    create_index_if_missing('ix_software_discount_codes_code', 'software_discount_codes', ['code'], unique=True)
    add_column_if_missing('software_orders', sa.Column('discount_code_id', sa.Integer(), nullable=True))
    create_index_if_missing('ix_software_orders_discount_code_id', 'software_orders', ['discount_code_id'])


def downgrade():
    op.drop_index('ix_software_orders_discount_code_id', table_name='software_orders')
    with op.batch_alter_table('software_orders') as batch:
        batch.drop_column('discount_code_id')
    op.drop_table('software_discount_codes')
