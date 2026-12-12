"""Close on Christmas Day 2026 and New Year's Day 2027, as the owner confirmed.

Dates staff have already decided on in Admin are left exactly as they are.
"""

import json

from alembic import op
import sqlalchemy as sa


revision = 'v6d7e8f9a0b1'
down_revision = 'u5c6d7e8f9a0'
branch_labels = None
depends_on = None

KEY = 'business_hours_exceptions'
CLOSURES = {
    '2026-12-25': {'kind': 'closed', 'note': 'Christmas Day'},
    '2027-01-01': {'kind': 'closed', 'note': "New Year's Day"},
}


def upgrade():
    connection = op.get_bind()
    settings = sa.table('site_settings', sa.column('key', sa.String), sa.column('value', sa.Text))
    row = connection.execute(
        sa.select(settings.c.value).where(settings.c.key == KEY)).first()
    saved = json.loads(row[0]) if row and row[0] else {}
    merged = json.dumps({**CLOSURES, **saved})
    if row is None:
        connection.execute(settings.insert().values(key=KEY, value=merged))
    else:
        connection.execute(settings.update().where(settings.c.key == KEY).values(value=merged))


def downgrade():
    # Staff may have edited or re-confirmed these dates, and older code ignores the setting.
    pass
