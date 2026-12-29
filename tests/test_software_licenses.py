"""Diagnostic software: accounts, checkout, refunds, leases, releases and the app's API."""
import base64
import hashlib
import hmac
import importlib
import io
import json
import os
import re
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import requests
import sqlalchemy as sa
from bs4 import BeautifulSoup
from alembic.migration import MigrationContext
from alembic.operations import Operations
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from PIL import Image

from flask import g

from app import create_app, db
from app import software, software_billing
from app.models import BlogPost, SiteSetting, User, utcnow
from app.software_models import (
    FOREVER, SoftwareCustomer, SoftwareDiscountCode, SoftwareLicense, SoftwareOrder, SoftwareRelease,
)
from config import TestingConfig

LEASE_SEED, RELEASE_SEED = bytes(range(32)), bytes(range(32, 64))
TOKEN = 'release-token-' + 'x' * 32
DEVICE = 'a' * 64
VIN, VIN2 = 'ZHWGU22T07LA00001', 'ZHWGE11S14LA00002'


def public(seed):
    return software.b64u(Ed25519PrivateKey.from_private_bytes(seed).public_key().public_bytes_raw())


class FakeStripe:
    """Keeps sessions, subscriptions and invoices the way Stripe does, as far as they matter here."""

    def __init__(self):
        self.sessions, self.subscriptions, self.invoices = {}, {}, {}
        self.cancelled, self.count = [], 0
        self.cancel_fails = False
        self.intents = {}  # those that are not settled yet

    def _new(self, prefix):
        self.count += 1
        return f'{prefix}_{self.count}'

    def create_customer(self, customer):
        return {'id': self._new('cus')}

    def ensure_product(self, product_id, name):
        pass

    def create_session(self, params):
        session = {'id': self._new('cs'), 'url': 'https://checkout.stripe.com/pay', 'status': 'open',
                   'payment_status': 'unpaid', 'params': params}
        self.sessions[session['id']] = session
        return session

    def session(self, session_id):
        return self.sessions[session_id]

    def expire_session(self, session_id):
        if self.sessions[session_id]['status'] != 'open':
            raise RuntimeError('not open')
        self.sessions[session_id]['status'] = 'expired'

    def subscription(self, subscription_id):
        found = self.subscriptions[subscription_id]
        return {**found, 'latest_invoice': self.invoices[found['latest_invoice']]}

    def cancel_subscription(self, subscription_id):
        if self.cancel_fails:
            raise RuntimeError('Stripe is down')
        if self.subscriptions[subscription_id]['status'] == 'canceled':
            raise RuntimeError('No such subscription')  # as Stripe answers the second time
        self.cancelled.append(subscription_id)
        self.subscriptions[subscription_id]['status'] = 'canceled'

    def invoice(self, invoice_id):
        return self.invoices[invoice_id]

    def void_invoice(self, invoice_id):
        self.invoices[invoice_id]['status'] = 'void'

    def recent_sessions(self, since):
        return [session | {'metadata': session['params'].get('metadata'), 'customer': session['params']['customer']}
                for session in self.sessions.values() if session['status'] == 'complete']

    def payment_intent(self, intent_id):
        return {'id': intent_id, 'status': self.intents.get(intent_id, 'succeeded'), 'latest_charge': {'receipt_url': 'https://pay.stripe.com/receipt'}}

    # What a customer does
    def _invoice(self, status, amount=29900):
        invoice = {'id': self._new('in'), 'status': status, 'amount_due': amount,
                   'amount_paid': amount if status == 'paid' else 0, 'hosted_invoice_url': 'https://invoice.stripe.com/i'}
        invoice['payments'] = {'data': [{'payment': {'payment_intent': 'pi_' + invoice['id']}}]}
        self.invoices[invoice['id']] = invoice
        return invoice

    def pay(self, session_id, *, money_arrives=True):
        session = self.sessions[session_id]
        params = session['params']
        session |= {'status': 'complete', 'payment_status': 'paid' if money_arrives else 'unpaid'}
        if params['mode'] == 'subscription':  # opened while the license was sold by the year
            invoice = self._invoice('paid' if money_arrives else 'open')
            subscription = {
                'id': self._new('sub'), 'status': 'active', 'customer': params['customer'],
                'latest_invoice': invoice['id']}
            self.subscriptions[subscription['id']] = subscription
            session |= {'invoice': invoice['id'], 'subscription': subscription['id'], 'amount_total': 29900}
        else:
            item = params['line_items'][0]
            session |= {'payment_intent': self._new('pi'),
                        'amount_total': item['price_data']['unit_amount'] * item['quantity']}
        return session


class SoftwareTestCase(unittest.TestCase):
    deal = False  # the usual price, also if the tests run on one of the two days it was lower

    def setUp(self):
        self.tmp = TemporaryDirectory()
        config = type('SoftwareConfig', (TestingConfig,), {
            'UPLOAD_FOLDER': os.path.join(self.tmp.name, 'public'),
            'PRIVATE_UPLOAD_FOLDER': os.path.join(self.tmp.name, 'private'),
            'SOFTWARE_RELEASES_DIR': os.path.join(self.tmp.name, 'releases'),
            'SOFTWARE_LEASE_PRIVATE_KEY': software.b64u(LEASE_SEED),
            'SOFTWARE_RELEASE_PUBLIC_KEY': public(RELEASE_SEED),
            'SOFTWARE_RELEASE_TOKEN': TOKEN,
            'STRIPE_WEBHOOK_SECRET': 'whsec_test',
            'SITE_URL': 'https://cars.example',
        })
        self.app = create_app(config)
        # These tests keep one app context open, so what a request remembers in g must go by hand.
        self.app.before_request_funcs.setdefault(None, []).insert(
            0, lambda: (g.pop('software_customer', None), g.pop('_login_user', None)) and None)
        self.stripe = self.app.extensions['software_stripe'] = FakeStripe()
        self.mails = []
        patches = [
            patch('app.software_routes.rate_limit_exceeded', return_value=False),
            patch('app.admin.rate_limit_exceeded', return_value=False),
            patch('app.software_billing.send_mail', side_effect=self._mail),
            patch('app.software.send_mail', side_effect=self._mail),
        ]
        if not self.deal:
            patches.append(patch('app.software_billing.DEAL_STARTS', software_billing.DEAL_ENDS))
        for each in patches:
            each.start()
            self.addCleanup(each.stop)
        self.context = self.app.app_context()
        self.context.push()
        db.create_all()
        self.client = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        db.engine.dispose()
        self.context.pop()
        self.tmp.cleanup()

    def _mail(self, to, subject, body):
        self.mails.append((to, subject, body))
        return True

    # -- shortcuts
    def sign_up(self, email='owner@example.com', client=None):
        answer = (client or self.client).post('/software/signup', data={
            'name': 'Owner', 'email': email, 'password': 'long password 1', 'password_again': 'long password 1'})
        self.assertEqual(answer.status_code, 302, answer.get_data(as_text=True)[:500])
        return SoftwareCustomer.query.filter_by(email=email).one()

    def checkout(self, kind='license', client=None, **data):
        answer = (client or self.client).post('/software/checkout', data={'kind': kind, 'agree': '1', **data})
        return answer, SoftwareOrder.query.order_by(SoftwareOrder.id.desc()).first()

    def buy(self, email='owner@example.com'):
        customer = self.sign_up(email)
        _, order = self.checkout()
        self.stripe.pay(order.stripe_session_id)
        self.client.get(f'/software/checkout/done?session_id={order.stripe_session_id}')
        db.session.refresh(customer)
        return customer.license

    def yearly_order(self, email='owner@example.com'):
        """A checkout opened before the license was paid for once."""
        customer = self.sign_up(email)
        customer.stripe_customer_id = 'cus_old'
        session = self.stripe.create_session({'mode': 'subscription', 'customer': 'cus_old'})
        order = SoftwareOrder(customer=customer, kind='license', amount_cents=29900, stripe_session_id=session['id'])
        db.session.add(order)
        db.session.commit()
        return order

    def yearly_license(self):
        """A license as the earlier version left it: paid for one year, with a subscription."""
        order = self.yearly_order()
        session = self.stripe.pay(order.stripe_session_id)
        license_ = software.create_license(
            order.customer, paid_until=utcnow() + timedelta(days=364), stripe_subscription_id=session['subscription'])
        order.status, order.paid_at, order.stripe_invoice_id = 'paid', utcnow(), session['invoice']
        order.stripe_payment_intent = 'pi_' + session['invoice']
        db.session.commit()
        return license_

    def webhook(self, kind, subject, secret='whsec_test'):
        payload = json.dumps({'id': 'evt_1', 'object': 'event', 'type': kind, 'data': {'object': subject}})
        stamp = int(time.time())
        mac = hmac.new(secret.encode(), f'{stamp}.{payload}'.encode(), hashlib.sha256).hexdigest()
        return self.client.post('/software/stripe/webhook', data=payload, headers={
            'Stripe-Signature': f't={stamp},v1={mac}', 'Content-Type': 'application/json'})

    def api(self, path, license_=None, device=DEVICE, **more):
        body = {'key': license_.key if license_ else 'LAMBO-22222-22222-22222-22222', 'device_id': device,
                'device_name': 'Workshop', 'platform': 'macos-arm64', 'app_version': '0.1.0', **more}
        return self.app.test_client().post(f'/api/software/v1{path}', json=body)

    def lease(self, answer):
        """The lease of an answer, checked the way the app checks it."""
        self.assertEqual(answer.status_code, 200, answer.get_json())
        payload, signature = answer.get_json()['lease'].split('.')
        Ed25519PublicKey.from_public_bytes(software.b64u_decode(public(LEASE_SEED))).verify(
            base64.urlsafe_b64decode(signature + '=='), b'lambodiag-lease-v1.' + payload.encode())
        return json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))

    def refused(self, answer, status, code):
        self.assertEqual((answer.status_code, answer.get_json()['error']['code']), (status, code))


class AccountTests(SoftwareTestCase):
    def test_public_pages(self):
        page = self.client.get('/software').get_data(as_text=True)
        self.assertIn('$299 <small>once', page)
        self.assertNotIn('a year', page)
        self.assertIn('$99', page)
        self.assertIn('paid once', self.client.get('/software/terms').get_data(as_text=True))
        self.assertIn('href="/software"', self.client.get('/').get_data(as_text=True))
        self.assertIn('/software<', self.client.get('/sitemap.xml').get_data(as_text=True))

    def test_the_page_lists_everything_the_app_does(self):
        from app.software_routes import FEATURES
        page = BeautifulSoup(self.client.get('/software').get_data(as_text=True), 'html.parser')
        lists = page.find(id='features').select('.sw-features > details')
        self.assertEqual([(each.summary.get_text(strip=True), [item.get_text() for item in each.select('li')])
                          for each in lists], [(heading, list(items)) for heading, items in FEATURES])

    def test_the_page_can_be_found_by_the_names_of_other_testers(self):
        page = BeautifulSoup(self.client.get('/software').get_data(as_text=True), 'html.parser')
        description = page.find('meta', attrs={'name': 'description'})['content']
        visible = page.find('main').get_text(' ', strip=True)
        for name in ('Leonardo', 'LaRA', 'TEXA'):
            for text in (page.title.string, description, visible):
                self.assertIn(name, text)
        self.assertLessEqual(len(page.title.string), 66)
        self.assertLessEqual(len(description), 160)
        self.assertIn('not made, endorsed or supported by any of them', visible)
        data = {item['@type']: item for item in (
            json.loads(tag.string) for tag in page.find_all('script', type='application/ld+json'))}
        self.assertEqual(data['SoftwareApplication']['offers']['price'], '299.00')
        self.assertEqual(data['SoftwareApplication']['url'], 'https://cars.example/software')
        for question in data['FAQPage']['mainEntity']:  # the same words as on the page
            self.assertIn(question['name'], visible)
            self.assertIn(question['acceptedAnswer']['text'], visible)

    def test_the_page_says_what_it_does_on_each_model(self):
        from app.software_routes import MODELS
        page = BeautifulSoup(self.client.get('/software').get_data(as_text=True), 'html.parser')
        section = page.find(id='models')
        rows = [[cell.get_text(' ', strip=True) for cell in row.find_all(['th', 'td'])] for row in section.select('tbody tr')]
        self.assertEqual(rows, [[f'{name} {years}', what, adapter] for name, years, what, adapter in MODELS])
        self.assertEqual([name for name, *_ in MODELS],
                         ['Gallardo', 'Gallardo LP', 'Murciélago', 'Aventador', 'Huracán', 'Diablo'])
        self.assertIn('Only the 2003–2008 Gallardo has been tested on a car', section.get_text(' ', strip=True))
        main = page.find('main').get_text(' ', strip=True)
        for name, *_ in MODELS:  # each can also be registered: see test_every_model_can_be_registered
            self.assertIn(name, main)
        self.assertNotIn('from 2009 on are not supported', main)

    def test_every_screenshot_exists(self):
        from app.software_routes import MAIN_MENU, SCREENSHOTS
        names = [MAIN_MENU, *(name for *_, shots in SCREENSHOTS for name, _, _ in shots)]
        self.assertEqual(len(names), len(set(names)))
        # The page gives the browser these sizes before a picture is there, so that nothing jumps.
        for name, sizes in [(name, ((800, 431), (1600, 861))) for name in names] + [
                (name, ((800, 600), (1600, 1200))) for name in ('hardware-plugs', 'hardware-jumper')]:
            for size in sizes:
                path = os.path.join(self.app.static_folder, 'images', 'software', f'{name}-{size[0]}.webp')
                with self.subTest(f'{name}-{size[0]}'):
                    self.assertTrue(os.path.isfile(path), path)
                    with Image.open(path) as picture:
                        self.assertEqual(picture.size, size)

    def test_the_pictures_come_by_group_with_live_tuning_first(self):
        from app.software_routes import MAIN_MENU, SCREENSHOTS
        page = BeautifulSoup(self.client.get('/software').get_data(as_text=True), 'html.parser')
        tour = page.find(id='pictures')
        groups = tour.select('.sw-group')
        self.assertEqual([group['id'] for group in groups[:2]], ['pictures-live-tuning', 'pictures-engine-units'])
        self.assertEqual([link['href'] for link in tour.select('.sw-jump a')], [f"#{group['id']}" for group in groups])
        for group, (key, name, about, large, shots) in zip(groups, SCREENSHOTS, strict=True):
            with self.subTest(key):
                self.assertEqual((group['id'], group.h3.get_text()), (f'pictures-{key}', name))
                self.assertTrue(0 < large < len(shots))  # none of the two rows stays empty
                self.assertEqual(len(group.select('.sw-shots .sw-shot')), large)
                shown = [(each.a['href'].split('/')[-1].split('-1600.webp?v=')[0], each.h4.get_text(), each.p.get_text())
                         for each in group.select('.sw-shot')]
                self.assertEqual(shown, list(shots))
        # Only what is on the first screen is loaded at once.
        eager = [image['src'] for image in page.main.find_all('img') if image.get('loading') != 'lazy']
        self.assertEqual([MAIN_MENU in src for src in eager], [True, False])
        self.assertEqual(eager[1], 'data:,')  # the frame for the full-size pictures, empty until one is opened

    def test_links_within_the_page_lead_somewhere(self):
        page = BeautifulSoup(self.client.get('/software').get_data(as_text=True), 'html.parser')
        targets = {link['href'][1:] for link in page.main.select('a[href^="#"]')}
        self.assertLessEqual({'models', 'hardware', 'engine-lead'}, targets)
        for target in targets | {'sw-fits'}:  # the account page points to the last one
            self.assertIsNotNone(page.main.find(id=target), target)

    def test_the_page_says_where_our_e_gear_programs_have_run(self):
        from app.software_routes import PROGRAMS
        page = BeautifulSoup(self.client.get('/software').get_data(as_text=True), 'html.parser')
        rows = [[cell.get_text(' ', strip=True) for cell in row.find_all(['th', 'td'])]
                for row in page.find(id='e-gear-programs').select('tbody tr')]
        self.assertEqual(rows, [[name, f'{years} {units}', drives, ran] for name, years, units, drives, ran in PROGRAMS])
        self.assertEqual({ran for *_, ran in PROGRAMS}, {'Driven in our 2007 Spyder', 'Not in a car yet'})

    def test_the_page_says_where_our_engine_programs_have_run(self):
        from app.software_routes import ENGINE_PROGRAMS
        page = BeautifulSoup(self.client.get('/software').get_data(as_text=True), 'html.parser')
        rows = [[cell.get_text(' ', strip=True) for cell in row.find_all(['th', 'td'])]
                for row in page.find(id='engine-programs').select('tbody tr')]
        self.assertEqual(rows, [[name, f'{years} {units}', does, ran] for name, years, units, does, ran in ENGINE_PROGRAMS])
        self.assertIn('Not in a car yet', {ran for *_, ran in ENGINE_PROGRAMS})

    def test_the_page_says_what_live_tuning_can_do_to_an_engine(self):
        main = BeautifulSoup(self.client.get('/software').get_data(as_text=True), 'html.parser').main
        self.assertIn('can destroy an engine', main.find(id='pictures-live-tuning').get_text(' ', strip=True))
        text = main.get_text(' ', strip=True)
        for words in ('Live Tuning can destroy an engine', 'our program in both units', '(CVN)', 'the car does not start until'):
            self.assertIn(words, text)
        for gone in ('comes with the next version', 'comes with a later version', 'three pages for the engine units'):
            self.assertNotIn(gone, text)

    def test_the_page_says_what_the_app_does_not_do(self):
        text = BeautifulSoup(self.client.get('/software').get_data(as_text=True), 'html.parser').main.get_text(' ')
        self.assertIn('It does not program keys or the immobilizer.', text)
        self.assertEqual(text.lower().count('immobilizer'), 1)
        self.assertNotIn('mileage', text.lower())

    def test_windows_users_are_told_to_run_it_as_administrator(self):
        self.assertIn('run LamboDiag as administrator', self.client.get('/software').get_data(as_text=True))
        self.buy()
        page = self.client.get('/software/account').get_data(as_text=True)
        self.assertNotIn('as-administrator', page)  # nothing to download yet
        release = SoftwareRelease(
            version='0.7.0', platform='windows-x64', filename='x.zip', size=1, sha256='0' * 64, manifest='{}',
            signature='', notes='')
        db.session.add(release)
        db.session.commit()
        software.release_path(release).write_bytes(b'x')
        page = BeautifulSoup(self.client.get('/software/account').get_data(as_text=True), 'html.parser')
        note = page.find(id='as-administrator').find_parent(class_='sw-warning')
        self.assertEqual((note['role'], note['aria-labelledby']), ('note', 'as-administrator'))
        for words in ('Important on Windows', 'cannot install itself', 'choose Run as administrator'):
            self.assertIn(words, note.get_text(' ', strip=True))
        self.assertEqual(note.svg['aria-hidden'], 'true')  # the words say it all
        self.assertIsNotNone(note.find_next('a', href=f'/software/download/{release.id}'))

    def test_account_pages_need_a_customer(self):
        for path in ('/software/account', '/software/download/1', '/software/checkout/done'):
            self.assertIn('/software/login', self.client.get(path).location, path)
        for path in ('/software/checkout', '/software/vins', '/software/computers/1/release', '/software/verify'):
            self.assertIn('/software/login', self.client.post(path).location, path)

    def test_customers_are_not_staff_and_staff_are_not_customers(self):
        self.sign_up()
        self.assertIn('/admin/login', self.client.get('/admin/dashboard').location)
        self.assertIn('/admin/login', self.client.get('/admin/software').location)
        admin = User(username='boss', role=User.ROLE_ADMIN, profile_complete=True)
        admin.set_password('admin-password-long')
        db.session.add(admin)
        db.session.commit()
        staff = self.app.test_client()
        staff.post('/admin/login', data={'username': 'boss', 'password': 'admin-password-long'})
        self.assertEqual(staff.get('/admin/software').status_code, 200)
        self.assertIn('/software/login', staff.get('/software/account').location)

    def test_sign_up_checks_its_input(self):
        good = {'name': 'A', 'email': 'a@example.com', 'password': 'long password 1', 'password_again': 'long password 1'}
        for change in ({'email': 'nonsense'}, {'name': ' '}, {'password': 'short', 'password_again': 'short'},
                       {'password_again': 'another one 12'}):
            self.assertEqual(self.client.post('/software/signup', data=good | change).status_code, 422, change)
        self.sign_up('Same@Example.com'.lower())
        again = self.app.test_client().post('/software/signup', data=good | {'email': 'SAME@example.com'})
        self.assertEqual(again.status_code, 422)

    def test_sign_in_locks_after_wrong_passwords(self):
        self.sign_up()
        other = self.app.test_client()
        right = {'email': 'owner@example.com', 'password': 'long password 1'}
        for _ in range(8):
            self.assertEqual(other.post('/software/login', data=right | {'password': 'wrong'}).status_code, 401)
        self.assertEqual(other.post('/software/login', data=right).status_code, 429)
        SoftwareCustomer.query.one().locked_until = None
        db.session.commit()
        self.assertEqual(other.post('/software/login', data=right).status_code, 302)
        self.assertEqual(other.post('/software/login', data={'email': 'x@example.com', 'password': 'y'}).status_code, 302)

    def test_redirects_stay_on_the_software_pages(self):
        self.sign_up()
        for target in ('https://evil.example', '//evil.example', '/admin/dashboard', '/software/../admin\\x'):
            client = self.app.test_client()
            answer = client.post('/software/login', data={
                'email': 'owner@example.com', 'password': 'long password 1', 'next': target})
            self.assertNotIn('evil', answer.location)
            self.assertFalse(answer.location.startswith('/admin'), answer.location)

    def test_password_reset_works_once_and_ends_other_sessions(self):
        self.sign_up()
        other = self.app.test_client()
        other.post('/software/forgot', data={'email': 'owner@example.com'})
        link = next(word for word in self.mails[-1][2].split() if '/reset/' in word)
        self.assertTrue(link.startswith('https://cars.example/software/reset/'), link)
        path = urlsplit(link).path
        new = {'password': 'another password', 'password_again': 'another password'}
        self.assertEqual(other.post(path, data=new).location, '/software/account')
        self.assertIn('/software/forgot', self.app.test_client().post(path, data=new).location)
        self.assertIn('/software/login', self.client.get('/software/account').location)
        sent = len(self.mails)
        unknown = other.post('/software/forgot', data={'email': 'nobody@example.com'})
        self.assertEqual((unknown.status_code, len(self.mails)), (302, sent))

    def test_a_verify_link_is_no_reset_link(self):
        customer = self.sign_up()
        token = software.customer_token('verify', customer)
        self.assertIn('/software/forgot', self.client.get(f'/software/reset/{token}').location)
        self.client.get(f'/software/verify/{token}')
        db.session.refresh(customer)
        self.assertIsNotNone(customer.email_verified_at)

    def test_forms_carry_a_csrf_token(self):
        self.buy()
        page = self.client.get('/software/account').get_data(as_text=True)
        self.assertEqual(page.count('<form method="POST"'), page.count('name="csrf_token"'))

    def test_reset_links_and_keys_reach_no_tag_or_beacon(self):
        customer = self.sign_up()
        link = f"/software/reset/{software.customer_token('reset', customer)}"
        for path in (link, '/software/account', '/software/forgot'):
            page = self.client.get(path).get_data(as_text=True)
            for word in ('googletagmanager', 'fbevents', 'site-analytics', 'js/main.js', 'chat-widget'):
                self.assertNotIn(word, page, path)
            self.assertIn('bootstrap.bundle', page)
        self.assertIn('googletagmanager', self.client.get('/software').get_data(as_text=True))
        from app.analytics import _normalize_path
        self.assertIsNone(_normalize_path(link))

    def test_stripe_is_allowed_as_the_target_of_the_buy_form(self):
        self.sign_up()
        policy = self.client.get('/software/account').headers['Content-Security-Policy']
        self.assertIn("form-action 'self' https://checkout.stripe.com", policy)
        self.assertNotIn('stripe', self.client.get('/').headers['Content-Security-Policy'])


class BillingTests(SoftwareTestCase):
    def test_buying_gives_one_license_with_one_vin(self):
        license_ = self.buy()
        self.assertRegex(license_.key, r'^LAMBO(-[2-9A-HJ-NP-Z]{5}){4}$')
        self.assertTrue(license_.is_valid and license_.is_permanent)
        self.assertEqual(license_.vin_slots, 1)
        params = next(iter(self.stripe.sessions.values()))['params']
        self.assertEqual(params['line_items'][0]['price_data']['unit_amount'], 29900)
        self.assertEqual(params['mode'], 'payment')
        self.assertNotIn('recurring', params['line_items'][0]['price_data'])
        self.assertIn(license_.key, self.mails[-1][2])
        page = self.client.get('/software/account').get_data(as_text=True)
        self.assertIn(license_.key, page)
        self.assertIn('</span>, with no end date.', page)
        self.assertNotIn('Continue to payment', page)

    def test_a_license_does_not_run_out(self):
        license_ = self.buy()
        mails = len(self.mails)
        with self.at(utcnow() + timedelta(days=20 * 365)):
            software_billing.process_licenses()
            self.assertTrue(license_.is_valid)
            self.checkout()
        self.assertEqual((len(self.stripe.sessions), len(self.mails)), (1, mails))

    def test_the_terms_must_be_accepted(self):
        self.sign_up()
        self.client.post('/software/checkout', data={'kind': 'license'})
        self.assertEqual(self.stripe.sessions, {})

    def test_messages_that_come_twice_change_nothing(self):
        license_ = self.buy()
        order, mails = SoftwareOrder.query.one(), len(self.mails)
        for _ in range(2):
            self.assertEqual(
                self.webhook('checkout.session.completed', {'id': order.stripe_session_id}).status_code, 200)
        db.session.refresh(license_)
        self.assertEqual((license_.vin_slots, SoftwareOrder.query.count(), len(self.mails)), (1, 1, mails))

    def test_stripes_message_is_enough_without_the_customer_coming_back(self):
        customer = self.sign_up()
        _, order = self.checkout()
        session = self.stripe.pay(order.stripe_session_id)
        self.webhook('checkout.session.completed', {'id': session['id']})
        db.session.refresh(customer)
        self.assertTrue(customer.license.is_valid)
        self.client.get(f'/software/checkout/done?session_id={session["id"]}')
        self.assertEqual([order.status for order in SoftwareOrder.query.all()], ['paid'])

    def test_only_stripe_can_send_messages(self):
        self.sign_up()
        _, order = self.checkout()
        self.stripe.pay(order.stripe_session_id)
        answer = self.webhook('checkout.session.completed', {'id': order.stripe_session_id}, secret='whsec_other')
        self.assertEqual(answer.status_code, 400)
        self.assertEqual(SoftwareLicense.query.count(), 0)

    def test_an_unpaid_checkout_gives_nothing(self):
        customer = self.sign_up()
        _, order = self.checkout()
        self.client.get(f'/software/checkout/done?session_id={order.stripe_session_id}')
        self.assertIsNone(customer.license)

    def test_the_return_page_loads_when_the_license_cannot_be_saved(self):
        """As on the live site, December 15, 2026: the save failed, then reading the order broke the page."""
        def broken(customer, **_):  # the order was marked paid and has to be read again
            db.session.add(SoftwareLicense(customer=customer, public_id='x', key=None))
            db.session.flush()
        self.sign_up()
        _, order = self.checkout()
        self.stripe.pay(order.stripe_session_id)
        with patch.object(software_billing, 'create_license', broken), self.assertLogs(self.app.logger, 'ERROR'):
            answer = self.client.get(f'/software/checkout/done?session_id={order.stripe_session_id}')
        self.assertEqual(answer.status_code, 302)
        self.assertEqual(self.client.get('/software/account').status_code, 200)
        self.client.get(f'/software/checkout/done?session_id={order.stripe_session_id}')  # it works again later
        self.assertIsNotNone(SoftwareCustomer.query.filter_by(email='owner@example.com').one().license)

    def test_another_customers_checkout_cannot_be_claimed(self):
        self.sign_up()
        _, order = self.checkout()
        self.stripe.pay(order.stripe_session_id)
        other = self.app.test_client()
        thief = self.sign_up('thief@example.com', other)
        other.get(f'/software/checkout/done?session_id={order.stripe_session_id}')
        db.session.refresh(thief)
        self.assertIsNone(thief.license)

    def test_a_bank_payment_counts_when_the_money_arrives(self):
        customer = self.sign_up()
        _, order = self.checkout()
        session = self.stripe.pay(order.stripe_session_id, money_arrives=False)
        self.client.get(f'/software/checkout/done?session_id={session["id"]}')
        db.session.refresh(order)
        self.assertEqual((order.status, customer.license), ('processing', None))
        self.checkout()  # not twice while it is on its way
        self.assertEqual(len(self.stripe.sessions), 1)
        session['payment_status'] = 'paid'
        self.webhook('checkout.session.async_payment_succeeded', {'id': session['id']})
        db.session.refresh(customer)
        self.assertTrue(customer.license.is_valid)

    def test_a_second_tab_cannot_pay_twice(self):
        self.sign_up()
        _, first = self.checkout()
        self.checkout()
        self.assertEqual(self.stripe.sessions[first.stripe_session_id]['status'], 'expired')
        self.assertEqual(first.status, 'expired')

    def test_a_second_payment_is_reported_and_its_refund_ends_nothing(self):
        self.sign_up()
        _, late = self.checkout()
        self.stripe.pay(late.stripe_session_id, money_arrives=False)
        self.client.get(f'/software/checkout/done?session_id={late.stripe_session_id}')
        late.created_at = utcnow() - timedelta(days=20)  # the bank never said a word, so it is bought again
        db.session.commit()
        _, order = self.checkout()
        self.stripe.pay(order.stripe_session_id)
        self.webhook('checkout.session.completed', {'id': order.stripe_session_id})
        license_ = SoftwareLicense.query.one()
        self.stripe.sessions[late.stripe_session_id]['payment_status'] = 'paid'
        for _ in range(2):
            self.webhook('checkout.session.async_payment_succeeded', {'id': late.stripe_session_id})
        self.assertEqual(sum('refund' in mail[1] for mail in self.mails), 1)
        self.assertIn(late.stripe_payment_intent, self.mails[-1][2])
        self.webhook('charge.refunded', {'refunded': True, 'payment_intent': late.stripe_payment_intent})
        db.session.refresh(license_)
        self.assertTrue(license_.is_valid)
        self.assertEqual((late.status, order.status), ('refunded', 'paid'))

    def test_extra_vins(self):
        license_ = self.buy()
        _, order = self.checkout('vin', quantity='2')
        self.assertEqual(order.amount_cents, 19800)
        self.stripe.pay(order.stripe_session_id)
        for _ in range(2):
            self.webhook('checkout.session.completed', {'id': order.stripe_session_id})
        db.session.refresh(license_)
        self.assertEqual(license_.vin_slots, 3)
        self.webhook('charge.refunded', {'refunded': True, 'payment_intent': order.stripe_payment_intent})
        db.session.refresh(license_)
        self.assertEqual(license_.vin_slots, 1)

    def test_extra_vins_need_a_valid_license(self):
        self.sign_up()
        self.checkout('vin')
        self.assertEqual(self.stripe.sessions, {})

    def test_quantity_is_limited(self):
        self.buy()
        _, order = self.checkout('vin', quantity='-5')
        self.assertEqual(order.quantity, 1)
        self.assertEqual(self.client.post('/software/checkout', data={'kind': 'vin', 'quantity': 'x'}).status_code, 400)

    def test_a_refund_or_dispute_ends_the_license(self):
        for kind, subject in (('charge.refunded', {'refunded': True}), ('charge.dispute.created', {})):
            with self.subTest(kind):
                self.client = self.app.test_client()
                license_ = self.buy(f'{kind[7:10]}@example.com')
                order = license_.customer.orders[0]
                self.webhook(kind, subject | {'payment_intent': order.stripe_payment_intent})
                self.client.get(f'/software/checkout/done?session_id={order.stripe_session_id}')
                db.session.refresh(license_)
                self.assertFalse(license_.is_valid)
                self.assertIn('Your license has ended', self.client.get('/software/account').get_data(as_text=True))

    def test_buying_again_after_a_refund_brings_the_same_license_back(self):
        license_ = self.buy()
        key, first = license_.key, SoftwareOrder.query.one()
        software.register_vin(license_, VIN, typed=False)
        self.webhook('charge.refunded', {'refunded': True, 'payment_intent': first.stripe_payment_intent})
        _, order = self.checkout()
        self.stripe.pay(order.stripe_session_id)
        self.webhook('checkout.session.completed', {'id': order.stripe_session_id})
        db.session.refresh(license_)
        self.assertTrue(license_.is_valid and license_.is_permanent)
        self.assertEqual((license_.key, license_.usable_vins), (key, [VIN]))

    def test_a_limited_license_can_be_bought_for_good(self):
        customer = self.sign_up()
        license_ = software.create_license(customer, paid_until=utcnow() + timedelta(days=30))
        db.session.commit()
        page = self.client.get('/software/account').get_data(as_text=True)
        self.assertIn('Continue to payment', page)
        self.assertIn('Your license runs until', page)
        _, order = self.checkout()
        self.stripe.pay(order.stripe_session_id)
        self.webhook('checkout.session.completed', {'id': order.stripe_session_id})
        db.session.refresh(license_)
        self.assertTrue(license_.is_permanent)

    def test_a_bank_payment_that_fails_gives_nothing(self):
        customer = self.sign_up()
        _, order = self.checkout()
        session = self.stripe.pay(order.stripe_session_id, money_arrives=False)
        self.client.get(f'/software/checkout/done?session_id={session["id"]}')
        self.webhook('checkout.session.async_payment_failed', {'id': session['id']})
        db.session.refresh(order)
        self.assertEqual((order.status, customer.license), ('failed', None))
        self.checkout()
        self.assertEqual(len(self.stripe.sessions), 2)

    def test_a_yearly_license_is_kept_for_good_and_never_charged_again(self):
        license_ = self.yearly_license()
        subscription, mails = license_.stripe_subscription_id, len(self.mails)
        self.stripe.cancel_fails = True
        self.assertEqual(software_billing.process_licenses()['stopped'], 0)
        db.session.refresh(license_)
        self.assertEqual(license_.stripe_subscription_id, subscription)  # tried again the next time
        self.stripe.cancel_fails = False
        self.assertEqual(software_billing.process_licenses()['stopped'], 1)
        self.assertEqual(software_billing.process_licenses()['stopped'], 0)
        db.session.refresh(license_)
        self.assertEqual(self.stripe.cancelled, [subscription])
        self.assertEqual((license_.paid_until, license_.stripe_subscription_id), (FOREVER, None))
        for kind in ('customer.subscription.deleted', 'invoice.paid'):  # no longer of interest
            self.assertEqual(self.webhook(kind, {'id': subscription}).status_code, 200)
        db.session.refresh(license_)
        self.assertTrue(license_.is_valid)
        self.assertEqual(len(self.mails), mails)

    def test_a_yearly_checkout_that_was_still_open_gives_a_license_for_good(self):
        order = self.yearly_order()
        session = self.stripe.pay(order.stripe_session_id)
        for _ in range(2):
            self.assertEqual(self.webhook('checkout.session.completed', {'id': session['id']}).status_code, 200)
        self.assertEqual(self.stripe.cancelled, [session['subscription']])
        license_ = SoftwareLicense.query.one()
        self.assertTrue(license_.is_permanent)
        self.assertEqual(order.stripe_payment_intent, 'pi_' + session['invoice'])

    def test_a_yearly_bank_payment_that_fails_leaves_nothing_running(self):
        order = self.yearly_order()
        session = self.stripe.pay(order.stripe_session_id, money_arrives=False)
        self.stripe.cancel_fails = True
        self.assertEqual(self.webhook('checkout.session.async_payment_failed', {'id': session['id']}).status_code, 500)
        self.stripe.cancel_fails = False
        self.assertEqual(self.webhook('checkout.session.async_payment_failed', {'id': session['id']}).status_code, 200)
        self.assertEqual(self.stripe.cancelled, [session['subscription']])
        self.assertEqual(self.stripe.invoices[session['invoice']]['status'], 'void')

    def test_a_refund_of_a_yearly_license_is_tried_again_until_the_subscription_is_stopped(self):
        license_ = self.yearly_license()
        subscription = license_.stripe_subscription_id
        subject = {'refunded': True, 'payment_intent': SoftwareOrder.query.one().stripe_payment_intent}
        self.stripe.cancel_fails = True
        self.assertEqual(self.webhook('charge.refunded', subject).status_code, 500)
        self.stripe.cancel_fails = False
        self.assertEqual(self.webhook('charge.refunded', subject).status_code, 200)
        self.assertEqual(self.stripe.cancelled, [subscription])
        software_billing.process_licenses()
        db.session.refresh(license_)
        self.assertEqual((license_.is_valid, license_.stripe_subscription_id), (False, None))

    def test_disputes(self):
        license_ = self.buy()
        intent = SoftwareOrder.query.one().stripe_payment_intent
        self.webhook('charge.dispute.created', {'status': 'warning_needs_response', 'payment_intent': intent})
        db.session.refresh(license_)
        self.assertTrue(license_.is_valid)
        self.webhook('charge.dispute.created', {'status': 'needs_response', 'payment_intent': intent})
        db.session.refresh(license_)
        self.assertFalse(license_.is_valid)
        self.webhook('charge.dispute.closed', {'status': 'lost', 'payment_intent': intent})
        self.assertFalse(license_.is_valid)
        self.webhook('charge.dispute.closed', {'status': 'won', 'payment_intent': intent})
        db.session.refresh(license_)
        self.assertTrue(license_.is_valid and license_.is_permanent)

    def test_payments_missing_after_a_rollback_are_found(self):
        customer = self.sign_up()
        _, order = self.checkout()
        self.stripe.pay(order.stripe_session_id)
        db.session.delete(order)
        customer.stripe_customer_id = None
        db.session.commit()
        self.assertEqual(software_billing.process_licenses()['found'], 1)
        db.session.refresh(customer)
        self.assertTrue(customer.license.is_valid)
        self.assertEqual(software_billing.process_licenses()['found'], 0)
        self.assertEqual(SoftwareOrder.query.count(), 1)

    def test_the_public_site_refuses_test_keys(self):
        self.app.extensions.pop('software_stripe')
        self.app.config.update(STRIPE_SECRET_KEY='sk_test_abc', STRIPE_ALLOW_TEST_KEYS=False)
        with self.assertRaises(software_billing.BillingError):
            software_billing.gateway()
        self.assertTrue(any('test key' in line for line in software.software_ready()))
        self.app.config['STRIPE_ALLOW_TEST_KEYS'] = True
        self.assertIsNotNone(software_billing.gateway())

    def test_part_of_a_refund_changes_nothing(self):
        license_ = self.buy()
        intent = SoftwareOrder.query.one().stripe_payment_intent
        self.webhook('charge.refunded', {'refunded': False, 'payment_intent': intent})
        db.session.refresh(license_)
        self.assertTrue(license_.is_valid)

    def at(self, moment):
        """Everything that asks for the time gets this one."""
        return _At(moment)


class _At:
    def __init__(self, moment):
        self.patches = [patch(f'app.{module}.utcnow', return_value=moment)
                        for module in ('software', 'software_billing', 'software_models', 'software_routes')]

    def __enter__(self):
        for each in self.patches:
            each.start()

    def __exit__(self, *_):
        for each in self.patches:
            each.stop()


class DealTests(SoftwareTestCase):
    """A new license for $99 instead of $299 on December 15 and 16, 2026, Eastern time."""
    deal = True
    BEFORE, START = (2026, 12, 14, 23, 59, 59), (2026, 12, 15)
    LAST, AFTER = (2026, 12, 16, 23, 59, 59), (2026, 12, 17)
    INSIDE = (START, (2026, 12, 15, 12), (2026, 12, 16), (2026, 12, 16, 12), LAST)
    OUTSIDE = (BEFORE, AFTER, (2026, 12, 20, 12), (2027, 12, 15, 12))
    SENTENCE = 'This price ends December 16, 2026 at midnight Eastern.'

    @staticmethod
    def at(eastern):
        """Everything that asks for the time gets this moment in North Carolina."""
        moment = datetime(*eastern, tzinfo=ZoneInfo('America/New_York'))
        return _At(moment.astimezone(timezone.utc).replace(tzinfo=None))

    def prices(self):
        """Each moment with what a license costs then."""
        return [(each, 9900) for each in self.INSIDE] + [(each, 29900) for each in self.OUTSIDE]

    def page(self, path='/software'):
        return BeautifulSoup(self.client.get(path).get_data(as_text=True), 'html.parser')

    def test_the_price_follows_the_clock_in_north_carolina(self):
        for eastern, cents in self.prices():
            with self.subTest(eastern), self.at(eastern):
                self.assertEqual(software_billing.license_price()[0], cents)
        # The same moments as the server sees them: midnight Eastern is 5:00 UTC in December.
        for utc, cents in ((datetime(2026, 12, 15, 4, 59, 59), 29900), (datetime(2026, 12, 15, 5), 9900),
                           (datetime(2026, 12, 17, 4, 59, 59), 9900), (datetime(2026, 12, 17, 5), 29900)):
            with self.subTest(utc), _At(utc):
                self.assertEqual(software_billing.license_price()[0], cents)

    def test_stripe_is_asked_for_the_price_of_the_moment(self):
        for number, (eastern, cents) in enumerate(self.prices()):
            with self.subTest(eastern), self.at(eastern):
                client = self.app.test_client()
                self.sign_up(f'{number}@example.com', client)
                # Whatever else the browser sends is not listened to.
                _, order = self.checkout(client=client, quantity='5', price='1', amount='100')
                params = self.stripe.sessions[order.stripe_session_id]['params']
                item = params['line_items'][0]
                self.assertEqual((item['price_data']['unit_amount'], item['quantity']), (cents, 1))
                self.assertEqual((order.amount_cents, order.quantity), (cents, 1))
                self.assertEqual('expires_at' in params, cents == 9900)

    def test_a_page_from_the_deal_does_not_keep_its_price(self):
        self.sign_up()
        with self.at(self.LAST):
            self.assertIn('I pay $99 once', self.page('/software/account').text)
        with self.at(self.AFTER):
            _, order = self.checkout()
            self.assertEqual(order.amount_cents, 29900)
            self.assertIn('I pay $299 once', self.page('/software/account').text)

    def test_a_checkout_closes_with_the_deal(self):
        end = datetime(2026, 12, 17, tzinfo=ZoneInfo('America/New_York'))
        for number, (eastern, expected) in enumerate((
                (self.START, end - timedelta(hours=25)),  # Stripe allows no more than 24 hours
                ((2026, 12, 15, 23), end - timedelta(hours=2)),
                ((2026, 12, 16, 1), end),
                ((2026, 12, 16, 12), end),
                ((2026, 12, 16, 23, 29), end),
                ((2026, 12, 16, 23, 45), end + timedelta(minutes=16)),  # and no less than 30 minutes
                (self.LAST, end + timedelta(minutes=30, seconds=59)))):
            with self.subTest(eastern), self.at(eastern):
                client = self.app.test_client()
                self.sign_up(f'{number}@example.com', client)
                _, order = self.checkout(client=client)
                closes = self.stripe.sessions[order.stripe_session_id]['params']['expires_at']
                self.assertIs(type(closes), int)
                self.assertEqual(closes, expected.timestamp())
                opened = datetime(*eastern, tzinfo=end.tzinfo).timestamp()
                self.assertTrue(30 * 60 < closes - opened < 24 * 3600, closes - opened)

    def test_a_checkout_that_ran_out_is_opened_again_at_the_usual_price(self):
        for number, closed_by_stripe in enumerate((True, False)):
            with self.subTest(closed_by_stripe=closed_by_stripe):
                self.client = self.app.test_client()
                self.sign_up(f'{number}@example.com')
                with self.at(self.LAST):
                    _, first = self.checkout()
                if closed_by_stripe:
                    self.stripe.sessions[first.stripe_session_id]['status'] = 'expired'
                with self.at(self.AFTER):
                    _, second = self.checkout()
                self.assertEqual(self.stripe.sessions[first.stripe_session_id]['status'], 'expired')
                self.assertEqual((first.status, first.amount_cents), ('expired', 9900))
                self.assertEqual((second.status, second.amount_cents), ('pending', 29900))

    def test_extra_vins_cost_the_same_throughout(self):
        with self.at(self.BEFORE):
            self.buy()
        for eastern, _ in self.prices():
            with self.subTest(eastern), self.at(eastern):
                _, order = self.checkout('vin', quantity='3')
                params = self.stripe.sessions[order.stripe_session_id]['params']
                item = params['line_items'][0]
                self.assertEqual((item['price_data']['unit_amount'], item['quantity']), (9900, 3))
                self.assertEqual(order.amount_cents, 29700)
                self.assertNotIn('expires_at', params)
                self.assertIn('More VINs, $99 each', self.page('/software/account').text)
                self.assertEqual(self.page().find_all(class_='sw-amount')[1].text, '$99 once per VIN')

    def test_the_pages_show_the_deal_only_while_it_runs(self):
        self.sign_up()
        for eastern, cents in self.prices():
            with self.subTest(eastern), self.at(eastern):
                deal, price = cents == 9900, f'${cents // 100}'
                front, account, terms = (self.page(f'/software{path}') for path in ('', '/account', '/terms'))
                for page, times in ((front, 2), (account, 1), (terms, 0)):
                    self.assertEqual([each.text for each in page.find_all('s')], ['Usually $299'] * times * deal)
                    self.assertEqual(page.text.count(self.SENTENCE), times * deal)
                    for each in page.find_all('s') + page.find_all('script'):
                        each.extract()
                    self.assertIn(price, page.text)
                    self.assertNotIn('$299' if deal else 'This price ends', page.text)
                self.assertIn(f'{price} once, one VIN included', front.find(class_='sw-price').text)
                self.assertIn(f'{price} once, updates included', front.text)
                self.assertIn(f'costs {price} once', front.text)
                self.assertIn(f'The license costs {price}, paid once.', terms.text)

    def test_search_engines_are_told_the_same(self):
        for eastern, cents in self.prices():
            with self.subTest(eastern), self.at(eastern):
                deal, page = cents == 9900, self.page()
                data = {item['@type']: item for item in (
                    json.loads(tag.string) for tag in page.find_all('script', type='application/ld+json'))}
                offer = data['SoftwareApplication']['offers']
                self.assertEqual(offer['price'], f'{cents / 100:.2f}')
                self.assertEqual(offer.get('priceValidUntil'), '2026-12-16' if deal else None)
                ending = '$99 through Dec 16.' if deal else '$299 once.'
                for name in ('description', 'og:description', 'twitter:description'):
                    text = page.find('meta', attrs={'property' if name[:3] == 'og:' else 'name': name})['content']
                    self.assertTrue(text.endswith(ending), text)
                    self.assertLessEqual(len(text), 160)
                self.assertTrue(data['SoftwareApplication']['description'].endswith(ending))
                self.assertNotIn('$299' if deal else '$99', json.dumps(data))

    def test_the_post_about_our_clutch_names_the_price_of_the_moment(self):
        post = importlib.import_module('migrations.versions.a1c2d3e4f5b6_shorten_gallardo_clutch_post')
        for slug, content in (('ours', post.CONTENT), ('other', '<p>The tires were $299, once.</p>')):
            db.session.add(BlogPost(title=slug, slug=slug, content=content, is_published=True))
        db.session.commit()
        for eastern, cents in self.prices():
            with self.subTest(eastern), self.at(eastern):
                self.assertIn(f"It's ${cents // 100}, once, for", self.page('/blog/ours').text)
                self.assertIn('$299, once', self.page('/blog/other').text)
        self.assertEqual(BlogPost.query.filter_by(slug='ours').one().content, post.CONTENT)

    def test_a_license_bought_in_the_deal_is_like_any_other(self):
        with self.at(self.LAST):
            license_ = self.buy()
            self.assertIn('$99.00', self.page('/software/account').text)
        order = SoftwareOrder.query.one()
        self.assertEqual((order.kind, order.status, order.amount_cents), ('license', 'paid', 9900))
        self.assertTrue(license_.is_valid and license_.is_permanent)
        self.assertEqual(license_.vin_slots, 1)
        self.assertIn(license_.key, self.mails[-1][2])
        self.assertTrue(self.lease(self.api('/activate', license_))['permanent'])
        with self.at(self.AFTER):
            self.checkout()  # nothing more to pay
            self.assertEqual(len(self.stripe.sessions), 1)
            _, vins = self.checkout('vin', quantity='2')
            self.stripe.pay(vins.stripe_session_id)
            self.webhook('checkout.session.completed', {'id': vins.stripe_session_id})
        db.session.refresh(license_)
        self.assertEqual((license_.vin_slots, vins.amount_cents), (3, 19800))
        self.webhook('charge.refunded', {'refunded': True, 'payment_intent': order.stripe_payment_intent})
        db.session.refresh(license_)
        self.assertFalse(license_.is_valid)

    def test_a_bank_payment_from_the_deal_counts_when_it_arrives_later(self):
        customer = self.sign_up()
        with self.at(self.LAST):
            _, order = self.checkout()
            session = self.stripe.pay(order.stripe_session_id, money_arrives=False)
            self.webhook('checkout.session.completed', {'id': session['id']})
        session['payment_status'] = 'paid'
        with self.at((2026, 12, 21, 9)):
            self.webhook('checkout.session.async_payment_succeeded', {'id': session['id']})
        db.session.refresh(customer)
        db.session.refresh(order)
        self.assertTrue(customer.license.is_permanent)
        self.assertEqual((order.status, order.amount_cents), ('paid', 9900))


class DiscountTests(SoftwareTestCase):
    """Codes from the admin page that lower the price of the license."""

    def setUp(self):
        super().setUp()
        boss = User(username='boss', role=User.ROLE_ADMIN, profile_complete=True)
        boss.set_password('admin-password-long')
        db.session.add(boss)
        db.session.commit()
        self.staff = self.app.test_client()
        self.staff.post('/admin/login', data={'username': 'boss', 'password': 'admin-password-long'})

    def code(self, staff=None, **data):
        """Made on the admin page: the newest code, or None, and what the page said."""
        before = SoftwareDiscountCode.query.count()
        page = (staff or self.staff).post('/admin/software/discounts', follow_redirects=True, data={
            'price': '99', 'uses': '1', **data}).get_data(as_text=True)
        made = SoftwareDiscountCode.query.count() > before
        return SoftwareDiscountCode.query.order_by(SoftwareDiscountCode.id.desc()).first() if made else None, page

    def enter(self, code, client=None):
        return self.page((client or self.client).post(
            '/software/discount', data={'code': code}, follow_redirects=True))

    @staticmethod
    def page(answer):
        return BeautifulSoup(answer.get_data(as_text=True), 'html.parser')

    def account(self, client=None):
        return self.page((client or self.client).get('/software/account'))

    def pay_shown(self, client=None):
        """Press Continue to payment with exactly what the page has in its form."""
        form = self.account(client).find('form', action='/software/checkout')
        fields = {each['name']: each['value'] for each in form.find_all('input')}
        return self.checkout(client=client, **fields)

    def test_a_customer_who_missed_the_deal_pays_its_price(self):
        customer = self.sign_up()
        code, page = self.code(email=' Owner@Example.com ', note='Bank did not process it')
        self.assertIn(f'Discount code {code.code} is ready. The license costs $99 with it.', page)
        self.assertNotIn('There is no account', page)
        self.assertRegex(code.code, r'^[2-9A-HJ-NP-Z]{10}$')
        self.assertEqual((code.price_cents, code.email, code.max_uses, code.ends_at, code.note),
                         (9900, 'owner@example.com', 1, None, 'Bank did not process it'))

        account = self.account()
        self.assertIn('I pay $299 once', account.text)
        account = self.enter(f' {code.code[:5].lower()}-{code.code[5:]} ')
        self.assertIn(f'Discount code {code.code} is applied.', account.text)
        self.assertEqual(account.find(class_='sw-amount').text, 'Usually $299 $99 once, one VIN included')
        self.assertIn('I pay $99 once', account.text)
        self.assertNotIn('This price ends', account.text)

        answer, order = self.pay_shown()
        self.assertEqual(answer.location, 'https://checkout.stripe.com/pay')
        params = self.stripe.sessions[order.stripe_session_id]['params']
        self.assertEqual(params['line_items'][0]['price_data']['unit_amount'], 9900)
        self.assertEqual(params['metadata']['discount'], code.code)
        self.assertEqual((order.amount_cents, order.discount_code), (9900, code))
        self.assertIn('I pay $99 once', self.account().text)  # back from Stripe without paying

        self.stripe.pay(order.stripe_session_id)
        self.webhook('checkout.session.completed', {'id': order.stripe_session_id})
        db.session.refresh(customer)
        self.assertTrue(customer.license.is_permanent)
        self.assertEqual((order.status, order.amount_cents), ('paid', 9900))
        account = self.account().text
        self.assertIn('$99.00', account)
        self.assertNotIn('iscount code', account)
        row = self.page(self.staff.get('/admin/software')).find(id='discounts').find('tbody').text
        self.assertIn('1 of 1', row)
        self.assertIn('owner@example.com, paid', row)
        self.assertIn(f'code {code.code}', self.staff.get(f'/admin/software/{customer.license.id}').get_data(as_text=True))

    def test_without_a_code_everybody_pays_the_usual_price(self):
        code, _ = self.code()
        self.sign_up()
        _, order = self.pay_shown()
        self.assertEqual((order.amount_cents, order.discount_code), (29900, None))
        self.assertNotIn('expires_at', self.stripe.sessions[order.stripe_session_id]['params'])
        self.enter(code.code)
        self.client.post('/software/discount', data={'remove': '1'})
        _, order = self.pay_shown()
        self.assertEqual((order.amount_cents, order.discount_code), (29900, None))
        self.assertNotIn(code.code, self.client.get('/software').get_data(as_text=True))

    def test_a_code_that_does_not_count_is_refused_with_the_reason(self):
        self.sign_up()
        other, _ = self.code(email='other@example.com')
        withdrawn, _ = self.code()
        self.staff.post(f'/admin/software/discounts/{withdrawn.id}')
        ended, _ = self.code(until='2099-01-01T12:00')
        ended.ends_at = utcnow() - timedelta(seconds=1)
        db.session.commit()
        for code, reason in (('NOSUCHCODE', 'is not known'), ('', 'is not known'), (other.code, 'another email address'),
                             (withdrawn.code, 'no longer valid'), (ended.code, 'no longer valid')):
            with self.subTest(reason=reason, code=code):
                page = self.enter(code).text
                self.assertIn(reason, page)
                self.assertIn('I pay $299 once', page)
                answer, order = self.checkout(discount=code or 'X')
                self.assertEqual((answer.location, order), ('/software/account', None))
        self.assertEqual(self.stripe.sessions, {})
        self.staff.post(f'/admin/software/discounts/{withdrawn.id}')  # offered again
        self.assertIn('I pay $99 once', self.enter(withdrawn.code).text)

    def test_a_code_that_stops_counting_never_turns_into_the_usual_price(self):
        self.sign_up()
        code, _ = self.code()
        self.enter(code.code)
        shown = self.account().find('input', attrs={'name': 'discount'})['value']
        self.staff.post(f'/admin/software/discounts/{code.id}')
        answer, order = self.checkout(discount=shown)
        self.assertEqual((answer.location, order, self.stripe.sessions), ('/software/account', None, {}))
        page = self.account().text
        self.assertEqual(page.count('no longer valid'), 1)
        self.assertIn('I pay $299 once', page)

    def test_a_code_counts_as_often_as_it_says(self):
        code, _ = self.code(uses='2')
        clients = [self.app.test_client() for _ in range(3)]
        for number, client in enumerate(clients):
            self.sign_up(f'{number}@example.com', client)
        _, first = self.checkout(client=clients[0], discount=code.code)
        _, second = self.checkout(client=clients[1], discount=code.code)
        self.checkout(client=clients[1], discount=code.code)  # opening it again takes no further use
        self.assertIn('has been used', self.enter(code.code, clients[2]).text)
        self.checkout(client=clients[2], discount=code.code)
        self.assertEqual(SoftwareOrder.query.count(), 3)
        SoftwareOrder.query.filter_by(customer_id=second.customer_id).update(
            {'created_at': utcnow() - timedelta(hours=2)})  # its payment page has closed unused
        db.session.commit()
        self.assertIn('I pay $99 once', self.enter(code.code, clients[2]).text)

        self.stripe.pay(first.stripe_session_id)
        self.webhook('checkout.session.completed', {'id': first.stripe_session_id})
        self.webhook('charge.refunded', {'refunded': True, 'payment_intent': first.stripe_payment_intent})
        db.session.refresh(first)
        self.assertEqual(first.status, 'refunded')
        self.assertEqual(len(code.used_orders), 1)  # money given back does not give the use back

    def test_the_last_use_goes_to_one_of_two_customers_at_the_same_moment(self):
        code, _ = self.code()
        rival = self.sign_up('rival@example.com', self.app.test_client())
        self.sign_up()
        open_session = self.stripe.create_session

        def rival_first(params):
            db.session.add(SoftwareOrder(customer_id=rival.id, kind='license', amount_cents=9900,
                                         stripe_session_id='cs_rival', discount_code=code))
            db.session.commit()
            return open_session(params)

        with patch.object(self.stripe, 'create_session', rival_first):
            answer, order = self.checkout(discount=code.code)
        self.assertEqual((answer.location, order.status), ('/software/account', 'expired'))
        self.assertEqual(self.stripe.sessions[order.stripe_session_id]['status'], 'expired')

    def test_a_failed_bank_payment_gives_the_use_back(self):
        customer = self.sign_up()
        code, _ = self.code()
        self.enter(code.code)
        _, order = self.pay_shown()
        session = self.stripe.pay(order.stripe_session_id, money_arrives=False)
        self.webhook('checkout.session.completed', {'id': session['id']})
        page = self.account().text
        self.assertIn('Your bank payment is on its way', page)
        self.assertNotIn('has been used', page)
        self.assertEqual(len(code.used_orders), 1)
        self.webhook('checkout.session.async_payment_failed', {'id': session['id']})
        self.assertIn('I pay $99 once', self.account().text)
        _, again = self.pay_shown()
        self.stripe.pay(again.stripe_session_id)
        self.webhook('checkout.session.completed', {'id': again.stripe_session_id})
        db.session.refresh(customer)
        self.assertTrue(customer.license.is_permanent)

    def test_the_payment_page_closes_after_an_hour_or_with_the_code(self):
        self.sign_up()
        code, _ = self.code()
        now = datetime(2027, 1, 5, 17)  # noon in North Carolina
        for ends_at, minutes in ((None, 60), (now + timedelta(days=3), 60), (now + timedelta(minutes=45), 45),
                                 (now + timedelta(minutes=5), 31)):  # Stripe takes no less than 30
            with self.subTest(ends_at), _At(now):
                code.ends_at = ends_at
                db.session.commit()
                _, order = self.checkout(discount=code.code)
                closes = self.stripe.sessions[order.stripe_session_id]['params']['expires_at']
                self.assertEqual(closes, (now + timedelta(minutes=minutes)).replace(tzinfo=timezone.utc).timestamp())

    def test_a_code_counts_until_its_minute(self):
        self.sign_up()
        code, page = self.code(until='2027-01-15T17:30')
        self.assertEqual(code.ends_at, datetime(2027, 1, 15, 22, 30))  # 5:30 PM Eastern
        self.assertIn('01/15/2027 05:30 PM', page)
        with _At(datetime(2027, 1, 15, 22, 29, 59)):
            page = self.enter(code.code).text
            self.assertIn('It is valid until January 15, 2027 at 5:30 PM Eastern.', page)
            self.assertIn('I pay $99 once', page)
        with _At(datetime(2027, 1, 15, 22, 30)):
            page = self.account().text
            self.assertIn('no longer valid', page)
            self.assertIn('I pay $299 once', page)
            self.assertIn('no longer valid', self.enter(code.code).text)
        self.assertIsNone(SoftwareOrder.query.first())

    def test_extra_vins_ignore_a_code(self):
        self.buy()
        code, _ = self.code(price='1')
        _, order = self.checkout('vin', quantity='2', discount=code.code)
        self.assertEqual((order.amount_cents, order.discount_code), (19800, None))

    def test_a_code_is_of_no_use_while_everybody_pays_as_little(self):
        self.sign_up()
        same, _ = self.code()
        lower, _ = self.code(price='49')
        with patch('app.software_billing.license_price', return_value=(9900, None)):
            self.assertIn('costs no more without', self.enter(same.code).text)
            self.assertIn('I pay $49 once', self.enter(lower.code).text)

    def test_a_payment_found_later_keeps_its_code(self):
        self.sign_up()
        code, _ = self.code()
        _, order = self.checkout(discount=code.code)
        self.stripe.pay(order.stripe_session_id)
        db.session.delete(order)  # the database was put back to an earlier state
        db.session.commit()
        self.assertEqual(software_billing.process_licenses()['found'], 1)
        found = SoftwareOrder.query.one()
        self.assertEqual((found.status, found.amount_cents, found.discount_code), ('paid', 9900, code))

    def test_signing_out_forgets_the_code(self):
        self.sign_up()
        code, _ = self.code()
        self.enter(code.code)
        self.client.post('/software/logout')
        self.sign_up('next@example.com')
        self.assertIn('I pay $299 once', self.account().text)

    def test_the_admin_page_checks_what_is_entered(self):
        for wrong in ({'price': '0'}, {'price': '299'}, {'price': '-5'}, {'price': '99.50'}, {'price': ''},
                      {'uses': '0'}, {'uses': '1001'}, {'uses': 'many'}, {'code': 'abc'}, {'code': '--- ---'},
                      {'code': 'A' * 33}, {'email': 'owner'}, {'until': 'soon'}, {'until': '2099-07-01'},
                      {'until': '2020-01-01T12:00'}, {'until': '9999-12-31T23:59'}):
            with self.subTest(wrong):
                code, page = self.code(**wrong)
                self.assertIsNone(code)
                self.assertIn('alert-danger', page)
        code, page = self.code(code='fall-26', uses='1000', email='new@example.com', until='2099-07-01T09:05')
        self.assertEqual((code.code, code.max_uses), ('FALL26', 1000))
        self.assertEqual(code.ends_at, datetime(2099, 7, 1, 13, 5))  # summer time
        self.assertIn('There is no account for new@example.com yet.', page)
        self.assertIn('07/01/2099 09:05 AM', page)
        again, page = self.code(code='FALL 26')
        self.assertIsNone(again)
        self.assertIn('There is already a discount code FALL26.', page)

    def test_only_an_admin_makes_codes(self):
        self.sign_up()
        for client in (self.client, self.app.test_client()):
            self.assertIsNone(self.code(staff=client)[0])
        code, _ = self.code()
        self.assertIn('/admin/login', self.client.post(f'/admin/software/discounts/{code.id}').location)
        db.session.refresh(code)
        self.assertFalse(code.withdrawn)
        self.assertIn('/software/login', self.app.test_client().post('/software/discount', data={'code': 'X'}).location)

    def test_the_forms_need_their_token(self):
        self.sign_up()
        code, _ = self.code()
        self.app.config['WTF_CSRF_ENABLED'] = True
        self.assertIsNone(self.code()[0])
        self.client.post('/software/discount', data={'code': code.code})
        g.pop('csrf_token', None)  # the one of the admin page: see setUp
        page = self.account()
        self.assertIn('I pay $299 once', page.text)
        token = page.find(id='discount').find('input', attrs={'name': 'csrf_token'})['value']
        self.client.post('/software/discount', data={'code': code.code, 'csrf_token': token})
        self.assertIn('I pay $99 once', self.account().text)


class ApiTests(SoftwareTestCase):
    def test_activation_gives_a_lease_the_app_accepts(self):
        license_ = self.buy()
        typed = license_.key.lower().replace('-', ' ')
        lease = self.lease(self.api('/activate', license_, key=typed))
        self.assertEqual(lease['device'], DEVICE)
        self.assertEqual((lease['vins'], lease['vin_slots'], lease['permanent'], lease['v']), ([], 1, True, 1))
        self.assertEqual(lease['lease_until'], lease['paid_until'])  # no limit without internet
        # Versions up to 0.4.0 refuse a lease without these.
        self.assertEqual((type(lease['paid_until']), lease['renews']), (int, False))
        self.assertEqual(self.lease(self.api('/activate', license_, key=typed[6:]))['device'], DEVICE)

    def test_refusals(self):
        license_ = self.buy()
        self.refused(self.api('/activate'), 404, 'unknown_key')
        self.refused(self.api('/refresh', license_), 403, 'not_activated')
        self.refused(self.api('/activate', license_, device='short'), 400, 'bad_request')
        for body in ('[]', 'null', 'x'):
            answer = self.client.post('/api/software/v1/activate', data=body, content_type='application/json')
            self.refused(answer, 400, 'bad_request')
        self.api('/activate', license_)
        license_.status = SoftwareLicense.REVOKED
        db.session.commit()
        self.refused(self.api('/refresh', license_), 403, 'revoked')
        license_.status = SoftwareLicense.ACTIVE
        license_.paid_until = utcnow() - timedelta(minutes=1)
        db.session.commit()
        for path in ('/activate', '/refresh', '/vins', '/update'):
            self.refused(self.api(path, license_), 402, 'expired')

    def test_a_lease_never_outlasts_the_license(self):
        license_ = self.buy()
        license_.paid_until = utcnow() + timedelta(days=2)
        db.session.commit()
        lease = self.lease(self.api('/activate', license_))
        self.assertEqual((lease['lease_until'], lease['permanent']), (lease['paid_until'], False))

    def test_every_model_can_be_registered(self):
        cars = ('ZHWGU22T97LA00001', 'ZHWGE5AU0ALA00001', 'ZHWBU37S19LA00001', 'ZA9BC10U02LA12345',
                'ZHWUC1ZD5ELA00001', 'ZHWUC1ZF5FLA00001', 'ZHWUA7ZX5NLA00001', 'ZA9DE21A0YLA12345', 'ZA9RU37P7RLA12345',
                'ZA9EE21A0XLA12345')
        license_ = self.buy()
        license_.vin_slots = len(cars)
        db.session.commit()
        self.api('/activate', license_)
        for vin in cars:
            self.assertIn(vin, self.lease(self.api('/vins', license_, vin=vin))['vins'])
        self.assertEqual(len(license_.vins), len(cars))

    def test_vins(self):
        license_ = self.buy()
        self.api('/activate', license_)
        for bad in ('', 'ZPBUA1ZL9KLA00001', 'ZHWDE21A82LA12345', 'ZHWBU16S24LA0000', 'WAUZZZ8E04A000001', VIN[:-1],
                    VIN + '1', 'ZHWGU22T07LA0000O'):
            self.refused(self.api('/vins', license_, vin=bad), 422, 'bad_vin')
        self.assertEqual(self.lease(self.api('/vins', license_, vin=VIN.lower()))['vins'], [VIN])
        self.assertEqual(self.lease(self.api('/vins', license_, vin=VIN))['vins'], [VIN])
        self.refused(self.api('/vins', license_, vin=VIN2), 402, 'no_vin_slot')
        license_.vin_slots = 2
        db.session.commit()
        self.assertEqual(self.lease(self.api('/vins', license_, vin=VIN2, typed=True))['vins'], [VIN, VIN2])
        license_.vin_slots = 1  # the second one's payment was returned
        db.session.commit()
        self.assertEqual(self.lease(self.api('/refresh', license_))['vins'], [VIN])
        self.refused(self.api('/vins', license_, vin=VIN2), 402, 'no_vin_slot')

    def test_computers(self):
        license_ = self.buy()
        for letter in 'abc':
            self.lease(self.api('/activate', license_, device=letter * 64))
        self.refused(self.api('/activate', license_, device='d' * 64), 409, 'device_limit')
        self.assertEqual(self.api('/deactivate', license_, device='a' * 64).get_json(), {'ok': True})
        self.refused(self.api('/refresh', license_, device='a' * 64), 403, 'not_activated')
        self.lease(self.api('/activate', license_, device='d' * 64))
        device = next(d for d in license_.active_devices if d.device_id == 'b' * 64)
        other = self.app.test_client()
        self.sign_up('other@example.com', other)
        self.assertEqual(other.post(f'/software/computers/{device.id}/release').status_code, 404)
        self.client.post(f'/software/computers/{device.id}/release')
        self.refused(self.api('/refresh', license_, device='b' * 64), 403, 'not_activated')

    def test_a_vin_can_be_entered_on_the_website(self):
        license_ = self.buy()
        self.client.post('/software/vins', data={'vin': VIN})
        db.session.refresh(license_)
        self.assertEqual(license_.usable_vins, [VIN])
        self.client.post('/software/vins', data={'vin': VIN2})
        db.session.refresh(license_)
        self.assertEqual(license_.usable_vins, [VIN])

    def test_the_rate_limit_is_an_answer_the_app_understands(self):
        license_ = self.buy()
        with patch('app.software_routes.rate_limit_exceeded', return_value=True):
            self.refused(self.api('/activate', license_), 429, 'rate_limited')

    def test_the_key_to_our_program_goes_to_a_license_with_a_car_it_fits(self):
        key, lp = software.b64u(b'k' * 32), 'ZHWGU54T49LA00000'
        self.app.config['SOFTWARE_PROGRAM_KEYS'] = f' MSHAN101:{key} , SHORT:abc,,nonsense'
        license_ = self.buy()
        license_.vin_slots = 3
        db.session.commit()
        self.assertEqual(self.api('/activate', license_).get_json()['programs'], {})  # no car yet
        for vin in (lp, 'ZHWBU37S19LA00001'):  # cars it does not fit
            self.assertEqual(self.api('/vins', license_, vin=vin).get_json()['programs'], {})
        for answer in (self.api('/vins', license_, vin=VIN), self.api('/refresh', license_),
                       self.api('/activate', license_)):
            self.assertEqual(answer.get_json()['programs'], {'MSHAN101': key})
            self.assertNotIn('programs', self.lease(answer))
        self.assertNotIn(key, self.client.get('/software/account').get_data(as_text=True))

        self.assertNotIn(key, self.api('/refresh', license_, device='b' * 64).get_data(as_text=True))
        license_.vin_slots = 2  # the payment for the car was returned
        db.session.commit()
        self.assertEqual(self.api('/refresh', license_).get_json()['programs'], {})
        license_.vin_slots, license_.status = 3, SoftwareLicense.REVOKED
        db.session.commit()
        answer = self.api('/refresh', license_)
        self.refused(answer, 403, 'revoked')
        self.assertNotIn(key, answer.get_data(as_text=True))

    def test_without_the_programs_key_everything_else_works(self):
        license_ = self.buy()
        self.api('/activate', license_)
        for setting in ('', 'MSHAN101', 'MSHAN101:', 'MSHAN101:abc', ':', '\u00e9:\u00e9'):
            self.app.config['SOFTWARE_PROGRAM_KEYS'] = setting
            answer = self.api('/vins', license_, vin=VIN)
            self.assertEqual(self.lease(answer)['vins'], [VIN])
            self.assertEqual(answer.get_json()['programs'], {})
            self.assertTrue(any('SOFTWARE_PROGRAM_KEYS' in line for line in software.software_ready()))
        self.app.config['SOFTWARE_PROGRAM_KEYS'] = 'MSHAN101:' + software.b64u(b'k' * 32)
        self.assertFalse(any('SOFTWARE_PROGRAM_KEYS' in line for line in software.software_ready()))

    def test_without_a_signing_key_nothing_is_activated(self):
        license_ = self.buy()
        self.app.config['SOFTWARE_LEASE_PRIVATE_KEY'] = ''
        self.refused(self.api('/activate', license_), 503, 'unavailable')


class ManyAtOnceTests(unittest.TestCase):
    def test_the_computer_limit_holds_for_requests_at_the_same_moment(self):
        """On a database file, as in production: SQLite has no SELECT ... FOR UPDATE."""
        with TemporaryDirectory() as folder:
            config = type('FileConfig', (TestingConfig,), {
                'SQLALCHEMY_DATABASE_URI': f'sqlite:///{folder}/site.db',
                'UPLOAD_FOLDER': f'{folder}/public', 'PRIVATE_UPLOAD_FOLDER': f'{folder}/private',
                'SOFTWARE_LEASE_PRIVATE_KEY': software.b64u(LEASE_SEED)})
            app = create_app(config)
            with app.app_context():
                db.create_all()
                customer = SoftwareCustomer(email='a@example.com', name='A', password_hash='x')
                db.session.add(customer)
                key = software.create_license(customer).key
                db.session.commit()
            start, codes = threading.Barrier(12), []

            def activate(number):
                start.wait()
                answer = app.test_client().post('/api/software/v1/activate', json={
                    'key': key, 'device_id': f'{number:064x}'})
                codes.append(answer.status_code)

            with patch('app.software_routes.rate_limit_exceeded', return_value=False):
                threads = [threading.Thread(target=activate, args=(number,)) for number in range(12)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join()
            with app.app_context():
                active = len(SoftwareLicense.query.one().active_devices)
                db.engine.dispose()
            self.assertEqual((active, codes.count(200)), (3, 3), codes)


    def test_a_free_key_goes_to_one_of_those_who_enter_it_at_the_same_moment(self):
        with TemporaryDirectory() as folder:
            config = type('FileConfig', (TestingConfig,), {
                'SQLALCHEMY_DATABASE_URI': f'sqlite:///{folder}/site.db',
                'UPLOAD_FOLDER': f'{folder}/public', 'PRIVATE_UPLOAD_FOLDER': f'{folder}/private'})
            app = create_app(config)
            with app.app_context():
                db.create_all()
                people = [SoftwareCustomer(email=f'{n}@example.com', name='A', password_hash='x') for n in range(8)]
                db.session.add_all(people)
                key = software.create_free_licenses(1)[0].key
                db.session.commit()
                numbers = [person.id for person in people]
            start, results = threading.Barrier(len(numbers)), []

            def claim(number):
                with app.app_context():
                    customer = db.session.get(SoftwareCustomer, number)
                    start.wait()
                    try:
                        software.claim_license(customer, key)
                        results.append('yes')
                    except software.SoftwareError as exc:
                        results.append(exc.code)

            threads = [threading.Thread(target=claim, args=(number,)) for number in numbers]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            with app.app_context():
                self.assertIn(SoftwareLicense.query.one().customer_id, numbers)
                db.engine.dispose()
            self.assertEqual(sorted(results), ['claimed'] * 7 + ['yes'])


class ReleaseTests(SoftwareTestCase):
    def publish(self, version='0.2.0', content=b'new app', platform='macos-arm64', token=TOKEN, seed=RELEASE_SEED,
                sent=None, **fields):
        manifest = json.dumps({
            'v': 1, 'version': version, 'platform': platform, 'file': f'LamboDiag-{version}-{platform}.zip',
            'size': len(content), 'sha256': hashlib.sha256(content).hexdigest(), 'released': '2026-12-13'} | fields)
        signature = Ed25519PrivateKey.from_private_bytes(seed).sign(b'lambodiag-release-v1.' + manifest.encode())
        return self.client.post('/api/software/v1/releases', headers={'Authorization': f'Bearer {token}'}, data={
            'manifest': manifest, 'signature': software.b64u(signature), 'notes': 'Faster',
            'file': (io.BytesIO(content if sent is None else sent), 'x.zip')})

    def test_publishing(self):
        self.assertEqual(self.publish().status_code, 201)
        self.assertEqual(self.publish().status_code, 200)
        self.assertEqual(self.publish(content=b'other').status_code, 409)
        self.assertEqual(SoftwareRelease.query.count(), 1)

    def test_publishing_is_refused(self):
        self.assertEqual(self.publish(token='wrong').status_code, 401)
        self.assertEqual(self.publish(seed=LEASE_SEED).status_code, 400)
        self.assertEqual(self.publish(sent=b'changed').status_code, 400)
        self.assertEqual(self.publish(sent=b'new app and more').status_code, 400)
        self.assertEqual(self.publish(file='../../evil.zip').status_code, 400)
        self.assertEqual(self.publish(platform='amiga').status_code, 400)
        self.app.config['SOFTWARE_RELEASE_TOKEN'] = ''
        self.assertEqual(self.publish(token='').status_code, 401)
        self.assertEqual(SoftwareRelease.query.count(), 0)
        self.assertEqual(os.listdir(self.app.config['SOFTWARE_RELEASES_DIR']), [])

    def test_updates_and_downloads(self):
        license_ = self.buy()
        self.api('/activate', license_)
        self.assertEqual(self.api('/update', license_, version='0.1.0').get_json(), {'update': None})
        self.publish('0.9.0', b'nine')
        self.publish('0.10.0', b'ten')
        update = self.api('/update', license_, version='0.9.0').get_json()['update']
        self.assertEqual(json.loads(update['manifest'])['version'], '0.10.0')
        Ed25519PublicKey.from_public_bytes(software.b64u_decode(public(RELEASE_SEED))).verify(
            software.b64u_decode(update['signature']), b'lambodiag-release-v1.' + update['manifest'].encode())
        address = urlsplit(update['url'])
        self.assertEqual(address.netloc, 'cars.example')
        anyone = self.app.test_client()
        self.assertEqual(anyone.get(f'{address.path}?{address.query}').data, b'ten')
        self.assertEqual(anyone.get(f'{address.path}?{address.query}x').status_code, 403)
        self.assertEqual(self.api('/update', license_, version='0.10.0').get_json(), {'update': None})
        self.assertEqual(self.api('/update', license_, platform='linux-x64', version='0.1.0').get_json(), {'update': None})

    def test_downloads_are_for_paying_customers(self):
        license_ = self.buy()
        self.publish()
        release = SoftwareRelease.query.one()
        path = f'/software/download/{release.id}'
        self.assertEqual(self.client.get(path).data, b'new app')
        self.assertIn(release.sha256, self.client.get('/software/account').get_data(as_text=True))
        other = self.app.test_client()
        self.assertIn('/software/login', other.get(path).location)
        self.sign_up('other@example.com', other)
        self.assertIn('/software/account', other.get(path).location)
        release.withdrawn = True
        db.session.commit()
        self.assertEqual(self.client.get(path).status_code, 404)
        self.api('/activate', license_)
        self.assertEqual(self.api('/update', license_, version='0.1.0').get_json(), {'update': None})
        release.withdrawn, license_.paid_until = False, utcnow() - timedelta(days=1)
        db.session.commit()
        self.assertIn('/software/account', self.client.get(path).location)

    def test_old_files_are_removed(self):
        for number in range(5):
            self.publish(f'0.{number}.0', f'app {number}'.encode())
        self.assertEqual(len(os.listdir(self.app.config['SOFTWARE_RELEASES_DIR'])), 3)
        self.assertEqual(software.latest_release('macos-arm64').version, '0.4.0')


class AdminTests(SoftwareTestCase):
    def setUp(self):
        super().setUp()
        for name, role in (('boss', User.ROLE_ADMIN), ('seller', User.ROLE_SALESMAN)):
            user = User(username=name, role=role, profile_complete=True)
            user.set_password('admin-password-long')
            db.session.add(user)
        db.session.commit()
        self.staff = self.app.test_client()
        self.staff.post('/admin/login', data={'username': 'boss', 'password': 'admin-password-long'})

    def test_admin_can_grant_and_change_a_license(self):
        customer = self.sign_up()
        self.staff.post('/admin/software/grant', data={'email': 'owner@example.com'})
        db.session.refresh(customer)
        license_ = customer.license
        self.assertTrue(license_.is_valid and license_.is_permanent)
        path = f'/admin/software/{license_.id}'
        self.staff.post(path, data={'action': 'terms', 'paid_until': '2099-01-02', 'vin_slots': '4', 'note': 'ours'})
        self.staff.post(path, data={'action': 'add_vin', 'vin': VIN})
        db.session.refresh(license_)
        self.assertEqual((license_.paid_until.year, license_.vin_slots, license_.usable_vins), (2099, 4, [VIN]))
        self.staff.post(path, data={'action': 'terms', 'paid_until': 'soon', 'vin_slots': '1'})
        db.session.refresh(license_)
        self.assertEqual((license_.paid_until.year, license_.vin_slots), (2099, 4))
        self.staff.post(path, data={'action': 'terms', 'paid_until': '', 'vin_slots': '4'})
        db.session.refresh(license_)
        self.assertEqual(license_.paid_until, FOREVER)
        self.staff.post(path, data={'action': 'remove_vin', 'id': license_.vins[0].id})
        self.staff.post(path, data={'action': 'status'})
        db.session.refresh(license_)
        self.assertEqual((license_.vins, license_.is_valid), ([], False))
        self.assertEqual(self.staff.get(path).status_code, 200)
        self.assertIn('owner@example.com', self.staff.get('/admin/software?q=owner').get_data(as_text=True))

    def free_keys(self, count=3, note='Forum', staff=None):
        answer = (staff or self.staff).post('/admin/software/free-keys', data={'count': count, 'note': note})
        return answer, SoftwareLicense.query.order_by(SoftwareLicense.id).all()

    def claim(self, key, client=None, **data):
        page = (client or self.client).post(
            '/software/claim', data={'key': key, 'agree': '1', **data}, follow_redirects=True)
        db.session.expire_all()
        return page.get_data(as_text=True)

    def test_admin_makes_free_keys_to_copy(self):
        answer, keys = self.free_keys(3, '  Forum giveaway ')
        self.assertEqual((answer.status_code, len(keys), len({each.key for each in keys})), (302, 3, 3))
        for each in keys:
            self.assertRegex(each.key, r'^LAMBO(-[2-9A-HJ-NP-Z]{5}){4}$')
            self.assertEqual((each.note, each.vin_slots, each.customer), ('Forum giveaway', 1, None))
            self.assertTrue(each.is_valid and each.is_permanent and not each.is_used)
        self.assertEqual(len({each.free_batch for each in keys}), 1)
        page = BeautifulSoup(self.staff.get(answer.location).get_data(as_text=True), 'html.parser')
        self.assertEqual(page.find(id='free-list').text.split(), [each.key for each in keys])
        self.assertIn('Forum giveaway', page.find(id='free-keys').find('table').text)
        self.assertIsNone(BeautifulSoup(
            self.staff.get('/admin/software').get_data(as_text=True), 'html.parser').find(id='free-list'))
        self.free_keys(1, '')
        self.assertEqual(len({each.free_batch for each in SoftwareLicense.query.all()}), 2)

    def test_free_keys_have_a_limit(self):
        for count in ('0', '-1', str(software.FREE_KEYS_AT_ONCE + 1), '1000000', 'many', ''):
            self.assertEqual(self.free_keys(count)[1], [], count)
        self.assertEqual(len(self.free_keys(software.FREE_KEYS_AT_ONCE)[1]), software.FREE_KEYS_AT_ONCE)

    def test_only_an_admin_makes_free_keys(self):
        seller, customer = self.app.test_client(), self.app.test_client()
        for target in ('app.admin.requires_two_factor', 'app.two_factor.requires_two_factor'):
            each = patch(target, return_value=False)
            each.start()
            self.addCleanup(each.stop)
        seller.post('/admin/login', data={'username': 'seller', 'password': 'admin-password-long'})
        self.assertEqual(seller.get('/admin/dashboard').status_code, 200)
        self.sign_up(client=customer)
        for client, target in ((seller, '/admin/dashboard'), (customer, '/admin/login'),
                               (self.app.test_client(), '/admin/login')):
            answer, keys = self.free_keys(staff=client)
            self.assertIn(target, answer.location)
            self.assertEqual(keys, [])
        self.assertEqual(self.staff.get('/admin/software/free-keys').status_code, 405)

    def test_free_keys_need_the_forms_token(self):
        self.app.config['WTF_CSRF_ENABLED'] = True
        self.assertEqual(self.free_keys()[1], [])
        page = BeautifulSoup(self.staff.get('/admin/software').get_data(as_text=True), 'html.parser')
        token = page.find(id='free-keys').find('input', attrs={'name': 'csrf_token'})['value']
        self.staff.post('/admin/software/free-keys', data={'count': 2, 'csrf_token': token})
        self.assertEqual(SoftwareLicense.query.count(), 2)

    def test_free_keys_are_no_sale(self):
        self.buy()
        self.free_keys(2)
        self.assertEqual((SoftwareOrder.query.count(), len(self.stripe.sessions), SoftwareCustomer.query.count()), (1, 1, 1))
        page = self.staff.get('/admin/software').get_data(as_text=True)
        self.assertIn('3 valid, 2 of them free keys, $299.00 paid', page)

    def test_the_app_takes_a_free_key_like_a_paid_one(self):
        free = self.free_keys(1)[1][0]
        lease = self.lease(self.api('/activate', free))
        self.assertEqual((lease['vins'], lease['vin_slots'], lease['permanent']), ([], 1, True))
        self.assertEqual(self.lease(self.api('/vins', free, vin=VIN))['vins'], [VIN])
        self.refused(self.api('/vins', free, vin=VIN2), 402, 'no_vin_slot')
        for letter in 'bc':
            self.lease(self.api('/activate', free, device=letter * 64))
        self.refused(self.api('/activate', free, device='d' * 64), 409, 'device_limit')
        self.assertEqual(self.lease(self.api('/refresh', free))['vins'], [VIN])
        self.assertIn('In the app, no account yet', self.staff.get('/admin/software').get_data(as_text=True))

    def test_a_free_key_is_claimed_on_the_account_page(self):
        first, second = self.free_keys(2)[1]
        self.lease(self.api('/activate', first))  # already used in the app, which goes on
        customer = self.sign_up()
        self.assertIn('action="/software/claim"', self.client.get('/software/account').get_data(as_text=True))
        self.claim(first.key, agree='')
        self.assertIsNone(customer.license)
        self.assertIn('not known', self.claim('LAMBO-22222-22222-22222-22222'))
        page = self.claim(first.key.lower().replace('-', ' '))
        self.assertEqual(customer.license, first)
        self.assertIn(first.key, page)
        self.assertIn('Workshop', page)
        self.assertNotIn('action="/software/claim"', page)
        self.assertEqual(self.lease(self.api('/refresh', first))['license'], first.public_id)
        self.assertIn('already has a license', self.claim(second.key))
        self.assertIsNone(second.customer)
        other = self.app.test_client()
        thief = self.sign_up('other@example.com', other)
        self.assertIn('another account', self.claim(first.key, other))
        self.assertEqual((first.customer, thief.license), (customer, None))
        admin = self.staff.get(f'/admin/software?batch={first.free_batch}').get_data(as_text=True)
        self.assertEqual(
            BeautifulSoup(admin, 'html.parser').find(id='free-list').text.split(), [second.key])  # what is left
        self.assertIn('owner@example.com', admin)

    def test_a_paid_key_cannot_be_claimed(self):
        paid = self.buy()
        other = self.app.test_client()
        thief = self.sign_up('other@example.com', other)
        self.assertIn('another account', self.claim(paid.key, other))
        self.assertEqual((paid.customer.email, thief.license), ('owner@example.com', None))

    def test_a_free_key_can_be_withdrawn(self):
        free = self.free_keys(1)[1][0]
        path = f'/admin/software/{free.id}'
        self.assertIn('In no account yet', self.staff.get(path).get_data(as_text=True))
        self.api('/activate', free)
        self.staff.post(path, data={'action': 'status'})
        self.refused(self.api('/refresh', free), 403, 'revoked')
        self.refused(self.api('/activate', free, device='b' * 64), 403, 'revoked')
        customer = self.sign_up()
        self.assertIn('withdrawn', self.claim(free.key))
        self.assertIsNone(customer.license)
        self.assertIn('Withdrawn', self.staff.get('/admin/software').get_data(as_text=True))
        self.staff.post(path, data={'action': 'status'})
        self.claim(free.key)
        self.assertEqual(customer.license, free)

    def test_free_keys_are_found_by_key_and_note(self):
        forum = self.free_keys(1, 'Forum')[1][0]
        club = self.free_keys(1, 'Club')[1][1]
        for search in ('club', club.key[6:17].lower()):
            page = self.staff.get(f'/admin/software?q={search}').get_data(as_text=True)
            self.assertIn(club.key, page)
            self.assertNotIn(forum.key, page)

    def test_the_admin_page_says_what_is_not_set_up(self):
        page = self.staff.get('/admin/software').get_data(as_text=True)
        self.assertIn('STRIPE_SECRET_KEY', page)
        self.assertIn('RESEND_API_KEY', page)


class MigrationTests(unittest.TestCase):
    # From the time when a license was sold by the year.
    UNUSED = ('renews', 'grace_until', 'renewal_notice_for', 'expiry_notice_for')

    def test_valid_licenses_get_no_end_and_new_ones_still_fit(self):
        tables = importlib.import_module('migrations.versions.x8f9a0b1c2d3_add_software_licenses')
        once = importlib.import_module('migrations.versions.y9a0b1c2d3e4_license_paid_once')
        engine = sa.create_engine('sqlite://')
        with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
            tables.upgrade()
            licenses = SoftwareLicense.__table__
            for number, days in enumerate((300, -5), 1):
                connection.execute(licenses.insert().values(
                    key=f'K{number}', public_id=str(number), customer_id=number,
                    paid_until=utcnow() + timedelta(days=days)))
            once.upgrade()
            valid, ended = connection.execute(sa.select(licenses.c.paid_until).order_by(licenses.c.id)).scalars()
            self.assertEqual(valid, FOREVER)
            self.assertLess(ended, utcnow())

    def test_the_gallardo_post_is_published_once_and_keeps_later_edits(self):
        post, shorter = (importlib.import_module(f'migrations.versions.{name}') for name in (
            'z0b1c2d3e4f5_add_gallardo_clutch_post', 'a1c2d3e4f5b6_shorten_gallardo_clutch_post'))
        app = create_app(TestingConfig)

        def run():
            with db.engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
                post.upgrade()
                shorter.upgrade()
            db.session.expire_all()

        with app.app_context():
            db.create_all()
            run()
            found = BlogPost.query.one()
            self.assertEqual((found.title, found.content), (shorter.TITLE, shorter.CONTENT))
            self.assertLessEqual(len(found.seo_description), 160)
            page = app.test_client().get(f'/blog/{post.SLUG}').get_data(as_text=True)
            text = BeautifulSoup(page, 'html.parser').find(class_='blog-post-content')
            self.assertEqual({link['href'] for link in text.find_all('a')}, {'/software', '/contact'})
            found.title = 'Edited'
            db.session.commit()
            run()
            self.assertEqual([row.title for row in BlogPost.query.all()], ['Edited'])
            db.session.remove()
            db.drop_all()

    def test_free_keys_fit_beside_the_licenses_already_sold(self):
        tables, free = (importlib.import_module(f'migrations.versions.{name}') for name in (
            'x8f9a0b1c2d3_add_software_licenses', 'b2d3e4f5a6b7_add_free_license_keys'))
        engine = sa.create_engine('sqlite://')
        with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
            tables.upgrade()
            licenses, vins = SoftwareLicense.__table__, db.metadata.tables['software_license_vins']
            row = {'key': 'K1', 'public_id': '1', 'customer_id': 1, 'status': 'active', 'paid_until': FOREVER,
                   'vin_slots': 2, 'stripe_subscription_id': 'sub_1', 'note': 'ours'}
            connection.execute(licenses.insert().values(row))
            connection.execute(vins.insert().values(license_id=1, vin=VIN))

            def kept():
                names = [licenses.c[name] for name in row]
                self.assertEqual(dict(connection.execute(sa.select(*names)).mappings().one()), row)
                self.assertEqual(connection.execute(sa.select(vins.c.license_id, vins.c.vin)).all(), [(1, VIN)])
                self.assertEqual(sa.inspect(connection).get_foreign_keys('software_license_vins')[0]['referred_table'],
                                 'software_licenses')

            free.upgrade()
            free.upgrade()  # on a database that already has it
            kept()
            for same in ('key', 'public_id', 'customer_id', 'stripe_subscription_id'):
                again = {'key': 'K2', 'public_id': '2', 'customer_id': 2, 'stripe_subscription_id': 'sub_2'}
                with self.assertRaises(sa.exc.IntegrityError, msg=same), connection.begin_nested():
                    connection.execute(licenses.insert().values(again | {same: row[same]}))
            for number in (2, 3):
                connection.execute(licenses.insert().values(key=f'K{number}', public_id=str(number), free_batch='b'))
            with self.assertRaises(RuntimeError):
                free.downgrade()
            connection.execute(licenses.delete().where(licenses.c.id > 1))
            free.downgrade()
            kept()
            columns = {column['name']: column['nullable'] for column in sa.inspect(connection).get_columns('software_licenses')}
            self.assertEqual((columns['customer_id'], 'free_batch' in columns), (False, False))

    # The license table as the live site had it: made before the migrations, so its unused column renews
    # had no default, and the model no longer sets it.
    LIVE_LICENSES = ("""CREATE TABLE software_licenses (
        id INTEGER NOT NULL, public_id VARCHAR(32) NOT NULL, "key" VARCHAR(40) NOT NULL, customer_id INTEGER,
        status VARCHAR(16) NOT NULL, paid_until DATETIME NOT NULL, vin_slots INTEGER NOT NULL,
        stripe_subscription_id VARCHAR(64), renews BOOLEAN NOT NULL, grace_until DATETIME,
        renewal_notice_for DATETIME, expiry_notice_for DATETIME, note VARCHAR(255), created_at DATETIME NOT NULL,
        free_batch VARCHAR(16), PRIMARY KEY (id), UNIQUE (public_id), UNIQUE (customer_id),
        UNIQUE (stripe_subscription_id))""", 'CREATE UNIQUE INDEX ix_software_licenses_key ON software_licenses ("key")', """
        CREATE TABLE software_license_vins (
        id INTEGER NOT NULL, license_id INTEGER NOT NULL, vin VARCHAR(17) NOT NULL, typed BOOLEAN NOT NULL,
        added_at DATETIME NOT NULL, PRIMARY KEY (id), CONSTRAINT uq_software_license_vin UNIQUE (license_id, vin),
        FOREIGN KEY(license_id) REFERENCES software_licenses (id) ON DELETE CASCADE)""")

    def test_a_license_can_be_made_on_the_live_table(self):
        """Every new license failed on the column renews: a payment, a free key, the admin page."""
        step = importlib.import_module('migrations.versions.6308042502d3_license_old_columns_default')
        engine = sa.create_engine('sqlite://')
        model = db.metadata.tables['software_licenses']
        row = {'public_id': 'p1', 'key': 'LAMBO-1', 'status': 'active', 'paid_until': FOREVER, 'vin_slots': 1,
               'created_at': utcnow()}
        with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
            for statement in self.LIVE_LICENSES:
                connection.execute(sa.text(statement))
            with self.assertRaises(sa.exc.IntegrityError):  # as the live site was
                with connection.begin_nested():
                    connection.execute(model.insert().values(**row))
            connection.execute(sa.text(  # the license sold before
                "INSERT INTO software_licenses VALUES (7, 'p0', 'LAMBO-0', 1, 'active', '2099-12-31', 1, NULL, 0, "
                "NULL, NULL, NULL, NULL, '2026-12-14', NULL)"))
            connection.execute(sa.text("INSERT INTO software_license_vins VALUES (1, 7, 'ZHWGU00000LA00000', 1, '2026-12-14')"))
            step.upgrade()
            connection.execute(model.insert().values(**row))
            for clash in ({'key': 'LAMBO-2'}, {'public_id': 'p2'}):  # still unique: the public id, the key
                with self.assertRaises(sa.exc.IntegrityError), connection.begin_nested():
                    connection.execute(model.insert().values(**{**row, **clash}))
            step.upgrade()  # once more changes nothing
            self.assertEqual(connection.execute(sa.text('SELECT id, renews FROM software_licenses ORDER BY id')).all(),
                             [(7, 0), (8, 0)])
            self.assertEqual(connection.execute(sa.text('SELECT license_id FROM software_license_vins')).all(), [(7,)])
            self.assertIn('ix_software_licenses_key', {index['name'] for index in sa.inspect(connection).get_indexes(
                'software_licenses')})

    def test_the_migration_makes_the_tables_of_the_models(self):
        migration = importlib.import_module('migrations.versions.x8f9a0b1c2d3_add_software_licenses')
        free = importlib.import_module('migrations.versions.b2d3e4f5a6b7_add_free_license_keys')
        discounts = importlib.import_module('migrations.versions.c3e4f5a6b7d8_add_software_discount_codes')
        opt_out = importlib.import_module('migrations.versions.f7a8b9c0d1e3_add_software_email_opt_out')
        engine = sa.create_engine('sqlite://')
        with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            free.upgrade()
            discounts.upgrade()
            opt_out.upgrade()
            inspector = sa.inspect(connection)
            names = [name for name in inspector.get_table_names() if name.startswith('software_')]
            self.assertEqual(len(names), 7)
            for name in names:
                model = db.metadata.tables[name]
                found = {column['name']: column['nullable'] for column in inspector.get_columns(name)
                         if column['name'] not in self.UNUSED}
                self.assertEqual(found, {column.name: column.nullable for column in model.columns}, name)
                wanted = {index.name for index in model.indexes}
                self.assertEqual({index['name'] for index in inspector.get_indexes(name)}, wanted, name)
            migration.upgrade()  # on a database that create_all() has already filled
            discounts.upgrade()
            opt_out.upgrade()
            opt_out.downgrade()
            discounts.downgrade()
            migration.downgrade()

    def test_discount_codes_leave_the_orders_as_they_are(self):
        tables, discounts = (importlib.import_module(f'migrations.versions.{name}') for name in (
            'x8f9a0b1c2d3_add_software_licenses', 'c3e4f5a6b7d8_add_software_discount_codes'))
        engine = sa.create_engine('sqlite://')
        with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
            tables.upgrade()
            orders = "SELECT sql FROM sqlite_master WHERE name = 'software_orders'"
            before = connection.execute(sa.text(orders)).scalar()
            connection.execute(sa.text(
                "INSERT INTO software_orders (id, customer_id, kind, amount_cents, status, stripe_session_id, created_at) "
                "VALUES (4, 1, 'license', 9900, 'paid', 'cs_1', '2026-12-16')"))
            discounts.upgrade()
            discounts.upgrade()  # once more changes nothing
            after = connection.execute(sa.text(orders)).scalar()
            self.assertEqual(after.replace(', discount_code_id INTEGER', ''), before)  # added to, not copied
            self.assertEqual(connection.execute(sa.text(
                'SELECT id, amount_cents, status, discount_code_id FROM software_orders')).all(), [(4, 9900, 'paid', None)])


def stripe_with_products(names):
    """The real gateway with Stripe's own objects and errors, but no network. names: product id -> name."""
    from unittest.mock import MagicMock
    import stripe
    gateway = software_billing.Stripe('sk_test_' + 'x' * 24)
    gateway.client = MagicMock()
    products = gateway.client.v1.products

    def retrieve(product_id):
        if product_id not in names:
            raise stripe.InvalidRequestError(
                f'No such product: {product_id}', 'id', code='resource_missing', http_status=404)
        return stripe.StripeObject.construct_from(
            {'id': product_id, 'object': 'product', 'name': names[product_id]}, None)

    products.retrieve.side_effect = retrieve
    return gateway, products


def products_not_writable():
    """What Stripe answers a restricted key that may read products but not change them."""
    import stripe
    return stripe.PermissionError(
        'The provided key does not have the required permissions for this endpoint.', http_status=403)


class StripeProductNameTests(unittest.TestCase):
    """The product's name in Stripe follows ours, so checkout and receipts say "one VIN"."""

    def test_a_missing_product_is_made(self):
        stripe, products = stripe_with_products({})
        stripe.ensure_product('p', 'LamboDiag license, one VIN')
        products.create.assert_called_once_with({'id': 'p', 'name': 'LamboDiag license, one VIN'})
        products.update.assert_not_called()

    def test_an_old_name_is_brought_up_to_date_once(self):
        stripe, products = stripe_with_products({'p': 'LamboDiag license, one Gallardo VIN'})
        for _ in range(2):
            stripe.ensure_product('p', 'LamboDiag license, one VIN')
        products.update.assert_called_once_with('p', {'name': 'LamboDiag license, one VIN'})

    def test_the_same_name_is_left_alone(self):
        stripe, products = stripe_with_products({'p': 'LamboDiag license, one VIN'})
        stripe.ensure_product('p', 'LamboDiag license, one VIN')
        products.update.assert_not_called()
        products.create.assert_not_called()


class ProductNameRefusedTests(SoftwareTestCase):
    """Stripe may refuse to rename a product. The payment page opens all the same."""

    def setUp(self):
        super().setUp()
        gateway, self.products = stripe_with_products({
            'lambodiag_license_once': 'LamboDiag license, one Gallardo VIN',
            'lambodiag_extra_vin': 'LamboDiag, one more Gallardo VIN'})
        self.products.update.side_effect = products_not_writable()
        self.stripe.ensure_product = gateway.ensure_product

    def opens(self, kind, **data):
        answer, order = self.checkout(kind, **data)
        self.assertEqual((answer.status_code, answer.location), (303, 'https://checkout.stripe.com/pay'))
        self.assertEqual((order.kind, order.status), (kind, SoftwareOrder.PENDING))
        return order

    def renames(self, logs):
        failed = [line for line in logs.output if 'checkout failed' in line]
        self.assertEqual(failed, [])
        return [line for line in logs.output if 'keeps its old name' in line]

    def test_a_license_opens_when_its_name_cannot_change(self):
        self.sign_up()
        with self.assertLogs(self.app.logger, 'WARNING') as logs:
            order = self.opens('license')
        self.products.update.assert_called_once_with(
            'lambodiag_license_once', {'name': 'LamboDiag license, one VIN'})
        self.assertEqual(len(self.renames(logs)), 1)
        self.stripe.pay(order.stripe_session_id)
        self.client.get(f'/software/checkout/done?session_id={order.stripe_session_id}')
        self.assertTrue(SoftwareCustomer.query.one().license.is_valid)

    def test_an_extra_vin_opens_when_its_name_cannot_change(self):
        license_ = self.buy()
        self.products.update.reset_mock()
        with self.assertLogs(self.app.logger, 'WARNING') as logs:
            order = self.opens('vin')
            self.assertEqual(order.amount_cents, 9900)
            self.opens('vin', quantity='2')  # asked once: the second checkout goes straight on
        self.products.update.assert_called_once_with('lambodiag_extra_vin', {'name': 'LamboDiag, one more VIN'})
        self.assertEqual(len(self.renames(logs)), 1)
        order = SoftwareOrder.query.order_by(SoftwareOrder.id.desc()).first()
        self.stripe.pay(order.stripe_session_id)
        self.webhook('checkout.session.completed', {'id': order.stripe_session_id})
        db.session.refresh(license_)
        self.assertEqual(license_.vin_slots, 3)



class AccountMailTestCase(SoftwareTestCase):
    """An email that staff send to LamboDiag accounts from an admin page. None of them leaves the test."""
    MODULE = PAGE = ''

    def setUp(self):
        super().setUp()
        boss = User(username='boss', role=User.ROLE_ADMIN, profile_complete=True)
        boss.set_password('admin-password-long')
        db.session.add(boss)
        db.session.commit()
        self.staff = self.app.test_client()
        self.staff.post('/admin/login', data={'username': 'boss', 'password': 'admin-password-long'})
        self.mailing = importlib.import_module(self.MODULE)
        self.sent = []
        self.refuse = set()
        for each in (patch(f'{self.MODULE}.deliver_email', side_effect=self._deliver),
                     patch(f'{self.MODULE}.mail_ready', return_value=True),
                     patch(f'{self.MODULE}.PAUSE', 0)):
            each.start()
            self.addCleanup(each.stop)

    def _deliver(self, message):
        if message['To'] in self.refuse:
            raise OSError('refused')
        self.sent.append(message)

    def account(self, email, verified=True, licensed=False):
        customer = SoftwareCustomer(email=email, name=email.split('@')[0].title())
        customer.set_password('long password 1')
        customer.email_verified_at = utcnow() if verified else None
        db.session.add(customer)
        if licensed:
            software.create_license(customer)
        db.session.commit()
        return customer

    def open(self):
        return self.staff.get(self.PAGE).get_data(as_text=True)

    def press(self, **data):
        return self.staff.post(self.PAGE, data=data, follow_redirects=True).get_data(as_text=True)


class OfferEmailTests(AccountMailTestCase):
    """The one email with a $199 code, to accounts that have no license. The regular price stays $299."""
    MODULE, PAGE = 'app.software_mailing', '/admin/software/offer-email'
    NOW = (2026, 12, 28, 12)  # a Monday

    def at(self, eastern):
        """The site, this email and its codes all see this moment in North Carolina."""
        moment = DealTests.at(eastern)
        moment.patches.append(patch('app.software_mailing.utcnow', return_value=moment.patches[0].kwargs['return_value']))
        return moment

    def code(self, email):
        return SoftwareDiscountCode.query.filter_by(email=email).one()

    def test_the_button_is_on_the_licenses_page(self):
        page = BeautifulSoup(self.staff.get('/admin/software').get_data(as_text=True), 'html.parser')
        button = page.select_one('a.btn[href="/admin/software/offer-email"]')
        self.assertEqual(button.text, 'Email a $199 code to accounts without a license')

    def test_it_goes_once_to_each_account_without_a_license(self):
        from app.models import OutreachContact
        self.account('first@example.com')
        self.account('unconfirmed@example.com', verified=False)
        self.account('buyer@example.com', licensed=True)
        self.account('Quiet@Example.com')
        self.account('second@example.com')
        paying = self.account('paying@example.com')
        db.session.add_all([
            OutreachContact(name='Quiet', email='quiet@example.com', email_opted_out_at=utcnow(),
                            unsubscribe_token='t' * 32),
            SoftwareOrder(customer_id=paying.id, kind=SoftwareOrder.LICENSE, status=SoftwareOrder.PROCESSING)])
        db.session.commit()
        page = self.open()
        self.assertIn('2 accounts still to get it', page)
        self.assertIn('Send to all 2', page)
        self.assertNotIn('buyer@example.com', page)
        self.assertEqual(SoftwareDiscountCode.query.count(), 0)  # looking makes no codes
        self.assertIn('Sent to 2 accounts. Everyone has it now.', self.press())
        self.press()
        self.assertEqual([each['To'] for each in self.sent], ['first@example.com', 'second@example.com'])
        self.assertEqual(SoftwareDiscountCode.query.count(), 2)
        self.account('later@example.com')
        self.assertIn('Sent to 1 account. Everyone has it now.', self.press())

    def test_the_email_says_what_the_code_does(self):
        self.account('first@example.com')
        with self.at(self.NOW):
            self.press()
        message, code = self.sent[0], self.code('first@example.com')
        text = message.get_content()
        self.assertEqual((code.price_cents, code.max_uses), (19900, 1))
        self.assertEqual(code.ends_at, datetime(2027, 1, 1, 4, 59))  # 11:59 PM on December 31 in North Carolina
        self.assertEqual(message['Subject'], 'Your $199 LamboDiag code expires Thursday night')
        self.assertEqual(message['Reply-To'], self.app.config['BUSINESS_EMAIL'])
        for words in ('Hello First,', "We're taking $100 off", 'LamboDiag for $199 instead of $299\n',
                      f'Your code: {code.code}\n', 'Expires: Thursday, December 31 at 11:59 PM Eastern\n',
                      'https://cars.example/software/account\n', 'https://cars.example/software#sw-models\n',
                      'Unsubscribe here: https://cars.example/software/unsubscribe/', '360 Wilson Rd, Sanford, NC 27332', 'Marshall Auto, LLC'):
            self.assertIn(words, text)
        self.assertIn('id="sw-models"', self.client.get('/software').get_data(as_text=True))

    def test_the_code_works_in_that_account_until_the_minute_in_the_email(self):
        with self.at(self.NOW):
            customer, other = self.account('first@example.com'), self.account('other@example.com')
            self.press()
            code = self.code('first@example.com').code
            self.assertEqual(software_billing.discount_for(customer, code).price_cents, 19900)
            self.assertEqual(software_billing.license_price(), (29900, None))
            with self.assertRaisesRegex(software_billing.DiscountError, 'another email address'):
                software_billing.discount_for(other, code)
        with self.at((2026, 12, 31, 23, 58, 59)):
            software_billing.discount_for(customer, code)
        with self.at((2026, 12, 31, 23, 59)):
            with self.assertRaisesRegex(software_billing.DiscountError, 'no longer valid'):
                software_billing.discount_for(customer, code)

    def test_the_link_stops_offers_but_not_what_the_account_needs(self):
        from app.models import OutreachContact
        customer, other = self.account('first@example.com'), self.account('other@example.com')
        contact = OutreachContact(name='First', email='First@Example.com', unsubscribe_token='t' * 32)
        db.session.add(contact)
        db.session.commit()
        self.press()
        message = self.sent[0]
        link = re.search(r'Unsubscribe here: (\S+)', message.get_content()).group(1)
        self.assertEqual(message['List-Unsubscribe'], f'<{link}>')
        customer.set_password('another password 2')  # the link outlives it
        db.session.commit()
        page = self.client.get(urlsplit(link).path)
        self.assertEqual(page.headers['Referrer-Policy'], 'same-origin')
        self.assertIn('noindex', page.headers['X-Robots-Tag'])
        self.assertIn('>Unsubscribe</button>', page.get_data(as_text=True))
        self.assertIsNone(customer.email_opted_out_at)  # opening it alone changes nothing
        page = self.client.post(urlsplit(link).path, follow_redirects=True).get_data(as_text=True)
        self.assertIn('You are unsubscribed', page)
        db.session.expire_all()
        self.assertIsNotNone(customer.email_opted_out_at)
        self.assertFalse(contact.email_opt_in)
        self.assertTrue(contact.sms_opt_in)
        self.assertIsNone(other.email_opted_out_at)
        SiteSetting.query.delete()  # as if a new offer went out
        db.session.commit()
        self.assertEqual([each.email for each in self.mailing.recipients()], ['other@example.com'])
        self.assertIn('No license, wants no offers by email', self.staff.get('/admin/software').get_data(as_text=True))
        self.client.post('/software/forgot', data={'email': 'first@example.com'})
        self.assertEqual(self.mails[-1][0], 'first@example.com')

    def test_a_made_up_link_stops_nothing(self):
        customer = self.account('first@example.com')
        for token in ('1', software.make_token('download', customer.id), software.make_token('unsubscribe', 999)):
            page = self.client.post(f'/software/unsubscribe/{token}', follow_redirects=True).get_data(as_text=True)
            self.assertIn('This link is not valid', page)
        self.assertIsNone(customer.email_opted_out_at)

    def test_nothing_goes_while_the_license_costs_no_more_than_the_code(self):
        self.account('first@example.com')
        self.app.config['SOFTWARE_PRICE_CENTS'] = 19900
        self.assertIn('would save nobody anything', self.press())
        self.assertIn(' disabled>Send', self.open())
        self.assertEqual((self.sent, SoftwareDiscountCode.query.count()), ([], 0))

    def test_a_refused_address_is_tried_again_and_batches_follow_each_other(self):
        for name in ('a', 'b', 'c'):
            self.account(f'{name}@example.com')
        self.refuse = {'a@example.com'}
        with patch('app.software_mailing.BATCH', 2):
            with self.at(self.NOW):
                self.assertIn('Sent to 1 account. Not accepted for a@example.com. 2 still to go', self.press())
            first = self.code('a@example.com').code
            self.refuse = set()
            with self.at((2026, 12, 29, 12)):
                self.press()
        self.assertEqual(sorted(each['To'] for each in self.sent), ['a@example.com', 'b@example.com', 'c@example.com'])
        self.assertEqual(self.mailing.sent_ids(), {each.id for each in SoftwareCustomer.query})
        again = self.code('a@example.com')  # the same code, with the end its email gives
        self.assertEqual((again.code, again.ends_at), (first, datetime(2027, 1, 2, 4, 59)))

    def test_only_staff_can_send_it(self):
        self.account('first@example.com')
        answer = self.app.test_client().post('/admin/software/offer-email')
        self.assertIn('/admin/login', answer.location)
        self.assertEqual(self.sent, [])


class UpdateEmailTests(AccountMailTestCase):
    """The one email to everyone who has bought LamboDiag: version 0.8.0 is out."""
    MODULE, PAGE = 'app.software_update_mailing', '/admin/software/update-email'

    def buyer(self, email, status=SoftwareOrder.PAID, **more):
        customer = self.account(email, licensed=True, **more)
        db.session.add(SoftwareOrder(customer_id=customer.id, kind=SoftwareOrder.LICENSE, status=status))
        db.session.commit()
        return customer

    def release(self, *platforms, version='0.8.0'):
        for platform in platforms or software.PLATFORMS:
            release = SoftwareRelease(
                version=version, platform=platform, filename='x.zip', size=1,
                sha256=hashlib.sha256(f'{version} {platform}'.encode()).hexdigest(), manifest='{}', signature='', notes='')
            db.session.add(release)
            db.session.commit()
            software.release_path(release).write_bytes(b'x')

    def test_the_button_is_on_the_licenses_page(self):
        page = BeautifulSoup(self.staff.get('/admin/software').get_data(as_text=True), 'html.parser')
        self.assertEqual(page.select_one('a.btn[href="/admin/software/update-email"]').text, 'Update email')

    def test_it_goes_once_to_each_buyer_and_to_nobody_else(self):
        from app.models import OutreachContact
        self.release()
        self.buyer('first@example.com')
        self.buyer('second@example.com')
        back = self.buyer('bought-again@example.com', status=SoftwareOrder.REFUNDED)
        db.session.add(SoftwareOrder(customer_id=back.id, kind=SoftwareOrder.LICENSE, status=SoftwareOrder.PAID))
        for email, status in (('refunded@example.com', SoftwareOrder.REFUNDED), ('disputed@example.com', SoftwareOrder.DISPUTED),
                              ('bank@example.com', SoftwareOrder.PROCESSING)):
            self.buyer(email, status=status)
        self.buyer('withdrawn@example.com').license.status = SoftwareLicense.REVOKED
        self.buyer('over@example.com').license.paid_until = utcnow() - timedelta(days=1)
        self.buyer('unconfirmed@example.com', verified=False)
        self.buyer('quiet@example.com').email_opted_out_at = utcnow()
        self.buyer('List@Example.com')
        db.session.add(OutreachContact(name='List', email='list@example.com', email_opted_out_at=utcnow(),
                                       unsubscribe_token='t' * 32))
        self.account('no-license@example.com')
        courtesy = self.account('courtesy@example.com', licensed=True)  # and one who bought only another VIN for it
        db.session.add(SoftwareOrder(customer_id=courtesy.id, kind=SoftwareOrder.VIN, status=SoftwareOrder.PAID))
        free = self.account('free@example.com')
        software.claim_license(free, software.create_free_licenses(2)[0].key)
        db.session.commit()
        page = self.open()
        self.assertIn('3 buyers still to get it', page)
        self.assertIn('Send to all 3', page)
        # Free: the key in an account, the courtesy, and the three whose license stayed without a payment that counts.
        self.assertIn('Left out: 5 accounts with a free key or a license given without payment, and 2 buyers who want no email.', page)
        self.assertIn('Sent to 3 buyers. Everyone has it now.', self.press(to='buyers'))
        self.press(to='buyers')
        self.assertEqual([each['To'] for each in self.sent],
                         ['first@example.com', 'second@example.com', 'bought-again@example.com'])
        self.buyer('later@example.com')
        self.assertIn('Sent to 1 buyer. Everyone has it now.', self.press(to='buyers'))

    def test_it_says_the_same_as_text_and_as_html(self):
        self.release()
        self.buyer('first@example.com')
        self.press(to='buyers')
        message = self.sent[0]
        text, html = (message.get_body((kind,)).get_content() for kind in ('plain', 'html'))
        page = BeautifulSoup(html, 'html.parser')
        link = re.search(r'Unsubscribe here: (\S+)', text).group(1)
        self.assertEqual(message['List-Unsubscribe'], f'<{link}>')
        self.assertIn(link, [each['href'] for each in page.find_all('a')])
        self.assertEqual(message['Subject'], 'LamboDiag 0.8.0 is here: ECU tuning for the 2004–2008 Gallardo')
        self.assertEqual((message['Reply-To'], message['To']), (self.app.config['BUSINESS_EMAIL'], 'first@example.com'))

        def words(written):  # without addresses, the numbers of the steps and how the two set their marks
            written = re.sub(r'^\d\. ', '', re.sub(r'\(https://\S+\)', '', written.replace(link, '')), flags=re.M)
            return re.findall(r"\w+(?:['.–-]\w+)*", written.replace('’', "'"))

        self.assertEqual(words(page.body.get_text(' ', strip=True)[len('LamboDiag '):]), words(text))
        for said in ('Hello,\n', 'Live Tuning\n-----------\n\nChange the maps', '\n- Maps. Ignition, fuel',
                     '1. Open LamboDiag with the computer online.', '3. Open License and press Check again once.',
                     'account page (https://cars.example/software/account).\n', 'A wrong map can destroy an engine within seconds.',
                     '360 Wilson Rd, Sanford, NC 27332', 'Marshall Auto, LLC'):
            self.assertIn(said, text)
        self.assertNotRegex(text + page.get_text(), r'\]\(|\{|\}')
        places = {urlsplit(each['href']).path + '#' + urlsplit(each['href']).fragment for each in page.find_all('a')}
        self.assertLessEqual({'/software/account#', '/software#pictures-live-tuning'}, places)
        self.assertIn('id="pictures-live-tuning"', self.client.get('/software').get_data(as_text=True))

    def test_it_waits_for_the_version_on_every_system(self):
        self.buyer('first@example.com')
        self.release(version='0.7.2')
        self.release('windows-x64', 'macos-arm64', 'macos-x64')
        page = self.open()
        self.assertIn('does not have it yet for Linux (64-bit).', page)
        self.assertIn('class="btn btn-primary" disabled>Send to all 1<', page)
        self.assertIn('does not have it yet for Linux', self.press(to='buyers'))
        self.assertEqual(self.sent, [])
        self.release('linux-x64')
        self.assertIn('class="btn btn-primary">Send to all 1<', self.open())
        last = SoftwareRelease.query.filter_by(version='0.8.0', platform='windows-x64').one()
        last.withdrawn = True
        db.session.commit()
        self.assertIn('does not have it yet for Windows (64-bit).', self.press(to='buyers'))
        last.withdrawn = False
        db.session.commit()
        software.release_path(last).unlink()
        self.assertIn('does not have it yet for Windows (64-bit).', self.press(to='buyers'))
        self.assertEqual(self.sent, [])

    def test_it_goes_to_ourselves_first_and_counts_for_nobody(self):
        self.buyer('first@example.com')
        page = self.press(to='us')  # before the version is out
        self.assertIn(f"Sent to {self.app.config['BUSINESS_EMAIL']}.", page)
        self.assertIn('1 buyer still to get it', page)
        self.assertEqual([each['To'] for each in self.sent], [self.app.config['BUSINESS_EMAIL']])
        link = re.search(r'Unsubscribe here: (\S+)', self.sent[0].get_body(('plain',)).get_content()).group(1)
        answer = self.client.post(urlsplit(link).path, follow_redirects=True).get_data(as_text=True)
        self.assertIn('This link is not valid', answer)
        self.refuse = {self.app.config['BUSINESS_EMAIL']}
        self.assertIn('was not accepted: refused', self.press(to='us'))
        self.assertEqual(self.staff.post(self.PAGE, data={'to': 'everyone'}).status_code, 400)

    def test_a_run_that_breaks_off_goes_on_and_nobody_gets_it_twice(self):
        self.release()
        for name in ('a', 'b', 'c', 'd'):
            self.buyer(f'{name}@example.com')
        self.refuse = {'a@example.com'}
        with patch(f'{self.MODULE}.BATCH', 2):
            self.assertIn('Sent to 1 buyer. Not accepted for a@example.com. 3 still to go', self.press(to='buyers'))
        self.refuse = set()

        def stops(message):  # the process ends right after an email has gone
            self.sent.append(message)
            raise SystemExit

        with self.app.test_request_context(), patch(f'{self.MODULE}.deliver_email', side_effect=stops):
            with self.assertRaises(SystemExit):
                self.mailing.send_batch()
        self.assertIn('Sent to 2 buyers. Everyone has it now.', self.press(to='buyers'))
        self.assertEqual(sorted(each['To'] for each in self.sent), [f'{name}@example.com' for name in 'abcd'])

    def test_without_an_answer_it_may_have_gone_and_is_not_sent_again(self):
        self.release()
        self.buyer('first@example.com')
        for silence in (requests.ReadTimeout('no answer'), TimeoutError('no answer')):
            with self.subTest(silence), patch(f'{self.MODULE}.deliver_email', side_effect=silence) as deliver:
                SiteSetting.query.delete()
                db.session.commit()
                self.assertIn('Sent to 0 buyers. No answer for first@example.com: it may have gone, so it is not sent again.',
                              self.press(to='buyers'))
                self.press(to='buyers')
                self.assertEqual(deliver.call_count, 1)

    def test_the_page_shows_the_finished_email(self):
        page = BeautifulSoup(self.open(), 'html.parser')
        frame = page.find('iframe')
        self.assertTrue(frame.has_attr('sandbox') and not frame['sandbox'])  # its links lead nowhere there
        shown = BeautifulSoup(frame['srcdoc'], 'html.parser')
        self.assertIn('Live Tuning', [each.text for each in shown.find_all('h2')])
        self.assertIn('Unsubscribe here: (their link)', page.find('pre').text)
        self.assertIn('0 buyers still to get it', page.get_text())

    def test_only_staff_can_send_it(self):
        self.release()
        self.buyer('first@example.com')
        for to in ('us', 'buyers'):
            self.assertIn('/admin/login', self.app.test_client().post(self.PAGE, data={'to': to}).location)
        self.assertEqual(self.sent, [])


if __name__ == '__main__':
    unittest.main()
