"""Payments for the diagnostic software, through Stripe.

The yearly license is a Stripe subscription; an extra VIN is a single payment. Cards and bank
details are entered on Stripe's own pages and never reach this server.

Nothing is believed because a browser or a message says so: every event only names an object, which
is then read from Stripe again. That makes it harmless if events come twice, late or out of order.
"""
import calendar
from datetime import datetime, timedelta, timezone

import click
from flask import current_app
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError

from app import db
from app.models import utcnow
from app.software import create_license, day, send_license_mail, send_mail, site_link, test_key_refused
from app.software_models import SoftwareCustomer, SoftwareLicense, SoftwareOrder

PRODUCTS = {
    SoftwareOrder.LICENSE: ('lambodiag_license', 'LamboDiag, one year, one Gallardo VIN'),
    SoftwareOrder.VIN: ('lambodiag_extra_vin', 'LamboDiag, one more Gallardo VIN'),
}
LIVE = ('active', 'trialing', 'past_due', 'unpaid', 'incomplete', 'paused')


class BillingError(Exception):
    """Shown to the customer as it is."""


# ------------------------------ STRIPE ------------------------------

class Stripe:
    """The few Stripe calls used here. Every answer is a plain dict."""

    def __init__(self, secret_key):
        import stripe
        self.client = stripe.StripeClient(secret_key, max_network_retries=2)
        self.not_found = stripe.InvalidRequestError

    def create_customer(self, customer):
        return self.client.v1.customers.create(
            {'email': customer.email, 'name': customer.name,
             'metadata': {'software_customer': str(customer.id)}},
            {'idempotency_key': f'software-customer-{customer.id}-{customer.auth_version[:8]}'},
        ).to_dict()

    def ensure_product(self, product_id, name):
        """The same product each time, so that Stripe's reports stay readable."""
        try:
            self.client.v1.products.retrieve(product_id)
        except self.not_found:
            self.client.v1.products.create({'id': product_id, 'name': name})

    def create_session(self, params):
        return self.client.v1.checkout.sessions.create(params).to_dict()

    def session(self, session_id):
        return self.client.v1.checkout.sessions.retrieve(session_id).to_dict()

    def expire_session(self, session_id):
        return self.client.v1.checkout.sessions.expire(session_id).to_dict()

    def subscription(self, subscription_id):
        return self.client.v1.subscriptions.retrieve(
            subscription_id, {'expand': ['latest_invoice']}).to_dict()

    def set_renewal(self, subscription_id, renews):
        return self.client.v1.subscriptions.update(
            subscription_id, {'cancel_at_period_end': not renews}).to_dict()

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

    def portal(self, customer_id, return_url):
        return self.client.v1.billing_portal.sessions.create(
            {'customer': customer_id, 'return_url': return_url}).to_dict()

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


def _moment(unix):
    return datetime.fromtimestamp(unix, timezone.utc).replace(tzinfo=None)


def _id(value):
    """Stripe gives either an id or, when expanded, the whole object."""
    return value.get('id') if isinstance(value, dict) else value


# ------------------------------ CHECKOUT ------------------------------

def can_buy_license(customer):
    """Why a license cannot be bought now, or ""."""
    license_ = customer.license
    if license_ and license_.status == SoftwareLicense.REVOKED:
        return 'This license has been withdrawn. Please contact us.'
    if license_ and license_.is_valid:
        return 'Your license is still valid, so there is nothing to buy yet.'
    if SoftwareOrder.query.filter_by(
            customer_id=customer.id, kind=SoftwareOrder.LICENSE, status=SoftwareOrder.PROCESSING,
    ).filter(SoftwareOrder.created_at > utcnow() - timedelta(days=14)).first():
        return 'Your bank payment is on its way. The license starts as soon as it arrives.'
    return ''


def start_checkout(customer, kind, quantity=1):
    """Open Stripe's payment page. Returns its address."""
    stripe, config = gateway(), current_app.config
    if kind == SoftwareOrder.LICENSE:
        if reason := can_buy_license(customer):
            raise BillingError(reason)
        if customer.license and customer.license.stripe_subscription_id:
            # The lapsed year must not be charged any more once a new one is bought.
            if not _cancel_quietly(customer.license.stripe_subscription_id):
                raise BillingError('Payments are not available right now. Please try again in a few minutes.')
            customer.license.stripe_subscription_id, customer.license.renews = None, False
            db.session.commit()
        for order in SoftwareOrder.query.filter_by(
                customer_id=customer.id, kind=SoftwareOrder.LICENSE, status=SoftwareOrder.PROCESSING).all():
            _give_up(stripe, order)  # a bank payment from weeks ago that never arrived
        quantity, amount = 1, config['SOFTWARE_PRICE_CENTS']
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
    params = {
        'customer': customer.stripe_customer_id,
        'line_items': [{'price_data': price, 'quantity': quantity}],
        'allowed_payment_method_types': ['card', 'link', 'us_bank_account'],
        'metadata': labels,
        'success_url': site_link('software.checkout_done') + '?session_id={CHECKOUT_SESSION_ID}',
        'cancel_url': site_link('software.account'),
    }
    if kind == SoftwareOrder.LICENSE:
        price['recurring'] = {'interval': 'year'}
        params |= {'mode': 'subscription', 'subscription_data': {'metadata': labels}}
    else:
        params |= {'mode': 'payment', 'payment_intent_data': {'metadata': labels}}
    if config['STRIPE_AUTOMATIC_TAX']:
        price['tax_behavior'] = 'exclusive'
        params |= {'automatic_tax': {'enabled': True}, 'customer_update': {'address': 'auto'},
                   'billing_address_collection': 'required'}
    session = stripe.create_session(params)
    db.session.add(SoftwareOrder(
        customer_id=customer.id, kind=kind, quantity=quantity, amount_cents=amount * quantity,
        stripe_session_id=session['id']))
    db.session.commit()
    return session['url']


def _give_up(stripe, order):
    if not _cancel_quietly(_id(stripe.session(order.stripe_session_id).get('subscription'))):
        raise BillingError('Payments are not available right now. Please try again in a few minutes.')
    order.status = SoftwareOrder.FAILED
    db.session.commit()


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
        if order.stripe_invoice_id is None:
            order.stripe_invoice_id = _id(session.get('invoice'))
            try:
                db.session.commit()
            except IntegrityError:
                db.session.rollback()
        settle_subscription(_id(session.get('subscription')))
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


def _settle_vins(order, session):
    intent = _id(session.get('payment_intent'))
    if not _mark_paid(order, session.get('amount_total')):
        db.session.rollback()
        return
    order.stripe_payment_intent = intent
    license_ = order.customer.license
    license_.vin_slots = SoftwareLicense.vin_slots + order.quantity
    db.session.commit()
    _add_receipt(order)


def settle_subscription(subscription_id):
    """Extend the license to the end of the year that was paid for.

    Stripe moves a subscription on to its next year before the money has arrived, so its dates
    count only once its newest invoice is paid.
    """
    if not subscription_id:
        return
    stripe = gateway()
    subscription = stripe.subscription(subscription_id)
    customer = SoftwareCustomer.query.filter_by(
        stripe_customer_id=_id(subscription.get('customer'))).first()
    if customer is None:
        current_app.logger.error('Stripe subscription %s belongs to no software customer.', subscription_id)
        return
    license_ = customer.license
    live = subscription.get('status') in LIVE
    renews = live and not (subscription.get('cancel_at_period_end') or subscription.get('cancel_at'))
    invoice = subscription.get('latest_invoice') or {}
    if invoice.get('status') == 'paid':
        other = license_ and license_.stripe_subscription_id
        if _refunded(invoice['id']):
            # Paid and returned: this must neither bring the year back nor be charged again.
            if live:
                stop_subscription(subscription_id)
            if other == subscription_id and license_:
                license_.stripe_subscription_id, license_.renews, license_.grace_until = None, False, None
                db.session.commit()
            return
        if other and other != subscription_id and license_.is_valid:
            if not SoftwareOrder.query.filter_by(
                    stripe_invoice_id=invoice['id'], status=SoftwareOrder.PAID).first():
                _double_purchase(customer, subscription_id, invoice)
            return
        period_end = _moment(max(
            item['current_period_end'] for item in subscription['items']['data']))
        first = license_ is None
        if first:
            license_ = create_license(customer, period_end)
        if first or period_end > license_.paid_until:
            license_.paid_until = period_end
        license_.stripe_subscription_id = subscription_id if live else None
        license_.renews, license_.grace_until = renews, None
        db.session.commit()
        if _record_invoice(customer, invoice, SoftwareOrder.PAID) and (
                invoice.get('billing_reason') != 'subscription_cycle'):
            send_license_mail(license_)
        return
    if license_ is None or license_.stripe_subscription_id != subscription_id:
        return
    license_.renews = renews
    if not live:
        license_.stripe_subscription_id = None
    db.session.commit()


def _refunded(invoice_id):
    return db.session.query(SoftwareOrder.id).filter_by(
        stripe_invoice_id=invoice_id).filter(
            SoftwareOrder.status.in_(SoftwareOrder.RETURNED)).first() is not None


def _double_purchase(customer, subscription_id, invoice):
    """Two checkouts paid at once, or a bank payment that came after a new purchase. Keep one year;
    the other payment has to be returned by hand."""
    _record_invoice(customer, invoice, SoftwareOrder.PAID)
    SoftwareOrder.query.filter_by(stripe_invoice_id=invoice['id']).update({'quantity': 0})  # bought nothing
    db.session.commit()
    current_app.logger.error(
        'Customer %s paid a second time, subscription %s. Refund invoice %s in Stripe.',
        customer.email, subscription_id, invoice['id'])
    send_mail(current_app.config['BUSINESS_EMAIL'], 'LamboDiag: refund a double payment',
              f'{customer.email} paid twice. Please refund invoice {invoice["id"]} in Stripe.')
    _cancel_quietly(subscription_id)


def _record_invoice(customer, invoice, status):
    """Keep one order for each invoice. True if this call made it a paid one."""
    order = SoftwareOrder.query.filter_by(stripe_invoice_id=invoice['id']).first()
    if order is None:
        kind = (SoftwareOrder.RENEWAL if invoice.get('billing_reason') == 'subscription_cycle'
                else SoftwareOrder.LICENSE)
        order = None if kind == SoftwareOrder.RENEWAL else SoftwareOrder.query.filter(
            SoftwareOrder.customer_id == customer.id, SoftwareOrder.kind == kind,
            SoftwareOrder.stripe_invoice_id.is_(None),
            SoftwareOrder.status.in_((SoftwareOrder.PENDING, SoftwareOrder.PROCESSING)),
        ).order_by(SoftwareOrder.id.desc()).first()
        if order is None:
            order = SoftwareOrder(customer_id=customer.id, kind=kind, amount_cents=invoice.get('amount_due') or 0)
            db.session.add(order)
        order.stripe_invoice_id = invoice['id']
        try:
            db.session.commit()
        except IntegrityError:  # another message about the same invoice was faster
            db.session.rollback()
            return False
    if status != SoftwareOrder.PAID:
        if order.status in (SoftwareOrder.PENDING, SoftwareOrder.PROCESSING):
            order.status = status
            db.session.commit()
            return True
        return False
    paid = _mark_paid(order, invoice.get('amount_paid'))
    db.session.commit()
    if paid:
        _add_receipt(order)
    return paid


def _add_receipt(order):
    """The payment behind an order, for refunds, and a receipt to show. Nice to have: never fatal."""
    try:
        if order.stripe_invoice_id:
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
    elif order is _present_year(order.customer):
        # First the subscription: if that fails, Stripe sends its message again and we try again.
        stop_subscription(license_.stripe_subscription_id)
        order.status = status
        license_.stripe_subscription_id, license_.renews, license_.grace_until = None, False, None
        license_.paid_until = min(utcnow(), license_.paid_until)
    else:  # an earlier year: the present one stays paid
        order.status = status
    db.session.commit()


def settle_won_dispute(intent_id):
    """The bank decided for us, so the customer has paid after all. Renewal stays off."""
    order = SoftwareOrder.query.filter_by(
        stripe_payment_intent=intent_id, status=SoftwareOrder.DISPUTED).first() if intent_id else None
    if order is None:
        return
    order.status = SoftwareOrder.PAID
    license_ = order.customer.license
    if license_ and order.quantity:
        if order.kind == SoftwareOrder.VIN:
            license_.vin_slots += order.quantity
        elif order is _present_year(order.customer):
            license_.paid_until = max(license_.paid_until, order.paid_at + timedelta(days=365))
    db.session.commit()


def _present_year(customer):
    """The newest order that paid for a year."""
    return SoftwareOrder.query.filter(
        SoftwareOrder.customer_id == customer.id, SoftwareOrder.quantity > 0,
        SoftwareOrder.kind.in_((SoftwareOrder.LICENSE, SoftwareOrder.RENEWAL)),
        SoftwareOrder.status == SoftwareOrder.PAID,
    ).order_by(SoftwareOrder.paid_at.desc(), SoftwareOrder.id.desc()).first()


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


def _cancel_quietly(subscription_id):
    try:
        stop_subscription(subscription_id)
        return True
    except Exception as exc:
        current_app.logger.error('Stripe subscription %s could not be stopped: %s', subscription_id, exc)
        return False


def _money_on_its_way(subscription_id):
    """Whether the newest invoice is being paid from a bank account, which takes some days."""
    stripe = gateway()
    invoice = stripe.subscription(subscription_id).get('latest_invoice') or {}
    if invoice.get('status') != 'open':
        return False
    payments = (stripe.invoice(invoice['id']).get('payments') or {}).get('data') or []
    intents = [_id((payment.get('payment') or {}).get('payment_intent')) for payment in payments]
    return any(intent and stripe.payment_intent(intent).get('status') == 'processing' for intent in intents)


def turn_renewal(license_, renews):
    """The customer's choice. During the grace days, turning it off ends the license at once."""
    if not renews and license_.in_grace:
        stop_subscription(license_.stripe_subscription_id)
        license_.stripe_subscription_id, license_.renews, license_.grace_until = None, False, None
    else:
        gateway().set_renewal(license_.stripe_subscription_id, renews)
        license_.renews = renews
    db.session.commit()


# ------------------------------ EVENTS ------------------------------

def handle_event(event):
    kind, subject = event['type'], event['data']['object']
    if kind.startswith('checkout.session.'):
        if kind == 'checkout.session.async_payment_failed':
            order = SoftwareOrder.query.filter_by(stripe_session_id=subject['id']).first()
            if order and order.status in (SoftwareOrder.PENDING, SoftwareOrder.PROCESSING):
                if order.kind == SoftwareOrder.LICENSE:  # or Stripe would try the bank again later
                    stop_subscription(_id(gateway().session(subject['id']).get('subscription')))
                order.status = SoftwareOrder.FAILED
                db.session.commit()
        else:
            settle_session(subject['id'])
    elif kind in ('invoice.paid', 'invoice.payment_failed'):
        details = (subject.get('parent') or {}).get('subscription_details') or {}
        subscription_id = _id(details.get('subscription') or subject.get('subscription'))
        settle_subscription(subscription_id)
        if kind == 'invoice.payment_failed':
            _payment_failed(subscription_id, subject)
    elif kind in ('customer.subscription.updated', 'customer.subscription.deleted'):
        settle_subscription(subject['id'])
    elif kind == 'charge.refunded':
        if subject.get('refunded'):  # in full; part of a payment changes nothing here
            settle_refund(_id(subject.get('payment_intent')), SoftwareOrder.REFUNDED)
    elif kind == 'charge.dispute.created':
        if not str(subject.get('status')).startswith('warning_'):  # a bank's question takes no money
            settle_refund(_id(subject.get('payment_intent')), SoftwareOrder.DISPUTED)
    elif kind == 'charge.dispute.closed' and subject.get('status') == 'won':
        settle_won_dispute(_id(subject.get('payment_intent')))


def _payment_failed(subscription_id, invoice):
    license_ = SoftwareLicense.query.filter_by(stripe_subscription_id=subscription_id).first()
    if not license_ or not license_.renews or invoice.get('billing_reason') != 'subscription_cycle':
        return
    if not _record_invoice(license_.customer, invoice, SoftwareOrder.FAILED):
        return
    send_mail(license_.customer.email, 'Your LamboDiag renewal did not go through', f'''
Hello {license_.customer.name},

The yearly payment for your LamboDiag license was declined. We will try it again over the next few
days. If it has not gone through by {day(license_.access_until)}, the license expires, and a new
purchase is needed to bring it back.

Change your card or bank account here: {site_link('software.account')}
''')


# ------------------------------ YEARLY WORK ------------------------------

def process_licenses():
    """Announce renewals, and end licenses whose renewal was never paid. Run every few minutes."""
    now, config = utcnow(), current_app.config
    counts = {'found': _find_lost_payments(now), 'announced': 0, 'expired': 0}
    # North Carolina, G.S. 75-41: 15 to 45 days before a yearly renewal, in writing.
    soon = now + timedelta(days=config['SOFTWARE_NOTICE_DAYS'])
    active = SoftwareLicense.query.filter(SoftwareLicense.status == SoftwareLicense.ACTIVE)
    for license_ in active.filter(SoftwareLicense.paid_until > now, SoftwareLicense.paid_until <= soon).all():
        previous = license_.renewal_notice_for
        if not _claim(license_, SoftwareLicense.renewal_notice_for):
            continue
        if _announce(license_):
            counts['announced'] += 1
            continue
        license_.renewal_notice_for = previous  # not sent: try again next time
        db.session.commit()
        if license_.renews and license_.paid_until < now + timedelta(days=16):
            current_app.logger.error(
                'Renewal notice for %s could not be emailed and is due now.', license_.customer.email)
    for license_ in active.filter(SoftwareLicense.paid_until <= now).all():
        try:
            if _ended(license_, now) and _claim(license_, SoftwareLicense.expiry_notice_for):
                counts['expired'] += 1
                send_mail(license_.customer.email, 'Your LamboDiag license has expired', f'''
Hello {license_.customer.name},

Your LamboDiag license has expired, so the app no longer runs. Buying it again brings back the same
license key with all its registered cars: {site_link('software.account')}
''')
        except Exception as exc:
            db.session.rollback()
            current_app.logger.error('License %s not checked: %s', license_.public_id, exc)
    return counts


def _claim(license_, column):
    """True for the one worker that may send this year's message."""
    changed = db.session.execute(
        update(SoftwareLicense)
        .where(SoftwareLicense.id == license_.id, column.is_distinct_from(license_.paid_until))
        .values({column: license_.paid_until}).execution_options(synchronize_session=False)
    ).rowcount
    db.session.commit()
    return changed == 1


def _ended(license_, now):
    """Whether the grace days are over too. Stops the subscription then."""
    if license_.access_until > now + timedelta(hours=1):
        return False
    subscription = license_.stripe_subscription_id
    if subscription:
        settle_subscription(subscription)  # it may have been paid without us being told
        if license_.paid_until > now or license_.access_until > now + timedelta(hours=1):
            return False
        if license_.stripe_subscription_id and _money_on_its_way(subscription) and (
                now < license_.paid_until + timedelta(days=21)):
            license_.grace_until = now + timedelta(days=1)  # looked at again tomorrow
            db.session.commit()
            return False
        if license_.is_valid:
            return False
        stop_subscription(subscription)
        license_.stripe_subscription_id, license_.renews, license_.grace_until = None, False, None
        db.session.commit()
    return not license_.is_valid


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
        amount_cents=session.get('amount_total') or 0, stripe_session_id=session['id'])
    db.session.add(order)
    db.session.commit()
    return order


def _announce(license_):
    customer, price = license_.customer, current_app.config['SOFTWARE_PRICE_CENTS'] / 100
    account = site_link('software.account')
    if license_.renews:
        return send_mail(customer.email, f'Your LamboDiag license renews on {day(license_.paid_until)}', f'''
Hello {customer.name},

Your LamboDiag license is scheduled to renew automatically on {day(license_.paid_until)}, for one
year, at ${price:,.2f}. It will renew automatically unless you cancel before that date.

To cancel, open {account} and choose "Turn off renewal". The license then stays valid until
{day(license_.paid_until)}.
''')
    return send_mail(customer.email, f'Your LamboDiag license ends on {day(license_.paid_until)}', f'''
Hello {customer.name},

Your LamboDiag license is not set to renew and ends on {day(license_.paid_until)}. To keep it, open
{account}.
''')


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
        """Announce renewals and end unpaid licenses of the diagnostic software."""
        counts = process_licenses()
        click.echo(' '.join(f'{name}={count}' for name, count in counts.items()))
