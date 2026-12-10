import unittest

from config import TestingConfig
from app import create_app, db
from app.models import Lead
from app.spam_filter import MANUAL_CLEAR_MARKER, MANUAL_SPAM_MARKER, rescan_leads

SPAM_MESSAGE = ('Get your game on with a $25,000 promo code '
                'https://telegra.ph/Win-the-1000000-jackpot-today-Message-ID-208975-08-30')
REVIEWED_PITCH = (
    'We stock custom floor mats that can improve the look of every car on your lot. '
    'Our warehouse can supply a full set for each vehicle you sell. We can also print '
    'your dealership logo on every mat. Please tell us who handles orders for your showroom.'
)


class RescanLeadsTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestingConfig)
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()

        self.spam = Lead(name='LarryInfak', email='karlimelitschka@gmx.de',
                         phone='82924483198', message=SPAM_MESSAGE)
        self.legit = Lead(name='Jennifer Hayes', email='jhayes82@gmail.com', phone='(919) 555-0182',
                          message='Hi, is the 2015 F-150 still available? I want a test drive.')
        db.session.add_all([self.spam, self.legit])
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def test_flags_existing_spam_and_keeps_legit(self):
        stats = rescan_leads(self.app.config)
        self.assertEqual(stats['flagged'], 1)
        self.assertTrue(db.session.get(Lead, self.spam.id).is_spam)
        self.assertFalse(db.session.get(Lead, self.legit.id).is_spam)

    def test_delete_removes_only_spam(self):
        stats = rescan_leads(self.app.config, delete=True)
        self.assertEqual(stats['deleted'], 1)
        self.assertIsNone(db.session.get(Lead, self.spam.id))
        self.assertIsNotNone(db.session.get(Lead, self.legit.id))

    def test_dry_run_changes_nothing(self):
        stats = rescan_leads(self.app.config, dry_run=True)
        self.assertEqual(stats['spam'], 1)
        self.assertEqual(stats['flagged'], 0)
        self.assertFalse(db.session.get(Lead, self.spam.id).is_spam)

    def test_manually_cleared_lead_is_skipped(self):
        self.spam.spam_reasons = MANUAL_CLEAR_MARKER
        db.session.commit()
        stats = rescan_leads(self.app.config, delete=True)
        self.assertEqual(stats['deleted'], 0)
        self.assertIsNotNone(db.session.get(Lead, self.spam.id))

    def test_staff_feedback_catches_rewrites_without_blocking_the_phone(self):
        reviewed = Lead(name='Casey Vendor', email='casey@gmail.com', phone='(919) 555-0182',
                        message=REVIEWED_PITCH, is_spam=True, spam_reasons=MANUAL_SPAM_MARKER)
        db.session.add(reviewed)
        db.session.commit()
        client = self.app.test_client()
        response = client.post('/contact', data={
            'name': 'Taylor Vendor', 'email': 'taylor@gmail.com', 'phone': '9195550177',
            'message': REVIEWED_PITCH.replace('custom floor mats', 'premium floor mats') + ' Thanks, Taylor.',
        })
        self.assertEqual(response.status_code, 302)
        self.assertTrue(Lead.query.filter_by(name='Taylor Vendor').one().is_spam)

        imported = Lead(name='Jamie Vendor', email='jamie@gmail.com', phone='9195550182',
                        message=REVIEWED_PITCH.replace('Our warehouse', 'Our team'))
        db.session.add(imported)
        db.session.commit()
        stats = rescan_leads(self.app.config, campaigns_only=True, rescan_all=True)
        self.assertEqual(stats['flagged'], 1)
        self.assertTrue(imported.is_spam)
        self.assertFalse(self.legit.is_spam)
        self.assertEqual(reviewed.spam_reasons, MANUAL_SPAM_MARKER)

        rewritten = REVIEWED_PITCH + (
            ' Deliveries can be arranged on weekdays throughout the state. We also offer '
            'installed displays and stock replacement at each location.'
        )
        for name, phone, expected in (
            ('Riley Vendor', '9195550182', True), ('Drew Vendor', '9195550177', False),
        ):
            client.post('/contact', data={
                'name': name, 'email': f'{name.split()[0].lower()}@gmail.com',
                'phone': phone, 'message': rewritten,
            })
            self.assertEqual(Lead.query.filter_by(name=name).one().is_spam, expected)

        reviewed.is_spam = False
        reviewed.spam_reasons = MANUAL_CLEAR_MARKER
        db.session.commit()
        client.post('/contact', data={
            'name': 'Morgan Vendor', 'email': 'morgan@gmail.com', 'phone': '9195550182',
            'message': REVIEWED_PITCH,
        })
        self.assertFalse(Lead.query.filter_by(name='Morgan Vendor').one().is_spam)


if __name__ == '__main__':
    unittest.main()
