"""Let a license exist before its customer does, for free keys, and mark which ones are free."""

from alembic import op
import sqlalchemy as sa

from migrations.compat import has_column, has_table


revision = 'b2d3e4f5a6b7'
down_revision = 'a1c2d3e4f5b6'
branch_labels = None
depends_on = None

TABLE = 'software_licenses'


def _change(without_customer):
    connection = op.get_bind()
    options = {}
    if connection.dialect.name == 'sqlite':  # it copies the table; this keeps the unnamed unique columns
        options = {'recreate': 'always', 'copy_from': sa.Table(TABLE, sa.MetaData(), autoload_with=connection)}
    with op.batch_alter_table(TABLE, **options) as batch:
        batch.alter_column('customer_id', existing_type=sa.Integer(), nullable=without_customer)
        if without_customer:
            batch.add_column(sa.Column('free_batch', sa.String(16), nullable=True))
        else:
            batch.drop_column('free_batch')


def upgrade():
    if has_table(TABLE) and not has_column(TABLE, 'free_batch'):
        _change(without_customer=True)


def downgrade():
    licenses = sa.table(TABLE, sa.column('customer_id'))
    if op.get_bind().execute(sa.select(licenses).where(licenses.c.customer_id.is_(None)).limit(1)).first():
        raise RuntimeError('Some free keys are in no account yet. Delete those licenses before downgrading.')
    _change(without_customer=False)
