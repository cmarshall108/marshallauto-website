"""Give the unused column renews of software_licenses its default back.

Copying the table for the free keys (b2d3e4f5a6b7) lost its server default on SQLite. The model no longer
sets the column, so from then on no license could be made: not by a payment, a free key or the admin page.
The column stays, empty or false, so that an older version of the site can still run.
"""
from alembic import op
import sqlalchemy as sa

from migrations.compat import has_column


revision = '6308042502d3'
down_revision = 'b2d3e4f5a6b7'
branch_labels = None
depends_on = None

TABLE = 'software_licenses'


def upgrade():
    if not has_column(TABLE, 'renews'):
        return
    connection = op.get_bind()
    options = {}
    if connection.dialect.name == 'sqlite':  # it copies the table; this keeps the unnamed unique columns
        options = {'recreate': 'always', 'copy_from': sa.Table(TABLE, sa.MetaData(), autoload_with=connection)}
    with op.batch_alter_table(TABLE, **options) as batch:
        batch.alter_column('renews', existing_type=sa.Boolean(), nullable=True, server_default=sa.false())


def downgrade():
    pass  # a default does no harm to the versions before
