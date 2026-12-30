# Control an iPhone or iPad from Linux over Bluetooth

**bumble-ios-remote** turns any Linux laptop or PC into a Bluetooth keyboard and mouse for an iPhone or iPad. Your Python or
shell scripts type, click, find buttons by their text, take screenshots, and lock or unlock the device. No Mac, no jailbreak
and no app on the phone. It is meant for testing and automating **your own** devices.

- **iOS automation from Linux:** keys, text, pointer, clicks, swipes, Home and Power, from the command line.
- **Click by text:** `drive.py` reads the screen with Tesseract OCR on your computer, finds "Settings" or "Bluetooth" and
  clicks it. No AI service.
- **Any Bluetooth adapter:** built in or USB. An ESP32-S3 board works too.
- **Private by design:** encrypted link, only paired phones, passcodes stay in a file that only you can read.

It is a Bluetooth LE HID device (HID over GATT) written in Python with [Bumble](https://github.com/google/bumble).

## How it works

![Your script calls remote.py, which sends commands to hid_remote.py; that sends key presses through a Bluetooth radio to the iPhone or iPad](docs/architecture.svg)

1. `hid_remote.py` runs all the time. To the phone it looks like a normal Bluetooth keyboard and mouse.
2. The phone pairs with it once, in Settings > Bluetooth.
3. Your script calls `remote.py`, for example `remote.py send key enter`. It passes the command on, with a token that proves
   it may.
4. `hid_remote.py` turns the command into key presses and sends them to the phone over encrypted Bluetooth.
5. To unlock, it wakes the phone, opens the passcode screen and types the passcode from a file that only you can read.

## What you need

- Python 3.11 or newer on Linux.
- Any Bluetooth adapter: the one in your laptop or PC, or an ordinary USB Bluetooth adapter. Only its Bluetooth LE part is
  used, which every adapter since Bluetooth 4.0 has. No special hardware is needed.

Optional: an ESP32-S3 board can be the Bluetooth adapter instead ([esp32-hci-bridge](esp32-hci-bridge/README.md)). The
computer's own Bluetooth then stays free, and no extra right is needed.

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python hid_remote.py selftest     # no radio needed
```

## Start it

BlueZ, Linux's own Bluetooth service, has to let go of the adapter first, and Linux asks for the `net_admin` right. The
program refuses to run as root, so give it that one right. (`net_admin` is about all network settings, not only Bluetooth.)

```bash
sudo systemctl stop bluetooth
sudo rfkill unblock bluetooth
sudo hciconfig hci0 down
sudo setpriv --reuid "$(id -u)" --regid "$(id -g)" --init-groups \
     --inh-caps=-all,+net_admin --ambient-caps=-all,+net_admin --bounding-set=-all,+net_admin --no-new-privs \
     env HOME="$HOME" .venv/bin/python hid_remote.py run hci-socket:0
```

With more than one adapter, `hciconfig` lists them; for `hci1` use `hciconfig hci1 down` and `hci-socket:1`. BlueZ can then
keep the other one: leave out `systemctl stop bluetooth` and take only this one down, right before you start the program.
Afterwards: `sudo systemctl start bluetooth`. (`hciconfig` is in the package `bluez-deprecated` on some systems.)

With the optional ESP32-S3 board, one line is enough:

```bash
.venv/bin/python hid_remote.py run serial:/dev/ttyACM0,1000000
```

## Pair the phone

On the phone open Settings > Bluetooth, turn Bluetooth off and on (a new keyboard often shows only after that), tap
**Bumble Keyboard** and tap Pair. Then check that it is your phone that paired. `target=` must show the address that the
phone shows in Settings > General > About > Bluetooth (it may end in `/P`, which is not part of the address):

```bash
.venv/bin/python remote.py wait-ready
```

The first phone that pairs is the only one that can, until you start with `--allow-pairing`. If the wrong phone paired, stop
the program, delete `~/.config/bumble-ios-remote/keystore.json` and pair again (on a phone that was paired before, tap
"Forget This Device" first). The pointer shows on the phone only while AssistiveTouch is on.

## Use it

```bash
.venv/bin/python remote.py send key cmd+space
.venv/bin/python remote.py send type "hello"
.venv/bin/python remote.py send consumer 40 100     # Home
.venv/bin/python remote.py send move 50 20
.venv/bin/python remote.py send click
.venv/bin/python remote.py lock
```

All commands are listed at the top of [hid_remote.py](hid_remote.py).

To click at a place, start from the corner. On an iPad, going to the corner can open Notification Centre, so press Home
before you move and click:

```bash
.venv/bin/python remote.py send home                # pointer into the top-left corner
.venv/bin/python remote.py send consumer 40 100     # Home closes Notification Centre
.venv/bin/python remote.py send move 559 1022       # how far depends on the device: check with a screenshot
.venv/bin/python remote.py send click
```

### See the screen

Bluetooth only sends keys and clicks. To see what they did, connect the phone by USB and take a picture:

```bash
.venv/bin/pip install pymobiledevice3
.venv/bin/python remote.py screenshot --udid <your device's UDID> phone.png
```

[pymobiledevice3](https://github.com/doronz88/pymobiledevice3) is a separate tool (GPL-3.0). The phone must have
Developer Mode on (Settings > Privacy & Security; `pymobiledevice3 amfi reveal-developer-mode` shows the switch if it is
missing) and trust the computer: tap Trust when it asks, the first time you connect it. Only you can read the saved file, because a screen can show private things.

### Click by text

`drive.py` finds a button by the words on it, moves the pointer there and clicks. You don't measure anything:

```bash
sudo apt install tesseract-ocr
.venv/bin/pip install pymobiledevice3 pillow
.venv/bin/python drive.py --udid <your device's UDID> \
    "app:com.apple.Preferences; tapx:General; wait:Software Update; tapx:About; screenshot:about"
```

The words are read by [Tesseract](https://github.com/tesseract-ocr/tesseract), a text recognition program that runs on your
computer. No AI service is used and no picture leaves the computer. Before every click it looks where the pointer is and whether
the page has changed; if it isn't sure, it clicks nothing. (`click:X,Y`, `back` and `icon` click at a place, not on a text.)

Other steps: `tap`, `tapif`, `icon` (an app on the home screen), `click:X,Y`, `back`, `swipe`, `type`, `key`, `home`, `labels` (what it can read on the screen) and
more, listed at the top of [drive.py](drive.py). Limits: it can't find buttons that have only a symbol (use `click:X,Y`), and iPadOS
hides the pointer while an alert is open, so there it clicks nothing (try `key:enter`).

### Unlock your own test device

Put the passcode in a file that only you can read. This way it is not shown and not kept in the shell's history:

```bash
bash -c 'umask 077; D=~/.config/bumble-ios-remote/secrets; mkdir -p "$D"
         read -rsp "Passcode: " P; printf "%s\n" "$P" > "$D/my-phone"'
.venv/bin/python remote.py unlock --secret my-phone --udid <your device's UDID>
```

`--udid` reads the lock state over USB with [pymobiledevice3](https://github.com/doronz88/pymobiledevice3)
(`pip install pymobiledevice3`, written for version 11.71; the phone must trust the computer). It looks at the start and
again right before typing. If the phone is unlocked, nothing is typed.
Without USB, use `--assume-locked`, but only when you can see that the phone is locked: on an unlocked phone the passcode
would be typed into the open app.

A phone that restarted, or was locked for days, turns USB data off until it is unlocked. `--udid` then can't read the lock
state and types nothing. Unlock it with `--assume-locked` when you are sure it is locked; USB comes back after that.

The passcode is typed once per run. If it fails, look at the phone before trying again, because iOS locks out after wrong
tries. This is for passcodes of 4 or 6 digits, which iOS accepts without Enter.

`remote.py type-pin --secret my-phone` types it into a passcode prompt that is already open, for example the one iOS
shows before UI automation. It can't check that the prompt is there, so look first.

## Security

- The control port listens on this computer only and needs a token that changes at every start. Other accounts and web
  pages can't use it. A program running as *you* can read the token, so it can use it.
- Passcodes are read only from `~/.config/bumble-ios-remote/secrets/`, and only when no other account can read the file.
  They are not logged, and the program refuses to type one while Bumble's debug log or packet capture is on, because
  those record every key. They are plain text on disk: use this for test devices.
- Keys go only to a bonded phone over an encrypted link. Pairing is "Just Works", as for many keyboards: there is no code
  to compare, so pair where you trust the surroundings.
- A passcode goes to one phone from the first digit to the last. If that phone leaves, the typing stops. With more than one
  bonded phone, pick the one that gets the keys: `hid_remote.py run ... --target ADDR`, or `remote.py send target ADDR`
  while it runs. `remote.py unlock --target ADDR` only checks: it types nothing if another phone is picked.
- Every install makes its own Bluetooth address and key, and the pairing stays when you change the radio. Don't share `~/.config/bumble-ios-remote`.

## Questions

**Can I automate an iPhone without a Mac?** Yes. Everything here runs on Linux. The phone sees a normal Bluetooth keyboard and
mouse.

**Does it need a jailbreak or an app on the phone?** No. For screenshots and click by text the phone needs Developer Mode and a
USB cable; keys and pointer need neither.

**How is it different from Appium?** Appium drives iOS through WebDriverAgent, a test app that has to be signed and installed on
the phone. Here nothing is installed; in return it sees only what is on the screen, not the app's elements.

**Can it unlock a phone?** Only with the passcode you give it, on a phone that you paired. It types the passcode once and does
not guess.

## What is tested

- `python -m unittest discover -s tests`: the client, the secrets rules, both programs together, and the self-test (Bumble
  devices on a virtual link). Run it without `BUMBLE_SNOOPER` and without debug logging: with them no secret is typed.
- On real devices during development, in 169 recorded runs with about 2,900 commands: iPhone 14 Pro Max, iPhone 18 Pro
  Max and iPad (9th generation), on iOS and iPadOS 27.
  Pairing, reconnecting (2 to 3 seconds), typing, pointer and click, `lock`, `unlock` with one passcode try, and `screenshot`.
- With a computer's own adapter, an ordinary USB Bluetooth adapter (Realtek RTL8761B) and the ESP32-S3 board. The `setpriv` command above gives `net_admin` and
  nothing else, and opens the adapter as a normal user.
- `drive.py` with a real iPad (9th generation, iPadOS 27.2): an app icon, buttons in Settings, back and swipe. Its text reading
  was checked on 48 pictures of iPhone and iPad screens.
- Keys typed too fast get lost on older devices, so passcodes are typed slowly (`TYPEFILE_HOLD_S`, `TYPEFILE_GAP_S`).

## Licence

[MIT](LICENSE). The projects it uses are in [CREDITS.md](CREDITS.md).
