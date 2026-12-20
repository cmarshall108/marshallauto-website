"""Payments for the diagnostic software, through Stripe.

The license and each extra VIN are single payments. Cards and bank details are entered on Stripe's
own pages and never reach this server.

Nothing is believed because a browser or a message says so: every event only names an object, which
is then read from Stripe again. That makes it harmless if events come twice, late or out of order.
"""
import calendar
import re
import secrets
from datetime import datetime, timedelta

import click
from flask import current_app
from sqlalchemy import and_, or_, update

from app import db
from app.models import utcnow
from app.software import (
    KEY_ALPHABET, create_license, send_license_mail, send_mail, site_link, test_key_refused,
)
from app.software_models import (
    FOREVER, SoftwareCustomer, SoftwareDiscountCode, SoftwareLicense, SoftwareOrder,
)
from app.utils import DEALERSHIP_TIMEZONE, to_dealership_time

PRODUCTS = {
    SoftwareOrder.LICENSE: ('lambodiag_license_once', 'LamboDiag license, one VIN'),
    SoftwareOrder.VIN: ('lambodiag_extra_vin', 'LamboDiag, one more VIN'),
}
# A new license costs less for two days. After that this can be deleted; the usual price is back by itself.
DEAL_PRICE_CENTS = 9900
DEAL_STARTS = datetime(2026, 12, 15, tzinfo=DEALERSHIP_TIMEZONE)
DEAL_ENDS = datetime(2026, 12, 17, tzinfo=DEALERSHIP_TIMEZONE)  # the first moment at the usual price
# How long a payment page at a code's price stays open at most, and keeps one use of the code for that customer.
DISCOUNT_HOLD = timedelta(hours=1)
LIVE = ('active', 'trialing', 'past_due', 'unpaid', 'incomplete', 'paused')


class BillingError(Exception):
    """Shown to the customer as it is."""


class DiscountError(BillingError):
    """The discount code cannot be used."""


def license_price():
    """What a new license costs at this moment, in cents, and when that ends: None for the usual price.

    The pages and the checkout both ask here, so that nobody is charged anything but what we show."""
    if DEAL_STARTS <= to_dealership_time(utcnow()) < DEAL_ENDS:
        return DEAL_PRICE_CENTS, DEAL_ENDS
    return current_app.config['SOFTWARE_PRICE_CENTS'], None


# ------------------------------ DISCOUNT CODES ------------------------------

def normalize_discount_code(text):
    """The code as stored, whatever spaces, dashes and case it was typed with."""
    return re.sub(r'[^A-Z0-9]', '', str(text or '').upper())


def new_discount_code():
    return ''.join(secrets.choice(KEY_ALPHABET) for _ in range(10))


def discount_for(customer, typed):
    """The discount code this customer may use now, or a DiscountError that says why not."""
    code = SoftwareDiscountCode.query.filter_by(code=normalize_discount_code(typed)).first()
    if code is None:
        raise DiscountError('This discount code is not known. Please check it for a typing mistake.')
    if code.email and code.email != customer.email:
        raise DiscountError('This discount code was made for an account with another email address.')
    if code.withdrawn or code.has_ended:
        raise DiscountError('This discount code is no longer valid.')
    if _discount_uses(code, besides=customer) >= code.max_uses:
        raise DiscountError('This discount code has been used, or is in use for a payment right now.')
    if code.price_cents >= license_price()[0]:
        raise DiscountError('The license costs no more without this discount code right now.')
    return code


def _discount_uses(code, besides=None):
    """How often a code is taken, with the payment pages that are open now, except those of one customer."""
    open_now = [SoftwareOrder.status == SoftwareOrder.PENDING,
                SoftwareOrder.created_at > utcnow() - DISCOUNT_HOLD - timedelta(minutes=5)]
    if besides is not None:
        open_now.append(SoftwareOrder.customer_id != besides.id)
    return SoftwareOrder.query.filter(
        SoftwareOrder.discount_code_id == code.id,
        or_(SoftwareOrder.status.in_(SoftwareOrder.BOUGHT), and_(*open_now))).count()


# ------------------------------ STRIPE ------------------------------

class Stripe:
    """The few Stripe calls used here. Every answer is a plain dict."""

    def __init__(self, secret_key):
        import stripe
        self.client = stripe.StripeClient(secret_key, max_network_retries=2)
        self.not_found = stripe.InvalidRequestError
        self.named = set()  # products whose name was brought in line, or tried, since the start

    def create_customer(self, customer):
        return self.client.v1.customers.create(
            {'email': customer.email, 'name': customer.name,
             'metadata': {'software_customer': str(customer.id)}},
            {'idempotency_key': f'software-customer-{customer.id}-{customer.auth_version[:8]}'},
        ).to_dict()

    def ensure_product(self, product_id, name):
        """The same product each time, so that Stripe's reports stay readable."""
        try:
            product = self.client.v1.products.retrieve(product_id)
        except self.not_found:
            self.client.v1.products.create({'id': product_id, 'name': name})
            return
        if product_id not in self.named:
            self.named.add(product_id)
            self._rename(product_id, product, name)

    def _rename(self, product_id, product, name):
        """Its name follows ours, tried once. Nice to have: a checkout never fails over it."""
        try:
            if product.to_dict().get('name') != name:
                self.client.v1.products.update(product_id, {'name': name})
        except Exception as exc:
            current_app.logger.warning('Stripe product %s keeps its old name: %s', product_id, exc)

    def create_session(self, params):
        return self.client.v1.checkout.sessions.create(params).to_dict()

    def session(self, session_id):
        return self.client.v1.checkout.sessions.retrieve(session_id).to_dict()

    def expire_session(self, session_id):
        return self.client.v1.checkout.sessions.expire(session_id).to_dict()

    def subscription(self, subscription_id):
        return self.client.v1.subscriptions.retrieve(
            subscription_id, {'expand': ['latest_invoice']}).to_dict()

    def cancel_subscription(self, subscription_id):
        return self.client.v1.subscriptions.cancel(subscription_id).to_dict()

    def void_invoice(self, invoice_id):
        return self.client.v1.invoices.void_invoice(invoice_id).to_dict()

    def recent_sessions(self, since):
        """Finished checkouts since a moment, newest first."""
        found = self.client.v1.checkout.sessions.list(
            {'created': {'gte': since}, 'status': 'complete', 'limit': 100})
        return [session.to_dict() for session in found.auto_paging_iter()]

    def invoice(self, invoice_id):
        return self.client.v1.invoices.retrieve(invoice_id, {'expand': ['payments']}).to_dict()

    def payment_intent(self, intent_id):
        return self.client.v1.payment_intents.retrieve(intent_id, {'expand': ['latest_charge']}).to_dict()

    @staticmethod
    def event(payload, signature, secret):
        """The event of a webhook, or an exception if Stripe did not sign it."""
        import stripe
        return stripe.Webhook.construct_event(payload, signature, secret).to_dict()


def gateway():
    """Tests put their own object in app.extensions['software_stripe']."""
    ready = current_app.extensions.get('software_stripe')
    if ready is None:
        key = current_app.config.get('STRIPE_SECRET_KEY')
        if not key or test_key_refused():
            raise BillingError('Payments are not available right now. Please call us to buy a license.')
        ready = current_app.extensions['software_stripe'] = Stripe(key)
    return ready


def _id(value):
    """Stripe gives either an id or, when expanded, the whole object."""
    return value.get('id') if isinstance(value, dict) else value


# ------------------------------ CHECKOUT ------------------------------

def can_buy_license(customer):
    """Why a license cannot be bought now, or ""."""
    license_ = customer.license
    if license_ and license_.status == SoftwareLicense.REVOKED:
        return 'This license has been withdrawn. Please contact us.'
    if license_ and license_.is_permanent:
        return 'You already own this license. There is nothing more to pay.'
    if SoftwareOrder.query.filter_by(
            customer_id=customer.id, kind=SoftwareOrder.LICENSE, status=SoftwareOrder.PROCESSING,
    ).filter(SoftwareOrder.created_at > utcnow() - timedelta(days=14)).first():
        return 'Your bank payment is on its way. The license starts as soon as it arrives.'
    return ''


def start_checkout(customer, kind, quantity=1, discount=None):
    """Open Stripe's payment page. Returns its address. A discount code only counts for the license."""
    stripe, config, closes, code = gateway(), current_app.config, None, None
    if kind == SoftwareOrder.LICENSE:
        if reason := can_buy_license(customer):
            raise BillingError(reason)
        for order in SoftwareOrder.query.filter_by(
                customer_id=customer.id, kind=SoftwareOrder.LICENSE, status=SoftwareOrder.PROCESSING).all():
            order.status = SoftwareOrder.FAILED  # a bank payment from weeks ago that never arrived
        quantity, (amount, closes) = 1, license_price()
        if discount:  # one that no longer counts stops here: the page showed its price, not the usual one
            code = discount_for(customer, discount)
            closes = to_dealership_time(utcnow()) + DISCOUNT_HOLD
            amount, closes = code.price_cents, min(closes, to_dealership_time(code.ends_at) or closes)
    else:
        if not (customer.license and customer.license.is_valid):
            raise BillingError('Extra VINs are added to a valid license. Buy the license first.')
        quantity, amount = max(1, min(int(quantity), 20)), config['SOFTWARE_VIN_PRICE_CENTS']

    if not customer.stripe_customer_id:
        customer.stripe_customer_id = stripe.create_customer(customer)['id']
        db.session.commit()
    _close_open_sessions(stripe, customer, kind)

    product, name = PRODUCTS[kind]
    stripe.ensure_product(product, name)
    price = {'currency': 'usd', 'unit_amount': amount, 'product': product}
    labels = {'software_customer': str(customer.id), 'kind': kind, 'quantity': str(quantity)}
    if code:
        labels['discount'] = code.code
    params = {
        'mode': 'payment',
        'customer': customer.stripe_customer_id,
        'line_items': [{'price_data': price, 'quantity': quantity}],
        'allowed_payment_method_types': ['card', 'link', 'us_bank_account'],
        'metadata': labels,
        'payment_intent_data': {'metadata': labels},
        'success_url': site_link('software.checkout_done') + '?session_id={CHECKOUT_SESSION_ID}',
        'cancel_url': site_link('software.account'),
    }
    if closes:
        params['expires_at'] = _open_until(closes)
    if config['STRIPE_AUTOMATIC_TAX']:
        price['tax_behavior'] = 'exclusive'
        params |= {'automatic_tax': {'enabled': True}, 'customer_update': {'address': 'auto'},
                   'billing_address_collection': 'required'}
    session = stripe.create_session(params)
    order = SoftwareOrder(
        customer_id=customer.id, kind=kind, quantity=quantity, amount_cents=amount * quantity,
        stripe_session_id=session['id'], discount_code=code)
    db.session.add(order)
    db.session.commit()
    if code and _discount_uses(code) > code.max_uses:  # someone else took the last use at the same moment
        stripe.expire_session(session['id'])
        order.status = SoftwareOrder.EXPIRED
        db.session.commit()
        raise DiscountError('This discount code has been used, or is in use for a payment right now.')
    return session['url']


def _open_until(closes):
    """When Stripe closes a checkout at a lower price: at this moment, as far as Stripe allows.

    It takes 30 minutes to 24 hours from now. We stay a little inside that, as its clock is not ours."""
    now = to_dealership_time(utcnow())
    return int(min(max(closes, now + timedelta(minutes=31)), now + timedelta(hours=23)).timestamp())


def _close_open_sessions(stripe, customer, kind):
    """A second tab must not be able to pay for the same thing again."""
    for order in SoftwareOrder.query.filter_by(
            customer_id=customer.id, kind=kind, status=SoftwareOrder.PENDING).all():
        try:
            stripe.expire_session(order.stripe_session_id)
        except Exception as exc:  # already finished or expired: look at what became of it
            current_app.logger.info('Checkout %s could not be closed: %s', order.stripe_session_id, exc)
            settle_session(order.stripe_session_id)
        else:
            order.status = SoftwareOrder.EXPIRED
    db.session.commit()
    if kind == SoftwareOrder.LICENSE and (reason := can_buy_license(customer)):
        raise BillingError(reason)


# ------------------------------ SETTLING ------------------------------

def settle_session(session_id):
    """Bring our records in line with one checkout. Safe to call any number of times."""
    order = SoftwareOrder.query.filter_by(stripe_session_id=session_id).first()
    if order is None:
        return None
    session = gateway().session(session_id)
    if session.get('status') == 'expired':
        if order.status == SoftwareOrder.PENDING:
            order.status = SoftwareOrder.EXPIRED
            db.session.commit()
        return order
    if session.get('status') != 'complete':
        return order
    if session.get('payment_status') not in ('paid', 'no_payment_required'):
        if order.status == SoftwareOrder.PENDING:  # a bank payment takes some days
            order.status = SoftwareOrder.PROCESSING
            db.session.commit()
        return order
    if order.kind == SoftwareOrder.LICENSE:
        _settle_license(order, session)
    else:
        _settle_vins(order, session)
    return order


def _mark_paid(order, amount=None):
    """True for the one caller that turns this order into a paid one."""
    changed = db.session.execute(
        update(SoftwareOrder)
        .where(SoftwareOrder.id == order.id,
               SoftwareOrder.status.not_in((SoftwareOrder.PAID, *SoftwareOrder.RETURNED)))
        .values(status=SoftwareOrder.PAID, paid_at=utcnow(),
                amount_cents=order.amount_cents if amount is None else amount)
        .execution_options(synchronize_session=False)
    ).rowcount
    db.session.expire(order)
    return changed == 1


def _settle_license(order, session):
    if subscription := _id(session.get('subscription')):
        stop_subscription(subscription)  # this checkout was opened while the license was still yearly
    if not _mark_paid(order, session.get('amount_total')):
        db.session.rollback()
        return
    order.stripe_payment_intent = _id(session.get('payment_intent'))
    order.stripe_invoice_id = _id(session.get('invoice'))
    customer = order.customer
    license_ = customer.license
    double = license_ is not None and license_.is_permanent
    if double:
        order.quantity = 0  # bought nothing
    elif license_ is None:
        license_ = create_license(customer)
    else:
        license_.paid_until = FOREVER
    db.session.commit()
    _add_receipt(order)
    if double:
        _report_double(order)
    else:
        send_license_mail(license_)


def _report_double(order):
    """A bank payment that came after a new purchase. It has to be returned by hand."""
    email, payment = order.customer.email, order.stripe_payment_intent or order.stripe_invoice_id
    current_app.logger.error('Customer %s paid a second time. Refund %s in Stripe.', email, payment)
    send_mail(current_app.config['BUSINESS_EMAIL'], 'LamboDiag: refund a double payment',
              f'{email} paid twice. Please refund {payment} in Stripe.')


def _settle_vins(order, session):
    if not _mark_paid(order, session.get('amount_total')):
        db.session.rollback()
        return
    order.stripe_payment_intent = _id(session.get('payment_intent'))
    license_ = order.customer.license
    license_.vin_slots = SoftwareLicense.vin_slots + order.quantity
    db.session.commit()
    _add_receipt(order)


def _add_receipt(order):
    """The payment behind an order, for refunds, and a receipt to show. Nice to have: never fatal."""
    try:
        if order.stripe_invoice_id:  # sold by the year
            invoice = gateway().invoice(order.stripe_invoice_id)
            order.receipt_url = invoice.get('hosted_invoice_url')
            for payment in (invoice.get('payments') or {}).get('data') or []:
                order.stripe_payment_intent = _id((payment.get('payment') or {}).get('payment_intent'))
        elif order.stripe_payment_intent:
            charge = gateway().payment_intent(order.stripe_payment_intent).get('latest_charge')
            order.receipt_url = charge.get('receipt_url') if isinstance(charge, dict) else None
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        current_app.logger.warning('Receipt of software order %s not read: %s', order.id, exc)


def settle_refund(intent_id, status):
    """Money went back to the customer, so what it paid for ends."""
    if not intent_id:
        return
    order = SoftwareOrder.query.filter_by(stripe_payment_intent=intent_id).first()
    if order is None:  # its payment could not be read when the order was paid
        for unread in SoftwareOrder.query.filter_by(
                status=SoftwareOrder.PAID, stripe_payment_intent=None).all():
            _add_receipt(unread)
        order = SoftwareOrder.query.filter_by(stripe_payment_intent=intent_id).first()
    if order is None or order.status in SoftwareOrder.RETURNED:
        return
    license_ = order.customer.license
    current_app.logger.warning('Software order %s of %s: %s.', order.id, order.customer.email, status)
    if not (license_ and order.status == SoftwareOrder.PAID and order.quantity):
        order.status = status
    elif order.kind == SoftwareOrder.VIN:
        order.status = status
        license_.vin_slots = max(1, license_.vin_slots - order.quantity)
    else:
        # First the subscription: if that fails, Stripe sends its message again and we try again.
        _stop_yearly(license_)
        order.status = status
        db.session.flush()
        if not _paid_license_order(order.customer):
            license_.paid_until = min(utcnow(), license_.paid_until)
    db.session.commit()


def settle_won_dispute(intent_id):
    """The bank decided for us, so the customer has paid after all."""
    order = SoftwareOrder.query.filter_by(
        stripe_payment_intent=intent_id, status=SoftwareOrder.DISPUTED).first() if intent_id else None
    if order is None:
        return
    order.status = SoftwareOrder.PAID
    license_ = order.customer.license
    if license_ and order.quantity:
        if order.kind == SoftwareOrder.VIN:
            license_.vin_slots += order.quantity
        else:
            license_.paid_until = FOREVER
    db.session.commit()


def _paid_license_order(customer):
    return SoftwareOrder.query.filter(
        SoftwareOrder.customer_id == customer.id, SoftwareOrder.kind == SoftwareOrder.LICENSE,
        SoftwareOrder.status == SoftwareOrder.PAID, SoftwareOrder.quantity > 0).first()


# ------------------------------ LICENSES SOLD BY THE YEAR ------------------------------

def stop_subscription(subscription_id):
    """Make sure nothing is charged for it any more. Raises if Stripe does not confirm that."""
    if not subscription_id:
        return
    stripe = gateway()
    subscription = stripe.subscription(subscription_id)
    if subscription.get('status') in LIVE:
        stripe.cancel_subscription(subscription_id)
    invoice = subscription.get('latest_invoice') or {}
    if invoice.get('status') == 'open':
        stripe.void_invoice(invoice['id'])


def _stop_yearly(license_):
    if license_.stripe_subscription_id:
        stop_subscription(license_.stripe_subscription_id)
        license_.stripe_subscription_id = None


# ------------------------------ EVENTS ------------------------------

def handle_event(event):
    kind, subject = event['type'], event['data']['object']
    if kind.startswith('checkout.session.'):
        if kind == 'checkout.session.async_payment_failed':
            order = SoftwareOrder.query.filter_by(stripe_session_id=subject['id']).first()
            if order and order.status in (SoftwareOrder.PENDING, SoftwareOrder.PROCESSING):
                if subscription := _id(gateway().session(subject['id']).get('subscription')):
                    stop_subscription(subscription)  # or Stripe would try the bank again later
                order.status = SoftwareOrder.FAILED
                db.session.commit()
        else:
            settle_session(subject['id'])
    elif kind == 'charge.refunded':
        if subject.get('refunded'):  # in full; part of a payment changes nothing here
            settle_refund(_id(subject.get('payment_intent')), SoftwareOrder.REFUNDED)
    elif kind == 'charge.dispute.created':
        if not str(subject.get('status')).startswith('warning_'):  # a bank's question takes no money
            settle_refund(_id(subject.get('payment_intent')), SoftwareOrder.DISPUTED)
    elif kind == 'charge.dispute.closed' and subject.get('status') == 'won':
        settle_won_dispute(_id(subject.get('payment_intent')))


# ------------------------------ REGULAR WORK ------------------------------

def process_licenses():
    """Find lost payments, and stop what is left of the yearly subscriptions. Run every few minutes."""
    counts = {'found': _find_lost_payments(utcnow()), 'stopped': 0}
    for license_ in SoftwareLicense.query.filter(SoftwareLicense.stripe_subscription_id.is_not(None)).all():
        try:
            _stop_yearly(license_)
            if license_.is_valid:  # what was paid for the year now counts for good
                license_.paid_until = FOREVER
            db.session.commit()
            counts['stopped'] += 1
        except Exception as exc:
            db.session.rollback()
            current_app.logger.error('Subscription of license %s not stopped: %s', license_.public_id, exc)
    return counts


def _find_lost_payments(now):
    """Settle finished checkouts of the last days that are not in order here: a message from Stripe
    that never arrived, or a database put back to an earlier state after a failed deploy."""
    if not (current_app.config.get('STRIPE_SECRET_KEY') or current_app.extensions.get('software_stripe')):
        return 0
    found = 0
    try:
        sessions = gateway().recent_sessions(calendar.timegm((now - timedelta(days=3)).timetuple()))
    except Exception as exc:
        current_app.logger.warning('Recent checkouts could not be read from Stripe: %s', exc)
        return 0
    for session in sessions:
        labels = session.get('metadata') or {}
        if labels.get('kind') not in (SoftwareOrder.LICENSE, SoftwareOrder.VIN):
            continue
        try:
            order = SoftwareOrder.query.filter_by(stripe_session_id=session['id']).first()
            if order is None:
                order = _restore_order(session, labels)
            elif order.status not in (SoftwareOrder.PENDING, SoftwareOrder.PROCESSING):
                continue
            if order is not None:
                settle_session(session['id'])
                db.session.refresh(order)
                found += order.status == SoftwareOrder.PAID
        except Exception as exc:
            db.session.rollback()
            current_app.logger.error('Checkout %s not settled: %s', session['id'], exc)
    return found


def _restore_order(session, labels):
    customer = db.session.get(SoftwareCustomer, int(labels.get('software_customer') or 0))
    stripe_id = _id(session.get('customer'))
    if customer is None or customer.stripe_customer_id not in (None, stripe_id):
        current_app.logger.error(
            'Checkout %s was paid by Stripe customer %s, who has no account here any more.', session['id'], stripe_id)
        return None
    customer.stripe_customer_id = stripe_id
    order = SoftwareOrder(
        customer_id=customer.id, kind=labels['kind'], quantity=int(labels.get('quantity') or 1),
        amount_cents=session.get('amount_total') or 0, stripe_session_id=session['id'],
        discount_code=SoftwareDiscountCode.query.filter_by(code=labels.get('discount') or '').first())
    db.session.add(order)
    db.session.commit()
    return order


def register_commands(app):
    @app.cli.command('software-mail-test')
    @click.argument('address')
    def software_mail_test(address):
        """Send one test message the way license keys are sent."""
        if not send_mail(address, 'LamboDiag: test message', 'Emails for software customers work.'):
            raise click.ClickException('It was not sent. The reason is in the line above.')
        click.echo(f'Sent to {address}.')

    @app.cli.command('software-licenses')
    def software_licenses():
        """Find lost payments of the diagnostic software, and stop old yearly subscriptions."""
        counts = process_licenses()
        click.echo(' '.join(f'{name}={count}' for name, count in counts.items()))
