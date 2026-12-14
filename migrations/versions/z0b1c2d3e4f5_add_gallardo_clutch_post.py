"""Publish the blog post about reading the clutch wear of our Gallardo.

It is added once. After that it belongs to the blog admin, like every other post.
"""
from datetime import datetime, timezone

from alembic import op
import sqlalchemy as sa

from migrations.compat import has_table


revision = 'z0b1c2d3e4f5'
down_revision = 'y9a0b1c2d3e4'
branch_labels = None
depends_on = None

SLUG = 'gallardo-e-gear-clutch-wear'
TITLE = 'What Our 2007 Gallardo Told Us About Its Clutch'
EXCERPT = ('An e-gear Gallardo knows how worn its clutch is, but nothing on the dash shows it. '
           'How we read it on our 2007 Spyder, and what else we found.')
CONTENT = """
<p>You can't see how much clutch an e-gear Gallardo has left, and a new one is not a cheap
surprise. The car has a good idea, though. Its gearbox computer stores where the clutch sat when it
was new and where it closes now. There's just nothing on the dash that shows you either number.</p>
<p>We have a 2007 Spyder with e-gear and wanted to see them. This is how we got there, along with a
few things we didn't expect.</p>
<h2>One socket, three sets of wires</h2>
<p>There's an ordinary OBD2 port under the dash. Plug an ordinary scanner into it and you get the
engine. That's about it, because the Gallardo spreads its computers over three pins. The engine is on
pin 7. The gearbox is on pin 6. The ABS, gauges, lights and most of the body electronics share pin 13.</p>
<p>A basic KKL cable only listens on pin 7. To hear the rest you need a break out box and one short
jumper wire. Run the wire from jack 13 to jack 7 and the gauges start talking. Move it to jack 6 and
you have the gearbox.</p>
<p>We've left that wire in the wrong place more than once. If you try this, switch the ignition
off before you move it, and keep it well away from jacks 1 and 16. Both have 12 volts on them.</p>
<h2>Parts of it speak German</h2>
<p>Much of the electronics came from Audi, and it shows as soon as a unit introduces itself. The one
that runs the locks and windows calls itself <em>Komfortger&auml;t</em>. Ask the immobilizer for its
name and you get <em>Bitte Adresse 17 eingeben</em>, "please enter address 17." Address 17 is the
instrument cluster. The immobilizer lives inside it and would like you to go ask there.</p>
<p>The gearbox is from the other side of the family. Its computer is closely related to the one in a
Ferrari F430.</p>
<h2>2.42 millimeters</h2>
<p>On our car the clutch closes at 18.89 mm. When it was new, that was 16.47 mm. The difference, 2.42
mm, is the wear. The usual figure for a worn-out Gallardo clutch is 5.6 mm, which leaves ours with
about 57 percent.</p>
<p>That depends on the starting number being right. If a shop fits a clutch and doesn't store the new
position, the math is off from then on. So if you're looking at a car with a "recent clutch," ask for
the invoice, and ask whether the gearbox was set up afterward.</p>
<p>The gearbox also counts. Ours has gone into second 54,503 times, first 45,599 times and reverse
9,025 times. The hydraulic pump has started 138,612 times. We'd want to see those numbers before
buying any e-gear car, right next to the mileage.</p>
<h2>What didn't go to plan</h2>
<p>Bleeding the clutch hydraulics from a laptop worked, but the pressure went from 41 bar to 73. When
you switch the pump on directly, it doesn't stop where it normally would. Our software now checks the
pressure before every pulse and skips the pulse if it's already high.</p>
<p>The climate control has never answered us, and we don't know why yet. The radio didn't either, but
that one's easy: the factory radio is gone, and there's an Android unit in the dash now. The airbag
computer we haven't touched.</p>
<h2>If you have one of these cars</h2>
<p>All of this ended up as a program called <a href="/software">LamboDiag</a>, and yes, we sell it. It's
$299, once, for one car. It runs on Windows, Mac or Linux, and you'll need the cable and the break out
box, which you can buy online. <a href="/software">The LamboDiag page</a> shows where everything plugs
in, with photos.</p>
<p>It's for 2003 to 2008 cars, and so far ours is the only one we've had it on. If yours is an early
coupe or has the six-speed manual, we'd really like to know what it says when you plug in.
<a href="/contact">Drop us a line</a>.</p>
"""


def upgrade():
    if not has_table('blog_posts'):
        return
    posts = sa.table(
        'blog_posts',
        *(sa.column(name, sa.DateTime()) for name in ('created_at', 'updated_at', 'published_at')),
        sa.column('is_published', sa.Boolean()),
        *(sa.column(name, sa.String()) for name in (
            'slug', 'title', 'excerpt', 'content', 'cover_image_url', 'author_name', 'seo_title', 'seo_description')))
    if op.get_bind().execute(sa.select(posts.c.slug).where(posts.c.slug == SLUG)).first():
        return
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    op.execute(posts.insert().values(
        created_at=now, updated_at=now, published_at=now, is_published=True, slug=SLUG, title=TITLE,
        excerpt=EXCERPT, content=CONTENT, cover_image_url='/static/images/software/e-gear-1600.webp',
        author_name='Marshall Auto, LLC', seo_title='Gallardo E-Gear Clutch Wear: Reading It on Our 2007 Spyder',
        seo_description=EXCERPT))


def downgrade():
    pass  # the post may have been edited since; remove it in the blog admin
