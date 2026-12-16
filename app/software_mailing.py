"""One email to LamboDiag accounts that have no license yet: December 16, 2026 is the last day of the $99 price.

It goes out from an admin page, a batch at a time, and only once to each account. The accounts it has gone to are
kept in a site setting, so a second press sends nothing twice. This file and its page can go once the day is over.
"""
import json
import smtplib
import time
from datetime import timedelta
from email.message import EmailMessage

from flask import current_app
from sqlalchemy import or_

from app import db
from app.models import OutreachContact, SiteSetting, utcnow
from app.software import site_link
from app.software_billing import DEAL_ENDS, DEAL_PRICE_CENTS, license_price
from app.software_models import SoftwareCustomer
from app.utils import deliver_email, mail_ready, mail_sender, to_dealership_time

SENT_KEY = 'software_mail_deal_2026_12_16'
LAST_DAY = (DEAL_ENDS - timedelta(days=1)).date()
SUBJECT = 'Last day for LamboDiag at $99'
BATCH = 25  # each press sends at most this many, well inside a request's time
PAUSE = 0.6  # seconds between two messages, inside the mail service's rate


class MailingError(Exception):
    """Shown to the admin as it is."""


def sent_ids():
    """The accounts this email has gone to. Read from the table, never from the settings cache of this process."""
    row = SiteSetting.query.filter_by(key=SENT_KEY).first()
    return set(json.loads(row.value)) if row and row.value else set()


def _mark_sent(customer_id):
    row = SiteSetting.query.filter_by(key=SENT_KEY).first()
    if row is None:
        row = SiteSetting(key=SENT_KEY, value='[]')
        db.session.add(row)
    done = set(json.loads(row.value or '[]')) | {customer_id}
    row.value = json.dumps(sorted(done))
    db.session.commit()
    SiteSetting.invalidate_cache()


def recipients():
    """Accounts with a confirmed address and no license of any kind, that have not had this email and are not on
    the dealership's list of people who asked for no more email."""
    opted_out = {
        email.strip().lower() for (email,) in db.session.query(OutreachContact.email).filter(
            OutreachContact.email.is_not(None),
            or_(OutreachContact.email_opted_out_at.is_not(None), OutreachContact.email_opt_in.is_(False)))}
    done = sent_ids()
    customers = SoftwareCustomer.query.filter(
        SoftwareCustomer.email_verified_at.is_not(None), ~SoftwareCustomer.license.has()
    ).order_by(SoftwareCustomer.id).all()
    return [customer for customer in customers
            if customer.id not in done and customer.email.strip().lower() not in opted_out]


def can_send():
    """None when the email may go now, else why not. It says "today", so it goes only on the last day of the price."""
    if not mail_ready():
        return 'Email is not set up on this site, so nothing can be sent.'
    if to_dealership_time(utcnow()).date() != LAST_DAY or license_price()[0] != DEAL_PRICE_CENTS:
        return (f'This email says today is the last day of the $99 price, so it can only go out on '
                f'{LAST_DAY.strftime("%B %-d, %Y")}, Eastern time.')
    return None


def body(name):
    config = current_app.config
    usual = config['SOFTWARE_PRICE_CENTS'] // 100
    address = (f"{config['BUSINESS_ADDRESS']}, {config['BUSINESS_CITY']}, {config['BUSINESS_STATE']} "
               f"{config['BUSINESS_ZIP']}")
    return f'''Hello {name},

You made a LamboDiag account on our website but haven't bought a license yet. Today, {LAST_DAY.strftime("%B %-d")}, is the last day LamboDiag costs ${DEAL_PRICE_CENTS // 100} instead of ${usual}. The price goes back to ${usual} at midnight Eastern tonight.

The license covers one car, with no end date. You can buy it here:
{site_link('software.index')}

If you'd rather not get emails like this from us, reply "unsubscribe" and we won't send any more. Our address is {address}.

{config['BUSINESS_NAME']}
{config['SITE_URL']}
'''


def message(customer):
    config = current_app.config
    mail = EmailMessage()
    mail['Subject'] = SUBJECT
    mail['From'] = mail_sender()
    mail['To'] = customer.email
    # Replies, an "unsubscribe" among them, go to a mailbox we read.
    mail['Reply-To'] = config.get('BUSINESS_EMAIL') or mail_sender()
    mail.set_content(body(customer.name))
    return mail


def send_batch():
    """Send the next batch. Returns how many went, the addresses that failed, and how many are still to go."""
    why_not = can_send()
    if why_not:
        raise MailingError(why_not)
    sent, failed = 0, []
    for customer in recipients()[:BATCH]:
        try:
            deliver_email(message(customer))
        except (OSError, smtplib.SMTPException) as exc:
            current_app.logger.error('Software deal email to account %s failed: %s', customer.id, exc)
            failed.append(customer.email)
            continue
        _mark_sent(customer.id)
        sent += 1
        time.sleep(PAUSE)
    return sent, failed, len(recipients())
