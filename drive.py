#!/usr/bin/env python3
"""Drive an iPhone or iPad by what is on its screen: find a text, click it, type, swipe, wait for the next page.

Pictures of the screen come over USB (pymobiledevice3), the texts in them are read on this computer by Tesseract (no AI
service), and the clicks and keys go over Bluetooth through a running hid_remote.py. The phone must be unlocked, have
Developer Mode on and trust the computer.

  drive.py --udid UDID "app:com.apple.Preferences; tap:Bluetooth; wait:My Devices; screenshot:bluetooth"

Steps, separated by ";" (it stops at the first one that fails, exit code 1):
  app[:BUNDLE]            bring an app to the front (Settings without a bundle id)
  fresh[:BUNDLE]          the same, started anew
  tap:TEXT[@S]            click on TEXT: a whole text on the screen first, else its words in a longer one, else a part;
                          waits up to S seconds for it (10). TEXT|OTHER takes the first of them that is there
  tapx:TEXT[@S]           click only where the whole text is TEXT. TEXT#2, also in tap: the second one from the top
  tapif:TEXT[@S]          tap if TEXT is there within S seconds (3); no failure if not
  icon:TEXT[@S]           click the app icon above TEXT on the home screen (on an iPad the text itself does nothing)
  wait:TEXT[@S]           wait until TEXT is there (30)
  click:X,Y               click at a place: fractions of the screen (0.5,0.9) or picture pixels (810,1944)
  back1 | back            the back button at the top, once or up to 5 times (iPad: as in Settings, held upright)
  swipe:up|down|left|right    drag across the middle of the screen
  type:TEXT | key:COMBO | home    keys, as in hid_remote.py; only how long a typed text is gets printed
  labels | labelsmatch:TEXT       print the texts on the screen, all or those with TEXT, and where they are
  screenshot[:NAME]       save a picture in --out-dir, readable by you only
  calibrate               measure how far the pointer goes on this phone and keep it for the next runs
  rest                    bring the --rest app to the front (also done at the end when --rest is given)
  sleep[:S]               wait (1 second)

Before every click it checks where the pointer is, and that the screen and the text are still as they were read. If not,
it clicks nothing. Some buttons on an iPad hide the pointer: there it checks the pointer beside the button, makes one
short move and checks that it has gone from sight. It also refuses when the phone on USB is not the one the
Bluetooth keyboard is connected to. On an iPhone the pointer needs AssistiveTouch: it is switched on for steps that use
the keyboard or pointer, and put back at the end.
"""
import argparse
import asyncio
import contextlib
import dataclasses
import datetime
import io
import json
import os
import re
import signal
import sys

from PIL import Image

import remote
import screen

SETTINGS = 'com.apple.Preferences'
TAP_WAIT_S, TAPIF_WAIT_S, TEXT_WAIT_S, SLEEP_S = 10.0, 3.0, 30.0, 1.0
READY_S = 10
LOOK_AGAIN_S = 0.5
APP_SETTLE_S, MOVE_SETTLE_S, WIGGLE_SETTLE_S, CLICK_SETTLE_S = 0.8, 0.55, 0.35, 0.5
STILL_GAP_S, STILL_TRIES = 0.3, 10       # an app slides in: wait for two pictures alike
# The pointer. Positions are picture pixels, moves are the mouse's counts.
COUNTS_PER_PIXEL = 0.45                  # to start with: stops short (measured 0.47 to 0.63 on an iPhone and an iPad)
COUNTS_PER_PIXEL_RANGE = 0.1, 3.0
WIGGLE_COUNTS = 40                       # far enough that the pointer's two places don't touch
LEARN_FROM = 0.04                        # of the width: a move this long shows how far the pointer goes
ON_TARGET = 0.01                         # of the width
AIM_TRIES, TAP_TRIES = 10, 2
BESIDE = 0.08                            # of the width: a little aside, to see a pointer that a button hides
SHORT = 0.1                              # of the width: a move so short that it lands where it should
SIDES = (0, 1), (1, 0), (0, -1), (0, -1), (-1, 0), (-1, 0), (0, 1), (0, 1)  # once around the place
CALIBRATE_FROM, CALIBRATE_TO = (0.4, 0.4), (0.6, 0.6)
# Places, as fractions of the screen
IPAD_SHAPE = 0.6                         # short/long side from which it is an iPad (an iPhone: 0.46 to 0.56)
ICON_ABOVE_IPAD, ICON_ABOVE_IPHONE = 0.064, 0.10  # of the width, from the text up to the icon (iPhone: not measured)
BACK_BUTTONS_IPHONE = ((0.095, 0.088),)
BACK_BUTTONS_IPAD = ((0.451, 0.050), (0.045, 0.050))  # beside the list on the left as in Settings, or without a list
BACK_BUTTON_HALF = 0.018                 # of the width
BACK_AREA = 0.18, 0.047, 0.14            # an iPhone's back button with a text: how far right, from and to which height
BACK_TIMES = 5
MIDDLE, SWIPE_LOW, SWIPE_HIGH = 0.5, 0.28, 0.72
SWIPES = {'up': ((MIDDLE, SWIPE_HIGH), (MIDDLE, SWIPE_LOW)), 'down': ((MIDDLE, SWIPE_LOW), (MIDDLE, SWIPE_HIGH)),
          'left': ((SWIPE_HIGH, MIDDLE), (SWIPE_LOW, MIDDLE)), 'right': ((SWIPE_LOW, MIDDLE), (SWIPE_HIGH, MIDDLE))}
SWIPE_HOLD_S = 0.25
HOME_KEY = 'consumer 40 100'
NEEDS_ARGUMENT = ('tap', 'tapx', 'tapif', 'icon', 'wait', 'click', 'swipe', 'type', 'key', 'labelsmatch')
NO_ARGUMENT = ('back1', 'back', 'home', 'labels', 'calibrate', 'rest')
NEEDS_KEYBOARD = 'tap', 'tapx', 'tapif', 'icon', 'click', 'back1', 'back', 'swipe', 'type', 'key', 'home', 'calibrate'
VERBS = NEEDS_ARGUMENT + NO_ARGUMENT + ('app', 'fresh', 'screenshot', 'sleep')
PRIVATE_DIR, PRIVATE_FILE = 0o700, 0o600


class StepError(Exception):
    pass


def parse_steps(text):
    """[(verb, argument)], checked before anything runs."""
    steps = []
    for step in filter(None, (part.strip() for part in text.split(';'))):
        verb, _, argument = step.partition(':')
        verb, argument = verb.strip().lower(), argument.strip()
        if verb not in VERBS:
            raise StepError(f'unknown step: {verb}')
        if verb in NEEDS_ARGUMENT and not argument:
            raise StepError(f'{verb} needs something after the colon')
        if verb in NO_ARGUMENT and argument:
            raise StepError(f'{verb} takes nothing after it')
        if verb == 'swipe' and argument.lower() not in SWIPES:
            raise StepError(f'swipe:{"|".join(SWIPES)}')
        if verb == 'click':
            parse_place(argument)
        steps.append((verb, argument))
    if not steps:
        raise StepError('no steps')
    return steps


def parse_place(argument):
    try:
        x, y = (float(part) for part in argument.split(','))
    except ValueError:
        raise StepError('click:X,Y') from None
    if x < 0 or y < 0:
        raise StepError('click: a place on the screen is not below 0')
    return x, y


def split_wait(argument, seconds):
    """'Bluetooth@15' is the text and how long to wait for it."""
    text, at, wait = argument.rpartition('@')
    if at:
        with contextlib.suppress(ValueError):
            return text.strip(), float(wait)
    return argument, seconds


def is_ipad(picture):
    return min(picture.size) / max(picture.size) >= IPAD_SHAPE


def split_number(wanted):
    """'General#2' is the second place from the top that reads General."""
    match = re.fullmatch(r'(.+)#([1-9])', wanted.strip())
    return (match.group(1).strip(), int(match.group(2))) if match else (wanted.strip(), 1)


@dataclasses.dataclass
class Scale:
    """The mouse counts for one picture pixel, across and down."""
    x: float = COUNTS_PER_PIXEL
    y: float = COUNTS_PER_PIXEL

    @classmethod
    def load(cls, path):
        try:
            with open(path, encoding='utf-8') as handle:
                saved = json.load(handle)
            scale = cls(float(saved['x']), float(saved['y']))
        except (OSError, ValueError, KeyError, TypeError):
            return cls()
        low, high = COUNTS_PER_PIXEL_RANGE
        return scale if low <= scale.x <= high and low <= scale.y <= high else cls()

    def save(self, path):
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, PRIVATE_FILE), 'w', encoding='utf-8') as handle:
            json.dump(dataclasses.asdict(self), handle)

    def learn(self, counts, pixels, least):
        """From a move of so many counts that went so many pixels; short moves say little."""
        low, high = COUNTS_PER_PIXEL_RANGE
        for axis, count, went in zip('xy', counts, pixels):
            if abs(went) >= least and low <= count / went <= high:
                setattr(self, axis, count / went)


class Driver:
    """Runs steps on one phone. `phone` gives pictures and starts apps, `keyboard` sends commands to hid_remote.py."""

    def __init__(self, phone, keyboard, out_dir, scale_path, rest_app=None, language=None,
                 read=screen.read_texts, sleep=asyncio.sleep, log=remote.log):
        self.phone, self.keyboard = phone, keyboard
        self.out_dir, self.scale_path, self.rest_app, self.language = out_dir, scale_path, rest_app, language
        self.read, self.sleep, self.log = read, sleep, log
        self.scale = Scale.load(scale_path)
        self.pictures = 0

    # --- looking ---

    async def still_picture(self):
        """A picture of a screen that has stopped moving (or the last one, if it never does: a video)."""
        picture = await self.phone.picture()
        for _ in range(STILL_TRIES):
            await self.sleep(STILL_GAP_S)
            last, picture = picture, await self.phone.picture()
            if screen.same_screen(last, picture):
                break
        return picture

    async def look_for(self, wanted, seconds, whole_only=False):
        """(text, picture) once one of the wanted texts is on the screen, or (None, picture) after `seconds`."""
        end = asyncio.get_running_loop().time() + seconds
        while True:
            picture = await self.still_picture()
            texts = self.read(picture, self.language)
            for choice in wanted.split('|'):
                choice, number = split_number(choice)
                found = screen.find_text(texts, choice, whole_only)
                if len(found) >= number:
                    if len(found) > 1:
                        self.log(f'{len(found)} places read "{choice}": taking number {number} from the top')
                    return found[number - 1], picture
            if asyncio.get_running_loop().time() >= end:
                return None, picture
            await self.sleep(LOOK_AGAIN_S)

    # --- the pointer ---

    async def find_pointer(self, near=None):
        """(pointer, later): moves the pointer a little and back, and looks what moved. The pointer is a screen.Dot, or
        None if it isn't seen; `later` is the last two pictures with the pointer in each, for screen.same_place."""
        before = await self.phone.picture()
        counts = -WIGGLE_COUNTS if near and near[0] > before.width / 2 else WIGGLE_COUNTS  # towards the middle
        shift = counts / self.scale.x
        self.keyboard.send(f'move {counts} 0')
        await self.sleep(WIGGLE_SETTLE_S)
        moved = await self.phone.picture()
        self.keyboard.send(f'move {-counts} 0')
        await self.sleep(WIGGLE_SETTLE_S)
        back = await self.phone.picture()
        grey = (picture.convert('L') for picture in (before, moved, back))
        pointer, away = screen.find_pointer(*grey, shift, near, BESIDE * before.width)
        return pointer, [(moved, away), (back, pointer)]

    def counts(self, pixels):
        return round(pixels[0] * self.scale.x), round(pixels[1] * self.scale.y)

    async def move(self, pixels):
        """Across, then down: a move in one direction goes the same way every time, a diagonal one does not."""
        counts = self.counts(pixels)
        for line, count in ((f'move {counts[0]} 0', counts[0]), (f'move 0 {counts[1]}', counts[1])):
            if count:
                self.keyboard.send(line)
        await self.sleep(MOVE_SETTLE_S)
        return counts

    async def aim(self, target):
        """Puts the pointer on target; returns `later` from find_pointer. Raises if it isn't sure that it is there.

        It looks where the pointer is, moves it, learns from that how far it goes, and looks again. Where the pointer
        can't be seen (iPadOS makes icons grow around it and some buttons swallow it) it is moved a little aside until
        it shows. Unseen on the target is fine only on an iPad, after one short move from a place where it was seen.
        """
        pointer, later = await self.find_pointer()
        width = later[-1][0].width
        step = BESIDE * width
        if pointer and later[0][1]:  # the small move of find_pointer is a first measure
            self.scale.learn((WIGGLE_COUNTS,) * 2, (abs(later[0][1].x - pointer.x),) * 2, 1)
        seen, counts, sides = pointer, (0, 0), 0  # where it was seen last, and the counts it was moved since
        for _ in range(AIM_TRIES):
            if pointer:
                if pointer.distance(target) <= ON_TARGET * width:
                    return later
                way = target[0] - pointer.x, target[1] - pointer.y
                short = pointer.distance(target) <= SHORT * width and is_ipad(later[-1][0])
            else:
                way, short = tuple(step * w for w in SIDES[sides % len(SIDES)]), False
                sides += 1
            counts = tuple(map(sum, zip(counts, await self.move(way))))
            pointer, later = await self.find_pointer(target)
            if pointer:
                if seen:
                    self.scale.learn(counts, (pointer.x - seen.x, pointer.y - seen.y), LEARN_FROM * width)
                seen, counts = pointer, (0, 0)
            elif short:
                return later
        if not seen:
            raise StepError("can't see the pointer (AssistiveTouch off, or an alert is open): nothing clicked")
        raise StepError('the pointer does not get onto the target: nothing clicked')

    async def click(self, target, seen, area=None):
        """Clicks target if the screen, and the text in `area`, are still as in the picture `seen`; False if not."""
        later = await self.aim(target)
        if not screen.same_screen(seen, later[-1][0]) or area and not screen.same_place(seen, area, later):
            return False
        self.keyboard.send('click')
        await self.sleep(CLICK_SETTLE_S)
        return True

    # --- steps ---

    async def tap(self, argument, seconds, whole_only=False, must=True, icon=False):
        wanted, seconds = split_wait(argument, seconds)
        for _ in range(TAP_TRIES):
            text, picture = await self.look_for(wanted, seconds, whole_only)
            if text is None:
                if must:
                    raise StepError(f'no "{wanted}" after {seconds:g} s')
                return
            self.log(f'"{text.text}" at {text.center[0]:.0f},{text.center[1]:.0f}')
            x, y = text.center
            if icon:
                y -= picture.width * (ICON_ABOVE_IPAD if is_ipad(picture) else ICON_ABOVE_IPHONE)
            if await self.click((x, y), picture, text.area):
                return
            self.log('the screen changed before the click: looking again')
        raise StepError('the screen keeps changing: nothing clicked')

    async def click_at(self, x, y):
        picture = await self.still_picture()
        target = x * picture.width if x <= 1 else x, y * picture.height if y <= 1 else y
        if target[0] > picture.width or target[1] > picture.height:
            raise StepError(f'the screen is only {picture.width} x {picture.height}')
        if not await self.click(target, picture):
            raise StepError('the screen changed: nothing clicked')

    async def back(self, times):
        picture = None
        for turn in range(times):
            last, picture = picture, await self.still_picture()
            if last and screen.same_screen(last, picture):
                return  # the last click changed nothing: that was no way back
            width, height = picture.size
            right, top, bottom = BACK_AREA[0] * width, BACK_AREA[1] * height, BACK_AREA[2] * height
            ipad = is_ipad(picture)
            texts = [] if ipad else [t for t in self.read(picture, self.language)
                                     if t.center[0] <= right and top <= t.center[1] <= bottom]
            places = [(x * width, y * height) for x, y in (BACK_BUTTONS_IPAD if ipad else BACK_BUTTONS_IPHONE)]
            places = [p for p in places if screen.has_symbol(picture, p, BACK_BUTTON_HALF * width)]
            if not texts and not places:
                if turn:
                    return
                raise StepError('no back button found: nothing clicked')
            place, area = (texts[0].center, texts[0].area) if texts else (places[0], None)
            if not await self.click(place, picture, area):
                raise StepError('the screen changed: nothing clicked')

    async def swipe(self, way):
        picture = await self.phone.picture()
        start, end = (tuple(f * size for f, size in zip(place, picture.size)) for place in SWIPES[way])
        await self.aim(start)
        try:
            self.keyboard.send('press')
            await self.move((end[0] - start[0], end[1] - start[1]))
            await self.sleep(SWIPE_HOLD_S)
        finally:
            self.keyboard.release()
        await self.sleep(MOVE_SETTLE_S)

    async def calibrate(self):
        size = (await self.phone.picture()).size
        for place in (CALIBRATE_FROM, CALIBRATE_TO, CALIBRATE_FROM):
            await self.aim((place[0] * size[0], place[1] * size[1]))
        self.scale.save(self.scale_path)
        self.log(f'one pixel is {self.scale.x:.3f} counts across and {self.scale.y:.3f} down')

    async def save_picture(self, name):
        self.pictures += 1
        name = ''.join(c if c.isalnum() or c in '-_' else '_' for c in name or 'screen')
        os.makedirs(self.out_dir, PRIVATE_DIR, exist_ok=True)
        path = os.path.join(self.out_dir, f'{self.pictures:02d}_{name}.png')
        png = io.BytesIO()
        (await self.phone.picture()).save(png, 'PNG')
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, PRIVATE_FILE), 'wb') as handle:
            handle.write(png.getvalue())
        self.log(f'picture: {path}')

    async def print_texts(self, part=''):
        for text in self.read(await self.still_picture(), self.language):
            if screen.plain(part) in screen.plain(text.text):
                self.log(f'"{text.text}" at {text.center[0]:.0f},{text.center[1]:.0f}, '
                         f'{text.width} x {text.height}, {text.confidence:.0f}% sure')

    async def rest(self):
        if not self.rest_app:
            raise StepError('rest needs --rest BUNDLE')
        await self.phone.launch(self.rest_app, fresh=False)

    async def step(self, verb, argument):
        if verb in ('app', 'fresh'):
            await self.phone.launch(argument or SETTINGS, fresh=verb == 'fresh')
            await self.sleep(APP_SETTLE_S)
        elif verb in ('tap', 'tapx'):
            await self.tap(argument, TAP_WAIT_S, whole_only=verb == 'tapx')
        elif verb == 'icon':
            await self.tap(argument, TAP_WAIT_S, whole_only=True, icon=True)
        elif verb == 'tapif':
            await self.tap(argument, TAPIF_WAIT_S, must=False)
        elif verb == 'wait':
            wanted, seconds = split_wait(argument, TEXT_WAIT_S)
            if (await self.look_for(wanted, seconds))[0] is None:
                raise StepError(f'no "{wanted}" after {seconds:g} s')
        elif verb == 'click':
            await self.click_at(*parse_place(argument))
        elif verb in ('back1', 'back'):
            await self.back(1 if verb == 'back1' else BACK_TIMES)
        elif verb == 'swipe':
            await self.swipe(argument.lower())
        elif verb in ('type', 'key'):
            self.keyboard.send(f'{verb} {argument}')
        elif verb == 'home':
            self.keyboard.send(HOME_KEY)
            await self.sleep(APP_SETTLE_S)
        elif verb == 'labels':
            await self.print_texts()
        elif verb == 'labelsmatch':
            await self.print_texts(argument)
        elif verb == 'screenshot':
            await self.save_picture(argument)
        elif verb == 'calibrate':
            await self.calibrate()
        elif verb == 'rest':
            await self.rest()
        elif verb == 'sleep':
            await self.sleep(float(argument or SLEEP_S))

    async def run(self, steps):
        """The exit code: 0 if all steps worked."""
        for verb, argument in steps:
            shown = f'type:<{len(argument)} chars>' if verb == 'type' else ':'.join(filter(None, (verb, argument)))
            try:
                await self.step(verb, argument)
            except (StepError, screen.ScreenError, remote.RemoteError) as error:
                self.log(f'{shown}: FAIL {error}')
                return remote.EXIT_FAILED
            self.log(f'{shown}: ok')
        if self.rest_app:
            await self.rest()
        return remote.EXIT_OK


class Keyboard:
    """Sends commands to hid_remote.py, but only while the phone with this Bluetooth address gets them."""

    def __init__(self, client, address):
        self.client, self.address = client, address.upper()

    def send(self, line):
        target = remote.target_of(self.client.must('status'))
        if not target or target.partition('/')[0].upper() != self.address:
            raise StepError('the phone on USB is not the one the Bluetooth keyboard is connected to: nothing sent')
        self.client.must(line)

    def release(self):
        """Lets the pointer's button go, whichever phone is connected: it must never stay down."""
        self.client.must('release')


class UsbPhone:
    """Pictures and app starts over USB, on one open connection."""

    def __init__(self, screenshots, processes):
        self.screenshots, self.processes = screenshots, processes

    async def picture(self):
        return Image.open(io.BytesIO(await self.screenshots.get_screenshot())).convert('RGB')

    async def launch(self, bundle, fresh):
        await self.processes.launch(bundle_id=bundle, kill_existing=fresh)


async def run(args, steps):
    # pylint: disable=import-outside-toplevel  # installed separately
    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.remote.userspace_tunnel import establish_userspace_rsd
    from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
    from pymobiledevice3.services.dvt.instruments.process_control import ProcessControl
    from pymobiledevice3.services.dvt.instruments.screenshot import Screenshot

    needs_keyboard = any(verb in NEEDS_KEYBOARD for verb, _ in steps)
    async with await create_using_usbmux(serial=args.udid, autopair=False) as lockdown:
        if lockdown.all_values.get('PasswordProtected') is not False:
            raise StepError('the phone is locked: unlock it first')
        assistive = keyboard = None
        if needs_keyboard:
            client = remote.Remote(*remote.read_control(os.path.expanduser(args.state_dir)))
            client.wait_ready(READY_S)
            keyboard = Keyboard(client, lockdown.all_values.get('BluetoothAddress') or 'unknown')
            assistive = await lockdown.get_assistive_touch()
            if not assistive:
                await lockdown.set_assistive_touch(True)
    try:
        async with await establish_userspace_rsd(serial=args.udid) as rsd:
            async with DvtProvider(rsd) as dvt, Screenshot(dvt) as screenshots, ProcessControl(dvt) as processes:
                scale_path = os.path.join(os.path.expanduser(args.state_dir), f'pointer-{args.udid}.json')
                return await Driver(UsbPhone(screenshots, processes), keyboard, args.out_dir, scale_path, args.rest,
                                    args.language).run(steps)
    finally:
        if needs_keyboard and not assistive and not args.keep_assistive:
            try:
                async with await create_using_usbmux(serial=args.udid, autopair=False) as lockdown:
                    await lockdown.set_assistive_touch(False)
            except Exception:  # pylint: disable=broad-except  # unplugged
                remote.log('AssistiveTouch is still on: could not reach the phone to switch it off again')


async def run_until_stopped(args, steps):
    """run(), which also tidies up when the program is stopped with SIGTERM."""
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, asyncio.current_task().cancel)
    return await run(args, steps)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('steps')
    parser.add_argument('--udid', required=True)
    parser.add_argument('--state-dir', default=remote.default_state_dir())
    parser.add_argument('--out-dir', default=f'drive-{datetime.datetime.now():%Y%m%d-%H%M%S}', help='for screenshots')
    parser.add_argument('--rest', metavar='BUNDLE', help='an app to leave on the screen at the end')
    parser.add_argument('--language', help="Tesseract's language, e.g. swe or eng+swe (default: eng)")
    parser.add_argument('--keep-assistive', action='store_true', help='leave AssistiveTouch on')
    args = parser.parse_args(argv)
    try:
        steps = parse_steps(args.steps)
    except StepError as error:
        print(f'err {error}', file=sys.stderr)
        return remote.EXIT_USAGE
    try:
        return asyncio.run(run_until_stopped(args, steps))
    except asyncio.CancelledError:
        print('err stopped', file=sys.stderr)
    except ImportError as error:
        print(f'err {error.name} is not installed: pip install pymobiledevice3 pillow', file=sys.stderr)
    except Exception as error:  # pylint: disable=broad-except  # USB: not plugged in, not trusted, unplugged meanwhile
        print(f'err {error or type(error).__name__}', file=sys.stderr)
    return remote.EXIT_FAILED


if __name__ == '__main__':
    sys.exit(main())
