"""LamboDiag is paid for once: licenses that are valid now have no end any more.

The subscriptions of licenses sold by the year are stopped in Stripe by process_licenses(), which
app/alert_worker.py runs every few minutes. The columns renews, grace_until, renewal_notice_for and
expiry_notice_for are no longer used. They stay, so that the version before this one can still run.
"""
from datetime import datetime, timezone

from alembic import op
import sqlalchemy as sa

from migrations.compat import has_table


revision = 'y9a0b1c2d3e4'
down_revision = 'x8f9a0b1c2d3'
branch_labels = None
depends_on = None

FOREVER = datetime(2099, 12, 31, 12)  # as in app/software_models.py


def upgrade():
    if not has_table('software_licenses'):
        return
    licenses = sa.table('software_licenses', sa.column('paid_until', sa.DateTime()))
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    op.execute(licenses.update().where(licenses.c.paid_until > now).values(paid_until=FOREVER))


def downgrade():
    pass  # the dates are not kept
