import json
import unittest
from io import BytesIO
from unittest import mock
from urllib.error import URLError
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from app import create_app, db
from app.google_reviews import (
    DEFAULT_BUSINESS_URL,
    google_reviews_summary,
    sync_google_reviews_from_places,
    upsert_google_review,
)
from app.models import Review, SiteSetting, Vehicle
from config import TestingConfig


class GoogleReviewsTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestingConfig)
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        self.client = self.app.test_client()
        self.app.config['GOOGLE_PLACES_LIVE_API_KEY'] = ''
        SiteSetting.set('google_business_url', DEFAULT_BUSINESS_URL)
        SiteSetting.set('google_rating', '4.9')
        SiteSetting.set('google_review_count', '12')
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def test_homepage_shows_google_reviews_section(self):
        review, _ = upsert_google_review(
            author_name='Jordan G',
            rating=5,
            content='Great experience buying a used car in Sanford. Honest pricing.',
            featured=True,
        )
        review.source_url = 'https://maps.google.com/maps/reviews/example'
        db.session.commit()
        html = BeautifulSoup(self.client.get('/').data, 'html.parser')
        section = html.select_one('#customer-reviews')
        self.assertIsNotNone(section)
        text = section.get_text(' ', strip=True)
        self.assertIn('Jordan G', text)
        self.assertIn('4.9', text)
        self.assertIsNotNone(section.select_one(f'a[href="{DEFAULT_BUSINESS_URL}"]'))
        self.assertIsNotNone(section.select_one(f'.review-card a[href="{review.source_url}"]'))
        self.assertIsNotNone(section.select_one('.review-source-google'))

    def test_vehicle_page_links_to_google_reviews(self):
        vehicle = Vehicle(
            slug='google-review-car', year=2017, make='Honda', model='Civic',
            body_style='Sedan', price=9000, mileage=80000, status='available',
        )
        db.session.add(vehicle)
        upsert_google_review(
            author_name='Sam R',
            rating=5,
            content='Smooth process and clear communication on title history.',
            featured=True,
        )
        db.session.commit()
        html = BeautifulSoup(self.client.get('/inventory/google-review-car').data, 'html.parser')
        trust = html.select_one('.vehicle-trust-reviews')
        self.assertIsNotNone(trust)
        self.assertIn('Sam R', trust.get_text())
        self.assertIsNotNone(trust.select_one(f'a[href="{DEFAULT_BUSINESS_URL}"]'))

    def test_footer_includes_google_profile_link(self):
        html = BeautifulSoup(self.client.get('/').data, 'html.parser')
        link = html.select_one(f'footer a[href="{DEFAULT_BUSINESS_URL}"]')
        self.assertIsNotNone(link)
        self.assertEqual(link.get('aria-label', '').lower(), 'google')

    def test_upsert_is_idempotent(self):
        first, created = upsert_google_review(
            author_name='Casey', rating=5, content='Would buy again from Marshall Auto.',
        )
        db.session.commit()
        self.assertTrue(created)
        second, changed = upsert_google_review(
            author_name='Casey', rating=5, content='Would buy again from Marshall Auto.',
        )
        db.session.commit()
        self.assertFalse(changed)
        self.assertEqual(first.id, second.id)
        self.assertEqual(Review.query.filter_by(source='Google').count(), 1)

    def test_sync_from_places_mocked(self):
        SiteSetting.set('google_place_id', 'ChIJ-test-place')
        db.session.commit()
        self.app.config['GOOGLE_PLACES_API_KEY'] = 'test-key'
        payload = {
            'status': 'OK',
            'result': {
                'name': 'Marshall Auto, LLC',
                'rating': 4.8,
                'user_ratings_total': 27,
                'url': 'https://maps.google.com/?cid=123',
                'reviews': [
                    {
                        'author_name': 'Taylor',
                        'rating': 5,
                        'text': 'Friendly staff and fair out-the-door pricing.',
                    }
                ],
            },
        }
        fake_body = json.dumps(payload).encode('utf-8')

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return fake_body

        with mock.patch('urllib.request.urlopen', return_value=FakeResponse()):
            result = sync_google_reviews_from_places()
        self.assertEqual(result['imported_or_updated'], 1)
        self.assertEqual(result['rating'], 4.8)
        self.assertEqual(result['count'], 27)
        review = Review.query.filter_by(source='Google').one()
        self.assertIn('out-the-door', review.content)
        summary = google_reviews_summary()
        self.assertEqual(summary['rating'], 4.8)
        self.assertEqual(summary['count'], 27)
        self.assertTrue(summary['has_google_reviews'])

    def enable_live_reviews(self):
        self.app.config['GOOGLE_PLACES_LIVE_API_KEY'] = 'live-test-key'
        self.app.config['GOOGLE_PLACE_ID'] = 'ChIJ-config-default'
        SiteSetting.set('google_place_id', 'ChIJ-configured-place')
        db.session.commit()

    def test_live_reviews_are_disabled_without_a_live_key(self):
        self.app.config['GOOGLE_PLACE_ID'] = 'ChIJ-configured-place'
        self.app.config['GOOGLE_PLACES_API_KEY'] = 'legacy-test-key'

        with mock.patch('urllib.request.urlopen') as fetch:
            response = self.client.get('/api/google-reviews')
            homepage = BeautifulSoup(self.client.get('/').data, 'html.parser')

        self.assertEqual(response.status_code, 503)
        self.assertTrue(response.cache_control.no_store)
        fetch.assert_not_called()
        section = homepage.select_one('#customer-reviews')
        self.assertIsNotNone(section.select_one(f'a[href="{DEFAULT_BUSINESS_URL}"]'))
        self.assertIsNone(homepage.select_one('[data-google-reviews-url]'))

    def test_live_reviews_use_only_the_configured_place_and_never_store_provider_data(self):
        self.enable_live_reviews()
        review_url = 'https://www.google.com/maps/reviews/example'
        author_url = 'https://www.google.com/maps/contrib/example'
        author_photo_url = 'https://lh3.googleusercontent.com/example'
        profile_url = 'https://maps.google.com/?cid=123'
        provider_url = 'https://www.google.com/maps'
        review_text = 'Friendly staff and a clear price.'
        payload = {
            'rating': 4.8,
            'userRatingCount': 27,
            'googleMapsUri': profile_url,
            'reviews': [
                {
                    'authorAttribution': {
                        'displayName': 'Taylor', 'uri': author_url, 'photoUri': author_photo_url,
                    },
                    'text': {'text': review_text},
                    'rating': 5,
                    'googleMapsUri': review_url,
                    'relativePublishTimeDescription': 'a week ago',
                },
                {
                    'authorAttribution': {'displayName': 'Invalid link'},
                    'text': {'text': 'Should have a valid Google Maps review link.'},
                    'rating': 4,
                    'googleMapsUri': 'javascript:alert(1)',
                },
            ],
            'attributions': [{'provider': 'Google Maps', 'providerUri': provider_url}],
        }
        initial_body = BytesIO(json.dumps(payload).encode())
        payload['userRatingCount'] = 28
        next_body = BytesIO(json.dumps(payload).encode())
        with mock.patch('urllib.request.urlopen', side_effect=[initial_body, next_body]) as fetch:
            response = self.client.get('/api/google-reviews?place_id=ChIJ-ignored')
            next_response = self.client.get('/api/google-reviews')

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.cache_control.no_store)
        self.assertEqual(fetch.call_count, 2)
        request = fetch.call_args_list[0].args[0]
        requested_url = urlsplit(request.full_url)
        self.assertEqual(requested_url.scheme, 'https')
        self.assertEqual(requested_url.netloc, 'places.googleapis.com')
        self.assertEqual(requested_url.path, '/v1/places/ChIJ-configured-place')
        self.assertNotIn('live-test-key', request.full_url)
        self.assertEqual(request.get_header('X-goog-api-key'), 'live-test-key')
        fields = set(request.get_header('X-goog-fieldmask').split(','))
        self.assertLessEqual({'rating', 'userRatingCount', 'reviews.googleMapsUri', 'attributions'}, fields)
        self.assertNotIn(b'live-test-key', response.data)

        data = response.get_json()
        self.assertEqual((data['rating'], data['count'], data['url']), (4.8, 27, profile_url))
        self.assertEqual(data['attributions'], [{'name': 'Google Maps', 'url': provider_url}])
        self.assertEqual(len(data['reviews']), 1)
        review = data['reviews'][0]
        self.assertEqual(review['author'], 'Taylor')
        self.assertEqual(review['author_url'], author_url)
        self.assertEqual(review['author_photo_url'], author_photo_url)
        self.assertEqual(review['text'], review_text)
        self.assertEqual(review['rating'], 5)
        self.assertEqual(review['url'], review_url)
        self.assertEqual(review['relative_time'], 'a week ago')
        self.assertEqual(next_response.get_json()['count'], 28)
        self.assertEqual(Review.query.count(), 0)
        self.assertEqual(SiteSetting.get('google_review_count'), '12')
        self.assertEqual(SiteSetting.get('google_rating'), '4.9')
        self.assertEqual(SiteSetting.get('google_business_url'), DEFAULT_BUSINESS_URL)

    def test_live_google_widget_leaves_existing_reviews_available_if_the_provider_fails(self):
        self.enable_live_reviews()
        upsert_google_review(author_name='Local reviewer', rating=5, content='A saved review.')
        vehicle = Vehicle(
            slug='google-review-car', year=2017, make='Honda', model='Civic',
            body_style='Sedan', price=9000, mileage=80000, status='available',
        )
        db.session.add(vehicle)
        db.session.commit()

        with mock.patch('urllib.request.urlopen', side_effect=URLError('provider unavailable')) as fetch:
            page = self.client.get('/')
            vehicle_page = self.client.get('/inventory/google-review-car')
            fetch.assert_not_called()
            response = self.client.get('/api/google-reviews')

        for page_response, selector in (
            (page, '#customer-reviews'),
            (vehicle_page, '.vehicle-trust-reviews'),
        ):
            with self.subTest(selector=selector):
                self.assertEqual(page_response.status_code, 200)
                html = BeautifulSoup(page_response.data, 'html.parser')
                section = html.select_one(selector)
                self.assertEqual(section['data-google-reviews-url'], '/api/google-reviews')
                self.assertIn('A saved review.', section.get_text(' ', strip=True))
                self.assertIsNotNone(section.select_one(f'a[href="{DEFAULT_BUSINESS_URL}"]'))
                self.assertIsNotNone(html.select_one('script[src*="js/google-reviews.js"]'))
                self.assertNotIn(b'live-test-key', page_response.data)

        self.assertEqual(response.status_code, 502)
        self.assertTrue(response.cache_control.no_store)
        self.assertNotIn(b'provider unavailable', response.data)
        self.assertEqual(Review.query.one().content, 'A saved review.')


if __name__ == '__main__':
    unittest.main()
