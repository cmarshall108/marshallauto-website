"""Licenses of the diagnostic software: keys, leases, cars, computers and releases.

The app keeps a signed lease, so that it can be used in a garage without internet. The lease names
the computer and the cars, and lasts as long as the license: the app does not need to reach us
again to keep working, and takes a new lease whenever it is online.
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
from email.message import EmailMessage
from pathlib import Path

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
from app.utils import deliver_email, mail_ready, mail_sender

KEY_PREFIX = 'LAMBO'
KEY_ALPHABET = '23456789ABCDEFGHJKLMNPQRSTUVWXYZ'  # no 0, 1, I, O: they are misread
# The VINs of the models the app reads, by the same rules as its own (models/*/__init__.py there). A
# registered VIN cannot be changed, so one the app would not go on with is never taken.
_ANY = '[A-HJ-NPR-Z0-9]'
VIN_PATTERN = re.compile('|'.join((
    f'ZHWG{_ANY}{{13}}',  # Gallardo, 2003-08 and LP
    f'(?:ZHWB|ZA9B){_ANY}{{13}}',  # Murciélago
    f'ZA9[DER]{_ANY}{{13}}',  # Diablo
    f'ZHW(?![BG]){_ANY}{{3}}Z[DFX]{_ANY}{{9}}',  # Aventador (ZD), Huracán (ZF, ZX)
)))
# The Gallardo of 2003-08, which our own E-Gear programs are for: the tenth place is not an LP's year.
PROGRAM_VIN_PATTERN = re.compile(f'ZHWG{_ANY}{{5}}[0-8F-HJ-NPR-Z]{_ANY}{{7}}')
PROGRAM_NAME_PATTERN = re.compile(r'[A-Z0-9]{1,32}')
MODEL_NAMES = 'Gallardo, Murciélago, Diablo, Aventador and Huracán'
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
FREE_KEYS_AT_ONCE = 50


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
    """The VIN of a car the app reads, in the form the car sends it, or "" if this is not one."""
    vin = re.sub(r'[\s-]', '', str(text or '')).upper()
    return vin if VIN_PATTERN.fullmatch(vin) else ''


def version_tuple(text):
    return tuple(map(int, text.split('.'))) if VERSION_PATTERN.fullmatch(str(text or '')) else (0, 0, 0)


# ------------------------------ LICENSES ------------------------------

def create_license(customer, **fields):
    """A license with a key of its own. The caller commits."""
    license_ = SoftwareLicense(customer=customer, key=new_key(), **fields)
    db.session.add(license_)
    db.session.flush()
    return license_


def create_free_licenses(count, note=None):
    """Ordinary licenses to give away, with no customer and no order. The caller commits."""
    batch = secrets.token_hex(8)
    return [create_license(None, free_batch=batch, note=note) for _ in range(count)]


def claim_license(customer, key):
    """Put a free key into a customer's account, which then has its downloads, cars and computers."""
    try:
        license_ = find_license(key, lock=True)
    except SoftwareError:
        raise SoftwareError(
            'unknown_key', 404, 'This license key is not known. Please check it for a typing mistake.') from None
    if customer.license:
        raise SoftwareError('has_license', 409, 'Your account already has a license, and it can hold only one.')
    if license_.customer:
        raise SoftwareError('claimed', 409, 'This license key already belongs to another account.')
    require_valid(license_)
    license_.customer = customer
    try:
        db.session.commit()
    except IntegrityError:  # another key, entered by the same customer a moment ago
        db.session.rollback()
        raise SoftwareError('has_license', 409, 'Your account already has a license, and it can hold only one.') from None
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
        raise SoftwareError('expired', 402, 'This license has ended. Buy it again on our website to bring it back.')


def register_vin(license_, vin, *, typed):
    """Use one of the license's slots for a car. Registering it again costs nothing."""
    clean = normalize_vin(vin)
    if not clean:
        raise SoftwareError(
            'bad_vin', 422, f'This is not the VIN of a {MODEL_NAMES.replace(" and ", " or ")}. A VIN has 17 characters, '
                            'and a Lamborghini\u2019s starts with ZHW or ZA9. It has not been registered.')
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
    until = license_.paid_until  # no time without internet is enforced any more
    payload = b64u(json.dumps({
        'v': 1,
        'license': license_.public_id,
        'device': device.device_id,
        'vins': license_.usable_vins,
        'vin_slots': license_.vin_slots,
        'paid_until': _unix(license_.paid_until),
        'issued': _unix(now),
        'lease_until': _unix(until),
        'permanent': license_.is_permanent,
        'renews': False,  # read by versions up to 0.4.0
    }, separators=(',', ':')).encode())
    return f'{payload}.{b64u(_lease_key().sign(b"lambodiag-lease-v1." + payload.encode()))}'


# ------------------------------ PROGRAMS ------------------------------

def program_keys():
    """The keys of our own programs by name. One that is not 32 bytes long is left out."""
    entries = (entry.partition(':') for entry in (current_app.config.get('SOFTWARE_PROGRAM_KEYS') or '').split(','))
    keys = {name.strip(): key.strip() for name, _, key in entries}
    return {name: key for name, key in keys.items()
            if PROGRAM_NAME_PATTERN.fullmatch(name) and len(b64u_decode(key)) == 32}


def programs_for(license_):
    """What opens the programs that come encrypted with the app, for a license with a car they fit.

    The app keeps them with its lease, so that a car can be programmed in a garage without internet.
    """
    fits = any(PROGRAM_VIN_PATTERN.fullmatch(vin) for vin in license_.usable_vins)
    return program_keys() if fits else {}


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


def unsubscribe_link(customer):
    """Has no end and outlives a new password: whoever finds the email years later can still stop the next one."""
    return site_link('software.unsubscribe', token=make_token('unsubscribe', customer.id))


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

def send_mail(to, subject, body):
    """True if the message was taken."""
    config = current_app.config
    if not mail_ready():
        current_app.logger.warning('Software email not sent, RESEND_API_KEY is not set: %s', subject)
        return False
    message = EmailMessage()
    message['Subject'] = subject
    message['From'] = mail_sender()
    message['To'] = to
    message.set_content(f'{body.strip()}\n\n{config["BUSINESS_NAME"]}\n{config["SITE_URL"]}\n')
    try:
        deliver_email(message)
    except (OSError, smtplib.SMTPException) as exc:
        current_app.logger.error('Software email "%s" failed: %s', subject, exc)
        return False
    return True


def send_license_mail(license_):
    send_mail(license_.customer.email, 'Your LamboDiag license key', f'''
Hello {license_.customer.name},

Thank you for buying LamboDiag. Your license key is:

    {license_.key}

1. Download the app from your account page: {site_link('software.account')}
2. Open it, enter the key and connect it to the car. The first car you connect is
   registered to the license once you confirm it.

You paid once and the license stays yours. There is no subscription and nothing to renew.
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
        missing.append('STRIPE_WEBHOOK_SECRET: refunds and disputes are not noticed.')
    if len(b64u_decode(config.get('SOFTWARE_LEASE_PRIVATE_KEY'))) != 32:
        missing.append('SOFTWARE_LEASE_PRIVATE_KEY: the app cannot be activated.')
    if len(b64u_decode(config.get('SOFTWARE_RELEASE_PUBLIC_KEY'))) != 32:
        missing.append('SOFTWARE_RELEASE_PUBLIC_KEY: new versions are refused.')
    if len(config.get('SOFTWARE_RELEASE_TOKEN') or '') < 32:
        missing.append('SOFTWARE_RELEASE_TOKEN: the release workflow cannot send builds.')
    if not program_keys():
        missing.append('SOFTWARE_PROGRAM_KEYS: the app cannot open our own E-Gear program.')
    if not mail_ready():
        missing.append('RESEND_API_KEY: no license keys or password resets are emailed.')
    return missing
