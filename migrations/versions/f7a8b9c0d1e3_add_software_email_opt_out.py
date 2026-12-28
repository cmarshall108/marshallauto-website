"""Note on a software account when it asked for no more offers by email."""

from alembic import op
import sqlalchemy as sa

from migrations.compat import add_column_if_missing


revision = 'f7a8b9c0d1e3'
down_revision = 'c3e4f5a6b7d8'
branch_labels = None
depends_on = None


def upgrade():
    add_column_if_missing('software_customers', sa.Column('email_opted_out_at', sa.DateTime(), nullable=True))


def downgrade():
    with op.batch_alter_table('software_customers') as batch:
        batch.drop_column('email_opted_out_at')
