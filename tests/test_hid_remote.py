"""Tests of hid_remote.py's files and secrets, and its self-test on a virtual Bluetooth link (needs bumble)."""
import asyncio
import contextlib
import io
import logging
import os
import signal
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import hid_remote  # noqa: E402  pylint: disable=wrong-import-position
import remote  # noqa: E402  pylint: disable=wrong-import-position

NAME, PASSCODE = 'my-phone', '123456'
TYPED_TEXT = 'hunter2xyz'  # must never show in the log
CHIP = '0C:00:00:00:00:01'
START_TRIES, START_WAIT_S = 100, 0.05
OPEN_MODE = 0o644
TRANSPORT = 'serial:/dev/none'


class StateFolderTest(unittest.TestCase):
    def folder(self):
        made = tempfile.TemporaryDirectory(prefix='bumble-ios-remote-test-')
        self.addCleanup(made.cleanup)
        return made.name

    def setUp(self):
        self.state = self.folder()
        hid_remote.prepare_state_dir(self.state)

    def secret(self, text=PASSCODE, mode=hid_remote.PRIVATE_FILE_MODE, name=NAME):
        path = os.path.join(self.state, hid_remote.SECRETS_DIR, name)
        hid_remote.write_private(path, text)
        os.chmod(path, mode)
        return path

    def test_a_private_secret_is_read(self):
        self.secret(PASSCODE + '\n')
        self.assertEqual(hid_remote.read_secret(self.state, NAME), PASSCODE)

    def test_secrets_others_can_read_are_refused(self):
        self.secret(mode=OPEN_MODE)
        with self.assertRaises(hid_remote.CommandError):
            hid_remote.read_secret(self.state, NAME)

    def test_only_plain_names(self):
        self.secret()
        # real, private, typable files at all these places: only the name rule can refuse them
        folder = os.path.join(self.state, hid_remote.SECRETS_DIR)
        os.mkdir(os.path.join(folder, 'a'))
        outside = os.path.join(self.state, 'outside')
        for path in (outside, os.path.join(folder, 'a', 'b'), os.path.join(folder, '.hidden')):
            hid_remote.write_private(path, PASSCODE)
        for name in ('', '.', '..', '../outside', outside, 'a/b', '.hidden'):
            with self.subTest(name=name), self.assertRaisesRegex(hid_remote.CommandError, 'plain file name'):
                hid_remote.read_secret(self.state, name)

    def test_links_are_refused(self):
        os.symlink(self.secret(), os.path.join(self.state, hid_remote.SECRETS_DIR, 'link'))  # to a good secret
        with self.assertRaises(hid_remote.CommandError):
            hid_remote.read_secret(self.state, 'link')

    def test_writing_does_not_follow_a_link(self):
        kept = self.secret()
        link = os.path.join(self.state, hid_remote.CONTROL_FILE)
        os.symlink(kept, link)
        with self.assertRaises(OSError):
            hid_remote.write_private(link, 'overwritten')
        with open(kept, encoding='utf-8') as handle:
            self.assertEqual(handle.read(), PASSCODE)

    def test_empty_and_untypable_secrets_are_refused(self):
        for text in ('', '\n', '12é4'):
            self.secret(text)
            with self.assertRaises(hid_remote.CommandError, msg=repr(text)):
                hid_remote.read_secret(self.state, NAME)

    def test_the_state_folder_and_files_are_private(self):
        hid_remote.load_or_create_identity(self.state)
        for path in (self.state, os.path.join(self.state, hid_remote.SECRETS_DIR),
                     os.path.join(self.state, hid_remote.IDENTITY_FILE)):
            self.assertEqual(os.stat(path).st_mode & hid_remote.GROUP_OTHER_BITS, 0, path)

    def test_each_install_makes_its_own_identity_once(self):
        first = hid_remote.load_or_create_identity(self.state)
        self.assertEqual(hid_remote.load_or_create_identity(self.state), first)
        other = self.folder()
        hid_remote.prepare_state_dir(other)
        self.assertNotEqual(hid_remote.load_or_create_identity(other), first)

    def test_static_random_address(self):
        self.assertEqual(hid_remote.new_static_random_address(bytes(6)), 'C0:00:00:00:00:00')
        self.assertEqual(hid_remote.new_static_random_address(bytes([0xFF, 1, 2, 3, 4, 5])), 'FF:01:02:03:04:05')


class RootTest(unittest.TestCase):
    def test_it_refuses_to_run_as_root(self):
        with mock.patch.object(os, 'geteuid', return_value=hid_remote.ROOT_UID), \
                mock.patch.object(hid_remote, 'run') as run:
            self.assertEqual(hid_remote.main(['run', TRANSPORT]), 1)
            run.assert_not_called()


class VirtualTransport:
    """What open_transport gives, with a virtual chip behind it."""

    def __init__(self):
        from bumble.controller import Controller  # pylint: disable=import-outside-toplevel
        from bumble.link import LocalLink  # pylint: disable=import-outside-toplevel
        from bumble.transport.common import AsyncPipeSink  # pylint: disable=import-outside-toplevel
        self.source = Controller('C', link=LocalLink(), public_address=CHIP)
        self.sink = AsyncPipeSink(self.source)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_error):
        return None


class RunTest(unittest.TestCase):
    """hid_remote.py run and remote.py together, on a virtual chip with no phone."""

    def test_the_two_programs_work_together_and_log_no_typed_text(self):
        with tempfile.TemporaryDirectory(prefix='bumble-ios-remote-test-') as state:
            codes, log = asyncio.run(self.together(state))
            self.assertFalse(os.path.exists(os.path.join(state, hid_remote.CONTROL_FILE)), 'the token goes at the end')
        self.assertEqual(codes, [remote.EXIT_OK] + [remote.EXIT_FAILED] * 4)
        self.assertIn('cmd typefile <', log)
        self.assertNotIn(TYPED_TEXT, log)

    async def together(self, state):
        async def transport(_name):
            return VirtualTransport()

        log = io.StringIO()
        control = os.path.join(state, hid_remote.CONTROL_FILE)
        with mock.patch.object(hid_remote, 'open_transport', transport), contextlib.redirect_stdout(log):
            args = hid_remote.parse(['run', TRANSPORT, '--state-dir', state, '--port', '0'])
            device = asyncio.ensure_future(hid_remote.run(args))
            for _ in range(START_TRIES):
                if os.path.exists(control):
                    break
                await asyncio.sleep(START_WAIT_S)
            self.assertEqual(os.stat(control).st_mode & hid_remote.GROUP_OTHER_BITS, 0)
            codes = [await asyncio.to_thread(remote.main, ['--state-dir', state, *command]) for command in (
                ['status'], ['send', 'type', TYPED_TEXT], ['send', 'key', TYPED_TEXT],
                ['send', 'typefile', TYPED_TEXT], ['send', TYPED_TEXT, TYPED_TEXT])]
            os.kill(os.getpid(), signal.SIGTERM)  # how a service manager stops it
            await device
        return codes, log.getvalue()


class RecordingTest(unittest.TestCase):
    def test_no_secret_while_bumble_records_the_keys(self):
        device = hid_remote.HidRemote(mock.MagicMock(), '', '')
        bumble_log = logging.getLogger('bumble')
        level = bumble_log.level
        self.addCleanup(bumble_log.setLevel, level)
        bumble_log.setLevel(logging.DEBUG)
        with self.assertRaisesRegex(hid_remote.CommandError, 'record'):
            asyncio.run(device.type_secret(NAME))
        bumble_log.setLevel(logging.WARNING)
        with mock.patch.dict(os.environ, {hid_remote.SNOOPER_VARIABLE: 'btsnoop:file:x'}), \
                self.assertRaisesRegex(hid_remote.CommandError, 'record'):
            asyncio.run(device.type_secret(NAME))


def decode_report_map(report_map):
    """What a phone reads out of a report map, decoded on its own: {(report id, 'in' or 'out'): [(usage page, usages or
    None for filler, count, bits, lowest, highest, relative)]}, and the application of each report."""
    fields, applications, known, usages, at, depth = {}, {}, {}, [], 0, 0
    while at < len(report_map):
        tag, size = report_map[at] & 0xFC, (0, 1, 2, 4)[report_map[at] & 0x03]
        raw = report_map[at + 1:at + 1 + size]
        value = int.from_bytes(raw, 'little', signed=tag in (0x14, 0x24))
        at += 1 + size
        if tag in (0x08, 0x18, 0x28):   # local: usage, usage from, usage to
            usages.append((tag, value))
        elif tag in (0x80, 0x90):       # main: input, output
            values = [v for t, v in usages if t == 0x08]
            values = values or [(v, w) for (t, v), (u, w) in zip(usages[::2], usages[1::2]) if (t, u) == (0x18, 0x28)]
            fields.setdefault((known[0x84], 'in' if tag == 0x80 else 'out'), []).append(
                (known[0x04], None if value & 1 else values, known[0x94], known[0x74], known[0x14], known[0x24],
                 bool(value & 4)))
            usages = []
        elif tag == 0xA0:
            depth += 1
            application = (known[0x04], usages[0][1]) if value == 1 else None
            if application:
                applications[len(applications) + 1] = application
            usages = []
        elif tag == 0xC0:
            depth -= 1
        else:                           # global: page, lowest, highest, bits, report id, count
            known[tag] = value
    assert depth == 0 and at == len(report_map)
    return fields, applications


class ReportMapTest(unittest.TestCase):
    """The report map against the USB HID standard and against the reports that HidRemote sends."""

    def setUp(self):
        self.fields, self.applications = decode_report_map(hid_remote.REPORT_MAP)

    def test_it_is_a_mouse_a_keyboard_and_media_buttons(self):
        self.assertEqual(self.applications, {1: (0x01, 0x02), 2: (0x01, 0x06), 3: (0x0C, 0x01)})

    def test_every_report_has_the_size_that_is_sent(self):
        sizes = {report: sum(field[2] * field[3] for field in fields) / 8 for report, fields in self.fields.items()}
        self.assertEqual(sizes, {(hid_remote.MOUSE_ID, 'in'): hid_remote.MOUSE_REPORT_SIZE,
                                 (hid_remote.KEYBOARD_ID, 'in'): hid_remote.KEYBOARD_REPORT_SIZE,
                                 (hid_remote.KEYBOARD_ID, 'out'): hid_remote.LED_REPORT_SIZE,
                                 (hid_remote.CONSUMER_ID, 'in'): hid_remote.CONSUMER_REPORT_SIZE})

    def test_the_fields(self):
        self.assertEqual(self.fields[1, 'in'], [
            (0x09, [(1, 3)], 3, 1, 0, 1, False), (0x09, None, 1, 5, 0, 1, False),
            (0x01, [0x30, 0x31, 0x38], 3, 8, -127, 127, True), (0x0C, [0x0238], 1, 8, -127, 127, True)])
        self.assertEqual(self.fields[2, 'in'], [
            (0x07, [(0xE0, 0xE7)], 8, 1, 0, 1, False), (0x07, None, 1, 8, 0, 1, False),
            (0x07, [(0, 0xFF)], 6, 8, 0, 0xFF, False)])
        self.assertEqual(self.fields[2, 'out'], [
            (0x08, [(1, 5)], 5, 1, 0, 1, False), (0x08, None, 1, 3, 0, 1, False)])
        self.assertEqual(self.fields[3, 'in'], [(0x0C, [(0, 0x03FF)], 1, 16, 0, 0x03FF, False)])


class TokenTest(unittest.TestCase):
    def test_token_compare(self):
        self.assertTrue(hid_remote.token_matches('abc', 'abc'))
        self.assertFalse(hid_remote.token_matches('abc', 'abd'))
        self.assertFalse(hid_remote.token_matches('', 'abd'))


class SelfTest(unittest.TestCase):
    def test_two_devices_on_a_virtual_link(self):
        self.assertTrue(asyncio.run(hid_remote.selftest()))


if __name__ == '__main__':
    unittest.main()
