import unittest
from urllib.parse import quote

from bs4 import BeautifulSoup
from flask import template_rendered

from app import create_app, db
from app.models import Vehicle, VehicleImage
from app.smart_search import parse_search
from config import TestingConfig


class ParserTests(unittest.TestCase):
    def parse(self, text):
        return parse_search(
            text,
            makes=['Kia', 'Genesis', 'Lamborghini', 'Ford'],
            models=['Forte', 'G80', 'Gallardo', 'F-150'],
            body_styles=['Sedan', 'Roadster', 'Truck'],
            colors=['Red', 'Magnetic Gray'],
        )

    def check(self, text, **expected):
        parsed = self.parse(text)
        for name, value in expected.items():
            self.assertEqual(getattr(parsed, name), value, f'{text}: {name}')
        return parsed

    def test_makes_models_aliases_and_misspellings(self):
        self.check('KIA forte', make='Kia', model='Forte', terms=[], chips=['Kia', 'Forte'])
        self.check('f150', model='F-150')
        self.check('chevy', make='Chevrolet')
        self.check('vw', make='Volkswagen')
        self.check('benz', make='Mercedes-Benz')
        self.check('lambo', make='Lamborghini')
        self.check('lamborgini', make='Lamborghini', terms=[])

    def test_prices(self):
        self.check('sedan under 10k', body_style='Sedan', max_price=10000, chips=['Sedan', 'Under $10,000'])
        self.check('below $9,000', max_price=9000)
        self.check('between 5k and 10k', min_price=5000, max_price=10000)
        self.check('5-10k', min_price=5000, max_price=10000)
        self.check('around 8k', min_price=6800, max_price=9200)
        self.check('$5,000 and up', min_price=5000, max_price=None)
        self.check('over 20 grand', min_price=20000)
        self.check('under 2010', max_price=2010, year=None)

    def test_mileage_is_not_confused_with_price(self):
        self.check('under 100k miles', max_mileage=100000, max_price=None)
        self.check('less than 80,000 mi', max_mileage=80000, max_price=None)
        self.check('over 100k miles', min_mileage=100000, max_mileage=None, min_price=None)
        self.check('low miles', low_mileage=True, terms=[])
        self.check('under 9000 with less than 90000 miles', max_price=9000, max_mileage=90000)
        self.check('suv within 50 miles of raleigh', max_mileage=None, terms=[], chips=['SUV'])
        self.check('over 30 mpg', min_price=None, max_price=None)

    def test_years(self):
        self.check('2016 kia', year=2016, make='Kia', max_price=None)
        self.check('2015 or newer', year_min=2015, year_max=None, year=None)
        self.check('2012-2016', year_min=2012, year_max=2016, max_price=None)
        self.check('older than 2010', year_max=2009)

    def test_equipment_and_specs(self):
        self.check('red pickup 4x4', color='red', body_style='Truck', drivetrain='4WD')
        self.check('sport utility', body_style='SUV')
        self.check('stick shift diesel', transmission='Manual', fuel_type='Diesel')
        self.check('rebuilt title', title_status='rebuilt')
        self.check('no rebuilt titles', title_status='clean')
        self.check('carplay leather sunroof backup camera',
                   features=['Apple CarPlay', 'Leather', 'Sunroof', 'Backup camera'], terms=[])

    def test_model_numbers_and_filler(self):
        self.check('ram 1500', make='Ram', max_price=None, terms=['1500'])
        self.check('I need a reliable car for my teenager', terms=[], chips=[])
        self.check('', chips=[])
        self.assertLessEqual(len(self.parse('zzq ' * 500).terms), 8)


class SearchPageTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestingConfig)
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        self.add('forte', 2016, 'Kia', 'Forte', 6999, 27671, body_style='Sedan', trim='LX',
                 title_status='rebuilt', exterior_color='Red', drivetrain='FWD', stock_number='10342',
                 fuel_type='Gasoline', transmission='6-Speed Automatic',
                 entertainment_features='Apple CarPlay')
        self.add('g80', 2015, 'Genesis', 'G80', 8353, 97000, body_style='Sedan',
                 title_status='rebuilt', exterior_color='Magnetic Gray', drivetrain='AWD')
        self.add('gallardo', 2007, 'Lamborghini', 'Gallardo', 95000, 31200, body_style='Roadster',
                 title_status='clean', drivetrain='AWD', transmission='6-Speed Manual')
        self.add('hidden', 2020, 'Kia', 'Soul', 5000, 1000, body_style='Hatchback', is_coming_soon=True)
        self.add('gone', 2012, 'Ford', 'Focus', 4000, 1000, body_style='Sedan', status='sold')
        db.session.commit()
        self.client = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def add(self, slug, year, make, model, price, mileage, **extra):
        db.session.add(Vehicle(slug=slug, year=year, make=make, model=model, price=price,
                               mileage=mileage, **{'status': 'available', **extra}))

    def context(self, path):
        seen = []

        def record(sender, template, context, **extra):
            seen.append(context)

        with template_rendered.connected_to(record, self.app):
            response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        self.html = BeautifulSoup(response.data, 'html.parser')
        return seen[0]

    def search(self, text, extra=''):
        context = self.context(f'/inventory?q={quote(text)}{extra}')
        return {vehicle.slug for vehicle in context['pagination'].items}

    def test_queries_shoppers_type(self):
        for text, expected in {
            'Kia Forte': {'forte'},
            '2016 kia': {'forte'},
            'sedan': {'forte', 'g80'},
            'sedan under 10000': {'forte', 'g80'},
            'sedan under 8k': {'forte'},
            'kia': {'forte'},
            'lambo': {'gallardo'},
            'convertible': {'gallardo'},
            'awd': {'g80', 'gallardo'},
            'grey': {'g80'},
            'manual': {'gallardo'},
            'android auto': {'forte'},
            'clean title': {'gallardo'},
            'under 50k miles': {'forte', 'gallardo'},
            'kia lx': {'forte'},
            '10342': {'forte'},
            'honda': set(),
            '100%': set(),
            'l_': set(),
        }.items():
            with self.subTest(text=text):
                self.assertEqual(self.search(text), expected)

    def test_url_filters_win_over_the_search_box(self):
        self.assertEqual(self.search('kia', '&make=Genesis'), {'g80'})
        self.assertEqual(self.search('under 5k', '&max_price=7000'), {'forte'})

    def test_no_match_offers_nearest_cars_without_calling_them_results(self):
        context = self.context('/inventory?q=' + quote('sedan under 5000'))
        self.assertEqual(context['pagination'].total, 0)
        self.assertEqual(context['search_chips'], ['Sedan', 'Under $5,000'])
        self.assertEqual([v.slug for v in context['closest_matches']], ['forte', 'g80', 'gallardo'])
        self.assertEqual(self.context('/inventory?q=kia')['closest_matches'], [])

    def test_alert_form_receives_the_interpreted_filters(self):
        form = self.context('/inventory?q=' + quote('kia forte under 8k'))['search_alert_form']
        self.assertEqual((form.make.data, form.max_price.data, form.search_query.data),
                         ('Kia', 8000, 'Forte'))
        form = self.context('/inventory?q=' + quote('red kia'))['search_alert_form']
        self.assertEqual(form.search_query.data, 'red kia')

    def test_facets_count_public_stock_only(self):
        for path in ('/', '/inventory', '/inventory?q=kia'):
            facets = self.context(path)['facets']
            self.assertEqual(facets['makes'], [('Genesis', 1), ('Kia', 1), ('Lamborghini', 1)])
            self.assertEqual(facets['body_styles'], [('Roadster', 1), ('Sedan', 2)])
            self.assertEqual(facets['title_statuses'],
                             [('clean', 'Clean title', 1), ('rebuilt', 'Rebuilt title', 2)])
            self.assertEqual((facets['price_min'], facets['price_max'], facets['mileage_max'],
                              facets['total']), (6999, 95000, 97000, 3))

    def test_suggest_endpoint(self):
        forte = Vehicle.query.filter_by(slug='forte').one()
        db.session.add(VehicleImage(vehicle_id=forte.id, filename='f.jpg', width=1200, height=900,
                                    is_primary=True))
        db.session.commit()
        response = self.client.get('/api/search/suggest?q=' + quote('Kia Forte'))
        self.assertEqual(response.status_code, 200)
        self.assertIn('noindex', response.headers['X-Robots-Tag'])
        self.assertIn('max-age=30', response.headers['Cache-Control'])
        data = response.get_json()
        self.assertEqual((data['chips'], data['total']), (['Kia', 'Forte'], 1))
        self.assertEqual(data['vehicles'], [{
            'title': '2016 Kia Forte LX', 'url': '/inventory/forte',
            'image': '/static/uploads/vehicles/f_card.jpg', 'price': '$6,999',
            'mileage': '27,671 mi', 'title_status': 'rebuilt',
        }])
        self.assertTrue(data['url'].startswith('/inventory?q=Kia'))
        empty = self.client.get('/api/search/suggest').get_json()
        self.assertEqual((empty['chips'], empty['total'], len(empty['vehicles']), empty['url']),
                         ([], 3, 3, '/inventory'))


if __name__ == '__main__':
    unittest.main()
