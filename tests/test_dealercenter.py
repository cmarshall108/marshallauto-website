"""DealerCenter: the ADF email, what may leave the server, sending once, and the staff pages."""
import importlib
import json
import logging
import re
import smtplib
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from tempfile import TemporaryDirectory
from unittest.mock import patch
from xml.etree import ElementTree as ET

from alembic.migration import MigrationContext
from alembic.operations import Operations
from cryptography.fernet import Fernet
from flask import g
from sqlalchemy import create_engine, inspect, text

from app import create_app, db
from app import dealercenter as dc
from app.financing import load_contact
from app.models import (
    FinancingApplication, FinancingApplicationEvent, Lead, SiteSetting, User, Vehicle, utcnow,
)
from app.platform import _redact_financing_request
from config import TestingConfig

ADDRESS = 'dealer123@leads.dealerinbox.com'

# Child order and repetition from the DTD in the ADF 1.0 specification, as regular expressions.
ADF_MODEL = {
    'adf': r'(prospect )+',
    'prospect': r'(id )*requestdate (vehicle )+customer vendor (provider )?',
    'vehicle': (
        r'(id )*year make model (vin )?(stock )?(trim )?(doors )?(bodystyle )?(transmission )?'
        r'(odometer )?(colorcombination )*(imagetag )?(price )?(pricecomments )?(option )*(finance )?(comments )?'),
    'customer': r'contact (id )*(timeframe )?(comments )?',
    'contact': r'(name )+(email (phone )*|(phone )+)(address )?',
    'address': r'(street )+(apartment )?(city )?(regioncode )?(postalcode )?(country )?',
    'vendor': r'(id )*vendorname (url )?contact ',
    'provider': r'(id )*name (service )?(url )?(email )?(phone )?(contact )?',
}
ADF_ATTRIBUTES = {
    'prospect': {'status'}, 'id': {'sequence', 'source'}, 'vehicle': {'interest', 'status'},
    'odometer': {'status', 'units'}, 'price': {'type', 'currency', 'delta', 'relativeto', 'source'},
    'name': {'part', 'type'}, 'email': {'preferredcontact'}, 'address': {'type'}, 'street': {'line'},
    'phone': {'type', 'time', 'preferredcontact'},
}

# Every one of these is on the fake application below and must never be sent or logged.
PRIVATE_VALUES = (
    '234-12-1234', '234121234', '1990-01-02', '01/02/1990', '17 Secret Street', 'Old Hidden Road',
    'N1234567', 'PASSPORT998', 'Quiet Employer', 'Confidential Trade', '5131', '4141', 'Landlord Larry',
    '1277', 'Side Hustle', 'Hidden Bank', '919-555-0155', 'Jordan', 'jordan@example.com', '345-67-8901',
    '1991-04-05', '2018-03-04', '03/04/2018', '3 Cosigner Lane', '2533',
)


class FakeSMTP:
    """Stands in for smtplib.SMTP and keeps exactly the bytes that would go out."""
    sent = []
    fail_with = None
    fail_goodbye = False

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, kind, value, trace):
        if kind is None and FakeSMTP.fail_goodbye:
            raise smtplib.SMTPResponseException(421, b'closing')
        return False

    def starttls(self):
        pass

    def login(self, *args):
        pass

    def send_message(self, message):
        if FakeSMTP.fail_with:
            raise FakeSMTP.fail_with
        FakeSMTP.sent.append(message)


class DealerCenterTestCase(unittest.TestCase):
    csrf = False

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.key = Fernet.generate_key().decode('ascii')
        self.app = create_app(type('DealerCenterConfig', (TestingConfig,), {
            'PRIVATE_UPLOAD_FOLDER': self.tmp.name, 'WTF_CSRF_ENABLED': self.csrf,
            'FINANCING_ENCRYPTION_KEY': self.key, 'FINANCING_RATE_LIMIT': 100,
            'MAIL_SERVER': 'smtp.test.invalid', 'MAIL_DEFAULT_SENDER': 'site@example.com',
            'SEND_LEAD_EMAIL': False, 'TEXTBELT_API_KEY': '', 'DEALERCENTER_DRY_RUN': False,
        }))
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        SiteSetting.invalidate_cache()
        self.admin = User(username='boss', role=User.ROLE_ADMIN, full_name='Boss', profile_complete=True)
        self.seller = User(username='sam', role=User.ROLE_SALESMAN, full_name='Sam', profile_complete=True)
        for user in (self.admin, self.seller):
            user.set_password('long-enough-password')
        self.vehicle = Vehicle(
            slug='camry', year=2018, make='Toyota', model='Camry', trim='SE', vin='4T1BF1FK5JU000001',
            stock_number='F100', body_style='Sedan', title_status='clean', price=12900, mileage=82000,
            status='available')
        db.session.add_all([self.admin, self.seller, self.vehicle])
        db.session.commit()
        FakeSMTP.sent, FakeSMTP.fail_with, FakeSMTP.fail_goodbye = [], None, False
        for target, options in (
            ('app.utils.smtplib.SMTP', {'new': FakeSMTP}),
            ('app.admin.requires_two_factor', {'return_value': False}),
            ('app.two_factor.requires_two_factor', {'return_value': False}),
            ('app.admin.rate_limit_exceeded', {'return_value': False}),
            ('app.routes.rate_limit_exceeded', {'return_value': False}),
            ('app.dealercenter_admin.rate_limit_exceeded', {'return_value': False}),
        ):
            patcher = patch(target, **options)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        db.engine.dispose()
        SiteSetting.invalidate_cache()
        self.ctx.pop()
        self.tmp.cleanup()

    def sign_in(self, user):
        g.pop('_login_user', None)
        self.client = self.app.test_client()
        response = self.client.post('/admin/login', data={
            'username': user.username, 'password': 'long-enough-password'})
        self.assertEqual(response.headers['Location'], '/admin/dashboard')

    def switch(self, email=ADDRESS, enabled=True, leads=False, financing=False):
        for key, value in (
            (dc.EMAIL_KEY, email), (dc.ENABLED_KEY, '1' if enabled else '0'),
            (dc.LEADS_KEY, '1' if leads else '0'), (dc.FINANCING_KEY, '1' if financing else '0'),
        ):
            SiteSetting.set(key, value)
        db.session.commit()

    def lead(self, **values):
        lead = Lead(**{
            'name': 'Pat Buyer', 'email': 'pat@example.com', 'phone': '(919) 555-0111',
            'message': 'Is it still here?', 'vehicle_id': self.vehicle.id, **values})
        db.session.add(lead)
        db.session.commit()
        return lead

    def application(self, contact=True, **values):
        encrypted = None
        if contact:
            encrypted = Fernet(self.key.encode()).encrypt(json.dumps({
                'name': 'Riley Example', 'email': 'riley@example.com', 'phone': '9195550101',
                'city': 'Sanford', 'state': 'NC', 'zip': '27332',
            }).encode()).decode()
        application = FinancingApplication(**{
            'vehicle_id': self.vehicle.id, 'encrypted_pdf_filename': f'{FinancingApplication.query.count():032x}.enc',
            'encrypted_contact': encrypted, **values})
        db.session.add(application)
        db.session.commit()
        return application

    def submit_contact(self, **values):
        return self.client.post('/contact-submit', data={
            'name': 'Pat Buyer', 'email': 'pat@gmail.com', 'phone': '9192150702',
            'message': 'Can I see the Camry on Friday?', 'vehicle_id': str(self.vehicle.id), **values})

    def submit_application(self):
        form = {
            'vehicle_id': str(self.vehicle.id), 'requested_amount': '9876', 'joint_credit': 'yes',
            'certify_accuracy': 'yes', 'authorize_credit_report': 'yes', 'electronic_signature_consent': 'yes',
        }
        person = {
            'name': 'Riley Example', 'ssn': '234-12-1234', 'dob': '1990-01-02',
            'residence_street': '17 Secret Street', 'residence_city': 'Sanford', 'residence_state': 'NC',
            'residence_zip': '27332', 'residence_years': '1', 'residence_months': '0',
            'previous_street': 'Old Hidden Road', 'previous_city': 'Cary', 'previous_state': 'NC',
            'previous_zip': '27511', 'previous_residence_years': '3', 'previous_residence_months': '0',
            'cell_phone': '9192150702', 'dependents': '0', 'email': 'riley@example.com',
            'housing_status': 'rent', 'landlord': 'Landlord Larry', 'housing_payment': '1277',
            'employment_status': 'employed', 'employer_name_address': 'Quiet Employer',
            'occupation': 'Confidential Trade', 'employment_date': '2018-03-04', 'work_phone': '919-555-0155',
            'employment_gross': '5131', 'employment_net': '4141', 'total_gross_income': '5131',
            'total_net_income': '4141', 'other_income_source': 'Side Hustle', 'alimony_obligation': 'no',
            'auto_1_year_model': '2014 Honda', 'auto_1_financed_by': 'Hidden Bank',
            'license_number': 'N1234567', 'license_state': 'NC', 'other_qualifying_id': 'PASSPORT998',
            'signature': 'Riley Example',
        }
        other = {
            **person, 'name': 'Jordan Cosigner', 'signature': 'Jordan Cosigner', 'ssn': '345-67-8901',
            'dob': '1991-04-05', 'residence_street': '3 Cosigner Lane', 'email': 'jordan@example.com',
            'total_gross_income': '2533',
        }
        form.update({f'applicant_{key}': value for key, value in person.items()})
        form.update({f'coapplicant_{key}': value for key, value in other.items()})
        return self.client.post('/financing/apply', data=form, base_url='https://localhost')

    def adf(self, index=-1):
        body = FakeSMTP.sent[index].get_content()
        return body, ET.fromstring(body)


class AdfTests(DealerCenterTestCase):
    def build(self, **values):
        return dc.build_adf(**{
            'reference': 'lead-1', 'requested_at': datetime(2026, 7, 1, 16, 5, 9, 123),
            'contact': {'name': 'Ana María Ruiz', 'email': 'ana@example.com', 'phone': '919 555 0111',
                        'city': 'Sanford', 'state': 'NC', 'zip': '27332-1234'},
            'vehicle': dc.clean_vehicle(self.vehicle), 'comments': 'Hello', **values})

    def check_model(self, element):
        if element.tag in ADF_MODEL:
            children = ''.join(f'{child.tag} ' for child in element)
            self.assertRegex(children, f'^(?:{ADF_MODEL[element.tag]})$')
        else:
            self.assertEqual(len(element), 0)
        self.assertLessEqual(set(element.attrib), ADF_ATTRIBUTES.get(element.tag, set()))
        for child in element:
            self.check_model(child)

    def test_document_follows_the_standard(self):
        document = self.build()
        self.assertTrue(document.startswith('<?xml version="1.0" encoding="UTF-8"?>\n<?ADF version="1.0"?>\n<adf>'))
        self.assertTrue(document.isascii())
        root = ET.fromstring(document)
        self.check_model(root)
        prospect = root.find('prospect')
        self.assertEqual(prospect.findtext('requestdate'), '2026-07-01T12:05:09-04:00')
        vehicle = prospect.find('vehicle')
        self.assertEqual(vehicle.attrib, {'interest': 'buy', 'status': 'used'})
        self.assertEqual(
            {child.tag: child.text for child in vehicle},
            {'year': '2018', 'make': 'Toyota', 'model': 'Camry', 'trim': 'SE', 'vin': '4T1BF1FK5JU000001',
             'stock': 'F100', 'price': '12900.00', 'odometer': '82000'})
        names = {item.get('part'): item.text for item in prospect.findall('customer/contact/name')}
        self.assertEqual(names, {'first': 'Ana', 'last': 'María Ruiz'})
        self.assertEqual(prospect.findtext('customer/contact/address/postalcode'), '27332')
        self.assertFalse(prospect.findtext('customer/contact/address/street'))
        self.assertEqual(prospect.findtext('customer/comments'), 'Hello')
        self.assertTrue(prospect.findtext('vendor/vendorname'))
        self.assertTrue(prospect.findtext('provider/name'))

    def test_general_question_and_test_lead_are_also_valid(self):
        for document in (self.build(vehicle=None, contact={'name': 'Cher', 'phone': '9195550111'}),
                         dc.test_lead_adf()):
            self.check_model(ET.fromstring(document))

    def test_text_is_escaped_and_control_characters_removed(self):
        nasty = 'A <b>&"\'\x00\x08\x0b\x1f￾\ud800 ]]> </comments><vehicle/>\r\nline two \U0001f697'
        root = ET.fromstring(self.build(comments=nasty, contact={'name': 'O<x>& \x07Neil', 'email': 'a@b.co'}))
        self.check_model(root)
        self.assertEqual(
            root.findtext('prospect/customer/comments'),
            'A <b>&"\' ]]> </comments><vehicle/>\nline two \U0001f697')
        self.assertEqual(root.findtext('prospect/customer/contact/name'), 'O<x>&')
        self.assertEqual(len(root.findall('prospect/vehicle')), 1)

    def test_contact_needs_a_name_and_a_way_to_reach_them(self):
        for contact in ({'email': 'a@b.co'}, {'name': 'Pat'}):
            with self.assertRaises(dc.DealerCenterError):
                self.build(contact=contact)

    def test_headers_cannot_be_injected(self):
        message = dc.build_email(
            self.build(), recipient=ADDRESS, subject='Lead\r\nBcc: thief@example.com\r\n\r\nbody')
        self.assertEqual(message['Subject'], 'Lead Bcc: thief@example.com body')
        self.assertEqual(message.keys().count('Bcc'), 0)
        self.assertNotIn(b'\nBcc:', message.as_bytes())
        for bad in (f'{ADDRESS}\r\nBcc: x@example.com', f'{ADDRESS},x@example.com', 'A <a@b.co>', 'nope', ''):
            with self.subTest(bad=bad), self.assertRaises(dc.DealerCenterError):
                dc.build_email(self.build(), recipient=bad, subject='x')

    def test_long_message_survives_the_email_encoding(self):
        document = self.build(comments='word ' * 900)
        message = dc.build_email(document, recipient=ADDRESS, subject='x')
        self.assertLessEqual(max(map(len, message.as_bytes().splitlines())), 998)
        self.assertEqual(message.get_content(), document)


class PrivacyTests(DealerCenterTestCase):
    def test_allowlists_are_exactly_what_the_owner_approved(self):
        self.assertEqual(set(dc.CONTACT_FIELDS), {'name', 'email', 'phone', 'city', 'state', 'zip'})
        self.assertEqual(
            set(dc.VEHICLE_FIELDS), {'year', 'make', 'model', 'trim', 'vin', 'stock', 'price', 'odometer'})

    def test_builder_drops_every_other_field(self):
        document = dc.build_adf(
            reference='x', requested_at=utcnow(),
            contact={'name': 'Pat', 'email': 'a@b.co', 'ssn': '234-12-1234', 'dob': '1990-01-02',
                     'residence_street': '17 Secret Street'},
            vehicle={'year': '2018', 'buyer_income': '5131'})
        for value in ('234-12-1234', '1990-01-02', 'Secret', '5131'):
            self.assertNotIn(value, document)

    def test_full_application_never_leaks_into_email_logs_or_database(self):
        self.switch(financing=True)
        records = []
        handler = logging.Handler(logging.DEBUG)
        handler.emit = lambda record: records.append(logging.Formatter().format(record))
        with patch.object(self.app.logger, 'level', logging.DEBUG):
            for logger in (logging.getLogger(), self.app.logger):
                logger.addHandler(handler)
                self.addCleanup(logger.removeHandler, handler)
            self.assertEqual(self.submit_application().status_code, 302)
            application = FinancingApplication.query.one()
            # A failure and a retry go through the same checks.
            application.dealercenter_state = None
            db.session.commit()
            FakeSMTP.fail_with = smtplib.SMTPRecipientsRefused({'riley@example.com': (550, b'Riley Example')})
            dc.send_application(application.id)
            FakeSMTP.fail_with = None
            self.assertEqual(dc.send_application(application.id).state, 'sent')

        self.assertEqual(len(FakeSMTP.sent), 2)
        outgoing = ''.join(
            message.as_bytes().decode('utf-8') + message.get_content() for message in FakeSMTP.sent)
        self.assertIn('Riley', outgoing)
        self.assertIn('Applied for financing on our website.', outgoing)
        stored = json.dumps([
            [str(value) for value in row]
            for table in db.metadata.sorted_tables for row in db.session.execute(table.select())])
        logged = '\n'.join(records)
        self.assertIn('Financing application', logged)
        for value in PRIVATE_VALUES:
            with self.subTest(value=value):
                self.assertNotIn(value, outgoing)
                self.assertNotIn(value, logged)
                if not value.isdigit():  # short numbers can occur inside ciphertext or timestamps
                    self.assertNotIn(value, stored)
        for contact in ('Riley', 'riley@example.com', '9192150702', '215-0702'):
            self.assertNotIn(contact, logged)
            self.assertNotIn(contact, stored)
        self.assertEqual([part.get_content_type() for part in FakeSMTP.sent[0].walk()], ['text/plain'])
        self.assertEqual(load_contact(application), {
            'name': 'Riley Example', 'email': 'riley@example.com', 'phone': '9192150702',
            'city': 'Sanford', 'state': 'NC', 'zip': '27332'})

    def test_ssn_typed_into_a_message_is_removed(self):
        self.switch()
        for number in ('234-12-1234', '234 12 1234', '234121234', '2 3 4 1 2 1 2 3 4', '234–12–1234'):
            lead = self.lead(message=f'My number is {number}, call 919-555-0111 about the 2018 one.')
            self.assertEqual(dc.send_lead(lead.id).state, 'sent')
            comments = self.adf()[1].findtext('prospect/customer/comments')
            self.assertIn('My number is [number removed], call 919-555-0111 about the 2018 one.', comments)

    def test_ordinary_numbers_are_not_mistaken_for_an_ssn(self):
        for note in ('Call (919) 555-0111 or 919.555.0111', '$12,900 and 82,000 miles', '2018 Camaro SS 2018',
                     '12/15/2026 at 10:30', 'VIN 4T1BF1FK5JU000001', 'Stock 12345'):
            self.assertFalse(dc.looks_like_ssn(note), note)
        self.assertTrue(dc.looks_like_ssn('SSN ends in 1234'))

    def test_error_tracking_drops_applicant_details(self):
        for path in ('/financing/apply', '/admin/financing-applications/4/dealercenter'):
            event = _redact_financing_request({
                'request': {'url': f'https://example.test{path}', 'data': {'name': 'Riley'}},
                'exception': {'values': [{'stacktrace': {'frames': [{'vars': {'contact': 'Riley'}}]}}]},
            }, None)
            self.assertNotIn('Riley', json.dumps(event))


class SendingTests(DealerCenterTestCase):
    def test_nothing_is_sent_by_default_or_when_half_set_up(self):
        lead, application = self.lead(), self.application()
        for options in (None, {'enabled': False, 'leads': True, 'financing': True},
                        {'email': '', 'leads': True, 'financing': True}):
            if options:
                self.switch(**options)
            self.assertEqual(self.submit_contact().status_code, 200)
            self.assertEqual(self.submit_application().status_code, 302)
            self.assertEqual(dc.send_lead(lead.id).state, 'disabled')
            self.assertEqual(dc.send_application(application.id).state, 'disabled')
            self.assertEqual(dc.send_test_lead().state, 'disabled')
        self.assertEqual(FakeSMTP.sent, [])
        self.assertEqual({item.dealercenter_state for item in Lead.query}, {None})

    def test_each_automatic_switch_controls_only_its_own_records(self):
        self.switch()
        self.submit_contact()
        self.submit_application()
        self.assertEqual(FakeSMTP.sent, [])
        self.switch(leads=True)
        self.submit_application()
        self.assertEqual(FakeSMTP.sent, [])
        self.submit_contact()
        self.assertEqual(len(FakeSMTP.sent), 1)
        self.switch(financing=True)
        self.submit_contact()
        self.assertEqual(len(FakeSMTP.sent), 1)
        self.submit_application()
        self.assertEqual(len(FakeSMTP.sent), 2)

    def test_new_lead_is_sent_once(self):
        self.switch(leads=True)
        self.assertTrue(self.submit_contact().json['success'])
        lead = Lead.query.one()
        self.assertEqual(lead.dealercenter_state, 'sent')
        self.assertEqual(FakeSMTP.sent[0]['To'], ADDRESS)
        self.assertEqual(self.adf()[1].findtext('prospect/vehicle/vin'), self.vehicle.vin)
        self.assertEqual(dc.send_lead(lead.id).state, 'busy')
        dc.dispatch_new_lead(lead)
        self.assertEqual(len(FakeSMTP.sent), 1)

    def test_shopper_tools_also_send(self):
        from app.shopper import create_inventory_alert
        self.switch(leads=True)
        create_inventory_alert(
            self.vehicle, name='Pat Buyer', email='pat@example.com', phone='9192150702', alert_type='vehicle')
        self.assertEqual(len(FakeSMTP.sent), 1)

    def test_spam_is_never_sent(self):
        self.switch(leads=True)
        lead = self.lead(is_spam=True)
        dc.dispatch_new_lead(lead)
        self.assertEqual(dc.send_lead(lead.id, automatic=True).state, 'busy')
        self.sign_in(self.admin)
        page = self.client.get(f'/admin/leads/{lead.id}').text
        self.assertNotIn(f'/admin/leads/{lead.id}/dealercenter"', page)
        self.client.post(f'/admin/leads/{lead.id}/dealercenter')
        self.assertEqual(FakeSMTP.sent, [])

    def test_failure_keeps_the_lead_and_can_be_retried(self):
        self.switch(leads=True)
        FakeSMTP.fail_with = OSError('no route to pat@gmail.com')
        with self.assertLogs(self.app.logger, 'ERROR') as logs:
            self.assertTrue(self.submit_contact().json['success'])
        self.assertNotIn('pat@gmail.com', '\n'.join(logs.output))
        db.session.expire_all()
        lead = Lead.query.one()
        self.assertEqual(lead.dealercenter_state, 'failed')
        self.assertEqual(lead.dealercenter_error, 'The mail server could not be reached.')
        self.sign_in(self.seller)
        self.assertIn('Try again', self.client.get(f'/admin/leads/{lead.id}').text)
        FakeSMTP.fail_with = None
        self.client.post(f'/admin/leads/{lead.id}/dealercenter')
        self.client.post(f'/admin/leads/{lead.id}/dealercenter')
        self.assertEqual(len(FakeSMTP.sent), 1)
        db.session.expire_all()
        self.assertEqual(lead.dealercenter_state, 'sent')
        self.assertIsNone(lead.dealercenter_error)
        results = dc.last_results()
        self.assertEqual(results['success']['what'], f'Lead {lead.id}')
        self.assertIn('could not be reached', results['failure']['error'])

    def test_no_error_can_break_a_customer_submission(self):
        self.switch(leads=True, financing=True)
        for target in ('load_settings', '_dispatch', '_claim', 'build_adf', '_remember_result'):
            with self.subTest(target=target), patch.object(dc, target, side_effect=RuntimeError('boom')):
                self.assertTrue(self.submit_contact().json['success'])
                response = self.submit_application()
                self.assertEqual(response.headers['Location'], '/financing/received')
        self.assertEqual(Lead.query.count(), 5)
        self.assertEqual(FinancingApplication.query.count(), 5)

    def test_failed_goodbye_after_acceptance_is_not_a_failed_send(self):
        self.switch()
        FakeSMTP.fail_goodbye = True
        self.assertEqual(dc.send_lead(self.lead().id).state, 'sent')

    def test_record_being_sent_is_left_alone_until_it_is_clearly_interrupted(self):
        self.switch()
        lead = self.lead(dealercenter_state='sending', dealercenter_at=utcnow())
        self.assertEqual(dc.send_lead(lead.id).state, 'busy')
        lead.dealercenter_at = utcnow() - timedelta(minutes=11)
        db.session.commit()
        self.assertTrue(lead.dealercenter_interrupted)
        self.assertEqual(dc.send_lead(lead.id, automatic=True).state, 'busy')
        self.assertEqual(dc.send_lead(lead.id).state, 'sent')

    def test_dry_run_and_missing_mail_server_are_explicit(self):
        self.switch()
        lead = self.lead()
        self.app.config['DEALERCENTER_DRY_RUN'] = True
        self.assertEqual(dc.send_lead(lead.id).state, 'dry_run')
        self.assertEqual(dc.send_test_lead().state, 'dry_run')
        self.app.config.update(DEALERCENTER_DRY_RUN=False, MAIL_SERVER='')
        result = dc.send_lead(lead.id)
        self.assertEqual(result.state, 'failed')
        self.assertIn('not set up', result.message)
        self.assertEqual(FakeSMTP.sent, [])
        self.app.config['MAIL_SERVER'] = 'smtp.test.invalid'
        self.assertEqual(dc.send_lead(lead.id).state, 'sent')


class BackgroundTests(unittest.TestCase):
    """The real thread, on a database file so it has its own connection."""

    def test_slow_mail_server_does_not_hold_up_the_request(self):
        release, done = threading.Event(), threading.Event()

        def slow(message):
            release.wait(10)
            done.set()

        with tempfile.TemporaryDirectory() as folder:
            app = create_app(type('BackgroundConfig', (TestingConfig,), {
                'SQLALCHEMY_DATABASE_URI': f'sqlite:///{folder}/test.db', 'DEALERCENTER_BACKGROUND': True,
                'MAIL_SERVER': 'smtp.test.invalid', 'MAIL_DEFAULT_SENDER': 'site@example.com',
            }))
            with app.app_context(), patch.object(dc, 'deliver_email', side_effect=slow):
                db.create_all()
                for key, value in ((dc.EMAIL_KEY, ADDRESS), (dc.ENABLED_KEY, '1'), (dc.LEADS_KEY, '1')):
                    SiteSetting.set(key, value)
                lead = Lead(name='Pat', email='pat@example.com')
                db.session.add(lead)
                db.session.commit()
                dc.dispatch_new_lead(lead)  # returns while the mail server is still busy
                self.assertFalse(done.is_set())
                db.session.rollback()
                release.set()
                for thread in threading.enumerate():
                    if thread.name == 'dealercenter':
                        thread.join(10)
                db.session.expire_all()
                self.assertEqual(lead.dealercenter_state, 'sent')
                db.session.remove()
                db.engine.dispose()
            SiteSetting.invalidate_cache()


class ApplicationTests(DealerCenterTestCase):
    def url(self, application, action=''):
        return f'/admin/financing-applications/{application.id}{action}'

    def test_contact_is_encrypted_and_deleted_with_the_application(self):
        self.submit_application()
        application = FinancingApplication.query.one()
        token = application.encrypted_contact
        self.assertNotIn('Riley', token)
        saved = json.loads(Fernet(self.key.encode()).decrypt(token.encode()))
        self.assertEqual(set(saved), {'name', 'email', 'phone', 'city', 'state', 'zip'})
        self.switch()
        self.sign_in(self.admin)
        self.client.post(self.url(application, '/dealercenter'))
        self.assertEqual(FinancingApplicationEvent.query.count(), 1)
        self.client.post(self.url(application, '/delete'))
        self.assertEqual(FinancingApplication.query.count(), 0)
        self.assertEqual(FinancingApplicationEvent.query.count(), 0)

    def test_application_is_saved_even_if_the_contact_copy_fails(self):
        with patch('app.financing.clean_contact', side_effect=RuntimeError('Riley Example')):
            with self.assertLogs(self.app.logger, 'ERROR') as logs:
                self.assertEqual(self.submit_application().status_code, 302)
        self.assertNotIn('Riley', '\n'.join(logs.output))
        self.assertIsNone(FinancingApplication.query.one().encrypted_contact)

    def test_staff_send_updates_status_and_history_once(self):
        self.switch()
        application = self.application()
        self.sign_in(self.seller)
        page = self.client.get(self.url(application))
        self.assertIn('no-store', page.headers['Cache-Control'])
        self.assertIn('authorized only Lendmark and Marshall Auto', page.text)
        self.assertIn('DealerCenter&#39;s own credit application', page.text.replace("'", '&#39;'))
        self.assertIn('target="_blank" rel="noopener"', page.text)
        self.assertIn('Riley Example', page.text)
        self.assertNotIn('/delete"', page.text)
        for _ in range(2):
            self.client.post(self.url(application, '/dealercenter'))
        self.assertEqual(len(FakeSMTP.sent), 1)
        db.session.expire_all()
        self.assertEqual(application.dealercenter_status, 'sent')
        self.assertEqual([event.author_name for event in application.events], ['Sam'])
        root = self.adf()[1]
        self.assertEqual(root.findtext('prospect/customer/comments'), 'Applied for financing on our website.')
        self.assertEqual(root.findtext('prospect/customer/contact/address/city'), 'Sanford')

    def test_older_application_is_sent_from_typed_details_that_are_not_stored(self):
        self.switch()
        application = self.application(contact=False)
        self.sign_in(self.seller)
        self.assertIn('no saved contact details', self.client.get(self.url(application)).text)
        typed = {'typed': '1', 'name': 'Casey Older', 'email': 'casey@example.com', 'phone': '9192150702',
                 'city': 'Cary', 'state': 'nc', 'zip': '27511', 'ssn': '234-12-1234'}
        for bad in ({'name': ''}, {'email': '', 'phone': ''}, {'phone': '12'}, {'zip': '1'}, {'state': 'North'},
                    {'email': 'x'}, {'name': 'Casey 234-12-1234'}):
            response = self.client.post(self.url(application, '/dealercenter'), data={**typed, **bad})
            self.assertEqual(response.status_code, 422, bad)
            self.assertNotIn('234-12-1234', response.text)
        FakeSMTP.fail_with = OSError()
        response = self.client.post(self.url(application, '/dealercenter'), data=typed)
        self.assertIn('value="Casey Older"', response.text)
        FakeSMTP.fail_with = None
        self.client.post(self.url(application, '/dealercenter'), data=typed)
        self.assertEqual(len(FakeSMTP.sent), 1)
        body = self.adf()[0]
        self.assertIn('Older', body)
        self.assertNotIn('234-12-1234', body)
        db.session.expire_all()
        self.assertIsNone(application.encrypted_contact)
        self.assertNotIn('Casey', ' '.join(event.body for event in application.events))

    def test_unreadable_contact_lets_staff_type_it(self):
        self.switch()
        application = self.application(encrypted_contact='damaged')
        self.sign_in(self.admin)
        self.assertIn('could not be read', self.client.get(self.url(application)).text)
        with self.assertLogs(self.app.logger, 'ERROR'):
            self.assertEqual(dc.send_application(application.id).state, 'failed')

    def test_status_changes_are_validated_and_recorded(self):
        application = self.application()
        self.sign_in(self.seller)

        def save(**form):
            return self.client.post(self.url(application, '/status'), data=form)

        self.assertEqual(save(status='nonsense').status_code, 422)
        self.assertEqual(save(status='approved').status_code, 422)  # no lender
        self.assertEqual(save(status='approved', lender='Elsewhere').status_code, 422)
        self.assertEqual(save(status='credit_app', note='x' * 501).status_code, 422)
        self.assertEqual(save(status='conditional', lender='Westlake', note='Needs <b>proof</b>').status_code, 302)
        save(status='conditional', lender='Westlake', note='Needs <b>proof</b>')
        db.session.expire_all()
        self.assertEqual(
            (application.dealercenter_status, application.dealercenter_lender, application.dealercenter_updated_by),
            ('conditional', 'Westlake', 'Sam'))
        self.assertEqual(
            [event.body for event in application.events],
            ['Status: Not sent to Conditional approval. Lender: Westlake. Note: Needs <b>proof</b>'])
        page = self.client.get(self.url(application)).text
        self.assertIn('Needs &lt;b&gt;proof&lt;/b&gt;', page)
        self.assertIn('Never enter a Social Security number', page)

    def test_note_with_an_ssn_is_rejected_and_not_echoed(self):
        application = self.application()
        self.sign_in(self.seller)
        for number in ('234-12-1234', '234121234', '234 12 1234', '234.12.1234', 'SSN 1234'):
            response = self.client.post(
                self.url(application, '/status'), data={'status': 'sent', 'note': f'id {number} ok'})
            self.assertEqual(response.status_code, 422, number)
            self.assertNotIn(number, response.text)
        db.session.expire_all()
        self.assertIsNone(application.dealercenter_note)
        self.assertEqual(application.events, [])

    def test_list_filter_and_dashboard_link(self):
        sent = self.application(dealercenter_status='approved', dealercenter_lender='Westlake')
        waiting = self.application()
        self.sign_in(self.seller)
        everything = self.client.get('/admin/financing-applications').text
        for application in (sent, waiting):
            self.assertIn(f'href="{self.url(application)}"', everything)
        self.assertNotIn('Riley', everything)
        approved = self.client.get('/admin/financing-applications?status=approved').text
        self.assertIn(f'href="{self.url(sent)}"', approved)
        self.assertNotIn(f'href="{self.url(waiting)}"', approved)
        self.assertEqual(self.client.get('/admin/financing-applications?status=bad').status_code, 200)
        self.assertIn(f'href="{self.url(sent)}"', self.client.get('/admin/dashboard').text)


class SettingsTests(DealerCenterTestCase):
    def save(self, **form):
        return self.client.post('/admin/dealercenter', data=form)

    def test_everything_starts_off(self):
        self.sign_in(self.admin)
        page = self.client.get('/admin/dealercenter').text
        self.assertNotRegex(page, r'type="checkbox"[^>]* checked')
        self.assertNotIn('Send a test lead</button>', page)

    def test_address_is_validated(self):
        self.sign_in(self.admin)
        for email in ('', 'nope', 'a@b.co, c@d.co', 'a@b.co\r\nBcc: c@d.co'):
            self.assertEqual(self.save(email=email, enabled='1').status_code, 422, email)
        self.assertFalse(dc.load_settings().enabled)
        self.assertEqual(self.save(email=f' {ADDRESS} ', enabled='1').status_code, 302)
        settings = dc.load_settings()
        self.assertEqual((settings.email, settings.state), (ADDRESS, 'ready'))
        self.assertFalse(settings.send_leads or settings.send_financing)

    def test_off_applies_even_if_this_process_cached_the_old_value(self):
        self.switch()
        SiteSetting.load_all()
        SiteSetting.query.filter_by(key=dc.ENABLED_KEY).update({'value': '0'})
        db.session.commit()
        self.assertEqual(SiteSetting.get(dc.ENABLED_KEY), '1')
        self.assertEqual(dc.send_lead(self.lead().id).state, 'disabled')

    def test_test_lead_is_obviously_fake(self):
        self.switch()
        self.sign_in(self.admin)
        self.client.post('/admin/dealercenter/test')
        body, root = self.adf()
        self.assertIn('TEST', FakeSMTP.sent[0]['Subject'])
        self.assertEqual(root.findtext('prospect/customer/contact/email'), 'test@example.com')
        self.assertIn('Not a real customer', body)
        self.assertIn('Test lead', self.client.get('/admin/dealercenter').text)

    def test_permissions(self):
        self.switch()
        lead, application = self.lead(), self.application()
        posts = ('/admin/dealercenter', '/admin/dealercenter/test', f'/admin/leads/{lead.id}/dealercenter',
                 f'/admin/financing-applications/{application.id}/dealercenter',
                 f'/admin/financing-applications/{application.id}/status')
        pages = ('/admin/dealercenter', f'/admin/financing-applications/{application.id}')
        for path in posts:
            self.assertIn('/admin/login', self.client.post(path).headers['Location'], path)
        for path in pages:
            self.assertIn('/admin/login', self.client.get(path).headers['Location'], path)
        self.sign_in(self.seller)
        self.assertNotIn('href="/admin/dealercenter"', self.client.get('/admin/dashboard').text)
        self.assertIn('dashboard', self.client.get('/admin/dealercenter').headers['Location'])
        for path in posts[:2]:
            self.assertIn('dashboard', self.client.post(path).headers['Location'])
        self.assertEqual(FakeSMTP.sent, [])
        self.assertEqual(dc.load_settings().email, ADDRESS)

    def test_sending_is_rate_limited(self):
        self.switch()
        lead = self.lead()
        self.sign_in(self.admin)
        with patch('app.dealercenter_admin.rate_limit_exceeded', return_value=True):
            self.client.post(f'/admin/leads/{lead.id}/dealercenter')
            self.client.post('/admin/dealercenter/test')
        self.assertEqual(FakeSMTP.sent, [])


class CsrfTests(DealerCenterTestCase):
    csrf = True

    def sign_in(self, user):
        g.pop('_login_user', None)
        self.client = self.app.test_client()
        token = self.client.get('/admin/mobile/session').json['csrf_token']
        self.client.post('/admin/login', data={
            'username': user.username, 'password': 'long-enough-password', 'csrf_token': token})

    def test_posts_need_a_token_and_the_forms_carry_one(self):
        self.switch()
        lead, application = self.lead(), self.application()
        self.sign_in(self.admin)
        for path in ('/admin/dealercenter', '/admin/dealercenter/test', f'/admin/leads/{lead.id}/dealercenter',
                     f'/admin/financing-applications/{application.id}/dealercenter',
                     f'/admin/financing-applications/{application.id}/status'):
            self.client.post(path, data={'status': 'closed'})
        self.assertEqual(FakeSMTP.sent, [])
        self.assertEqual(dc.load_settings().email, ADDRESS)
        self.assertEqual(application.dealercenter_status, 'not_sent')
        for path in ('/admin/dealercenter', f'/admin/leads/{lead.id}',
                     f'/admin/financing-applications/{application.id}'):
            page = self.client.get(path).text
            for form in re.findall(r'<form method="post".*?</form>', page, re.S | re.I):
                self.assertIn('name="csrf_token"', form)


class MigrationTests(unittest.TestCase):
    def test_existing_rows_are_kept_and_start_as_not_sent(self):
        migration = importlib.import_module('migrations.versions.w7e8f9a0b1c2_add_dealercenter')
        self.assertEqual(migration.down_revision, 'v6d7e8f9a0b1')
        engine = create_engine('sqlite://')
        with engine.connect() as connection:
            for statement in (
                'CREATE TABLE user (id INTEGER PRIMARY KEY)',
                'CREATE TABLE leads (id INTEGER PRIMARY KEY, name VARCHAR(9))',
                'CREATE TABLE financing_applications (id INTEGER PRIMARY KEY AUTOINCREMENT, joint_credit BOOLEAN)',
                "INSERT INTO leads (name) VALUES ('Old')",
                'INSERT INTO financing_applications (joint_credit) VALUES (1)',
            ):
                connection.execute(text(statement))
            before = {name: [c['name'] for c in inspect(connection).get_columns(name)]
                      for name in ('leads', 'financing_applications')}
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()
                migration.upgrade()
                self.assertEqual(connection.execute(text(
                    'SELECT dealercenter_status, dealercenter_state, encrypted_contact FROM financing_applications'
                )).all(), [('not_sent', None, None)])
                for model in (Lead, FinancingApplication, FinancingApplicationEvent):
                    added = {c.name for c in model.__table__.columns if 'dealercenter' in c.name}
                    self.assertLessEqual(
                        added, {c['name'] for c in inspect(connection).get_columns(model.__tablename__)})
                migration.downgrade()
            after = {name: [c['name'] for c in inspect(connection).get_columns(name)] for name in before}
            self.assertEqual(before, after)
            self.assertNotIn('financing_application_events', inspect(connection).get_table_names())
            self.assertEqual(connection.execute(text('SELECT name FROM leads')).scalar(), 'Old')
            self.assertIn('AUTOINCREMENT', connection.execute(text(
                "SELECT sql FROM sqlite_master WHERE name = 'financing_applications'")).scalar())
        engine.dispose()


if __name__ == '__main__':
    unittest.main()
