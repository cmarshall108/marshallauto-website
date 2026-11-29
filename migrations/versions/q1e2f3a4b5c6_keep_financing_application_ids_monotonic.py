"""Allow multiple applications per vehicle and keep SQLite IDs increasing."""

import sqlalchemy as sa
from alembic import op

revision = 'q1e2f3a4b5c6'
down_revision = 'p0d1e2f3a4b5'
branch_labels = None
depends_on = None


_TABLE = 'financing_applications'
_VEHICLE_INDEX = 'ix_financing_applications_vehicle_id'
_UNIQUE_VEHICLE_INDEX = 'uq_financing_applications_vehicle_id'


def _change_application_schema(allow_multiple):
    connection = op.get_bind()
    indexes = {index['name'] for index in sa.inspect(connection).get_indexes(_TABLE)}
    batch_options = {'recreate': 'never'}
    if connection.dialect.name == 'sqlite':
        definition = connection.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (_TABLE,),
        ).scalar_one()
        if ('AUTOINCREMENT' in definition.upper()) != allow_multiple:
            # An explicit copy retains the unnamed filename unique constraint.
            table = sa.Table(_TABLE, sa.MetaData(), autoload_with=connection)
            batch_options = {
                'recreate': 'always',
                'copy_from': table,
                'table_kwargs': {'sqlite_autoincrement': allow_multiple},
            }

    with op.batch_alter_table(_TABLE, **batch_options) as batch:
        if _VEHICLE_INDEX not in indexes:
            batch.create_index(_VEHICLE_INDEX, ['vehicle_id'])
        if allow_multiple and _UNIQUE_VEHICLE_INDEX in indexes:
            batch.drop_index(_UNIQUE_VEHICLE_INDEX)
        elif not allow_multiple and _UNIQUE_VEHICLE_INDEX not in indexes:
            batch.create_index(_UNIQUE_VEHICLE_INDEX, ['vehicle_id'], unique=True)


def upgrade():
    _change_application_schema(allow_multiple=True)


def downgrade():
    applications = sa.table(_TABLE, sa.column('vehicle_id'))
    vehicle_id = applications.c.vehicle_id
    duplicate_vehicle = op.get_bind().execute(
        sa.select(vehicle_id)
        .where(vehicle_id.is_not(None))
        .group_by(vehicle_id)
        .having(sa.func.count() > 1)
        .limit(1),
    ).first()
    if duplicate_vehicle is not None:
        raise RuntimeError(
            'Cannot restore the unique financing application index while a vehicle '
            'has multiple applications. Preserve those applications before downgrading.',
        )
    _change_application_schema(allow_multiple=False)
