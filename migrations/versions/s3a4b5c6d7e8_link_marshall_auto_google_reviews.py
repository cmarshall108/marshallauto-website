"""Link the published Google reviews and add the missing review excerpt."""

from datetime import datetime, timezone

from alembic import op
import sqlalchemy as sa

from migrations.compat import add_column_if_missing


revision = 's3a4b5c6d7e8'
down_revision = 'r2f3a4b5c6d7'
branch_labels = None
depends_on = None


GOOGLE_REVIEWS = {
    'Mason Rodriguez': 'https://maps.app.goo.gl/YkFunJifWo1igXqn8',
    'Joe Christian': 'https://maps.app.goo.gl/UYwwCzindyzsLxmW7',
    'Tanara Tucker': 'https://maps.app.goo.gl/RusnAraFzaTRHdM56',
}


def upgrade():
    add_column_if_missing('reviews', sa.Column('source_url', sa.String(1024), nullable=True))

    connection = op.get_bind()
    settings = sa.table('site_settings', sa.column('key'), sa.column('value'))
    profile = connection.scalar(sa.select(settings.c.value).where(settings.c.key == 'google_business_url'))
    if profile != 'https://share.google/jRec671UblSEwqZTa':
        return

    reviews = sa.table(
        'reviews',
        sa.column('id', sa.Integer),
        sa.column('author_name', sa.String),
        sa.column('source', sa.String),
        sa.column('source_url', sa.String),
        sa.column('vehicle_id', sa.Integer),
        sa.column('content', sa.Text),
        sa.column('created_at', sa.DateTime),
        sa.column('rating', sa.Integer),
        sa.column('is_approved', sa.Boolean),
        sa.column('is_featured', sa.Boolean),
    )
    dealership_google_reviews = (reviews.c.source == 'Google') & reviews.c.vehicle_id.is_(None)
    for author, url in GOOGLE_REVIEWS.items():
        review_by_author = dealership_google_reviews & (reviews.c.author_name == author)
        connection.execute(
            reviews.update().where(review_by_author, reviews.c.source_url.is_(None)).values(source_url=url)
        )

    third_review = dealership_google_reviews & (reviews.c.author_name == 'Tanara Tucker')
    if connection.scalar(sa.select(reviews.c.id).where(third_review).limit(1)) is None:
        connection.execute(reviews.insert().values(
            author_name='Tanara Tucker',
            source='Google',
            source_url=GOOGLE_REVIEWS['Tanara Tucker'],
            content='Caleb and his brother were an absolute pleasure to work with. …',
            created_at=datetime.now(timezone.utc).replace(tzinfo=None),
            rating=5,
            is_approved=True,
            is_featured=False,
        ))


def downgrade():
    # Preserve manually curated reviews and source links during a code rollback.
    pass
