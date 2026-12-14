import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from bs4 import BeautifulSoup

from app import create_app, db
from app.models import Lead, User, Vehicle, utcnow
from config import TestingConfig


class AdminThemeTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestingConfig)
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        user = User(username='theme-agent')
        user.set_password('theme-test-password')
        db.session.add(user)
        db.session.commit()
        self.client = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def page(self, path):
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        return BeautifulSoup(response.data, 'html.parser')

    def assert_theme(self, html):
        self.assertIn('admin-theme', html.body['class'])
        self.assertNotIn('public-site', html.body['class'])
        styles = [link['href'].split('?')[0] for link in html.select('link[rel="stylesheet"]')]
        self.assertLess(styles.index('/static/css/main.css'), styles.index('/static/css/admin.css'))
        self.assertNotIn('/static/css/public.css', styles)
        self.assertEqual(html.select_one('meta[name="theme-color"]')['content'], '#142238')

    def test_login_uses_theme_and_preserves_authentication_fields(self):
        self.app.config['WTF_CSRF_ENABLED'] = True
        html = self.page('/admin/login')
        self.assert_theme(html)
        for name in ('username', 'password', 'csrf_token'):
            self.assertIsNotNone(html.select_one(f'[name="{name}"]'))
        self.assertIn('login-page', html.body['class'])

    def test_dashboard_data_requires_staff_and_matches_dashboard(self):
        response = self.client.get('/admin/dashboard/data')
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json, {'error': 'Authentication required.'})

        with patch('app.admin.rate_limit_exceeded', return_value=False):
            self.client.post('/admin/login', data={
                'username': 'theme-agent', 'password': 'theme-test-password',
            })
        db.session.add(Lead(name='Test Lead', email='lead@example.com'))
        db.session.commit()
        response = self.client.get('/admin/dashboard/data')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['Cache-Control'], 'private, no-store')
        self.assertEqual(response.json['stats']['pending_leads'], 1)
        self.assertEqual(response.json['recent_leads'][0]['name'], 'Test Lead')
        self.assertIn('financials', response.json)
        self.assertIn('Test Lead', self.client.get('/admin/dashboard').text)

        user = User.query.filter_by(username='theme-agent').one()
        user.profile_complete = False
        db.session.commit()
        self.assertEqual(self.client.get('/admin/dashboard/data').status_code, 403)

    def test_staff_pages_share_theme_and_keep_chat_and_navigation_controls(self):
        with patch('app.admin.rate_limit_exceeded', return_value=False):
            response = self.client.post('/admin/login', data={
                'username': 'theme-agent', 'password': 'theme-test-password',
            })
        self.assertEqual(response.status_code, 302)
        for path in (
            '/admin/dashboard', '/admin/vehicles', '/admin/vehicles/new',
            '/admin/leads', '/admin/settings', '/admin/analytics', '/admin/live-chat',
            '/admin/service-records', '/admin/carfax-reports', '/admin/test-drives',
            '/admin/reviews', '/admin/blog',
        ):
            with self.subTest(path=path):
                html = self.page(path)
                self.assert_theme(html)
                self.assertIn('admin-wrapper', html.body['class'])
                self.assertIsNotNone(html.select_one('.admin-mobile-nav #adminMobileNav'))
                self.assertIsNotNone(html.select_one('#admin-chat-sounds'))
                self.assertIsNotNone(html.select_one('a[href="/admin/live-chat"]'))

        vehicle = Vehicle(
            year=2022, make='Honda', model='Civic', price=18000,
            mileage=32000, status='available', slug='mobile-admin-civic',
        )
        db.session.add(vehicle)
        db.session.commit()
        inventory = self.page('/admin/vehicles')
        self.assertIsNotNone(inventory.select_one('.admin-vehicles-table'))
        self.assertEqual(
            {cell.get('data-label') for cell in inventory.select('.admin-vehicles-table tbody tr td')},
            {'Photo', 'Vehicle', 'Price', 'Mileage', 'Status', 'Stock #', 'Added', 'Actions'},
        )
        row = inventory.select_one('.admin-vehicles-table tbody tr')
        actions = row.select_one('.vehicle-actions-primary')
        documents = row.select_one('details.vehicle-documents')
        self.assertIsNotNone(documents)
        self.assertFalse(documents.has_attr('open'))
        self.assertEqual(documents.summary.get('aria-label'), 'Documents for 2022 Honda Civic')
        self.assertEqual(
            {link.get_text(strip=True) for link in documents.select('a')},
            {'Details Sheet', 'Hold Deposit', 'Bill of Sale', 'MVR-180', 'MVR-181', 'Buyers Guide', 'Window QR'},
        )
        for label in ('View 2022 Honda Civic', 'Edit 2022 Honda Civic', 'Delete 2022 Honda Civic'):
            self.assertIsNotNone(actions.select_one(f'[aria-label="{label}"]'))
        self.assertIsNotNone(actions.select_one('form[method="POST"] input[name="csrf_token"]'))

        vehicle.status = 'sold'
        db.session.commit()
        sold = self.page('/admin/vehicles')
        self.assertIn('Sale Details', sold.select_one('.vehicle-actions-primary').get_text())

    def test_both_menus_list_every_section_and_respect_roles(self):
        with patch('app.admin.rate_limit_exceeded', return_value=False):
            self.client.post('/admin/login', data={
                'username': 'theme-agent', 'password': 'theme-test-password',
            })
        html = self.page('/admin/leads')
        menus = [html.select(f'{menu} a.nav-link') for menu in ('.admin-sidebar', '.admin-mobile-nav')]
        hrefs = [[link['href'] for link in menu] for menu in menus]
        self.assertEqual(hrefs[0], hrefs[1])
        admin_only = {'/admin/hours', '/admin/blog', '/admin/dealercenter', '/admin/settings', '/admin/salesmen',
                      '/admin/software'}
        self.assertEqual(set(hrefs[0]), admin_only | {
            '/admin/dashboard', '/admin/sales-priorities', '/admin/leads', '/admin/live-chat',
            '/admin/test-drives', '/admin/holds', '/admin/financing-applications', '/admin/alerts',
            '/admin/outreach-contacts', '/admin/reviews', '/admin/vehicles', '/admin/service-records',
            '/admin/carfax-reports', '/admin/shopper-demand', '/admin/search-health',
            '/admin/analytics', '/admin/financials', '/', '/admin/logout',
        })
        for menu in menus:
            self.assertEqual([link['href'] for link in menu if link.get('aria-current')], ['/admin/leads'])

        with patch.object(User, 'is_admin', False):
            links = {link['href'] for link in self.page('/admin/dashboard').select('a.nav-link')}
        self.assertFalse(links & admin_only)
        self.assertIn('/admin/financials', links)

    def test_dashboard_leads_with_work_waiting(self):
        with patch('app.admin.rate_limit_exceeded', return_value=False):
            self.client.post('/admin/login', data={
                'username': 'theme-agent', 'password': 'theme-test-password',
            })
        empty = self.page('/admin/dashboard')
        self.assertIn('unread leads', empty.select_one('.dash-clear').get_text())
        self.assertIsNone(empty.select_one('[aria-label="Unread leads"]'))
        for name, days, phone in (('Newer', 1, None), ('Older', 3, '(919) 555-0142')):
            db.session.add(Lead(name=name, email=f'{name}@example.com', phone=phone,
                                created_at=utcnow() - timedelta(days=days)))
        db.session.add(Lead(name='Junk', email='junk@example.com', is_spam=True))
        db.session.add(Lead(name='Due Person', email='due@example.com', is_read=True, stage='contacted',
                            next_follow_up_at=utcnow() - timedelta(hours=1)))
        db.session.commit()
        html = self.page('/admin/dashboard')
        unread = html.select_one('[aria-label="Unread leads"]')
        self.assertEqual([a.get_text() for a in unread.select('li div a')], ['Older', 'Newer'])
        self.assertIsNotNone(unread.select_one('a[href="tel:9195550142"]'))
        self.assertIn('waiting 3 days', unread.get_text())
        self.assertIn('Due Person', html.select_one('[aria-label="Follow-ups due"]').get_text())
        stats = self.client.get('/admin/dashboard/data').json['stats']
        for key in ('total_vehicles', 'available_vehicles', 'sold_vehicles', 'pending_leads', 'total_leads',
                    'service_records', 'carfax_reports', 'active_test_drives', 'avg_rating', 'review_count',
                    'sold_this_month', 'oldest_days_on_lot'):
            self.assertIn(key, stats)

    def test_theme_is_scoped_and_matches_public_palette_and_accessibility(self):
        folder = Path(self.app.static_folder) / 'css'
        admin = (folder / 'admin.css').read_text()
        public = (folder / 'public.css').read_text()
        for token in ('--ink: #142238', '--orange: #ff6b00', '--orange-text: #b14700', '--mist: #eef2f6',
                      '--line: #d5dde6', '--surface: #fff', '--radius: 6px'):
            self.assertIn(token, admin)
            self.assertIn(token, public)
        for rule in (':focus-visible', 'prefers-reduced-motion: reduce', 'min-height: 44px',
                     '.admin-theme .btn-secondary:hover', '.admin-theme .table-primary'):
            self.assertIn(rule, admin)
        self.assertIn('max-height: calc(100dvh - 4.5rem - env(safe-area-inset-bottom))', admin)
        self.assertIn('@media (min-width: 768px) and (max-width: 991.98px)', (folder / 'main.css').read_text())
        html = self.page('/')
        self.assertNotIn('admin-theme', html.body['class'])
        self.assertIsNone(html.select_one('link[href*="/admin.css"]'))
        with self.client.get('/static/css/admin.css') as response:
            self.assertEqual(response.status_code, 200)


if __name__ == '__main__':
    unittest.main()
