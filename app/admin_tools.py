"""Admin tools: business hours, lead follow-up, shopper demand, and search health.

Dashboard helpers: undecided_holidays(), follow_ups_due(), search_health_summary().
"""
import json
import re
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import date, datetime, timedelta

from flask import abort, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user
from sqlalchemy import and_, case, func, or_
from sqlalchemy.orm import selectinload

from app import db
from app.admin import admin_bp, admin_required, admin_role_required
from app.models import (
    AnalyticsEvent, InventoryAlert, Lead, LeadNote, PageView, SiteSetting, User, Vehicle, utcnow,
)
from app.smart_search import BODY_STYLES, KNOWN_MAKES, parse_search
from app.utils import (
    HOURS_EXCEPTIONS_KEY, HOURS_WEEKLY_KEY, WEEKDAY_NAMES, _parse_hours_range,
    dealership_local_to_utc, dealership_open_status, dealership_today, hours_for_date,
    normalize_phone_e164, sanitize_gsc_tag, saved_business_hours, to_dealership_time, weekly_hours,
)
from app.vehicle_catalog import MAKE_MODELS


# ------------------------------ HOURS AND CLOSURES ------------------------------

HOLIDAY_WARNING_DAYS = 30
MAX_HOURS_NOTE = 60


def _nth_weekday(year, month, weekday, nth):
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (nth - 1))


def federal_holidays(year):
    """(date, name) for US federal holidays, with a separate entry for observed days."""
    last_of_may = date(year, 5, 31)
    fixed = [
        (date(year, 1, 1), "New Year's Day"), (date(year, 6, 19), 'Juneteenth'),
        (date(year, 7, 4), 'Independence Day'), (date(year, 11, 11), 'Veterans Day'),
        (date(year, 12, 25), 'Christmas Day'),
    ]
    floating = [
        (_nth_weekday(year, 1, 0, 3), 'Martin Luther King Jr. Day'),
        (_nth_weekday(year, 2, 0, 3), "Presidents' Day"),
        (last_of_may - timedelta(days=last_of_may.weekday()), 'Memorial Day'),
        (_nth_weekday(year, 9, 0, 1), 'Labor Day'),
        (_nth_weekday(year, 10, 0, 2), 'Columbus Day'),
        (_nth_weekday(year, 11, 3, 4), 'Thanksgiving Day'),
    ]
    observed = [
        (day + timedelta(days=-1 if day.weekday() == 5 else 1), f'{name} (observed)')
        for day, name in fixed if day.weekday() >= 5
    ]
    return sorted(fixed + floating + observed)


def _upcoming_holidays(days, today, eves=False):
    end = today + timedelta(days=days)
    found = []
    # The following year matters even in December: New Year's Day can be observed on Dec 31.
    for year in range(today.year, end.year + 2):
        found += federal_holidays(year)
        if eves:  # not federal holidays, so only ever offered as suggestions
            found += [(date(year, 12, 24), 'Christmas Eve'), (date(year, 12, 31), "New Year's Eve")]
    return sorted((day, name) for day, name in found if today <= day <= end)


def undecided_holidays(days=HOLIDAY_WARNING_DAYS, today=None):
    """Federal holidays in the next ``days`` that staff have not decided on, soonest first.

    Returns [{'date': date, 'name': str, 'days_away': int}]. Days the lot is
    already closed every week need no decision and are left out.
    """
    today = today or dealership_today()
    saved = saved_business_hours()
    return [
        {'date': day, 'name': name, 'days_away': (day - today).days}
        for day, name in _upcoming_holidays(days, today)
        if day.isoformat() not in saved['exceptions']
        and (hours_for_date(day, saved) or '').strip().lower() != 'closed'
    ]


def _clock_text(value):
    """'17:30' -> '5:30 PM', or None when it is not a time."""
    try:
        return datetime.strptime((value or '').strip()[:5], '%H:%M').strftime('%I:%M %p').lstrip('0')
    except ValueError:
        return None


def _clock_input(text):
    """'5:30 PM' -> '17:30' for a time input."""
    try:
        return datetime.strptime((text or '').strip(), '%I:%M %p').strftime('%H:%M')
    except ValueError:
        return ''


def _hours_range(opens, closes, label):
    """Validated 'open - close' text from two time inputs; raises ValueError."""
    open_text, close_text = _clock_text(opens), _clock_text(closes)
    if not open_text or not close_text:
        raise ValueError(f'{label}: enter an opening and a closing time.')
    if datetime.strptime(open_text, '%I:%M %p') >= datetime.strptime(close_text, '%I:%M %p'):
        raise ValueError(f'{label}: closing time must be after opening time.')
    return f'{open_text} - {close_text}'


def _weekly_form(saved):
    """Current weekly hours as form values, from saved hours or the configured ones."""
    weekly = saved['weekly']
    config = current_app.config
    hours = weekly['days'] if weekly else config.get('BUSINESS_HOURS') or {}
    standard = weekly.get('standard_close') if weekly else config.get('BUSINESS_HOURS_STANDARD_CLOSE')
    daylight = weekly.get('daylight_close') if weekly else config.get('BUSINESS_HOURS_DAYLIGHT_CLOSE')
    days = []
    for name in WEEKDAY_NAMES:
        text = hours.get(name) or ''
        parsed = _parse_hours_range(text)
        days.append({
            'name': name, 'closed': text.strip().lower() == 'closed',
            'opens': parsed[0] if parsed else '', 'closes': parsed[1] if parsed else '',
            'other': '' if parsed or text.strip().lower() in ('', 'closed') else text,
        })
    return {
        'days': days, 'seasonal': bool(standard and daylight),
        'standard_close': _clock_input(standard), 'daylight_close': _clock_input(daylight),
    }


def _submitted_weekly(form):
    """(values to show again, data to store or None, error messages)."""
    days, stored, errors = [], {}, []
    for name in WEEKDAY_NAMES:
        closed = form.get(f'{name}_closed') == '1'
        opens, closes = form.get(f'{name}_opens', ''), form.get(f'{name}_closes', '')
        days.append({'name': name, 'closed': closed, 'opens': opens, 'closes': closes, 'other': ''})
        if closed:
            stored[name] = 'Closed'
            continue
        try:
            stored[name] = _hours_range(opens, closes, name)
        except ValueError as exc:
            errors.append(str(exc))
    seasonal = form.get('seasonal') == '1'
    standard, daylight = form.get('standard_close', ''), form.get('daylight_close', '')
    data = {'days': stored}
    if seasonal:
        data['standard_close'], data['daylight_close'] = _clock_text(standard), _clock_text(daylight)
        if not data['standard_close'] or not data['daylight_close']:
            errors.append('Daylight saving hours: enter both closing times.')
        else:
            late = datetime.strptime(data['daylight_close'], '%I:%M %p').strftime('%H:%M')
            for name, text in stored.items():
                parsed = _parse_hours_range(text)
                if (parsed and text.endswith(f"- {data['standard_close']}") and parsed[0] >= late):
                    errors.append(f'{name}: the daylight saving closing time must be after opening time.')
    values = {
        'days': days, 'seasonal': seasonal, 'standard_close': standard, 'daylight_close': daylight,
    }
    return values, None if errors else data, errors


def _hours_page(weekly=None, exception=None, status=200):
    saved = saved_business_hours()
    today = dealership_today()
    exceptions = [
        {
            'date': date.fromisoformat(day), 'kind': item.get('kind'), 'note': item.get('note') or '',
            'hours': hours_for_date(date.fromisoformat(day), saved) or 'Not set',
        }
        for day, item in sorted(saved['exceptions'].items()) if day >= today.isoformat()
    ]
    decided = {item['date'] for item in exceptions}
    return render_template(
        'admin/business_hours.html',
        weekly=weekly or _weekly_form(saved), customised=bool(saved['weekly']),
        this_week=weekly_hours(saved=saved), open_status=dealership_open_status(),
        exceptions=exceptions,
        suggestions=[
            {
                'date': day, 'name': name,
                'usually_closed': (hours_for_date(day, saved) or '').strip().lower() == 'closed',
            }
            for day, name in _upcoming_holidays(365, today, eves=True) if day not in decided
        ],
        undecided=undecided_holidays(today=today),
        exception=exception or {
            'date': request.args.get('date', ''), 'kind': request.args.get('kind', 'closed'),
            'opens': '', 'closes': '', 'note': request.args.get('note', '')[:MAX_HOURS_NOTE],
        },
        today=today, max_note=MAX_HOURS_NOTE,
    ), status


@admin_bp.route('/hours', methods=['GET', 'POST'])
@admin_role_required
def business_hours():
    if request.method == 'GET':
        return _hours_page()
    values, data, errors = _submitted_weekly(request.form)
    if errors:
        for message in errors:
            flash(message, 'danger')
        return _hours_page(weekly=values, status=422)
    SiteSetting.set(HOURS_WEEKLY_KEY, json.dumps(data))
    db.session.commit()
    current_app.logger.info('Weekly hours updated by user %s', current_user.id)
    flash('Weekly hours saved. The website now shows them.', 'success')
    return redirect(url_for('admin.business_hours'))


@admin_bp.post('/hours/exceptions')
@admin_role_required
def business_hours_exception_save():
    """Add or replace one dated decision: closed, special hours, or open as usual."""
    form = {key: (request.form.get(key) or '').strip() for key in ('date', 'kind', 'opens', 'closes', 'note')}
    today = dealership_today()
    item, errors = {'kind': form['kind']}, []
    day = None
    try:
        day = date.fromisoformat(form['date'])
    except ValueError:
        errors.append('Choose a date.')
    if day and not today <= day <= today + timedelta(days=731):
        errors.append('Choose a date from today to two years ahead.')
    if form['kind'] not in ('closed', 'special', 'regular'):
        errors.append('Choose closed, special hours, or regular hours.')
    if form['kind'] == 'special':
        try:
            item['hours'] = _hours_range(form['opens'], form['closes'], 'Special hours')
        except ValueError as exc:
            errors.append(str(exc))
    note = ' '.join(form['note'].split())
    if len(note) > MAX_HOURS_NOTE:
        errors.append(f'Keep the public note to {MAX_HOURS_NOTE} characters.')
    if errors:
        for message in errors:
            flash(message, 'danger')
        return _hours_page(exception=form, status=422)
    if note:
        item['note'] = note
    _store_exceptions({**saved_business_hours()['exceptions'], day.isoformat(): item})
    current_app.logger.info('Hours for %s set to %s by user %s', day, form['kind'], current_user.id)
    saved_as = {'closed': 'closed', 'special': 'special hours', 'regular': 'regular hours'}[form['kind']]
    flash(f"{day.strftime('%A, %B')} {day.day} saved as {saved_as}.", 'success')
    return redirect(url_for('admin.business_hours'))


@admin_bp.post('/hours/exceptions/delete')
@admin_role_required
def business_hours_exception_delete():
    exceptions = saved_business_hours()['exceptions']
    day = request.form.get('date', '')
    if day not in exceptions:
        abort(404)
    del exceptions[day]
    _store_exceptions(exceptions)
    current_app.logger.info('Hours exception for %s removed by user %s', day, current_user.id)
    flash('Removed. That day is back to regular weekly hours.', 'success')
    return redirect(url_for('admin.business_hours'))


def _store_exceptions(exceptions):
    today = dealership_today().isoformat()
    upcoming = {day: item for day, item in sorted(exceptions.items()) if day >= today}
    SiteSetting.set(HOURS_EXCEPTIONS_KEY, json.dumps(upcoming))
    db.session.commit()


# ------------------------------ LEAD FOLLOW-UP ------------------------------

MAX_LEAD_NOTE = 4000


def staff_choices():
    """Active staff who can be assigned a lead."""
    return sorted(
        User.query.filter_by(is_active_user=True).all(), key=lambda user: user.display_name.lower())


def _digits(value):
    return re.sub(r'\D', '', value or '')


def _phone_digits(column):
    """SQL for a stored phone number without its punctuation."""
    for mark in (' ', '(', ')', '-', '.', '+'):
        column = func.replace(column, mark, '')
    return column


def lead_list_filters(args):
    """Validated filters for the leads list; anything unknown is ignored."""
    stage = args.get('stage') or ''
    assigned = args.get('assigned') or ''
    return {
        'q': ' '.join((args.get('q') or '').split())[:100],
        'stage': stage if stage in Lead.STAGES else '',
        'assigned': assigned if assigned in ('me', 'none') or assigned.isdecimal() else '',
    }


def apply_lead_filters(query, filters):
    if filters['stage']:
        query = query.filter(Lead.stage == filters['stage'])
    if filters['assigned'] == 'none':
        query = query.filter(Lead.assigned_user_id.is_(None))
    elif filters['assigned']:
        user_id = current_user.id if filters['assigned'] == 'me' else int(filters['assigned'][:9])
        query = query.filter(Lead.assigned_user_id == user_id)
    if filters['q']:
        text = filters['q']
        matches = [
            column.icontains(text, autoescape=True) for column in (Lead.name, Lead.email, Lead.message)
        ]
        digits = _digits(text)
        if len(digits) >= 4:
            matches.append(_phone_digits(Lead.phone).contains(digits[-10:]))
        query = query.filter(or_(*matches))
    overdue = and_(Lead.stage.in_(Lead.OPEN_STAGES), Lead.next_follow_up_at <= utcnow())
    return query.options(selectinload(Lead.assigned_user)).order_by(
        case((overdue, 0), else_=1), case((overdue, Lead.next_follow_up_at)),
    )


def follow_ups_due(limit=10):
    """Open, non-spam leads whose follow-up is overdue or due today, oldest first.

    Returns Lead objects; ``lead.follow_up_overdue`` tells past-due from later today.
    """
    tomorrow = datetime.combine(dealership_today() + timedelta(days=1), datetime.min.time())
    return (
        Lead.query.options(selectinload(Lead.vehicle), selectinload(Lead.assigned_user))
        .filter(
            Lead.is_spam.is_(False), Lead.stage.in_(Lead.OPEN_STAGES),
            Lead.next_follow_up_at < dealership_local_to_utc(tomorrow),
        )
        .order_by(Lead.next_follow_up_at.asc(), Lead.id.asc()).limit(limit).all()
    )


def _local_text(value):
    local = to_dealership_time(value)
    return f"{local.strftime('%b')} {local.day}, {local.year} at {local.strftime('%I:%M %p').lstrip('0')}"


def _lead_page_for(lead, follow_up=None, note='', status=200):
    from app.dealercenter import DEALERCENTER_URL, load_settings
    from app.outreach import find_contact_by_phone

    same = [func.lower(Lead.email) == (lead.email or '').strip().lower()] if lead.email else []
    digits = _digits(lead.phone)[-10:]
    if len(digits) == 10:
        same.append(_phone_digits(Lead.phone).like(f'%{digits}'))
    related = (
        Lead.query.options(selectinload(Lead.vehicle)).filter(Lead.id != lead.id, or_(*same))
        .order_by(Lead.created_at.desc()).limit(20).all()
    ) if same else []
    contact = find_contact_by_phone(lead.phone) if lead.phone else None
    local_follow_up = to_dealership_time(lead.next_follow_up_at)
    staff = staff_choices()
    if lead.assigned_user and lead.assigned_user not in staff:
        staff.append(lead.assigned_user)  # keep a deactivated assignee visible until reassigned
    attribution = [
        (label, value) for label, value in (
            ('Campaign source', lead.utm_source), ('Medium', lead.utm_medium),
            ('Campaign', lead.utm_campaign), ('Keyword', lead.utm_term), ('Ad content', lead.utm_content),
            ('Ad click', 'Google Ads' if lead.gclid else 'Facebook' if lead.fbclid else None),
            ('First page', lead.landing_path), ('Came from', lead.referrer),
        ) if value
    ]
    return render_template(
        'admin/lead_detail.html', lead=lead, related=related, staff=staff, attribution=attribution,
        stages=Lead.STAGES, tel=normalize_phone_e164(lead.phone) or _digits(lead.phone),
        texts_opted_out=bool(contact and contact.sms_opted_out_at),
        follow_up=follow_up or {
            'stage': lead.stage, 'assigned_user_id': str(lead.assigned_user_id or ''),
            'next_follow_up_at': local_follow_up.strftime('%Y-%m-%dT%H:%M') if local_follow_up else '',
        },
        note=note, max_note=MAX_LEAD_NOTE,
        dealercenter=load_settings(), dealercenter_url=DEALERCENTER_URL,
    ), status


@admin_bp.route('/leads/<int:id>')
@admin_required
def lead_detail(id):
    return _lead_page_for(db.session.get(Lead, id) or abort(404))


def _add_lead_entry(lead, body, kind='note'):
    lead.notes.append(LeadNote(
        user_id=current_user.id, author_name=current_user.display_name[:128], kind=kind,
        body=body, created_at=utcnow(),
    ))
    lead.is_read = True  # whoever wrote this has seen the lead


@admin_bp.post('/leads/<int:id>/follow-up')
@admin_required
def lead_follow_up(id):
    lead = db.session.get(Lead, id) or abort(404)
    form = {
        key: (request.form.get(key) or '').strip()
        for key in ('stage', 'next_follow_up_at', 'assigned_user_id')
    }
    errors, changes = [], []
    if form['stage'] not in Lead.STAGES:
        errors.append('Choose a stage.')

    assignee = None
    if form['assigned_user_id']:
        assignee = db.session.get(User, int(form['assigned_user_id'])) if re.fullmatch(
            r'\d{1,9}', form['assigned_user_id']) else None
        if not assignee or (not assignee.is_active and assignee.id != lead.assigned_user_id):
            errors.append('Choose an active staff member.')

    due = None
    if form['next_follow_up_at']:
        try:
            local_due = datetime.strptime(form['next_follow_up_at'][:16], '%Y-%m-%dT%H:%M')
        except ValueError:
            errors.append('Enter a valid follow-up date and time.')
        else:
            current = to_dealership_time(lead.next_follow_up_at)
            if current and current.strftime('%Y-%m-%dT%H:%M') == form['next_follow_up_at'][:16]:
                due = lead.next_follow_up_at
            elif not datetime(2000, 1, 1) < local_due < datetime(9000, 1, 1):
                errors.append('Enter a valid follow-up date and time.')
            else:
                due = dealership_local_to_utc(local_due)
                if not utcnow() < due < utcnow() + timedelta(days=731):
                    errors.append('Choose a follow-up time in the future, within two years.')
    if errors:
        for message in errors:
            flash(message, 'danger')
        return _lead_page_for(lead, follow_up=form, status=422)

    if form['stage'] not in Lead.OPEN_STAGES:
        due = None  # a won or lost lead needs no reminder
    if form['stage'] != lead.stage:
        changes.append(f"Stage: {lead.stage_label} to {Lead.STAGES[form['stage']]}.")
        lead.stage = form['stage']
    if due != lead.next_follow_up_at:
        changes.append(f'Follow-up set for {_local_text(due)}.' if due else 'Follow-up cleared.')
        lead.next_follow_up_at = due
    if (assignee.id if assignee else None) != lead.assigned_user_id:
        changes.append(f'Assigned to {assignee.display_name}.' if assignee else 'Unassigned.')
        lead.assigned_user = assignee
    if changes:
        _add_lead_entry(lead, ' '.join(changes), kind='change')
        db.session.commit()
        flash(' '.join(changes), 'success')
    else:
        flash('Nothing changed.', 'info')
    return redirect(url_for('admin.lead_detail', id=lead.id))


@admin_bp.post('/leads/<int:id>/notes')
@admin_required
def lead_note_add(id):
    lead = db.session.get(Lead, id) or abort(404)
    body = (request.form.get('body') or '').replace('\r\n', '\n').strip()
    if not body or len(body) > MAX_LEAD_NOTE:
        flash(
            'Write a note first.' if not body else f'Keep notes to {MAX_LEAD_NOTE:,} characters.', 'danger')
        return _lead_page_for(lead, note=body, status=422)
    _add_lead_entry(lead, body)
    db.session.commit()
    flash('Note added.', 'success')
    return redirect(url_for('admin.lead_detail', id=lead.id) + '#notes')


# ------------------------------ SHOPPER DEMAND ------------------------------

DEMAND_EVENTS = ('search', 'homepage_inventory_search', 'inventory_filter')
DEMAND_PERIODS = (30, 90)
LITTLE_DATA = 20  # visits below which the page says not to draw conclusions
# A word we do not recognise could be a name, so it is shown only once several
# separate visits have used it.
SHARED_WORD_VISITS = 3
BUDGETS = (
    ('Under $5,000', 0, 5000), ('$5,000 to $9,999', 5000, 10000),
    ('$10,000 to $14,999', 10000, 15000), ('$15,000 to $19,999', 15000, 20000),
    ('$20,000 to $29,999', 20000, 30000), ('$30,000 and up', 30000, None),
)
_CONTACT_DETAIL = re.compile(r'@|(?:\d\D{0,2}){7,}')
# Catalog models that are also ordinary search words.
_AMBIGUOUS_MODELS = {'convertible', 'fit', 'is', 'es'}


def _key(text):
    return re.sub(r'\W', '', (text or '').lower())


class _DemandReader:
    """Turns recorded searches into criteria and checks them against public stock."""

    def __init__(self):
        rows = Vehicle.query.with_entities(
            Vehicle.make, Vehicle.model, Vehicle.body_style, Vehicle.exterior_color,
            Vehicle.status, Vehicle.is_coming_soon,
        ).distinct().all()
        stock = [row for row in rows if row[4] == 'available' and not row[5]]
        self.makes = sorted({row[0] for row in stock if row[0]})
        self.styles = sorted({row[2] for row in rows if row[2]})
        self.colors = sorted({row[3] for row in rows if row[3]})
        # Stock spellings first, then models we have sold, then the general catalog.
        models, makes_by_model = {}, defaultdict(set)
        catalog = [(make, model) for make, names in MAKE_MODELS.items() for model in names]
        for make, model in [(r[0], r[1]) for r in stock] + [(r[0], r[1]) for r in rows] + catalog:
            # "Silverado" should be understood as well as "Silverado 1500".
            for name in (model, re.sub(r'\s+\d+\w*$', '', model or '')):
                if len(_key(name)) < 2 or _key(name) in _AMBIGUOUS_MODELS:
                    continue
                models.setdefault(_key(name), name)
                makes_by_model[_key(name)].add(make)
        self.models = list(models.values())
        self.model_names = models
        self.makes_by_model = makes_by_model
        self.make_names = {_key(name): name for name in (*KNOWN_MAKES, *MAKE_MODELS, *self.makes)}
        self._counts = {}

    def read(self, text='', **filters):
        """ParsedSearch for free text plus form filters; unknown filter values become terms."""
        text = text if isinstance(text, str) else ''
        if _CONTACT_DETAIL.search(text):
            text = ''
        parsed = parse_search(
            text, makes=self.makes, models=self.models, body_styles=self.styles, colors=self.colors)
        unknown = []
        for name, known in (('make', self.make_names), ('model', self.model_names)):
            value = filters.get(name)
            if isinstance(value, str) and value.strip():
                if _key(value) in known:
                    setattr(parsed, name, known[_key(value)])
                elif not _CONTACT_DETAIL.search(value):
                    unknown.append(value.strip().lower()[:40])
        style = filters.get('body_style')
        if isinstance(style, str) and style.strip():
            as_text = parse_search(style, body_styles=self.styles)
            if as_text.body_style:
                parsed.body_style, parsed.body_patterns = as_text.body_style, as_text.body_patterns
        if filters.get('title_status') in ('clean', 'rebuilt', 'salvage'):
            parsed.title_status = filters['title_status']
        for name in ('min_price', 'max_price', 'max_mileage'):
            try:
                amount = int(float(filters.get(name) or 0))
            except (TypeError, ValueError, OverflowError):
                continue
            if 0 < amount <= 1_000_000:
                setattr(parsed, name, amount)
        if parsed.body_style:
            parsed.body_style = self.style_name(parsed)
        if parsed.model and not parsed.make:
            makes = self.makes_by_model.get(_key(parsed.model), ())
            if len(makes) == 1:
                parsed.make = next(iter(makes))
        parsed.terms = parsed.terms + unknown
        return parsed

    @staticmethod
    def style_name(parsed):
        """One name per style, so "Sport Utility" and "SUV" count together."""
        for name, (_, fragments) in BODY_STYLES.items():
            if any(f in parsed.body_style.lower() for f in fragments):
                parsed.body_patterns = fragments
                return name
        return parsed.body_style

    def in_stock(self, parsed):
        from app.routes import _apply_parsed_search, _vehicle_list_query

        key = self.label(parsed)
        if key not in self._counts:
            # Match model names loosely: "Silverado" should find a "Silverado 1500".
            query = _apply_parsed_search(_vehicle_list_query(), replace(parsed, model=None), set())
            if parsed.model:
                query = query.filter(Vehicle.model.icontains(parsed.model, autoescape=True))
            self._counts[key] = query.count()
        return self._counts[key]

    @staticmethod
    def label(parsed):
        from app.smart_search import _Parser

        parser = _Parser('', (), (), (), ())
        parser.result = replace(parsed, chips=[])
        parser.build_chips()
        return ', '.join(parser.result.chips)


def _recorded_searches(days):
    """(visit id, time, text, filters) for shoppers' searches, without known bots."""
    rows = (
        db.session.query(
            AnalyticsEvent.session_id, AnalyticsEvent.created_at, AnalyticsEvent.event_name,
            AnalyticsEvent.label, AnalyticsEvent.meta_json,
        )
        .outerjoin(PageView, AnalyticsEvent.page_view_id == PageView.id)
        .filter(
            AnalyticsEvent.event_name.in_(DEMAND_EVENTS),
            AnalyticsEvent.created_at >= utcnow() - timedelta(days=days),
            or_(PageView.id.is_(None), PageView.device_type.is_(None), PageView.device_type != 'bot'),
        )
        .order_by(AnalyticsEvent.created_at.desc()).limit(20000)
    )
    for visit, at, name, label, meta_json in rows:
        try:
            meta = json.loads(meta_json or '{}')
        except ValueError:
            meta = {}
        meta = meta if isinstance(meta, dict) else {}
        text = meta.get('search_term') or ''
        if name == 'search':
            text = text or label or ''
            meta = {}
        yield visit, at, text, meta


def _group_requests(reader, requests):
    """Group (who, when, text, filters) by criteria, counting each person or visit once.

    Returns (groups, unread) where unread counts those with nothing we can show.
    """
    parsed_rows, word_users = [], defaultdict(set)
    for who, at, text, filters in requests:
        names = ('make', 'model', 'body_style', 'title_status', 'min_price', 'max_price', 'max_mileage')
        parsed = reader.read(text, **{name: filters.get(name) for name in names})
        if not parsed.chips and not parsed.terms and not text and not reader.label(parsed):
            continue  # a form submitted with nothing in it
        parsed_rows.append((who, at, parsed))
        for term in parsed.terms:
            word_users[term].add(who)
    groups, unread = {}, set()
    for who, at, parsed in parsed_rows:
        parsed.terms = [t for t in parsed.terms if len(word_users[t]) >= SHARED_WORD_VISITS]
        label = reader.label(parsed)
        if not label:
            unread.add(who)
            continue
        group = groups.setdefault(label, {'label': label, 'parsed': parsed, 'who': set(), 'last': at})
        group['who'].add(who)
        group['last'] = max(group['last'], at)
    ordered = sorted(groups.values(), key=lambda g: (-len(g['who']), -g['last'].timestamp()))
    for group in ordered:
        group['count'] = len(group['who'])
    return ordered, len(unread)


def build_shopper_demand(days=30):
    """Demand for the last ``days``: aggregated criteria and counts only, no shopper details."""
    from app.routes import _vehicle_list_query

    reader = _DemandReader()
    groups, unread = _group_requests(reader, _recorded_searches(days))
    makes, styles, budgets = defaultdict(set), defaultdict(set), defaultdict(set)
    visits = set()
    for group in groups:
        parsed, who = group['parsed'], group['who']
        visits |= who
        if parsed.make:
            makes[parsed.make] |= who
        if parsed.body_style:
            styles[parsed.body_style] |= who
        if parsed.max_price is not None:
            # "Under $10,000" belongs with the cars just below that price.
            for label, low, high in BUDGETS:
                if parsed.max_price > low and (high is None or parsed.max_price <= high):
                    budgets[label] |= who
        group['in_stock'] = reader.in_stock(parsed)

    def ranked(counts, key):
        return [
            {'label': name, 'count': len(who), 'in_stock': reader.in_stock(reader.read(**{key: name}))}
            for name, who in sorted(counts.items(), key=lambda item: (-len(item[1]), item[0]))
        ][:10]

    prices = [float(vehicle.display_price or 0) for vehicle in _vehicle_list_query().all()]
    return {
        'days': days, 'visits': len(visits), 'unread': unread,
        'little_data': len(visits) < LITTLE_DATA,
        'no_match': [group for group in groups if not group['in_stock']][:25],
        'matched': [group for group in groups if group['in_stock']][:10],
        'makes': ranked(makes, 'make'), 'styles': ranked(styles, 'body_style'),
        'budgets': [
            {
                'label': label, 'count': len(budgets[label]),
                'in_stock': sum(low <= price and (high is None or price < high) for price in prices),
            }
            for label, low, high in BUDGETS
        ] if budgets else [],
        'alerts': _alert_demand(reader), 'stock_total': len(prices),
    }


def _alert_demand(reader):
    """Active inventory alerts grouped by what they ask for, counting each customer once."""
    alerts = InventoryAlert.query.filter_by(status='active').all()
    watched, requests = {}, []
    for alert in alerts:
        who = (alert.customer_email or '').strip().lower() or f'alert-{alert.id}'
        if alert.alert_type == 'vehicle':
            if not alert.vehicle_id:
                continue
            vehicle = db.session.get(Vehicle, alert.vehicle_id)
            group = watched.setdefault(alert.vehicle_id, {
                'label': f'Price drop on {vehicle.title}', 'who': set(),
                'in_stock': int(vehicle.status == 'available' and not vehicle.is_coming_soon),
            })
            group['who'].add(who)
            continue
        requests.append((who, alert.created_at, alert.search_query or '', {
            name: getattr(alert, name) for name in
            ('make', 'body_style', 'title_status', 'min_price', 'max_price', 'max_mileage')
        }))
    groups, unread = _group_requests(reader, requests)
    for group in groups:
        group['in_stock'] = reader.in_stock(group['parsed'])
    rows = [
        {'label': g['label'], 'count': len(g['who']), 'in_stock': g['in_stock']}
        for g in [*groups, *watched.values()]
    ]
    return {'rows': sorted(rows, key=lambda row: -row['count'])[:25], 'unread': unread}


@admin_bp.route('/shopper-demand')
@admin_required
def shopper_demand():
    days = request.args.get('days', 30, type=int)
    days = days if days in DEMAND_PERIODS else 30
    return render_template(
        'admin/shopper_demand.html', report=build_shopper_demand(days), periods=DEMAND_PERIODS,
        shared_word_visits=SHARED_WORD_VISITS,
    )


# ------------------------------ SEARCH HEALTH ------------------------------

MIN_PHOTOS = 6
MIN_DESCRIPTION = 150
MAX_SEARCH_TITLE = 60
MAX_SEARCH_DESCRIPTION = 160


def _plain(value):
    return ' '.join(str(value or '').split())


def listing_issues():
    """[(vehicle, [issue text])] for public available listings that need a fix."""
    from app.routes import _search_title, _vehicle_title_parts

    vehicles = (
        Vehicle.query.options(selectinload(Vehicle.images))
        .filter_by(status='available', is_coming_soon=False)
        .order_by(Vehicle.created_at.desc(), Vehicle.id.desc()).all()
    )
    bodies = Counter(_plain(v.description).lower() for v in vehicles)
    metas = Counter(_plain(v.seo_description).lower() for v in vehicles)
    rows = []
    for vehicle in vehicles:
        issues = []
        photos = len(vehicle.images)
        if not photos:
            issues.append('No photos')
        elif photos < MIN_PHOTOS:
            issues.append(f"Only {photos} photo{'' if photos == 1 else 's'} (aim for {MIN_PHOTOS} or more)")
        description = _plain(vehicle.description)
        if not description:
            issues.append('No description')
        elif len(description) < MIN_DESCRIPTION:
            issues.append(f'Short description ({len(description)} characters, aim for {MIN_DESCRIPTION} or more)')
        if description and bodies[description.lower()] > 1:
            issues.append('Same description as another listing')
        for field, label in (
            ('vin', 'VIN'), ('body_style', 'body style'), ('engine', 'engine'),
            ('transmission', 'transmission'), ('exterior_color', 'exterior color'),
        ):
            if not _plain(getattr(vehicle, field)):
                issues.append(f'No {label}')
        # Same rule the public listing page uses for its <title>.
        title = (
            _search_title(vehicle.seo_title, limit=70) if vehicle.seo_title
            else _vehicle_title_parts(vehicle)
        )
        if len(title) > MAX_SEARCH_TITLE:
            issues.append(f'Search title is {len(title)} characters (over {MAX_SEARCH_TITLE} may be cut off)')
        # Without custom text the page writes its own description and keeps it within the limit.
        meta = _plain(vehicle.seo_description)
        if len(meta) > MAX_SEARCH_DESCRIPTION:
            issues.append(
                f'Search description is {len(meta)} characters (over {MAX_SEARCH_DESCRIPTION} may be cut off)')
        if meta and metas[meta.lower()] > 1:
            issues.append('Same search description as another listing')
        if issues:
            rows.append((vehicle, issues))
    return rows, len(vehicles)


def site_checks():
    """[{'label', 'ok', 'detail', 'endpoint'}] for site-wide settings."""
    from app.google_reviews import stored_google_rating, stored_google_review_count

    config = current_app.config
    city = config.get('BUSINESS_CITY') or ''
    headline = _plain(SiteSetting.get('home_hero_title'))
    rating, count = stored_google_rating(), stored_google_review_count()
    profile = _plain(SiteSetting.get('google_business_url')) or _plain(config.get('GOOGLE_BUSINESS_URL'))
    holidays = undecided_holidays()
    tag = bool(sanitize_gsc_tag(SiteSetting.get('google_search_console') or ''))
    return [
        {
            'label': 'Google Business Profile link', 'ok': bool(profile), 'endpoint': 'admin.settings',
            'detail': 'Saved.' if profile else 'Add the link to your Google profile.',
        },
        {
            'label': 'Google review count and rating', 'ok': bool(rating and count),
            'endpoint': 'admin.settings',
            'detail': (
                f'{rating} stars from {count} reviews saved. Update them when Google shows new numbers.'
                if rating and count else 'Save both numbers as they appear on your Google profile.'
            ),
        },
        {
            'label': 'Search Console tag', 'ok': tag, 'endpoint': 'admin.settings',
            'detail': 'Saved.' if tag else
                      'No valid tag is saved. This is fine if you verified the site another way, such as DNS.',
        },
        {
            'label': 'Homepage headline', 'ok': bool(city and city.lower() in headline.lower()),
            'endpoint': 'admin.settings',
            'detail': f'"{headline}"' if city.lower() in headline.lower()
                      else f'The headline does not mention {city}.',
        },
        {
            'label': 'Holiday hours', 'ok': not holidays, 'endpoint': 'admin.business_hours',
            'detail': (
                'Decide hours for ' + ', '.join(
                    f"{h['name']} ({h['date'].strftime('%b')} {h['date'].day})" for h in holidays) + '.'
                if holidays else f'Nothing to decide in the next {HOLIDAY_WARNING_DAYS} days.'
            ),
        },
    ]


def search_health_summary():
    """Counts for the dashboard; every value is an int.

    {'listings', 'listings_with_issues', 'listing_issues', 'site_issues'}
    """
    rows, total = listing_issues()
    return {
        'listings': total, 'listings_with_issues': len(rows),
        'listing_issues': sum(len(issues) for _, issues in rows),
        'site_issues': sum(not check['ok'] for check in site_checks()),
    }


@admin_bp.route('/search-health')
@admin_required
def search_health():
    rows, total = listing_issues()
    return render_template('admin/search_health.html', rows=rows, total=total, checks=site_checks())
