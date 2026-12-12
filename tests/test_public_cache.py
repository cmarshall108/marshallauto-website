"""The shared page cache must never hand one person's page to another."""
import unittest

from bs4 import BeautifulSoup
from flask import request
from flask_login import login_user

from app import create_app, db, platform
from app.models import User
from config import TestingConfig


class CachedConfig(TestingConfig):
    PUBLIC_CACHE_ENABLED = True
    WTF_CSRF_ENABLED = True


class PublicCacheTests(unittest.TestCase):
    def setUp(self):
        platform._memory_cache.clear()
        self.app = create_app(CachedConfig)
        # No app context stays open between requests: Flask would keep the signed-in
        # user and CSRF token on it, and separate visitors would look like one.
        with self.app.app_context():
            db.create_all()
            staff = User(username='staff', role=User.ROLE_ADMIN, profile_complete=True,
                         must_change_password=False)
            staff.set_password('a-long-test-password')
            db.session.add(staff)
            db.session.commit()
            staff_id = staff.id

        @self.app.before_request
        def sign_in_staff():
            if request.headers.get('X-Test-Staff'):
                login_user(db.session.get(User, staff_id))

    def tearDown(self):
        platform._memory_cache.clear()
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def token(self, client, path):
        page = BeautifulSoup(client.get(path).data, 'html.parser')
        return page.select_one('#chat-widget-form [name="csrf_token"]')['value']

    def test_visitors_never_receive_a_page_rendered_for_staff(self):
        for path in ('/', '/inventory'):
            with self.subTest(path=path):
                staff_page = self.app.test_client().get(path, headers={'X-Test-Staff': '1'})
                self.assertIn(b'admin-chat-monitor', staff_page.data)
                self.assertNotIn(b'admin-chat-monitor', self.app.test_client().get(path).data)

    def test_each_visitor_can_send_a_message_from_home_and_inventory(self):
        message = {'name': 'Pat Doe', 'email': 'pat@example.com', 'message': 'Is the Camry still here?'}
        for path in ('/', '/inventory'):
            with self.subTest(path=path):
                self.app.test_client().get(path)  # an earlier visitor
                visitor = self.app.test_client()
                token = self.token(visitor, path)
                sent = visitor.post('/contact-submit', data={**message, 'csrf_token': token})
                self.assertEqual(sent.status_code, 200)
                self.assertTrue(sent.get_json()['success'])


if __name__ == '__main__':
    unittest.main()
