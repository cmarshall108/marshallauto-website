"""Admin pages for the diagnostic software: licenses, cars, computers and published versions."""
from datetime import datetime, timedelta

from flask import abort, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError

from app import db
from app.admin import admin_bp, admin_role_required
from app.models import utcnow
from app.software import (
    FREE_KEYS_AT_ONCE, PLATFORMS, SoftwareError, create_free_licenses, create_license, register_vin,
    send_license_mail, site_link, software_ready, version_tuple,
)
from app.software_billing import new_discount_code, normalize_discount_code
from app.software_models import (
    FOREVER, SoftwareCustomer, SoftwareDevice, SoftwareDiscountCode, SoftwareLicense, SoftwareLicenseVin,
    SoftwareOrder, SoftwareRelease,
)
from app.utils import dealership_local_to_utc, to_dealership_time


def _log(action, license_):
    current_app.logger.warning(
        'Software license %s (%s): %s by %s', license_.public_id,
        license_.customer.email if license_.customer else 'free key', action, current_user.username)


def _license(license_id):
    return db.session.get(SoftwareLicense, license_id) or abort(404)


def _back(license_):
    return redirect(url_for('admin.software_license', license_id=license_.id))


@admin_bp.get('/software')
@admin_role_required
def software_licenses():
    search = (request.args.get('q') or '').strip()
    matches = []
    if search:
        like = f'%{search.lower()}%'
        matches.append(or_(
            func.lower(SoftwareCustomer.email).like(like), func.lower(SoftwareCustomer.name).like(like),
            func.lower(SoftwareLicense.key).like(like), func.lower(SoftwareLicense.note).like(like),
            SoftwareLicense.vins.any(func.lower(SoftwareLicenseVin.vin).like(like))))
    customers = SoftwareCustomer.query.outerjoin(SoftwareLicense).filter(*matches).order_by(
        SoftwareCustomer.created_at.desc()).limit(200).all()
    free_keys = SoftwareLicense.query.outerjoin(SoftwareCustomer).filter(
        SoftwareLicense.free_batch.is_not(None), *matches).order_by(SoftwareLicense.id.desc()).limit(200).all()
    income = db.session.query(func.coalesce(func.sum(SoftwareOrder.amount_cents), 0)).filter(
        SoftwareOrder.status == SoftwareOrder.PAID,
        SoftwareOrder.paid_at > utcnow() - timedelta(days=365)).scalar()
    licenses = [license_ for license_ in SoftwareLicense.query.order_by(SoftwareLicense.id) if license_.is_valid]
    batch = request.args.get('batch')
    releases = sorted(
        SoftwareRelease.query.all(), key=lambda release: (version_tuple(release.version), release.platform),
        reverse=True)
    return render_template(
        'admin/software_licenses.html', customers=customers, search=search, missing=software_ready(),
        releases=releases[:24], platforms=PLATFORMS, income=income / 100, valid=len(licenses),
        valid_free=sum(license_.free_batch is not None for license_ in licenses), free_keys=free_keys,
        to_hand_out=[license_ for license_ in licenses if batch and license_.free_batch == batch and not license_.is_used],
        free_limit=FREE_KEYS_AT_ONCE, signup_link=site_link('software.signup'),
        discount_codes=SoftwareDiscountCode.query.order_by(SoftwareDiscountCode.id.desc()).limit(200).all(),
        usual_price=current_app.config['SOFTWARE_PRICE_CENTS'] // 100)


@admin_bp.post('/software/grant')
@admin_role_required
def software_grant():
    """A license without payment, for ourselves or as a courtesy."""
    email = (request.form.get('email') or '').strip().lower()
    customer = SoftwareCustomer.query.filter_by(email=email).first()
    if customer is None:
        flash('There is no software account with this email address. Create one on the website first.', 'danger')
        return redirect(url_for('admin.software_licenses'))
    if customer.license:
        flash('This customer already has a license. Change it here.', 'info')
        return _back(customer.license)
    license_ = create_license(customer, note='Granted without payment')
    db.session.commit()
    _log('granted', license_)
    send_license_mail(license_)
    flash(f'{email} has a license.', 'success')
    return _back(license_)


@admin_bp.post('/software/free-keys')
@admin_role_required
def software_free_keys():
    """Several licenses to give away, for people who may not have an account yet."""
    count = request.form.get('count', type=int) or 0
    if not 1 <= count <= FREE_KEYS_AT_ONCE:
        flash(f'Enter a number of keys from 1 to {FREE_KEYS_AT_ONCE}.', 'danger')
        return redirect(url_for('admin.software_licenses', _anchor='free-keys'))
    note = (request.form.get('note') or '').strip()[:255] or None
    batch = create_free_licenses(count, note)[0].free_batch
    db.session.commit()
    current_app.logger.warning(
        'Software: %s free keys made by %s, batch %s (%s)', count, current_user.username, batch, note or 'no note')
    flash(f"{count} free license key{'' if count == 1 else 's'} created.", 'success')
    return redirect(url_for('admin.software_licenses', batch=batch, _anchor='free-keys'))


@admin_bp.post('/software/discounts')
@admin_role_required
def software_discount_create():
    """A code that lowers the price of the license, for one customer or for several."""
    back = redirect(url_for('admin.software_licenses', _anchor='discounts'))
    typed = (request.form.get('code') or '').strip()
    code = normalize_discount_code(typed) if typed else new_discount_code()
    price, uses = request.form.get('price', type=int) or 0, request.form.get('uses', type=int) or 0
    email = (request.form.get('email') or '').strip().lower() or None
    until, ends_at, problem = request.form.get('until'), None, ''
    usual = current_app.config['SOFTWARE_PRICE_CENTS'] // 100
    if until:
        try:  # entered in Eastern time
            ends_at = dealership_local_to_utc(datetime.strptime(until, '%Y-%m-%dT%H:%M'))
        except (ValueError, OverflowError):
            problem = 'Enter a valid date and time for the end, or none.'
        else:
            problem = 'The end of the code has to be in the future.' if ends_at <= utcnow() else ''
    if not 4 <= len(code) <= 32:
        problem = 'Enter a code of 4 to 32 letters and digits, or leave it empty to have one made.'
    elif not 1 <= price < usual:
        problem = f'Enter a price in whole dollars from $1 to ${usual - 1}.'
    elif not 1 <= uses <= 1000:
        problem = 'Enter a number of uses from 1 to 1000.'
    elif email and '@' not in email:
        problem = 'Enter a valid email address, or none.'
    if problem:
        flash(problem, 'danger')
        return back
    db.session.add(SoftwareDiscountCode(
        code=code, price_cents=price * 100, email=email, max_uses=uses, ends_at=ends_at,
        note=(request.form.get('note') or '').strip()[:255] or None))
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        flash(f'There is already a discount code {code}.', 'danger')
        return back
    current_app.logger.warning('Software discount code %s made by %s: $%s, %s uses, for %s, until %s',
                               code, current_user.username, price, uses, email or 'anyone', until or 'no end')
    flash(f'Discount code {code} is ready. The license costs ${price} with it.', 'success')
    if email and SoftwareCustomer.query.filter_by(email=email).first() is None:
        flash(f'There is no account for {email} yet. The code only works in an account with exactly this address.',
              'warning')
    return back


@admin_bp.post('/software/discounts/<int:code_id>')
@admin_role_required
def software_discount_toggle(code_id):
    code = db.session.get(SoftwareDiscountCode, code_id) or abort(404)
    code.withdrawn = not code.withdrawn
    db.session.commit()
    state = 'withdrawn' if code.withdrawn else 'valid again'
    current_app.logger.warning('Software discount code %s: %s by %s', code.code, state, current_user.username)
    flash(f'Discount code {code.code} is {state}.', 'success')
    return redirect(url_for('admin.software_licenses', _anchor='discounts'))


@admin_bp.get('/software/<int:license_id>')
@admin_role_required
def software_license(license_id):
    return render_template('admin/software_license.html', license=_license(license_id), platforms=PLATFORMS)


@admin_bp.post('/software/<int:license_id>')
@admin_role_required
def software_license_change(license_id):
    license_, action = _license(license_id), request.form.get('action')
    if action == 'status':
        revoke = license_.status == SoftwareLicense.ACTIVE
        license_.status = SoftwareLicense.REVOKED if revoke else SoftwareLicense.ACTIVE
        _log('withdrawn' if revoke else 'restored', license_)
        flash('The license is withdrawn.' if revoke else 'The license is restored.', 'success')
    elif action == 'terms':
        try:
            chosen = request.form.get('paid_until')
            until = min(FOREVER, datetime.strptime(chosen, '%Y-%m-%d')) if chosen else FOREVER
            slots = int(request.form.get('vin_slots') or 0)
        except ValueError:
            until, slots = None, 0
        if until is None or not 1 <= slots <= 1000:
            flash('Enter a valid date, or none, and a number of VINs from 1 to 1000.', 'danger')
            return _back(license_)
        license_.paid_until = until
        license_.vin_slots = slots
        license_.note = (request.form.get('note') or '').strip()[:255] or None
        _log(f"set to {chosen or 'no end'} with {slots} VINs", license_)
        flash('Saved.', 'success')
    elif action == 'add_vin':
        try:
            flash(f"{register_vin(license_, request.form.get('vin'), typed=True)} is registered.", 'success')
            _log('VIN added', license_)
        except SoftwareError as exc:
            flash(exc.message, 'danger')
    elif action == 'remove_vin':
        row = db.session.get(SoftwareLicenseVin, request.form.get('id', type=int) or 0)
        if row and row.license_id == license_.id:
            _log(f'VIN {row.vin} removed', license_)
            license_.vins.remove(row)
            flash('The VIN is removed and its slot is free again.', 'success')
    elif action == 'release':
        device = db.session.get(SoftwareDevice, request.form.get('id', type=int) or 0)
        if device and device.license_id == license_.id:
            device.released_at = utcnow()
            flash('The computer is released.', 'success')
    else:
        abort(400)
    db.session.commit()
    return _back(license_)


@admin_bp.post('/software/releases/<int:release_id>')
@admin_role_required
def software_release_toggle(release_id):
    release = db.session.get(SoftwareRelease, release_id) or abort(404)
    release.withdrawn = not release.withdrawn
    db.session.commit()
    state = 'withdrawn: it is no longer offered' if release.withdrawn else 'offered again'
    flash(f'Version {release.version} for {PLATFORMS.get(release.platform, release.platform)} is {state}.', 'success')
    return redirect(url_for('admin.software_licenses'))


@admin_bp.get('/software/offer-email')
@admin_role_required
def software_offer_email():
    """The one email with a discount code, to accounts that have no license yet."""
    from app import software_mailing as mailing

    ends_at = mailing.offer_ends()
    return render_template(
        'admin/software_offer_email.html', waiting=mailing.recipients(), sent=len(mailing.sent_ids()),
        why_not=mailing.can_send(), subject=mailing.subject(ends_at),
        body=mailing.body('(their name)', '(their code)', ends_at, '(their link)'), ends=to_dealership_time(ends_at),
        price=mailing.OFFER_PRICE_CENTS // 100, usual_price=current_app.config['SOFTWARE_PRICE_CENTS'] // 100,
        batch=mailing.BATCH)


@admin_bp.post('/software/offer-email')
@admin_role_required
def software_offer_email_send():
    from app import software_mailing as mailing

    try:
        sent, failed, left = mailing.send_batch()
    except mailing.MailingError as exc:
        flash(str(exc), 'danger')
        return redirect(url_for('admin.software_offer_email'))
    current_app.logger.warning('Software offer email: %s sent by %s, %s failed, %s left',
                               sent, current_user.username, len(failed), left)
    flash(f"Sent to {sent} account{'' if sent == 1 else 's'}."
          + (f" Not accepted for {', '.join(failed)}." if failed else '')
          + (f' {left} still to go: press Send again.' if left else ' Everyone has it now.'),
          'warning' if failed else 'success')
    return redirect(url_for('admin.software_offer_email'))


@admin_bp.get('/software/update-email')
@admin_role_required
def software_update_email():
    """The one email to the buyers about a new version."""
    from app import software_update_mailing as mailing

    free, quiet = mailing.left_out()
    return render_template(
        'admin/software_update_email.html', version=mailing.VERSION, waiting=mailing.recipients(),
        sent=len(mailing.sent_ids(mailing.SENT_KEY)), free=free, quiet=quiet, why_not=mailing.can_send(),
        mail_ready=mailing.mail_ready(), subject=mailing.SUBJECT, html=mailing.html_body('#'),
        text=mailing.text_body('(their link)'), batch=mailing.BATCH)


@admin_bp.post('/software/update-email')
@admin_role_required
def software_update_email_send():
    from app import software_update_mailing as mailing

    back = redirect(url_for('admin.software_update_email'))
    to = request.form.get('to')
    try:
        if to == 'us':
            flash(f'Sent to {mailing.send_to_us()}. Read it there before it goes to the buyers.', 'success')
            return back
        if to != 'buyers':
            abort(400)
        sent, failed, unsure, left = mailing.send_batch()
    except mailing.MailingError as exc:
        flash(str(exc), 'danger')
        return back
    current_app.logger.warning('Software update email: %s sent by %s, %s failed, %s left',
                               sent, current_user.username, len(failed), left)
    flash(f"Sent to {sent} buyer{'' if sent == 1 else 's'}."
          + (f" Not accepted for {', '.join(failed)}." if failed else '')
          + (f" No answer for {', '.join(unsure)}: it may have gone, so it is not sent again." if unsure else '')
          + (f' {left} still to go: press Send again.' if left else '' if unsure else ' Everyone has it now.'),
          'warning' if failed or unsure else 'success')
    return back
