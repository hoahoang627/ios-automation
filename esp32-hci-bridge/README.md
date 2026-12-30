# An ESP32-S3 as a Bluetooth adapter for Bumble

The sketch starts only the chip's Bluetooth controller and passes HCI packets over its USB serial port. Bumble on the
computer does the rest. The computer's own Bluetooth is not touched, and no special rights are needed beyond the serial
port (on most Linux systems: be in the `dialout` group).

Built with [arduino-cli](https://arduino.github.io/arduino-cli/) and the `esp32:esp32` core 3.3.12, for an
ESP32-S3-WROOM-1 (N16R8) board with a native USB port:

```bash
FQBN="esp32:esp32:esp32s3:USBMode=default,CDCOnBoot=cdc,FlashSize=8M,PSRAM=opi,PartitionScheme=default_8MB"
arduino-cli compile -b "$FQBN" --output-dir build .
arduino-cli upload  -b "$FQBN" -p /dev/ttyACM0 --input-dir build .
```

Then: `python hid_remote.py run serial:/dev/ttyACM0,1000000` (`/dev/serial/by-id/...` is steadier than `ttyACM0`).

- Never open the port at 1200 baud: that restarts the board into its bootloader.
- If a sketch crashes at start, the native USB port disappears. Flash over the board's UART port, or hold BOOT while
  pressing RESET.
- `btInUse()` must return true in the sketch. Without it the Arduino core frees the Bluetooth memory before `setup()`
  and the board restarts over and over.
