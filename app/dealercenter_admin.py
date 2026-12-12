"""Admin pages for DealerCenter: settings, sending a lead, and one financing application."""
from cryptography.fernet import InvalidToken
from flask import abort, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user

from app import db
from app.admin import admin_bp, admin_required, admin_role_required
from app.dealercenter import (
    DEALERCENTER_URL, EMAIL_KEY, ENABLED_KEY, FINANCING_KEY, LEADS_KEY, DealerCenterError,
    add_application_event, clean_line, contact_from_form, email_address, last_results, load_settings,
    looks_like_ssn, send_application, send_lead, send_test_lead, test_lead_adf,
)
from app.financing import FinancingEncryptionUnavailable, load_contact
from app.models import FinancingApplication, Lead, SiteSetting
from app.utils import rate_limit_exceeded

MAX_STATUS_NOTE = 500
SWITCHES = (('enabled', ENABLED_KEY), ('send_leads', LEADS_KEY), ('send_financing', FINANCING_KEY))


def _too_many_sends(limit=30):
    if rate_limit_exceeded(f'dealercenter-send:{current_user.id}', limit, 600):
        flash('Too many sends in a short time. Wait a few minutes and try again.', 'warning')
        return True
    return False


# ------------------------------ SETTINGS ------------------------------

def _settings_page(form=None, status=200):
    settings = load_settings()
    return render_template(
        'admin/dealercenter.html', settings=settings, results=last_results(), sample=test_lead_adf(),
        dealercenter_url=DEALERCENTER_URL,
        form=form or {
            'email': settings.email, 'enabled': settings.enabled,
            'send_leads': settings.send_leads, 'send_financing': settings.send_financing,
        },
    ), status


@admin_bp.route('/dealercenter', methods=['GET', 'POST'])
@admin_role_required
def dealercenter_settings():
    if request.method == 'GET':
        return _settings_page()
    form = {name: request.form.get(name) == '1' for name, _ in SWITCHES}
    form['email'] = (request.form.get('email') or '').strip()
    error = None
    if form['email']:
        try:
            form['email'] = email_address(form['email'])
        except DealerCenterError as exc:
            error = str(exc)
    elif form['enabled']:
        error = 'Enter your DealerCenter lead email address before switching this on.'
    if error:
        flash(error, 'danger')
        return _settings_page(form, 422)
    SiteSetting.set(EMAIL_KEY, form['email'])
    for name, key in SWITCHES:
        SiteSetting.set(key, '1' if form[name] else '0')
    db.session.commit()
    current_app.logger.info(
        'DealerCenter settings updated by user %s (on=%s, leads=%s, financing=%s).',
        current_user.id, form['enabled'], form['send_leads'], form['send_financing'],
    )
    flash('DealerCenter settings saved.', 'success')
    return redirect(url_for('admin.dealercenter_settings'))


@admin_bp.post('/dealercenter/test')
@admin_role_required
def dealercenter_test():
    if not _too_many_sends():
        result = send_test_lead()
        current_app.logger.info('DealerCenter test lead by user %s: %s.', current_user.id, result.state)
        flash(
            'Test lead sent. Check that it shows up in DealerCenter, then delete it there.'
            if result.state == 'sent' else result.message, result.category)
    return redirect(url_for('admin.dealercenter_settings'))


# ------------------------------ LEADS ------------------------------

@admin_bp.post('/leads/<int:id>/dealercenter')
@admin_required
def lead_dealercenter_send(id):
    lead = db.session.get(Lead, id) or abort(404)
    if lead.is_spam:
        flash('This lead is marked as spam. Restore it to the inbox before sending it.', 'warning')
    elif not _too_many_sends():
        result = send_lead(lead.id)
        current_app.logger.info('Lead %s sent by user %s: %s.', id, current_user.id, result.state)
        flash(result.message, result.category)
    return redirect(url_for('admin.lead_detail', id=id) + '#dealercenter')


# ------------------------------ FINANCING APPLICATIONS ------------------------------

def _application_page(application, *, typed=None, update=None, status=200):
    contact, unreadable = None, False
    try:
        contact = load_contact(application)
    except (FinancingEncryptionUnavailable, InvalidToken, ValueError):
        unreadable = True
    return render_template(
        'admin/financing_application_detail.html', application=application, contact=contact,
        unreadable=unreadable, typed=typed or {}, settings=load_settings(),
        dealercenter_url=DEALERCENTER_URL, max_note=MAX_STATUS_NOTE,
        update=update or {
            'status': application.dealercenter_status,
            'lender': application.dealercenter_lender or '', 'note': application.dealercenter_note or '',
        },
    ), status


@admin_bp.get('/financing-applications/<int:application_id>')
@admin_required
def financing_application_detail(application_id):
    application = db.get_or_404(FinancingApplication, application_id)
    current_app.logger.info(
        'Staff user %s viewed financing application %s.', current_user.id, application.id)
    return _application_page(application)


@admin_bp.post('/financing-applications/<int:application_id>/dealercenter')
@admin_required
def financing_application_send(application_id):
    application = db.get_or_404(FinancingApplication, application_id)
    back = redirect(url_for('admin.financing_application_detail', application_id=application_id))
    contact = None
    if request.form.get('typed') == '1':
        contact, errors = contact_from_form(request.form)
        if errors:
            for message in errors:
                flash(message, 'danger')
            return _application_page(application, typed=contact, status=422)
    if _too_many_sends():
        return back
    result = send_application(application_id, contact=contact, user=current_user)
    current_app.logger.info(
        'Financing application %s sent by user %s: %s.', application_id, current_user.id, result.state)
    flash(result.message, result.category)
    if contact and result.state != 'sent':
        # Nothing typed here is stored, so show it again for another try.
        return _application_page(db.get_or_404(FinancingApplication, application_id), typed=contact)
    return back


@admin_bp.post('/financing-applications/<int:application_id>/status')
@admin_required
def financing_application_status(application_id):
    application = db.get_or_404(FinancingApplication, application_id)
    form = {
        'status': request.form.get('status') or '', 'lender': request.form.get('lender') or '',
        'note': clean_line(request.form.get('note')),
    }
    errors = []
    if form['status'] not in FinancingApplication.STATUSES:
        errors.append('Choose a status.')
    if form['lender'] and form['lender'] not in FinancingApplication.LENDERS:
        errors.append('Choose a lender from the list.')
    elif form['status'] in FinancingApplication.LENDER_STATUSES and not form['lender']:
        errors.append('Choose the lender for this status.')
    if looks_like_ssn(form['note']):
        errors.append('That note looks like it has a Social Security number in it. Nothing was saved.')
        form['note'] = ''
    elif len(form['note']) > MAX_STATUS_NOTE:
        errors.append(f'Keep the note to {MAX_STATUS_NOTE} characters.')
    if errors:
        for message in errors:
            flash(message, 'danger')
        return _application_page(application, update=form, status=422)

    changes = []
    if form['status'] != application.dealercenter_status:
        changes.append(
            f"Status: {application.status_label} to {FinancingApplication.STATUSES[form['status']]}.")
    if form['lender'] != (application.dealercenter_lender or ''):
        changes.append(f"Lender: {form['lender'] or 'none'}.")
    if form['note'] != (application.dealercenter_note or ''):
        changes.append(f"Note: {form['note']}" if form['note'] else 'Note cleared.')
    if not changes:
        flash('Nothing changed.', 'info')
    else:
        application.dealercenter_status = form['status']
        application.dealercenter_lender = form['lender'] or None
        application.dealercenter_note = form['note'] or None
        add_application_event(application, ' '.join(changes), current_user)
        db.session.commit()
        current_app.logger.info(
            'Financing application %s set to %s by user %s.',
            application.id, application.dealercenter_status, current_user.id)
        flash('Status saved.', 'success')
    return redirect(url_for('admin.financing_application_detail', application_id=application_id))
