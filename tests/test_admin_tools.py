"""Hours and closures, lead follow-up, shopper demand, and search health."""
import importlib
import json
import os
import unittest
from datetime import date, datetime, timedelta
from tempfile import TemporaryDirectory
from unittest.mock import patch

from alembic.migration import MigrationContext
from alembic.operations import Operations
from flask import g
from sqlalchemy import create_engine, inspect, text

from app import create_app, db
from app.admin_tools import (
    build_shopper_demand, federal_holidays, follow_ups_due, listing_issues, search_health_summary,
    undecided_holidays,
)
from app.models import (
    AnalyticsEvent, InventoryAlert, Lead, LeadNote, PageView, SiteSetting, User, Vehicle,
    VehicleImage, utcnow,
)
from app.outreach import delete_lead_record
from app.shopper import appointment_slots
from app.utils import (
    HOURS_EXCEPTIONS_KEY, HOURS_WEEKLY_KEY, WEEKDAY_NAMES, _opening_hours_spec, _special_hours_spec,
    business_hours, dealership_local_to_utc, dealership_open_status, structured_data_local_business,
)
from config import TestingConfig

CLOSURE_MIGRATION = 'migrations.versions.v6d7e8f9a0b1_close_christmas_and_new_year'


class AdminToolsTestCase(unittest.TestCase):
    csrf = False

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.app = create_app(type('AdminToolsConfig', (TestingConfig,), {
            'UPLOAD_FOLDER': os.path.join(self.tmp.name, 'public'),
            'PRIVATE_UPLOAD_FOLDER': os.path.join(self.tmp.name, 'private'),
            'WTF_CSRF_ENABLED': self.csrf, 'ADMIN_TWO_FACTOR_REQUIRED': False,
        }))
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        SiteSetting.invalidate_cache()
        self.admin = User(username='boss', role=User.ROLE_ADMIN, full_name='Boss', profile_complete=True)
        self.seller = User(username='sam', role=User.ROLE_SALESMAN, full_name='Sam', profile_complete=True)
        for user in (self.admin, self.seller):
            user.set_password('long-enough-password')
        db.session.add_all([self.admin, self.seller])
        db.session.commit()
        for target in ('app.admin.requires_two_factor', 'app.two_factor.requires_two_factor'):
            patcher = patch(target, return_value=False)
            patcher.start()
            self.addCleanup(patcher.stop)
        limit = patch('app.admin.rate_limit_exceeded', return_value=False)
        limit.start()
        self.addCleanup(limit.stop)
        self.sign_in(self.admin)

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        db.engine.dispose()
        SiteSetting.invalidate_cache()
        self.ctx.pop()
        self.tmp.cleanup()

    def new_client(self):
        g.pop('_login_user', None)  # the shared app context remembers the last user
        return self.app.test_client()

    def sign_in(self, user):
        self.client = self.new_client()
        token = self.client.get('/admin/mobile/session').json['csrf_token']
        response = self.client.post('/admin/login', data={
            'username': user.username, 'password': 'long-enough-password', 'csrf_token': token})
        self.assertEqual(response.headers['Location'], '/admin/dashboard')

    def save_exceptions(self, **days):
        SiteSetting.set(HOURS_EXCEPTIONS_KEY, json.dumps(
            {day.replace('_', '-')[1:]: item for day, item in days.items()}))
        db.session.commit()

    def vehicle(self, **values):
        defaults = dict(
            year=2016, make='Kia', model='Forte', price=6999, mileage=27000, status='available',
            body_style='Sedan', title_status='clean',
        )
        vehicle = Vehicle(**{**defaults, **values})
        db.session.add(vehicle)
        db.session.flush()
        vehicle.ensure_slug()
        db.session.commit()
        return vehicle

    def lead(self, **values):
        lead = Lead(**{'name': 'Pat Buyer', 'email': 'pat@example.com', **values})
        db.session.add(lead)
        db.session.commit()
        return lead


class PermissionTests(AdminToolsTestCase):
    def test_hours_are_admin_only_and_other_tools_open_to_staff(self):
        lead = self.lead()
        self.sign_in(self.seller)
        self.assertEqual(self.client.get('/admin/hours').status_code, 302)
        for path in ('/admin/hours', '/admin/hours/exceptions', '/admin/hours/exceptions/delete'):
            self.assertEqual(self.client.post(path, data={
                'date': '2099-01-01', 'kind': 'closed'}).status_code, 302)
        self.assertIsNone(SiteSetting.query.filter_by(key=HOURS_EXCEPTIONS_KEY).first())
        for path in ('/admin/shopper-demand', '/admin/search-health', '/admin/leads', f'/admin/leads/{lead.id}'):
            self.assertEqual(self.client.get(path).status_code, 200, path)

    def test_anonymous_visitors_are_sent_to_login(self):
        lead = self.lead()
        anonymous = self.new_client()
        for path in ('/admin/hours', '/admin/shopper-demand', '/admin/search-health', f'/admin/leads/{lead.id}'):
            self.assertIn('/admin/login', anonymous.get(path).headers['Location'])
        self.assertIn('/admin/login', anonymous.post(
            f'/admin/leads/{lead.id}/notes', data={'body': 'x'}).headers['Location'])
        self.assertEqual(LeadNote.query.count(), 0)


class CsrfTests(AdminToolsTestCase):
    csrf = True

    def test_every_new_post_requires_a_token(self):
        lead = self.lead()
        self.save_exceptions(_2099_01_01={'kind': 'closed'})
        hours = {f'{day}_closed': '1' for day in WEEKDAY_NAMES}
        for path, data in (
            ('/admin/hours', hours),
            ('/admin/hours/exceptions', {'date': date.today() + timedelta(days=5), 'kind': 'closed'}),
            ('/admin/hours/exceptions/delete', {'date': '2099-01-01'}),
            (f'/admin/leads/{lead.id}/follow-up', {'stage': 'won'}),
            (f'/admin/leads/{lead.id}/notes', {'body': 'x'}),
        ):
            with self.assertLogs(self.app.logger, 'WARNING') as logs:
                self.client.post(path, data=data)
            self.assertIn('CSRF validation failed', logs.output[0])
        self.assertEqual((LeadNote.query.count(), db.session.get(Lead, lead.id).stage), (0, 'new'))
        self.assertIsNone(SiteSetting.query.filter_by(key=HOURS_WEEKLY_KEY).first())
        self.assertEqual(
            json.loads(SiteSetting.query.filter_by(key=HOURS_EXCEPTIONS_KEY).one().value),
            {'2099-01-01': {'kind': 'closed'}})


class HoursTests(AdminToolsTestCase):
    winter, summer = datetime(2026, 12, 14, 12), datetime(2026, 7, 13, 12)

    def weekly_form(self, **changes):
        data = {'seasonal': '1', 'standard_close': '17:30', 'daylight_close': '18:30'}
        for day in WEEKDAY_NAMES:
            data[f'{day}_opens'], data[f'{day}_closes'] = '10:00', '17:30'
        data['Sunday_closed'] = '1'
        return {**data, **changes}

    def test_nothing_changes_until_staff_save(self):
        self.assertEqual(business_hours(self.winter), self.app.config['BUSINESS_HOURS'])
        self.assertEqual(business_hours(self.summer)['Monday'], '10:00 AM - 6:30 PM')
        self.assertNotIn('specialOpeningHoursSpecification', structured_data_local_business())
        self.assertIn('Nothing changes until you save', self.client.get('/admin/hours').text)

    def test_saving_the_prefilled_form_keeps_the_same_hours(self):
        before = [business_hours(self.winter), business_hours(self.summer)]
        self.assertEqual(self.client.post('/admin/hours', data=self.weekly_form()).status_code, 302)
        self.assertIsNotNone(SiteSetting.query.filter_by(key=HOURS_WEEKLY_KEY).first())
        self.assertEqual([business_hours(self.winter), business_hours(self.summer)], before)

    def test_weekly_changes_reach_status_schema_and_slots(self):
        self.client.post('/admin/hours', data=self.weekly_form(
            Monday_closed='1', Tuesday_opens='12:00', Tuesday_closes='16:00'))
        self.assertEqual(dealership_open_status(self.winter)['label'], 'Opens tomorrow at 12:00 PM')
        days = {spec['dayOfWeek']: spec for spec in _opening_hours_spec(self.winter)}
        self.assertNotIn('Monday', days)
        self.assertEqual((days['Tuesday']['opens'], days['Tuesday']['closes']), ('12:00', '16:00'))
        with patch('app.shopper.dealership_now', return_value=datetime(2026, 12, 13, 8)):
            slots = appointment_slots()
        self.assertFalse([slot for slot in slots if slot.weekday() == 0])
        self.assertEqual([s.hour for s in slots if s.date() == date(2026, 12, 15)], [12, 13, 14, 15])

    def test_seasonal_closing_can_be_turned_off(self):
        self.client.post('/admin/hours', data=self.weekly_form(seasonal=''))
        self.assertEqual(business_hours(self.summer)['Monday'], '10:00 AM - 5:30 PM')

    def test_closing_time_follows_the_clock_change(self):
        # Clocks go forward on Sunday, March 14, 2027.
        self.assertEqual(
            dealership_open_status(datetime(2027, 3, 12, 18))['label'], 'Opens tomorrow at 10:00 AM')
        self.assertEqual(dealership_open_status(datetime(2027, 3, 15, 18))['label'], 'Open until 6:30 PM')

    def test_invalid_weekly_hours_are_rejected_and_kept_on_screen(self):
        for changes, message in (
            ({'Monday_opens': '18:00'}, 'Monday: closing time must be after opening time.'),
            ({'Monday_opens': ''}, 'Monday: enter an opening and a closing time.'),
            ({'daylight_close': 'late'}, 'Daylight saving hours: enter both closing times.'),
            ({'daylight_close': '09:00'}, 'the daylight saving closing time must be after opening time'),
        ):
            with self.subTest(message=message):
                response = self.client.post('/admin/hours', data=self.weekly_form(**changes))
                self.assertEqual(response.status_code, 422)
                self.assertIn(message, response.text)
        self.assertIsNone(SiteSetting.query.filter_by(key=HOURS_WEEKLY_KEY).first())

    def test_slots_are_never_offered_outside_posted_hours(self):
        with patch('app.shopper.dealership_now', return_value=datetime(2026, 12, 13, 8)):
            slots = appointment_slots()
        self.assertTrue(slots)
        self.assertEqual({slot.hour for slot in slots}, set(range(10, 18)))  # opens at 10, not 9

    def test_special_hours_and_notes_are_shown_and_escaped(self):
        with patch('app.admin_tools.dealership_today', return_value=date(2026, 12, 12)):
            response = self.client.post('/admin/hours/exceptions', data={
                'date': '2026-12-24', 'kind': 'special', 'opens': '10:00', 'closes': '13:00',
                'note': '<b>Early</b>',
            })
            self.assertEqual(response.status_code, 302)
            page = self.client.get('/admin/hours').text
        self.assertIn('&lt;b&gt;Early&lt;/b&gt;', page)
        self.assertNotIn('<b>Early</b>', page)
        self.assertEqual(
            business_hours(datetime(2026, 12, 20))['Thursday'], '10:00 AM - 1:00 PM, Dec 24 (<b>Early</b>)')
        self.assertEqual(business_hours(datetime(2026, 12, 10))['Thursday'], '10:00 AM - 5:30 PM')
        self.assertEqual(
            dealership_open_status(datetime(2026, 12, 24, 14))['label'], 'Opens tomorrow at 10:00 AM')
        with patch('app.shopper.dealership_now', return_value=datetime(2026, 12, 24, 8)):
            hours = [s.hour for s in appointment_slots() if s.date() == date(2026, 12, 24)]
        self.assertEqual(hours, [10, 11, 12])

    def test_invalid_dates_are_rejected(self):
        with patch('app.admin_tools.dealership_today', return_value=date(2026, 12, 12)):
            for data in (
                {'date': 'x', 'kind': 'closed'}, {'date': '2026-12-11', 'kind': 'closed'},
                {'date': '2026-12-25', 'kind': 'maybe'}, {'date': '2026-12-25', 'kind': 'special'},
                {'date': '2026-12-25', 'kind': 'closed', 'note': 'x' * 61},
            ):
                with self.subTest(data=data):
                    self.assertEqual(
                        self.client.post('/admin/hours/exceptions', data=data).status_code, 422)
        self.assertIsNone(SiteSetting.query.filter_by(key=HOURS_EXCEPTIONS_KEY).first())
        self.assertEqual(
            self.client.post('/admin/hours/exceptions/delete', data={'date': '2026-12-25'}).status_code, 404)

    def test_unreadable_saved_hours_fall_back_to_config(self):
        SiteSetting.set(HOURS_WEEKLY_KEY, 'not json')
        SiteSetting.set(HOURS_EXCEPTIONS_KEY, '[1]')
        db.session.commit()
        self.assertEqual(business_hours(self.winter), self.app.config['BUSINESS_HOURS'])

    def test_federal_holidays(self):
        days = dict(federal_holidays(2027))
        for day, name in {
            date(2027, 1, 18): 'Martin Luther King Jr. Day', date(2027, 2, 15): "Presidents' Day",
            date(2027, 5, 31): 'Memorial Day', date(2027, 9, 6): 'Labor Day',
            date(2027, 10, 11): 'Columbus Day', date(2027, 11, 25): 'Thanksgiving Day',
            date(2027, 7, 4): 'Independence Day', date(2027, 7, 5): 'Independence Day (observed)',
        }.items():
            self.assertEqual(days[day], name)

    def test_undecided_holidays_wait_for_a_person(self):
        today = date(2026, 12, 12)
        self.assertEqual(undecided_holidays(today=today), [
            {'date': date(2026, 12, 25), 'name': 'Christmas Day', 'days_away': 13},
            {'date': date(2027, 1, 1), 'name': "New Year's Day", 'days_away': 20},
        ])
        self.assertTrue(dealership_open_status(datetime(2026, 12, 25, 12))['is_open'])  # never automatic
        # Sunday, July 4, 2027 is already a closed day; the observed Monday still needs an answer.
        self.assertEqual(
            [h['date'] for h in undecided_holidays(today=date(2027, 6, 25))], [date(2027, 7, 5)])
        with patch('app.admin_tools.dealership_today', return_value=today):
            self.assertIn('Are you open?', self.client.get('/admin/hours').text)
            self.client.post('/admin/hours/exceptions', data={'date': '2026-12-25', 'kind': 'regular'})
            self.assertEqual([h['name'] for h in undecided_holidays()], ["New Year's Day"])
            self.client.post('/admin/hours/exceptions/delete', data={'date': '2026-12-25'})
            self.assertEqual(len(undecided_holidays()), 2)


class ConfirmedClosureTests(AdminToolsTestCase):
    """The closures the owner confirmed, as the migration ships them."""

    def migrate(self):
        migration = importlib.import_module(CLOSURE_MIGRATION)
        db.session.commit()
        with db.engine.begin() as connection:
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()
                migration.downgrade()  # must leave saved dates alone
        db.session.expire_all()

    def stored(self):
        return json.loads(SiteSetting.query.filter_by(key=HOURS_EXCEPTIONS_KEY).one().value)

    def test_both_dates_are_closed_everywhere(self):
        self.migrate()
        self.assertEqual(self.stored(), {
            '2026-12-25': {'kind': 'closed', 'note': 'Christmas Day'},
            '2027-01-01': {'kind': 'closed', 'note': "New Year's Day"},
        })
        for day in (25, 32):
            noon = datetime(2026, 12, 1, 12) + timedelta(days=day - 1)
            self.assertEqual(
                dealership_open_status(noon), {'is_open': False, 'label': 'Opens tomorrow at 10:00 AM'})
        specs = _special_hours_spec(datetime(2026, 12, 12, 12))
        self.assertEqual(
            [(s['validFrom'], s['validThrough'], s['opens'], s['closes']) for s in specs],
            [('2026-12-25', '2026-12-25', '00:00', '00:00'), ('2027-01-01', '2027-01-01', '00:00', '00:00')])
        for start, closed, open_day in (
            (datetime(2026, 12, 20, 8), date(2026, 12, 25), date(2026, 12, 24)),
            (datetime(2026, 12, 27, 8), date(2027, 1, 1), date(2026, 12, 31)),
        ):
            with patch('app.shopper.dealership_now', return_value=start):
                days = {slot.date() for slot in appointment_slots()}
            self.assertNotIn(closed, days)
            self.assertIn(open_day, days)
        self.assertEqual(undecided_holidays(today=date(2026, 12, 12)), [])

    def test_christmas_eve_keeps_normal_hours_and_points_past_christmas(self):
        self.migrate()
        self.assertEqual(
            dealership_open_status(datetime(2026, 12, 24, 12)), {'is_open': True, 'label': 'Open until 5:30 PM'})
        self.assertEqual(
            dealership_open_status(datetime(2026, 12, 24, 18)),
            {'is_open': False, 'label': 'Opens Saturday at 10:00 AM'})  # December 26
        self.assertEqual(business_hours(datetime(2026, 12, 24))['Friday'], 'Closed, Dec 25 (Christmas Day)')
        with patch('app.admin_tools.dealership_today', return_value=date(2026, 12, 12)):
            page = self.client.get('/admin/hours').text
        self.assertIn('Christmas Eve', page)
        self.assertIn('New Year&#39;s Eve', page)

    def test_staff_decisions_are_never_overwritten(self):
        self.save_exceptions(_2026_12_25={'kind': 'regular'}, _2026_12_24={'kind': 'closed'})
        self.migrate()
        self.assertEqual(self.stored(), {
            '2026-12-24': {'kind': 'closed'}, '2026-12-25': {'kind': 'regular'},
            '2027-01-01': {'kind': 'closed', 'note': "New Year's Day"},
        })


class LeadFollowUpTests(AdminToolsTestCase):
    def save(self, lead, **data):
        return self.client.post(f'/admin/leads/{lead.id}/follow-up', data={'stage': lead.stage, **data})

    def local(self, **delta):
        from app.utils import dealership_now
        return (dealership_now() + timedelta(**delta)).strftime('%Y-%m-%dT%H:%M')

    def test_follow_up_is_saved_with_a_history_entry(self):
        lead = self.lead()
        self.sign_in(self.seller)
        due = self.local(days=2)
        response = self.save(lead, stage='contacted', next_follow_up_at=due, assigned_user_id=self.admin.id)
        self.assertEqual(response.status_code, 302)
        db.session.refresh(lead)
        self.assertEqual((lead.stage, lead.assigned_user_id, lead.is_read), ('contacted', self.admin.id, True))
        self.assertEqual(lead.next_follow_up_at, dealership_local_to_utc(datetime.strptime(due, '%Y-%m-%dT%H:%M')))
        note = LeadNote.query.one()
        self.assertEqual((note.kind, note.author_name), ('change', 'Sam'))
        self.assertIn('Stage: New to Contacted.', note.body)
        self.save(lead, stage='won', next_follow_up_at=due, assigned_user_id=self.admin.id)
        db.session.refresh(lead)
        self.assertIsNone(lead.next_follow_up_at)

    def test_follow_up_validation(self):
        lead = self.lead()
        gone = User(username='gone', is_active_user=False, profile_complete=True)
        gone.set_password('long-enough-password')
        db.session.add(gone)
        db.session.commit()
        for data in (
            {'stage': 'sold'}, {'next_follow_up_at': 'soon'}, {'next_follow_up_at': self.local(days=-1)},
            {'next_follow_up_at': '0001-01-01T00:00'}, {'next_follow_up_at': self.local(days=900)},
            {'assigned_user_id': gone.id}, {'assigned_user_id': '9999'}, {'assigned_user_id': 'x'},
        ):
            with self.subTest(data=data):
                self.assertEqual(self.save(lead, **data).status_code, 422)
        self.assertEqual(LeadNote.query.count(), 0)

    def test_overdue_lead_can_change_stage_without_moving_its_date(self):
        past = utcnow().replace(second=0, microsecond=0) - timedelta(days=3)
        lead = self.lead(next_follow_up_at=past)
        from app.utils import to_dealership_time
        shown = to_dealership_time(past).strftime('%Y-%m-%dT%H:%M')
        self.assertEqual(self.save(lead, stage='contacted', next_follow_up_at=shown).status_code, 302)
        db.session.refresh(lead)
        self.assertEqual((lead.stage, lead.next_follow_up_at), ('contacted', past))

    def test_notes_are_escaped_attributed_and_deleted_with_the_lead(self):
        lead = self.lead()
        self.assertEqual(self.client.post(f'/admin/leads/{lead.id}/notes', data={'body': ' '}).status_code, 422)
        self.assertEqual(
            self.client.post(f'/admin/leads/{lead.id}/notes', data={'body': 'x' * 4001}).status_code, 422)
        self.client.post(f'/admin/leads/{lead.id}/notes', data={'body': '<script>x</script>'})
        page = self.client.get(f'/admin/leads/{lead.id}').text
        self.assertIn('&lt;script&gt;x&lt;/script&gt;', page)
        self.assertNotIn('<script>x</script>', page)
        self.assertIn('Boss,', page)
        delete_lead_record(db.session.get(Lead, lead.id))
        db.session.commit()
        self.assertEqual(LeadNote.query.count(), 0)

    def test_detail_links_contact_methods_and_related_leads(self):
        lead = self.lead(phone='(919) 555-0101', utm_source='google', message='Hello')
        same_phone = self.lead(name='P', email='other@example.com', phone='919.555.0101')
        same_email = self.lead(name='Q', email='PAT@example.com')
        stranger = self.lead(name='Z', email='z@example.com', phone='9195550199')
        page = self.client.get(f'/admin/leads/{lead.id}').text
        for wanted in ('tel:+19195550101', 'sms:+19195550101', 'mailto:pat%40example.com', 'google'):
            self.assertIn(wanted, page.replace('mailto:pat@', 'mailto:pat%40'))
        self.assertIn(f'/admin/leads/{same_phone.id}"', page)
        self.assertIn(f'/admin/leads/{same_email.id}"', page)
        self.assertNotIn(f'/admin/leads/{stranger.id}"', page)
        self.assertFalse(db.session.get(Lead, lead.id).is_read)  # looking does not change read state
        self.assertEqual(self.client.get('/admin/leads/9999').status_code, 404)

    def test_list_filters_and_puts_overdue_first(self):
        now = utcnow()
        self.lead(name='Newest', email='n@example.com')
        self.lead(name='Overdue', email='o@example.com', phone='(919) 555-0177', stage='contacted',
                  created_at=now - timedelta(days=30), next_follow_up_at=now - timedelta(hours=1))
        self.lead(name='WonOld', email='w@example.com', stage='won', next_follow_up_at=now - timedelta(days=9),
                  created_at=now - timedelta(days=40), assigned_user_id=self.admin.id)
        self.lead(name='Junk', email='j@example.com', is_spam=True)
        page = self.client.get('/admin/leads').text
        self.assertLess(page.index('Overdue</a>'), page.index('Newest</a>'))
        self.assertLess(page.index('Newest</a>'), page.index('WonOld</a>'))
        self.assertNotIn('Junk', page)
        for query, name in (
            ('stage=contacted', 'Overdue'), ('q=555-0177', 'Overdue'), ('q=N@EXAMPLE', 'Newest'),
            ('assigned=me', 'WonOld'), ('view=spam', 'Junk'),
        ):
            with self.subTest(query=query):
                found = self.client.get(f'/admin/leads?{query}').text
                self.assertEqual(
                    [n for n in ('Newest', 'Overdue', 'WonOld', 'Junk') if f'{n}</a>' in found], [name])
        self.assertIn('No leads match these filters.', self.client.get('/admin/leads?q=%25').text)

    def test_list_actions_return_to_the_same_filters_but_never_off_site(self):
        lead = self.lead()
        back = '/admin/leads?stage=new&page=1'
        response = self.client.post(f'/admin/leads/{lead.id}/read', data={'next': back})
        self.assertEqual(response.headers['Location'], back)
        response = self.client.post(f'/admin/leads/{lead.id}/read', data={'next': 'https://evil.example'})
        self.assertEqual(response.headers['Location'], '/admin/leads')

    def test_follow_ups_due(self):
        now = utcnow()
        late = self.lead(name='Late', next_follow_up_at=now - timedelta(days=2))
        later = self.lead(name='Less late', next_follow_up_at=now - timedelta(days=1))
        self.lead(next_follow_up_at=now + timedelta(days=2))
        self.lead(stage='lost', next_follow_up_at=now - timedelta(days=1))
        self.lead(is_spam=True, next_follow_up_at=now - timedelta(days=1))
        self.assertEqual(follow_ups_due(), [late, later])
        self.assertEqual(follow_ups_due(1), [late])
        self.assertTrue(late.follow_up_overdue)


class LeadMigrationTests(unittest.TestCase):
    def test_upgrade_and_downgrade_keep_leads_and_guess_no_stage(self):
        migration = importlib.import_module('migrations.versions.u5c6d7e8f9a0_add_lead_follow_up')
        engine = create_engine('sqlite:///:memory:')
        with engine.begin() as connection:
            connection.execute(text('CREATE TABLE user (id INTEGER PRIMARY KEY)'))
            connection.execute(text('CREATE TABLE leads (id INTEGER PRIMARY KEY, is_read BOOLEAN)'))
            connection.execute(text('INSERT INTO leads VALUES (1, 1), (2, 0)'))
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()
                migration.upgrade()
                self.assertEqual(
                    connection.execute(text('SELECT stage FROM leads')).scalars().all(), ['new', 'new'])
                self.assertIn('lead_notes', inspect(connection).get_table_names())
                migration.downgrade()
            self.assertNotIn('lead_notes', inspect(connection).get_table_names())
            self.assertEqual(
                [c['name'] for c in inspect(connection).get_columns('leads')], ['id', 'is_read'])
            self.assertEqual(connection.execute(text('SELECT count(*) FROM leads')).scalar(), 2)
        engine.dispose()


class ShopperDemandTests(AdminToolsTestCase):
    def search(self, text, visit, name='search', page_view=None, days_ago=1, **meta):
        db.session.add(AnalyticsEvent(
            visitor_id=visit, session_id=visit, event_name=name, label=text or None,
            meta_json=json.dumps({'search_term': text, **meta}), page_view_id=page_view,
            created_at=utcnow() - timedelta(days=days_ago),
        ))
        db.session.commit()

    @staticmethod
    def rows(rows):
        return {row['label']: (row['count'], row['in_stock']) for row in rows}

    def test_empty_state_is_honest(self):
        report = build_shopper_demand()
        self.assertEqual((report['visits'], report['no_match'], report['budgets']), (0, [], []))
        self.assertIn('nothing to conclude yet', self.client.get('/admin/shopper-demand').text)

    def test_counts_visits_and_compares_with_stock(self):
        self.vehicle()
        self.vehicle(make='Toyota', model='Tacoma', status='sold')
        for _ in range(3):
            self.search('toyota tacoma', 'a')
        self.search('Tacoma', 'b')
        self.search('kia forte', 'a')
        self.search('', 'c', name='homepage_inventory_search', make='Kia', model='', max_price='8000')
        self.search('', 'd', name='inventory_filter', body_style='SUV', max_price='12000')
        self.search('honda', 'e', days_ago=60)
        report = build_shopper_demand(30)
        self.assertEqual(report['visits'], 4)
        self.assertEqual(
            {g['label']: g['count'] for g in report['no_match']}, {'Toyota, Tacoma': 2, 'SUV, Under $12,000': 1})
        self.assertEqual(self.rows(report['makes']), {'Kia': (2, 1), 'Toyota': (2, 0)})
        self.assertEqual(self.rows(report['styles']), {'SUV': (1, 0)})
        budgets = self.rows(report['budgets'])
        self.assertEqual((budgets['$5,000 to $9,999'], budgets['$10,000 to $14,999']), ((1, 1), (1, 0)))
        self.assertIn('Honda', self.rows(build_shopper_demand(90)['makes']))
        self.assertIn('too few to base buying decisions on', self.client.get('/admin/shopper-demand').text)

    def test_base_model_names_match_longer_stock_names(self):
        self.vehicle(make='Chevrolet', model='Silverado 1500', body_style='Truck')
        self.search('silverado', 'a')
        self.assertEqual([g['in_stock'] for g in build_shopper_demand()['matched']], [1])

    def test_personal_details_never_appear(self):
        for index, words in enumerate((
            'john smithson 919-555-0101', 'jane@example.com', 'kia for bartholomew', 'bartholomew',
        )):
            self.search(words, f'visit-{index}')
        self.search('', 'visit-9', name='inventory_filter', make='Secretname', model='9195550101')
        db.session.add(InventoryAlert(
            customer_name='Concealed Person', customer_email='concealed@example.com', customer_phone='9195550102',
            alert_type='search', search_query='call mortimer 919 555 0102', status='active'))
        db.session.commit()
        page = self.client.get('/admin/shopper-demand').text.lower()
        for private in ('smithson', '555', 'jane', 'bartholomew', 'secretname', 'concealed', 'mortimer'):
            self.assertNotIn(private, page)
        self.assertIn('used only words we could not read', page)

    def test_an_unknown_word_shows_once_enough_visits_share_it(self):
        for visit in 'abc':
            self.search('zamboni', visit)
        self.assertEqual([g['label'] for g in build_shopper_demand()['no_match']], ['“zamboni”'])

    def test_bots_are_left_out(self):
        view = PageView(visitor_id='bot', session_id='bot', path='/', device_type='bot')
        db.session.add(view)
        db.session.commit()
        self.search('kia', 'bot', page_view=view.id)
        self.assertEqual(build_shopper_demand()['visits'], 0)

    def test_alerts_count_each_customer_once(self):
        for email in ('a@example.com', 'A@example.com', 'b@example.com'):
            db.session.add(InventoryAlert(
                customer_name='x', customer_email=email, alert_type='search', make='Toyota',
                max_price=12000, status='active'))
        db.session.add(InventoryAlert(
            customer_name='x', customer_email='c@example.com', alert_type='make', make='Ford', status='cancelled'))
        db.session.commit()
        self.assertEqual(
            self.rows(build_shopper_demand()['alerts']['rows']), {'Toyota, Under $12,000': (2, 0)})

    def test_search_box_event_is_recorded_with_its_label(self):
        # The body main.js posts for storefront.js's track('search', {search_term}).
        visit = '0b6f8f3e-6f43-4b0a-9c39-3c7e2b7f0a11'
        self.new_client().post('/api/analytics/collect', json={
            'type': 'event', 'event_name': 'search', 'label': 'kia forte', 'path': '/',
            'meta': {'search_term': 'kia forte'}, 'visitor_id': visit, 'session_id': visit,
        })
        self.assertEqual(AnalyticsEvent.query.one().label, 'kia forte')
        self.assertEqual(self.rows(build_shopper_demand()['makes']), {'Kia': (1, 0)})


class SearchHealthTests(AdminToolsTestCase):
    def complete(self, **values):
        vehicle = self.vehicle(**{
            'vin': 'KNAFX4A66G5612911', 'engine': '1.8L', 'transmission': 'Automatic',
            'exterior_color': 'Red', 'description': 'A well kept car. ' * 12, 'seo_title': 'Kia Forte', **values})
        for index in range(6):
            db.session.add(VehicleImage(vehicle_id=vehicle.id, filename=f'{vehicle.id}-{index}.jpg'))
        db.session.commit()
        return vehicle

    def test_complete_listings_and_hidden_vehicles_are_not_flagged(self):
        self.assertIn('There are no public listings', self.client.get('/admin/search-health').text)
        self.complete()
        self.vehicle(status='sold')
        self.vehicle(is_coming_soon=True)
        self.assertEqual(listing_issues(), ([], 1))

    def test_each_problem_is_named_with_an_edit_link(self):
        bare = self.vehicle(body_style=None)
        first = self.complete(seo_title='x' * 61, seo_description='y' * 161)
        self.complete(vin='KNAFX4A66G5612912', seo_description='y' * 161)
        rows = {vehicle.id: ' | '.join(issues) for vehicle, issues in listing_issues()[0]}
        for text_ in ('No photos', 'No description', 'No VIN', 'No body style', 'No engine',
                      'No transmission', 'No exterior color'):
            self.assertIn(text_, rows[bare.id])
        for text_ in ('Search title is 61', 'Search description is 161',
                      'Same description as another listing', 'Same search description'):
            self.assertIn(text_, rows[first.id])
        self.assertIn(f'/admin/vehicles/{bare.id}/edit', self.client.get('/admin/search-health').text)

    def test_checked_title_is_the_one_the_listing_uses(self):
        import html
        vehicle = self.vehicle(make='Mercedes-Benz', model='Sprinter', trim='High Roof Extended Crew Van')
        page = html.unescape(self.client.get(f'/inventory/{vehicle.slug}').text)
        title = page.split('<title>')[1].split('</title>')[0]
        issues = ' '.join(listing_issues()[0][0][1])
        self.assertEqual(f'Search title is {len(title)} ' in issues, len(title) > 60)

    def test_summary_counts_site_settings(self):
        for key, value in {
            'google_business_url': 'https://share.google/x', 'google_rating': '5.0',
            'google_review_count': '3', 'google_search_console': 'abcdefghijklmnop',
            'home_hero_title': 'Used Cars for Sale in Sanford, NC',
        }.items():
            SiteSetting.set(key, value)
        db.session.commit()
        with patch('app.admin_tools.undecided_holidays', return_value=[]):
            self.assertEqual(search_health_summary(), {
                'listings': 0, 'listings_with_issues': 0, 'listing_issues': 0, 'site_issues': 0})
            SiteSetting.set('home_hero_title', 'Find your next ride')
            self.assertEqual(search_health_summary()['site_issues'], 1)


if __name__ == '__main__':
    unittest.main()
