"""Diagnostic software: accounts, checkout, renewals, refunds, leases, releases and the app's API."""
import base64
import hashlib
import hmac
import io
import json
import os
import re
import threading
import time
import unittest
from datetime import timedelta
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from flask import g

from app import create_app, db
from app import software, software_billing
from app.models import User, utcnow
from app.software_models import SoftwareCustomer, SoftwareLicense, SoftwareOrder, SoftwareRelease
from config import TestingConfig

LEASE_SEED, RELEASE_SEED = bytes(range(32)), bytes(range(32, 64))
TOKEN = 'release-token-' + 'x' * 32
DEVICE = 'a' * 64
VIN, VIN2 = 'ZHWGU22T07LA00001', 'ZHWGE11S14LA00002'
YEAR = 365 * 86400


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

    def set_renewal(self, subscription_id, renews):
        self.subscriptions[subscription_id]['cancel_at_period_end'] = not renews
        return self.subscriptions[subscription_id]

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

    def portal(self, customer_id, return_url):
        return {'url': 'https://billing.stripe.com/p'}

    # What a customer or the calendar does
    def _invoice(self, reason, status, amount=29900):
        invoice = {'id': self._new('in'), 'status': status, 'billing_reason': reason, 'amount_due': amount,
                   'amount_paid': amount if status == 'paid' else 0, 'hosted_invoice_url': 'https://invoice.stripe.com/i'}
        invoice['payments'] = {'data': [{'payment': {'payment_intent': 'pi_' + invoice['id']}}]}
        self.invoices[invoice['id']] = invoice
        return invoice

    def pay(self, session_id, *, money_arrives=True):
        session = self.sessions[session_id]
        params = session['params']
        session |= {'status': 'complete', 'payment_status': 'paid' if money_arrives else 'unpaid'}
        if params['mode'] == 'subscription':
            invoice = self._invoice('subscription_create', 'paid' if money_arrives else 'open')
            subscription = {
                'id': self._new('sub'), 'status': 'active', 'customer': params['customer'],
                'cancel_at_period_end': False, 'cancel_at': None, 'latest_invoice': invoice['id'],
                'items': {'data': [{'current_period_end': int(time.time()) + YEAR}]}}
            self.subscriptions[subscription['id']] = subscription
            session |= {'invoice': invoice['id'], 'subscription': subscription['id']}
        else:
            item = params['line_items'][0]
            session |= {'payment_intent': self._new('pi'),
                        'amount_total': item['price_data']['unit_amount'] * item['quantity']}
        return session

    def next_year(self, subscription_id, *, paid):
        """Stripe moves the dates on first, and charges afterwards."""
        subscription = self.subscriptions[subscription_id]
        subscription['items']['data'][0]['current_period_end'] += YEAR
        invoice = self._invoice('subscription_cycle', 'paid' if paid else 'open')
        subscription['latest_invoice'] = invoice['id']
        subscription['status'] = 'active' if paid else 'past_due'
        return {**invoice, 'parent': {'subscription_details': {'subscription': subscription_id}}}


class SoftwareTestCase(unittest.TestCase):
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
        self.assertIn('$299 a year', page)
        self.assertIn('$99', page)
        self.assertEqual(len(re.findall(r'-800\.webp\?v=\d+ 800w', page)), 13)
        self.assertLess(page.index('connect-800'), page.index('fault-codes-800'))
        self.assertIn('renews automatically each year', self.client.get('/software/terms').get_data(as_text=True))
        self.assertIn('href="/software"', self.client.get('/').get_data(as_text=True))
        self.assertIn('/software<', self.client.get('/sitemap.xml').get_data(as_text=True))

    def test_every_screenshot_exists(self):
        from app.software_routes import SCREENSHOTS
        for name in [name for name, _, _ in SCREENSHOTS] + ['hardware-plugs', 'hardware-jumper']:
            for width in (800, 1600):
                path = os.path.join(self.app.static_folder, 'images', 'software', f'{name}-{width}.webp')
                self.assertTrue(os.path.isfile(path), path)

    def test_account_pages_need_a_customer(self):
        for path in ('/software/account', '/software/download/1', '/software/checkout/done'):
            self.assertIn('/software/login', self.client.get(path).location, path)
        for path in ('/software/checkout', '/software/vins', '/software/renewal', '/software/billing',
                     '/software/computers/1/release', '/software/verify'):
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
        self.assertTrue(license_.is_valid and license_.renews)
        self.assertEqual(license_.vin_slots, 1)
        self.assertAlmostEqual((license_.paid_until - utcnow()).days, 364, delta=1)
        params = next(iter(self.stripe.sessions.values()))['params']
        self.assertEqual(params['line_items'][0]['price_data']['unit_amount'], 29900)
        self.assertEqual(params['line_items'][0]['price_data']['recurring'], {'interval': 'year'})
        self.assertIn(license_.key, self.mails[-1][2])
        page = self.client.get('/software/account').get_data(as_text=True)
        self.assertIn(license_.key, page)
        self.assertIn('Turn off renewal', page)

    def test_the_yearly_renewal_must_be_accepted(self):
        self.sign_up()
        self.client.post('/software/checkout', data={'kind': 'license'})
        self.assertEqual(self.stripe.sessions, {})

    def test_messages_that_come_twice_change_nothing(self):
        license_ = self.buy()
        order, mails = SoftwareOrder.query.one(), len(self.mails)
        paid_until = license_.paid_until
        session = self.stripe.sessions[order.stripe_session_id]
        invoice = self.stripe.invoices[session['invoice']] | {
            'parent': {'subscription_details': {'subscription': session['subscription']}}}
        for _ in range(2):
            self.assertEqual(self.webhook('checkout.session.completed', {'id': session['id']}).status_code, 200)
            self.assertEqual(self.webhook('invoice.paid', invoice).status_code, 200)
        db.session.refresh(license_)
        self.assertEqual((license_.paid_until, SoftwareOrder.query.count(), len(self.mails)), (paid_until, 1, mails))

    def test_stripes_message_is_enough_without_the_customer_coming_back(self):
        customer = self.sign_up()
        _, order = self.checkout()
        session = self.stripe.pay(order.stripe_session_id)
        self.webhook('invoice.paid', self.stripe.invoices[session['invoice']] | {
            'parent': {'subscription_details': {'subscription': session['subscription']}}})
        db.session.refresh(customer)
        self.assertTrue(customer.license.is_valid)
        self.webhook('checkout.session.completed', {'id': session['id']})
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
        self.stripe.invoices[session['invoice']] |= {'status': 'paid', 'amount_paid': 29900}
        self.webhook('checkout.session.async_payment_succeeded', {'id': session['id']})
        db.session.refresh(customer)
        self.assertTrue(customer.license.is_valid)

    def test_a_second_tab_cannot_pay_twice(self):
        self.sign_up()
        _, first = self.checkout()
        self.checkout()
        self.assertEqual(self.stripe.sessions[first.stripe_session_id]['status'], 'expired')
        self.assertEqual(first.status, 'expired')

    def test_two_payments_at_once_keep_one_year(self):
        license_ = self.buy()
        paid_until, subscription = license_.paid_until, license_.stripe_subscription_id
        session = self.stripe.create_session({'mode': 'subscription', 'customer': license_.customer.stripe_customer_id})
        double = self.stripe.pay(session['id'])
        self.webhook('customer.subscription.updated', {'id': double['subscription']})
        db.session.refresh(license_)
        self.assertEqual((license_.paid_until, license_.stripe_subscription_id), (paid_until, subscription))
        self.assertEqual(self.stripe.cancelled, [double['subscription']])
        self.assertIn('refund', self.mails[-1][1])
        self.webhook('charge.refunded', {'refunded': True, 'payment_intent': 'pi_' + double['invoice']})
        db.session.refresh(license_)
        self.assertTrue(license_.is_valid)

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

    def test_a_paid_renewal_adds_a_year(self):
        license_ = self.buy()
        before = license_.paid_until
        invoice = self.stripe.next_year(license_.stripe_subscription_id, paid=True)
        self.webhook('invoice.paid', invoice)
        db.session.refresh(license_)
        self.assertEqual((license_.paid_until - before).days, 365)
        self.assertEqual(SoftwareOrder.query.filter_by(kind='renewal', status='paid').count(), 1)

    def test_a_failed_renewal_expires_after_the_grace_days(self):
        license_ = self.buy()
        subscription, key = license_.stripe_subscription_id, license_.key
        software.register_vin(license_, VIN, typed=False)
        before = license_.paid_until
        failed = self.stripe.next_year(subscription, paid=False)
        with self.at(before + timedelta(hours=1)):
            self.webhook('invoice.payment_failed', failed)
            self.webhook('customer.subscription.updated', {'id': subscription})
            db.session.refresh(license_)
            self.assertEqual(license_.paid_until, before)  # Stripe's dates moved on, ours did not
            self.assertTrue(license_.is_valid and license_.in_grace)
            self.assertIn('did not go through', self.mails[-1][1])
            software_billing.process_licenses()
            self.assertEqual(self.stripe.cancelled, [])
        with self.at(before + timedelta(days=7, hours=1)):
            self.assertFalse(license_.is_valid)
            software_billing.process_licenses()
            self.assertEqual(self.stripe.cancelled, [subscription])
            self.assertIn('has expired', self.mails[-1][1])
            sent = len(self.mails)
            software_billing.process_licenses()
            self.assertEqual(len(self.mails), sent)
            # A new purchase brings the same license back.
            _, order = self.checkout()
            session = self.stripe.pay(order.stripe_session_id)
            self.stripe.subscriptions[session['subscription']]['items']['data'][0]['current_period_end'] += YEAR + 8 * 86400
            self.webhook('checkout.session.completed', {'id': session['id']})
            db.session.refresh(license_)
            self.assertTrue(license_.is_valid)
            self.assertEqual((license_.key, license_.usable_vins), (key, [VIN]))
            # The old subscription's last words do not end the new year.
            self.webhook('customer.subscription.deleted', {'id': subscription})
            db.session.refresh(license_)
            self.assertTrue(license_.is_valid and license_.renews)

    def test_a_late_payment_is_noticed_before_expiry(self):
        license_ = self.buy()
        before = license_.paid_until
        self.stripe.next_year(license_.stripe_subscription_id, paid=True)  # and no message reached us
        with self.at(before + timedelta(days=8)):
            software_billing.process_licenses()
            self.assertTrue(license_.is_valid)
            self.assertEqual(self.stripe.cancelled, [])

    def test_a_lapsed_subscription_is_stopped_before_a_new_purchase(self):
        license_ = self.buy()
        old = license_.stripe_subscription_id
        self.stripe.next_year(old, paid=False)
        with self.at(license_.paid_until + timedelta(days=9)):
            self.stripe.cancel_fails = True
            self.checkout()
            self.assertEqual(len(self.stripe.sessions), 1)  # rather no sale than two charges
            self.stripe.cancel_fails = False
            self.checkout()
            self.assertEqual((self.stripe.cancelled, len(self.stripe.sessions)), ([old], 2))

    def test_renewal_can_be_turned_off_and_on(self):
        license_ = self.buy()
        self.client.post('/software/renewal', data={'renews': '0'})
        db.session.refresh(license_)
        self.assertFalse(license_.renews)
        self.assertTrue(self.stripe.subscriptions[license_.stripe_subscription_id]['cancel_at_period_end'])
        with self.at(license_.paid_until + timedelta(minutes=1)):
            self.assertFalse(license_.is_valid)  # no grace when nothing was going to be charged
        self.client.post('/software/renewal', data={'renews': '1'})
        db.session.refresh(license_)
        self.assertTrue(license_.renews)

    def test_renewals_are_announced_once_and_in_time(self):
        license_ = self.buy()
        sent = len(self.mails)
        with self.at(license_.paid_until - timedelta(days=46)):
            software_billing.process_licenses()
            self.assertEqual(len(self.mails), sent)
        with self.at(license_.paid_until - timedelta(days=29)):
            software_billing.process_licenses()
            software_billing.process_licenses()
            self.assertEqual(len(self.mails), sent + 1)
        _, subject, body = self.mails[-1]
        self.assertIn(software.day(license_.paid_until), subject)
        self.assertIn('renew automatically unless you cancel', body)

    def test_a_refund_or_dispute_ends_the_license_for_good(self):
        for kind, subject in (('charge.refunded', {'refunded': True}), ('charge.dispute.created', {})):
            with self.subTest(kind):
                self.client = self.app.test_client()
                license_ = self.buy(f'{kind[7:10]}@example.com')
                subscription = license_.stripe_subscription_id
                intent = license_.customer.orders[0].stripe_payment_intent
                self.webhook(kind, subject | {'payment_intent': intent})
                db.session.refresh(license_)
                self.assertFalse(license_.is_valid)
                self.assertIn(subscription, self.stripe.cancelled)
                self.webhook('customer.subscription.deleted', {'id': subscription})
                db.session.refresh(license_)
                self.assertFalse(license_.is_valid)

    def test_a_bank_payment_that_fails_leaves_nothing_running(self):
        self.sign_up()
        _, order = self.checkout()
        session = self.stripe.pay(order.stripe_session_id, money_arrives=False)
        self.client.get(f'/software/checkout/done?session_id={session["id"]}')
        self.stripe.cancel_fails = True
        self.assertEqual(self.webhook('checkout.session.async_payment_failed', {'id': session['id']}).status_code, 500)
        self.stripe.cancel_fails = False
        self.assertEqual(self.webhook('checkout.session.async_payment_failed', {'id': session['id']}).status_code, 200)
        self.assertEqual(self.stripe.cancelled, [session['subscription']])
        self.assertEqual(self.stripe.invoices[session['invoice']]['status'], 'void')
        db.session.refresh(order)
        self.assertEqual(order.status, 'failed')
        self.checkout()
        self.assertEqual(len(self.stripe.sessions), 2)

    def test_a_bank_renewal_on_its_way_is_waited_for(self):
        license_ = self.buy()
        subscription, before = license_.stripe_subscription_id, license_.paid_until
        invoice = self.stripe.next_year(subscription, paid=False)
        intent = 'pi_' + invoice['id']
        self.stripe.intents[intent] = 'processing'
        with self.at(before + timedelta(days=6, hours=23, minutes=30)):
            software_billing.process_licenses()
        with self.at(before + timedelta(days=7, hours=2)):
            self.assertTrue(license_.is_valid)
            self.checkout()  # nothing to buy
            self.assertEqual((len(self.stripe.sessions), self.stripe.cancelled), (1, []))
        with self.at(before + timedelta(days=22)):  # but not for ever
            software_billing.process_licenses()
            self.assertEqual(self.stripe.cancelled, [subscription])
            self.assertFalse(license_.is_valid)

    def test_money_that_comes_after_a_new_purchase_is_reported_once(self):
        license_ = self.buy()
        old, before = license_.stripe_subscription_id, license_.paid_until
        invoice = self.stripe.next_year(old, paid=False)
        with self.at(before + timedelta(days=8)):
            software_billing.process_licenses()
            _, order = self.checkout()
            session = self.stripe.pay(order.stripe_session_id)
            self.stripe.subscriptions[session['subscription']]['items']['data'][0]['current_period_end'] += YEAR + 9 * 86400
            self.webhook('checkout.session.completed', {'id': session['id']})
            paid_until = license_.paid_until
            self.stripe.invoices[invoice['id']] |= {'status': 'paid', 'amount_paid': 29900}
            for _ in range(2):
                self.assertEqual(self.webhook('invoice.paid', invoice).status_code, 200)
            db.session.refresh(license_)
            self.assertEqual((license_.paid_until, license_.stripe_subscription_id), (paid_until, session['subscription']))
            self.assertEqual(sum('refund' in mail[1] for mail in self.mails), 1)

    def test_last_years_closing_message_is_no_double_payment(self):
        license_ = self.buy()
        old = license_.stripe_subscription_id
        self.client.post('/software/renewal', data={'renews': '0'})
        with self.at(license_.paid_until + timedelta(days=1)):
            self.stripe.subscriptions[old]['status'] = 'canceled'
            _, order = self.checkout()
            session = self.stripe.pay(order.stripe_session_id)
            self.stripe.subscriptions[session['subscription']]['items']['data'][0]['current_period_end'] += YEAR + 2 * 86400
            self.webhook('checkout.session.completed', {'id': session['id']})
            self.assertEqual(self.webhook('customer.subscription.deleted', {'id': old}).status_code, 200)
            self.assertFalse(any('refund' in mail[1] for mail in self.mails))
            db.session.refresh(license_)
            self.assertTrue(license_.is_valid and license_.renews)

    def test_a_refund_is_tried_again_until_the_subscription_is_stopped(self):
        license_ = self.buy()
        order, subscription = SoftwareOrder.query.one(), license_.stripe_subscription_id
        subject = {'refunded': True, 'payment_intent': order.stripe_payment_intent}
        self.stripe.cancel_fails = True
        self.assertEqual(self.webhook('charge.refunded', subject).status_code, 500)
        self.stripe.cancel_fails = False
        self.assertEqual(self.webhook('charge.refunded', subject).status_code, 200)
        self.assertEqual(self.stripe.cancelled, [subscription])
        self.client.get(f'/software/checkout/done?session_id={order.stripe_session_id}')
        self.webhook('customer.subscription.updated', {'id': subscription})
        db.session.refresh(license_)
        self.assertEqual((license_.is_valid, license_.renews, license_.stripe_subscription_id), (False, False, None))

    def test_disputes(self):
        license_ = self.buy()
        intent = SoftwareOrder.query.one().stripe_payment_intent
        self.webhook('charge.dispute.created', {'status': 'warning_needs_response', 'payment_intent': intent})
        db.session.refresh(license_)
        self.assertTrue(license_.is_valid)
        paid_until = license_.paid_until
        self.webhook('charge.dispute.created', {'status': 'needs_response', 'payment_intent': intent})
        db.session.refresh(license_)
        self.assertFalse(license_.is_valid)
        self.webhook('charge.dispute.closed', {'status': 'lost', 'payment_intent': intent})
        self.assertFalse(license_.is_valid)
        self.webhook('charge.dispute.closed', {'status': 'won', 'payment_intent': intent})
        db.session.refresh(license_)
        self.assertTrue(license_.is_valid and not license_.renews)
        self.assertAlmostEqual((license_.paid_until - paid_until).total_seconds(), 0, delta=60)

    def test_turning_renewal_off_in_the_grace_days_ends_it_there(self):
        license_ = self.buy()
        subscription = license_.stripe_subscription_id
        invoice = self.stripe.next_year(subscription, paid=False)
        with self.at(license_.paid_until + timedelta(days=2)):
            answer = self.client.post('/software/renewal', data={'renews': '0'}, follow_redirects=True)
            self.assertIn('has ended, and you will not be charged', answer.get_data(as_text=True))
            self.assertEqual(self.stripe.cancelled, [subscription])
            self.assertEqual(self.stripe.invoices[invoice['id']]['status'], 'void')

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


class ApiTests(SoftwareTestCase):
    def test_activation_gives_a_lease_the_app_accepts(self):
        license_ = self.buy()
        typed = license_.key.lower().replace('-', ' ')
        lease = self.lease(self.api('/activate', license_, key=typed))
        self.assertEqual(lease['device'], DEVICE)
        self.assertEqual((lease['vins'], lease['vin_slots'], lease['renews'], lease['v']), ([], 1, True, 1))
        self.assertAlmostEqual(lease['lease_until'] - lease['issued'], 14 * 86400, delta=5)
        self.assertGreater(lease['paid_until'], lease['lease_until'])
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
        license_.status, license_.renews = SoftwareLicense.ACTIVE, False
        license_.paid_until = utcnow() - timedelta(minutes=1)
        db.session.commit()
        for path in ('/activate', '/refresh', '/vins', '/update'):
            self.refused(self.api(path, license_), 402, 'expired')

    def test_a_lease_never_outlasts_the_license(self):
        license_ = self.buy()
        license_.renews, license_.paid_until = False, utcnow() + timedelta(days=2)
        db.session.commit()
        lease = self.lease(self.api('/activate', license_))
        self.assertEqual(lease['lease_until'], lease['paid_until'])

    def test_vins(self):
        license_ = self.buy()
        self.api('/activate', license_)
        for bad in ('', 'ZHWBU16S24LA00001', 'WAUZZZ8E04A000001', VIN[:-1], VIN + '1', 'ZHWGU22T07LA0000O',
                    'ZHWGU54T09LA00001'):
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
                key = software.create_license(customer, utcnow() + timedelta(days=9)).key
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
        release.withdrawn, license_.renews, license_.paid_until = False, False, utcnow() - timedelta(days=1)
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
        self.assertTrue(license_.is_valid and not license_.renews)
        path = f'/admin/software/{license_.id}'
        self.staff.post(path, data={'action': 'terms', 'paid_until': '2099-01-02', 'vin_slots': '4', 'note': 'ours'})
        self.staff.post(path, data={'action': 'add_vin', 'vin': VIN})
        db.session.refresh(license_)
        self.assertEqual((license_.paid_until.year, license_.vin_slots, license_.usable_vins), (2099, 4, [VIN]))
        self.staff.post(path, data={'action': 'remove_vin', 'id': license_.vins[0].id})
        self.staff.post(path, data={'action': 'status'})
        db.session.refresh(license_)
        self.assertEqual((license_.vins, license_.is_valid), ([], False))
        self.assertEqual(self.staff.get(path).status_code, 200)
        self.assertIn('owner@example.com', self.staff.get('/admin/software?q=owner').get_data(as_text=True))

    def test_the_admin_page_says_what_is_not_set_up(self):
        page = self.staff.get('/admin/software').get_data(as_text=True)
        self.assertIn('STRIPE_SECRET_KEY', page)
        self.assertIn('RESEND_API_KEY', page)


class MailTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app(type('MailConfig', (TestingConfig,), {
            'RESEND_API_KEY': 're_secret', 'MAIL_DEFAULT_SENDER': '', 'BUSINESS_EMAIL': 'sales@cars.example',
            'BUSINESS_NAME': 'Marshall Auto, LLC'}))

    def send(self, **answer):
        with self.app.app_context(), patch('app.software.requests.post', **answer) as post:
            return software.send_mail('a@example.com', 'Hello', ' Text '), post

    def test_resend_gets_the_message(self):
        from types import SimpleNamespace
        sent, post = self.send(return_value=SimpleNamespace(ok=True))
        self.assertTrue(sent)
        (address,), options = post.call_args
        self.assertEqual(address, 'https://api.resend.com/emails')
        self.assertEqual(options['headers'], {'Authorization': 'Bearer re_secret'})
        self.assertEqual(options['json']['from'], 'Marshall Auto LLC <sales@cars.example>')
        self.assertEqual((options['json']['to'], options['json']['subject']), (['a@example.com'], 'Hello'))
        self.assertTrue(options['json']['text'].startswith('Text\n'))

    def test_failures_are_reported_without_the_key(self):
        from types import SimpleNamespace
        import requests
        for answer in ({'return_value': SimpleNamespace(ok=False, status_code=403, text='domain is not verified')},
                       {'side_effect': requests.ConnectionError('re_secret')}):
            with self.assertLogs(self.app.logger, 'ERROR') as log:
                self.assertFalse(self.send(**answer)[0])
            self.assertNotIn('re_secret', ' '.join(log.output))


class MigrationTests(unittest.TestCase):
    def test_the_migration_makes_the_tables_of_the_models(self):
        import sqlalchemy as sa
        from alembic.migration import MigrationContext
        from alembic.operations import Operations
        import importlib
        migration = importlib.import_module('migrations.versions.x8f9a0b1c2d3_add_software_licenses')
        engine = sa.create_engine('sqlite://')
        with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            inspector = sa.inspect(connection)
            names = [name for name in inspector.get_table_names() if name.startswith('software_')]
            self.assertEqual(len(names), 6)
            for name in names:
                model = db.metadata.tables[name]
                found = {column['name']: column['nullable'] for column in inspector.get_columns(name)}
                self.assertEqual(found, {column.name: column.nullable for column in model.columns}, name)
                wanted = {index.name for index in model.indexes}
                self.assertEqual({index['name'] for index in inspector.get_indexes(name)}, wanted, name)
            migration.upgrade()  # on a database that create_all() has already filled
            migration.downgrade()


if __name__ == '__main__':
    unittest.main()
