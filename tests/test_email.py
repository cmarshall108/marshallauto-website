"""Outgoing email: through Resend when its key is set, through the mail server otherwise."""
import smtplib
import unittest
from email.message import EmailMessage
from types import SimpleNamespace
from unittest.mock import patch

import requests

from app import create_app, db, outreach, shopper, software
from app.models import OutreachContact
from app.utils import EmailRefused, deliver_email, notify_new_lead, send_lead_confirmation
from config import TestingConfig


def answer(status=200, name='', message=''):
    return SimpleNamespace(status_code=status, json=lambda: {'name': name, 'message': message})


class EmailTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app(type('EmailConfig', (TestingConfig,), {
            'RESEND_API_KEY': 're_secret', 'MAIL_SERVER': 'smtp.test.invalid', 'MAIL_DEFAULT_SENDER': '',
            'BUSINESS_EMAIL': 'sales@cars.example', 'BUSINESS_NAME': 'Marshall Auto, LLC',
            'SEND_LEAD_EMAIL': True, 'OUTREACH_DRY_RUN': False, 'OUTREACH_SEND_SMS': False}))
        context = self.app.test_request_context(base_url='https://cars.example')
        context.push()
        self.addCleanup(context.pop)
        db.create_all()
        self.addCleanup(db.drop_all)
        self.addCleanup(db.session.remove)
        self.post = self.start('app.utils.requests.post', return_value=answer())
        self.smtp = self.start('app.utils.smtplib.SMTP')
        self.sleep = self.start('app.utils.time.sleep')

    def start(self, name, **options):
        patcher = patch(name, **options)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def sent(self):
        return [call.kwargs['json'] for call in self.post.call_args_list]

    def message(self):
        message = EmailMessage()
        message['Subject'], message['From'], message['To'] = 'Hello', 'sales@cars.example', 'a@example.com'
        message.set_content('Grüße — ' + 'long line ' * 120)
        return message

    def contacts(self, count):
        for number in range(count):
            db.session.add(OutreachContact(
                name='Pat', email=f'p{number}@example.com', email_opt_in=True, sms_opt_in=False,
                unsubscribe_token=f'token{number}'))
        db.session.commit()

    def test_resend_gets_the_whole_message(self):
        deliver_email(self.message())
        self.assertEqual(self.post.call_args.args, ('https://api.resend.com/emails',))
        self.assertEqual(self.post.call_args.kwargs['headers'], {'Authorization': 'Bearer re_secret'})
        self.assertEqual(self.sent(), [{
            'from': 'Marshall Auto LLC <sales@cars.example>', 'to': ['a@example.com'], 'subject': 'Hello',
            'text': 'Grüße — ' + 'long line ' * 120 + '\n'}])
        self.smtp.assert_not_called()

    def test_resend_gets_the_html_beside_the_text(self):
        message = self.message()
        message.add_alternative('<p>Grüße</p>', subtype='html')
        deliver_email(message)
        self.assertEqual((self.sent()[0]['text'][:7], self.sent()[0]['html']), ('Grüße —', '<p>Grüße</p>\n'))

    def test_mail_server_without_a_resend_key(self):
        self.app.config['RESEND_API_KEY'] = ''
        deliver_email(self.message())
        self.post.assert_not_called()
        self.assertEqual(self.smtp.call_args.args[0], 'smtp.test.invalid')

    def test_too_fast_is_tried_again_and_other_refusals_are_not(self):
        self.post.side_effect = [answer(429, 'rate_limit_exceeded'), answer()]
        deliver_email(self.message())
        self.assertEqual(self.post.call_count, 2)
        for refused in (answer(403, 'validation_error', 'domain is not verified'), answer(429, 'daily_quota_exceeded')):
            self.post.reset_mock(side_effect=True)
            self.post.side_effect = [refused]
            with self.assertRaises(smtplib.SMTPException):
                deliver_email(self.message())

    def test_every_sender_uses_resend(self):
        lead = SimpleNamespace(name='Jane Doe', email='jane@example.com', phone='', source='contact',
                               vehicle_id=None, message='Hi')
        notify_new_lead(lead)
        send_lead_confirmation(lead)
        shopper._send_alert(SimpleNamespace(customer_name='Al', customer_email='al@example.com'),
                            SimpleNamespace(slug='kia', title='2016 Kia', display_price=5000))
        self.contacts(1)
        outreach.process_monthly_outreach(force=True)
        self.assertTrue(software.send_mail('key@example.com', 'Key', 'Text'))
        self.assertEqual([mail['to'][0] for mail in self.sent()], [
            'sales@cars.example', 'jane@example.com', 'al@example.com', 'p0@example.com', 'key@example.com'])
        self.assertIn('/token0', self.sent()[3]['headers']['List-Unsubscribe'])
        self.assertIn('360 Wilson Rd', self.sent()[3]['text'])
        self.smtp.assert_not_called()

    def test_lead_emails_stay_off_until_switched_on(self):
        self.app.config['SEND_LEAD_EMAIL'] = False
        self.contacts(1)
        notify_new_lead(SimpleNamespace(name='Jane'))
        self.assertEqual(outreach.process_monthly_outreach(force=True)['email'], 0)
        self.post.assert_not_called()

    def test_outreach_stops_at_the_daily_limit_and_goes_on_with_the_rest(self):
        self.contacts(4)
        self.post.side_effect = [answer(), answer(429, 'daily_quota_exceeded')]
        with self.assertLogs(self.app.logger, 'ERROR'):
            self.assertEqual(outreach.process_monthly_outreach(force=True)['email'], 1)
        self.assertEqual(self.post.call_count, 2)
        self.post.reset_mock(side_effect=True)
        self.assertEqual(outreach._due_contacts(0)[0].email, 'p1@example.com')

    def test_failures_are_reported_without_the_key(self):
        for failure in (EmailRefused(403, 'x', 'y'), requests.ConnectionError('no route')):
            self.post.side_effect = failure
            with self.assertLogs(self.app.logger, 'ERROR') as log:
                self.assertFalse(software.send_mail('a@example.com', 'Hello', 'Text'))
            self.assertNotIn('re_secret', ' '.join(log.output))


if __name__ == '__main__':
    unittest.main()
