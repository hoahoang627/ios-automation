# Credits

**[Bumble](https://github.com/google/bumble)** (Apache License 2.0) is the Bluetooth stack. It is installed as a
dependency, not copied here. Its `examples/keyboard.py` is a simpler HID keyboard to learn from.

**[pymobiledevice3](https://github.com/doronz88/pymobiledevice3)** (GPL-3.0) is optional: `remote.py` uses it, if you
installed it yourself, to read the phone's lock state (`--udid`) and to take a picture of the screen (`screenshot`), and
`drive.py` for pictures and app starts. It is not included here.

**[Tesseract](https://github.com/tesseract-ocr/tesseract)** (Apache-2.0) and **[Pillow](https://github.com/python-pillow/Pillow)**
(MIT-CMU) are used by `drive.py`, if you installed them.
