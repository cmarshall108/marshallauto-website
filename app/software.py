"""Licenses of the diagnostic software: keys, leases, cars, computers and releases.

The app keeps a signed lease, so that it can be used in a garage without internet. The lease names
the computer and the cars, and runs out after SOFTWARE_LEASE_DAYS unless the app reaches us again.
"""
import base64
import binascii
import calendar
import hashlib
import hmac
import json
import os
import re
import secrets
import smtplib
import tempfile
from datetime import timedelta
from email.message import EmailMessage
from pathlib import Path

import requests
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from flask import current_app
from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError

from app import db
from app.models import utcnow
from app.software_models import (
    SoftwareCustomer, SoftwareDevice, SoftwareLicense, SoftwareLicenseVin, SoftwareRelease,
)
from app.utils import to_dealership_time

KEY_PREFIX = 'LAMBO'
KEY_ALPHABET = '23456789ABCDEFGHJKLMNPQRSTUVWXYZ'  # no 0, 1, I, O: they are misread
VIN_PATTERN = re.compile(r'ZHWG[A-HJ-NPR-Z0-9]{13}')
DEVICE_PATTERN = re.compile(r'[0-9a-f]{64}')
VERSION_PATTERN = re.compile(r'\d{1,5}\.\d{1,5}\.\d{1,5}')
FILE_PATTERN = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.(zip|tar\.gz)')
PLATFORMS = {
    'windows-x64': 'Windows (64-bit)',
    'macos-arm64': 'macOS (Apple silicon)',
    'macos-x64': 'macOS (Intel)',
    'linux-x64': 'Linux (64-bit)',
}
DOWNLOAD_LINK_SECONDS = 15 * 60


class SoftwareError(Exception):
    """A refusal with a code for the app and a sentence for its user."""

    def __init__(self, code, status, message):
        super().__init__(message)
        self.code, self.status, self.message = code, status, message


# ------------------------------ ENCODING ------------------------------

def b64u(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def b64u_decode(text):
    text = str(text or '').strip()
    try:
        return base64.b64decode(text + '=' * (-len(text) % 4), altchars=b'-_', validate=True)
    except (binascii.Error, ValueError):
        return b''


# ------------------------------ KEYS ------------------------------

def new_key():
    groups = (''.join(secrets.choice(KEY_ALPHABET) for _ in range(5)) for _ in range(4))
    return '-'.join((KEY_PREFIX, *groups))


def normalize_key(text):
    """The key as stored, whatever spaces, dashes and case it was typed with."""
    plain = re.sub(r'[^A-Z0-9]', '', str(text or '').upper())[:40]
    if len(plain) == 25 and plain.startswith(KEY_PREFIX):
        plain = plain[len(KEY_PREFIX):]
    if len(plain) != 20:
        return ''
    return '-'.join((KEY_PREFIX, *(plain[i:i + 5] for i in range(0, 20, 5))))


def normalize_vin(text):
    """A Gallardo VIN in the form the car sends it, or "" if this is not one."""
    vin = re.sub(r'[\s-]', '', str(text or '')).upper()
    return vin if VIN_PATTERN.fullmatch(vin) else ''


def version_tuple(text):
    return tuple(map(int, text.split('.'))) if VERSION_PATTERN.fullmatch(str(text or '')) else (0, 0, 0)


# ------------------------------ LICENSES ------------------------------

def create_license(customer, paid_until, **fields):
    """A license with a key of its own. The caller commits."""
    license_ = SoftwareLicense(customer=customer, key=new_key(), paid_until=paid_until, **fields)
    db.session.add(license_)
    db.session.flush()
    return license_


def find_license(key, *, lock=False):
    wanted = normalize_key(key)
    if wanted and lock:
        # Two requests must not take the same free place. An UPDATE holds the others back on every
        # database; SQLite ignores SELECT ... FOR UPDATE.
        db.session.execute(
            update(SoftwareLicense).where(SoftwareLicense.key == wanted).values(id=SoftwareLicense.id)
            .execution_options(synchronize_session=False))
    found = SoftwareLicense.query.filter_by(key=wanted).first() if wanted else None
    if found is not None and lock:
        db.session.expire(found)  # what was read before the lock may be old
    if found is None:
        raise SoftwareError('unknown_key', 404, 'This license key is not known. Check it against your account page.')
    return found


def require_valid(license_):
    if license_.status != SoftwareLicense.ACTIVE:
        raise SoftwareError('revoked', 403, 'This license has been withdrawn. Please contact Marshall Auto.')
    if not license_.is_valid:
        raise SoftwareError('expired', 402, 'This license has expired. Buy it again on our website to reinstate it.')


def register_vin(license_, vin, *, typed):
    """Use one of the license's slots for a car. Registering it again costs nothing."""
    clean = normalize_vin(vin)
    if not clean:
        raise SoftwareError('bad_vin', 422, 'This is not a Gallardo VIN. It has 17 characters and starts with ZHWG.')
    if clean[9] in '9ABCDE':  # the tenth place is the model year: 2009 to 2014
        raise SoftwareError(
            'bad_vin', 422, 'This is a 2009 or later Gallardo, which LamboDiag does not support. It has not been registered.')
    if any(row.vin == clean for row in license_.vins):
        if clean in license_.usable_vins:
            return clean
        raise SoftwareError('no_vin_slot', 402, 'The payment for this car was returned. Buy another VIN for it.')
    if license_.free_slots < 1:
        raise SoftwareError(
            'no_vin_slot', 402, 'Every VIN on this license is in use. Another one can be bought on your account page.')
    license_.vins.append(SoftwareLicenseVin(vin=clean, typed=bool(typed)))
    try:
        db.session.commit()
    except IntegrityError:  # the same car, registered by another request a moment ago
        db.session.rollback()
    return clean


def activate_device(license_, device_id, *, name='', platform='', app_version=''):
    device = next((d for d in license_.devices if d.device_id == device_id), None)
    if device is None or device.released_at is not None:
        limit = current_app.config['SOFTWARE_DEVICE_LIMIT']
        if len(license_.active_devices) >= limit:
            raise SoftwareError(
                'device_limit', 409,
                f'This license is already active on {limit} computers. Release one on your account page first.')
    if device is None:
        device = SoftwareDevice(device_id=device_id)
        license_.devices.append(device)
    device.released_at = None
    touch_device(device, name=name, platform=platform, app_version=app_version)
    return device


def require_device(license_, device_id):
    device = next((d for d in license_.active_devices if d.device_id == device_id), None)
    if device is None:
        raise SoftwareError(
            'not_activated', 403, 'This computer is not active on the license. Enter the license key again.')
    return device


def touch_device(device, *, name='', platform='', app_version=''):
    device.last_seen_at = utcnow()
    if name:
        device.name = str(name)[:128]
    if platform in PLATFORMS:
        device.platform = platform
    if VERSION_PATTERN.fullmatch(str(app_version or '')):
        device.app_version = app_version


# ------------------------------ LEASES ------------------------------

def day(moment):
    """A stored UTC time as the date it is at the dealership."""
    return f'{to_dealership_time(moment):%B %d, %Y}'


def _unix(moment):
    return calendar.timegm(moment.timetuple())


def _lease_key():
    seed = b64u_decode(current_app.config.get('SOFTWARE_LEASE_PRIVATE_KEY'))
    if len(seed) != 32:
        current_app.logger.error('SOFTWARE_LEASE_PRIVATE_KEY is missing or not a 32-byte key.')
        raise SoftwareError('unavailable', 503, 'Licenses cannot be checked right now. Please try again later.')
    return Ed25519PrivateKey.from_private_bytes(seed)


def make_lease(license_, device):
    now = utcnow()
    until = min(now + timedelta(days=current_app.config['SOFTWARE_LEASE_DAYS']), license_.access_until)
    payload = b64u(json.dumps({
        'v': 1,
        'license': license_.public_id,
        'device': device.device_id,
        'vins': license_.usable_vins,
        'vin_slots': license_.vin_slots,
        'paid_until': _unix(license_.paid_until),
        'issued': _unix(now),
        'lease_until': _unix(until),
        'renews': bool(license_.renews),
    }, separators=(',', ':')).encode())
    return f'{payload}.{b64u(_lease_key().sign(b"lambodiag-lease-v1." + payload.encode()))}'


# ------------------------------ RELEASES ------------------------------

def releases_dir():
    folder = Path(current_app.config['SOFTWARE_RELEASES_DIR'])
    folder.mkdir(mode=0o750, parents=True, exist_ok=True)
    return folder


def release_path(release):
    return releases_dir() / release.sha256


def latest_release(platform):
    found = SoftwareRelease.query.filter_by(platform=platform, withdrawn=False).all()
    found = [release for release in found if release_path(release).is_file()]
    return max(found, key=lambda release: version_tuple(release.version), default=None)


def latest_releases():
    return [(label, release) for platform, label in PLATFORMS.items()
            if (release := latest_release(platform))]


def _checked_manifest(manifest, signature):
    """The fields of a manifest signed with the release key. The website never holds that key."""
    public = b64u_decode(current_app.config.get('SOFTWARE_RELEASE_PUBLIC_KEY'))
    if len(public) != 32:
        raise SoftwareError('unavailable', 503, 'SOFTWARE_RELEASE_PUBLIC_KEY is not set on the website.')
    try:
        Ed25519PublicKey.from_public_bytes(public).verify(
            b64u_decode(signature), b'lambodiag-release-v1.' + manifest.encode())
    except InvalidSignature:
        raise SoftwareError('bad_request', 400, 'The signature does not match the manifest.') from None
    try:
        fields = json.loads(manifest)
        good = (
            fields['v'] == 1 and VERSION_PATTERN.fullmatch(fields['version'])
            and fields['platform'] in PLATFORMS and FILE_PATTERN.fullmatch(fields['file'])
            and isinstance(fields['size'], int) and fields['size'] > 0
            and re.fullmatch(r'[0-9a-f]{64}', fields['sha256'])
        )
    except (ValueError, KeyError, TypeError):
        good = False
    if not good:
        raise SoftwareError('bad_request', 400, 'The manifest is not complete.')
    return fields


def store_release(manifest, signature, notes, upload):
    """Keep a build sent by the release workflow. Returns (release, whether it is new)."""
    fields = _checked_manifest(manifest, signature)
    existing = SoftwareRelease.query.filter_by(
        version=fields['version'], platform=fields['platform']).first()
    if existing and not hmac.compare_digest(existing.sha256, fields['sha256']):
        raise SoftwareError('conflict', 409, 'This version already exists with another file. Raise the version.')
    target = releases_dir() / fields['sha256']
    if not target.is_file():
        digest, size = hashlib.sha256(), 0
        handle, temporary = tempfile.mkstemp(dir=releases_dir(), prefix='.upload-')
        try:
            with os.fdopen(handle, 'wb') as out:
                while chunk := upload.read(1024 * 1024):
                    size += len(chunk)
                    if size > fields['size']:
                        break
                    digest.update(chunk)
                    out.write(chunk)
            if size != fields['size'] or not hmac.compare_digest(digest.hexdigest(), fields['sha256']):
                raise SoftwareError('bad_request', 400, 'The file does not match its SHA-256 or size.')
            os.replace(temporary, target)
        finally:
            Path(temporary).unlink(missing_ok=True)
    if existing:
        return existing, False
    release = SoftwareRelease(
        version=fields['version'], platform=fields['platform'], filename=fields['file'], size=fields['size'],
        sha256=fields['sha256'], manifest=manifest, signature=signature, notes=(notes or '')[:20000])
    db.session.add(release)
    db.session.commit()
    _forget_old_files(fields['platform'])
    return release, True


def _forget_old_files(platform):
    """Keep the files of the newest few versions: each is tens of megabytes."""
    releases = SoftwareRelease.query.filter_by(platform=platform).all()
    releases.sort(key=lambda release: version_tuple(release.version), reverse=True)
    for release in releases[current_app.config['SOFTWARE_RELEASES_KEPT']:]:
        release_path(release).unlink(missing_ok=True)


# ------------------------------ SIGNED LINKS ------------------------------

def _serializer(purpose):
    return URLSafeTimedSerializer(current_app.config['SECRET_KEY'], salt=f'software-{purpose}-v1')


def make_token(purpose, data):
    return _serializer(purpose).dumps(data)


def read_token(purpose, token, max_age):
    try:
        return _serializer(purpose).loads(str(token or ''), max_age=max_age)
    except BadData:
        return None


def customer_token(purpose, customer):
    return make_token(purpose, [customer.id, customer.auth_version, customer.email])


def customer_from_token(purpose, token, max_age):
    data = read_token(purpose, token, max_age)
    if not isinstance(data, list) or len(data) != 3:
        return None
    customer = db.session.get(SoftwareCustomer, data[0])
    if customer is None or customer.email != data[2]:
        return None
    return customer if hmac.compare_digest(customer.auth_version, str(data[1])) else None


def site_link(endpoint, **values):
    """A full address from SITE_URL, never from the Host header of the request."""
    path = current_app.url_map.bind('').build(endpoint, values)
    return current_app.config['SITE_URL'].rstrip('/') + path


# ------------------------------ EMAIL ------------------------------

RESEND_URL = 'https://api.resend.com/emails'


def _sender():
    config = current_app.config
    return config.get('MAIL_DEFAULT_SENDER') or config.get('BUSINESS_EMAIL')


def mail_ready():
    config = current_app.config
    return bool((config.get('RESEND_API_KEY') or config.get('MAIL_SERVER')) and _sender())


def send_mail(to, subject, body):
    """Through Resend if its key is set, otherwise through the mail server. True if it was taken."""
    config = current_app.config
    if not mail_ready():
        current_app.logger.warning('Software email not sent, RESEND_API_KEY is not set: %s', subject)
        return False
    text = f'{body.strip()}\n\n{config["BUSINESS_NAME"]}\n{config["SITE_URL"]}\n'
    if config.get('RESEND_API_KEY'):
        return _send_with_resend(to, subject, text)
    message = EmailMessage()
    message['Subject'] = subject
    message['From'] = _sender()
    message['To'] = to
    message.set_content(text)
    kind = smtplib.SMTP_SSL if config.get('MAIL_USE_SSL') else smtplib.SMTP
    try:
        with kind(config['MAIL_SERVER'], config.get('MAIL_PORT', 587), timeout=15) as smtp:
            if config.get('MAIL_USE_TLS', True) and not config.get('MAIL_USE_SSL'):
                smtp.starttls()
            if config.get('MAIL_USERNAME') and config.get('MAIL_PASSWORD'):
                smtp.login(config['MAIL_USERNAME'], config['MAIL_PASSWORD'])
            smtp.send_message(message)
    except (OSError, smtplib.SMTPException) as exc:
        current_app.logger.error('Software email "%s" failed: %s', subject, exc)
        return False
    return True


def _send_with_resend(to, subject, text):
    config, sender = current_app.config, _sender()
    if '<' not in sender:
        sender = f'{config["BUSINESS_NAME"].replace(",", "")} <{sender}>'
    try:
        answer = requests.post(
            RESEND_URL, timeout=15, allow_redirects=False,
            headers={'Authorization': f'Bearer {config["RESEND_API_KEY"]}'},
            json={'from': sender, 'to': [to], 'subject': subject, 'text': text})
    except requests.RequestException as exc:
        current_app.logger.error('Software email "%s" failed: %s', subject, type(exc).__name__)
        return False
    if not answer.ok:  # for example a domain that is not verified at Resend yet
        current_app.logger.error('Resend refused "%s": %s %s', subject, answer.status_code, answer.text[:300])
    return answer.ok


def send_license_mail(license_):
    send_mail(license_.customer.email, 'Your LamboDiag license key', f'''
Hello {license_.customer.name},

Thank you for buying LamboDiag. Your license key is:

    {license_.key}

1. Download the app from your account page: {site_link('software.account')}
2. Open it, enter the key and connect it to the car. The first Gallardo you connect is
   registered to the license once you confirm it.

The license is paid until {day(license_.paid_until)}. It renews each year until you turn that
off, which you can do at any time on the same page.
''')


def test_key_refused():
    """Stripe's test keys accept made-up cards, so the public site does not take them."""
    key = current_app.config.get('STRIPE_SECRET_KEY') or ''
    return not current_app.config['STRIPE_ALLOW_TEST_KEYS'] and key.startswith(('sk_test_', 'rk_test_'))


def software_ready():
    """What still has to be set up, in words, for the admin page."""
    config, missing = current_app.config, []
    if not config.get('STRIPE_SECRET_KEY'):
        missing.append('STRIPE_SECRET_KEY: nobody can buy a license.')
    elif test_key_refused():
        missing.append('STRIPE_SECRET_KEY is a test key: with it, a test card would buy a license. Use the live key.')
    if not config.get('STRIPE_WEBHOOK_SECRET'):
        missing.append('STRIPE_WEBHOOK_SECRET: renewals and refunds are not noticed.')
    if len(b64u_decode(config.get('SOFTWARE_LEASE_PRIVATE_KEY'))) != 32:
        missing.append('SOFTWARE_LEASE_PRIVATE_KEY: the app cannot be activated.')
    if len(b64u_decode(config.get('SOFTWARE_RELEASE_PUBLIC_KEY'))) != 32:
        missing.append('SOFTWARE_RELEASE_PUBLIC_KEY: new versions are refused.')
    if len(config.get('SOFTWARE_RELEASE_TOKEN') or '') < 32:
        missing.append('SOFTWARE_RELEASE_TOKEN: the release workflow cannot send builds.')
    if not mail_ready():
        missing.append('RESEND_API_KEY: no license keys, password resets or renewal notices are emailed. '
                       'North Carolina requires the renewal notice.')
    return missing
