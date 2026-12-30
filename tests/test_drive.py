"""drive.py on a pretend phone whose pointer behaves like the real ones: long moves go too far, an iPad hides it on
buttons, pages change, and the top edge opens Notification Centre."""
import asyncio
import json
import os
import stat
import sys
import tempfile
import types
import unittest
from unittest import mock

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError as error:
    raise unittest.SkipTest('drive.py needs Pillow: pip install pillow') from error

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import drive  # noqa: E402  pylint: disable=wrong-import-position
import remote  # noqa: E402  pylint: disable=wrong-import-position
import screen  # noqa: E402  pylint: disable=wrong-import-position

SIZE = 810, 1080
PAGE, BUTTON, POINTER = (28, 28, 30), (200, 200, 205), (110, 110, 112)
IPHONE = 810, 1755
RADIUS = 10  # as big as on an iPad: 19 of 1620 pixels
FONT = ImageFont.load_default(18)
IPAD_COUNTS, IPHONE_COUNTS = (0.63, 0.60), (0.47, 0.485)   # counts for one pixel, as measured
OVERSHOOT, OVERSHOOT_FROM = 0.18, 400                       # long moves went 8 to 18 % too far
START = 600, 700
ADDRESS, OTHER_ADDRESS = 'AA:BB:CC:DD:EE:01', 'AA:BB:CC:DD:EE:02'
SETTINGS_PAGE = {'General': (200, 300), 'Bluetooth': (200, 420), 'Screen Time Request': (300, 900), '9:41': (60, 20)}
BLUETOOTH_PAGE = {'<': (365, 54), 'My Devices': (300, 350), 'Forget Device': (500, 700)}  # < as on an iPad
TWICE_PAGE = {'General': (560, 60), 'general': (200, 600)}  # the title and the list, as in Settings on an iPad
HALF_WIDTH, HALF_HEIGHT = 70, 24
SECRET_TEXT = 'hunter2xyz'
REST = 'com.example.rest'


def box(name, center):
    words, width = name.split(), 2 * HALF_WIDTH // len(name.split())
    return screen.join([screen.Text(word, int(center[0]) - HALF_WIDTH + i * width, int(center[1]) - HALF_HEIGHT, width,
                                    2 * HALF_HEIGHT, 95) for i, word in enumerate(words)])


class PretendPhone:
    """The screen, and the Bluetooth keyboard's other end."""

    def __init__(self, counts=IPAD_COUNTS, hides=False, visible=True, video=False):
        self.counts, self.hides, self.visible, self.video = counts, hides, visible, video
        self.pages, self.pointer = [SETTINGS_PAGE], list(START)
        self.sent, self.clicks, self.apps, self.edges = [], [], [], 0
        self.taken, self.on_picture, self.size = 0, None, SIZE
        self.address = ADDRESS

    @property
    def page(self):
        return self.pages[-1]

    def button_at(self, place):
        for name, center in self.page.items():
            if abs(place[0] - center[0]) <= HALF_WIDTH and abs(place[1] - center[1]) <= HALF_HEIGHT:
                return name
        return None

    async def picture(self):
        self.taken += 1
        if self.on_picture:
            self.on_picture(self.taken)
        picture = Image.new('RGB', self.size, PAGE)
        draw = ImageDraw.Draw(picture)
        for name, (x, y) in self.page.items():
            draw.rectangle((x - HALF_WIDTH, y - HALF_HEIGHT, x + HALF_WIDTH, y + HALF_HEIGHT), fill=BUTTON)
            draw.text((x, y), name, PAGE, FONT, 'mm')
        if self.video and self.taken % 2:
            draw.rectangle((100, 500, 700, 1000), fill=BUTTON)
        if self.visible and not (self.hides and self.button_at(self.pointer)):
            x, y = self.pointer
            draw.ellipse((x - RADIUS, y - RADIUS, x + RADIUS, y + RADIUS), fill=POINTER)
        return picture

    def read(self, _picture, _language):
        return sorted((box(name, center) for name, center in self.page.items() if name != '<'), key=lambda t: t.top)

    async def launch(self, bundle, fresh):
        self.apps.append((bundle, fresh))

    # what remote.Remote does

    def must(self, line):
        if line == 'status':
            return f'ok target={self.address}/P bonds=1 peers=[{self.address}/P enc=1 subscribed=3]'
        self.sent.append(line)
        verb, *rest = line.split()
        if verb == 'move':
            for axis, count in enumerate(map(int, rest)):
                went = count / self.counts[axis] * (1 + OVERSHOOT * min(1, abs(count) / OVERSHOOT_FROM))
                wanted = self.pointer[axis] + went
                self.pointer[axis] = min(max(wanted, 0), self.size[axis] - 1)
                self.edges += wanted != self.pointer[axis]
        elif verb == 'click':
            self.clicks.append(self.button_at(self.pointer))
        return 'ok'


async def no_wait(_seconds):
    await asyncio.sleep(0)


class DriveTest(unittest.TestCase):
    def setUp(self):
        made = tempfile.TemporaryDirectory(prefix='bumble-ios-remote-test-')
        self.addCleanup(made.cleanup)
        self.folder, self.log = made.name, []

    def run_steps(self, phone, steps, address=ADDRESS, **options):
        async def run():
            driver = drive.Driver(phone, drive.Keyboard(phone, address), os.path.join(self.folder, 'pictures'),
                                  os.path.join(self.folder, 'pointer.json'), read=phone.read, sleep=no_wait,
                                  log=self.log.append, **options)
            return await driver.run(drive.parse_steps(steps))
        return asyncio.run(run())

    def assert_failed_without_click(self, phone, steps, why, **options):
        self.assertEqual(self.run_steps(phone, steps, **options), remote.EXIT_FAILED)
        self.assertEqual(phone.clicks, [])
        self.assertIn(why, self.log[-1])

    def test_tap_clicks_the_button_on_every_kind_of_phone(self):
        for kind in ({'counts': IPAD_COUNTS}, {'counts': IPHONE_COUNTS}, {'counts': IPAD_COUNTS, 'hides': True}):
            for name in SETTINGS_PAGE:
                if name[0].isdigit():
                    continue
                with self.subTest(name=name, **kind):
                    phone = PretendPhone(**kind)
                    self.assertEqual(self.run_steps(phone, f'tap:{name}@0'), remote.EXIT_OK, self.log[-1:])
                    self.assertEqual(phone.clicks, [name])
                    self.assertEqual(phone.edges, 0, 'pushing past the edge opens Notification Centre')

    def test_it_starts_on_a_button_where_the_pointer_is_hidden(self):
        phone = PretendPhone(hides=True)
        phone.pointer = list(SETTINGS_PAGE['General'])
        self.assertEqual(self.run_steps(phone, 'tap:Bluetooth@0'), remote.EXIT_OK, self.log[-1:])
        self.assertEqual(phone.clicks, ['Bluetooth'])

    def test_no_click_when_the_pointer_is_not_seen(self):
        self.assert_failed_without_click(PretendPhone(visible=False), 'tap:Bluetooth@0', "can't see the pointer")
        self.assert_failed_without_click(PretendPhone(video=True), 'tap:Bluetooth@0', "can't see the pointer")

    def test_no_click_when_the_text_is_not_there(self):
        self.assert_failed_without_click(PretendPhone(), 'tap:Wallet@0; home', 'no "Wallet"')
        self.assert_failed_without_click(PretendPhone(), 'tapx:Request@0', 'no "Request"')
        self.assertEqual(self.run_steps(PretendPhone(), 'tapif:Wallet@0'), remote.EXIT_OK)

    def test_a_page_that_changes_before_the_click_is_read_again(self):
        phone = PretendPhone()
        moved = {'Bluetooth': (500, 800), 'Wi-Fi': (200, 420), 'Sounds': (200, 300), 'Focus': (600, 150)}
        phone.on_picture = lambda count: count == 6 and phone.pages.append(moved)
        self.assertEqual(self.run_steps(phone, 'tap:Bluetooth@0'), remote.EXIT_OK, self.log[-1:])
        self.assertEqual(phone.clicks, ['Bluetooth'])
        self.assertTrue(any('changed before the click' in line for line in self.log))

    def test_no_click_when_only_the_button_changed_or_only_the_rest(self):
        swapped = dict(SETTINGS_PAGE, Wallet=SETTINGS_PAGE['Bluetooth'])
        del swapped['Bluetooth']
        others = {'Bluetooth': SETTINGS_PAGE['Bluetooth'], **{str(i): (600, 80 + i * 110) for i in range(9)}}
        for steps, page in (('tap:Bluetooth@0', swapped), ('click:200,420', others)):
            with self.subTest(steps=steps):
                phone = PretendPhone()
                phone.on_picture = lambda count, phone=phone, page=page: count == 6 and phone.pages.append(page)
                self.assertEqual(self.run_steps(phone, steps), remote.EXIT_FAILED)
                self.assertEqual(phone.clicks, [])

    def test_a_long_move_onto_a_button_that_hides_the_pointer_is_not_trusted(self):
        driver = drive.Driver(None, mock.Mock(), '', '', sleep=no_wait, log=self.log.append)
        for place, size, trusted in (((700, 900), SIZE, False), ((250, 330), SIZE, True), ((250, 330), IPHONE, False)):
            later = [(Image.new('RGB', size), None)] * 2
            driver.find_pointer = mock.AsyncMock(side_effect=[(screen.Dot(*place, 20), later)] + [(None, later)] * 20)
            if trusted:
                self.assertEqual(asyncio.run(driver.aim((200, 300))), later)
            else:
                with self.assertRaisesRegex(drive.StepError, 'nothing clicked'):
                    asyncio.run(driver.aim((200, 300)))

    def test_no_click_while_the_page_keeps_changing(self):
        phone = PretendPhone()
        pages = SETTINGS_PAGE, {'Bluetooth': (500, 800), 'Wi-Fi': (200, 420), 'Focus': (600, 150)}
        read = phone.read

        def read_and_change(*picture):  # each time, just after the page was read
            texts = read(*picture)
            phone.pages.append(pages[len(phone.pages) % 2])
            return texts
        phone.read = read_and_change
        self.assert_failed_without_click(phone, 'tap:Bluetooth@0', 'nothing clicked')

    def test_nothing_is_sent_when_another_phone_has_the_keyboard(self):
        for steps in ('tap:Bluetooth@0', 'type:hello', 'home', 'swipe:up'):
            phone = PretendPhone()
            self.assert_failed_without_click(phone, steps, 'not the one', address=OTHER_ADDRESS)
            self.assertEqual(phone.sent, [], steps)

    def test_a_path_through_two_pages(self):
        phone = PretendPhone()
        must = phone.must

        def open_page(line):
            reply = must(line)
            if line == 'click' and phone.clicks[-1] == 'Bluetooth':
                phone.pages.append(BLUETOOTH_PAGE)
            return reply
        phone.must = open_page
        steps = 'app; tap:Wallet|Bluetooth@0; wait:My Devices@0; tapx:Forget Device@0; back1; screenshot:done'
        self.assertEqual(self.run_steps(phone, steps, rest_app=REST), remote.EXIT_OK, self.log[-1:])
        self.assertEqual(phone.clicks, ['Bluetooth', 'Forget Device', '<'])
        self.assertEqual(phone.apps, [(drive.SETTINGS, False), (REST, False)])
        saved = os.path.join(self.folder, 'pictures', '01_done.png')
        self.assertEqual(stat.S_IMODE(os.stat(saved).st_mode), drive.PRIVATE_FILE)

    def test_back_on_an_iphone_and_without_a_button(self):
        for name, place in (('<', (77, 95)), ('Settings', (80, 95))):
            phone = PretendPhone(counts=IPHONE_COUNTS)
            phone.pages, phone.size = [{name: place, 'Other': (400, 600)}], IPHONE
            if name == '<':
                phone.pages = [{name: (77, 154), 'Other': (400, 600)}]
            self.assertEqual(self.run_steps(phone, 'back1'), remote.EXIT_OK, self.log[-1:])
            self.assertEqual(phone.clicks, [name])
        phone = PretendPhone()
        phone.pages = [{'Other': (400, 600)}]
        self.assert_failed_without_click(phone, 'back1', 'no back button')

    def test_back_stops_when_a_click_changes_nothing(self):
        phone = PretendPhone()
        phone.pages = [BLUETOOTH_PAGE]
        self.assertEqual(self.run_steps(phone, 'back'), remote.EXIT_OK, self.log[-1:])
        self.assertEqual(phone.clicks, ['<'])

    def test_icon_clicks_above_the_text(self):
        for size, counts, above in ((SIZE, IPAD_COUNTS, 0.064), (IPHONE, IPHONE_COUNTS, 0.10)):
            phone = PretendPhone(counts=counts)
            phone.size, phone.pages = size, [{'Maps': (400, 700), 'gears': (400, 700 - round(above * SIZE[0]))}]
            self.assertEqual(self.run_steps(phone, 'icon:Maps@0'), remote.EXIT_OK, self.log[-1:])
            self.assertEqual(phone.clicks, ['gears'])

    def test_the_second_place_with_a_text(self):
        for number, name in ((1, 'General'), (2, 'general')):
            phone = PretendPhone()
            phone.pages = [TWICE_PAGE]
            self.assertEqual(self.run_steps(phone, f'tapx:General#{number}@0'), remote.EXIT_OK, self.log[-1:])
            self.assertEqual(phone.clicks, [name])
        self.assert_failed_without_click(phone := PretendPhone(), 'tapx:General#2@0', 'no "General#2"')
        self.assertEqual(phone.sent, [])

    def test_click_at_a_place_in_fractions_or_pixels(self):
        for place in ('0.247,0.389', '200,420'):
            phone = PretendPhone()
            self.assertEqual(self.run_steps(phone, f'click:{place}'), remote.EXIT_OK, self.log[-1:])
            self.assertEqual(phone.clicks, ['Bluetooth'])
        self.assert_failed_without_click(PretendPhone(), 'click:900,20', 'only 810 x 1080')

    def test_swipe_presses_moves_and_always_lets_go(self):
        phone = PretendPhone()
        self.assertEqual(self.run_steps(phone, 'swipe:up'), remote.EXIT_OK, self.log[-1:])
        self.assertEqual([line for line in phone.sent if 'move' not in line], ['press', 'release'])
        self.assertLess(phone.pointer[1], SIZE[1] * drive.MIDDLE)
        phone = PretendPhone()

        def broken(line, sent=phone.sent, good=phone.must):
            if 'press' in sent and line.startswith('move'):
                raise remote.RemoteError('gone')
            return good(line)
        phone.must = broken
        self.assertEqual(self.run_steps(phone, 'swipe:up'), remote.EXIT_FAILED)
        self.assertEqual(phone.sent[-1], 'release')

    def test_the_button_is_let_go_even_if_another_phone_took_over(self):
        phone = PretendPhone()
        must = phone.must

        def take_over(line):
            reply = must(line)
            if line == 'press':
                phone.address = OTHER_ADDRESS
            return reply
        phone.must = take_over
        self.assertEqual(self.run_steps(phone, 'swipe:up'), remote.EXIT_FAILED)
        self.assertEqual(phone.sent[-1], 'release')

    def test_typed_text_is_not_printed(self):
        phone = PretendPhone()
        self.assertEqual(self.run_steps(phone, f'type:{SECRET_TEXT}; key:cmd+space; home; sleep:0'), remote.EXIT_OK)
        self.assertEqual(phone.sent, [f'type {SECRET_TEXT}', 'key cmd+space', drive.HOME_KEY])
        self.assertNotIn(SECRET_TEXT, '\n'.join(self.log))

    def test_labels(self):
        self.run_steps(PretendPhone(), 'labelsmatch:blue')
        self.assertEqual([line.split(' at ')[0] for line in self.log[:-1]], ['"Bluetooth"'])

    def test_calibrate_keeps_what_it_measured(self):
        self.assertEqual(self.run_steps(PretendPhone(), 'calibrate'), remote.EXIT_OK, self.log[-1:])
        scale = drive.Scale.load(os.path.join(self.folder, 'pointer.json'))
        self.assertAlmostEqual(scale.x, IPAD_COUNTS[0], delta=0.1)
        self.assertAlmostEqual(scale.y, IPAD_COUNTS[1], delta=0.1)

    def test_a_broken_scale_file_is_not_used(self):
        path = os.path.join(self.folder, 'pointer.json')
        for text in ('', '[]', '{"x": 1}', json.dumps({'x': 0, 'y': 99})):
            with open(path, 'w', encoding='utf-8') as handle:
                handle.write(text)
            self.assertEqual(drive.Scale.load(path), drive.Scale())


class PretendUsb:
    """Stands in for pymobiledevice3: the phone's values, AssistiveTouch, and connections that do nothing."""

    def __init__(self, locked=False, assistive=False):
        self.all_values = {'PasswordProtected': locked, 'BluetoothAddress': ADDRESS}
        self.assistive, self.switched = assistive, []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_error):
        return None

    async def get_assistive_touch(self):
        return self.assistive

    async def set_assistive_touch(self, on):
        self.assistive = on
        self.switched.append(on)

    async def connect(self, **_options):
        return self

    def modules(self):
        same, services = (lambda *_args: self), 'pymobiledevice3.services.dvt.instruments'
        members = {'pymobiledevice3.lockdown': {'create_using_usbmux': self.connect},
                   'pymobiledevice3.remote.userspace_tunnel': {'establish_userspace_rsd': self.connect},
                   f'{services}.dvt_provider': {'DvtProvider': same}, f'{services}.screenshot': {'Screenshot': same},
                   f'{services}.process_control': {'ProcessControl': same}}
        modules = {}
        for name, content in members.items():
            for depth in range(1, name.count('.') + 1):
                modules.setdefault(name.rsplit('.', depth)[0], types.ModuleType('package'))
            modules[name] = types.SimpleNamespace(**content)
        return modules


class RunTest(unittest.TestCase):
    """The command line, with the phone's side of USB and the keyboard replaced."""

    def run_main(self, usb, steps, *options, outcome=remote.EXIT_OK, address=ADDRESS):
        keyboard = mock.Mock()
        keyboard.must.return_value = f'ok target={address}/P'
        with mock.patch.dict(sys.modules, usb.modules()), mock.patch.object(drive.Driver, 'run') as run, \
                mock.patch.object(remote, 'read_control', return_value=(1, 'token')) as control, \
                mock.patch.object(remote, 'Remote', return_value=keyboard), mock.patch('sys.stderr') as stderr:
            run.side_effect = outcome if isinstance(outcome, type) else None
            run.return_value = outcome
            code = drive.main(['--udid', 'x', *options, steps])
        self.said = ''.join(str(call.args[0]) for call in stderr.write.call_args_list)
        return code, run.called, control.called

    def test_assistivetouch_is_on_for_the_run_and_put_back_after_it_also_after_a_failure(self):
        for outcome in (remote.EXIT_OK, remote.EXIT_FAILED, asyncio.CancelledError, OSError):
            usb = PretendUsb()
            code, ran, _ = self.run_main(usb, 'home', outcome=outcome)
            self.assertTrue(ran)
            self.assertEqual((code == remote.EXIT_OK, usb.switched), (outcome == remote.EXIT_OK, [True, False]))
        for usb, options, switched in ((PretendUsb(assistive=True), (), []),
                                       (PretendUsb(), ('--keep-assistive',), [True])):
            self.run_main(usb, 'home', *options)
            self.assertEqual(usb.switched, switched)

    def test_a_locked_phone_is_refused(self):
        for locked in (True, None):
            usb = PretendUsb(locked=locked)
            code, ran, _ = self.run_main(usb, 'home')
            self.assertEqual((code, ran, usb.switched), (remote.EXIT_FAILED, False, []))
            self.assertIn('locked', self.said)

    def test_steps_that_only_look_need_no_keyboard(self):
        usb = PretendUsb()
        code, ran, asked = self.run_main(usb, 'app; wait:General; labels; screenshot; sleep')
        self.assertEqual((code, ran, asked, usb.switched), (remote.EXIT_OK, True, False, []))


class StepsTest(unittest.TestCase):
    def test_steps_are_checked_before_anything_runs(self):
        for steps in ('', ' ; ', 'jump', 'tap:', 'tap', 'click:5', 'click:a,b', 'click:-1,2', 'swipe:round', 'home:2'):
            with self.subTest(steps=steps):
                with self.assertRaises(drive.StepError):
                    drive.parse_steps(steps)
        self.assertEqual(drive.main(['--udid', 'x', 'jump']), remote.EXIT_USAGE)

    def test_text_and_waiting_time(self):
        self.assertEqual(drive.split_wait('My Devices@15', 3), ('My Devices', 15))
        self.assertEqual(drive.split_wait('me@home', 3), ('me@home', 3))
        self.assertEqual(drive.parse_steps('type:a:b; tap:X'), [('type', 'a:b'), ('tap', 'X')])


if __name__ == '__main__':
    unittest.main()
