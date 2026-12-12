"""Deterministic parser for plain-English car searches.

No external calls and no guessing: every phrase that is understood becomes a
structured filter plus a human-readable chip, so shoppers can see exactly how
their words were read. Whatever is left over becomes a plain text term.
"""
import re
from dataclasses import dataclass, field
from datetime import date
from difflib import get_close_matches

MAX_QUERY_LENGTH = 200
MAX_TERMS = 8

MAKE_ALIASES = {
    'chevy': 'Chevrolet', 'chev': 'Chevrolet', 'vw': 'Volkswagen',
    'volkswagon': 'Volkswagen', 'benz': 'Mercedes-Benz', 'mercedes': 'Mercedes-Benz',
    'mercedes benz': 'Mercedes-Benz', 'merc': 'Mercedes-Benz', 'lambo': 'Lamborghini',
    'beemer': 'BMW', 'bimmer': 'BMW', 'caddy': 'Cadillac', 'caddie': 'Cadillac',
    'infinity': 'Infiniti', 'hundai': 'Hyundai', 'hyundia': 'Hyundai', 'jag': 'Jaguar',
    'landrover': 'Land Rover', 'range rover': 'Land Rover', 'alfa': 'Alfa Romeo',
}
KNOWN_MAKES = (
    'Acura', 'Alfa Romeo', 'Aston Martin', 'Audi', 'Bentley', 'BMW', 'Buick', 'Cadillac',
    'Chevrolet', 'Chrysler', 'Dodge', 'Ferrari', 'Fiat', 'Ford', 'Genesis', 'GMC', 'Honda',
    'Hummer', 'Hyundai', 'Infiniti', 'Jaguar', 'Jeep', 'Kia', 'Lamborghini', 'Land Rover',
    'Lexus', 'Lincoln', 'Maserati', 'Mazda', 'Mercedes-Benz', 'Mercury', 'Mini',
    'Mitsubishi', 'Nissan', 'Pontiac', 'Porsche', 'Ram', 'Saab', 'Saturn', 'Scion',
    'Subaru', 'Suzuki', 'Tesla', 'Toyota', 'Volkswagen', 'Volvo',
)

# canonical style -> (words shoppers type, fragments found in stored body styles)
BODY_STYLES = {
    'SUV': (r"suv'?s?|sport utility(?: vehicles?)?|crossovers?|cuv", ('suv', 'sport utility', 'crossover')),
    'Truck': (r'trucks?|pick[- ]?ups?(?: trucks?)?', ('truck', 'pickup', 'crew cab')),
    'Sedan': (r'sedans?|saloons?', ('sedan',)),
    'Coupe': (r'coupes?', ('coupe',)),
    'Convertible': (r'convertibles?|cabriolets?|roadsters?|drop ?tops?', ('convertible', 'roadster', 'cabriolet')),
    'Van': (r'mini[- ]?vans?|vans?', ('van',)),
    'Hatchback': (r'hatch(?:back)?s?', ('hatch',)),
    'Wagon': (r'(?:station )?wagons?', ('wagon',)),
}

FEATURES = (
    # label, phrase, fragments searched in the stored equipment text. The site treats
    # CarPlay and Android Auto as companions, so either one satisfies both.
    ('Apple CarPlay', r'(?:apple )?car ?play', ('carplay', 'android auto')),
    ('Android Auto', r'android(?: auto)?', ('android auto', 'carplay')),
    ('Leather', r'leather(?: (?:seats?|interior))?', ('leather',)),
    ('Sunroof', r'(?:panoramic )?(?:sun|moon) ?roof|panoramic roof', ('sunroof', 'moonroof', 'sun roof', 'moon roof', 'panoramic')),
    ('Backup camera', r'(?:back ?-?up|rear(?: ?view)?|reverse|reversing) cam(?:era)?', ('backup camera', 'back-up camera', 'rear view camera', 'rearview camera', 'rear camera', 'reverse camera')),
    ('Heated seats', r'heated (?:front )?seats?', ('heated seat', 'heated front seat', 'heated driver')),
    ('Third-row seating', r'(?:3rd|third)[- ]row(?: seat(?:s|ing)?)?', ('third row', 'third-row', '3rd row')),
    ('Navigation', r'navigation|nav system|gps', ('navigation', 'gps')),
    ('Bluetooth', r'bluetooth', ('bluetooth',)),
    ('Remote start', r'remote start(?:er)?', ('remote start', 'remote engine start')),
    ('Blind-spot monitoring', r'blind[- ]spot(?: (?:monitor(?:ing)?|detection|warning))?', ('blind spot', 'blind-spot')),
    ('Adaptive cruise control', r'adaptive cruise(?: control)?', ('adaptive cruise',)),
    ('Cruise control', r'cruise control', ('cruise control',)),
    ('Keyless entry', r'key ?less(?: entry)?', ('keyless',)),
    ('Push-button start', r'push[- ](?:button|to)[- ]start', ('push button', 'push-button')),
    ('Alloy wheels', r'(?:alloy|aluminum) (?:wheels?|rims?)', ('alloy', 'aluminum wheel')),
    ('Tow package', r'(?:tow(?:ing)?|trailer) (?:package|hitch)', ('tow', 'trailer hitch')),
)

DRIVETRAINS = (
    ('AWD', r'awd|all[- ]wheel(?:[- ]drive)?', ('awd', 'all-wheel', 'all wheel')),
    ('4WD', r'4wd|4x4|(?:4|four)[- ]wheel(?:[- ]drive)?', ('4wd', '4x4', 'four-wheel', 'four wheel', '4-wheel')),
    ('FWD', r'fwd|front[- ]wheel(?:[- ]drive)?', ('fwd', 'front-wheel', 'front wheel')),
    ('RWD', r'rwd|rear[- ]wheel(?:[- ]drive)?', ('rwd', 'rear-wheel', 'rear wheel')),
)
FUELS = (
    ('Plug-in hybrid', r'plug[- ]?in(?: hybrid)?|phev', ('plug-in', 'plug in', 'phev')),
    ('Hybrid', r'hybrids?', ('hybrid',)),
    ('Electric', r'electric|evs?', ('electric',)),
    ('Diesel', r'diesels?', ('diesel',)),
    ('Gasoline', r'gasoline|gas(?: powered| engine)?', ('gas',)),
)
BASIC_COLORS = (
    'black', 'white', 'silver', 'gray', 'grey', 'red', 'blue', 'green', 'gold', 'brown',
    'beige', 'tan', 'orange', 'yellow', 'purple', 'maroon', 'burgundy', 'champagne',
)

# Words that carry no searchable fact about a vehicle.
FILLER = set("""
a an the i i'm im id i'd me my we us our you your is are be to for of in on at by and or with
w that this has have having need needs needed want wants wanted looking look find show get got
buy buying shop shopping search searching please any some something anything near nearby around
car cars vehicle vehicles auto autos automobile automobiles ride used preowned pre-owned owned pre
sale price priced pricing cost costs budget dollars dollar bucks usd cash miles mile mi mileage
odometer year years model models make makes title titled titles color colored
under below less than over above more up between from about approximately roughly max maximum
min minimum cheap cheaper cheapest affordable inexpensive good great nice clean reliable best
decent dependable new newer older old newest low lower lowest high first family teen teenager
daily commuter work fuel efficient economical economy
sanford raleigh durham cary apex fayetteville greensboro asheboro pinehurst lillington pittsboro
chapel hill southern pines siler city nc north carolina local lot stock inventory available marshall llc
""".split())

_NUM = r'\$?\s?(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s?(k|grand|thousand)?(?![\w.])'
_MI = r'\s?(?:mi|miles?)\b'
_MAX = r'(?:under|below|less than|fewer than|lower than|cheaper than|up to|at most|no more than|not over|max(?:imum)?(?: of)?|<=?)'
_MIN = r'(?:over|above|more than|at least|no less than|min(?:imum)?(?: of)?|starting at|from|>=?)'
_ABOUT = r'(?:around|about|approx(?:imately)?\.?|roughly|close to|near|~)'
_PRICE_LEAD = r'(?:price[ds]?\s+|costs?\s+|budget\s+(?:of\s+|is\s+)?)?'
# A number followed by one of these is a measurement, never a price.
_NOT_PRICE = (
    r'(?!\s?-?(?:mi\b|miles?\b|mpg|hp\b|horsepower|doors?\b|dr\b|seat|passenger|inch|cyl|speed|'
    r'owners?\b|liters?\b))'
)
# Truck model numbers people type without naming a price.
_MODEL_NUMBERS = {1500, 2500, 3500, 4500, 5500}
_BREAK = ' | '


@dataclass
class ParsedSearch:
    text: str = ''
    make: str | None = None
    model: str | None = None
    body_style: str | None = None
    body_patterns: tuple = ()
    year: int | None = None
    year_min: int | None = None
    year_max: int | None = None
    min_price: int | None = None
    max_price: int | None = None
    min_mileage: int | None = None
    max_mileage: int | None = None
    low_mileage: bool = False
    drivetrain: str | None = None
    drivetrain_patterns: tuple = ()
    fuel_type: str | None = None
    fuel_patterns: tuple = ()
    transmission: str | None = None
    title_status: str | None = None
    condition: str | None = None
    color: str | None = None
    interior_color: str | None = None
    doors: int | None = None
    seats: int | None = None
    features: list = field(default_factory=list)
    feature_patterns: list = field(default_factory=list)
    terms: list = field(default_factory=list)
    chips: list = field(default_factory=list)


def _number(value, suffix):
    amount = float(value.replace(',', ''))
    return int(amount * 1000) if suffix else int(amount)


def _flex(name):
    """Regex for a stored name that tolerates spacing/hyphen differences (F-150, f150)."""
    parts = re.findall(r'[^\W\d_]+|\d+', name.lower())
    return r'[\s\-.]*'.join(re.escape(part) for part in parts)


def _money(value):
    return f'${value:,}'


class _Parser:
    def __init__(self, text, makes, models, body_styles, colors):
        self.result = ParsedSearch(text=text)
        self.makes = [m for m in dict.fromkeys(makes or []) if m]
        self.models = [m for m in dict.fromkeys(models or []) if m]
        self.body_styles = [b for b in dict.fromkeys(body_styles or []) if b]
        self.colors = [c for c in dict.fromkeys(colors or []) if c]
        self.max_year = date.today().year + 1
        cleaned = text.lower().replace('–', '-').replace('—', '-').replace('’', "'")
        self.rest = f' {cleaned} '

    def take(self, pattern):
        """Remove the first match, leaving a boundary so neighbours cannot merge."""
        match = re.search(pattern, self.rest)
        if match:
            self.rest = self.rest[:match.start()] + _BREAK + self.rest[match.end():]
        return match

    def take_word(self, pattern):
        return self.take(rf"(?<![\w$])(?:{pattern})(?![\w])")

    def is_year(self, value):
        return 1980 <= value <= self.max_year

    def run(self):
        self.vehicle_names()
        self.mileage()
        self.years()
        self.prices()
        self.details()
        self.leftovers()
        self.build_chips()
        return self.result

    def stocked_make(self, name):
        key = re.sub(r'\W', '', name.lower())
        for make in self.makes:
            if re.sub(r'\W', '', make.lower()) == key:
                return make
        for make in self.makes:  # "Mercedes" in stock for "Mercedes-Benz", and vice versa
            stored = re.sub(r'\W', '', make.lower())
            if min(len(stored), len(key)) >= 5 and (stored.startswith(key) or key.startswith(stored)):
                return make
        return name

    def vehicle_names(self):
        # "mini van" is a body style, not a Mini.
        self.rest = re.sub(r'\bmini[\s-]+van', 'minivan', self.rest)
        make_keys = {re.sub(r'\W', '', m.lower()) for m in (*self.makes, *KNOWN_MAKES)}
        for model in sorted(self.models, key=len, reverse=True):
            pattern = _flex(model)
            if not pattern or re.sub(r'\W', '', model.lower()) in make_keys:
                continue
            if not re.search(r'[a-z]', pattern):
                # Purely numeric models ("300", "2500") only count right after a word.
                pattern = rf'(?<=[a-z] ){pattern}(?!\s?(?:k\b|miles?\b|mi\b))'
                if re.search(rf'(?:{_MAX}|{_MIN}|{_ABOUT}) {pattern}', self.rest):
                    continue
            if self.take_word(pattern):
                self.result.model = model
                break
        names = {make.lower(): make for make in KNOWN_MAKES}
        names.update({make.lower(): make for make in self.makes})
        names.update(MAKE_ALIASES)
        for name in sorted(names, key=len, reverse=True):
            if self.take_word(_flex(name) + r's?'):
                self.result.make = self.stocked_make(names[name])
                break

    def mileage(self):
        r = self.result
        # "within 50 miles of Raleigh" is a distance from the shopper, not an odometer limit.
        self.take(rf'(?:within\s+)?{_NUM}{_MI}\s+(?:of|from|away)\b|\bwithin\s+{_NUM}{_MI}')
        if self.take_word(r'(?:low|lower|lowest)[- ](?:miles?|mileage|mi)'):
            r.low_mileage = True
        match = self.take(rf'(?:between\s+|from\s+)?{_NUM}\s*(?:-|to|and)\s*{_NUM}{_MI}')
        if match:
            r.min_mileage = _number(match[1], match[2] or match[4])
            r.max_mileage = _number(match[3], match[4])
            return
        match = self.take(rf'\b(?:mileage|miles|odometer)\s+(?:is\s+)?(?:{_MAX}\s*)?{_NUM}(?!\s?(?:mi|miles)\b)')
        if match:
            r.max_mileage = _number(match[1], match[2])
            return
        match = self.take(rf'{_ABOUT}\s*{_NUM}{_MI}')
        if match:
            r.max_mileage = int(_number(match[1], match[2]) * 1.15)
            return
        match = self.take(rf'{_MIN}\s*{_NUM}{_MI}')
        if match:
            r.min_mileage = _number(match[1], match[2])
        match = self.take(rf'(?:{_MAX}\s*)?{_NUM}{_MI}(?:\s+(?:or (?:less|fewer|under)|max))?')
        if match:
            r.max_mileage = _number(match[1], match[2])

    def years(self):
        r = self.result
        year = r'((?:19|20)\d{2})(?![\d,]|\s?k\b)'
        patterns = (
            (rf'(?<![$\d])\b{year}\s*(?:-|to|through|thru|and)\s*{year}', 'range'),
            (rf'(?<![$\d])\b{year}\s*(?:\+|(?:or|and|&)\s+(?:newer|up|later|above)|(?:up|newer)\b)', 'min'),
            (rf'\b(?:newer than|after)\s+(?:a\s+)?{year}', 'after'),
            (rf'\bsince\s+{year}', 'min'),
            (rf'(?<![$\d])\b{year}\s*(?:or|and)\s+(?:older|earlier)', 'max'),
            (rf'\b(?:older than|before)\s+(?:a\s+)?{year}', 'before'),
        )
        for pattern, kind in patterns:
            match = re.search(pattern, self.rest)
            if not match or not all(self.is_year(int(g)) for g in match.groups()):
                continue
            self.take(pattern)
            first = int(match[1])
            if kind == 'range':
                second = int(match[2])
                r.year_min, r.year_max = min(first, second), max(first, second)
            elif kind == 'min':
                r.year_min = first
            elif kind == 'after':
                r.year_min = first + 1
            elif kind == 'max':
                r.year_max = first
            else:
                r.year_max = first - 1
            return
        lead = rf'(?:{_MAX}|{_MIN}|{_ABOUT}|price[ds]?|costs?|budget(?: of| is)?)\s*$'
        for match in re.finditer(rf'(?<![$\d,.])\b{year}(?![\w.])', self.rest):
            if self.is_year(int(match[1])) and not re.search(lead, self.rest[:match.start()]):
                r.year = int(match[1])
                self.rest = self.rest[:match.start()] + _BREAK + self.rest[match.end():]
                return

    @staticmethod
    def price(value, suffix):
        amount = _number(value, suffix)
        # "under 10" means ten thousand; the chip shows the reading.
        return amount * 1000 if not suffix and 0 < amount < 100 else amount

    def prices(self):
        r = self.result
        match = self.take(
            rf'{_PRICE_LEAD}(?:between|from)?\s*{_NUM}\s*(?:-|to|and)\s*{_NUM}{_NOT_PRICE}'
        )
        if match:
            low, high = _number(match[1], match[2]), _number(match[3], match[4])
            if low < 1000 <= high and not match[2]:
                low *= 1000
            elif high < 100:
                low, high = low * 1000, high * 1000
            r.min_price, r.max_price = min(low, high), max(low, high)
            return
        match = self.take(rf'{_PRICE_LEAD}{_ABOUT}\s*{_NUM}{_NOT_PRICE}')
        if match:
            amount = self.price(match[1], match[2])
            r.min_price, r.max_price = int(amount * 0.85), int(amount * 1.15)
            return
        match = self.take(rf'{_PRICE_LEAD}{_MAX}\s*{_NUM}{_NOT_PRICE}')
        if match:
            r.max_price = self.price(match[1], match[2])
        match = self.take(rf'{_PRICE_LEAD}{_MIN}\s*{_NUM}{_NOT_PRICE}')
        if match:
            r.min_price = self.price(match[1], match[2])
        if r.min_price is not None or r.max_price is not None:
            return
        match = self.take(rf'(?<![\w.]){_NUM}\s*(?:\+|(?:and|or)\s+(?:up|more|over|above)\b)')
        if match:
            r.min_price = self.price(match[1], match[2])
            return
        match = self.take(rf'(?<![\w.]){_NUM}\s*(?:or (?:less|under|below)|max\b|and under|budget)')
        if not match:
            match = self.take(rf'\b(?:price[ds]?|costs?|budget)\s+(?:of\s+|is\s+|at\s+)?{_NUM}{_NOT_PRICE}')
        if match:
            r.max_price = self.price(match[1], match[2])
            return
        # A bare amount is read as a ceiling when it looks like money.
        for match in re.finditer(rf'(?<![\w.\-]){_NUM}{_NOT_PRICE}', self.rest):
            amount = _number(match[1], match[2])
            explicit = '$' in match[0] or match[2]
            if explicit or (1000 <= amount <= 500000 and amount not in _MODEL_NUMBERS):
                r.max_price = amount
                self.rest = self.rest[:match.start()] + _BREAK + self.rest[match.end():]
                return

    def details(self):
        r = self.result
        if self.take_word(r'(?:not|no|non|without)[- ](?:a )?(?:rebuilt|salvage|branded)(?: titles?)?'):
            r.title_status = 'clean'
        elif self.take_word(r'clean[- ]titles?|clean[- ]titled'):
            r.title_status = 'clean'
        elif self.take_word(r'(?:rebuilt|reconstructed|rebuild)(?:[- ]titles?)?'):
            r.title_status = 'rebuilt'
        elif self.take_word(r'salvaged?(?:[- ]titles?)?'):
            r.title_status = 'salvage'
        if self.take_word(r'certified(?:[- ]pre[- ]?owned)?|cpo'):
            r.condition = 'certified'

        self.take_word(r'good on gas|gas saver|great gas mileage|good gas mileage|good mpg')
        colors = [c.lower() for c in self.colors if ' ' in c.strip()] + list(BASIC_COLORS)
        alternatives = '|'.join(re.escape(c) for c in sorted(set(colors), key=len, reverse=True))
        match = self.take_word(rf'({alternatives})(?= leather| seats?\b| interior)')
        if match:
            r.interior_color = match[1]
        for label, pattern, fragments in FEATURES:
            if self.take_word(pattern):
                r.features.append(label)
                r.feature_patterns.append(fragments)
        for label, pattern, fragments in DRIVETRAINS:
            if self.take_word(pattern):
                r.drivetrain, r.drivetrain_patterns = label, fragments
                break
        for label, pattern, fragments in FUELS:
            if self.take_word(pattern):
                r.fuel_type, r.fuel_patterns = label, fragments
                break
        if self.take_word(r'manual(?: trans(?:mission)?)?|stick(?:[- ]shift)?|standard transmission'):
            r.transmission = 'Manual'
        elif self.take_word(r'automatic(?: trans(?:mission)?)?'):
            r.transmission = 'Automatic'
        match = self.take_word(r'([2-5]|two|four)[- ]?(?:doors?|dr)')
        if match:
            r.doors = {'two': 2, 'four': 4}.get(match[1]) or int(match[1])
        match = self.take_word(r'([5-9]|five|seven|eight)[- ]?(?:passengers?|seaters?|seats?)')
        if match:
            r.seats = {'five': 5, 'seven': 7, 'eight': 8}.get(match[1]) or int(match[1])
        match = self.take_word(rf'({alternatives})')
        if match:
            r.color = match[1]
        self.take_word(r'interior')
        self.body()

    def body(self):
        r = self.result
        for style in sorted(self.body_styles, key=len, reverse=True):
            if self.take_word(_flex(style) + 's?'):
                r.body_style = style
                r.body_patterns = next(
                    (fragments for name, (_, fragments) in BODY_STYLES.items() if name.lower() == style.lower()),
                    (style.lower(),),
                )
                return
        for name, (pattern, fragments) in BODY_STYLES.items():
            if self.take_word(pattern):
                r.body_style, r.body_patterns = name, fragments
                return

    def leftovers(self):
        r = self.result
        words = []
        for word in re.findall(r"[\w][\w'\-]*", self.rest):
            word = word.strip("-'")
            if word and word not in FILLER and word not in words:
                words.append(word)
        for word in words:
            if len(word) >= 5 and word.isalpha():
                # Forgive small misspellings of makes and models we really stock.
                names = {}
                if not r.model:
                    names.update({m.lower(): ('model', m) for m in self.models})
                if not r.make:
                    names.update({m.lower(): ('make', m) for m in self.makes})
                close = get_close_matches(word, list(names), n=1, cutoff=0.84)
                if close:
                    attribute, value = names[close[0]]
                    setattr(r, attribute, value)
                    continue
            r.terms.append(word)
        r.terms = r.terms[:MAX_TERMS]

    def build_chips(self):
        r, chips = self.result, self.result.chips
        if r.year:
            chips.append(str(r.year))
        elif r.year_min and r.year_max:
            chips.append(f'{r.year_min} to {r.year_max}')
        elif r.year_min:
            chips.append(f'{r.year_min} or newer')
        elif r.year_max:
            chips.append(f'{r.year_max} or older')
        chips.extend(v for v in (r.make, r.model) if v)
        if r.color:
            chips.append(r.color.title())
        if r.body_style:
            chips.append(r.body_style)
        if r.min_price is not None and r.max_price is not None:
            chips.append(f'{_money(r.min_price)} to {_money(r.max_price)}')
        elif r.max_price is not None:
            chips.append(f'Under {_money(r.max_price)}')
        elif r.min_price is not None:
            chips.append(f'Over {_money(r.min_price)}')
        if r.min_mileage is not None:
            chips.append(f'Over {r.min_mileage:,} miles')
        if r.max_mileage is not None:
            chips.append(f'Under {r.max_mileage:,} miles')
        if r.low_mileage:
            chips.append('Low mileage')
        chips.extend(v for v in (r.drivetrain, r.fuel_type, r.transmission) if v)
        if r.title_status:
            chips.append(f'{r.title_status.title()} title')
        if r.condition:
            chips.append('Certified pre-owned')
        if r.doors:
            chips.append(f'{r.doors}-door')
        if r.seats:
            chips.append(f'Seats {r.seats} or more')
        if r.interior_color:
            chips.append(f'{r.interior_color.title()} interior')
        chips.extend(r.features)
        chips.extend(f'“{term}”' for term in r.terms)


def parse_search(text, makes=(), models=(), body_styles=(), colors=()):
    """Turn a shopper's sentence into filters, leftover text terms, and chips."""
    text = ' '.join(str(text or '').split())[:MAX_QUERY_LENGTH]
    if not text:
        return ParsedSearch()
    return _Parser(text, makes, models, body_styles, colors).run()


def literal_search(text):
    """Plain text search, used when the query is exactly a stock number or VIN."""
    text = ' '.join(str(text or '').split())[:MAX_QUERY_LENGTH]
    return ParsedSearch(text=text, terms=[text], chips=[f'“{text}”'])
