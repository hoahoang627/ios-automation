// The ESP32-S3 board as a plain Bluetooth LE adapter: HCI H4 packets between the USB serial port (the OTG
// port, /dev/ttyACM*) and the chip's own Bluetooth controller (VHCI). No host stack and no Wi-Fi run here:
// bumble on the computer is the host (serial:/dev/serial/by-id/...).
//
// A serial port, not the USB Bluetooth class, so BlueZ never takes it as another hciN.
// Never open the port at 1200 baud: that drops the board into its bootloader (how it is flashed).

#include <Arduino.h>
#include "esp_bt.h"
#include "freertos/stream_buffer.h"

// Without this the core frees the Bluetooth controller's memory before setup() (esp32-hal-misc.c,
// initArduino: btMemRelease when no BLE library is linked), and the controller start then crashes the board.
extern "C" bool btInUse() { return true; }

static const size_t TO_HOST_BYTES = 16384;  // controller -> computer, drained by loop()
static StreamBufferHandle_t toHost;
static volatile uint32_t droppedToHost;

static void onSendAvailable() {}

// Called from the controller's task with one whole H4 packet (its type byte first). Never blocks.
static int onControllerPacket(uint8_t *data, uint16_t len) {
  if (xStreamBufferSpacesAvailable(toHost) < len || xStreamBufferSend(toHost, data, len, 0) != len) droppedToHost++;
  return 0;
}

static esp_vhci_host_callback_t vhciCallbacks = {onSendAvailable, onControllerPacket};

// computer -> controller: one H4 packet at a time
static uint8_t packet[5 + 1024];
static size_t have, want;  // bytes so far, and the bytes this packet needs
static bool headerDone;

static size_t headerSize(uint8_t type) {
  switch (type) {
    case 0x01: return 1 + 3;  // command: opcode 2, length 1
    case 0x02: return 1 + 4;  // ACL: handle 2, length 2
    case 0x03: return 1 + 3;  // SCO: handle 2, length 1
    case 0x05: return 1 + 4;  // ISO: handle 2, length 2 (14 bits)
    default: return 0;
  }
}

static size_t payloadSize() {
  switch (packet[0]) {
    case 0x01: return packet[3];
    case 0x03: return packet[3];
    case 0x02: return packet[3] | (packet[4] << 8);
    case 0x05: return (packet[3] | (packet[4] << 8)) & 0x3fff;
    default: return 0;
  }
}

static void sendToController() {
  for (int i = 0; i < 200 && !esp_vhci_host_check_send_available(); i++) delay(1);
  esp_vhci_host_send_packet(packet, have);
}

void setup() {
  Serial.setRxBufferSize(4096);
  Serial.begin(1000000);  // USB CDC: the baud rate is not used, but 1200 would reset into the bootloader
  toHost = xStreamBufferCreate(TO_HOST_BYTES, 1);
  esp_bt_controller_config_t config = BT_CONTROLLER_INIT_CONFIG_DEFAULT();
  if (esp_bt_controller_init(&config) == ESP_OK && esp_bt_controller_enable(ESP_BT_MODE_BLE) == ESP_OK)
    esp_vhci_host_register_callback(&vhciCallbacks);
}

void loop() {
  static uint8_t out[512];
  size_t n;
  while ((n = xStreamBufferReceive(toHost, out, sizeof out, 0)) > 0) Serial.write(out, n);

  while (Serial.available()) {
    uint8_t byte = Serial.read();
    if (have == 0) {
      want = headerSize(byte);
      if (!want) continue;  // not a packet start: skip until one is
      headerDone = false;
    }
    packet[have++] = byte;
    if (!headerDone && have == want) {
      headerDone = true;
      want += payloadSize();
      if (want > sizeof packet) { have = 0; continue; }  // too long for any LE packet: drop it
    }
    if (headerDone && have == want) {
      sendToController();
      have = 0;
    }
  }
  delay(1);
}
