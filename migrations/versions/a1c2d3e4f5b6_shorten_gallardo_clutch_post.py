"""Replace the blog post about our Gallardo's clutch with a much shorter one, unless it was edited."""
from datetime import datetime, timezone

from alembic import op
import sqlalchemy as sa

from migrations.compat import has_table


revision = 'a1c2d3e4f5b6'
down_revision = 'z0b1c2d3e4f5'
branch_labels = None
depends_on = None

SLUG = 'gallardo-e-gear-clutch-wear'
TITLE = 'Our Gallardo Has 57% of Its Clutch Left'
EXCERPT = 'It was keeping track the whole time. We plugged in a laptop and asked.'
DESCRIPTION = ('Our 2007 Gallardo Spyder keeps track of its own e-gear clutch wear. We plugged in a laptop '
               'and read it: 2.42 mm gone, 57% left.')
CONTENT = """
<p>We know because the car told us.</p>
<p>An e-gear Gallardo measures its own clutch. It just never mentions it. The number sits in the
gearbox computer and there's nothing on the dash to show you.</p>
<p>So we plugged in a laptop. The clutch sat at 16.47 mm when it was new and it's at 18.89 now. That's
2.42 mm gone. They're usually done at around 5.6.</p>
<p>It counts shifts too. Ours has been put in second 54,503 times and in reverse 9,025 times, which is
a lot of parking.</p>
<p>Buying an e-gear car? Get these numbers before you hand over any money.</p>
<p>We turned it into a program called <a href="/software">LamboDiag</a>. It's $299, once, for 2003 to
2008 Gallardos. So far it's only been on our car, so if you have an early coupe or a six-speed,
<a href="/contact">we want to hear from you</a>.</p>
"""


def upgrade():
    if not has_table('blog_posts'):
        return
    posts = sa.table(
        'blog_posts', sa.column('updated_at', sa.DateTime()), sa.column('published_at', sa.DateTime()),
        *(sa.column(name, sa.String()) for name in ('slug', 'title', 'excerpt', 'content', 'seo_description')))
    op.execute(posts.update().where(
        posts.c.slug == SLUG, posts.c.updated_at == posts.c.published_at,  # saving it in the admin changes the first
    ).values(title=TITLE, excerpt=EXCERPT, content=CONTENT, seo_description=DESCRIPTION,
             updated_at=datetime.now(timezone.utc).replace(tzinfo=None)))


def downgrade():
    pass
