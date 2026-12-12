"""Send website leads and financing applicants to DealerCenter as ADF 1.0 emails.

DealerCenter gives each dealer a lead email address. No public DealerCenter or
Westlake API was found, so this module only ever sends an email to that address,
and only after an administrator has saved it and switched the integration on.

Privacy: everything that leaves the server goes through ``clean_contact``,
``clean_vehicle`` and ``build_adf``. They copy the allowlisted fields by name and
ignore the rest. Never add identity numbers, birth dates, income, employer,
housing, street address, references, or co-applicant details to these lists.
Never log an exception's text here: mail errors can quote customer details.
"""
import json
import re
import smtplib
import threading
import unicodedata
from dataclasses import dataclass
from datetime import timedelta
from email.message import EmailMessage
from typing import NamedTuple
from xml.etree import ElementTree as ET

from cryptography.fernet import InvalidToken
from flask import current_app
from sqlalchemy import or_

from app import db
from app.models import FinancingApplication, FinancingApplicationEvent, Lead, SiteSetting, utcnow
from app.utils import deliver_email, normalize_phone_e164, to_dealership_time

# The login link on https://www.dealercenter.com/ as checked on 2026-12-12.
DEALERCENTER_URL = 'https://app.dealercenter.net/apps/report/home'

EMAIL_KEY = 'dealercenter_email'
ENABLED_KEY = 'dealercenter_enabled'
LEADS_KEY = 'dealercenter_send_leads'
FINANCING_KEY = 'dealercenter_send_financing'
LAST_SUCCESS_KEY = 'dealercenter_last_success'
LAST_FAILURE_KEY = 'dealercenter_last_failure'

# The only customer and vehicle fields that may leave the server, with length limits.
CONTACT_FIELDS = {'name': 128, 'email': 128, 'phone': 32, 'city': 64, 'state': 2, 'zip': 10}
VEHICLE_FIELDS = {
    'year': 4, 'make': 64, 'model': 64, 'trim': 64, 'vin': 17, 'stock': 32, 'price': 16, 'odometer': 12,
}
MAX_COMMENTS = 6000
FINANCING_COMMENT = 'Applied for financing on our website.'

# A send that has been "sending" this long was interrupted, for example by a restart.
SENDING_TIMEOUT = timedelta(minutes=10)

_SSN_LIKE = re.compile(
    r'(?<!\d)(?:\d{3}[\s\-._/]{0,3}\d{2}[\s\-._/]{0,3}\d{4}|\d(?:[\s\-._/]\d){8})(?!\d)'
)
_LABELLED_SSN = re.compile(r'(?i)(?:\bssn\b|\bsocial\s+security\b|\bsoc\.?\s+sec\b)\D{0,20}\d[\d\s\-._/]{2,}\d')


class DealerCenterError(ValueError):
    """A problem staff can act on. The text is shown to them, so it never holds contact details."""


class SendResult(NamedTuple):
    state: str  # sent | failed | dry_run | disabled | busy
    message: str

    @property
    def category(self):
        return {'sent': 'success', 'failed': 'danger'}.get(self.state, 'warning')


# ------------------------------ CLEANING ------------------------------

def _fold(value):
    """Full-width digits and unusual dashes written the plain way, for matching."""
    text = unicodedata.normalize('NFKC', str(value or ''))
    return re.sub(r'[‐-―−]', '-', text)


def looks_like_ssn(value):
    text = _fold(value)
    return bool(_SSN_LIKE.search(text) or _LABELLED_SSN.search(text))


def clean_text(value, limit=None):
    """Text that is legal in XML 1.0, without control characters other than tab and newline."""
    text = str(value if value is not None else '').replace('\r\n', '\n').replace('\r', '\n')
    text = ''.join(
        char for char in text
        if char in '\t\n' or (
            unicodedata.category(char) not in ('Cc', 'Cs') and ord(char) & 0xFFFE != 0xFFFE)
    ).strip()
    return text[:limit].rstrip() if limit else text


def clean_line(value, limit=None):
    return clean_text(' '.join(clean_text(value).split()), limit)


def without_ssn(value):
    """Customers sometimes type a Social Security number into a message. It must not be forwarded."""
    text = clean_text(value)
    if not looks_like_ssn(text):
        return text
    return _SSN_LIKE.sub('[number removed]', _LABELLED_SSN.sub('[number removed]', _fold(text)))


def clean_contact(values):
    """Only the allowlisted contact fields, whatever else ``values`` holds."""
    contact = {
        field: clean_line(without_ssn(values.get(field)), limit)
        for field, limit in CONTACT_FIELDS.items() if field != 'zip'
    }
    # Five digits are enough, and a nine-digit ZIP code looks like a Social Security number.
    zip_code = re.fullmatch(r'(\d{5})(?:-\d{4})?', clean_line(values.get('zip')), re.ASCII)
    contact['zip'] = zip_code.group(1) if zip_code else ''
    return contact


def clean_vehicle(vehicle):
    """Only the allowlisted vehicle fields from an inventory record."""
    if vehicle is None:
        return {}
    price = vehicle.display_price
    values = {
        'year': vehicle.year, 'make': vehicle.make, 'model': vehicle.model, 'trim': vehicle.trim,
        'vin': vehicle.vin, 'stock': vehicle.stock_number,
        'price': f'{price:.2f}' if price is not None else '', 'odometer': vehicle.mileage,
    }
    return {field: clean_line(values[field], limit) for field, limit in VEHICLE_FIELDS.items()}


def email_address(value):
    """A single plain email address, or DealerCenterError."""
    from email_validator import EmailNotValidError, validate_email
    text = str(value or '').strip()
    try:
        if len(text) > 254 or re.search(r'[\s,;<>"]', text):
            raise EmailNotValidError
        return validate_email(text, check_deliverability=False, allow_smtputf8=False).normalized
    except EmailNotValidError:
        raise DealerCenterError('Enter one complete email address, such as leads@example.com.') from None


# ------------------------------ SETTINGS ------------------------------

@dataclass(frozen=True)
class Settings:
    email: str
    enabled: bool
    send_leads: bool
    send_financing: bool
    mail_ready: bool
    dry_run: bool

    @property
    def state(self):
        if not self.enabled:
            return 'off'
        if not self.email:
            return 'no_address'
        if self.dry_run:
            return 'dry_run'
        return 'ready' if self.mail_ready else 'no_mail_server'

    @property
    def can_send(self):
        return self.state in ('ready', 'dry_run')

    @property
    def explanation(self):
        return {
            'off': 'DealerCenter is switched off. Nothing is sent.',
            'no_address': 'No DealerCenter lead email address is saved. Nothing is sent.',
            'no_mail_server': "This website's outgoing email is not set up, so nothing can be sent.",
            'dry_run': 'Dry run: messages are prepared but not sent.',
            'ready': 'DealerCenter is on.',
        }[self.state]


def load_settings():
    """Read straight from the database: each web process caches SiteSetting, and off must mean off."""
    keys = (EMAIL_KEY, ENABLED_KEY, LEADS_KEY, FINANCING_KEY)
    saved = dict(
        db.session.query(SiteSetting.key, SiteSetting.value).filter(SiteSetting.key.in_(keys)).all())
    config = current_app.config
    return Settings(
        email=saved.get(EMAIL_KEY) or '',
        enabled=saved.get(ENABLED_KEY) == '1',
        send_leads=saved.get(LEADS_KEY) == '1',
        send_financing=saved.get(FINANCING_KEY) == '1',
        mail_ready=bool(config.get('MAIL_SERVER') and _sender()),
        dry_run=bool(config.get('DEALERCENTER_DRY_RUN')),
    )


def _sender():
    config = current_app.config
    return config.get('MAIL_DEFAULT_SENDER') or config.get('BUSINESS_EMAIL') or ''


def last_results():
    """{'success': {...} or None, 'failure': {...} or None}, each with 'at' (naive UTC), 'what', 'error'."""
    from datetime import datetime
    found = {}
    for name, key in (('success', LAST_SUCCESS_KEY), ('failure', LAST_FAILURE_KEY)):
        value = db.session.query(SiteSetting.value).filter_by(key=key).scalar()
        try:
            item = json.loads(value) if value else None
            found[name] = {**item, 'at': datetime.fromisoformat(item['at'])} if item else None
        except (KeyError, TypeError, ValueError):
            found[name] = None
    return found


def _remember_result(result, what):
    if result.state not in ('sent', 'failed'):
        return
    SiteSetting.set(
        LAST_SUCCESS_KEY if result.state == 'sent' else LAST_FAILURE_KEY,
        json.dumps({
            'at': utcnow().isoformat(), 'what': what,
            'error': result.message if result.state == 'failed' else '',
        }),
    )


# ------------------------------ THE EMAIL ------------------------------

def _add(parent, tag, text='', **attributes):
    element = ET.SubElement(parent, tag, attributes)
    element.text = clean_text(text)
    return element


def build_adf(*, reference, requested_at, contact, vehicle=None, comments=''):
    """One ADF 1.0 prospect. Element order follows the DTD in the ADF 1.0 specification.

    ``contact`` and ``vehicle`` are filtered to the allowlists again here, so no
    caller can put anything else into the message.
    """
    contact = clean_contact(contact)
    vehicle = {field: clean_line((vehicle or {}).get(field), limit) for field, limit in VEHICLE_FIELDS.items()}
    if not contact['name']:
        raise DealerCenterError("The customer's name is missing.")
    if not contact['email'] and not contact['phone']:
        raise DealerCenterError('DealerCenter needs an email address or a phone number for the customer.')

    config = current_app.config
    business = clean_line(config.get('BUSINESS_NAME') or 'Marshall Auto')
    website = clean_line(config.get('SITE_URL'))

    root = ET.Element('adf')
    prospect = ET.SubElement(root, 'prospect', status='new')
    _add(prospect, 'id', clean_line(reference, 64), sequence='1', source=f'{business} website')
    _add(prospect, 'requestdate', to_dealership_time(requested_at).replace(microsecond=0).isoformat())

    # year, make and model are required by the standard, so they stay empty for a general question.
    car = ET.SubElement(prospect, 'vehicle', interest='buy', status='used')
    for field in ('year', 'make', 'model'):
        _add(car, field, vehicle[field])
    for field in ('vin', 'stock', 'trim'):
        if vehicle[field]:
            _add(car, field, vehicle[field])
    if vehicle['odometer']:
        _add(car, 'odometer', vehicle['odometer'], units='mi')
    if vehicle['price']:
        _add(car, 'price', vehicle['price'], type='asking', currency='USD')

    customer = ET.SubElement(prospect, 'customer')
    person = ET.SubElement(customer, 'contact')
    first, _, last = contact['name'].partition(' ')
    _add(person, 'name', first, part='first', type='individual')
    if last:
        _add(person, 'name', last, part='last', type='individual')
    if contact['email']:
        _add(person, 'email', contact['email'])
    if contact['phone']:
        _add(person, 'phone', contact['phone'], type='voice', time='nopreference')
    if contact['city'] or contact['state'] or contact['zip']:
        address = ET.SubElement(person, 'address', type='home')
        _add(address, 'street', '', line='1')  # required by the standard; always left empty
        for tag, field in (('city', 'city'), ('regioncode', 'state'), ('postalcode', 'zip')):
            if contact[field]:
                _add(address, tag, contact[field])
        _add(address, 'country', 'US')
    if comments:
        _add(customer, 'comments', clean_text(without_ssn(comments), MAX_COMMENTS))

    vendor = ET.SubElement(prospect, 'vendor')
    _add(vendor, 'vendorname', business)
    dealer = ET.SubElement(vendor, 'contact')
    _add(dealer, 'name', business, part='full', type='business')
    _add(dealer, 'email', config.get('BUSINESS_EMAIL'))
    _add(dealer, 'phone', config.get('BUSINESS_PHONE'), type='voice')

    provider = ET.SubElement(prospect, 'provider')
    _add(provider, 'name', f'{business} website', part='full', type='business')
    _add(provider, 'service', 'Dealership website')
    _add(provider, 'url', website)

    ET.indent(root)
    # ASCII with character references, because a simple ADF email does not promise UTF-8.
    body = ET.tostring(root, encoding='us-ascii').decode('ascii')
    body = re.sub(r'^<\?xml[^>]*\?>\s*', '', body)
    return f'<?xml version="1.0" encoding="UTF-8"?>\n<?ADF version="1.0"?>\n{body}\n'


def _header(value):
    return re.sub(r'\s+', ' ', clean_text(value)).strip()


def build_email(adf, *, recipient, subject):
    """The ADF document is the whole body, the standard's simple email option."""
    message = EmailMessage()
    message['Subject'] = _header(subject)
    message['From'] = _header(_sender())
    message['To'] = email_address(recipient)
    short_lines = all(len(line) < 990 for line in adf.splitlines())
    message.set_content(adf, cte='7bit' if short_lines else 'quoted-printable')
    return message


def test_lead_adf():
    """An obviously fake customer, using a reserved email domain and phone number."""
    return build_adf(
        reference='test-lead', requested_at=utcnow(),
        contact={'name': 'TEST DoNotContact', 'email': 'test@example.com', 'phone': '(919) 555-0100'},
        vehicle={'year': '2000', 'make': 'TEST', 'model': 'Not a real vehicle'},
        comments='This is a test from the website. Not a real customer. Please delete it.',
    )


def _failure_text(exc):
    if isinstance(exc, DealerCenterError):
        return str(exc)
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return 'The mail server refused the website sign-in.'
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return 'The mail server refused the DealerCenter address. Check it in settings.'
    if isinstance(exc, smtplib.SMTPException):
        return 'The mail server did not accept the message.'
    if isinstance(exc, OSError):
        return 'The mail server could not be reached.'
    return 'The message could not be prepared.'


def _deliver(adf, settings, *, subject):
    if settings.state == 'dry_run':
        build_email(adf, recipient=settings.email, subject=subject)
        return SendResult('dry_run', 'Dry run: the message was prepared but not sent.')
    if settings.state == 'no_mail_server':
        raise DealerCenterError(settings.explanation)
    deliver_email(build_email(adf, recipient=settings.email, subject=subject))
    return SendResult('sent', 'Sent to DealerCenter.')


def send_test_lead():
    settings = load_settings()
    if settings.state in ('off', 'no_address'):
        return SendResult('disabled', settings.explanation)
    db.session.commit()  # do not hold a transaction open while the mail server answers
    try:
        result = _deliver(test_lead_adf(), settings, subject='TEST lead from the website')
    except Exception as exc:
        current_app.logger.error('DealerCenter test lead failed (%s).', type(exc).__name__)
        result = SendResult('failed', _failure_text(exc))
    _remember_result(result, 'Test lead')
    db.session.commit()
    return result


# ------------------------------ SENDING ONE RECORD ------------------------------

def _claim(model, record_id, automatic):
    """Take the one right to send this record, so two clicks or two processes cannot both send it."""
    query = db.session.query(model).filter(model.id == record_id)
    if model is Lead:
        query = query.filter(Lead.is_spam.is_(False))
    state, at = model.dealercenter_state, model.dealercenter_at
    now = utcnow()
    if automatic:
        query = query.filter(state.is_(None))
    else:
        query = query.filter(or_(
            state.is_(None), state.in_(('failed', 'dry_run')),
            (state == 'sending') & (at < now - SENDING_TIMEOUT),
        ))
    claimed = query.update({
        'dealercenter_state': 'sending', 'dealercenter_at': now, 'dealercenter_error': None,
    }, synchronize_session=False)
    db.session.commit()
    return claimed == 1


def _send_record(model, record_id, what, compose, *, automatic, on_sent=None):
    settings = load_settings()
    if settings.state in ('off', 'no_address'):
        return SendResult('disabled', settings.explanation)
    if not _claim(model, record_id, automatic):
        return SendResult('busy', 'This was already sent, is being sent now, or is marked as spam.')
    try:
        record = db.session.get(model, record_id, populate_existing=True)
        if record is None:
            raise DealerCenterError('This record was deleted.')
        adf, subject = compose(record)
        db.session.commit()  # do not hold a transaction open while the mail server answers
        result = _deliver(adf, settings, subject=subject)
    except Exception as exc:
        db.session.rollback()
        current_app.logger.error('%s was not sent to DealerCenter (%s).', what, type(exc).__name__)
        result = SendResult('failed', _failure_text(exc))

    if result.state == 'sent':
        current_app.logger.info('%s was sent to DealerCenter.', what)
    try:
        db.session.query(model).filter(model.id == record_id).update({
            'dealercenter_state': result.state, 'dealercenter_at': utcnow(),
            'dealercenter_error': result.message if result.state == 'failed' else None,
        }, synchronize_session=False)
        record = db.session.get(model, record_id, populate_existing=True)
        if result.state == 'sent' and on_sent and record is not None:
            on_sent(record)
        db.session.commit()
        _remember_result(result, what)
        db.session.commit()
    except Exception as exc:
        # The record may stay "sending"; staff are then told to check DealerCenter before retrying.
        db.session.rollback()
        current_app.logger.error('DealerCenter result was not saved for %s (%s).', what, type(exc).__name__)
    return result


def _compose_lead(lead):
    source = clean_line(lead.source, 64).replace('_', ' ')
    comments = '\n\n'.join(part for part in (
        clean_text(lead.message), f'Source: website, {source}') if part)
    adf = build_adf(
        reference=f'lead-{lead.id}', requested_at=lead.created_at,
        contact={'name': lead.name, 'email': lead.email, 'phone': lead.phone},
        vehicle=clean_vehicle(lead.vehicle), comments=comments,
    )
    return adf, f'Website lead {lead.id}'


def send_lead(lead_id, *, automatic=False):
    return _send_record(Lead, lead_id, f'Lead {lead_id}', _compose_lead, automatic=automatic)


def add_application_event(application, body, user=None):
    """Record a change in the application's history. ``user`` is None for the website itself."""
    now = utcnow()
    author = user.display_name[:128] if user else 'Website'
    application.dealercenter_updated_at = now
    application.dealercenter_updated_by = author
    application.events.append(FinancingApplicationEvent(
        user_id=user.id if user else None, author_name=author, body=body, created_at=now))


def send_application(application_id, *, contact=None, user=None, automatic=False):
    """Send one applicant. ``contact`` is a one-off typed by staff and is never stored."""
    def compose(application):
        from app.financing import FinancingEncryptionUnavailable, load_contact
        details = contact
        if details is None:
            try:
                details = load_contact(application)
            except (FinancingEncryptionUnavailable, InvalidToken, ValueError):
                raise DealerCenterError('The saved contact details could not be read.') from None
        if details is None:
            raise DealerCenterError('This application has no saved contact details. Type them in to send.')
        adf = build_adf(
            reference=f'financing-{application.id}', requested_at=application.submitted_at,
            contact=details, vehicle=clean_vehicle(application.vehicle), comments=FINANCING_COMMENT,
        )
        return adf, f'Website financing applicant {application.id}'

    def on_sent(application):
        if application.dealercenter_status == 'not_sent':
            application.dealercenter_status = 'sent'
        add_application_event(application, 'Contact details and vehicle sent to DealerCenter.', user)

    return _send_record(
        FinancingApplication, application_id, f'Financing application {application_id}', compose,
        automatic=automatic, on_sent=on_sent,
    )


# ------------------------------ AFTER A CUSTOMER SUBMITS ------------------------------

def _run(app, job, record_id):
    # Its own app context means its own database session, so a problem here cannot
    # disturb the customer's request.
    with app.app_context():
        try:
            job(record_id, automatic=True)
        except Exception as exc:
            db.session.rollback()
            app.logger.error('DealerCenter background send failed (%s).', type(exc).__name__)


def _dispatch(job, record_id):
    app = current_app._get_current_object()
    if app.config.get('DEALERCENTER_BACKGROUND', True):
        threading.Thread(target=_run, args=(app, job, record_id), name='dealercenter').start()
    else:
        _run(app, job, record_id)


def dispatch_new_lead(lead):
    """Queue a saved lead if the owner switched this on. Never raises."""
    try:
        if lead.is_spam:
            return
        lead_id, settings = lead.id, load_settings()
        if settings.enabled and settings.email and settings.send_leads:
            _dispatch(send_lead, lead_id)
    except Exception as exc:
        db.session.rollback()
        current_app.logger.error('DealerCenter lead was not queued (%s).', type(exc).__name__)


def dispatch_new_application(application_id):
    """Queue a saved applicant if the owner switched this on. Never raises."""
    try:
        settings = load_settings()
        if settings.enabled and settings.email and settings.send_financing:
            _dispatch(send_application, application_id)
    except Exception as exc:
        db.session.rollback()
        current_app.logger.error('DealerCenter applicant was not queued (%s).', type(exc).__name__)


def contact_from_form(form):
    """(cleaned contact, error messages) for the one-off form on an older application."""
    contact, errors = clean_contact(form), []
    if any(looks_like_ssn(form.get(field)) for field in ('name', 'phone', 'city', 'state')):
        errors.append('That looks like a Social Security number. Do not enter one here.')
    if not contact['name']:
        errors.append("Enter the customer's name.")
    if not contact['email'] and not contact['phone']:
        errors.append('Enter an email address or a phone number.')
    if contact['email']:
        try:
            contact['email'] = email_address(contact['email'])
        except DealerCenterError:
            errors.append('Enter a valid customer email address.')
    if contact['phone'] and not normalize_phone_e164(contact['phone']):
        errors.append('Enter a valid phone number.')
    contact['state'] = contact['state'].upper()
    if not re.fullmatch(r'(?:[A-Za-z]{2})?', (form.get('state') or '').strip()):
        errors.append('Enter the two-letter state.')
    if (form.get('zip') or '').strip() and not contact['zip']:
        errors.append('Enter a valid ZIP code.')
    return contact, errors
