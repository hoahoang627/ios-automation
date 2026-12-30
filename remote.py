#!/usr/bin/env python3
"""Drive hid_remote.py's keyboard and mouse: send commands, lock, unlock and look at an iPhone or iPad.

Usage:
  remote.py [--state-dir DIR] status
  remote.py send COMMAND...                          one control command, e.g. `send key enter`
  remote.py wait-ready [--seconds 30] [--target ADDR]
  remote.py lock [--udid UDID] [--target ADDR]
  remote.py unlock --secret NAME (--udid UDID | --assume-locked) [--target ADDR]
  remote.py type-pin --secret NAME [--target ADDR]   into a passcode prompt that is already open
  remote.py screenshot --udid UDID [FILE]            a PNG of the screen, over USB; needs no running hid_remote.py
--target: nothing is sent unless that phone (its address as `status` prints it) is the one that gets the keys.

The secret is a file in STATE/secrets/ (chmod 600) that holds the passcode; hid_remote.py reads it, so the passcode
never passes through this program. It goes to the phone that was ready at the start and to no other. With --udid the
phone's lock state is read over USB with pymobiledevice3 (if it is installed): unlock looks at the start and again right
before typing, and types nothing into an unlocked phone. Both commands check the result. Without a way to read the lock
state, unlock types only with --assume-locked: on an unlocked phone the passcode would land in whatever app is open.
type-pin can't check that a prompt is open: look first.

screenshot runs pymobiledevice3 (installed separately). The phone must trust the computer and have Developer Mode on.
The picture can show private things, so only you can read the file; an older file of that name is replaced.

Exit status: 0 when every command was answered `ok` (and, with --udid, the phone reached the wanted state).
"""
import argparse
import asyncio
import dataclasses
import datetime
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time

CONTROL_HOST = '127.0.0.1'
APP_DIR_NAME = 'bumble-ios-remote'
CONTROL_FILE = 'control.json'  # hid_remote.py writes its port and token there at each start
AUTH_VERB = 'auth'
OK, ERR = 'ok', 'err'
NO_TARGET = 'none'
REPLY_TIMEOUT_S = 60  # the longest command is typefile: 0.36 s a character
LOCKED, UNLOCKED = 'locked', 'unlocked'
SCREENSHOT_COMMAND = ('pymobiledevice3', 'developer', 'dvt', 'screenshot', '--userspace', '--udid')
SCREENSHOT_TIMEOUT_S = 60
SCREENSHOT_NAME = 'screen-%Y%m%d-%H%M%S.png'
PNG_SIGNATURE = b'\x89PNG\r\n\x1a\n'
ERROR_MARK = ' ERROR '  # pymobiledevice3 prints its reason after this, then a line of general advice
PRIVATE_UMASK = 0o077  # files others can't read
LOCK_READ_TIMEOUT_S = 5  # reading it over USB takes about 0.3 s
MIN_SUBSCRIPTIONS = 3  # an iPhone subscribes to the mouse, keyboard and consumer reports before keys arrive
EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2
HOME = 'consumer 40 100'    # Menu, which iOS takes as Home over Bluetooth
POWER = 'consumer 30 500'   # Power, held half a second: locks the screen
CLEAR_KEY = 'key backspace'
CLEAR_KEYS = 8              # clear digits a dropped key or an earlier try left in the passcode field


@dataclasses.dataclass
class Timing:
    """Waits measured on iPhones and an iPad (iOS 27); tests set them to zero."""
    wake_gap_s: float = 1.0          # between the two Home presses
    passcode_screen_s: float = 3.3   # until the passcode screen is up (Face ID gives up after about 2.5 s)
    clear_gap_s: float = 0.2         # between the clearing backspaces: an older iPad dropped faster keys
    clear_settle_s: float = 0.5
    lock_settle_s: float = 2.0       # before reading the lock state after Power
    check_gap_s: float = 2.5         # between lock state reads after the passcode
    check_tries: int = 5
    ready_poll_s: float = 1.0


class RemoteError(Exception):
    pass


def log(msg):
    now = datetime.datetime.now(datetime.timezone.utc)
    print(f'{now:%Y-%m-%d %H:%M:%S.%f}'[:-3] + f' UTC {msg}', flush=True)


def default_state_dir():
    return os.path.join(os.path.expanduser('~'), '.config', APP_DIR_NAME)


def read_control(state_dir):
    """The running device's port and token."""
    path = os.path.join(state_dir, CONTROL_FILE)
    try:
        with open(path, encoding='utf-8') as handle:
            control = json.load(handle)
        return control['port'], control['token']
    except (OSError, ValueError, KeyError) as error:
        raise RemoteError(f'cannot read {path} ({type(error).__name__}): is hid_remote.py running?') from error


def target_of(status):
    match = re.search(r'\btarget=(\S+)', status)
    return match.group(1) if match and match.group(1) != NO_TARGET else None


def is_ready(status, want_target=None):
    """True when the device's target phone is connected, encrypted and subscribed to the reports.

    Another bonded phone nearby may connect first; with want_target only that phone counts.
    """
    target = target_of(status)
    if not status.startswith(OK) or not target or (want_target and target != want_target):
        return False
    peer = re.search(re.escape(target) + r' enc=1 subscribed=(\d+)', status)
    return bool(peer) and int(peer.group(1)) >= MIN_SUBSCRIPTIONS


def usb_lock_state(udid):
    """locked or unlocked from the phone's lockdown service over USB (pymobiledevice3), else None."""
    try:
        from pymobiledevice3.lockdown import create_using_usbmux  # pylint: disable=import-outside-toplevel
    except ImportError:
        log('lock state unknown: pymobiledevice3 is not installed')
        return None

    async def read():
        async with await create_using_usbmux(serial=udid, autopair=False) as lockdown:
            return LOCKED if lockdown.all_values.get('PasswordProtected') else UNLOCKED

    try:
        return asyncio.run(asyncio.wait_for(read(), LOCK_READ_TIMEOUT_S))
    except Exception as error:  # pylint: disable=broad-except  # not plugged in, not trusted, another version
        log(f'lock state unknown: {type(error).__name__}')
        return None


def reason(output):
    """Why pymobiledevice3 failed: its last ERROR line without the time and computer name, else its last line."""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    errors = [line.split(ERROR_MARK, 1)[1] for line in lines if ERROR_MARK in line]
    return (errors or lines or ['pymobiledevice3 said nothing'])[-1]


def take_screenshot(udid, path):
    """Saves the phone's screen as a PNG, with pymobiledevice3 over USB; in a folder it is named by the time."""
    if path is None or os.path.isdir(path):
        path = os.path.join(path or '', datetime.datetime.now().strftime(SCREENSHOT_NAME))
    # Made in a private folder beside its place, then renamed: never half a picture there, and an old one is not
    # taken for the new one.
    with tempfile.TemporaryDirectory(prefix=f'.{APP_DIR_NAME}-', dir=os.path.dirname(os.path.abspath(path))) as folder:
        picture = os.path.join(folder, 'screen.png')
        command = [sys.executable, '-m', *SCREENSHOT_COMMAND, udid, picture]
        try:
            done = subprocess.run(command, capture_output=True, text=True, errors='replace', check=False,
                                  stdin=subprocess.DEVNULL, timeout=SCREENSHOT_TIMEOUT_S, umask=PRIVATE_UMASK)
        except subprocess.TimeoutExpired as error:
            raise RemoteError(f'no picture after {SCREENSHOT_TIMEOUT_S} s') from error
        try:
            with open(picture, 'rb') as handle:
                is_png = handle.read(len(PNG_SIGNATURE)) == PNG_SIGNATURE
        except FileNotFoundError:
            is_png = False
        if done.returncode or not is_png:
            raise RemoteError(f'no picture: {reason(done.stderr)}')
        os.replace(picture, path)
    return path


class Remote:
    def __init__(self, port, token, timing=None, lock_state=None, sleep=time.sleep):
        self.port, self.token = port, token
        self.timing = timing or Timing()
        self.lock_state = lock_state or (lambda _udid: None)
        self.sleep = sleep

    def send(self, line):
        """One command on its own connection; returns the reply line."""
        if '\n' in line or '\r' in line:
            raise RemoteError('a command is one line')
        with socket.create_connection((CONTROL_HOST, self.port), timeout=REPLY_TIMEOUT_S) as conn:
            stream = conn.makefile('rw', encoding='utf-8', newline='\n')
            stream.write(f'{AUTH_VERB} {self.token}\n')
            stream.flush()
            if stream.readline().strip() != OK:
                raise RemoteError('the device refused the control token')
            stream.write(line + '\n')
            stream.flush()
            return stream.readline().strip() or f'{ERR} no reply'

    def must(self, line):
        reply = self.send(line)
        if not reply.startswith(OK):
            raise RemoteError(f'{line.split()[0]}: {reply}')
        return reply

    def wait_ready(self, seconds, want_target=None):
        deadline = time.monotonic() + seconds
        while True:
            status = self.send('status')
            if is_ready(status, want_target):
                return status
            if time.monotonic() >= deadline:
                raise RemoteError(f'the phone is not connected and subscribed: {status}')
            self.sleep(self.timing.ready_poll_s)

    def clear_entry(self):
        for _ in range(CLEAR_KEYS):
            self.must(CLEAR_KEY)
            self.sleep(self.timing.clear_gap_s)
        self.sleep(self.timing.clear_settle_s)

    def lock(self, udid=None, ready_s=0, target=None):
        if udid and self.lock_state(udid) == LOCKED:
            log('already locked')
            return EXIT_OK
        self.wait_ready(ready_s, target)
        self.must(POWER)
        if not udid:
            log('Power sent (lock state not checked: no --udid)')
            return EXIT_OK
        self.sleep(self.timing.lock_settle_s)
        state = self.lock_state(udid)
        log(f'lock state: {state}')
        return EXIT_OK if state == LOCKED else EXIT_FAILED

    def unlock(self, secret, udid=None, assume_locked=False, ready_s=0, target=None):
        state = self.lock_state(udid) if udid else None
        if state == UNLOCKED:
            log('already unlocked')
            return EXIT_OK
        if state is None and not assume_locked:
            log('the lock state is unknown: give --udid (pymobiledevice3, USB) or --assume-locked; nothing typed')
            return EXIT_USAGE
        phone = target_of(self.wait_ready(ready_s, target))
        log('wake, open the passcode screen, clear it, type the secret (one try)')
        self.must(HOME)
        self.sleep(self.timing.wake_gap_s)
        self.must(HOME)
        self.sleep(self.timing.passcode_screen_s)
        self.clear_entry()
        if udid:
            state = self.lock_state(udid)  # Face ID or a hand may have opened it since
            if state != LOCKED:
                log(f'lock state now: {state}; nothing typed')
                return EXIT_OK if state == UNLOCKED else EXIT_FAILED
        self.must(f'typefile {secret} {phone}')
        if not udid:
            log('typed (lock state not checked: no --udid)')
            return EXIT_OK
        for _ in range(self.timing.check_tries):
            self.sleep(self.timing.check_gap_s)
            state = self.lock_state(udid)
            if state == UNLOCKED:
                break
        log(f'lock state: {state}')
        return EXIT_OK if state == UNLOCKED else EXIT_FAILED

    def type_pin(self, secret, ready_s=0, target=None):
        phone = target_of(self.wait_ready(ready_s, target))
        self.clear_entry()
        self.must(f'typefile {secret} {phone}')
        return EXIT_OK


READY_DEFAULT_S = 30


def parse(argv):
    parser = argparse.ArgumentParser(description=__doc__.split('\n', 1)[0])
    parser.add_argument('--state-dir', default=default_state_dir())
    sub = parser.add_subparsers(dest='cmd', required=True)
    sub.add_parser('status')
    send = sub.add_parser('send')
    send.add_argument('command', nargs='+')
    ready = sub.add_parser('wait-ready')
    ready.add_argument('--seconds', type=float, default=READY_DEFAULT_S)
    ready.add_argument('--target')
    lock = sub.add_parser('lock')
    lock.add_argument('--udid')
    unlock = sub.add_parser('unlock')
    unlock.add_argument('--secret', required=True)
    how = unlock.add_mutually_exclusive_group(required=True)
    how.add_argument('--udid')
    how.add_argument('--assume-locked', action='store_true')
    pin = sub.add_parser('type-pin')
    pin.add_argument('--secret', required=True)
    screenshot = sub.add_parser('screenshot')
    screenshot.add_argument('--udid', required=True)
    screenshot.add_argument('file', nargs='?', help='or a folder; default: a name with the time, here')
    for each in (lock, unlock, pin):
        each.add_argument('--target', help='only when this phone gets the keys')
        each.add_argument('--ready-seconds', type=float, default=READY_DEFAULT_S,
                          help='wait this long for the phone to connect first')
    return parser.parse_args(argv)


def main(argv=None, remote_factory=Remote):
    args = parse(argv)
    try:
        if args.cmd == 'screenshot':
            print(take_screenshot(args.udid, args.file))
            return EXIT_OK
        remote = remote_factory(*read_control(os.path.expanduser(args.state_dir)), lock_state=usb_lock_state)
        if args.cmd in ('status', 'send'):
            reply = remote.send('status' if args.cmd == 'status' else ' '.join(args.command))
            print(reply)
            return EXIT_OK if reply.startswith(OK) else EXIT_FAILED
        if args.cmd == 'wait-ready':
            print(remote.wait_ready(args.seconds, args.target))
            return EXIT_OK
        if args.cmd == 'lock':
            return remote.lock(args.udid, args.ready_seconds, args.target)
        if args.cmd == 'unlock':
            return remote.unlock(args.secret, args.udid, args.assume_locked, args.ready_seconds, args.target)
        return remote.type_pin(args.secret, args.ready_seconds, args.target)
    except (RemoteError, OSError) as error:
        print(f'{ERR} {error}', file=sys.stderr)
        return EXIT_FAILED


if __name__ == '__main__':
    sys.exit(main())
