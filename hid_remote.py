#!/usr/bin/env python3
"""A Bluetooth LE keyboard and mouse for an iPhone or iPad, made with Bumble on a computer's Bluetooth radio.

The phone pairs with it like any Bluetooth keyboard. Programs on the same computer then send it keys, pointer moves
and media buttons through a local control port (remote.py is the client), for example to test apps on your own phone
or tablet without touching it.

The HID service has a mouse (report 1), a keyboard (report 2) and media buttons (report 3). It advertises HID and
Battery over LE only, and uses bonding with Just Works and LE Secure Connections; every HID value needs encryption.

Security:
- Reports go only to a bonded phone over an encrypted link. Once a phone is bonded, other phones can't pair unless
  the device runs with --allow-pairing; `target ADDR` then picks the phone that gets the reports.
- Each install makes its own Bluetooth identity (a random static address and an identity key) in its state folder,
  and the bonds belong to that identity: they stay when another radio is used.
- The control port listens on 127.0.0.1 only and needs a token. Port and token are written anew at each start to
  STATE/control.json (readable by its owner only). A client's first line is `auth TOKEN`.
- It refuses to run as root: a root program writing into a person's folder could be led to other files by a link.
  README.md shows how to give it the one right that a Linux adapter needs.
- `typefile NAME` types a secret (a passcode) from STATE/secrets/NAME, a file only its owner may read. It goes to
  one phone from the first key to the last: if that phone leaves, the typing stops. The secret never goes through the
  control port or the log, and typefile refuses while Bumble's debug log or packet capture would record it.

Control commands, one per line after `auth TOKEN`, one reply line each (`ok ...` or `err ...`):
  status                  the target phone, bonds, and each connection's encryption and subscriptions
  target ADDR|any         reports only to that bonded phone (its identity, as status prints it)
  move DX DY [STEP]       relative pointer move, at most STEP counts per report (default 10)
  home                    pointer into the top-left corner; on an iPad this can open Notification Centre, so press Home
                          (consumer 40 100) before you move and click
  click | press | release the left button
  scroll N                wheel, plus is up
  key NAME[+NAME] ...     e.g. key enter, key cmd+space, key down down enter
  type TEXT               US layout ASCII; the log keeps only its length
  typefile NAME [ADDR]    type the secret STATE/secrets/NAME, slowly; with ADDR only if that is the target phone
  consumer HEX [MS]       a consumer usage held MS ms (default 40): 40 100 is Home on iOS, 30 500 is Power

Usage:
  hid_remote.py run TRANSPORT [--state-dir DIR] [--port 8977] [--name NAME] [--appearance keyboard|mouse]
                              [--allow-pairing] [--target ADDR]
  hid_remote.py selftest      two Bumble devices on a virtual link: no radio needed
TRANSPORT is any Bumble transport, e.g. hci-socket:0 (Linux, the adapter taken from BlueZ) or
serial:/dev/ttyACM0,1000000 (an ESP32-S3 running esp32-hci-bridge).
"""
import argparse
import asyncio
import contextlib
import datetime
import hmac
import json
import logging
import os
import re
import secrets
import signal
import stat
import sys
import tempfile

from bumble import data_types, pairing
from bumble.core import AdvertisingData
from bumble.device import Connection, Device, DeviceConfiguration
from bumble.gatt import (
    GATT_BATTERY_LEVEL_CHARACTERISTIC,
    GATT_BATTERY_SERVICE,
    GATT_DEVICE_INFORMATION_SERVICE,
    GATT_HID_CONTROL_POINT_CHARACTERISTIC,
    GATT_HID_INFORMATION_CHARACTERISTIC,
    GATT_HUMAN_INTERFACE_DEVICE_SERVICE,
    GATT_MANUFACTURER_NAME_STRING_CHARACTERISTIC,
    GATT_PNP_ID_CHARACTERISTIC,
    GATT_PROTOCOL_MODE_CHARACTERISTIC,
    GATT_REPORT_CHARACTERISTIC,
    GATT_REPORT_MAP_CHARACTERISTIC,
    GATT_REPORT_REFERENCE_DESCRIPTOR,
    Characteristic,
    CharacteristicValue,
    Descriptor,
    Service,
)
from bumble.hci import Address, OwnAddressType
from bumble.keys import JsonKeyStore
from bumble.transport import open_transport

# The HID report map, built from the USB HID standard: Device Class Definition 1.11, section 6.2.2 (items), and the HID
# Usage Tables (pages and usages). It tells the phone what the bytes of each report mean.
USAGE_PAGE, USAGE, USAGE_FROM, USAGE_TO = 0x04, 0x08, 0x18, 0x28
LOWEST, HIGHEST, FIELD_BITS, FIELD_COUNT, REPORT_ID = 0x14, 0x24, 0x74, 0x94, 0x84
INPUT_ITEM, OUTPUT_ITEM, COLLECTION, END_COLLECTION = 0x80, 0x90, 0xA0, 0xC0
PHYSICAL, APPLICATION = 0x00, 0x01                         # kinds of collection
ARRAY, FILLER, VARIABLE, RELATIVE = 0x00, 0x01, 0x02, 0x04  # kinds of field; filler is constant
DESKTOP_PAGE, KEYS_PAGE, LED_PAGE, BUTTONS_PAGE, CONSUMER_PAGE = 0x01, 0x07, 0x08, 0x09, 0x0C
POINTER_USAGE, MOUSE_USAGE, KEYBOARD_USAGE, CONSUMER_USAGE = 0x01, 0x02, 0x06, 0x01
X_USAGE, Y_USAGE, WHEEL_USAGE, PAN_USAGE = 0x30, 0x31, 0x38, 0x0238
MOUSE_BUTTONS, LEDS, KEYS_AT_ONCE, HIGHEST_KEY, HIGHEST_CONSUMER = 3, 5, 6, 0xFF, 0x03FF
FIRST_MODIFIER, LAST_MODIFIER, FURTHEST_MOVE = 0xE0, 0xE7, 127
MOUSE_ID, KEYBOARD_ID, CONSUMER_ID = 1, 2, 3


def hid_item(tag, value=None):
    """One item: its tag with the length of its value (0, 1 or 2 bytes), then the value, lowest byte first."""
    if value is None:
        return bytes([tag])
    signed = tag in (LOWEST, HIGHEST)
    fits = -0x80 <= value <= 0x7F if signed else value <= 0xFF
    size = 1 if fits else 2
    return bytes([tag | size]) + value.to_bytes(size, 'little', signed=signed)


def hid_field(item, kind, count, bits, lowest=0, highest=1):
    return b''.join((hid_item(LOWEST, lowest), hid_item(HIGHEST, highest), hid_item(FIELD_COUNT, count),
                     hid_item(FIELD_BITS, bits), hid_item(item, kind)))


def hid_usages(page, first, last):
    return hid_item(USAGE_PAGE, page) + hid_item(USAGE_FROM, first) + hid_item(USAGE_TO, last)


def hid_collection(kind, page, usage, *content):
    return b''.join((hid_item(USAGE_PAGE, page), hid_item(USAGE, usage), hid_item(COLLECTION, kind), *content,
                     hid_item(END_COLLECTION)))


REPORT_MAP = b''.join((
    # mouse: a byte of buttons, then across, down, wheel and sideways wheel, a byte each
    hid_collection(APPLICATION, DESKTOP_PAGE, MOUSE_USAGE, hid_item(REPORT_ID, MOUSE_ID), hid_collection(
        PHYSICAL, DESKTOP_PAGE, POINTER_USAGE,
        hid_usages(BUTTONS_PAGE, 1, MOUSE_BUTTONS), hid_field(INPUT_ITEM, VARIABLE, MOUSE_BUTTONS, 1),
        hid_field(INPUT_ITEM, FILLER, 1, 8 - MOUSE_BUTTONS),
        hid_item(USAGE_PAGE, DESKTOP_PAGE), *(hid_item(USAGE, usage) for usage in (X_USAGE, Y_USAGE, WHEEL_USAGE)),
        hid_field(INPUT_ITEM, VARIABLE | RELATIVE, 3, 8, -FURTHEST_MOVE, FURTHEST_MOVE),
        hid_item(USAGE_PAGE, CONSUMER_PAGE), hid_item(USAGE, PAN_USAGE),
        hid_field(INPUT_ITEM, VARIABLE | RELATIVE, 1, 8, -FURTHEST_MOVE, FURTHEST_MOVE))),
    # keyboard: a byte of modifiers, an empty byte, six keys; and from the phone a byte of lights (caps lock ...)
    hid_collection(
        APPLICATION, DESKTOP_PAGE, KEYBOARD_USAGE, hid_item(REPORT_ID, KEYBOARD_ID),
        hid_usages(KEYS_PAGE, FIRST_MODIFIER, LAST_MODIFIER), hid_field(INPUT_ITEM, VARIABLE, 8, 1),
        hid_field(INPUT_ITEM, FILLER, 1, 8),
        hid_usages(KEYS_PAGE, 0, HIGHEST_KEY), hid_field(INPUT_ITEM, ARRAY, KEYS_AT_ONCE, 8, 0, HIGHEST_KEY),
        hid_usages(LED_PAGE, 1, LEDS), hid_field(OUTPUT_ITEM, VARIABLE, LEDS, 1),
        hid_field(OUTPUT_ITEM, FILLER, 1, 8 - LEDS)),
    # media buttons and Home, Power ...: one 16-bit number
    hid_collection(
        APPLICATION, CONSUMER_PAGE, CONSUMER_USAGE, hid_item(REPORT_ID, CONSUMER_ID),
        hid_usages(CONSUMER_PAGE, 0, HIGHEST_CONSUMER),
        hid_field(INPUT_ITEM, ARRAY, 1, 16, 0, HIGHEST_CONSUMER)),
))
INPUT, OUTPUT = 0x01, 0x02
MOUSE_REPORT_SIZE, KEYBOARD_REPORT_SIZE, CONSUMER_REPORT_SIZE, LED_REPORT_SIZE = 5, 8, 2, 1
HID_INFO = bytes([0x11, 0x01, 0x00, 0x03])  # bcdHID 1.11, country 0, RemoteWake | NormallyConnectable
PNP_ID = bytes([0x02, 0x6B, 0x1D, 0x46, 0x02, 0x00, 0x01])  # USB ids 1D6B:0246 (Linux, BlueZ), version 1.00
PROTOCOL_MODE_REPORT = bytes([0x01])
MANUFACTURER = b'bumble-ios-remote'
BATTERY_LEVEL = bytes([100])
ADVERTISING_INTERVAL_MS = 100
READVERTISE_DELAY_S = 0.5  # after a connection, so another phone (or a bonded one still away) can come

DEFAULT_NAME = 'Bumble Keyboard'
DEFAULT_PORT = 8977
CONTROL_HOST = '127.0.0.1'
APP_DIR_NAME = 'bumble-ios-remote'
IDENTITY_FILE, CONTROL_FILE, KEYSTORE_FILE, SECRETS_DIR = 'identity.json', 'control.json', 'keystore.json', 'secrets'
SNOOPER_VARIABLE = 'BUMBLE_SNOOPER'  # Bumble writes every packet to a file when this is set
AUTH_VERB = 'auth'
TYPED_VERBS = ('type', 'key', 'typefile')  # the log keeps only how long their text is (a passcode given by mistake)
LOGGED_IN_FULL = ('status', 'target', 'move', 'home', 'click', 'press', 'release', 'scroll', 'consumer')
TOKEN_BYTES = 32
IRK_BYTES = 16
ADDRESS_BYTES = 6
STATIC_RANDOM_TOP_BITS = 0xC0  # a random static address has the top two bits of its first byte set
PRIVATE_FILE_MODE, PRIVATE_DIR_MODE = 0o600, 0o700
GROUP_OTHER_BITS = 0o077
ROOT_UID = 0
SECRET_NAME = re.compile(r'[A-Za-z0-9_-][A-Za-z0-9_.-]*')  # a plain file name: no folders, no leading dot

MODS = {'ctrl': 0x01, 'shift': 0x02, 'alt': 0x04, 'option': 0x04, 'cmd': 0x08, 'gui': 0x08}
KEY_HOLD_S = 0.03
# typefile (a passcode) goes slower: an iPad 9 (A13) dropped one digit of six at KEY_HOLD_S with 50 ms between keys,
# a pace two newer iPhones took (its passcode screen kept 5 of 6 dots).
TYPEFILE_HOLD_S = 0.08
TYPEFILE_GAP_S = 0.25
MOVE_STEP_DEFAULT, MOVE_STEP_MAX = 10, 127  # counts per mouse report
MOVE_REPORT_GAP_S = 0.01
HOME_MOVE = -4000  # far enough left and up to pin the pointer in the top-left corner of any screen
CLICK_HOLD_S = 0.06
SCROLL_GAP_S = 0.02
CONSUMER_HOLD_MS_DEFAULT = 40
MS_PER_S = 1000.0
BUTTON_LEFT, BUTTONS_UP = 1, 0
BYTE_MASK = 0xFF

NAMED = {
    'enter': 0x28, 'esc': 0x29, 'backspace': 0x2A, 'tab': 0x2B, 'space': 0x2C, 'delete': 0x4C,
    'right': 0x4F, 'left': 0x50, 'down': 0x51, 'up': 0x52, 'home': 0x4A, 'end': 0x4D,
    'pageup': 0x4B, 'pagedown': 0x4E, 'power': 0x66, **{f'f{i}': 0x39 + i for i in range(1, 13)},
}


def _ascii_map():
    keys = {}
    for i, c in enumerate('abcdefghijklmnopqrstuvwxyz'):
        keys[c], keys[c.upper()] = (0x04 + i, 0), (0x04 + i, MODS['shift'])
    for i, (plain, shifted) in enumerate(zip('1234567890', '!@#$%^&*()')):
        keys[plain], keys[shifted] = (0x1E + i, 0), (0x1E + i, MODS['shift'])
    for code, plain, shifted in (
        (0x28, '\n', None), (0x2B, '\t', None), (0x2C, ' ', None), (0x2D, '-', '_'), (0x2E, '=', '+'),
        (0x2F, '[', '{'), (0x30, ']', '}'), (0x31, '\\', '|'), (0x33, ';', ':'), (0x34, "'", '"'),
        (0x35, '`', '~'), (0x36, ',', '<'), (0x37, '.', '>'), (0x38, '/', '?'),
    ):
        keys[plain] = (code, 0)
        if shifted:
            keys[shifted] = (code, MODS['shift'])
    return keys


ASCII = _ascii_map()


def log(msg):
    now = datetime.datetime.now(datetime.timezone.utc)
    print(f'{now:%Y-%m-%d %H:%M:%S.%f}'[:-3] + f' UTC {msg}', flush=True)


class CommandError(Exception):
    pass


# --- the state folder: identity, token, keystore, secrets ------------------------------------------------------


def running_as_root():
    return os.geteuid() == ROOT_UID


def default_state_dir():
    return os.path.join(os.path.expanduser('~'), '.config', APP_DIR_NAME)


def prepare_state_dir(path):
    for folder in (path, os.path.join(path, SECRETS_DIR)):
        os.makedirs(folder, mode=PRIVATE_DIR_MODE, exist_ok=True)
        os.chmod(folder, PRIVATE_DIR_MODE)


def write_private(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, PRIVATE_FILE_MODE)
    with os.fdopen(fd, 'w', encoding='utf-8') as handle:
        os.fchmod(handle.fileno(), PRIVATE_FILE_MODE)
        handle.write(text)


def new_static_random_address(raw):
    """A random static address from ADDRESS_BYTES random bytes, most significant first."""
    return ':'.join(f'{b:02X}' for b in bytes([raw[0] | STATIC_RANDOM_TOP_BITS]) + bytes(raw[1:ADDRESS_BYTES]))


def load_or_create_identity(state_dir):
    """This install's own Bluetooth identity: made once, kept so the phone's bond survives restarts."""
    path = os.path.join(state_dir, IDENTITY_FILE)
    try:
        with open(path, encoding='utf-8') as handle:
            return json.load(handle)
    except FileNotFoundError:
        pass
    identity = {'address': new_static_random_address(secrets.token_bytes(ADDRESS_BYTES)),
                'irk': secrets.token_bytes(IRK_BYTES).hex()}
    write_private(path, json.dumps(identity) + '\n')
    return identity


def token_matches(given, token):
    return hmac.compare_digest(given.encode(), token.encode())


def read_secret(state_dir, name):
    """The text of STATE/secrets/NAME: a plain name, a regular file, readable by its owner only, not a link."""
    if not SECRET_NAME.fullmatch(name):
        raise CommandError('a secret is a plain file name in the secrets folder')
    path = os.path.join(state_dir, SECRETS_DIR, name)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as error:
        raise CommandError(f'cannot read that secret: {error.strerror}') from error
    with os.fdopen(fd, encoding='utf-8') as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise CommandError('that secret is not a file')
        if info.st_mode & GROUP_OTHER_BITS:
            raise CommandError('others can read that secret: chmod 600 it')
        text = handle.read().strip()
    if not text:
        raise CommandError('that secret is empty')
    missing = sorted({c for c in text if c not in ASCII})
    if missing:
        raise CommandError('that secret has characters with no US key')
    return text


class PrivateKeyStore(JsonKeyStore):
    """Bumble's bond file, readable by its owner only."""

    async def save(self, db):
        previous = os.umask(GROUP_OTHER_BITS)
        try:
            await super().save(db)
        finally:
            os.umask(previous)


def keys_are_recorded():
    """True while Bumble would write the typed keys to its debug log or to a packet capture."""
    return logging.getLogger('bumble').isEnabledFor(logging.DEBUG) or bool(os.environ.get(SNOOPER_VARIABLE))


# --- the HID device ------------------------------------------------------------------------------------------------


class LockedDelegate(pairing.PairingDelegate):
    """Just Works with no input or output; refuses the pairing when another peer holds the bond."""

    def __init__(self, allowed, peer):
        super().__init__(io_capability=pairing.PairingDelegate.IoCapability.NO_OUTPUT_NO_INPUT)
        self.allowed, self.peer = allowed, peer

    async def accept(self):
        if not self.allowed:
            log(f'pairing refused: {self.peer} is not the bonded peer')
        return self.allowed


class HidRemote:
    def __init__(self, device: Device, state_dir, token):
        self.device = device
        self.state_dir = state_dir
        self.token = token
        self.bonded = set()
        self.buttons = BUTTONS_UP
        self.allow_pairing = False
        self.target_peer = None
        self.advertised = None
        props, readable = Characteristic.Properties, Characteristic.READABLE
        enc_read = Characteristic.READABLE | Characteristic.READ_REQUIRES_ENCRYPTION
        enc_write = Characteristic.WRITEABLE | Characteristic.WRITE_REQUIRES_ENCRYPTION

        def report(report_id, kind, size, properties, permissions):
            reference = Descriptor(GATT_REPORT_REFERENCE_DESCRIPTOR, enc_read, bytes([report_id, kind]))
            return Characteristic(GATT_REPORT_CHARACTERISTIC, properties, permissions, bytes(size), [reference])

        self.mouse = report(MOUSE_ID, INPUT, MOUSE_REPORT_SIZE, props.READ | props.NOTIFY, enc_read)
        self.keyboard = report(KEYBOARD_ID, INPUT, KEYBOARD_REPORT_SIZE, props.READ | props.NOTIFY, enc_read)
        self.consumer = report(CONSUMER_ID, INPUT, CONSUMER_REPORT_SIZE, props.READ | props.NOTIFY, enc_read)
        leds = report(KEYBOARD_ID, OUTPUT, LED_REPORT_SIZE, props.READ | props.WRITE | props.WRITE_WITHOUT_RESPONSE,
                      enc_read | enc_write)
        control_point = CharacteristicValue(write=lambda _connection, value: log(f'hid control point {value.hex()}'))
        device.add_services([
            Service(GATT_DEVICE_INFORMATION_SERVICE, [
                Characteristic(GATT_MANUFACTURER_NAME_STRING_CHARACTERISTIC, props.READ, readable, MANUFACTURER),
                Characteristic(GATT_PNP_ID_CHARACTERISTIC, props.READ, readable, PNP_ID),
            ]),
            Service(GATT_HUMAN_INTERFACE_DEVICE_SERVICE, [
                Characteristic(GATT_PROTOCOL_MODE_CHARACTERISTIC, props.READ | props.WRITE_WITHOUT_RESPONSE,
                               enc_read | enc_write, PROTOCOL_MODE_REPORT),
                Characteristic(GATT_HID_INFORMATION_CHARACTERISTIC, props.READ, enc_read, HID_INFO),
                Characteristic(GATT_HID_CONTROL_POINT_CHARACTERISTIC, props.WRITE_WITHOUT_RESPONSE, enc_write,
                               control_point),
                Characteristic(GATT_REPORT_MAP_CHARACTERISTIC, props.READ, enc_read, REPORT_MAP),
                self.mouse, self.keyboard, self.consumer, leds,
            ]),
            Service(GATT_BATTERY_SERVICE, [
                Characteristic(GATT_BATTERY_LEVEL_CHARACTERISTIC, props.READ | props.NOTIFY, readable, BATTERY_LEVEL),
            ]),
        ])
        device.pairing_config_factory = self.pairing_config
        device.on(device.EVENT_CONNECTION, self.on_connection)

    def pairing_config(self, connection: Connection):
        peer = str(connection.peer_address)
        return pairing.PairingConfig(
            sc=True, mitm=False, bonding=True,
            identity_address_type=pairing.PairingConfig.AddressType.RANDOM,
            delegate=LockedDelegate(self.allow_pairing or not self.bonded or peer in self.bonded, peer),
        )

    async def load_bonds(self):
        self.bonded = {name for name, _ in await self.device.keystore.get_all()}

    def on_connection(self, connection: Connection):
        log(f'connected: {connection.peer_address} (private {connection.peer_resolvable_address}), '
            f'handle {connection.handle}')
        connection.on(connection.EVENT_DISCONNECTION,
                      lambda reason: log(f'disconnected: {connection.peer_address}, reason {reason}'))
        connection.on(connection.EVENT_PAIRING_FAILURE,
                      lambda reason: log(f'pairing failed: {connection.peer_address}, reason {reason}'))
        connection.on(connection.EVENT_PAIRING, lambda _keys: asyncio.ensure_future(self.on_pairing(connection)))
        connected = {str(c.peer_address) for c in self.device.connections.values()}
        if self.advertised and (self.allow_pairing or not self.bonded <= connected):
            # A connection stops the advertising: start it again for a new phone or a bonded one still away.
            asyncio.ensure_future(self.readvertise())

    async def readvertise(self):
        await asyncio.sleep(READVERTISE_DELAY_S)
        try:
            await self.advertise(*self.advertised)
            log(f'advertising again ({len(self.device.connections)} connected)')
        except Exception as error:  # pylint: disable=broad-except  # the controller may refuse while connected
            log(f'advertising again failed: {error}')

    async def on_pairing(self, connection: Connection):
        await self.load_bonds()
        log(f'bonded: {connection.peer_address}; bonds now {sorted(self.bonded)}')

    def target(self):
        for connection in self.device.connections.values():
            peer = str(connection.peer_address)
            if connection.encryption and peer in self.bonded and self.target_peer in (None, peer):
                return connection
        return None

    async def notify(self, characteristic, payload, only=None):
        connection = self.target()
        if only is not None and connection is not only:
            raise CommandError('the phone left while the secret was typed')
        if connection is None:
            raise CommandError('no bonded peer on an encrypted link')
        await self.device.notify_subscriber(connection, characteristic, payload)

    async def mouse_report(self, dx=0, dy=0, wheel=0):
        await self.notify(self.mouse, bytes([self.buttons, dx & BYTE_MASK, dy & BYTE_MASK, wheel & BYTE_MASK, 0]))

    async def move(self, dx, dy, step):
        step = max(1, min(MOVE_STEP_MAX, step))
        while dx or dy:
            sx, sy = max(-step, min(step, dx)), max(-step, min(step, dy))
            await self.mouse_report(sx, sy)
            dx, dy = dx - sx, dy - sy
            await asyncio.sleep(MOVE_REPORT_GAP_S)

    async def key(self, code, mods, hold_s=KEY_HOLD_S, only=None):
        await self.notify(self.keyboard, bytes([mods, 0, code, 0, 0, 0, 0, 0]), only)
        await asyncio.sleep(hold_s)
        await self.notify(self.keyboard, bytes(KEYBOARD_REPORT_SIZE), only)
        await asyncio.sleep(KEY_HOLD_S)

    async def type_secret(self, name, wanted=None):
        """Types a secret to one phone: the target now, and `wanted` if given; never on to another one."""
        if keys_are_recorded():
            raise CommandError(f'debug logging or {SNOOPER_VARIABLE} would record the secret: turn it off')
        connection = self.target()
        if connection is None:
            raise CommandError('no bonded peer on an encrypted link')
        if wanted and str(connection.peer_address) != wanted:
            raise CommandError('another phone is the target')
        for c in read_secret(self.state_dir, name):
            await self.key(*ASCII[c], hold_s=TYPEFILE_HOLD_S, only=connection)
            await asyncio.sleep(TYPEFILE_GAP_S)

    def status(self):
        peers = []
        # Bumble keys the CCCDs by ATT bearer, which is the Connection itself without EATT.
        subscribers = self.device.gatt_server.subscribers
        for connection in self.device.connections.values():
            cccds = subscribers.get(connection) or subscribers.get(connection.handle) or {}
            notifying = sum(1 for value in cccds.values() if value and value[0] & 1)
            peers.append(f'{connection.peer_address} enc={int(bool(connection.encryption))} '
                         f'subscribed={notifying}')
        target = self.target()
        return (f'ok target={target.peer_address if target else "none"} bonds={len(self.bonded)} '
                f'peers=[{"; ".join(peers)}]')

    async def command(self, line):
        cmd, _, rest = line.partition(' ')
        args = rest.split()
        try:
            if cmd == 'status':
                return self.status()
            if cmd == 'move':
                await self.move(int(args[0]), int(args[1]), int(args[2]) if len(args) > 2 else MOVE_STEP_DEFAULT)
            elif cmd == 'home':
                await self.move(HOME_MOVE, HOME_MOVE, MOVE_STEP_MAX)
            elif cmd in ('click', 'press', 'release'):
                self.buttons = BUTTONS_UP if cmd == 'release' else BUTTON_LEFT
                await self.mouse_report()
                if cmd == 'click':
                    await asyncio.sleep(CLICK_HOLD_S)
                    self.buttons = BUTTONS_UP
                    await self.mouse_report()
            elif cmd == 'scroll':
                count = int(args[0])
                for _ in range(abs(count)):
                    await self.mouse_report(wheel=1 if count > 0 else -1)
                    await asyncio.sleep(SCROLL_GAP_S)
            elif cmd == 'key':
                keys = []
                for token in args:
                    *mods, name = token.lower().split('+')
                    if any(m not in MODS for m in mods) or (name not in NAMED and name not in ASCII):
                        raise CommandError('unknown key name')
                    code, shift = (NAMED[name], 0) if name in NAMED else ASCII[name]
                    keys.append((code, shift | sum(MODS[m] for m in set(mods))))
                for code, mods in keys:
                    await self.key(code, mods)
            elif cmd == 'type':
                missing = sorted({c for c in rest if c not in ASCII})
                if missing:
                    raise CommandError('a character has no US key')
                for c in rest:
                    await self.key(*ASCII[c])
            elif cmd == 'typefile':
                await self.type_secret(args[0], args[1] if len(args) > 1 else None)
            elif cmd == 'target':
                self.target_peer = None if args[0] == 'any' else args[0]
                return f'ok target {self.target_peer or "any"}'
            elif cmd == 'consumer':
                hold_s = (int(args[1]) if len(args) > 1 else CONSUMER_HOLD_MS_DEFAULT) / MS_PER_S
                await self.notify(self.consumer, int(args[0], 16).to_bytes(CONSUMER_REPORT_SIZE, 'little'))
                await asyncio.sleep(hold_s)
                await self.notify(self.consumer, bytes(CONSUMER_REPORT_SIZE))
            else:
                raise CommandError('unknown command')
        except (IndexError, ValueError) as error:
            raise CommandError(f'bad arguments for {cmd}') from error
        return 'ok'

    async def serve(self, port):
        async def client(reader, writer):
            try:
                verb, _, given = (await reader.readline()).decode(errors='replace').strip().partition(' ')
                if verb != AUTH_VERB or not token_matches(given, self.token):
                    log('control: refused a client without the token')
                    writer.write(b'err auth\n')
                    await writer.drain()
                    return
                writer.write(b'ok\n')
                await writer.drain()
                while line := await reader.readline():
                    text = line.decode(errors='replace').rstrip('\r\n')  # spaces at the end of `type` count
                    if not text:
                        continue
                    verb, _, rest = text.partition(' ')
                    shown = text if verb in LOGGED_IN_FULL else f'<{len(verb)}-letter command, {len(rest)} chars>'
                    if verb in TYPED_VERBS:
                        shown = f'{verb} <{len(rest)} chars>'
                    try:
                        reply = await self.command(text)
                    except CommandError as error:
                        reply = f'err {error}'
                    except Exception as error:  # pylint: disable=broad-except
                        reply = f'err {type(error).__name__}: {error}'
                    log(f'cmd {shown} -> {reply}')
                    writer.write((reply + '\n').encode())
                    await writer.drain()
            finally:
                writer.close()

        return await asyncio.start_server(client, CONTROL_HOST, port)

    async def advertise(self, name, appearance='keyboard'):
        self.advertised = (name, appearance)
        # An iPhone lists a keyboard (0x03C1) in Settings > Bluetooth; a mouse (0x03C2) only under
        # Accessibility > Touch > AssistiveTouch > Devices.
        subcategory = data_types.Appearance.HumanInterfaceDeviceSubcategory
        advertising = bytes(AdvertisingData([
            data_types.Flags(AdvertisingData.Flags.LE_GENERAL_DISCOVERABLE_MODE
                             | AdvertisingData.Flags.BR_EDR_NOT_SUPPORTED),
            data_types.IncompleteListOf16BitServiceUUIDs([GATT_HUMAN_INTERFACE_DEVICE_SERVICE, GATT_BATTERY_SERVICE]),
            data_types.Appearance(data_types.Appearance.Category.HUMAN_INTERFACE_DEVICE,
                                  subcategory.KEYBOARD if appearance == 'keyboard' else subcategory.MOUSE),
        ]))
        scan_response = bytes(AdvertisingData([data_types.CompleteLocalName(name)]))
        await self.device.start_advertising(
            own_address_type=OwnAddressType.RANDOM, auto_restart=True, advertising_data=advertising,
            scan_response_data=scan_response, advertising_interval_min=ADVERTISING_INTERVAL_MS,
            advertising_interval_max=ADVERTISING_INTERVAL_MS)


def make_device(name, identity, keystore, hci_source, hci_sink):
    config = DeviceConfiguration()
    config.load_from_dict({'name': name, 'address': identity['address'], 'irk': identity['irk'],
                           'le_enabled': True, 'classic_enabled': False})
    device = Device.from_config_with_hci(config, hci_source, hci_sink)
    # Bumble files bonds under the chip's address by default. On another radio they would be gone, and then any phone
    # nearby could pair.
    device.keystore = PrivateKeyStore(identity['address'], keystore)
    return device


async def run(args):
    state_dir = os.path.abspath(os.path.expanduser(args.state_dir or default_state_dir()))
    prepare_state_dir(state_dir)
    identity = load_or_create_identity(state_dir)
    token = secrets.token_hex(TOKEN_BYTES)
    control_path = os.path.join(state_dir, CONTROL_FILE)
    keystore = os.path.join(state_dir, KEYSTORE_FILE)
    async with await open_transport(args.transport) as transport:
        device = make_device(args.name, identity, keystore, transport.source, transport.sink)
        hid = HidRemote(device, state_dir, token)
        hid.allow_pairing, hid.target_peer = args.allow_pairing, args.target
        await device.power_on()
        await hid.load_bonds()
        server = await hid.serve(args.port)
        port = server.sockets[0].getsockname()[1]
        write_private(control_path, json.dumps({'port': port, 'token': token}) + '\n')
        await hid.advertise(args.name, args.appearance)
        log(f'ready: "{args.name}" ({args.appearance}) advertising as {device.random_address}, '
            f'bonds {sorted(hid.bonded) or "none"}, control {CONTROL_HOST}:{port}, state {state_dir}'
            f'{", pairing open" if args.allow_pairing else ""}{", target " + args.target if args.target else ""}')
        stop = asyncio.Event()
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
        try:
            await stop.wait()
        finally:
            server.close()
            with contextlib.suppress(FileNotFoundError):
                os.remove(control_path)


# --- the self-test: no radio ---------------------------------------------------------------------------------------

SELFTEST_SECRET = '90'             # the stand-in passcode
SELFTEST_SECRET_NAME = 'selftest'  # its file in the secrets folder
SELFTEST_OPEN_SECRET_NAME = 'readable-by-others'
SELFTEST_OPEN_MODE = 0o644
SELFTEST_SETTLE_S = 0.3            # send() waits this long after each reply
SELFTEST_LINK_WAIT_S = 0.5
SELFTEST_CONNECT_TIMEOUT_S = 10
PACE_TOLERANCE = 0.95              # the typefile pace check allows 5 % for clock rounding
# the device's radio, the phone's, a stranger's, and another radio for the device after a restart
SELFTEST_CHIPS = ('0C:00:00:00:00:01', '0C:00:00:00:00:02', '0C:00:00:00:00:03', '0C:00:00:00:00:04')
SELFTEST_LONG_SECRET, SELFTEST_LONG_SECRET_NAME = '0987654321', 'selftest-long'
SELFTEST_LEAVE_AFTER_S = 1.0       # the phone leaves this long after a long secret starts
SELFTEST_PHONE, SELFTEST_STRANGER = 'F5:00:00:00:00:02', 'F5:00:00:00:00:03'
SELFTEST_WRONG_TOKEN = 'not-the-token'
SELFTEST_MOVE = (25, -5)
SUBSCRIBED_ALL = 'subscribed=3'


async def selftest():
    with tempfile.TemporaryDirectory(prefix=f'{APP_DIR_NAME}-selftest-') as state_dir:
        return await selftest_in(state_dir)


async def selftest_in(state_dir):
    # pylint: disable=import-outside-toplevel,too-many-locals,too-many-statements
    from bumble.controller import Controller
    from bumble.device import Peer
    from bumble.host import Host
    from bumble.link import LocalLink
    from bumble.core import ProtocolError
    from bumble.transport.common import AsyncPipeSink

    results = []

    def check(name, ok, detail=''):
        results.append(ok)
        print(f'{"PASS" if ok else "FAIL"} {name} {detail}'.rstrip(), flush=True)

    prepare_state_dir(state_dir)
    identity = load_or_create_identity(state_dir)
    check('identity is a random static address', int(identity['address'][:2], 16) & STATIC_RANDOM_TOP_BITS
          == STATIC_RANDOM_TOP_BITS, identity['address'])
    check('identity is kept between starts', load_or_create_identity(state_dir) == identity)
    check('identity file is private',
          os.stat(os.path.join(state_dir, IDENTITY_FILE)).st_mode & GROUP_OTHER_BITS == 0)
    token = secrets.token_hex(TOKEN_BYTES)

    link = LocalLink()
    chips = [Controller(f'C{i}', link=link, public_address=address) for i, address in enumerate(SELFTEST_CHIPS)]
    keystore = os.path.join(state_dir, KEYSTORE_FILE)
    device = make_device(DEFAULT_NAME, identity, keystore, chips[0], AsyncPipeSink(chips[0]))
    hid = HidRemote(device, state_dir, token)
    await device.power_on()
    await hid.load_bonds()
    server = await hid.serve(0)
    port = server.sockets[0].getsockname()[1]
    await hid.advertise(DEFAULT_NAME)

    async def raw(lines):
        reader, writer = await asyncio.open_connection(CONTROL_HOST, port)
        replies = []
        for line in lines:
            writer.write((line + '\n').encode())
            await writer.drain()
            replies.append((await reader.readline()).decode().strip())
        writer.close()
        return replies

    async def send(line):
        reply = (await raw([f'{AUTH_VERB} {token}', line]))[-1]
        await asyncio.sleep(SELFTEST_SETTLE_S)
        return reply

    check('control refuses a client without the token', (await raw(['status']))[0] == 'err auth')
    check('control refuses a wrong token', (await raw([f'{AUTH_VERB} {SELFTEST_WRONG_TOKEN}']))[0] == 'err auth')

    async def central(chip, address):
        host_device = Device(address=Address(address), host=Host(chip, AsyncPipeSink(chip)))
        host_device.pairing_config_factory = lambda _c: pairing.PairingConfig(
            sc=True, mitm=False, bonding=True, identity_address_type=pairing.PairingConfig.AddressType.RANDOM)
        await host_device.power_on()
        return host_device

    async def subscribe_all(peer, got):
        for characteristic in peer.get_characteristics_by_uuid(GATT_REPORT_CHARACTERISTIC):
            if characteristic.properties & Characteristic.Properties.NOTIFY:
                await peer.discover_descriptors(characteristic)
                reference = await peer.read_value(characteristic.get_descriptor(GATT_REPORT_REFERENCE_DESCRIPTOR))
                got.setdefault(reference[0], [])
                await peer.subscribe(characteristic, lambda v, rid=reference[0]: got[rid].append(bytes(v)))

    phone = await central(chips[1], SELFTEST_PHONE)
    connection = await phone.connect(Address(identity['address']))
    peer = Peer(connection)
    await peer.discover_services()
    await peer.discover_characteristics()
    report_map = peer.get_characteristics_by_uuid(GATT_REPORT_MAP_CHARACTERISTIC)[0]
    try:
        await peer.read_value(report_map)
        check('report map needs encryption', False, 'read without encryption worked')
    except Exception as error:  # pylint: disable=broad-except
        check('report map needs encryption', 'ENCRYPTION' in str(error).upper(), type(error).__name__)
    check('no keys before pairing', (await send('move 1 0')).startswith('err'))
    await connection.pair()
    check('encrypted after pairing', bool(connection.encryption))
    check('report map reads back whole', bytes(await peer.read_value(report_map)) == REPORT_MAP)
    got = {}
    await subscribe_all(peer, got)
    check('three input reports', sorted(got) == [MOUSE_ID, KEYBOARD_ID, CONSUMER_ID], str(sorted(got)))
    check('status counts the three subscriptions', SUBSCRIBED_ALL in await send('status'))

    def take(report_id):
        reports, got[report_id] = got.get(report_id, []), []
        return reports

    def signed(byte):
        return byte - (BYTE_MASK + 1) if byte > BYTE_MASK // 2 else byte

    check('move ok', await send(f'move {SELFTEST_MOVE[0]} {SELFTEST_MOVE[1]}') == 'ok')
    moves = take(MOUSE_ID)
    check('move sums up, in steps of 10 or less',
          sum(signed(r[1]) for r in moves) == SELFTEST_MOVE[0] and sum(signed(r[2]) for r in moves) == SELFTEST_MOVE[1]
          and all(abs(signed(r[1])) <= MOVE_STEP_DEFAULT and r[0] == BUTTONS_UP and len(r) == MOUSE_REPORT_SIZE
                  for r in moves), str(len(moves)))
    await send('click')
    check('click is down then up', [r[0] for r in take(MOUSE_ID)] == [BUTTON_LEFT, BUTTONS_UP])
    await send('key enter cmd+space')
    check('key enter, cmd+space', take(KEYBOARD_ID) == [bytes([0, 0, NAMED['enter'], 0, 0, 0, 0, 0]), bytes(8),
                                                        bytes([MODS['cmd'], 0, NAMED['space'], 0, 0, 0, 0, 0]),
                                                        bytes(8)])
    await send('type Ab1 ')
    check('type Ab1 and a space', take(KEYBOARD_ID) == [
        bytes([MODS['shift'], 0, ASCII['a'][0], 0, 0, 0, 0, 0]), bytes(8),
        bytes([0, 0, ASCII['b'][0], 0, 0, 0, 0, 0]), bytes(8),
        bytes([0, 0, ASCII['1'][0], 0, 0, 0, 0, 0]), bytes(8),
        bytes([0, 0, NAMED['space'], 0, 0, 0, 0, 0]), bytes(8)])
    secrets_dir = os.path.join(state_dir, SECRETS_DIR)
    write_private(os.path.join(secrets_dir, SELFTEST_SECRET_NAME), f'{SELFTEST_SECRET}\n')
    typed_at = asyncio.get_running_loop().time()
    check('typefile ok', await send(f'typefile {SELFTEST_SECRET_NAME}') == 'ok')
    typing_s = asyncio.get_running_loop().time() - typed_at - SELFTEST_SETTLE_S
    paced_s = len(SELFTEST_SECRET) * (TYPEFILE_HOLD_S + KEY_HOLD_S + TYPEFILE_GAP_S) * PACE_TOLERANCE
    check('typefile goes slowly (an older iPad dropped faster keys)', typing_s >= paced_s,
          f'{typing_s:.2f} s, at least {paced_s:.2f} s')
    check('typefile keys', take(KEYBOARD_ID) == [bytes([0, 0, ASCII[c][0], 0, 0, 0, 0, 0]) if i % 2 == 0 else bytes(8)
                                                 for c in SELFTEST_SECRET for i in range(2)])
    check('missing secret refused', (await send(f'typefile {SELFTEST_SECRET_NAME}.none')).startswith('err'))
    check('a path outside the secrets folder refused', (await send(f'typefile ../{IDENTITY_FILE}')).startswith('err')
          and not take(KEYBOARD_ID))
    open_secret = os.path.join(secrets_dir, SELFTEST_OPEN_SECRET_NAME)
    write_private(open_secret, f'{SELFTEST_SECRET}\n')
    os.chmod(open_secret, SELFTEST_OPEN_MODE)
    check('a secret others can read refused', (await send(f'typefile {SELFTEST_OPEN_SECRET_NAME}')).startswith('err')
          and not take(KEYBOARD_ID))
    await send('consumer e9')
    check('consumer e9', take(CONSUMER_ID) == [bytes([0xE9, 0]), bytes(CONSUMER_REPORT_SIZE)])
    check('unknown key refused', (await send('key nosuchkey')).startswith('err'))
    check('status names the target', f'target={SELFTEST_PHONE}' in await send('status'))

    # Advertising stops while a peer is connected, so a second peer can only come while the phone is away.
    await connection.disconnect()
    await asyncio.sleep(SELFTEST_LINK_WAIT_S)
    check('no target after disconnect', (await send('move 1 0')).startswith('err'))
    other = await central(chips[2], SELFTEST_STRANGER)
    other_connection = await asyncio.wait_for(other.connect(Address(identity['address'])), SELFTEST_CONNECT_TIMEOUT_S)
    other_peer = Peer(other_connection)
    await other_peer.discover_services()
    await other_peer.discover_characteristics()
    async def pairing_refused(peer_connection):
        try:
            await asyncio.wait_for(peer_connection.pair(), SELFTEST_CONNECT_TIMEOUT_S)
        except ProtocolError:
            return hid.bonded == {SELFTEST_PHONE}
        except TimeoutError:  # no answer is no refusal
            pass
        return False

    check('second peer cannot pair', await pairing_refused(other_connection))
    other_got = []
    for characteristic in other_peer.get_characteristics_by_uuid(GATT_REPORT_CHARACTERISTIC):
        if characteristic.properties & Characteristic.Properties.NOTIFY:
            await other_peer.subscribe(characteristic, other_got.append)
    status = await send('status')
    check('second peer, connected and subscribed, gets no reports',
          f'{SELFTEST_STRANGER} enc=0 {SUBSCRIBED_ALL}' in status and (await send('move 5 0')).startswith('err')
          and not other_got, status)
    await other_connection.disconnect()
    await asyncio.sleep(SELFTEST_LINK_WAIT_S)

    connection = await asyncio.wait_for(phone.connect(Address(identity['address'])), SELFTEST_CONNECT_TIMEOUT_S)
    await connection.encrypt()
    await asyncio.sleep(SELFTEST_SETTLE_S)
    peer = Peer(connection)
    await peer.discover_services()
    await peer.discover_characteristics()
    got = {}
    await subscribe_all(peer, got)
    check('reconnect with the stored bond', await send('move 3 0') == 'ok' and len(take(MOUSE_ID)) == 1)
    await connection.disconnect()
    await asyncio.sleep(SELFTEST_LINK_WAIT_S)

    # The device starts again on another radio, with the same state folder.
    server.close()
    await device.stop_advertising()
    link.remove_controller(chips[0])
    device = make_device(DEFAULT_NAME, identity, keystore, chips[3], AsyncPipeSink(chips[3]))
    hid = HidRemote(device, state_dir, token)
    await device.power_on()
    await hid.load_bonds()
    server = await hid.serve(0)
    port = server.sockets[0].getsockname()[1]
    check('the bond survives a restart on another radio', hid.bonded == {SELFTEST_PHONE}, str(sorted(hid.bonded)))
    check('bond file is private', os.stat(keystore).st_mode & GROUP_OTHER_BITS == 0)
    await hid.advertise(DEFAULT_NAME)
    other_connection = await asyncio.wait_for(other.connect(Address(identity['address'])), SELFTEST_CONNECT_TIMEOUT_S)
    check('no stranger can pair after it', await pairing_refused(other_connection))
    await other_connection.disconnect()
    await asyncio.sleep(SELFTEST_LINK_WAIT_S)

    async def join(host_device, reports, pair=False):
        joined = await asyncio.wait_for(host_device.connect(Address(identity['address'])), SELFTEST_CONNECT_TIMEOUT_S)
        await (joined.pair() if pair else joined.encrypt())
        await asyncio.sleep(SELFTEST_SETTLE_S)
        joined_peer = Peer(joined)
        await joined_peer.discover_services()
        await joined_peer.discover_characteristics()
        await subscribe_all(joined_peer, reports)
        return joined

    got = {}
    connection = await join(phone, got)
    check('the phone reconnects after it', await send('move 3 0') == 'ok' and len(take(MOUSE_ID)) == 1)

    # Two phones on one keyboard.
    hid.allow_pairing = True
    await hid.readvertise()
    second = {}
    await join(other, second, pair=True)
    check('--allow-pairing lets a second phone pair', hid.bonded == {SELFTEST_PHONE, SELFTEST_STRANGER})
    await send(f'target {SELFTEST_STRANGER}')
    await send('move 1 0')
    check('target picks the phone', len(second[MOUSE_ID]) == 1 and not take(MOUSE_ID))
    refused = await send(f'typefile {SELFTEST_SECRET_NAME} {SELFTEST_PHONE}')
    check('a secret for one phone is not typed to another', refused.startswith('err') and not second[KEYBOARD_ID])
    await send('target any')
    write_private(os.path.join(secrets_dir, SELFTEST_LONG_SECRET_NAME), SELFTEST_LONG_SECRET)
    typing = asyncio.ensure_future(send(f'typefile {SELFTEST_LONG_SECRET_NAME} {SELFTEST_PHONE}'))
    await asyncio.sleep(SELFTEST_LEAVE_AFTER_S)
    await connection.disconnect()
    reply = await typing
    check('a secret stops when its phone leaves, and does not go on to the other',
          reply.startswith('err') and bool(take(KEYBOARD_ID)) and not second[KEYBOARD_ID], reply)
    check('the other phone is the target by then', f'target={SELFTEST_STRANGER}' in await send('status'))

    server.close()
    passed = sum(results)
    print(f'selftest: {passed}/{len(results)} passed', flush=True)
    return passed == len(results)


def parse(argv):
    parser = argparse.ArgumentParser(description=__doc__.split('\n', 1)[0])
    sub = parser.add_subparsers(dest='mode', required=True)
    run_parser = sub.add_parser('run')
    run_parser.add_argument('transport')
    run_parser.add_argument('--state-dir', help=f'default ~/.config/{APP_DIR_NAME}')
    run_parser.add_argument('--port', type=int, default=DEFAULT_PORT)
    run_parser.add_argument('--name', default=DEFAULT_NAME)
    run_parser.add_argument('--appearance', choices=('keyboard', 'mouse'), default='keyboard')
    run_parser.add_argument('--allow-pairing', action='store_true', help='let another phone pair (bonds stay)')
    run_parser.add_argument('--target', help='only this bonded phone gets the reports')
    sub.add_parser('selftest')
    return parser.parse_args(argv)


def main(argv=None):
    logging.basicConfig(level=os.environ.get('BUMBLE_IOS_REMOTE_LOGLEVEL', 'WARNING'))
    args = parse(argv)
    if args.mode == 'selftest':
        return 0 if asyncio.run(selftest()) else 1
    if running_as_root():
        print('err: do not run this as root; README.md shows how to give it the one right it needs', file=sys.stderr)
        return 1
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run(args))
    return 0


if __name__ == '__main__':
    sys.exit(main())
