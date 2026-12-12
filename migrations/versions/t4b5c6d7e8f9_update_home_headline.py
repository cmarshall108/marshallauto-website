"""Say what we sell and where in the homepage headline.

Only replaces the previous headline, so wording staff set since then is kept.
"""

from alembic import op
import sqlalchemy as sa


revision = 't4b5c6d7e8f9'
down_revision = 's3a4b5c6d7e8'
branch_labels = None
depends_on = None

OLD_HEADLINE = 'Find Your Next Ride at Marshall Auto, LLC'
NEW_HEADLINE = 'Used Cars for Sale in Sanford, NC'


def _replace(current, replacement):
    settings = sa.table('site_settings', sa.column('key'), sa.column('value'))
    op.execute(
        settings.update()
        .where(settings.c.key == 'home_hero_title', sa.func.trim(settings.c.value) == current)
        .values(value=replacement)
    )


def upgrade():
    _replace(OLD_HEADLINE, NEW_HEADLINE)


def downgrade():
    _replace(NEW_HEADLINE, OLD_HEADLINE)
