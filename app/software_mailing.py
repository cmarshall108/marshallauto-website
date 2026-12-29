"""One email to LamboDiag accounts that have no license yet: a discount code that expires in a few days.

It goes out from an admin page, a batch at a time, and only once to each account. Every account gets a code of its
own, which works once and only there. The accounts it has gone to are kept in a site setting, so a second press sends
nothing twice; accounts made later show up on the page as they come.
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
from app.software import site_link, unsubscribe_link
from app.software_billing import can_buy_license, license_price, new_discount_code
from app.software_models import SoftwareCustomer, SoftwareDiscountCode
from app.utils import dealership_local_to_utc, deliver_email, mail_ready, mail_sender, to_dealership_time

SENT_KEY = 'software_mail_offer_199'
OFFER_PRICE_CENTS = 19900
OFFER_DAYS = 3  # a code sent today still works until the evening of this many days from now
CODE_NOTE = 'Email offer to accounts without a license'
BATCH = 25  # each press sends at most this many, well inside a request's time
PAUSE = 0.6  # seconds between two messages, inside the mail service's rate


class MailingError(Exception):
    """Shown to the admin as it is."""


def sent_ids(key=SENT_KEY):
    """The accounts this email has gone to. Read from the table, never from the settings cache of this process."""
    row = SiteSetting.query.filter_by(key=key).first()
    return set(json.loads(row.value)) if row and row.value else set()


def mark_sent(customer_id, key=SENT_KEY, sent=True):
    row = SiteSetting.query.filter_by(key=key).with_for_update().first()
    if row is None:
        row = SiteSetting(key=key, value='[]')
        db.session.add(row)
    done = set(json.loads(row.value or '[]'))
    row.value = json.dumps(sorted(done | {customer_id} if sent else done - {customer_id}))
    db.session.commit()
    SiteSetting.invalidate_cache()


def outreach_opt_outs():
    """Who asked for no more email on the dealership's outreach list, in lower case."""
    return {
        email.strip().lower() for (email,) in db.session.query(OutreachContact.email).filter(
            OutreachContact.email.is_not(None),
            or_(OutreachContact.email_opted_out_at.is_not(None), OutreachContact.email_opt_in.is_(False)))}


def recipients():
    """Accounts with a confirmed address and no license of any kind, that have not had this email, have no bank
    payment for one on its way, and did not ask for no more email, here or on the dealership's outreach list."""
    opted_out, done = outreach_opt_outs(), sent_ids()
    customers = SoftwareCustomer.query.filter(
        SoftwareCustomer.email_verified_at.is_not(None), SoftwareCustomer.email_opted_out_at.is_(None),
        ~SoftwareCustomer.license.has()
    ).order_by(SoftwareCustomer.id).all()
    return [customer for customer in customers
            if customer.id not in done and customer.email.strip().lower() not in opted_out
            and not can_buy_license(customer)]


def can_send():
    """None when the email may go now, else why not."""
    if not mail_ready():
        return 'Email is not set up on this site, so nothing can be sent.'
    if license_price()[0] <= OFFER_PRICE_CENTS:
        return (f'The license costs ${license_price()[0] // 100} right now, so a code for '
                f'${OFFER_PRICE_CENTS // 100} would save nobody anything.')
    return None


def offer_ends():
    """When a code sent now stops working: 11:59 PM Eastern, as the email says."""
    last_day = to_dealership_time(utcnow()).replace(tzinfo=None) + timedelta(days=OFFER_DAYS)
    return dealership_local_to_utc(last_day.replace(hour=23, minute=59, second=0, microsecond=0))


def _code_for(customer):
    """This account's own code. One whose email was not accepted earlier is used again, with a new end."""
    code = SoftwareDiscountCode.query.filter_by(email=customer.email, note=CODE_NOTE, withdrawn=False).first()
    if code is None:
        code = SoftwareDiscountCode(code=new_discount_code(), email=customer.email, note=CODE_NOTE)
        db.session.add(code)
    code.price_cents, code.ends_at = OFFER_PRICE_CENTS, offer_ends()
    db.session.commit()  # before the email goes, so that nobody ever gets a code that does not exist
    return code


def subject(ends_at):
    return f'Your ${OFFER_PRICE_CENTS // 100} LamboDiag code expires {to_dealership_time(ends_at):%A} night'


def body(name, code, ends_at, stop_link):
    """Every deadline and limit in here is one the site keeps: the code ends then, works once and only for them."""
    config = current_app.config
    usual, price = license_price()[0] // 100, OFFER_PRICE_CENTS // 100
    ends = to_dealership_time(ends_at)
    return f'''Hello {name},

You made a LamboDiag account but never got your license. We're taking ${usual - price} off to change that, and you only have until {ends:%A} night.

LamboDiag for ${price} instead of ${usual}
Your code: {code}
Expires: {ends:%A, %B %-d} at {ends:%-I:%M %p} Eastern

This code was made for your account alone. It works once, and when it expires it's gone: LamboDiag costs you ${usual} again.

Don't wait for the next warning light to wish you had it. On a 2003-2008 Gallardo, you'll be able to:

- See your E-Gear clutch wear in millimeters, and how much clutch is left
- Read the fault codes from every unit that answers, and what each one means
- Look up what to check for over 600 faults, before you pay someone to guess
- Watch the engine live, and test pumps, lamps, locks and more one by one

You pay once. No subscription, no renewals, updates included, on up to {config['SOFTWARE_DEVICE_LIMIT']} of your computers.

Claim your ${usual - price} off now:

1. Sign in: {site_link('software.account')}
2. Enter {code} under "Buy LamboDiag" and press Apply
3. Check out at ${price}, and we'll email you your license key

After {ends:%A} at {ends:%-I:%M %p}, the code stops working. If you want LamboDiag for ${price}, get it today.

Good to know: the license covers one car, and the cable isn't included. We've tested LamboDiag on a 2003-2008 Gallardo only. If you have another model, see what it does on yours first: {site_link('software.index')}#sw-models

Questions? Reply to this email or call {config['BUSINESS_PHONE']}.

{config['BUSINESS_NAME']}
{postal_address()}
{config['SITE_URL']}

Don't want offers like this from us? Unsubscribe here: {stop_link}
'''


def postal_address():
    config = current_app.config
    return (f"{config['BUSINESS_ADDRESS']}, {config['BUSINESS_CITY']}, {config['BUSINESS_STATE']} "
            f"{config['BUSINESS_ZIP']}")


def new_mail(to, subject_line, stop_link):
    """An email to a LamboDiag account, still without its words."""
    mail = EmailMessage()
    mail['Subject'] = subject_line
    mail['From'] = mail_sender()
    mail['To'] = to
    mail['Reply-To'] = current_app.config.get('BUSINESS_EMAIL') or mail_sender()  # a mailbox we read
    mail['List-Unsubscribe'] = f'<{stop_link}>'  # mail programs show their own button for it
    return mail


def message(customer, code):
    stop_link = unsubscribe_link(customer)
    mail = new_mail(customer.email, subject(code.ends_at), stop_link)
    mail.set_content(body(customer.name, code.code, code.ends_at, stop_link))
    return mail


def send_batch():
    """Send the next batch. Returns how many went, the addresses that failed, and how many are still to go."""
    why_not = can_send()
    if why_not:
        raise MailingError(why_not)
    sent, failed = 0, []
    for customer in recipients()[:BATCH]:
        try:
            deliver_email(message(customer, _code_for(customer)))
        except (OSError, smtplib.SMTPException) as exc:
            current_app.logger.error('Software offer email to account %s failed: %s', customer.id, exc)
            failed.append(customer.email)
            continue
        mark_sent(customer.id)
        sent += 1
        time.sleep(PAUSE)
    return sent, failed, len(recipients())
