"""Public pages, customer accounts and the app's API for the diagnostic software."""
import hmac
from datetime import timedelta
from functools import wraps

from email_validator import EmailNotValidError, validate_email
from flask import (
    Blueprint, abort, current_app, flash, g, jsonify, redirect, render_template, request, send_file, session, url_for,
)
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from werkzeug.security import generate_password_hash

from app import csrf, db
from app import software, software_billing
from app.models import OutreachContact, utcnow
from app.outreach import opt_out_email
from app.software import PLATFORMS, SoftwareError
from app.software_models import SoftwareCustomer, SoftwareDevice, SoftwareOrder, SoftwareRelease
from app.utils import (
    is_safe_redirect, rate_limit_exceeded, structured_data_breadcrumb, structured_data_faq, structured_data_software,
)

software_bp = Blueprint('software', __name__)
API = '/api/software/v1'
SESSION_KEY = 'software_customer'
DISCOUNT_KEY = 'software_discount'
RESET_SECONDS = 60 * 60
VERIFY_SECONDS = 7 * 24 * 60 * 60

# What the app looks like. The main menu stands beside the headline, every other picture in the tour, by group.
# A group: (its anchor, name, what it is about, how many of its pictures stand large, its pictures). The large ones
# come first; with an odd number of them the first takes the whole width. A picture: (file, heading, text).
MAIN_MENU = 'main-menu'
SCREENSHOTS = (
    ('live-tuning', 'Live Tuning',
     'New, for model years 2004 to 2008. Change the maps of both L.I.E. engine units while the engine runs, on a dyno or '
     'a closed road. It needs our program in both units, which comes with the app. What you change is gone when the '
     'ignition goes off, unless you put your tune in for good. The pictures are from the first evening we drove our '
     'Spyder with it. A wrong map can destroy an engine within seconds, so have somebody beside you who has tuned before.',
     3, (
         ('live-tuning-maps', 'Type a number, and the engine has it',
          'In both units within a third of a second, with undo for every step. A dot shows where the engine is in the '
          'map. One key brings the original maps back.'),
         ('live-tuning-dash', 'A dash with your limits',
          'Speed, lambda against its target, spark, and knock for each cylinder. A number turns yellow, then red, on its '
          'way to a limit. It can fill the whole screen.'),
         ('live-tuning-self-tune', 'Self-Tune: the fuel comes right by itself',
          'An option. While somebody drives, it corrects the fuel map in small steps from what the lambda sensors '
          'measure, no further than you allow. It never advances the spark.'),
         ('live-tuning-log', 'Every drive on record',
          'One pull from 2,300 to 7,000 rpm: lambda, spark and knock at any moment. Each drive is kept by itself.'),
         ('live-tuning-auto-tune', 'Auto-Tune from a whole drive',
          'Works out the fuel map from a log, at your desk. Nothing changes before you press Apply.'),
         ('live-tuning-trims', 'Limits that the units watch',
          'Lean mixture, knock, temperatures, oil pressure and more. Past a limit the fuel is cut or the original maps '
          'come back, even if the computer hangs.'),
         ('live-tuning-setup', 'Three steps to begin',
          'Connect the lead, see that our program is in both units, and press Start.'),
     )),
    ('engine-units', 'The engine units',
     'For model years 2004 to 2008. These pages talk to both L.I.E. engine units directly, over the same lead as Live '
     'Tuning, to a service connector in the passenger footwell. The live values are from a drive in our Spyder.', 3, (
         ('engine-ecu-overview', 'Engine ECU Monitor: what the engine does right now',
          'Both engine units live, up to five times a second. What is worth a look stands at the top, and what can harm '
          'the engine turns red.'),
         ('engine-ecu-programming', 'Engine ECU Programming',
          'New: it writes the units too. A flash file, your backup or one of our own programs. It saves a fresh backup '
          'first, tells you what to do step by step, and compares every byte at the end.'),
         ('engine-ecu-maps', 'Where the engine is in its maps',
          'Up to 168 maps for ignition, fuel, cams, throttle and more, straight from your own units. A dot shows where '
          'the engine is working at this moment.'),
         ('engine-ecu-cycle', 'Every spark and every injection',
          'One engine cycle for all ten cylinders: when each spark comes, and when and how long each injector is open.'),
         ('engine-ecu-values', 'Up to 335 values, explained',
          'Spark, fuel, air, torque, lambda, knock, cams and temperatures, both sides of the engine next to each other.'),
         ('engine-ecu-graphs', 'A whole drive on record',
          'Up to eight values over time. Go through the drive again later, without the car.'),
         ('engine-ecu-service', 'Engine ECU Service',
          'Runs one fan, pump or valve at a time, so you hear whether it works. Resets what the units have learned.'),
     )),
    ('engine', 'The engine at the OBD2 port',
     'Everything here needs only the usual cable.', 2, (
         ('engine-faults', 'Every fault of both cylinder banks',
          'Stored, pending and permanent codes, what each one means and what sets it, the check engine lamp, and the '
          'engine’s own test results.'),
         ('engine-live', 'Engine live values',
          'Speed, load, temperatures, timing and fuel trims, with a trace of the last minute. Record and save them.'),
         ('engine-graphs', 'The same values as graphs',
          'Fuel trims, bank against bank, oxygen sensors, air and load, and warm-up, with a reading at any moment.'),
         ('readiness', 'Ready for inspection?',
          'Which emission monitors are complete and which one holds the car back, by California’s Smog Check rule.'),
         ('oxygen-sensors', 'Air, throttle and oxygen sensors',
          'Choose a group. The fewer values are watched, the faster they refresh.'),
     )),
    ('e-gear', 'The E-Gear',
     'How much clutch is left, how well the hydraulics work, and what you can do about it.', 2, (
         ('e-gear', 'E-Gear clutch wear in millimeters',
          'Clutch wear and how much clutch is left, where the clutch starts to grip, hydraulic pressure and battery '
          'voltage on one page.'),
         ('drive-efficiency', 'How well you drive the E-Gear',
          'How much of the engine’s work got through the clutch on a drive, and whether the rest was lost pulling away, '
          'creeping or on the move.'),
         ('drive-log', 'Every drive in a log',
          'Each drive is compared with the ones before. The log names the habit to work on.'),
         ('clutch-report', 'A clutch report for the buyer',
          'One page to print or send: the wear on a scale, the readings behind it and who prepared it.'),
         ('e-gear-software', 'Another program for the gearbox',
          'Lamborghini’s own file or one of ours. The app offers only what fits your car and says how it drives.'),
         ('e-gear-tests', 'Tests of pump, clutch and wires',
          'The pressure second by second, how far the clutch travels, and an open wire found without a meter.'),
         ('e-gear-service', 'E-Gear Service',
          'Bleeding, self-learning and the settings after a new clutch. Each says what can go wrong and what it needs.'),
         ('e-gear-counters', 'The gearbox’s own history',
          'Pump starts and running time, learned gear positions, and how often each gear was engaged.'),
     )),
    ('units', 'Every unit in the car',
     'Read them all, see what each one holds, change a setting or test a part.', 2, (
         ('fault-codes', 'Fault codes from every unit that answers',
          'Each unit’s stored codes and what they mean, with the unit’s own readings at the moment it stored the fault '
          'where it keeps them.'),
         ('car-settings', 'Car Settings, picked by name',
          'Instruments, locks, lights, radio and alarm. The app shows what the car held before, tries the new value, '
          'saves it and reads it back.'),
         ('connect', 'Connects in three steps',
          'Choose the adapter and its type, and see which pins of the diagnostic socket are used.'),
         ('identification', 'Part numbers and codings',
          'Part number, software and coding of every unit, saved as a spreadsheet.'),
         ('supply-voltages', 'Supply Voltages',
          'The voltage each unit gets, side by side. A weak fuse, plug or ground stands out.'),
         ('unit-values', 'Measured values inside each unit',
          'Temperatures, fuel level, wheel speeds, switches and pressures, next to the bytes they came from.'),
         ('analysis-mode', 'One unit at a time',
          'Choose a unit and see everything it can do, numbered as on the factory tester.'),
         ('actuator-tests', 'Test the parts, one by one',
          'Needles, lamps, locks, windows, horn, speakers and brake valves, one after the other.'),
         ('service-functions', 'What a test has shown',
          'Needles and warning lamps of the KOMBI, the instrument cluster, with every output it worked.'),
         ('learn-remote', 'Learn Remote',
          'Teaches the car up to four remotes. It saves only once the car hears the one you press.'),
     )),
    ('care', 'Repair and care',
     'What to check, what is due and what comes next. Most of it works at your desk, without the car.', 2, (
         ('fault-finding', 'What to check for a fault',
          'The part, its plug and pins, its fuse, and the value that decides. For over 600 faults of the 2003–2008 '
          'Gallardo.'),
         ('service-plan', 'Service and Campaigns',
          'What is due at the next service, and which of Lamborghini’s campaigns were for your VIN. Print both lists '
          'and tick them off.'),
         ('component-checks', 'Component Checks',
          'What a sensor, valve or switch should read on a meter. Type in your reading, and the app says whether it is '
          'good.'),
         ('driveway-checks', 'Driveway Checks',
          'Battery, charging and engine sensors with the car parked. Each check ends in one verdict.'),
         ('battery-change', 'After a Battery Change',
          'What to do in which order, such as teaching the windows where they end.'),
         ('guides', 'Guides',
          'Short steps for a remote out of step, the rear spoiler, the alarm, and units that do not answer.'),
         ('code-lookup', 'Fault Code Lookup',
          'More than 800 meanings for this car and over 2,400 for all models, by code or by word.'),
     )),
)

# The cars it covers, the one it was made for first. (name, years and versions, what it does there, what plugs in)
KKL = 'KKL VAG-COM 409.1 cable and a break out box'
ELM = 'ELM-type USB adapter with CAN, such as the Vgate vLinker FS'
MODELS = (
    ('Gallardo', '2003–2008, coupe and Spyder',
     'Everything on this page. Live Tuning and the other pages for the engine units are for model years 2004 to 2008.',
     f'{KKL}. For the engine units a vLinker FS USB and a lead'),
    ('Gallardo LP', '2009–2014: LP 560-4, LP 550-2, LP 570-4 and their Spyders',
     'Fault codes, and what to check for almost 500 of them. Live values, misfires by cylinder, fuel pressure, and 18 '
     'engine tests and adaptations. E-Gear clutch wear, pump check, bleeding and learning. Settings picked from a list. '
     'Programs the E-Gear and the engine units with Lamborghini’s own files, which you supply.',
     f'{ELM}. For lights, locks and steering column also a KKL cable'),
    ('Murciélago', '2002–2010: 6.2, LP 640, LP 650-4, LP 670-4 SuperVeloce and Reventón',
     'Fault codes of the engine, E-Gear, ABS, airbag and tire pressure unit, and what to check for almost 300 of them. '
     'Clutch wear, bleeding, self-learning and gear engagement. E-Gear programming with Lamborghini’s own file. The '
     'campaigns for your VIN, and for the LP 640 and LP 670-4 the service plan.',
     f'2002–2008: {KKL}. 2009–2010: {ELM}, and a break out box'),
    ('Aventador', '2011–2022, with the Veneno and Centenario',
     'Engine fault codes and live values, and the part numbers and faults of the units that answer. Checks of gearbox '
     'hydraulics, battery, generator and tire sensors. Opens the parking brake for new rear pads. Lamborghini’s '
     'bulletins and recalls for your model year.', ELM),
    ('Huracán', '2014–2024: LP 610-4 to Sterrato',
     'Engine fault codes and live values, and the part numbers and faults of the units that answer. Checks of battery, '
     'generator, gearbox and tire sensors. Three climate functions for after work on the flaps. Lamborghini’s bulletins '
     'and recalls for your model year.', ELM),
    ('Diablo', '1990–2001, first series to VT 6.0',
     'Guided checks without a cable: warning lamps, blink codes, engine values, fuses, sensors and the damper test. The '
     'service plan up to 1997. Engine fault codes through the OBD2 port on US cars from 1996. No other unit is read.',
     'None for the checks. KKL VAG-COM 409.1 cable for the engine'),
)

# Everything the app does on the 2003-08 Gallardo, what an owner asks for most first. (heading, items)
FEATURES = (
    ('Live Tuning, 2004 to 2008', (
        'Changes the maps of both L.I.E. units while the engine runs, on a dyno or a closed road: ignition, fuel, '
        'lambda, cams, throttle, idle and limits. It needs our program in both units.',
        'Edits a single cell or a whole region, for both banks or for one, with undo for every step. You see where the '
        'engine is, where it has been, and what differs from the original.',
        'Self-Tune, an option: puts the fuel right by itself while somebody drives, by 5, 10 or 15 % at most. From 2006 '
        'on it also takes spark back where a cylinder knocks. It never advances the spark, and it stops when the cause '
        'cannot be the map, such as an air leak.',
        'Auto-Tune: works out the fuel map from lambda and the spark map from knock, and you decide what goes in.',
        'Dyno: power and torque of every pull, from rollers, from a flat closed road, from the file of a dyno’s own '
        'program or live from a Dynojet, corrected by SAE, DIN and others.',
        'Trims for each bank and each cylinder, and tests in steps for spark, fuel, lambda and cams.',
        'Limits that the units watch by themselves: lean mixture, knock, coolant and oil temperature, oil pressure, '
        'engine speed and more. One key brings the original maps back.',
        'A dash, a log of every drive, and your tunes as files on your computer.',
        'Puts your tune into both units for good when you want that. From 2006 on this changes the check number (CVN) '
        'that a scan tool shows, so an exhaust test that compares it can fail.',
        '2004 and 2005: the units do not listen for knock, and their front lambda sensors only tell rich from lean. For '
        'full load you need a wideband lambda sensor of your own.',
    )),
    ('The engine units, 2004 to 2008', (
        'Engine ECU Monitor: up to 335 values and 168 maps, live, and every spark and injection of all ten cylinders. '
        'It tells you what stands out, and it only reads.',
        'On 2006 to 2008 cars also which cylinder misses, and every fault since the last erase, even those that have '
        'healed.',
        'Records a drive, to go through again later or to open as a spreadsheet.',
        'Engine ECU Programming: saves a backup of both L.I.E. units and of the G.F.A., and writes them, the G.F.A. on '
        '2006 to 2008 cars: a flash file from Lamborghini or a tuner, a backup, or one of our own programs. See below.',
        'Engine ECU Service: runs each radiator fan and fuel pump, the intake manifold valve and the exhaust flaps, one '
        'at a time. If a part does not move, it names the relay, the fuse and the plug.',
        'Resets what the units have learned, for after a repair: fuel and idle, and knock on 2006 to 2008 cars. The old '
        'values are saved first and can go back.',
    )),
    ('Engine', (
        'Fault codes of both cylinder banks with their meaning, the check engine lamp, and what the engine was doing '
        'when a fault was stored.',
        'Live values and graphs, bank against bank: speed, load, temperatures, timing, fuel trims, oxygen sensors, air '
        'and throttle. Record and save them.',
        'Inspection Readiness: which emission monitors are complete by California’s Smog Check rule, and the drive that '
        'finishes the rest. Another state’s rule can differ.',
        'Timed Runs: 0 to 60 mph, the quarter mile and more, each with its tolerance. For a closed road only.',
    )),
    ('E-Gear', (
        'Clutch wear in millimeters and how much clutch is left, against the Gallardo’s limit of 5.6 mm.',
        'Where the clutch starts to grip (PIS), and whether that is inside Lamborghini’s range for your gearbox '
        'software.',
        'Drive efficiency and Drive Log: how much of the engine’s work was lost in the clutch on a drive, where, and '
        'which habit to change.',
        'Clutch Report: one page with the wear, the readings behind it and the stored faults, for a buyer.',
        'Pressure, battery, gears, paddles, sensors, valves and pump, live, large or as graphs.',
        'Pump Monitor and Pump Test: how often the pump runs, and how fast the pressure falls and rises. The figures '
        'are kept, so you see when the pump gets weaker.',
        'Clutch Valve and Travel Test: how far the clutch opens, and how long that takes.',
        'Open wires of the valves and the pump relay, found without a meter.',
        'Stored faults with what the gearbox was doing at that moment, and how often each gear was used.',
    )),
    ('E-Gear service', (
        'Clutch bleeding, gear actuator bleeding, kit filling and hydraulic reset. The app waits for you at every step '
        'and tells you when every screw has to be closed.',
        'Clutch Actuator Exercise, to work the last air out after a bleeding.',
        'Self-learning, the neutral position check, each gear put in by itself, and the reversing lights.',
        'After a new clutch: clutch configuration, the grip point (PIS) and the wear index. Every stored value is saved '
        'to a file first.',
        'Limit of Fast Starts: how many more launches the E-Gear allows, for a car that is lent or sold with a '
        'warranty.',
        'Another program for the gearbox, Lamborghini’s or ours. See below.',
    )),
    ('Every unit in the car', (
        'Fault codes with more than 800 meanings for this car, over 500 of them from Lamborghini’s own lists, and '
        'general meanings for thousands of other codes.',
        'Faults erased unit by unit, or in one go after one question, and read back. The airbag has its own entry.',
        'Part number, software and coding of every unit, saved as a spreadsheet.',
        'Settings Backup: the coding and stored settings of every unit in one file. Make it before you change anything.',
        'Supply Voltages: the voltage each unit gets, side by side, to find a weak fuse, plug or ground.',
        'Measured values as a table, graphs or bars. A trigger saves the last 30 seconds when a fault comes or goes.',
        'Guided checks for fuel senders, brake switches, the network, remotes, lights and the Spyder’s roof switches: '
        'operate the part and watch what changes.',
        'One report of everything read, for you or your garage, and two scans compared: which faults are new, gone or '
        'unchanged.',
    )),
    ('Settings and tests', (
        'Instruments: market, language, speedometer scaling, display, fuel gauge and consumption corrections, seat belt '
        'warning and service reset.',
        'Locking, alarm and windows, coming home and daytime running lights, trip computer buttons, radio, navigation, '
        'rear view camera and telephone.',
        'Up to four remotes taught to the car.',
        'Output tests: needles and lamps, bulbs, locks, windows, horn, speakers, spoiler, the valves and pump of the '
        'ABS/ESP, and the Spyder’s roll-over bars.',
        'Steering angle zero for the ABS/ESP, after an alignment or work on the steering.',
        'Coding, adaptation and basic settings by number, for those who know them. The app reads back what the unit '
        'holds afterwards.',
    )),
    ('Repair and care', (
        'Fault Finding: the part, plug, pins and fuse to check for over 600 faults, and the value that decides. Workshop '
        'steps are marked.',
        'Component Checks: up to 90 checks with a meter or a gauge, over 70 fuses and relays, and almost 300 plug pins.',
        'Driveway Checks: battery, charging, temperature sensors and intake pressure, with the car parked.',
        'Service and Campaigns: what is due at the next service by miles and age, and which factory campaigns were for '
        'your VIN.',
        'After a Battery Change: the steps in order, and a check of the steering angle and the windows.',
        'Guides for a remote out of step, the rear spoiler, the alarm, and units that do not answer.',
    )),
    ('The app', (
        'Fault code lookup by code or by word, without the car.',
        'Saved Jobs: units and values chosen once, then read and saved in one go.',
        'Saved reports, recordings and logs open again in the app, and print.',
        'Works in a garage without internet, once your computer and your car are registered.',
        'Tells you when there is a new version, and installs it.',
    )),
)

# Our own programs for the 2003-08 E-Gear, which come with the app, the one we drive first.
# (name, model years, the units it goes into, how it drives, where it has run)
NOT_DRIVEN = 'Not in a car yet'
PROGRAMS = (
    ('MSHAN110', '2006–07', 'Units 086927156R and N',
     'Made for less clutch wear. When you pull away, the clutch takes hold at about 1,100 rpm. In a gear change the '
     'engine brings the gearbox to the new speed, so downshifts are smoother. In our simulator the clutch wears about '
     '40 percent less than with Lamborghini’s harsh program. It replaces MSHAN107, which could jerk in a downshift with '
     'your foot on the gas.', 'Driven in our 2007 Spyder'),
    ('MSHAN108', '2006–07', 'Units 086927156R and N',
     'Changes gear like Lamborghini’s harsh program and pulls away more gently. In our simulator the clutch wears about '
     'a quarter less.', NOT_DRIVEN),
    ('MSHAN103', '2006–07', 'Units 086927156R and N',
     'Drives like Lamborghini’s harsh program. It replaces MSHAN101, which we have driven, and corrects how the unit '
     'starts up.', NOT_DRIVEN),
    ('MSHAR101', '2006–07', 'Units 086927156R and N', 'Drives like Lamborghini’s soft program.', NOT_DRIVEN),
    ('MSHAH101, MSHAJ101, MSHAM101', '2003–05', 'Units 086927156H, J and M',
     'Drive like Lamborghini’s program for the same unit.', NOT_DRIVEN),
    ('MSHAS101', '2008', 'Unit 086927156S', 'Drives like Lamborghini’s program for 2008.', NOT_DRIVEN),
)

# And those for the engine units of 2004 to 2008: (name, model years, the units they go into, what they do, where they have run)
ENGINE_PROGRAMS = (
    ('L.I.E. v1.3.0', '2004 to 2008', 'Both engine units, one program for each year',
     'Does the work of Lamborghini’s program with mistakes of it put right, and takes new maps while the engine runs: '
     'Live Tuning needs it. The units keep their own maps.',
     '2007: driven in our Spyder for one evening, without the last correction. The other years: not in a car yet'),
    ('G.F.A. v1.1.0', '2006 to 2008', 'Units 400 959433AN and BC',
     'Does the work of Lamborghini’s program with mistakes of it put right. The unit keeps its own map, its stored data '
     'and the VIN.', NOT_DRIVEN),
    ('G.F.A. v1.1.1', '2004 to 2006', 'Unit 400 959433BC',
     'Lets a G.F.A. made for 2007 work in a car of 2004, 2005 or 2006.', NOT_DRIVEN),
)

# The other testers people look for when they need one for a Gallardo. (name, what it is, who it suits)
OTHER_TOOLS = (
    ('Leonardo', 'A tablet tester made for supercars of several makes, sold with its own hardware. '
                 'Its software license is renewed each year.',
     'A workshop that works on Ferrari, Maserati and Lamborghini'),
    ('LaRA (LaRA-AS)', 'The tester Lamborghini supplied to its dealers. It needs its own interface, cables and key.',
     'Lamborghini dealers of that time'),
    ('TEXA IDC6', 'Workshop software for many makes, used with TEXA’s own interfaces. '
                  'Supercars, Lamborghini among them, are an add-on.',
     'A workshop that sees every kind of car'),
)


def _questions(price):
    """Shown on the page and given to search engines in the same words."""
    return (
        ('Is LamboDiag an alternative to Leonardo for a Gallardo?',
         'For a 2003 to 2008 Gallardo, yes, for the jobs shown on this page: fault codes, live values, E-Gear clutch '
         f'wear, settings and service functions. It runs on your own computer and costs ${price} once. Leonardo also '
         'covers other makes, so it suits a workshop that needs those.'),
        ('Can LamboDiag tune the engine of a Gallardo?',
         'Yes, on a Gallardo of 2004 to 2008. Live Tuning changes the maps of both L.I.E. engine units while the engine '
         'runs, on a dyno or a closed road, and Self-Tune can put the fuel right while somebody drives. It needs our '
         'program in both units, which comes with the app. We have driven our own 2007 Spyder with it for one evening. '
         'We have not tried it on a dyno or in another car yet. Leave it to somebody who has tuned before: a wrong map '
         'can destroy an engine within seconds.'),
        ('Can LamboDiag flash the engine ECUs of a Gallardo?',
         'Yes. Engine ECU Programming writes both L.I.E. units of a 2004 to 2008 Gallardo and the G.F.A. of a 2006 to '
         '2008 one: a flash file, a backup or one of our own programs. We have written both L.I.E. units of our 2007 '
         'Spyder, and no G.F.A. in a car yet. It needs a vLinker FS USB, a lead to service connector 279 with a switch in '
         'it, and a battery charger.'),
        ('Can LamboDiag show what the engine units do on the road?',
         'Yes, on a Gallardo of 2004 to 2008. Engine ECU Monitor shows live what both L.I.E. units do, and records the '
         'drive. It needs a vLinker FS USB and a lead to service connector 279 in the passenger footwell. Let a passenger '
         'watch the screen, never the driver.'),
        ('Can LamboDiag program the E-Gear?',
         'Yes, on a Gallardo of 2003 to 2008, with a file that you supply, Lamborghini’s own or one made like it, or '
         'with one of our own programs, which come with the app. We have put Lamborghini’s file and two of our programs '
         'into our 2007 Spyder. The app checks the car’s model year and the unit’s part number first and sends nothing if '
         'the program does not fit.'),
        ('Does LamboDiag work on a Murciélago, Aventador, Huracán, Diablo or Gallardo LP?',
         'Yes, with less than on the 2003 to 2008 Gallardo. The list of cars on this page says what it does on each and '
         'which adapter it needs. None of these five has been tried on a car yet: what the app does there comes from '
         'workshop documents and the cars’ own data.'),
        ('Is this the LaRA software from Lamborghini?',
         'No. LaRA was Lamborghini’s own tester for its dealers. LamboDiag is our own program for the same cars. It '
         'contains no Lamborghini software and needs no dealer access.'),
        ('Do I need TEXA IDC6 to read E-Gear clutch wear?',
         'No. LamboDiag reads the clutch wear, the point where the clutch starts to grip and the hydraulic pressure from '
         'the Gallardo’s E-Gear unit through a KKL cable, and estimates how much of the clutch is left.'),
        ('Which Lamborghini diagnostic tool should I choose?',
         'If you look after one Gallardo from 2003 to 2008, LamboDiag is made for exactly that. If you need other makes, '
         'airbag work, or a tool already proven on your Aventador or Huracán, choose a workshop tester and ask its maker '
         'whether your model year is covered.'),
    )


# ------------------------------ CUSTOMER SESSION ------------------------------

def current_customer():
    if 'software_customer' not in g:
        saved = session.get(SESSION_KEY)
        customer = None
        if isinstance(saved, dict):
            customer = db.session.get(SoftwareCustomer, saved.get('id') or 0)
            if customer and not hmac.compare_digest(customer.auth_version, str(saved.get('version'))):
                customer = None  # the password was changed since
        g.software_customer = customer
    return g.software_customer


def _sign_in(customer):
    session[SESSION_KEY] = {'id': customer.id, 'version': customer.auth_version}
    session.permanent = True
    g.software_customer = customer


def customer_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if current_customer() is None:
            following = request.path if request.method == 'GET' else None
            return redirect(url_for('software.login', next=following))
        return view(*args, **kwargs)
    return wrapped


@software_bp.app_context_processor
def _globals():
    return {'software_customer': current_customer} if request.blueprint == 'software' else {}


@software_bp.after_request
def _private(response):
    if request.endpoint != 'software.index':
        response.headers['Cache-Control'] = 'private, no-store'
        if request.endpoint != 'software.terms':
            response.headers['X-Robots-Tag'] = 'noindex, nofollow'
    if request.endpoint in ('software.reset_password', 'software.verify_email', 'software.checkout_done',
                            'software.unsubscribe'):
        response.headers['Referrer-Policy'] = 'same-origin'  # the address holds a token
    return response


def _limited(bucket, limit, seconds):
    if not rate_limit_exceeded(f'software:{bucket}', limit, seconds):
        return False
    flash('Too many tries in a short time. Please wait a few minutes.', 'warning')
    return True


def _page(template, title, status=200, **values):
    return render_template(f'software/{template}.html', meta_title=f'{title} | Marshall Auto LLC', **values), status


def _prices(discount=None):
    config = current_app.config
    price, deal_ends = (discount.price_cents, None) if discount else software_billing.license_price()
    return {'price': price // 100, 'vin_price': config['SOFTWARE_VIN_PRICE_CENTS'] // 100,
            'usual_price': config['SOFTWARE_PRICE_CENTS'] // 100,
            'deal_until': (deal_ends - timedelta(seconds=1)).date() if deal_ends else None,  # its last day
            'device_limit': config['SOFTWARE_DEVICE_LIMIT']}


# ------------------------------ PUBLIC PAGES ------------------------------

@software_bp.get('/software')
def index():
    prices = _prices()
    until = prices['deal_until']
    questions = _questions(prices['price'])
    description = ('Gallardo, Murciélago, Aventador, Huracán, Diablo: fault codes, clutch wear, live tuning. '
                   'Alternative to Leonardo, LaRA and TEXA IDC6. '
                   f"${prices['price']} {until.strftime('through %b %-d') if until else 'once'}.")
    first_picture = SCREENSHOTS[0][-1][0][0]  # of the tour
    return render_template(
        'software/index.html', main_menu=MAIN_MENU, screenshots=SCREENSHOTS, features=FEATURES, models=MODELS,
        programs=PROGRAMS, engine_programs=ENGINE_PROGRAMS, other_tools=OTHER_TOOLS, questions=questions, **prices,
        meta_title='LamboDiag for Lamborghini: Leonardo, LaRA and TEXA Alternative',
        meta_description=description,
        structured_page=structured_data_software(
            'LamboDiag', description, url=software.site_link('software.index'), price=prices['price'],
            price_until=until, systems=PLATFORMS.values(),
            image=software.site_link('static', filename=f'images/software/{first_picture}-1600.webp')),
        structured_faq=structured_data_faq(questions),
        breadcrumbs=structured_data_breadcrumb([
            ('Home', software.site_link('main.index')), ('Diagnostic Software', software.site_link('software.index'))]))


@software_bp.get('/software/terms')
def terms():
    return _page('terms', 'LamboDiag License Terms', **_prices())


# ------------------------------ SIGN UP AND SIGN IN ------------------------------

def _password_problem(password, again):
    if len(password) < 10:
        return 'Use at least 10 characters for the password.'
    if len(password) > 200:
        return 'This password is too long.'
    return '' if password == again else 'The two passwords are not the same.'


def _clean_email(text):
    try:
        return validate_email((text or '').strip(), check_deliverability=False).normalized.lower()
    except EmailNotValidError:
        return ''


def _next_page():
    target = request.values.get('next')
    return target if is_safe_redirect(target) and str(target).startswith('/software') else url_for('software.account')


def _send_verification(customer):
    link = software.site_link('software.verify_email', token=software.customer_token('verify', customer))
    return software.send_mail(customer.email, 'Confirm your email address', f'''
Hello {customer.name},

Please confirm this email address for your LamboDiag account:

{link}

License keys are sent here. If you did not create an account, ignore this message.
''')


@software_bp.route('/software/signup', methods=['GET', 'POST'])
def signup():
    if current_customer():
        return redirect(_next_page())
    form = {name: (request.form.get(name) or '').strip() for name in ('name', 'email')}
    if request.method == 'GET' or _limited(f'signup:{request.remote_addr}', 10, 3600):
        return _page('signup', 'Create an Account', form=form, next=_next_page())
    email = _clean_email(form['email'])
    password = request.form.get('password') or ''
    problem = (
        '' if form['name'] and len(form['name']) <= 128 else 'Enter your name.'
    ) or ('' if email else 'Enter a valid email address.') or _password_problem(
        password, request.form.get('password_again') or '')
    if not problem and SoftwareCustomer.query.filter_by(email=email).first():
        problem = 'There is already an account with this email address. Sign in, or reset the password.'
    if not problem:
        customer = SoftwareCustomer(email=email, name=form['name'])
        customer.set_password(password)
        db.session.add(customer)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            problem = 'There is already an account with this email address. Sign in, or reset the password.'
    if problem:
        flash(problem, 'danger')
        return _page('signup', 'Create an Account', 422, form=form, next=_next_page())
    _sign_in(customer)
    _send_verification(customer)
    return redirect(_next_page())


@software_bp.route('/software/login', methods=['GET', 'POST'])
def login():
    if current_customer():
        return redirect(_next_page())
    email = (request.form.get('email') or '').strip()
    if request.method == 'GET' or _limited(f'login:{request.remote_addr}', 20, 600):
        return _page('login', 'Sign In', email=email, next=_next_page())
    customer = SoftwareCustomer.query.filter_by(email=_clean_email(email) or '-').first()
    password = request.form.get('password') or ''
    # Also worked through for an unknown address, so that the answer takes as long.
    good = customer.check_password(password) if customer else bool(generate_password_hash(password)) and False
    if customer and customer.is_locked:
        flash('Too many wrong passwords. Try again in 15 minutes, or reset the password.', 'danger')
        return _page('login', 'Sign In', 429, email=email, next=_next_page())
    if not customer or not good:
        if customer:
            customer.failed_login_attempts += 1
            if customer.failed_login_attempts >= 8:
                customer.failed_login_attempts = 0
                customer.locked_until = utcnow() + timedelta(minutes=15)
            db.session.commit()
        flash('The email address or the password is wrong.', 'danger')
        return _page('login', 'Sign In', 401, email=email, next=_next_page())
    customer.failed_login_attempts, customer.locked_until = 0, None
    customer.last_login_at = utcnow()
    db.session.commit()
    _sign_in(customer)
    return redirect(_next_page())


@software_bp.post('/software/logout')
def logout():
    session.pop(SESSION_KEY, None)
    session.pop(DISCOUNT_KEY, None)
    g.pop('software_customer', None)
    return redirect(url_for('software.index'))


@software_bp.route('/software/forgot', methods=['GET', 'POST'])
def forgot_password():
    if request.method == 'POST' and not _limited(f'forgot:{request.remote_addr}', 10, 3600):
        email = _clean_email(request.form.get('email'))
        customer = SoftwareCustomer.query.filter_by(email=email or '-').first()
        if customer and not rate_limit_exceeded(f'software:forgot:{customer.id}', 3, 3600):
            link = software.site_link('software.reset_password', token=software.customer_token('reset', customer))
            software.send_mail(customer.email, 'Reset your LamboDiag password', f'''
Hello {customer.name},

Choose a new password here. The link works for one hour and only once:

{link}

If you did not ask for this, ignore this message. Your password stays as it is.
''')
        # The same words either way, so that nobody can find out who has an account.
        flash('If there is an account with that address, we have sent a link to choose a new password.', 'info')
        return redirect(url_for('software.login'))
    return _page('forgot', 'Reset Your Password')


@software_bp.route('/software/reset/<token>', methods=['GET', 'POST'])
def reset_password(token):
    customer = software.customer_from_token('reset', token, RESET_SECONDS)
    if customer is None:
        flash('This link is no longer valid. Ask for a new one.', 'warning')
        return redirect(url_for('software.forgot_password'))
    if request.method == 'POST':
        password = request.form.get('password') or ''
        problem = _password_problem(password, request.form.get('password_again') or '')
        if not problem:
            customer.set_password(password)  # also ends every other session
            customer.failed_login_attempts, customer.locked_until = 0, None
            customer.email_verified_at = customer.email_verified_at or utcnow()
            db.session.commit()
            _sign_in(customer)
            flash('Your new password is set.', 'success')
            return redirect(url_for('software.account'))
        flash(problem, 'danger')
    return _page('reset', 'Choose a New Password', token=token)


@software_bp.get('/software/verify/<token>')
def verify_email(token):
    customer = software.customer_from_token('verify', token, VERIFY_SECONDS)
    if customer is None:
        flash('This link is no longer valid. Sign in and ask for a new one.', 'warning')
    else:
        customer.email_verified_at = customer.email_verified_at or utcnow()
        db.session.commit()
        flash('Thank you, your email address is confirmed.', 'success')
    return redirect(url_for('software.account'))


@software_bp.route('/software/unsubscribe/<token>', methods=['GET', 'POST'])
def unsubscribe(token):
    """No more offers by email. Needs a press of the button: mail scanners open every link by themselves."""
    customer = db.session.get(SoftwareCustomer, software.read_token('unsubscribe', token, None) or 0)
    if customer is None:
        flash(f"This link is not valid. Email {current_app.config['BUSINESS_EMAIL']} and we will take you off.", 'warning')
        return redirect(url_for('software.index'))
    if request.method == 'POST':
        customer.email_opted_out_at = customer.email_opted_out_at or utcnow()
        for contact in OutreachContact.query.filter(func.lower(OutreachContact.email) == customer.email.lower()):
            opt_out_email(contact, reason='software_unsubscribe')  # the dealership's new-car emails as well
        db.session.commit()
        return redirect(url_for('software.unsubscribe', token=token))
    return _page('unsubscribe', 'Stop Offers by Email', customer=customer)


# ------------------------------ ACCOUNT ------------------------------

@software_bp.get('/software/account')
@customer_required
def account():
    customer = current_customer()
    discount = _discount(customer)
    paid = [order for order in customer.orders if order.status in (
        SoftwareOrder.PAID, SoftwareOrder.PROCESSING, SoftwareOrder.FAILED, *SoftwareOrder.RETURNED)]
    return _page(
        'account', 'Your LamboDiag Account', customer=customer, license=customer.license, orders=paid,
        processing=any(order.status == SoftwareOrder.PROCESSING for order in paid),
        releases=software.latest_releases() if customer.license and customer.license.is_valid else [],
        platforms=PLATFORMS, discount=discount, **_prices(discount))


def _discount(customer):
    """The discount code entered earlier, while a license can be bought and the code still counts."""
    entered = session.get(DISCOUNT_KEY)
    if not entered or software_billing.can_buy_license(customer):
        return None
    try:
        return software_billing.discount_for(customer, entered)
    except software_billing.DiscountError as exc:
        session.pop(DISCOUNT_KEY)
        flash(str(exc), 'warning')
        return None


def _back():
    return redirect(url_for('software.account'))


@software_bp.post('/software/discount')
@customer_required
def discount():
    """Enter a discount code, or take it off again. The account page then shows the price with it."""
    customer = current_customer()
    if request.form.get('remove'):
        session.pop(DISCOUNT_KEY, None)
    elif not _limited(f'discount:{customer.id}', 10, 600):
        try:
            session[DISCOUNT_KEY] = software_billing.discount_for(customer, request.form.get('code')).code
        except software_billing.DiscountError as exc:
            flash(str(exc), 'danger')
    return _back()


@software_bp.post('/software/verify')
@customer_required
def resend_verification():
    customer = current_customer()
    if not _limited(f'verify:{customer.id}', 3, 3600):
        if _send_verification(customer):
            flash(f'We have sent a new link to {customer.email}.', 'info')
        else:
            flash('The message could not be sent. Please try again later.', 'danger')
    return _back()


@software_bp.post('/software/checkout')
@customer_required
def checkout():
    customer, kind = current_customer(), request.form.get('kind')
    if kind not in (SoftwareOrder.LICENSE, SoftwareOrder.VIN):
        abort(400)
    if _limited(f'checkout:{customer.id}', 10, 600):
        return _back()
    if kind == SoftwareOrder.LICENSE and request.form.get('agree') != '1':
        flash('Please accept the license terms first.', 'danger')
        return _back()
    try:
        quantity = int(request.form.get('quantity') or 1)
        return redirect(software_billing.start_checkout(
            customer, kind, quantity, discount=request.form.get('discount')), code=303)
    except ValueError:
        abort(400)
    except software_billing.BillingError as exc:
        if isinstance(exc, software_billing.DiscountError):
            session.pop(DISCOUNT_KEY, None)  # the page shows the usual price again
        flash(str(exc), 'danger')
    except Exception:
        current_app.logger.exception('Software checkout failed for customer %s', customer.id)
        db.session.rollback()
        flash('The payment page could not be opened. You have not been charged. Please try again.', 'danger')
    return _back()


@software_bp.get('/software/checkout/done')
@customer_required
def checkout_done():
    """The customer is back from Stripe, perhaps before Stripe's own message arrives."""
    customer = current_customer()
    order = SoftwareOrder.query.filter_by(
        stripe_session_id=request.args.get('session_id') or '-', customer_id=customer.id).first()
    if order is None:
        return _back()
    order_id = order.id
    try:
        software_billing.settle_session(order.stripe_session_id)
    except Exception:
        db.session.rollback()  # first: until then the order cannot even be read
        current_app.logger.exception('Software order %s not settled on return', order_id)
    order = db.session.get(SoftwareOrder, order_id)
    if order.status == SoftwareOrder.PAID:
        flash('Thank you, your payment has arrived.', 'success')
    else:
        flash('Thank you. Your payment is being processed. This page shows it as soon as it arrives; a bank payment '
              'takes up to four working days.', 'info')
    return _back()


@software_bp.post('/software/claim')
@customer_required
def claim():
    """A license key we gave away."""
    customer = current_customer()
    if _limited(f'claim:{customer.id}', 10, 600):
        return _back()
    if request.form.get('agree') != '1':
        flash('Please accept the license terms first.', 'danger')
        return _back()
    try:
        software.claim_license(customer, request.form.get('key'))
        flash('The license is in your account now. Download the app below and enter the same key there.', 'success')
    except SoftwareError as exc:
        db.session.rollback()
        flash(exc.message, 'danger')
    return _back()


@software_bp.post('/software/vins')
@customer_required
def add_vin():
    license_ = current_customer().license
    if license_ is None:
        return _back()
    try:
        license_ = software.find_license(license_.key, lock=True)
        software.require_valid(license_)
        vin = software.register_vin(license_, request.form.get('vin'), typed=True)
        flash(f'{vin} is registered to your license.', 'success')
    except SoftwareError as exc:
        db.session.rollback()
        flash(exc.message, 'danger')
    return _back()


@software_bp.post('/software/computers/<int:device_id>/release')
@customer_required
def release_device(device_id):
    license_ = current_customer().license
    device = db.session.get(SoftwareDevice, device_id)
    if license_ is None or device is None or device.license_id != license_.id:
        abort(404)
    device.released_at = device.released_at or utcnow()
    db.session.commit()
    flash(f'{device.name or "The computer"} is released. The app there stops as soon as it is next '
          'online.', 'success')
    return _back()


@software_bp.get('/software/download/<int:release_id>')
@customer_required
def download(release_id):
    license_ = current_customer().license
    if license_ is None or not license_.is_valid:
        flash('Downloads need a valid license.', 'warning')
        return _back()
    return _send_release(db.session.get(SoftwareRelease, release_id))


def _send_release(release):
    if release is None or release.withdrawn or not software.release_path(release).is_file():
        abort(404)
    if 'Range' not in request.headers:
        release.downloads = SoftwareRelease.downloads + 1
        db.session.commit()
    return send_file(
        software.release_path(release), as_attachment=True, download_name=release.filename,
        mimetype='application/octet-stream', conditional=True, max_age=0)


# ------------------------------ STRIPE ------------------------------

@software_bp.post('/software/stripe/webhook')
@csrf.exempt
def stripe_webhook():
    secret = current_app.config.get('STRIPE_WEBHOOK_SECRET')
    if not secret:
        return jsonify(error='not configured'), 503
    try:
        event = software_billing.Stripe.event(
            request.get_data(cache=False), request.headers.get('Stripe-Signature', ''), secret)
    except Exception as exc:  # not from Stripe, or not readable
        current_app.logger.warning('Stripe webhook refused: %s', type(exc).__name__)
        return jsonify(error='bad signature'), 400
    try:
        software_billing.handle_event(event)
    except Exception:
        current_app.logger.exception('Stripe event %s (%s) failed', event.get('id'), event.get('type'))
        db.session.rollback()
        return jsonify(error='try again'), 500  # Stripe sends it again
    return jsonify(received=True)


# ------------------------------ THE APP'S API ------------------------------

def api(view):
    """JSON in, JSON out; a refusal carries a code and a sentence. No cookies, so no CSRF token."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        try:
            return jsonify(view(*args, **kwargs))
        except SoftwareError as exc:
            db.session.rollback()
            return jsonify(error={'code': exc.code, 'message': exc.message}), exc.status
        except Exception:
            db.session.rollback()
            current_app.logger.exception('Software API call %s failed', request.path)
            return jsonify(error={'code': 'unavailable', 'message': 'Our website has a problem. Please try again later.'}), 503
    return csrf.exempt(wrapped)


def _body():
    body = request.get_json(silent=True) if (request.content_length or 0) <= 16384 else None
    if not isinstance(body, dict) or not software.DEVICE_PATTERN.fullmatch(str(body.get('device_id') or '')):
        raise SoftwareError('bad_request', 400, 'This request is not complete.')
    return body


def _api_limit(bucket, limit, seconds):
    if rate_limit_exceeded(f'software-api:{bucket}', limit, seconds):
        raise SoftwareError('rate_limited', 429, 'Too many requests. Please wait a few minutes.')


def _licensed(body, *, lock=False):
    """The license and this computer, both in order."""
    _api_limit(request.remote_addr, 120, 600)
    license_ = software.find_license(body.get('key'), lock=lock)
    software.require_valid(license_)
    device = software.require_device(license_, body['device_id'])
    software.touch_device(
        device, name=body.get('device_name'), platform=body.get('platform'), app_version=body.get('app_version'))
    return license_, device


def _lease_answer(license_, device):
    lease = software.make_lease(license_, device)
    db.session.commit()
    return {'lease': lease, 'account_url': software.site_link('software.account'),
            'programs': software.programs_for(license_)}


@software_bp.post(f'{API}/activate')
@api
def api_activate():
    body = _body()
    _api_limit(f'activate:{request.remote_addr}', 20, 600)
    license_ = software.find_license(body.get('key'), lock=True)
    software.require_valid(license_)
    device = software.activate_device(
        license_, body['device_id'], name=body.get('device_name'), platform=body.get('platform'),
        app_version=body.get('app_version'))
    return _lease_answer(license_, device)


@software_bp.post(f'{API}/refresh')
@api
def api_refresh():
    return _lease_answer(*_licensed(_body()))


@software_bp.post(f'{API}/vins')
@api
def api_vins():
    body = _body()
    license_, device = _licensed(body, lock=True)
    software.register_vin(license_, body.get('vin'), typed=body.get('typed') is True)
    return _lease_answer(license_, device)


@software_bp.post(f'{API}/deactivate')
@api
def api_deactivate():
    body = _body()
    _api_limit(request.remote_addr, 120, 600)
    license_ = software.find_license(body.get('key'))
    for device in license_.active_devices:
        if device.device_id == body['device_id']:
            device.released_at = utcnow()
    db.session.commit()
    return {'ok': True}


@software_bp.post(f'{API}/update')
@api
def api_update():
    body = _body()
    _licensed(body)
    db.session.commit()
    release = software.latest_release(body.get('platform'))
    if release is None or software.version_tuple(release.version) <= software.version_tuple(body.get('version')):
        return {'update': None}
    link = software.site_link('software.api_download', token=software.make_token('download', release.id))
    return {'update': {
        'manifest': release.manifest, 'signature': release.signature, 'notes': release.notes, 'url': link}}


@software_bp.get(f'{API}/download')
def api_download():
    release_id = software.read_token('download', request.args.get('token'), software.DOWNLOAD_LINK_SECONDS)
    if not isinstance(release_id, int):
        return jsonify(error={'code': 'bad_request', 'message': 'This download link has run out.'}), 403
    return _send_release(db.session.get(SoftwareRelease, release_id))


@software_bp.post(f'{API}/releases')
@csrf.exempt
def api_releases():
    """New builds, from the release workflow."""
    token = current_app.config.get('SOFTWARE_RELEASE_TOKEN') or ''
    sent = request.headers.get('Authorization', '').removeprefix('Bearer ')
    if len(token) < 32 or not hmac.compare_digest(token.encode(), sent.encode()):
        return jsonify(error={'code': 'unauthorized', 'message': 'The release token is wrong.'}), 401
    upload = request.files.get('file')
    if upload is None:
        return jsonify(error={'code': 'bad_request', 'message': 'No file was sent.'}), 400
    try:
        release, new = software.store_release(
            request.form.get('manifest') or '', request.form.get('signature') or '',
            request.form.get('notes') or '', upload.stream)
    except SoftwareError as exc:
        db.session.rollback()
        return jsonify(error={'code': exc.code, 'message': exc.message}), exc.status
    return jsonify(version=release.version, platform=release.platform, sha256=release.sha256), 201 if new else 200
