import json
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlsplit
from urllib.robotparser import RobotFileParser

from bs4 import BeautifulSoup

from app import create_app, db
from app.buyer_guides import BUYER_GUIDES
from app.models import BlogPost, Review, Vehicle, VehicleImage
from app.utils import structured_data_vehicle
from config import TestingConfig


def robots_rules(client):
    rules = RobotFileParser()
    rules.parse(client.get('/robots.txt').get_data(as_text=True).splitlines())
    return rules


def schema_types(schema):
    types = schema.get('@type')
    return types if isinstance(types, list) else [types]


class SeoTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestingConfig)
        self.app.config['SITE_URL'] = 'http://localhost'
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        self.client = self.app.test_client()
        for number in range(13):
            db.session.add(Vehicle(
                slug=f'test-car-{number}', year=2020, make='Toyota', model='Camry',
                price=12000, mileage=50000, body_style='Sedan', condition='used',
                status='available', title_status='clean',
            ))
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def page(self, path):
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        return BeautifulSoup(response.data, 'html.parser')

    def test_homepage_title_targets_local_used_car_search_without_repeating_brand(self):
        html = self.page('/')
        title = html.title.get_text(strip=True)
        self.assertEqual(
            title,
            'Used Cars for Sale in Sanford, NC | Marshall Auto, LLC',
        )
        self.assertEqual(html.select_one('meta[property="og:title"]')['content'], title)
        self.assertEqual(html.select_one('meta[name="twitter:title"]')['content'], title)

    def test_social_metadata_matches_page_specific_search_metadata(self):
        paths = (
            '/about',
            '/contact',
            '/financing',
            '/sell-your-car',
            '/service-area',
            '/blog',
            '/coming-soon',
            '/inventory',
            '/inventory/test-car-0',
            '/saved-vehicles',
            '/compare',
        )
        for path in paths:
            with self.subTest(path=path):
                html = self.page(path)
                title = html.title.get_text(strip=True)
                description = html.select_one('meta[name="description"]')['content']
                self.assertEqual(html.select_one('meta[property="og:title"]')['content'], title)
                self.assertEqual(html.select_one('meta[name="twitter:title"]')['content'], title)
                self.assertEqual(html.select_one('meta[property="og:description"]')['content'], description)
                self.assertEqual(html.select_one('meta[name="twitter:description"]')['content'], description)

    def test_guides_are_linked_from_key_pages_and_titles_are_distinct(self):
        self.app.test_cli_runner().invoke(args=['publish-buyer-guides'])
        slug = BUYER_GUIDES[0]['slug']
        titles = set()
        for path in ('/', '/about', '/financing', '/sell-your-car', '/contact',
                     '/service-area', '/blog', '/coming-soon'):
            with self.subTest(path=path):
                html = self.page(path)
                titles.add(html.title.get_text(strip=True))
                if path not in ('/contact', '/blog', '/coming-soon'):
                    self.assertIsNotNone(html.select_one(f'a[href="/blog/{slug}"]'))
        self.assertEqual(len(titles), 8)

    def test_homepage_preloads_hero_image_for_faster_paint(self):
        html = self.page('/')
        preloads = html.select('link[rel="preload"][as="image"][fetchpriority="high"]')
        hrefs = {link.get('href') for link in preloads}
        self.assertIn('/static/images/gallardo_cover.webp', hrefs)
        self.assertIn('/static/images/gallardo_cover.jpg', hrefs)
        webp = next(link for link in preloads if link.get('href', '').endswith('.webp'))
        self.assertEqual(webp.get('type'), 'image/webp')

    def test_homepage_has_mobile_friendly_google_maps_directions_link(self):
        html = self.page('/')
        directions = next(
            link for link in html.select('a[href]')
            if link.get_text(' ', strip=True) == 'Get Directions'
        )
        self.assertEqual(urlsplit(directions['href']).netloc, 'www.google.com')
        self.assertEqual(
            parse_qs(urlsplit(directions['href']).query)['destination'],
            ['360 Wilson Rd, Sanford, NC 27332'],
        )
        self.assertEqual(directions.get('target'), '_blank')
        self.assertIn('noopener', directions.get('rel', []))

    def test_dealership_schema_omits_self_serving_rating_markup(self):
        db.session.add(Review(
            author_name='Test Customer',
            rating=5,
            content='A test review.',
            is_approved=True,
        ))
        db.session.commit()

        html = self.page('/')
        schemas = [
            json.loads(script.string)
            for script in html.select('script[type="application/ld+json"]')
        ]
        dealership = next(schema for schema in schemas if schema.get('@type') == 'AutoDealer')
        self.assertNotIn('aggregateRating', dealership)
        self.assertEqual(
            dealership['hasMap'],
            self.app.config['GOOGLE_BUSINESS_URL'],
        )
        self.assertIn('A test review.', html.get_text())
        self.assertIn('Rated 5.0 out of 5 stars based on 1 reviews.', html.get_text())

    def test_dealership_schema_omits_placeholder_product_catalog(self):
        """Category Product stubs lack offers and fail Google Product rich results."""
        for path in ('/', '/about', '/contact', '/inventory/test-car-0'):
            html = self.page(path)
            schemas = [
                json.loads(script.string)
                for script in html.select('script[type="application/ld+json"]')
            ]
            dealership = next(
                schema for schema in schemas if schema.get('@type') == 'AutoDealer'
            )
            self.assertNotIn('hasOfferCatalog', dealership)
            products = [schema for schema in schemas if 'Product' in schema_types(schema)]
            cars = [schema for schema in schemas if 'Car' in schema_types(schema)]
            # The only Products are real cars, each with a priced offer.
            self.assertEqual(products, cars)
            self.assertEqual(len(cars), 1 if path.startswith('/inventory/') else 0)
            for car in cars:
                self.assertIn('offers', car)
                self.assertEqual(car['offers'].get('@type'), 'Offer')
                self.assertIn(car['offers'].get('priceCurrency'), (None, 'USD', 'usd'))
                self.assertTrue(car['offers'].get('price') or car['offers'].get('priceSpecification'))

    def test_inventory_pagination_canonical_keeps_page_not_tracking(self):
        html = self.page('/inventory?page=2&utm_source=test')
        self.assertEqual(html.select_one('link[rel="canonical"]')['href'],
                         'http://localhost/inventory?page=2')
        self.assertEqual(html.select_one('meta[name="robots"]')['content'], 'index, follow')
        html = self.page('/inventory?page=1')
        self.assertEqual(html.select_one('link[rel="canonical"]')['href'], 'http://localhost/inventory')

    def test_out_of_range_pages_return_404(self):
        for query in ('page=3', 'page=9999', 'page=0', 'page=-1'):
            response = self.client.get(f'/inventory?{query}')
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.headers['X-Robots-Tag'], 'noindex, follow')

    def test_error_pages_are_noindex_without_homepage_canonical(self):
        response = self.client.get('/no-such-page-for-seo-check')
        self.assertEqual(response.status_code, 404)
        html = BeautifulSoup(response.data, 'html.parser')
        self.assertEqual(html.select_one('meta[name="robots"]')['content'], 'noindex, follow')
        self.assertIsNone(html.select_one('link[rel="canonical"]'))
        self.assertIsNone(html.select_one('link[rel="alternate"][hreflang="x-default"]'))
        self.assertEqual(response.headers['X-Robots-Tag'], 'noindex, follow')

    def test_blog_index_description_is_a_full_search_snippet(self):
        html = self.page('/blog')
        description = html.select_one('meta[name="description"]')['content']
        self.assertGreaterEqual(len(description), 120)
        self.assertLessEqual(len(description), 160)

    def test_filters_and_sorts_are_noindex_on_every_page(self):
        for query in ('make=Toyota', 'make=Toyota&page=2', 'min_price=0', 'sort=price_asc'):
            html = self.page(f'/inventory?{query}')
            self.assertEqual(html.select_one('meta[name="robots"]')['content'], 'noindex, follow')
            self.assertEqual(html.select_one('link[rel="canonical"]')['href'], 'http://localhost/inventory')

    def test_dedicated_landing_pagination_remains_indexable(self):
        path = '/inventory/used-cars-for-sale-in-sanford-nc'
        html = self.page(f'{path}?page=2')
        self.assertEqual(html.select_one('link[rel="canonical"]')['href'], f'http://localhost{path}?page=2')
        self.assertEqual(html.select_one('meta[name="robots"]')['content'], 'index, follow')

    def test_in_stock_models_get_specific_indexable_inventory_pages(self):
        path = '/inventory/models/toyota-camry'
        html = self.page(path)
        self.assertEqual(html.select_one('h1').get_text(' ', strip=True), 'Used Toyota Camry for Sale')
        self.assertEqual(
            html.select_one('link[rel="canonical"]')['href'],
            f'http://localhost{path}',
        )
        self.assertEqual(html.select_one('meta[name="robots"]')['content'], 'index, follow')
        self.assertIn('13 vehicles', html.get_text())
        self.assertIsNotNone(html.select_one('.vehicle-card'))
        self.assertIn(f'http://localhost{path}', self.sitemap_pages())

    def test_model_landings_are_linked_from_inventory_and_disappear_when_out_of_stock(self):
        html = self.page('/inventory')
        self.assertIsNotNone(html.select_one(
            'a[href="/inventory/models/toyota-camry"]',
        ))

        Vehicle.query.update({'status': 'sold'})
        db.session.commit()
        self.assertEqual(self.client.get('/inventory/models/toyota-camry').status_code, 404)
        self.assertNotIn(
            'http://localhost/inventory/models/toyota-camry',
            self.sitemap_pages(),
        )

    def test_empty_inventory_is_noindex(self):
        Vehicle.query.update({'status': 'sold'})
        db.session.commit()
        html = self.page('/inventory')
        self.assertEqual(html.select_one('meta[name="robots"]')['content'], 'noindex, follow')

    def sitemap_pages(self):
        response = self.client.get('/sitemap.xml')
        self.assertEqual(response.status_code, 200)
        namespace = {'sm': 'http://www.sitemaps.org/schemas/sitemap/0.9'}
        return {
            entry.find('sm:loc', namespace).text: entry.find('sm:lastmod', namespace)
            for entry in ET.fromstring(response.data).findall('sm:url', namespace)
        }

    def test_external_seo_urls_use_site_origin_behind_proxy(self):
        site_url = 'https://marshallautosanford.com'
        self.app.config['SITE_URL'] = site_url
        self.app.config['SERVER_NAME'] = '127.0.0.1:8080'
        proxy_headers = {
            'X-Forwarded-Host': '127.0.0.1:8080',
            'X-Forwarded-Proto': 'http',
        }

        sitemap = self.client.get('/sitemap.xml', headers=proxy_headers)
        namespace = {'sm': 'http://www.sitemaps.org/schemas/sitemap/0.9'}
        locations = [
            entry.find('sm:loc', namespace).text
            for entry in ET.fromstring(sitemap.data).findall('sm:url', namespace)
        ]
        self.assertTrue(locations)
        self.assertTrue(all(url.startswith(f'{site_url}/') for url in locations))
        self.assertFalse(any('127.0.0.1' in url for url in locations))

        page = self.client.get('/inventory', headers=proxy_headers)
        html = BeautifulSoup(page.data, 'html.parser')
        self.assertEqual(
            html.select_one('link[rel="canonical"]')['href'],
            f'{site_url}/inventory',
        )
        robots = self.client.get('/robots.txt', headers=proxy_headers)
        self.assertIn(f'Sitemap: {site_url}/sitemap.xml', robots.get_data(as_text=True))

    def test_ip_host_redirects_safe_requests_to_canonical_domain(self):
        self.app.config['CANONICAL_IP_REDIRECT'] = True
        self.app.config['SERVER_NAME'] = '66.179.208.91'
        response = self.client.get(
            '/inventory?page=2&utm_source=ip',
            base_url='http://66.179.208.91',
        )
        self.assertEqual(response.status_code, 301)
        self.assertEqual(
            response.headers['Location'],
            'http://localhost/inventory?page=2&utm_source=ip',
        )

        response = self.client.post('/', base_url='http://66.179.208.91')
        self.assertEqual(response.status_code, 405)

    def test_sitemap_dates_are_only_real_content_timestamps(self):
        vehicle = Vehicle.query.filter_by(slug='test-car-0').one()
        vehicle.updated_at = datetime(2026, 9, 1)
        db.session.commit()
        pages = self.sitemap_pages()
        self.assertEqual(pages['http://localhost/inventory/test-car-0'].text, '2026-09-01T00:00:00Z')
        latest_update = max(vehicle.updated_at for vehicle in Vehicle.query.all())
        self.assertEqual(pages['http://localhost/inventory'].text, latest_update.isoformat() + 'Z')
        for path in ('/', '/about', '/contact', '/service-area', '/blog'):
            self.assertIsNone(pages[f'http://localhost{path}'])

    def test_sitemap_lists_stocked_landings_and_retains_sold_vehicles(self):
        pages = self.sitemap_pages()
        self.assertFalse(any('rebuilt-title-cars' in url for url in pages))
        self.assertTrue(any('used-toyota-for-sale' in url for url in pages))
        self.assertTrue(any('used-sedans-for-sale' in url for url in pages))
        vehicle = Vehicle.query.filter_by(slug='test-car-0').one()
        vehicle.title_status = 'rebuilt'
        db.session.commit()
        self.assertTrue(any('rebuilt-title-cars' in url for url in self.sitemap_pages()))
        vehicle.status = 'sold'
        db.session.commit()
        pages = self.sitemap_pages()
        self.assertIn('http://localhost/inventory/test-car-0', pages)
        self.assertFalse(any('rebuilt-title-cars' in url for url in pages))
        Vehicle.query.delete()
        db.session.commit()
        self.assertFalse(any('/inventory' in url for url in self.sitemap_pages()))

    def test_sitemap_lists_every_stocked_make_landing(self):
        makes = ['Acura', 'Audi', 'BMW', 'Buick', 'Chevrolet', 'Dodge', 'Ford', 'GMC',
                 'Honda', 'Jeep', 'Mazda', 'Volvo']
        for index, make in enumerate(makes):
            db.session.add(Vehicle(
                slug=f'make-car-{index}', year=2020, make=make, model='Base',
                price=12000, mileage=50000, body_style='Sedan', condition='used',
                status='available', title_status='clean',
            ))
        db.session.commit()
        pages = self.sitemap_pages()
        for make in makes:
            self.assertIn(
                f'http://localhost/inventory/used-{make.lower()}-for-sale-in-sanford-nc', pages,
            )

    def test_sitemap_landings_are_indexable_and_self_canonical(self):
        for url in self.sitemap_pages():
            if '-for-sale-in-' not in url:
                continue
            html = self.page(url)
            self.assertEqual(html.select_one('meta[name="robots"]')['content'], 'index, follow')
            self.assertEqual(html.select_one('link[rel="canonical"]')['href'], url)
            self.assertIsNotNone(html.select_one('.vehicle-card'))

    def test_sitemap_price_and_certified_landings_require_matching_stock(self):
        prefix = 'http://localhost/inventory/'
        cheap = prefix + 'cheap-used-cars-under-15000-in-sanford-nc'
        premium = prefix + 'luxury-used-cars-30000-plus-in-sanford-nc'
        certified = prefix + 'certified-pre-owned-in-sanford-nc'
        pages = self.sitemap_pages()
        self.assertIn(cheap, pages)
        self.assertNotIn(premium, pages)
        self.assertNotIn(certified, pages)
        inventory = self.page('/inventory')
        self.assertIsNotNone(inventory.select_one(f'a[href="{cheap.removeprefix("http://localhost")}"]'))
        self.assertIsNone(inventory.select_one(f'a[href="{premium.removeprefix("http://localhost")}"]'))
        self.assertIsNone(inventory.select_one(f'a[href="{certified.removeprefix("http://localhost")}"]'))

        db.session.add_all([
            Vehicle(slug='budget-sale-price', year=2020, make='BMW', model='X3',
                    price=31000, sale_price=14000, mileage=40000, status='available'),
            Vehicle(slug='premium-certified', year=2021, make='BMW', model='X5',
                    price=32000, mileage=30000, status='available', condition='certified'),
            Vehicle(slug='hidden-premium', year=2022, make='Audi', model='A4',
                    price=40000, mileage=20000, status='available', is_coming_soon=True),
        ])
        db.session.commit()
        pages = self.sitemap_pages()
        inventory = self.page('/inventory')
        for url in (cheap, premium, certified):
            self.assertIn(url, pages)
            self.assertIsNotNone(inventory.select_one(f'a[href="{url.removeprefix("http://localhost")}"]'))
            html = self.page(url)
            self.assertEqual(html.select_one('meta[name="robots"]')['content'], 'index, follow')
            self.assertEqual(html.select_one('link[rel="canonical"]')['href'], url)
            self.assertIsNotNone(html.select_one('.vehicle-card'))
        certified_html = self.page(certified)
        self.assertIsNotNone(certified_html.select_one('a[href="/inventory/premium-certified"]'))
        self.assertIsNone(certified_html.select_one('a[href="/inventory/budget-sale-price"]'))
        self.assertIsNone(certified_html.select_one('#inventory-search-alert'))
        premium_html = self.page(premium)
        self.assertIsNone(premium_html.select_one('a[href="/inventory/budget-sale-price"]'))
        self.assertIsNone(premium_html.select_one('a[href="/inventory/hidden-premium"]'))
        self.assertIsNotNone(self.page(cheap).select_one('a[href="/inventory/budget-sale-price"]'))

        Vehicle.query.filter_by(slug='premium-certified').one().status = 'sold'
        db.session.commit()
        pages = self.sitemap_pages()
        self.assertNotIn(premium, pages)
        self.assertNotIn(certified, pages)
        self.assertEqual(self.page(certified).select_one('meta[name="robots"]')['content'],
                         'noindex, follow')
        fallback = self.client.get('/inventory/certified-pre-owned-in-unknown-nc', follow_redirects=True)
        self.assertEqual(fallback.status_code, 200)
        self.assertEqual(BeautifulSoup(fallback.data, 'html.parser')
                         .select_one('meta[name="robots"]')['content'], 'noindex, follow')

    def test_sitemap_make_landing_matches_original_make_capitalization(self):
        db.session.add(Vehicle(
            slug='bmw-car', year=2020, make='BMW', model='X3',
            price=20000, mileage=40000, status='available',
        ))
        db.session.commit()
        path = '/inventory/used-bmw-for-sale-in-sanford-nc'
        self.assertIn(f'http://localhost{path}', self.sitemap_pages())
        html = self.page(path)
        self.assertEqual(html.select_one('meta[name="robots"]')['content'], 'index, follow')
        self.assertIsNotNone(html.select_one('a[href="/inventory/bmw-car"]'))

    def test_stocked_landings_have_crawlable_internal_links(self):
        make_path = '/inventory/used-toyota-for-sale-in-sanford-nc'
        style_path = '/inventory/used-sedans-for-sale-in-sanford-nc'
        for path in ('/inventory', '/service-area'):
            html = self.page(path)
            for target in (make_path, style_path):
                self.assertIsNotNone(html.select_one(f'a[href="http://localhost{target}"]'))
            self.assertIsNone(html.select_one('a[href*="rebuilt-title-cars-for-sale-in-"]'))

    def test_vehicle_offer_has_no_invented_expiration(self):
        html = self.page('/inventory/test-car-0')
        schemas = [json.loads(script.string) for script in html.select('script[type="application/ld+json"]')]
        vehicle = next(schema for schema in schemas if 'Car' in schema_types(schema))
        self.assertNotIn('priceValidUntil', vehicle['offers'])
        self.assertEqual(vehicle['offers']['availability'], 'https://schema.org/InStock')

    def publish_guides(self):
        result = self.app.test_cli_runner().invoke(args=['publish-buyer-guides'])
        self.assertEqual(result.exit_code, 0, result.output)
        return result

    def test_guides_publish_once_and_preserve_admin_changes(self):
        self.assertIn('Published 6', self.publish_guides().output)
        guide = BlogPost.query.filter_by(slug=BUYER_GUIDES[0]['slug']).one()
        published_at = guide.published_at
        guide.content = '<p>Edited by admin</p>'
        guide.is_published = False
        db.session.commit()
        updated_at = guide.updated_at
        self.assertIn('Published 0', self.publish_guides().output)
        db.session.refresh(guide)
        self.assertEqual(BlogPost.query.count(), 6)
        self.assertEqual(guide.content, '<p>Edited by admin</p>')
        self.assertFalse(guide.is_published)
        self.assertEqual(guide.published_at, published_at)
        self.assertEqual(guide.updated_at, updated_at)
        self.assertEqual(self.client.get(f'/blog/{guide.slug}').status_code, 404)
        self.assertNotIn(f'http://localhost/blog/{guide.slug}', self.sitemap_pages())
        for path in ('/inventory', '/service-area', '/inventory/test-car-0'):
            html = self.page(path)
            self.assertIsNone(html.select_one(f'a[href="/blog/{guide.slug}"]'))

    def test_new_guides_publish_for_sites_initialized_with_the_original_guides(self):
        from app.models import SiteSetting
        db.session.add(SiteSetting(key='buyer_guides_v1_published', value='1'))
        db.session.commit()
        self.assertIn('Published 3', self.publish_guides().output)
        self.assertEqual(
            [post.slug for post in BlogPost.query.all()],
            [guide['slug'] for guide in BUYER_GUIDES[3:]],
        )
        self.assertIn('Published 0', self.publish_guides().output)

    def test_guides_are_indexable_linked_and_have_real_schema_dates(self):
        self.publish_guides()
        sitemap = self.sitemap_pages()
        for guide in BlogPost.query.all():
            path = f'/blog/{guide.slug}'
            html = self.page(path)
            self.assertEqual(html.select_one('link[rel="canonical"]')['href'],
                             f'http://localhost{path}')
            self.assertEqual(html.select_one('meta[name="robots"]')['content'], 'index, follow')
            schema = next(json.loads(script.string)
                          for script in html.select('script[type="application/ld+json"]')
                          if json.loads(script.string).get('@type') == 'Article')
            self.assertEqual(schema['datePublished'], guide.published_at.isoformat() + 'Z')
            self.assertEqual(schema['dateModified'], guide.updated_at.isoformat() + 'Z')
            self.assertEqual(sitemap[f'http://localhost{path}'].text,
                             guide.updated_at.isoformat() + 'Z')
            self.assertTrue(html.select('.blog-post-content a[href^="https://"]'))
            for anchor in html.select('.blog-post-content a[href^="/"]'):
                self.assertEqual(self.client.get(anchor['href']).status_code, 200, anchor['href'])
            for source in ('/blog', '/inventory', '/service-area', '/inventory/test-car-0'):
                self.assertIsNotNone(self.page(source).select_one(f'a[href="{path}"]'))
            related = html.select_one('aside[aria-label="Related buying guides"]')
            self.assertIsNotNone(related)
            self.assertIsNone(related.select_one(f'a[href="{path}"]'))

    def test_guide_initialization_preserves_existing_draft_and_later_deletion(self):
        draft = BlogPost(slug=BUYER_GUIDES[0]['slug'], title='Existing draft',
                         content='<p>Original draft</p>', is_published=False)
        db.session.add(draft)
        db.session.commit()
        self.assertIn('Published 5', self.publish_guides().output)
        db.session.refresh(draft)
        self.assertEqual(draft.title, 'Existing draft')
        self.assertFalse(draft.is_published)
        self.assertIsNone(draft.published_at)
        db.session.delete(draft)
        db.session.commit()
        self.assertIn('Published 0', self.publish_guides().output)
        self.assertEqual(BlogPost.query.count(), 5)

    def test_article_dates_cover_space_and_draft_related_exclusion(self):
        self.publish_guides()
        guide = BlogPost.query.first()
        guide.cover_image_url = '/static/images/og-default.jpg'
        guide.published_at = datetime(2026, 1, 1)
        guide.updated_at = guide.published_at + timedelta(days=2)
        draft = BlogPost.query.filter(BlogPost.id != guide.id).first()
        draft.is_published = False
        db.session.commit()
        html = self.page(f'/blog/{guide.slug}')
        self.assertEqual(len(html.select('time')), 2)
        image = html.select_one('.ratio-16x9 img')
        self.assertEqual((image['width'], image['height']), ('1200', '675'))
        self.assertIn('object-fit-contain', image['class'])
        related = html.select_one('aside[aria-label="Related buying guides"]')
        self.assertIsNone(related.select_one(f'a[href="/blog/{draft.slug}"]'))

    def test_blog_meta_description_falls_back_to_plain_text_content(self):
        post = BlogPost(
            title='Local used-car buying tips',
            slug='local-used-car-buying-tips',
            content=(
                '<p>Compare vehicle history reports and inspection notes.</p>'
                '<p>Ask questions before you buy.</p>'
            ),
            is_published=True,
        )
        db.session.add(post)
        db.session.commit()

        html = self.page(f'/blog/{post.slug}')
        description = html.select_one('meta[name="description"]')['content']
        self.assertEqual(
            description,
            'Compare vehicle history reports and inspection notes. Ask questions before you buy.',
        )
        article = next(
            json.loads(script.string)
            for script in html.select('script[type="application/ld+json"]')
            if json.loads(script.string).get('@type') == 'Article'
        )
        self.assertEqual(article['description'], description)

    def add_sold(self, slug, days_ago, **extra):
        from datetime import timedelta
        from app.models import utcnow
        vehicle = Vehicle(
            slug=slug, year=2018, make='Honda', model='Civic', price=9000, mileage=70000,
            condition='used', status='sold', sold_at=utcnow() - timedelta(days=days_ago), **extra,
        )
        db.session.add(vehicle)
        db.session.commit()
        return vehicle

    def test_inventory_shows_recently_sold_vehicles_marked_sold(self):
        self.add_sold('sold-recent', 10)
        self.add_sold('sold-older', 120)
        self.add_sold('sold-too-old', 400)
        self.add_sold('sold-coming-soon', 5, is_coming_soon=True)
        no_date = Vehicle(slug='sold-no-date', year=2017, make='Ford', model='Fit', price=5000,
                          mileage=1, condition='used', status='sold')
        db.session.add(no_date)
        db.session.commit()

        html = self.page('/inventory')
        section = html.select_one('#recently-sold')
        self.assertIsNotNone(section)
        links = [a['href'] for a in section.select('a[href^="/inventory/"]')]
        self.assertEqual(links[:2], ['/inventory/sold-recent', '/inventory/sold-older'])
        self.assertEqual(len([l for l in links if l != '/inventory/history']), 2)
        self.assertEqual(len(section.select('.badge')), 2)
        self.assertIn('Sold', section.select_one('.badge').get_text())
        grid_links = [a['href'] for a in html.select('.inventory-grid a[href^="/inventory/"]')]
        self.assertNotIn('/inventory/sold-recent', grid_links)
        self.assertIn('Showing 12 of 13 vehicles', html.get_text(' ', strip=True))

    def test_recently_sold_is_capped_and_hidden_when_filtering_or_paging(self):
        for number in range(10):
            self.add_sold(f'sold-{number}', number + 1)
        html = self.page('/inventory')
        self.assertEqual(len(html.select('#recently-sold .sold-strip > a')), 8)
        for path in ('/inventory?page=2', '/inventory?make=Toyota', '/inventory?sort=price_low',
                     '/inventory/used-sedans-for-sale-in-sanford-nc'):
            self.assertIsNone(self.page(path).select_one('#recently-sold'), path)

    def test_recently_sold_section_absent_without_sold_vehicles(self):
        self.assertIsNone(self.page('/inventory').select_one('#recently-sold'))

    def test_blog_posts_link_to_available_vehicles(self):
        post = BlogPost(title='Buying tips', slug='buying-tips', content='<p>Tips.</p>', is_published=True)
        sold = Vehicle(
            slug='sold-car', year=2019, make='Ford', model='Focus', price=9000,
            mileage=60000, condition='used', status='sold',
        )
        db.session.add_all([post, sold])
        db.session.commit()

        html = self.page(f'/blog/{post.slug}')
        picks = html.select_one('aside[aria-label="Vehicles in stock now"]')
        links = [a['href'] for a in picks.select('a[href^="/inventory/"]')]
        self.assertEqual(len(links), 3)
        self.assertTrue(all(href.startswith('/inventory/test-car-') for href in links))
        self.assertNotIn('/inventory/sold-car', links)

    def test_blog_meta_description_prefers_editor_seo_description(self):
        post = BlogPost(
            title='Local used-car buying tips',
            slug='local-used-car-buying-tips-custom',
            excerpt='General excerpt.',
            seo_description='Editor-written search description.',
            content='<p>Article content.</p>',
            is_published=True,
        )
        db.session.add(post)
        db.session.commit()

        html = self.page(f'/blog/{post.slug}')
        self.assertEqual(
            html.select_one('meta[name="description"]')['content'],
            'Editor-written search description.',
        )

    def test_local_visit_details_use_configuration_and_actual_location(self):
        self.app.config.update(
            BUSINESS_ADDRESS='123 Test Street', BUSINESS_CITY='Sanford',
            BUSINESS_HOURS={'Monday': '11:00 AM - 5:00 PM'},
        )
        for prefix in ('used-cars', 'used-toyota', 'used-sedans'):
            html = self.page(f'/inventory/{prefix}-for-sale-in-raleigh-nc')
            text = html.get_text(' ', strip=True)
            self.assertIn('123 Test Street', text)
            self.assertIn('not in Raleigh', text)
            self.assertIn('11:00 AM - 5:00 PM', text)
            directions = html.select_one('a[href*="maps/dir/"][href*="origin="]')
            self.assertIn('origin=Raleigh', directions['href'])
            self.assertIn('destination=123', directions['href'])
            self.assertIsNotNone(html.select_one('.vehicle-card'))
        self.assertNotIn('not in Sanford', self.page(
            '/inventory/used-cars-for-sale-in-sanford-nc').get_text())
        self.assertIsNone(self.page('/inventory').select_one('a[href*="origin="]'))

    def test_vehicle_hero_preload_and_slides_share_responsive_candidates(self):
        vehicle = Vehicle.query.filter_by(slug='test-car-0').one()
        db.session.add_all([
            VehicleImage(vehicle_id=vehicle.id, filename='hero.jpg', width=1200,
                         height=900, is_primary=True),
            VehicleImage(vehicle_id=vehicle.id, filename='small.jpg', width=250, height=200),
        ])
        db.session.commit()
        html = self.page('/inventory/test-car-0')
        hero = html.select_one('#main-gallery-image')
        preload = html.select_one('link[rel="preload"][as="image"][fetchpriority="high"]')
        self.assertEqual(hero['srcset'], preload['imagesrcset'])
        self.assertEqual(hero['sizes'], preload['imagesizes'])
        self.assertEqual(hero['src'], preload['href'])
        self.assertIn('hero_thumbnail.jpg 300w', hero['srcset'])
        self.assertIn('hero_card.jpg 600w', hero['srcset'])
        self.assertIn('hero.jpg 1200w', hero['srcset'])
        self.assertNotIn('hero_detail', hero['srcset'])
        thumbs = html.select('.thumbnail-btn')
        self.assertEqual(thumbs[0]['data-srcset'], hero['srcset'])
        self.assertEqual(thumbs[1]['data-srcset'], '')

    def test_vehicle_without_images_keeps_hero_fallback(self):
        html = self.page('/inventory/test-car-0')
        hero = html.select_one('#main-gallery-image')
        preload = html.select_one('link[rel="preload"][as="image"][fetchpriority="high"]')
        self.assertEqual(hero['src'], preload['href'])
        self.assertNotIn('srcset', hero.attrs)
        self.assertNotIn('imagesrcset', preload.attrs)
    def test_vehicle_image_alt_is_descriptive_and_local(self):
        vehicle = Vehicle.query.filter_by(slug='test-car-0').one()
        vehicle.exterior_color = 'Silver'
        vehicle.trim = 'LE'
        db.session.commit()
        alt = vehicle.image_alt()
        self.assertEqual(
            alt,
            '2020 Toyota Camry LE Silver for sale in Sanford, NC at Marshall Auto, LLC',
        )
        self.assertIn('photo 2', vehicle.image_alt(view_index=2))
        detail = self.page('/inventory/test-car-0')
        self.assertEqual(detail.select_one('#main-gallery-image')['alt'], alt)
        # Force this vehicle onto the first inventory page by making it newest.
        vehicle.created_at = datetime.utcnow()
        db.session.commit()
        inventory = self.page('/inventory')
        matching = [
            img['alt'] for img in inventory.select('.vehicle-card img')
            if 'LE Silver' in img.get('alt', '')
        ]
        self.assertEqual(matching, [alt])

    def test_blog_article_schema_has_absolute_image_and_page_entity(self):
        post = BlogPost(
            title='Inspect before you buy',
            slug='inspect-before-you-buy',
            content='<p>One two three four five six seven eight nine ten.</p>',
            cover_image_url='/static/images/og-default.jpg',
            is_published=True,
            published_at=datetime(2026, 2, 1),
            updated_at=datetime(2026, 2, 2),
        )
        db.session.add(post)
        db.session.commit()
        html = self.page('/blog/inspect-before-you-buy')
        article = next(
            json.loads(script.string)
            for script in html.select('script[type="application/ld+json"]')
            if json.loads(script.string).get('@type') == 'Article'
        )
        self.assertEqual(article['image'], ['http://localhost/static/images/og-default.jpg'])
        self.assertEqual(article['mainEntityOfPage']['@type'], 'WebPage')
        self.assertEqual(article['mainEntityOfPage']['@id'], 'http://localhost/blog/inspect-before-you-buy')
        self.assertEqual(article['inLanguage'], 'en-US')
        self.assertGreaterEqual(article['wordCount'], 10)
        self.assertEqual(article['isPartOf']['@id'], 'http://localhost/#website')

    def test_indexnow_key_file_and_robots_allow(self):
        self.app.config['INDEXNOW_KEY'] = 'test-indexnow-key'
        self.app.config['INDEXNOW_ENABLED'] = True
        response = self.client.get('/test-indexnow-key.txt')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_data(as_text=True), 'test-indexnow-key')
        legacy = self.client.get('/indexnow/test-indexnow-key.txt')
        self.assertEqual(legacy.status_code, 200)
        self.assertEqual(legacy.get_data(as_text=True), 'test-indexnow-key')
        self.assertEqual(self.client.get('/wrong-key.txt').status_code, 404)
        self.assertEqual(self.client.get('/indexnow/wrong-key.txt').status_code, 404)
        robots = robots_rules(self.client)
        self.assertTrue(robots.can_fetch('bingbot', '/test-indexnow-key.txt'))
        self.assertTrue(robots.can_fetch('bingbot', '/indexnow/test-indexnow-key.txt'))

    def test_robots_protects_private_paths_but_not_rendering_or_inventory(self):
        robots = robots_rules(self.client)
        for path in ('/admin/', '/admin/leads', '/carfax/1/download', '/static/uploads/carfax/a.pdf',
                     '/api/vehicles-summary', '/api/search/suggest', '/saved-vehicles', '/compare'):
            self.assertFalse(robots.can_fetch('Googlebot', path), path)
        for path in ('/', '/inventory', '/inventory/test-car-0', '/vin/1HGCM82633A004352',
                     '/static/css/main.css', '/static/uploads/vehicles/a.jpg', '/api/google-reviews'):
            self.assertTrue(robots.can_fetch('Googlebot', path), path)

    def test_other_city_category_pages_defer_to_the_home_city(self):
        db.session.add(Vehicle(
            slug='rebuilt-premium', year=2021, make='BMW', model='X5', price=32000, mileage=30000,
            body_style='SUV', status='available', condition='certified', title_status='rebuilt',
        ))
        db.session.commit()
        pages = self.sitemap_pages()
        service_area = self.page('/service-area')
        for prefix in ('used-toyota-for-sale', 'used-sedans-for-sale', 'rebuilt-title-cars-for-sale',
                       'cheap-used-cars-under-15000', 'luxury-used-cars-30000-plus', 'certified-pre-owned'):
            with self.subTest(prefix=prefix):
                home = f'http://localhost/inventory/{prefix}-in-sanford-nc'
                away = f'/inventory/{prefix}-in-raleigh-nc'
                html = self.page(away)
                self.assertEqual(html.select_one('link[rel="canonical"]')['href'], home)
                self.assertIsNotNone(html.select_one('.vehicle-card'))
                self.assertIn('near Raleigh', html.select_one('h1').get_text())
                self.assertIn(home, pages)
                self.assertNotIn(f'http://localhost{away}', pages)
                for source in (html, service_area):
                    self.assertIsNone(source.select_one(f'a[href$="{prefix}-in-raleigh-nc"]'))

    def test_city_pages_are_honest_about_where_the_dealership_is(self):
        away = '/inventory/used-cars-for-sale-in-raleigh-nc'
        html = self.page(away)
        self.assertEqual(html.select_one('link[rel="canonical"]')['href'], f'http://localhost{away}')
        self.assertIn(f'http://localhost{away}', self.sitemap_pages())
        self.assertIn('near Raleigh, NC', html.select_one('h1').get_text())
        self.assertIn('near Raleigh, NC', html.title.get_text())
        self.assertRegex(html.get_text(), r'roughly 3\d miles from Raleigh in a straight line')
        self.assertIn('in Sanford, NC', self.page(
            '/inventory/used-cars-for-sale-in-sanford-nc').select_one('h1').get_text())

    def test_landing_metadata_fits_search_results_without_unsupported_claims(self):
        db.session.add(Vehicle(
            slug='lambo', year=2007, make='Lamborghini', model='Gallardo', price=95000, mileage=31200,
            body_style='Roadster', status='available', title_status='rebuilt', condition='certified',
        ))
        db.session.commit()
        paths = ['/inventory', '/service-area', '/inventory/lambo', '/inventory/models/lamborghini-gallardo']
        for prefix in ('used-cars-for-sale', 'used-lamborghini-for-sale', 'used-sedans-for-sale',
                       'rebuilt-title-cars-for-sale', 'cheap-used-cars-under-15000',
                       'luxury-used-cars-30000-plus', 'certified-pre-owned'):
            paths += [f'/inventory/{prefix}-in-{city}-nc' for city in ('sanford', 'southern-pines')]
        for path in paths:
            with self.subTest(path=path):
                html = self.page(path)
                self.assertLessEqual(len(html.title.get_text(strip=True)), 65)
                description = html.select_one('meta[name="description"]')['content']
                self.assertLessEqual(len(description), 160)
                self.assertGreaterEqual(len(description), 70)
                copy = ' '.join([
                    description,
                    *(s.string for s in html.select('script[type="application/ld+json"]')),
                ]).lower()
                for claim in ('huge discount', 'save big', 'road-ready', '20-40%', '20\u201340%',
                              'many customers', 'regularly work', 'specializes'):
                    self.assertNotIn(claim, copy)

    def test_vehicle_title_and_description_state_facts(self):
        vehicle = Vehicle.query.filter_by(slug='test-car-0').one()
        vehicle.year, vehicle.make, vehicle.model, vehicle.trim = 2016, 'Kia', 'Forte', 'LX'
        vehicle.price, vehicle.mileage, vehicle.title_status = 6999, 27671, 'rebuilt'
        vehicle.vin = '1HGCM82633A004352'
        db.session.commit()
        html = self.page('/inventory/test-car-0')
        self.assertEqual(html.title.get_text(strip=True),
                         '2016 Kia Forte LX, 27,671 mi, $6,999 | Marshall Auto Sanford NC')
        description = html.select_one('meta[name="description"]')['content']
        self.assertLessEqual(len(description), 160)
        for fact in ('27,671 mi', 'Rebuilt title', '$6,999', vehicle.vin):
            self.assertIn(fact.lower(), description.lower())
        vehicle.seo_title, vehicle.seo_description = 'Editor title', 'Editor description.'
        db.session.commit()
        html = self.page('/inventory/test-car-0')
        self.assertEqual(html.title.get_text(strip=True), 'Editor title | Marshall Auto')
        self.assertEqual(html.select_one('meta[name="description"]')['content'], 'Editor description.')

    def test_vehicle_schema_has_only_known_facts(self):
        vehicle = Vehicle.query.filter_by(slug='test-car-0').one()
        vehicle.vin, vehicle.title_status, vehicle.condition = '1HGCM82633A004352', 'rebuilt', 'certified'
        vehicle.doors, vehicle.passenger_capacity, vehicle.mpg_combined = 4, 5, 30
        vehicle.nhtsa_overall_rating = '5'
        db.session.commit()
        data = structured_data_vehicle(vehicle)
        self.assertEqual(data['@type'], ['Product', 'Car'])
        for key in ('mpn', 'priceCategory', 'color', 'fuelType', 'aggregateRating'):
            self.assertNotIn(key, data)
        self.assertEqual((data['numberOfDoors'], data['vehicleSeatingCapacity'],
                          data['fuelEfficiency']['value']), (4, 5, 30))
        self.assertEqual(data['offers']['seller']['@id'], 'http://localhost/#dealership')
        properties = {item['name']: item['value'] for item in data['additionalProperty']}
        self.assertEqual(properties['Title status'], 'Rebuilt')
        self.assertEqual(properties['Certification'], 'Certified pre-owned')
        self.assertIn('NHTSA overall safety rating', properties)

        vehicle.status = 'sold'
        sold = structured_data_vehicle(vehicle)
        self.assertEqual(sold['@type'], 'Car')
        self.assertNotIn('price', sold['offers'])

    def test_open_status_never_guesses(self):
        from app.utils import dealership_open_status
        self.app.config['BUSINESS_HOURS'] = {
            **{day: '10:00 AM - 5:30 PM' for day in
               ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday')},
            'Sunday': 'Closed',
        }
        # December 12, 2026 is a Saturday; naive values are Sanford time.
        for now, is_open, label in (
            (datetime(2026, 12, 12, 9), False, 'Opens today at 10:00 AM'),
            (datetime(2026, 12, 12, 10), True, 'Open until 5:30 PM'),
            (datetime(2026, 12, 12, 17, 30), False, 'Opens Monday at 10:00 AM'),
            (datetime(2026, 12, 13, 12), False, 'Opens tomorrow at 10:00 AM'),
            (datetime(2026, 7, 14, 18), True, 'Open until 6:30 PM'),
        ):
            with self.subTest(now=now):
                self.assertEqual(dealership_open_status(now), {'is_open': is_open, 'label': label})
        for hours in ({'Saturday': 'By appointment'}, {'Saturday': '10:00 AM - late'}, {},
                      {day: 'Closed' for day in self.app.config['BUSINESS_HOURS']}):
            self.app.config['BUSINESS_HOURS'] = hours
            self.assertIsNone(dealership_open_status(datetime(2026, 12, 12, 12)))

    def test_sitemap_omits_ignored_hints_and_keeps_images(self):
        vehicle = Vehicle.query.filter_by(slug='test-car-0').one()
        db.session.add(VehicleImage(vehicle_id=vehicle.id, filename='hero.jpg', is_primary=True))
        db.session.commit()
        body = self.client.get('/sitemap.xml').get_data(as_text=True)
        self.assertNotIn('<priority>', body)
        self.assertNotIn('<changefreq>', body)
        self.assertIn('/static/uploads/vehicles/hero.jpg</image:loc>', body)


class IndexNowNotifyTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestingConfig)
        self.app.config['SITE_URL'] = 'https://dealer.example'
        self.app.config['INDEXNOW_ENABLED'] = True
        self.app.config['INDEXNOW_KEY'] = 'abc123key'
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        self.client = self.app.test_client()
        self.vehicle = Vehicle(
            slug='ping-camry', year=2019, make='Toyota', model='Camry',
            price=11000, mileage=40000, status='available',
            vin='1HGCM82633A004352',
        )
        db.session.add(self.vehicle)
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def test_submit_urls_posts_indexnow_payload(self):
        from unittest.mock import patch, MagicMock
        from app.indexnow import submit_urls, indexnow_key_location

        captured = {}

        class FakeResp:
            status = 200
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def getcode(self):
                return 200

        def fake_urlopen(req, timeout=0):
            captured['url'] = req.full_url
            captured['body'] = json.loads(req.data.decode('utf-8'))
            captured['timeout'] = timeout
            return FakeResp()

        with patch('app.indexnow.urllib.request.urlopen', side_effect=fake_urlopen):
            result = submit_urls([
                'https://dealer.example/inventory/ping-camry',
                '/inventory',
            ], reason='unit')
        self.assertTrue(result['ok'])
        self.assertEqual(captured['url'], 'https://api.indexnow.org/indexnow')
        self.assertEqual(captured['body']['host'], 'dealer.example')
        self.assertEqual(captured['body']['key'], 'abc123key')
        self.assertEqual(captured['body']['keyLocation'], indexnow_key_location())
        self.assertEqual(
            captured['body']['urlList'],
            [
                'https://dealer.example/inventory/ping-camry',
                'https://dealer.example/inventory',
            ],
        )

    def test_notify_vehicle_includes_detail_vin_and_hubs(self):
        from unittest.mock import patch
        from app.indexnow import notify_vehicle

        with patch('app.indexnow.submit_urls') as submit:
            submit.return_value = {'ok': True}
            notify_vehicle(self.vehicle, reason='test')
        urls = submit.call_args.args[0]
        self.assertIn('https://dealer.example/inventory/ping-camry', urls)
        self.assertIn('https://dealer.example/vin/1HGCM82633A004352', urls)
        self.assertIn('https://dealer.example/inventory', urls)
        self.assertIn('https://dealer.example/', urls)

    def test_disabled_without_key(self):
        from app.indexnow import submit_urls
        self.app.config['INDEXNOW_KEY'] = ''
        self.assertEqual(submit_urls(['https://dealer.example/'], reason='x')['skipped'], True)
