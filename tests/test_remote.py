"""Unit tests of remote.py against a fake control port: no Bluetooth, no phone."""
import contextlib
import io
import json
import os
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import remote  # noqa: E402  pylint: disable=wrong-import-position

TOKEN = 'test-token'
WRONG_TOKEN = 'another-token'
SECRET = 'my-phone'
UDID = '00000000-0000000000000000'
PHONE, OTHER_PHONE = 'F5:00:00:00:00:02', 'F5:00:00:00:00:03'
READY_STATUS = f'ok target={PHONE} bonds=1 peers=[{PHONE} enc=1 subscribed=3]'
NOT_READY_STATUS = 'ok target=none bonds=0 peers=[]'
ERR_REPLY = 'err no bonded peer on an encrypted link'
NO_WAITS = remote.Timing(0, 0, 0, 0, 0, 0, 2, 0)
UNLOCK_KEYS = [remote.HOME, remote.HOME] + [remote.CLEAR_KEY] * remote.CLEAR_KEYS + [f'typefile {SECRET} {PHONE}']
# the waits measured on real phones, in order; written out here so a changed default is noticed
WAKE_S, PASSCODE_SCREEN_S, CLEAR_GAP_S, CLEAR_SETTLE_S, CHECK_S, BACKSPACES = 1.0, 3.3, 0.2, 0.5, 2.5, 8
UNLOCK_WAITS = [WAKE_S, PASSCODE_SCREEN_S] + [CLEAR_GAP_S] * BACKSPACES + [CLEAR_SETTLE_S, CHECK_S]


class FakeDevice:
    """hid_remote.py's control port: checks the token, records commands, answers as told."""

    def __init__(self, status=READY_STATUS, reply='ok'):
        self.commands = []
        fake = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                if self.rfile.readline().decode().strip() != f'auth {TOKEN}':
                    self.wfile.write(b'err auth\n')
                    return
                self.wfile.write(b'ok\n')
                for line in self.rfile:
                    text = line.decode().strip()
                    fake.commands.append(text)
                    self.wfile.write(((status if text == 'status' else reply) + '\n').encode())

        self.server = socketserver.ThreadingTCPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def keys(self):
        return [c for c in self.commands if c != 'status']

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class RemoteTest(unittest.TestCase):
    def device(self, **kwargs):
        fake = FakeDevice(**kwargs)
        self.addCleanup(fake.close)
        return fake

    def client(self, fake, token=TOKEN, lock_states=()):
        states = iter(lock_states)
        return remote.Remote(fake.port, token, timing=NO_WAITS, sleep=lambda _s: None,
                             lock_state=(lambda _udid: next(states)) if lock_states else None)

    def test_a_command_gets_its_reply(self):
        fake = self.device()
        self.assertEqual(self.client(fake).send('move 1 0'), 'ok')
        self.assertEqual(fake.commands, ['move 1 0'])

    def test_a_wrong_token_is_refused(self):
        fake = self.device()
        with self.assertRaises(remote.RemoteError):
            self.client(fake, token=WRONG_TOKEN).send('move 1 0')
        self.assertEqual(fake.commands, [])

    def test_a_command_is_one_line(self):
        fake = self.device()
        with self.assertRaises(remote.RemoteError):
            self.client(fake).send('type a\nkey enter')
        self.assertEqual(fake.commands, [])

    def test_the_passcode_goes_only_to_the_wanted_phone(self):
        fake = self.device()
        client = self.client(fake)
        for act in (lambda: client.unlock(SECRET, assume_locked=True, target=OTHER_PHONE),
                    lambda: client.type_pin(SECRET, target=OTHER_PHONE), lambda: client.lock(target=OTHER_PHONE)):
            with self.assertRaises(remote.RemoteError):
                act()
        self.assertEqual(fake.keys(), [])

    def test_lock_presses_power(self):
        fake = self.device()
        self.assertEqual(self.client(fake).lock(), remote.EXIT_OK)
        self.assertEqual(fake.keys(), [remote.POWER])

    def test_lock_fails_when_the_phone_stays_unlocked(self):
        fake = self.device()
        client = self.client(fake, lock_states=[remote.UNLOCKED, remote.UNLOCKED])
        self.assertEqual(client.lock(UDID), remote.EXIT_FAILED)

    def test_unlock_types_nothing_when_the_lock_state_is_unknown(self):
        fake = self.device()
        self.assertEqual(self.client(fake).unlock(SECRET), remote.EXIT_USAGE)
        self.assertEqual(self.client(fake, lock_states=[None]).unlock(SECRET, UDID), remote.EXIT_USAGE)
        self.assertEqual(fake.keys(), [])

    def test_unlock_types_nothing_when_already_unlocked(self):
        fake = self.device()
        self.assertEqual(self.client(fake, lock_states=[remote.UNLOCKED]).unlock(SECRET, UDID), remote.EXIT_OK)
        self.assertEqual(fake.keys(), [])

    def test_unlock_wakes_clears_then_types_once(self):
        fake = self.device()
        client = self.client(fake, lock_states=[remote.LOCKED, remote.LOCKED, remote.LOCKED, remote.UNLOCKED])
        self.assertEqual(client.unlock(SECRET, UDID), remote.EXIT_OK)
        self.assertEqual(fake.keys(), UNLOCK_KEYS)

    def test_unlock_waits_as_measured_on_real_phones(self):
        fake = self.device()
        waits, states = [], iter([remote.LOCKED, remote.LOCKED, remote.UNLOCKED])
        client = remote.Remote(fake.port, TOKEN, sleep=waits.append, lock_state=lambda _udid: next(states))
        self.assertEqual(client.unlock(SECRET, UDID), remote.EXIT_OK)
        self.assertEqual(waits, UNLOCK_WAITS)

    def test_no_passcode_when_the_phone_opens_by_itself_meanwhile(self):
        for state, status in ((remote.UNLOCKED, remote.EXIT_OK), (None, remote.EXIT_FAILED)):
            fake = self.device()
            self.assertEqual(self.client(fake, lock_states=[remote.LOCKED, state]).unlock(SECRET, UDID), status)
            self.assertEqual(fake.keys(), UNLOCK_KEYS[:-1])

    def test_unlock_fails_when_the_phone_stays_locked(self):
        fake = self.device()
        client = self.client(fake, lock_states=[remote.LOCKED] * (2 + NO_WAITS.check_tries))
        self.assertEqual(client.unlock(SECRET, UDID), remote.EXIT_FAILED)
        self.assertEqual(fake.keys(), UNLOCK_KEYS)  # one try, never a second

    def test_unlock_assume_locked_types_without_a_lock_state(self):
        fake = self.device()
        self.assertEqual(self.client(fake).unlock(SECRET, assume_locked=True), remote.EXIT_OK)
        self.assertEqual(fake.keys(), UNLOCK_KEYS)

    def test_an_error_reply_stops_the_unlock(self):
        fake = self.device(reply=ERR_REPLY)
        with self.assertRaises(remote.RemoteError):
            self.client(fake).unlock(SECRET, assume_locked=True)
        self.assertEqual(fake.keys(), [remote.HOME])

    def test_no_keys_until_the_phone_is_ready(self):
        fake = self.device(status=NOT_READY_STATUS)
        with self.assertRaises(remote.RemoteError):
            self.client(fake).unlock(SECRET, assume_locked=True)
        self.assertEqual(fake.keys(), [])

    def test_type_pin_clears_then_types(self):
        fake = self.device()
        self.assertEqual(self.client(fake).type_pin(SECRET), remote.EXIT_OK)
        self.assertEqual(fake.keys(), UNLOCK_KEYS[2:])


# A stand-in for pymobiledevice3's command line: writes what FAKE_PICTURE holds to the last argument.
FAKE_TOOL = '''import os, sys
if sys.argv[1:-1] != ['developer', 'dvt', 'screenshot', '--userspace', '--udid', os.environ['FAKE_UDID']]:
    sys.exit('wrong arguments')
if os.environ['FAKE_PICTURE']:
    open(sys.argv[-1], 'wb').write(bytes.fromhex(os.environ['FAKE_PICTURE']))
print('2026-01-01 00:00:00 my-computer tool[1] ERROR ' + os.environ['FAKE_ERROR'], file=sys.stderr)
print('2026-01-01 00:00:00 my-computer tool[1] INFO Run again with -v', file=sys.stderr)
sys.exit(int(os.environ['FAKE_EXIT']))
'''
PICTURE, NOT_A_PICTURE, OLD_FILE = remote.PNG_SIGNATURE + b'screen', b'<html>', b'an older picture'
TOOL_ERROR = 'Device not found'
GROUP_OTHER_BITS, OPEN_MODE = 0o077, 0o644
TIMED_NAME = r'^screen-\d{8}-\d{6}\.png$'


class ScreenshotTest(unittest.TestCase):
    def setUp(self):
        made = tempfile.TemporaryDirectory(prefix='bumble-ios-remote-test-')
        self.addCleanup(made.cleanup)
        self.folder = made.name
        self.file = os.path.join(self.folder, 'phone.png')

    def shoot(self, *file, picture=PICTURE, status=0):
        tool = os.path.join(self.folder, 'pymobiledevice3')
        os.makedirs(tool, exist_ok=True)
        with open(os.path.join(tool, '__main__.py'), 'w', encoding='utf-8') as handle:
            handle.write(FAKE_TOOL)
        env = {'PYTHONPATH': self.folder, 'FAKE_UDID': UDID, 'FAKE_PICTURE': picture.hex(), 'FAKE_ERROR': TOOL_ERROR,
               'FAKE_EXIT': str(status)}
        with mock.patch.dict(os.environ, env):
            return remote.main(['--state-dir', os.path.join(self.folder, 'none'), 'screenshot', '--udid', UDID, *file])

    def content(self):
        with open(self.file, 'rb') as handle:
            return handle.read()

    def test_the_picture_is_saved_and_private(self):
        self.assertEqual(self.shoot(self.file), remote.EXIT_OK)
        self.assertEqual(self.content(), PICTURE)
        self.assertEqual(os.stat(self.file).st_mode & GROUP_OTHER_BITS, 0)

    def test_a_failure_keeps_the_old_file_and_fails(self):
        with open(self.file, 'wb') as handle:
            handle.write(OLD_FILE)
        for case in ({'picture': b''}, {'picture': NOT_A_PICTURE}, {'status': 1}):
            with self.subTest(case=case):
                self.assertEqual(self.shoot(self.file, **case), remote.EXIT_FAILED)
                self.assertEqual(self.content(), OLD_FILE)

    def test_the_tools_own_reason_is_shown(self):
        with contextlib.redirect_stderr(io.StringIO()) as shown:
            self.shoot(self.file, picture=b'')
        self.assertEqual(shown.getvalue(), f'err no picture: {TOOL_ERROR}\n')
        self.assertEqual(remote.reason('one\ntwo\n\n'), 'two')
        self.assertIn('nothing', remote.reason(''))

    def test_without_a_name_the_file_is_named_by_the_time(self):
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.folder)
        self.assertEqual(self.shoot(), remote.EXIT_OK)
        pictures = [name for name in os.listdir('.') if name.endswith('.png')]
        self.assertEqual(len(pictures), 1)
        self.assertRegex(pictures[0], TIMED_NAME)

    def test_a_folder_gets_a_picture_named_by_the_time(self):
        album = os.path.join(self.folder, 'album')
        os.mkdir(album)
        self.assertEqual(self.shoot(album), remote.EXIT_OK)
        self.assertEqual(len(os.listdir(album)), 1)
        self.assertRegex(os.listdir(album)[0], TIMED_NAME)

    def test_an_old_file_others_could_read_becomes_a_private_picture(self):
        with open(self.file, 'wb') as handle:
            handle.write(OLD_FILE)
        os.chmod(self.file, OPEN_MODE)
        self.assertEqual(self.shoot(self.file), remote.EXIT_OK)
        self.assertEqual(self.content(), PICTURE)
        self.assertEqual(os.stat(self.file).st_mode & GROUP_OTHER_BITS, 0)

    def test_a_missing_folder_or_no_answer_fails_and_leaves_nothing(self):
        self.assertEqual(self.shoot(os.path.join(self.folder, 'missing', 'phone.png')), remote.EXIT_FAILED)
        slow = subprocess.TimeoutExpired('tool', remote.SCREENSHOT_TIMEOUT_S)
        with mock.patch.object(remote.subprocess, 'run', side_effect=slow):
            self.assertEqual(self.shoot(self.file), remote.EXIT_FAILED)
        self.assertEqual(os.listdir(self.folder), ['pymobiledevice3'])


class ReadyTest(unittest.TestCase):
    def check(self, expected, status, want=None):
        self.assertEqual(remote.is_ready(status, want), expected, status)

    def test_ready_rules(self):
        self.check(True, READY_STATUS)
        self.check(False, NOT_READY_STATUS)
        self.check(False, f'ok target=none bonds=2 peers=[{OTHER_PHONE} enc=1 subscribed=3]')
        self.check(False, f'ok target={PHONE} bonds=2 '
                          f'peers=[{PHONE} enc=1 subscribed=0; {OTHER_PHONE} enc=1 subscribed=3]')
        self.check(False, 'ok bonds=1')
        self.check(False, ERR_REPLY)
        self.check(True, f'ok target={PHONE} bonds=1 peers=[{PHONE} enc=1 subscribed=12]')

    def test_only_the_wanted_phone_counts(self):
        self.check(True, READY_STATUS, PHONE)
        self.check(False, READY_STATUS, OTHER_PHONE)


class CommandLineTest(unittest.TestCase):
    def setUp(self):
        made = tempfile.TemporaryDirectory(prefix='bumble-ios-remote-test-')
        self.addCleanup(made.cleanup)
        self.state = made.name

    def run_cli(self, *args, reply='ok', token=TOKEN):
        fake = FakeDevice(reply=reply)
        self.addCleanup(fake.close)
        self.write_control(json.dumps({'port': fake.port, 'token': token}))
        return remote.main(['--state-dir', self.state, *args]), fake

    def write_control(self, text):
        with open(os.path.join(self.state, remote.CONTROL_FILE), 'w', encoding='utf-8') as handle:
            handle.write(text)

    def test_exit_status_follows_the_reply(self):
        self.assertEqual(self.run_cli('send', 'key', 'enter')[0], remote.EXIT_OK)
        self.assertEqual(self.run_cli('send', 'key', 'enter', reply=ERR_REPLY)[0], remote.EXIT_FAILED)
        self.assertEqual(self.run_cli('send', 'key', 'enter', token=WRONG_TOKEN)[0], remote.EXIT_FAILED)

    def test_no_or_broken_control_file(self):
        self.assertEqual(remote.main(['--state-dir', self.state, 'status']), remote.EXIT_FAILED)
        for text in ('', '{}', 'not json'):
            self.write_control(text)
            self.assertEqual(remote.main(['--state-dir', self.state, 'status']), remote.EXIT_FAILED, text)

    def test_unlock_needs_a_way_to_know_the_lock_state(self):
        with self.assertRaises(SystemExit):
            remote.parse(['unlock', '--secret', SECRET])


if __name__ == '__main__':
    unittest.main()
