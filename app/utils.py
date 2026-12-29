import os
import json
import logging
import math
import re
import secrets
import shutil
import smtplib
import subprocess
import sys
import tempfile
import time
import warnings
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from email.message import EmailMessage
from zoneinfo import ZoneInfo

import phonenumbers
import bleach
import requests
from flask import current_app, request
from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import func

try:
    from pillow_heif import register_heif_opener
    register_heif_opener(decode_threads=1)
except ImportError:  # pragma: no cover - HEIC uploads will be rejected as unreadable
    pass

HEIC_EXTENSIONS = {'heic', 'heif'}
MAX_PRIVATE_IMAGE_BYTES = 15 * 1024 * 1024
MAX_PRIVATE_IMAGE_PIXELS = 20_000_000

DEALERSHIP_TIMEZONE = ZoneInfo('America/New_York')

BLOG_ALLOWED_TAGS = {
    'a', 'blockquote', 'br', 'code', 'em', 'h2', 'h3', 'h4', 'hr',
    'li', 'ol', 'p', 'pre', 's', 'strong', 'sub', 'sup', 'u', 'ul',
}


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def sanitize_blog_html(value):
    """Keep only basic formatting tags and safe link attributes in blog content."""
    return bleach.clean(
        str(value or ''),
        tags=BLOG_ALLOWED_TAGS,
        attributes={'a': ['href', 'title']},
        protocols={'http', 'https', 'mailto'},
        strip=True,
        strip_comments=True,
    )


def dealership_now():
    """Current Sanford wall time as a naive value for local-time DB fields."""
    return datetime.now(DEALERSHIP_TIMEZONE).replace(tzinfo=None)


def dealership_today() -> date:
    """Current calendar date in Sanford, independent of the server timezone."""
    return datetime.now(DEALERSHIP_TIMEZONE).date()


WEEKDAY_NAMES = ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday')
HOURS_WEEKLY_KEY = 'business_hours_weekly'
HOURS_EXCEPTIONS_KEY = 'business_hours_exceptions'


def saved_business_hours():
    """Hours staff saved in Admin, as {'weekly': dict or None, 'exceptions': {iso date: dict}}.

    Read from the database each time, not the SiteSetting process cache: a closure
    must reach every web worker at once. Nothing saved means config applies.
    """
    raw = {}
    try:
        from app import db
        from app.models import SiteSetting
        with db.session.no_autoflush:
            raw = dict(
                db.session.query(SiteSetting.key, SiteSetting.value)
                .filter(SiteSetting.key.in_((HOURS_WEEKLY_KEY, HOURS_EXCEPTIONS_KEY))).all()
            )
    except Exception:  # error pages still need hours when the database is down
        current_app.logger.debug('Saved hours unavailable; using configured hours.')

    def load(key):
        try:
            value = json.loads(raw.get(key) or '{}')
        except ValueError:
            current_app.logger.error('Ignoring unreadable setting %s.', key)
            return {}
        return value if isinstance(value, dict) else {}

    weekly = load(HOURS_WEEKLY_KEY)
    return {
        'weekly': weekly if isinstance(weekly.get('days'), dict) else None,
        'exceptions': {
            day: item for day, item in load(HOURS_EXCEPTIONS_KEY).items() if isinstance(item, dict)
        },
    }


def _dealership_local(now=None):
    local_now = now or datetime.now(DEALERSHIP_TIMEZONE)
    if local_now.tzinfo is None:
        return local_now.replace(tzinfo=DEALERSHIP_TIMEZONE)
    return local_now.astimezone(DEALERSHIP_TIMEZONE)


def weekly_hours(now=None, saved=None):
    """Regular hours by weekday with the seasonal closing time applied, ignoring exceptions."""
    weekly = (saved or saved_business_hours())['weekly']
    if weekly:
        hours = {day: weekly['days'].get(day) or 'Closed' for day in WEEKDAY_NAMES}
        standard_close = weekly.get('standard_close')
        daylight_close = weekly.get('daylight_close')
    else:
        hours = current_app.config.get('BUSINESS_HOURS') or {}
        standard_close = current_app.config.get('BUSINESS_HOURS_STANDARD_CLOSE', '5:30 PM')
        daylight_close = current_app.config.get('BUSINESS_HOURS_DAYLIGHT_CLOSE', '6:30 PM')
    if not _dealership_local(now).dst() or not standard_close or not daylight_close:
        return dict(hours)

    adjusted = {}
    for day, value in hours.items():
        opening, separator, closing = value.rpartition('-') if isinstance(value, str) else ('', '', '')
        if separator and closing.strip().casefold() == standard_close.casefold():
            adjusted[day] = f'{opening.rstrip()} - {daylight_close}'
        else:
            adjusted[day] = value
    return adjusted


def hours_for_date(day, saved=None):
    """Hours text for one calendar date, with any closure or special hours applied."""
    saved = saved or saved_business_hours()
    exception = saved['exceptions'].get(day.isoformat()) or {}
    if exception.get('kind') == 'closed':
        return 'Closed'
    if exception.get('kind') == 'special' and exception.get('hours'):
        return exception['hours']
    # Noon avoids the DST changeover hour when choosing seasonal hours.
    noon = datetime(day.year, day.month, day.day, 12, tzinfo=DEALERSHIP_TIMEZONE)
    return weekly_hours(noon, saved).get(WEEKDAY_NAMES[day.weekday()])


def business_hours(now=None):
    """Sanford hours by weekday for display.

    A closure or special hours within the next seven days replaces that weekday's
    usual line, with its date so nobody reads it as the regular schedule.
    """
    saved = saved_business_hours()
    hours = weekly_hours(now, saved)
    if saved['exceptions']:
        today = _dealership_local(now).date()
        for offset in range(7):
            day = today + timedelta(days=offset)
            exception = saved['exceptions'].get(day.isoformat()) or {}
            if exception.get('kind') not in ('closed', 'special'):
                continue
            note = f" ({exception['note']})" if exception.get('note') else ''
            hours[WEEKDAY_NAMES[day.weekday()]] = (
                f"{hours_for_date(day, saved)}, {day.strftime('%b')} {day.day}{note}"
            )
    return hours


def dealership_open_status(now=None):
    """{'is_open', 'label'} from the posted hours, or None when they are unclear.

    Anything other than a plain range or "Closed" (for example "By appointment")
    yields None, so the site never says open without knowing it. Closures and
    special hours saved in Admin are applied.
    """
    local_now = _dealership_local(now)
    saved = saved_business_hours()
    # A week finds the next opening unless saved closures push it further out.
    for offset in range(60 if saved['exceptions'] else 8):
        day = local_now.date() + timedelta(days=offset)
        value = hours_for_date(day, saved)
        if not isinstance(value, str) or not value.strip():
            return None
        if value.strip().lower() == 'closed':
            continue
        parsed = _parse_hours_range(value)
        if not parsed or parsed[0] >= parsed[1]:
            return None
        opens, closes = (datetime.strptime(part, '%H:%M').time() for part in parsed)
        if offset == 0:
            if opens <= local_now.time() < closes:
                return {'is_open': True, 'label': f'Open until {_clock(closes)}'}
            if local_now.time() >= closes:
                continue
        when = 'today' if offset == 0 else 'tomorrow' if offset == 1 else WEEKDAY_NAMES[day.weekday()]
        if offset > 7:
            when = f"{when}, {day.strftime('%B')} {day.day}"
        return {'is_open': False, 'label': f'Opens {when} at {_clock(opens)}'}
    return None


def _clock(value):
    return value.strftime('%I:%M %p').lstrip('0')


def straight_line_miles(start, end):
    """Great-circle miles between two (latitude, longitude) pairs, or None."""
    try:
        lat1, lon1, lat2, lon2 = (math.radians(float(v)) for v in (*start, *end))
    except (TypeError, ValueError):
        return None
    half = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )
    return 3958.8 * 2 * math.asin(math.sqrt(half))


def to_dealership_time(value):
    """Convert a UTC timestamp to Sanford time; naive stored timestamps are UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(DEALERSHIP_TIMEZONE)


def dealership_local_to_utc(value: datetime) -> datetime:
    """Convert a Sanford wall time to naive UTC for comparisons with DB timestamps."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=DEALERSHIP_TIMEZONE)
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def format_phone_number(phone, region='US'):
    """Format valid phone numbers for display while preserving unparseable input."""
    value = (phone or '').strip()
    if not value:
        return ''
    try:
        parsed = phonenumbers.parse(value, region)
    except phonenumbers.NumberParseException:
        return value
    if not phonenumbers.is_valid_number(parsed):
        return value
    style = (
        phonenumbers.PhoneNumberFormat.NATIONAL
        if parsed.country_code == 1
        else phonenumbers.PhoneNumberFormat.INTERNATIONAL
    )
    return phonenumbers.format_number(parsed, style)


def normalize_phone_e164(phone, region='US'):
    """Return E.164 for valid numbers, otherwise None (for SMS providers)."""
    value = (phone or '').strip()
    if not value:
        return None
    try:
        parsed = phonenumbers.parse(value, region)
    except phonenumbers.NumberParseException:
        return None
    if not phonenumbers.is_valid_number(parsed):
        return None
    return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)


def format_email_address(email):
    """Normalize email casing/domain; return '' when empty, original strip on failure."""
    value = (email or '').strip()
    if not value:
        return ''
    try:
        from email_validator import EmailNotValidError, validate_email
        result = validate_email(value, check_deliverability=False)
        return result.normalized
    except Exception:
        # Keep a best-effort lowercase address when the library rejects edge cases.
        return value.lower()


def allowed_file(filename, allowed_extensions):
    return bool(filename) and '.' in filename and \
        filename.rsplit('.', 1)[1].lower() in allowed_extensions


def client_ip():
    forwarded = request.headers.get('X-Forwarded-For', '')
    if forwarded:
        return forwarded.split(',')[0].strip()
    real_ip = request.headers.get('X-Real-IP', '').strip()
    if real_ip:
        return real_ip
    return request.remote_addr or 'unknown'


def rate_limit_exceeded(bucket_key, limit, window_seconds):
    """Shared sliding-window limiter when Redis is configured; otherwise per process."""
    from app.platform import rate_limit_exceeded as shared_rate_limit
    return shared_rate_limit(bucket_key, limit, window_seconds)


def _validate_image_magic(file_obj):
    """Ensure uploaded bytes are a real image via Pillow."""
    pos = file_obj.tell()
    try:
        file_obj.seek(0)
        img = Image.open(file_obj)
        img.verify()
        file_obj.seek(0)
        return True
    except (UnidentifiedImageError, OSError, ValueError):
        try:
            file_obj.seek(pos)
        except Exception:
            pass
        return False


def _validate_pdf_magic(file_obj):
    pos = file_obj.tell()
    try:
        file_obj.seek(0)
        header = file_obj.read(5)
        file_obj.seek(0)
        return header == b'%PDF-'
    except Exception:
        try:
            file_obj.seek(pos)
        except Exception:
            pass
        return False


def save_uploaded_image(file_obj, subfolder='vehicles', width=None, quality=None):
    """Save a normalized image; isolate native HEIC decoding from the caller."""
    if file_obj and getattr(file_obj, 'filename', None) and \
            allowed_file(file_obj.filename, HEIC_EXTENSIONS):
        return _save_heic_isolated(file_obj, subfolder, width, quality)
    return _save_uploaded_image_in_process(file_obj, subfolder, width, quality)


def _save_heic_isolated(file_obj, subfolder, width, quality):
    """Keep native HEIC decoding and its allocations out of the web process."""
    folder = os.path.join(current_app.config['PRIVATE_UPLOAD_FOLDER'], 'image_conversion')
    os.makedirs(folder, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder) as staging:
        source_path = os.path.join(staging, 'input.heic')
        file_obj.save(source_path)
        settings = {
            'UPLOAD_FOLDER': staging,
            'ALLOWED_IMAGE_EXTENSIONS': list(current_app.config['ALLOWED_IMAGE_EXTENSIONS']),
            'IMAGE_WIDTHS': current_app.config.get('IMAGE_WIDTHS', {}),
            'IMAGE_QUALITY': quality or current_app.config.get('IMAGE_QUALITY', 85),
            'HEIC_CONVERSION_MEMORY_MB': current_app.config.get('HEIC_CONVERSION_MEMORY_MB', 512),
        }
        try:
            result = subprocess.run(
                [sys.executable, '-m', 'app.image_upload_worker', source_path,
                 json.dumps(settings), str(width or settings['IMAGE_WIDTHS'].get('detail', 1200))],
                cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                capture_output=True, text=True,
                timeout=current_app.config.get('HEIC_CONVERSION_TIMEOUT', 45),
            )
            if result.returncode != 0:
                current_app.logger.error(
                    'HEIC conversion failed for %s (exit %s): %s',
                    file_obj.filename, result.returncode, result.stderr[-2000:],
                )
                return None, None, None
            metadata = json.loads(result.stdout)
            filename = metadata['filename']
            output_folder = os.path.join(staging, 'converted')
            destination = os.path.join(current_app.config['UPLOAD_FOLDER'], subfolder)
            os.makedirs(destination, exist_ok=True)
            for name in os.listdir(output_folder):
                os.replace(os.path.join(output_folder, name), os.path.join(destination, name))
            return filename, metadata['width'], metadata['height']
        except (subprocess.SubprocessError, OSError, ValueError, KeyError) as exc:
            current_app.logger.error('HEIC conversion failed for %s: %s', file_obj.filename, exc)
            return None, None, None


def _save_uploaded_image_in_process(file_obj, subfolder='vehicles', width=None, quality=None):
    """Save and resize an uploaded image, returning (filename, width, height) or (None, None, None)."""
    if not file_obj or not getattr(file_obj, 'filename', None):
        return None, None, None

    if not allowed_file(file_obj.filename, current_app.config['ALLOWED_IMAGE_EXTENSIONS']):
        return None, None, None

    if not _validate_image_magic(file_obj):
        current_app.logger.warning('Rejected non-image upload: %s', file_obj.filename)
        return None, None, None

    ext = file_obj.filename.rsplit('.', 1)[1].lower()
    # Browsers can't display HEIC, so store it (and plain .jpeg) as .jpg
    if ext == 'jpeg' or ext in HEIC_EXTENSIONS:
        ext = 'jpg'

    width = width or current_app.config.get('IMAGE_WIDTHS', {}).get('detail', 1200)
    quality = quality or current_app.config.get('IMAGE_QUALITY', 85)

    filename = f"{utcnow().strftime('%Y%m%d%H%M%S')}_{secrets.token_hex(6)}.{ext}"
    upload_path = os.path.join(current_app.config['UPLOAD_FOLDER'], subfolder)
    os.makedirs(upload_path, exist_ok=True)
    full_path = os.path.join(upload_path, filename)

    try:
        with Image.open(file_obj) as source:
            img = _normalize_image(source, width)
            try:
                save_kwargs = {'optimize': True}
                if ext in ('jpg', 'jpeg', 'webp'):
                    save_kwargs['quality'] = quality
                if ext == 'webp':
                    save_kwargs['method'] = 6

                img.save(full_path, **save_kwargs)
                _save_image_variants(img, upload_path, filename)
                return filename, img.width, img.height
            finally:
                if img is not source:
                    img.close()
    except Exception as e:
        current_app.logger.error('Image save failed: %s', e)
        return None, None, None


def _normalize_image(img, width):
    """Apply EXIF rotation, flatten to RGB, and cap the width."""
    # Shrink before rotation/color conversion to avoid full-resolution copies.
    rotated = img.getexif().get(274) in (5, 6, 7, 8)
    oriented_width = img.height if rotated else img.width
    if oriented_width > width:
        ratio = width / float(oriented_width)
        target = (max(1, int(img.width * ratio)), max(1, int(img.height * ratio)))
        img.thumbnail(target, Image.Resampling.LANCZOS)
    ImageOps.exif_transpose(img, in_place=True)
    if img.mode in ('RGBA', 'P', 'LA'):
        background = Image.new('RGB', img.size, (255, 255, 255))
        if img.mode == 'P':
            img = img.convert('RGBA')
        alpha = img.split()[-1] if img.mode in ('RGBA', 'LA') else None
        background.paste(img, mask=alpha)
        img = background
    elif img.mode != 'RGB':
        img = img.convert('RGB')

    if img.width > width:
        ratio = width / float(img.width)
        new_height = max(1, int(img.height * ratio))
        img = img.resize((width, new_height), Image.Resampling.LANCZOS)
    return img


def convert_heic_vehicle_images(dry_run=False):
    """Re-encode stored HEIC/HEIF vehicle photos as JPEG and repoint their DB rows."""
    from app import db
    from app.admin import _delete_vehicle_image_file
    from app.highlight_jobs import enqueue_image_highlight_job
    from app.models import VehicleImage

    stats = {'found': 0, 'converted': 0, 'failed': 0}
    upload_path = os.path.join(current_app.config['UPLOAD_FOLDER'], 'vehicles')
    width = current_app.config.get('IMAGE_WIDTHS', {}).get('detail', 1200)
    quality = current_app.config.get('IMAGE_QUALITY', 85)
    highlights_on = current_app.config.get('PHOTO_HIGHLIGHTS_ENABLED', True)

    candidates = VehicleImage.query.filter(func.lower(VehicleImage.filename).like('%.hei_')).all()
    for image in candidates:
        old_name = os.path.basename(image.filename or '')
        if '.' not in old_name or old_name.rsplit('.', 1)[1].lower() not in HEIC_EXTENSIONS:
            continue
        stats['found'] += 1
        if dry_run:
            continue

        new_name = f"{old_name.rsplit('.', 1)[0]}.jpg"
        if os.path.exists(os.path.join(upload_path, new_name)):
            new_name = f"{utcnow().strftime('%Y%m%d%H%M%S')}_{secrets.token_hex(6)}.jpg"
        try:
            with Image.open(os.path.join(upload_path, old_name)) as src:
                img = _normalize_image(src, width)
                try:
                    img.save(os.path.join(upload_path, new_name), format='JPEG', quality=quality, optimize=True)
                    _save_image_variants(img, upload_path, new_name)
                    image_width, image_height = img.size
                finally:
                    if img is not src:
                        img.close()
        except Exception as exc:
            current_app.logger.error('HEIC conversion failed for image %s (%s): %s', image.id, old_name, exc)
            stats['failed'] += 1
            continue

        image.filename = new_name
        image.width, image.height = image_width, image_height
        requeue = highlights_on and image.highlight_status in ('pending', 'failed')
        if requeue:
            image.highlight_status = 'pending'
            image.highlight_error = None
        db.session.commit()
        _delete_vehicle_image_file(VehicleImage(filename=old_name))
        stats['converted'] += 1

        if requeue:
            try:
                enqueue_image_highlight_job(image.id, force=True)
            except Exception as exc:
                current_app.logger.warning('Failed to enqueue highlight job for image %s: %s', image.id, exc)
    return stats


def _save_image_variants(img, upload_path, filename):
    """Write resized and modern-format variants used by listing cards."""
    name, ext = filename.rsplit('.', 1)
    widths = current_app.config.get('IMAGE_WIDTHS', {})
    quality = current_app.config.get('IMAGE_QUALITY', 85)
    for label, target_w in widths.items():
        if label == 'detail':
            continue
        if img.width <= target_w:
            continue
        ratio = target_w / float(img.width)
        new_h = max(1, int(img.height * ratio))
        variant = img.resize((target_w, new_h), Image.Resampling.LANCZOS)
        variant_name = f'{name}_{label}.{ext}'
        kwargs = {'optimize': True}
        if ext in ('jpg', 'jpeg', 'webp'):
            kwargs['quality'] = quality
        try:
            variant.save(os.path.join(upload_path, variant_name), **kwargs)
            if ext in ('jpg', 'jpeg'):
                variant.save(
                    os.path.join(upload_path, f'{name}_{label}.webp'),
                    format='WEBP', quality=quality, method=4,
                )
        except Exception as e:
            current_app.logger.warning('Variant save failed (%s): %s', label, e)
        finally:
            variant.close()


def save_uploaded_pdf(file_obj):
    if not file_obj or not getattr(file_obj, 'filename', None):
        return None
    if not allowed_file(file_obj.filename, current_app.config['ALLOWED_PDF_EXTENSIONS']):
        return None
    if not _validate_pdf_magic(file_obj):
        current_app.logger.warning('Rejected non-PDF upload: %s', file_obj.filename)
        return None

    filename = f"{utcnow().strftime('%Y%m%d%H%M%S')}_{secrets.token_hex(6)}.pdf"
    upload_path = os.path.join(current_app.config['UPLOAD_FOLDER'], 'carfax')
    os.makedirs(upload_path, exist_ok=True)
    full_path = os.path.join(upload_path, filename)
    file_obj.save(full_path)
    return filename


def _save_private_image_bytes(raw_bytes, subfolder):
    """Validate, normalize, and securely save an image outside the public static tree."""
    import io

    if len(raw_bytes) > MAX_PRIVATE_IMAGE_BYTES:
        current_app.logger.warning('Rejected private image exceeding byte limit')
        return None
    path = None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw_bytes)) as source:
                if source.width * source.height > MAX_PRIVATE_IMAGE_PIXELS:
                    current_app.logger.warning('Rejected private image exceeding pixel limit')
                    return None
                source.verify()
            with Image.open(io.BytesIO(raw_bytes)) as source:
                img = ImageOps.exif_transpose(source)
                try:
                    img.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
                    converted = img.convert('RGB')
                    try:
                        filename = f"{utcnow().strftime('%Y%m%d%H%M%S')}_{secrets.token_hex(8)}.jpg"
                        upload_path = os.path.join(current_app.config['PRIVATE_UPLOAD_FOLDER'], subfolder)
                        os.makedirs(upload_path, mode=0o700, exist_ok=True)
                        destination = os.path.join(upload_path, filename)
                        fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                        path = destination
                        with os.fdopen(fd, 'wb') as output:
                            converted.save(
                                output, format='JPEG', quality=85, optimize=True,
                                exif=b'', icc_profile=None,
                            )
                    finally:
                        converted.close()
                finally:
                    img.close()
        return filename
    except (
        UnidentifiedImageError, OSError, ValueError,
        Image.DecompressionBombError, Image.DecompressionBombWarning,
    ):
        current_app.logger.warning('Private image rejected or could not be saved', exc_info=True)
        if path and os.path.exists(path):
            os.remove(path)
        return None


def _save_license_image_bytes(raw_bytes):
    """Shared save path for license images, whatever the source (file or camera capture)."""
    return _save_private_image_bytes(raw_bytes, 'licenses')


def save_uploaded_license_image(file_obj):
    """Save a driver's license photo/scan uploaded as a regular file field."""
    if not file_obj or not getattr(file_obj, 'filename', None):
        return None
    if not allowed_file(file_obj.filename, current_app.config['ALLOWED_IMAGE_EXTENSIONS']):
        current_app.logger.warning('Rejected unsupported private ID image extension')
        return None
    file_obj.seek(0)
    return _save_license_image_bytes(file_obj.read(MAX_PRIVATE_IMAGE_BYTES + 1))


MAX_SALE_DOCUMENT_BYTES = 25 * 1024 * 1024
SALE_DOCUMENT_IMAGE_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp', 'heic', 'heif', 'tif', 'tiff', 'bmp'}


def _sale_document_extension(filename):
    if not filename or '.' not in filename:
        return ''
    return filename.rsplit('.', 1)[1].lower()


def save_sale_document_bytes(raw_bytes, extension):
    """Store one private sale scan. Images are normalized; PDFs keep their bytes."""
    extension = (extension or '').lower().lstrip('.')
    if extension == 'pdf':
        if len(raw_bytes) > MAX_SALE_DOCUMENT_BYTES or not raw_bytes.startswith(b'%PDF-'):
            current_app.logger.warning('Rejected invalid private sale PDF')
            return None
        filename = f"{utcnow().strftime('%Y%m%d%H%M%S')}_{secrets.token_hex(8)}.pdf"
        content_type = 'application/pdf'
        payload = raw_bytes
    elif extension in SALE_DOCUMENT_IMAGE_EXTENSIONS:
        filename = _save_private_image_bytes(raw_bytes, 'sale_documents')
        return (filename, 'image/jpeg') if filename else None
    else:
        return None

    upload_path = os.path.join(current_app.config['PRIVATE_UPLOAD_FOLDER'], 'sale_documents')
    os.makedirs(upload_path, mode=0o700, exist_ok=True)
    destination = os.path.join(upload_path, filename)
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'wb') as output:
            output.write(payload)
    except Exception:
        if os.path.exists(destination):
            os.remove(destination)
        raise
    return filename, content_type


def save_uploaded_sale_document(file_obj):
    """Save a document produced by a selected printer/scanner."""
    if not file_obj or not getattr(file_obj, 'filename', None):
        return None
    extension = _sale_document_extension(file_obj.filename)
    file_obj.seek(0)
    saved = save_sale_document_bytes(file_obj.read(MAX_SALE_DOCUMENT_BYTES + 1), extension)
    if not saved:
        current_app.logger.warning('Rejected unsupported sale document upload')
    return saved


def save_sale_document_data_url(data_url):
    """Save a scan captured from the printer selected on this computer."""
    import base64

    if not data_url or not isinstance(data_url, str) or not data_url.startswith('data:'):
        return None
    header, separator, encoded = data_url.partition(',')
    if not separator:
        return None
    extension = 'pdf' if header.startswith('data:application/pdf') else 'jpg' if header.startswith('data:image/') else ''
    if not extension:
        return None
    try:
        raw_bytes = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError):
        return None
    return save_sale_document_bytes(raw_bytes, extension)


def delete_sale_document(filename):
    if not filename:
        return
    path = os.path.join(
        current_app.config['PRIVATE_UPLOAD_FOLDER'], 'sale_documents', os.path.basename(filename),
    )
    try:
        os.remove(path)
    except FileNotFoundError:
        current_app.logger.warning('Sale document already missing: %s', filename)
    except OSError:
        current_app.logger.exception('Could not delete sale document: %s', filename)
        raise


def save_uploaded_receipt_image(file_obj):
    """Store a receipt photo privately as a normalized JPEG."""
    if not file_obj or not getattr(file_obj, 'filename', None):
        return None
    if not allowed_file(file_obj.filename, current_app.config['ALLOWED_IMAGE_EXTENSIONS']):
        current_app.logger.warning('Rejected unsupported receipt image extension')
        return None
    file_obj.seek(0)
    return _save_private_image_bytes(
        file_obj.read(MAX_PRIVATE_IMAGE_BYTES + 1), 'rebuild_receipts',
    )


def save_license_image_data_url(data_url):
    """Save a driver's license photo captured in-browser (getUserMedia -> canvas -> base64 data URL)."""
    import base64

    if not data_url or not isinstance(data_url, str) or not data_url.startswith('data:image/'):
        return None
    try:
        header, encoded = data_url.split(',', 1)
        raw_bytes = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError):
        return None
    # Reasonable cap so a rogue/huge payload can't be posted as "base64 text"
    if len(raw_bytes) > 15 * 1024 * 1024:
        return None
    return _save_license_image_bytes(raw_bytes)


def delete_license_image(filename):
    if not filename:
        return
    try:
        path = os.path.join(current_app.config['PRIVATE_UPLOAD_FOLDER'], 'licenses', os.path.basename(filename))
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def delete_receipt_image(filename):
    if not filename:
        return
    path = os.path.join(
        current_app.config['PRIVATE_UPLOAD_FOLDER'],
        'rebuild_receipts',
        os.path.basename(filename),
    )
    try:
        os.remove(path)
    except FileNotFoundError:
        current_app.logger.warning('Receipt image already missing: %s', filename)
    except OSError:
        current_app.logger.exception('Could not delete receipt image: %s', filename)
        raise


def slugify(text):
    text = str(text).lower().strip()
    text = re.sub(r'[^\w\s-]', '', text)
    text = re.sub(r'[\s_-]+', '-', text)
    text = re.sub(r'^-+|-+$', '', text)
    return text


def format_price(value):
    try:
        return f"${int(float(value)):,}"
    except (TypeError, ValueError):
        return '$0'


def format_currency(value):
    try:
        amount = Decimal(str(value)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        return f"${amount:,.2f}"
    except (InvalidOperation, TypeError, ValueError):
        return '$0.00'


def format_mileage(value):
    try:
        return f"{int(value):,} mi"
    except (TypeError, ValueError):
        return '0 mi'


def format_mileage_badge(value):
    try:
        miles = int(value)
    except (TypeError, ValueError):
        return format_mileage(value)
    if miles < 1000:
        return format_mileage(miles)
    return f'{miles // 1000}K Miles'


# Used-car retail cue: under this odometer reading shows a "LOW MILES!" badge.
LOW_MILEAGE_THRESHOLD = 75000
OLDER_VEHICLE_AGE_YEARS = 8
OLDER_VEHICLE_LOW_MILEAGE_THRESHOLD = 100000


def is_low_mileage(
    value,
    threshold: int = LOW_MILEAGE_THRESHOLD,
    year: int | None = None,
) -> bool:
    """True for under-threshold mileage, or under 100k on vehicles over 8 years old."""
    try:
        miles = int(value)
    except (TypeError, ValueError):
        return False
    if miles < 0:
        return False
    if miles < int(threshold):
        return True
    try:
        vehicle_year = int(year)
    except (TypeError, ValueError):
        return False
    is_older_vehicle = dealership_today().year - vehicle_year > OLDER_VEHICLE_AGE_YEARS
    return is_older_vehicle and miles < OLDER_VEHICLE_LOW_MILEAGE_THRESHOLD


def parse_optional_int(value):
    """Coerce form/query values to int or None safely."""
    if value is None or value == '':
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def is_safe_redirect(target):
    """Allow only relative same-host redirects (prevent open redirect)."""
    if not target or not isinstance(target, str):
        return False

    from urllib.parse import unquote, urlparse

    candidate = target.strip()
    if not candidate:
        return False
    if any(ch in candidate for ch in '\x00\r\n'):
        return False

    decoded = unquote(candidate)
    if '\\' in candidate or '\\' in decoded:
        return False
    if decoded.startswith('//') or decoded.startswith('\\\\'):
        return False

    ref = urlparse(request.host_url)
    test = urlparse(candidate)

    if not test.netloc and not test.scheme:
        return test.path.startswith('/') and not test.path.startswith('//')

    return test.scheme in ('http', 'https') and ref.netloc == test.netloc


def sanitize_gsc_tag(raw):
    """
    Allow only a Google site-verification meta tag (or bare content token).
    Prevents stored XSS via admin settings.
    """
    if not raw:
        return ''
    raw = raw.strip()
    # Bare verification token
    if re.fullmatch(r'[A-Za-z0-9_-]{10,100}', raw):
        return f'<meta name="google-site-verification" content="{raw}">'
    match = re.fullmatch(
        r'<meta\s+name=["\']google-site-verification["\']\s+content=["\']([A-Za-z0-9_-]{10,100})["\']\s*/?>',
        raw,
        flags=re.IGNORECASE,
    )
    if match:
        token = match.group(1)
        return f'<meta name="google-site-verification" content="{token}">'
    return ''


RESEND_URL = 'https://api.resend.com/emails'


class EmailRefused(smtplib.SMTPException):
    """Resend did not take the message. `code` is its name for the reason."""

    def __init__(self, status, code='', detail=''):
        super().__init__(f'Resend answered {status} {code}: {detail}'.strip())
        self.code = code

    @property
    def over_quota(self):
        return self.code in ('daily_quota_exceeded', 'monthly_quota_exceeded')


def mail_sender():
    config = current_app.config
    return config.get('MAIL_DEFAULT_SENDER') or config.get('BUSINESS_EMAIL') or ''


def mail_ready():
    config = current_app.config
    return bool((config.get('RESEND_API_KEY') or config.get('MAIL_SERVER')) and mail_sender())


def deliver_email(message):
    """Send one message through Resend, or through the mail server if there is no Resend key: plain text, or plain text
    with the same as HTML beside it.

    Raises OSError or smtplib.SMTPException if it was not accepted.
    """
    if current_app.config.get('RESEND_API_KEY'):
        _deliver_with_resend(message)
    else:
        _deliver_with_smtp(message)


def _deliver_with_resend(message):
    config = current_app.config
    sender = str(message['From'])
    if '<' not in sender and config.get('BUSINESS_NAME'):
        sender = f'{config["BUSINESS_NAME"].replace(",", "")} <{sender}>'
    body = {'from': sender, 'to': [str(message['To'])], 'subject': str(message['Subject']),
            'text': message.get_body(('plain',)).get_content()}
    html = message.get_body(('html',))
    if html is not None:
        body['html'] = html.get_content()
    if message['List-Unsubscribe']:
        body['headers'] = {'List-Unsubscribe': str(message['List-Unsubscribe'])}
    for wait in (1, 2, None):
        answer = requests.post(
            RESEND_URL, json=body, timeout=10, allow_redirects=False,
            headers={'Authorization': f'Bearer {config["RESEND_API_KEY"]}'})
        if answer.status_code == 200:
            return
        try:
            reason = answer.json()
            code, detail = str(reason.get('name') or ''), str(reason.get('message') or '')[:200]
        except (ValueError, AttributeError):
            code = detail = ''
        if code != 'rate_limit_exceeded' or wait is None:
            raise EmailRefused(answer.status_code, code, detail)
        time.sleep(wait)  # too many in one second, which the monthly outreach can reach


def _deliver_with_smtp(message):
    config = current_app.config
    server, port = config.get('MAIL_SERVER'), config.get('MAIL_PORT', 587)
    use_ssl = config.get('MAIL_USE_SSL', False)
    username = config.get('MAIL_USERNAME') or None
    password = config.get('MAIL_PASSWORD') or None
    smtp_cls = smtplib.SMTP_SSL if use_ssl else smtplib.SMTP
    accepted = False
    try:
        with smtp_cls(server, port, timeout=10) as smtp:
            if not use_ssl and config.get('MAIL_USE_TLS', True):
                smtp.starttls()
            if username and password:
                smtp.login(username, password)
            smtp.send_message(message)
            accepted = True
    except (OSError, smtplib.SMTPException):
        # A failed goodbye after the server took the message is not a failed send.
        if not accepted:
            raise


def notify_new_lead(lead):
    """Optionally email staff about a new lead when email is configured."""
    recipient = current_app.config.get('BUSINESS_EMAIL')
    if not current_app.config.get('SEND_LEAD_EMAIL') or not mail_ready() or not recipient:
        return
    try:
        msg = EmailMessage()
        msg['Subject'] = f"New lead from {lead.name}"
        msg['From'] = mail_sender()
        msg['To'] = recipient
        body = (
            f"Name: {lead.name}\n"
            f"Email: {lead.email}\n"
            f"Phone: {lead.phone or 'N/A'}\n"
            f"Source: {lead.source}\n"
            f"Vehicle ID: {lead.vehicle_id or 'N/A'}\n\n"
            f"{lead.message or ''}\n"
        )
        msg.set_content(body)
        deliver_email(msg)
    except Exception as e:
        current_app.logger.error('Lead email failed: %s', e)


_YOUTUBE_RE = re.compile(
    r'(?:youtube\.com/(?:watch\?v=|embed/|shorts/)|youtu\.be/)([A-Za-z0-9_-]{6,20})'
)
_VIMEO_RE = re.compile(r'vimeo\.com/(?:video/)?(\d+)')


# Public model reviews, not reviews of a specific lot car. Only verified,
# still-public videos are listed. Unmatched year/make/model pairs render nothing.
MODEL_REVIEW_VIDEOS = {
    (2016, 'kia', 'forte'): {
        'video_id': 'IoYebZDP07U',
        'title': '2016 Kia Forte - Review and Road Test',
        'source': 'Kelley Blue Book',
        'year_label': '2016',
    },
    (2015, 'genesis', 'g80'): {
        'video_id': 'fFU-tnQXVIA',
        'title': '2015 Hyundai Genesis V8 and V6 Review',
        'source': 'savagegeese',
        'year_label': '2015',
    },
    (2015, 'hyundai', 'genesis'): {
        'video_id': 'fFU-tnQXVIA',
        'title': '2015 Hyundai Genesis V8 and V6 Review',
        'source': 'savagegeese',
        'year_label': '2015',
    },
    (2010, 'bmw', '328i'): {
        'video_id': 'NVt3t3Ov8mQ',
        'title': 'BMW 328i Review',
        'source': 'Everyday Driver',
        'year_label': '2010',
    },
    (2010, 'lincoln', 'town car'): {
        'video_id': 'Jq-TWBhhWYE',
        'title': 'Lincoln Town Car Signature Series Review',
        'source': 'TFLclassics',
        'year_label': '2010',
    },
    (2009, 'audi', 'a5'): {
        'video_id': 'A498w5NE4IQ',
        'title': '2009 Audi A5 & S5 Review',
        'source': 'Kelley Blue Book',
        'year_label': '2009',
    },
    (2007, 'lamborghini', 'gallardo'): {
        'video_id': 'QAI8XE2BKw4',
        'title': 'Lamborghini Gallardo Review',
        'source': 'Doug DeMuro',
        'year_label': '2007',
    },
    (2005, 'nissan', '350z'): {
        'video_id': '7FNug8F481w',
        'title': 'Nissan 350Z Review',
        'source': 'Doug DeMuro',
        'year_label': '2005',
    },
    (2018, 'buick', 'regal'): {
        'video_id': 'wb1sY98tjmY',
        'title': '2018 Buick Regal Sportback Review',
        'source': 'Redline Reviews',
        'year_label': '2018',
    },
    (2018, 'buick', 'regal sportback'): {
        'video_id': 'wb1sY98tjmY',
        'title': '2018 Buick Regal Sportback Review',
        'source': 'Redline Reviews',
        'year_label': '2018',
    },
    (2015, 'ford', 'taurus'): {
        'video_id': '1OqQ7St4eJs',
        'title': '2015 Ford Taurus - Review and Road Test',
        'source': 'Kelley Blue Book',
        'year_label': '2015',
    },
    (2012, 'dodge', 'challenger'): {
        'video_id': 'nPB54IhpYNE',
        'title': '2012 Dodge Challenger Review',
        'source': 'Matt Maran Motoring',
        'year_label': '2012',
    },
    (2012, 'hyundai', 'sonata'): {
        'video_id': '-Ufk9njd0Aw',
        'title': '2012 Hyundai Sonata Review',
        'source': 'Edmunds',
        'year_label': '2012',
    },
    (2011, 'ford', 'taurus'): {
        'video_id': 't-VeYcEjgkY',
        'title': '2010-2012 Ford Taurus Road Test',
        'source': 'Consumer Reports',
        'year_label': '2011',
    },
    (2011, 'mazda', 'mazda3'): {
        'video_id': '55K4_LogzHo',
        'title': '2010 Mazda3 Road Test',
        'source': 'MotorWeek',
        'year_label': '2010-2011',
    },
    (2011, 'mazda', '3'): {
        'video_id': '55K4_LogzHo',
        'title': '2010 Mazda3 Road Test',
        'source': 'MotorWeek',
        'year_label': '2010-2011',
    },
    (2006, 'scion', 'xa'): {
        'video_id': 'Tl0pir91Dk8',
        'title': '2006 Scion xA Review',
        'source': 'Shooting Cars',
        'year_label': '2006',
    },
    (2006, 'toyota', 'scion xa'): {
        'video_id': 'Tl0pir91Dk8',
        'title': '2006 Scion xA Review',
        'source': 'Shooting Cars',
        'year_label': '2006',
    },
}


def model_review_video(year, make, model):
    """Return a verified public model-review embed, or None.

    This is a review of the year/make/model, never of the specific vehicle.
    """
    if year is None or not make or not model:
        return None
    key = (int(year), str(make).strip().lower(), str(model).strip().lower())
    entry = MODEL_REVIEW_VIDEOS.get(key)
    if not entry:
        return None
    video_id = entry['video_id']
    return {
        'kind': 'youtube',
        'video_id': video_id,
        'embed_url': f'https://www.youtube-nocookie.com/embed/{video_id}',
        'watch_url': f'https://www.youtube.com/watch?v={video_id}',
        'thumbnail_url': f'https://i.ytimg.com/vi/{video_id}/hqdefault.jpg',
        'title': entry['title'],
        'source': entry['source'],
        'year_label': entry['year_label'],
    }


def parse_video_url(raw_url):
    """Classify a vehicle walkaround video URL for safe embedding.

    Returns {'kind': 'youtube'|'vimeo'|'file', 'embed_url': str, 'video_id': str|None} or None.
    """
    if not raw_url:
        return None
    url = raw_url.strip()
    if not url:
        return None
    match = _YOUTUBE_RE.search(url)
    if match:
        return {
            'kind': 'youtube',
            'embed_url': f'https://www.youtube-nocookie.com/embed/{match.group(1)}',
            'video_id': match.group(1),
        }
    match = _VIMEO_RE.search(url)
    if match:
        return {
            'kind': 'vimeo',
            'embed_url': f'https://player.vimeo.com/video/{match.group(1)}',
            'video_id': match.group(1),
        }
    # Locally-stored (self-hosted, compressed) video — relative /static/... path, no scheme.
    if url.startswith('/') and url.lower().endswith(('.mp4', '.webm', '.ogg', '.mov', '.m4v')):
        return {'kind': 'file', 'embed_url': url, 'video_id': None}
    from urllib.parse import urlparse
    parsed = urlparse(url)
    if parsed.scheme in ('http', 'https') and parsed.path.lower().endswith(('.mp4', '.webm', '.ogg', '.mov', '.m4v')):
        return {'kind': 'file', 'embed_url': url, 'video_id': None}
    return None


ALLOWED_VIDEO_EXTENSIONS = {'mp4', 'webm', 'mov', 'm4v'}
# Heavy compression target: this VPS has very limited disk space. Favor small files
# over quality — 854px-wide H.264, low bitrate, mono audio. Fine for a short walkaround clip.
VIDEO_MAX_WIDTH = 854
VIDEO_CRF = 32
VIDEO_AUDIO_BITRATE = '64k'


def _ffmpeg_path():
    system_ffmpeg = shutil.which('ffmpeg')
    if system_ffmpeg:
        return system_ffmpeg
    try:
        from imageio_ffmpeg import get_ffmpeg_exe
        return get_ffmpeg_exe()
    except (ImportError, RuntimeError) as exc:
        logging.getLogger(__name__).error('No system or bundled FFmpeg available: %s', exc)
        return None


def save_uploaded_video(file_obj, subfolder='vehicles/videos'):
    """Save an uploaded walkaround video, heavily compressed via ffmpeg.

    Returns the stored filename, or None if the upload was rejected/failed
    (missing/invalid file, or ffmpeg unavailable/failed — caller should flash a
    message rather than silently keeping an uncompressed file on a low-disk VPS).
    """
    if not file_obj or not getattr(file_obj, 'filename', None):
        return None
    if not allowed_file(file_obj.filename, ALLOWED_VIDEO_EXTENSIONS):
        return None

    ffmpeg = _ffmpeg_path()
    if not ffmpeg:
        current_app.logger.error(
            'ffmpeg not found on PATH — refusing to store an uncompressed video (disk space is limited).'
        )
        return None

    upload_path = os.path.join(current_app.config['UPLOAD_FOLDER'], subfolder)
    os.makedirs(upload_path, exist_ok=True)

    token = f"{utcnow().strftime('%Y%m%d%H%M%S')}_{secrets.token_hex(6)}"
    ext = file_obj.filename.rsplit('.', 1)[1].lower()
    raw_path = os.path.join(upload_path, f'{token}_raw.{ext}')
    final_name = f'{token}.mp4'
    final_path = os.path.join(upload_path, final_name)

    file_obj.save(raw_path)
    try:
        if compress_video_file(raw_path, final_path):
            return final_name
        return None
    finally:
        if os.path.exists(raw_path):
            try:
                os.remove(raw_path)
            except OSError as exc:
                current_app.logger.warning('Failed to delete raw video %s: %s', raw_path, exc)


def compress_video_file(raw_path, final_path):
    """Compress a staged video; never publish incomplete output."""
    ffmpeg = _ffmpeg_path()
    if not ffmpeg:
        current_app.logger.error('Video compression unavailable: ffmpeg not found.')
        return False
    succeeded = False
    try:
        result = subprocess.run(
            [
                ffmpeg, '-y', '-threads', '1', '-i', raw_path,
                '-vf', f"scale='min({VIDEO_MAX_WIDTH},iw)':-2",
                '-c:v', 'libx264', '-threads', '1', '-preset', 'veryfast', '-crf', str(VIDEO_CRF),
                '-c:a', 'aac', '-b:a', VIDEO_AUDIO_BITRATE, '-ac', '1',
                '-movflags', '+faststart',
                final_path,
            ],
            capture_output=True,
            timeout=600,
        )
        if result.returncode != 0 or not os.path.exists(final_path):
            current_app.logger.error(
                'Video compression failed: %s', result.stderr.decode('utf-8', 'ignore')[-800:]
            )
            return False
        succeeded = True
        return True
    except (subprocess.SubprocessError, OSError) as exc:
        current_app.logger.error('Video compression failed: %s', exc)
        return False
    finally:
        if not succeeded and os.path.exists(final_path):
            try:
                os.remove(final_path)
            except OSError as exc:
                current_app.logger.warning('Failed to delete incomplete video %s: %s', final_path, exc)


def delete_local_video_file(video_url):
    """Remove a self-hosted compressed video from disk when a vehicle is deleted/sold."""
    if not video_url or not video_url.startswith('/static/uploads/vehicles/videos/'):
        return  # external link (YouTube/Vimeo/etc.) — nothing stored on this VPS
    try:
        filename = os.path.basename(video_url)
        path = os.path.join(current_app.config['UPLOAD_FOLDER'], 'vehicles', 'videos', filename)
        if os.path.exists(path):
            os.remove(path)
    except OSError as exc:
        current_app.logger.warning('Failed to delete video file %s: %s', video_url, exc)


def send_lead_confirmation(lead):
    """Optionally email the customer a confirmation their message was received."""
    if not current_app.config.get('SEND_LEAD_EMAIL') or not mail_ready() or not lead.email:
        return
    try:
        msg = EmailMessage()
        business_name = current_app.config.get('BUSINESS_NAME', 'our dealership')
        business_phone = current_app.config.get('BUSINESS_PHONE', '')
        msg['Subject'] = f"We received your message — {business_name}"
        msg['From'] = mail_sender()
        msg['To'] = lead.email
        body = (
            f"Hi {lead.name.split(' ')[0] if lead.name else 'there'},\n\n"
            f"Thanks for reaching out to {business_name}! We've received your message and "
            f"a team member will follow up with you shortly.\n\n"
            f"If you need immediate assistance, call us at {business_phone}.\n\n"
            f"— {business_name}\n"
        )
        msg.set_content(body)
        deliver_email(msg)
    except Exception as e:
        current_app.logger.error('Lead confirmation email failed: %s', e)


def _business_social_links():
    links = []
    for key in ['FACEBOOK_URL', 'INSTAGRAM_URL', 'YOUTUBE_URL', 'GOOGLE_BUSINESS_URL']:
        value = current_app.config.get(key, '')
        if value:
            links.append(value)
    # Prefer DB overrides when present
    from app.models import SiteSetting
    for key, conf in [
        ('facebook_url', 'FACEBOOK_URL'),
        ('instagram_url', 'INSTAGRAM_URL'),
        ('youtube_url', 'YOUTUBE_URL'),
        ('google_business_url', 'GOOGLE_BUSINESS_URL'),
    ]:
        val = SiteSetting.get(key) or current_app.config.get(conf, '')
        if val and val not in links:
            links.append(val)
    return links


def _parse_hours_range(hours_str):
    """Parse '9:00 AM - 5:00 PM' into 24h opens/closes; Closed -> None."""
    if not hours_str or hours_str.strip().lower() == 'closed':
        return None
    parts = re.split(r'\s*-\s*', hours_str.strip())
    if len(parts) != 2:
        return None

    def to_24(t):
        t = t.strip().upper().replace('.', '')
        for fmt in ('%I:%M %p', '%I %p', '%H:%M'):
            try:
                return datetime.strptime(t, fmt).strftime('%H:%M')
            except ValueError:
                continue
        return None

    opens = to_24(parts[0])
    closes = to_24(parts[1])
    if opens and closes:
        return opens, closes
    return None


def _opening_hours_spec(now=None):
    hours = weekly_hours(now)
    specs = []
    for day, value in hours.items():
        parsed = _parse_hours_range(value)
        if not parsed:
            continue
        opens, closes = parsed
        specs.append({
            "@type": "OpeningHoursSpecification",
            "dayOfWeek": day,
            "opens": opens,
            "closes": closes,
        })
    return specs


def _special_hours_spec(now=None):
    """Upcoming closures and special hours; schema.org marks a closed day as 00:00 to 00:00."""
    saved = saved_business_hours()
    today = _dealership_local(now).date().isoformat()
    specs = []
    for day, exception in sorted(saved['exceptions'].items()):
        if day < today or exception.get('kind') not in ('closed', 'special'):
            continue
        opens_closes = ('00:00', '00:00')
        if exception['kind'] == 'special':
            opens_closes = _parse_hours_range(exception.get('hours'))
            if not opens_closes:
                continue
        specs.append({
            "@type": "OpeningHoursSpecification",
            "validFrom": day,
            "validThrough": day,
            "opens": opens_closes[0],
            "closes": opens_closes[1],
        })
    return specs


def _service_areas_schema():
    areas = current_app.config.get('SERVICE_AREAS', [])
    if not areas:
        return {
            "@type": "City",
            "name": current_app.config['BUSINESS_CITY'],
            "containedInPlace": {"@type": "State", "name": current_app.config['BUSINESS_STATE']}
        }
    return [
        {
            "@type": "City",
            "name": city,
            "containedInPlace": {"@type": "State", "name": state}
        }
        for city, state in areas
    ]


def structured_data_local_business():
    social = _business_social_links()
    site = current_app.config['SITE_URL'].rstrip('/')
    from app.models import SiteSetting
    google_business_url = (
        SiteSetting.get('google_business_url')
        or current_app.config.get('GOOGLE_BUSINESS_URL', '')
    )
    logo_url = f"{site}/static/images/logo-icon.png"
    data = {
        "@context": "https://schema.org",
        "@type": "AutoDealer",
        "@id": f"{site}/#dealership",
        "name": current_app.config['BUSINESS_NAME'],
        "url": site,
        "logo": {
            "@type": "ImageObject",
            "url": logo_url,
            "width": 512,
            "height": 512,
        },
        "image": [
            f"{site}/static/images/og-default.jpg",
            logo_url,
        ],
        "telephone": current_app.config['BUSINESS_PHONE'],
        "email": current_app.config['BUSINESS_EMAIL'],
        "address": {
            "@type": "PostalAddress",
            "streetAddress": current_app.config['BUSINESS_ADDRESS'],
            "addressLocality": current_app.config['BUSINESS_CITY'],
            "addressRegion": current_app.config['BUSINESS_STATE'],
            "postalCode": current_app.config['BUSINESS_ZIP'],
            "addressCountry": "US"
        },
        "geo": {
            "@type": "GeoCoordinates",
            "latitude": current_app.config['BUSINESS_LATITUDE'],
            "longitude": current_app.config['BUSINESS_LONGITUDE']
        },
        "openingHoursSpecification": _opening_hours_spec(),
        "priceRange": "$-$$$",
        "currenciesAccepted": "USD",
        "paymentAccepted": "Cash, Credit Card, Financing, Check",
        "areaServed": _service_areas_schema(),
        "knowsAbout": [
            "Used Cars",
            "Rebuilt Title Vehicles",
            "Auto Financing",
            "CarFax Reports",
            "Vehicle Trade-Ins"
        ],
        # Do not emit category Product nodes here. Google Product rich results require
        # offers/review/aggregateRating on every Product, and placeholder catalog items
        # (Used Cars/SUVs/etc.) fail Search Console validation on every page that embeds
        # AutoDealer markup. Real sellable inventory is marked up as Car + Offer instead.
        "sameAs": social
    }
    if google_business_url:
        data["hasMap"] = google_business_url
    special_hours = _special_hours_spec()
    if special_hours:
        data["specialOpeningHoursSpecification"] = special_hours
    return data


def aggregate_rating_data():
    """Return aggregate rating schema using SQL aggregation."""
    from app.models import Review
    row = (
        Review.query.filter_by(is_approved=True)
        .with_entities(func.avg(Review.rating), func.count(Review.id))
        .first()
    )
    if not row or not row[1]:
        return None
    avg, count = row
    return {
        "@type": "AggregateRating",
        "ratingValue": round(float(avg), 1),
        "bestRating": 5,
        "worstRating": 1,
        "ratingCount": int(count),
        "reviewCount": int(count)
    }


def structured_data_website():
    site = current_app.config['SITE_URL'].rstrip('/')
    return {
        "@context": "https://schema.org",
        "@type": "WebSite",
        "@id": f"{site}/#website",
        "name": current_app.config['BUSINESS_NAME'],
        "url": site,
        "inLanguage": "en-US",
        "potentialAction": {
            "@type": "SearchAction",
            "target": {
                "@type": "EntryPoint",
                "urlTemplate": f"{site}/inventory?q={{search_term_string}}"
            },
            "query-input": "required name=search_term_string"
        },
        "publisher": {
            "@type": "AutoDealer",
            "@id": f"{site}/#dealership",
            "name": current_app.config['BUSINESS_NAME'],
            "logo": {
                "@type": "ImageObject",
                "url": f"{site}/static/images/logo-icon.png",
                "width": 512,
                "height": 512,
            }
        }
    }


def structured_data_item_list(vehicles, name, list_url=None):
    """JSON-LD ItemList for inventory / featured vehicle grids."""
    site = current_app.config['SITE_URL'].rstrip('/')
    elements = []
    for idx, vehicle in enumerate(vehicles or [], start=1):
        img = vehicle.primary_image()
        image_url = img.absolute_url if img else f"{site}/static/images/vehicle-placeholder.jpg"
        elements.append({
            "@type": "ListItem",
            "position": idx,
            "url": f"{site}/inventory/{vehicle.slug}",
            "item": {
                "@type": ["Product", "Car"],
                "@id": f"{site}/inventory/{vehicle.slug}#vehicle",
                "name": vehicle.title,
                "url": f"{site}/inventory/{vehicle.slug}",
                "image": image_url,
                "brand": {"@type": "Brand", "name": vehicle.make},
                "model": vehicle.model,
                "vehicleModelDate": str(vehicle.year),
                "mileageFromOdometer": {
                    "@type": "QuantitativeValue",
                    "value": vehicle.mileage,
                    "unitCode": "SMI",
                },
                "offers": {
                    "@type": "Offer",
                    "priceCurrency": "USD",
                    "price": str(vehicle.display_price),
                    "availability": "https://schema.org/InStock",
                    "url": f"{site}/inventory/{vehicle.slug}",
                },
            },
        })
    data = {
        "@context": "https://schema.org",
        "@type": "ItemList",
        "name": name,
        "numberOfItems": len(elements),
        "itemListElement": elements,
    }
    if list_url:
        data['url'] = list_url
    return data


def structured_data_breadcrumb(items):
    """items: list of tuples (name, url) ending with current page."""
    item_list = []
    for idx, (name, url) in enumerate(items):
        item_list.append({
            "@type": "ListItem",
            "position": idx + 1,
            "name": name,
            "item": url if url else current_app.config['SITE_URL']
        })
    return {
        "@context": "https://schema.org",
        "@type": "BreadcrumbList",
        "itemListElement": item_list
    }


def structured_data_faq(questions):
    """questions: list of tuples (question, answer)."""
    return {
        "@context": "https://schema.org",
        "@type": "FAQPage",
        "mainEntity": [
            {
                "@type": "Question",
                "name": q,
                "acceptedAnswer": {
                    "@type": "Answer",
                    "text": a
                }
            }
            for q, a in questions
        ]
    }


def structured_data_software(name, description, *, url, price, systems, image, price_until=None):
    """A program we sell for a single payment."""
    seller = {"@type": "Organization", "name": current_app.config['BUSINESS_NAME'],
              "url": current_app.config['SITE_URL']}
    data = {
        "@context": "https://schema.org",
        "@type": "SoftwareApplication",
        "name": name,
        "description": description,
        "url": url,
        "image": image,
        "applicationCategory": "UtilitiesApplication",
        "operatingSystem": ', '.join(systems),
        "publisher": seller,
        "offers": {
            "@type": "Offer",
            "price": f"{price:.2f}",
            "priceCurrency": "USD",
            "availability": "https://schema.org/InStock",
            "url": url,
            "seller": seller,
        },
    }
    if price_until:
        data['offers']['priceValidUntil'] = price_until.isoformat()
    return data


def structured_data_how_to(name, steps, description=None, total_time=None):
    data = {
        "@context": "https://schema.org",
        "@type": "HowTo",
        "name": name,
        "step": [
            {
                "@type": "HowToStep",
                "position": idx + 1,
                "name": step.get('name', f"Step {idx + 1}"),
                "text": step['text']
            }
            for idx, step in enumerate(steps)
        ]
    }
    if description:
        data['description'] = description
    if total_time:
        data['totalTime'] = total_time
    return data


def structured_data_vehicle(vehicle):
    img = vehicle.primary_image()
    image_url = img.absolute_url if img else f"{current_app.config['SITE_URL']}/static/images/vehicle-placeholder.jpg"
    images = [image_url]
    for image in vehicle.ordered_images():
        if image.absolute_url not in images:
            images.append(image.absolute_url)

    site = current_app.config['SITE_URL'].rstrip('/')
    url = f"{site}/inventory/{vehicle.slug}"
    title_status = (vehicle.title_status or 'clean').lower()
    offer = {
        "@type": "Offer",
        "priceCurrency": "USD",
        "price": str(vehicle.display_price),
        "itemCondition": (
            'https://schema.org/DamagedCondition' if title_status in ('rebuilt', 'salvage')
            else 'https://schema.org/UsedCondition'
        ),
        "availability": (
            "https://schema.org/InStock" if vehicle.status == 'available'
            else "https://schema.org/SoldOut" if vehicle.status == 'sold'
            else "https://schema.org/OutOfStock"
        ),
        "url": url,
        "seller": {
            "@type": "AutoDealer",
            "@id": f"{site}/#dealership",
            "name": current_app.config['BUSINESS_NAME'],
        },
        "businessFunction": "http://purl.org/goodrelations/v1#Sell",
    }
    if vehicle.status == 'sold':
        # The sold page no longer shows a price, so the markup must not either.
        del offer['price'], offer['priceCurrency']

    data = {
        "@context": "https://schema.org",
        # Product is only claimed while there is a priced, buyable offer behind it.
        "@type": ["Product", "Car"] if vehicle.status == 'available' else "Car",
        "@id": f"{url}#vehicle",
        "name": vehicle.title,
        "image": images[:8],
        "description": vehicle.description or vehicle.seo_description or f"{vehicle.title} {'for sale' if vehicle.status == 'available' else 'archived listing'} at {current_app.config['BUSINESS_NAME']}",
        "sku": vehicle.stock_number or str(vehicle.id),
        "brand": {"@type": "Brand", "name": vehicle.make},
        "manufacturer": {"@type": "Organization", "name": vehicle.make},
        "model": vehicle.model,
        "vehicleConfiguration": vehicle.trim,
        "vehicleModelDate": str(vehicle.year),
        "vehicleIdentificationNumber": vehicle.vin,
        "mileageFromOdometer": {
            "@type": "QuantitativeValue",
            "value": vehicle.mileage,
            "unitCode": "SMI",
        },
        "offers": offer,
        "color": vehicle.exterior_color,
        "vehicleInteriorColor": vehicle.interior_color,
        "fuelType": vehicle.fuel_type,
        "vehicleTransmission": vehicle.transmission,
        "driveWheelConfiguration": vehicle.drivetrain,
        "bodyType": vehicle.body_style,
        "numberOfDoors": vehicle.doors,
        "vehicleSeatingCapacity": vehicle.passenger_capacity,
        "url": url,
    }
    if vehicle.mpg_combined:
        data['fuelEfficiency'] = {
            "@type": "QuantitativeValue",
            "name": "Combined",
            "value": vehicle.mpg_combined,
            "unitText": "mpg",
        }

    # Facts with no dedicated schema.org property.
    properties = [{
        '@type': 'PropertyValue',
        'name': 'Title status',
        'value': title_status.replace('_', ' ').capitalize(),
    }]
    if vehicle.condition == 'certified':
        properties.append({
            '@type': 'PropertyValue', 'name': 'Certification', 'value': 'Certified pre-owned',
        })

    if vehicle.engine:
        data['vehicleEngine'] = {
            "@type": "EngineSpecification",
            "name": vehicle.engine
        }

    video_info = parse_video_url(vehicle.video_url) if vehicle.video_url else None
    if video_info:
        video_data = {
            "@type": "VideoObject",
            "name": f"{vehicle.title} Walkaround Video",
            "description": f"Video walkaround of this {vehicle.title} at {current_app.config['BUSINESS_NAME']}.",
            "thumbnailUrl": images[:1],
            "uploadDate": to_dealership_time(
                vehicle.created_at or utcnow(),
            ).isoformat(),
        }
        if video_info['kind'] == 'file':
            url = video_info['embed_url']
            if url.startswith('/'):
                url = f"{current_app.config['SITE_URL'].rstrip('/')}{url}"
            video_data['contentUrl'] = url
        else:
            video_data['embedUrl'] = video_info['embed_url']
        data['video'] = video_data

    approved_reviews = [r for r in (vehicle.reviews or []) if r.is_approved]
    if approved_reviews:
        avg = sum(r.rating for r in approved_reviews) / len(approved_reviews)
        data['aggregateRating'] = {
            "@type": "AggregateRating",
            "ratingValue": round(avg, 1),
            "bestRating": 5,
            "worstRating": 1,
            "ratingCount": len(approved_reviews)
        }
        data['review'] = [r.structured_data for r in approved_reviews[:5]]

    # NHTSA NCAP crash ratings as additional properties (not customer reviews).
    try:
        from app.vin_decode import nhtsa_safety_seo_blurb, safety_ratings_from_vehicle
        ratings = safety_ratings_from_vehicle(vehicle)
    except Exception:
        ratings = None
    if ratings:
        mapping = (
            ('NHTSA overall safety rating', ratings.get('OverallStars') or ratings.get('OverallRating')),
            ('NHTSA frontal crash rating', ratings.get('FrontStars') or ratings.get('OverallFrontCrashRating')),
            ('NHTSA side crash rating', ratings.get('SideStars') or ratings.get('OverallSideCrashRating')),
            ('NHTSA rollover rating', ratings.get('RolloverStars') or ratings.get('RolloverRating')),
        )
        for name, value in mapping:
            if value in (None, ''):
                continue
            properties.append({
                '@type': 'PropertyValue',
                'name': name,
                'value': f'{value}/5' if isinstance(value, int) else str(value),
            })
        if ratings.get('VehicleDescription'):
            properties.append({
                '@type': 'PropertyValue',
                'name': 'NHTSA rated configuration',
                'value': ratings['VehicleDescription'],
            })
        blurb = nhtsa_safety_seo_blurb(vehicle)
        if blurb and not vehicle.seo_description:
            base = data.get('description') or ''
            data['description'] = f'{base} {blurb}'.strip()

    data['additionalProperty'] = properties

    # Drop empty/None values for cleaner JSON-LD
    return {k: v for k, v in data.items() if v not in (None, '', [])}
