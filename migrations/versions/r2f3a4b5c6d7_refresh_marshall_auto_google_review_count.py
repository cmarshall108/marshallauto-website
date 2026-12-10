"""Refresh Marshall Auto's saved Google review count.

Google Maps showed 5.0 stars from three reviews for 360 Wilson Rd on 2026-12-10.
Source: https://www.google.com/maps?cid=17221012893345954086
"""

from alembic import op
import sqlalchemy as sa


revision = 'r2f3a4b5c6d7'
down_revision = 'q1e2f3a4b5c6'
branch_labels = None
depends_on = None


def upgrade():
    settings = sa.table('site_settings', sa.column('key'), sa.column('value'))
    profile = settings.alias('profile')
    marshall_auto = sa.select(profile.c.key).where(
        profile.c.key == 'google_business_url',
        profile.c.value == 'https://share.google/jRec671UblSEwqZTa',
    ).exists()
    op.execute(
        settings.update()
        .where(settings.c.key == 'google_review_count', settings.c.value == '2', marshall_auto)
        .values(value='3')
    )


def downgrade():
    # Keep the corrected count and any later manual updates during a code rollback.
    pass
