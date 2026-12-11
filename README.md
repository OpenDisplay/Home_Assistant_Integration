# OpenDisplay integration for Home Assistant

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg?style=for-the-badge)](https://github.com/hacs/integration)
[![GitHub release (latest by date)](https://img.shields.io/github/v/release/OpenDisplay/Home_Assistant_Integration?style=for-the-badge)](https://github.com/OpenDisplay/Home_Assistant_Integration/releases)
[![GitHub issues](https://img.shields.io/github/issues/OpenDisplay/Home_Assistant_Integration?style=for-the-badge)](https://github.com/OpenDisplay/Home_Assistant_Integration/issues)
![Discord](https://img.shields.io/discord/1453066942544875593?style=for-the-badge)



Home Assistant Integration for the [OpenDisplay](https://opendisplay.org/) project, enabling control and monitoring of E-Paper displays through Home Assistant.

<p align="center">
  <img src="https://raw.githubusercontent.com/OpenDisplay/Home_Assistant_Integration/main/docs/images/opendisplay-426-mono-kit.jpg" alt="OpenDisplay 4.26&quot; mono kit" width="45%">
  <img src="https://raw.githubusercontent.com/OpenDisplay/Home_Assistant_Integration/main/docs/images/opendisplay-73-color-kit.jpg" alt="OpenDisplay 7.3&quot; colour kit" width="45%">
</p>

<p align="center"><sub>The OpenDisplay 4.26&quot; mono and 7.3&quot; colour kits</sub></p>

## Requirements

- Home Assistant **2026.7.0** or newer
- A Bluetooth adapter, or an ESPHome Bluetooth proxy
- An OpenDisplay-compatible board and panel. See the
  [compatibility guide](https://opendisplay.org/firmware/seeed_display_compatibility.html)

## What you get

Each device is set up over Bluetooth and appears with:

| | |
|---|---|
| **Display content** | an image entity showing the last frame sent, or the one queued for a sleeping tag |
| **Sensors** | temperature, humidity (on tags with an SHT40), battery level and voltage, signal strength, last seen |
| **Buttons and touch** | event entities for physical buttons and touch controllers |
| **Firmware** | an update entity that flashes new firmware over Bluetooth |
| **Status** | whether the device is in Bluetooth range, whether content is waiting to be delivered, and whether WiFi delivery is in use |

and these actions:

| action | |
|---|---|
| `opendisplay.drawcustom` | compose a frame from text, shapes, icons, QR codes, images, plots and progress bars |
| `opendisplay.upload_image` | send an existing image, from a local file or a URL |
| `opendisplay.activate_led` | flash the on-board LED in a colour sequence |
| `opendisplay.activate_buzzer` | play a tone |
| `opendisplay.play_melody` | play a sequence of notes |
| `opendisplay.write_nfc` | write a URL, text, MIME record or Home Assistant tag to the NFC chip |

**Battery-powered tags are handled properly.** A deep-sleeping tag is dark most
of the time, so content sent to one is queued and delivered the next time it
wakes, rather than failing. The image entity shows the queued frame straight
away and marks it as pending until it lands.

**WiFi-capable tags deliver over the LAN** when the device has recently
announced itself over mDNS, falling back to Bluetooth otherwise.

## This integration and the one built into Home Assistant

Home Assistant ships its own
[OpenDisplay integration](https://www.home-assistant.io/integrations/opendisplay),
which works out of the box. This repository is a separate custom integration,
installed through the Marketplace (or HACS before Home Assistant 2026.11), that
covers more of what the devices can do. Both use the
domain `opendisplay`, so installing this one replaces the built-in one, and Home
Assistant logs its usual warning about a custom integration that it has not tested.
That warning is expected.

| | Built into Home Assistant | This integration (Marketplace) |
|---|---|---|
| `upload_image` action | ✅ | ✅ |
| Temperature, battery and other sensors | Flex boards only | ✅ |
| Button and touch events | Flex boards only | Flex boards only |
| `drawcustom` action | ❌ | ✅ |
| LED, buzzer, melody and NFC actions | ❌ | ✅ |
| Image entity showing the last frame sent | ❌ | ✅ |
| Firmware update entity | ❌ | Flex boards only |
| Installing firmware from Home Assistant | ❌ | Silicon Labs (EFR32BG22) boards only |
| Queued delivery to deep-sleeping tags | ❌ | ✅ |
| Delivery over WiFi | ❌ | ✅ |
| When library updates arrive | With Home Assistant releases | With this integration's releases |

Compared against Home Assistant's `dev` branch in November 2026. The built-in
integration changes with each Home Assistant release, so check its documentation
for the current state.

**Use this integration** if you want to compose frames with `drawcustom`, have
battery-powered tags that sleep, or want firmware updates from Home Assistant on a
supported board.

**Stay with the built-in integration** if sending images with `upload_image` is all
you need and you would rather not manage a custom integration.

## Installation

### Option 1: Marketplace (recommended)
From Home Assistant 2026.11, HACS is built into Home Assistant as the
**Marketplace**, under **Settings**. Existing HACS installs move over on their own
the first time 2026.11 starts, so if you installed this integration through HACS it
keeps updating from the Marketplace. On earlier versions of Home Assistant, install
it through HACS instead. The button below opens the repository in either one.

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=OpenDisplay&repository=Home_Assistant_Integration)

### Option 2: Manual
1. Download the `opendisplay` folder from the [latest release](https://github.com/OpenDisplay/Home_Assistant_Integration/releases/latest)
2. Copy it to your [`custom_components` folder](https://developers.home-assistant.io/docs/creating_integration_file_structure/#where-home-assistant-looks-for-integrations)
3. Restart Home Assistant

## Configuration

Devices are discovered automatically once they are in range, over Bluetooth or
over mDNS if they are on WiFi. Confirm the discovery to add one.

If a device has encryption enabled you are asked for its 32-character key: the
firmware 2.x key, or on firmware 3.0 the key of a claimed display. Home Assistant
prompts you again if the key is ever rejected.

A display that had encryption on in 2.x keeps its key through the update to 3.0.
On the first connection Home Assistant replaces that key with a new one the
display generates, because 2.x keys are often weak or were shared in links. A
repair then shows the new key once, for other apps that use the display.

A display updated from 2.x to 3.0 over Bluetooth keeps its old configuration,
which has no drive data for its panel, so it draws nothing. Home Assistant then
shows a repair and refuses uploads to it (a dry run still previews). The
repair's **Fix** adds the drive data from the OpenDisplay panel database and
keeps the rest of the configuration. It first saves a backup of the old
configuration, without its key, WiFi password and FindMy keys, in
`opendisplay/backups` in the configuration folder. The display must be awake
and in range. When the drive data has not been confirmed on that panel yet, the
repair says so before writing.

The firmware update entity follows the firmware a display runs. On 2.x it
offers that chip's 2.x releases; only BG22 displays install over Bluetooth. On
3.x it offers releases of
[Firmware_Unified](https://github.com/OpenDisplay/Firmware_Unified/releases)
and installs them over Bluetooth on every board the release builds, ESP32
included. The display reports its board, which names the file to take, and the
file is checked against the release manifest first. This needs firmware 3.1 or
newer, which reports the board; a display on 3.0 has no update entity until it
is moved to 3.1 once with the web flasher or `opendisplay update --board`. The
move from 2.x to firmware 3 is offered where the latest release can do it over
Bluetooth (today a BG22) and has drive data for the display's panel: the update
shows a warning, and after it the display stays blank until you confirm the
repair "cannot draw its panel" (Settings → Repairs), which adds that drive data.
A display with a 2.x key takes it along; on the first
connection to firmware 3 Home Assistant replaces it with a new key the display
generates, so other clients (the web tool, another computer) then need the new
key. Other moves (ESP32, nRF) need
USB and are done outside Home Assistant. nRF displays return to
their old firmware if the new one does not start; a BG22 waits in its
bootloader for another try instead.

Each device has options, under **Configure** on the device page:

| option | |
|---|---|
| **Sleep mode** | whether to treat the tag as deep-sleeping. `Automatic` follows the device's own power configuration |
| **Missed cycles** | how many wakes may be missed before entities are marked unavailable |
| **Queue timeout** | how long queued content waits for a wake before it expires |
| **Probe before queueing** | try a quick connection first, so content reaches an awake tag immediately |

## Usage

In the UI the device picker fills these in for you. In YAML, replace
`YOUR_DEVICE_ID` with the device's id.

`drawcustom` takes a **target**, so one call can draw to several devices, or to
a whole area or label. The other actions take a single `device_id` field.

### Draw a frame

`payload` is a list of elements drawn in order: text, shapes, icons, QR codes,
images, plots and progress bars.

```yaml
action: opendisplay.drawcustom
target:
  device_id: YOUR_DEVICE_ID
data:
  payload:
    - type: text
      value: Hello World!
      x: 10
      y: 10
      size: 40
      color: red
```

Templates are rendered, so a frame can show live state:

```yaml
action: opendisplay.drawcustom
target:
  device_id: YOUR_DEVICE_ID
data:
  payload:
    - type: text
      value: "Temperature: {{ states('sensor.temperature') }}°C"
      x: 10
      y: 10
      size: 24
    - type: progress_bar
      x_start: 10
      y_start: 50
      x_end: 180
      y_end: 70
      progress: "{{ states('sensor.battery') | int }}"
      show_percentage: true
    - type: icon
      value: mdi:battery-70
      x: 190
      y: 60
      size: 24
```

Every element type and field is documented in
[the drawcustom guide](docs/drawcustom/supported_types.md).

### Send an existing image

```yaml
action: opendisplay.upload_image
data:
  device_id: YOUR_DEVICE_ID
  image:
    media_content_id: media-source://media_source/local/weather.png
    media_content_type: image/png
```

### Flash the LED

Up to three colour steps run in sequence. Set a step's `flash_count` to 0 to
skip it.

```yaml
action: opendisplay.activate_led
data:
  device_id: YOUR_DEVICE_ID
  brightness: 8
  color1: [255, 0, 0]
  flash_count1: 3
  repeats: 2
```

### Make a sound

```yaml
action: opendisplay.activate_buzzer
data:
  device_id: YOUR_DEVICE_ID
  frequency_hz: 1000
  duration_ms: 200
```

Or play a melody, as note names with optional durations:

```yaml
action: opendisplay.play_melody
data:
  device_id: YOUR_DEVICE_ID
  notes: C4 E4 G4 C5
  tempo: 120
```

### Write the NFC tag

`record_type` is `url`, `text`, `mime`, or `ha_tag` to write a Home Assistant
tag that a phone can scan to trigger automations.

```yaml
action: opendisplay.write_nfc
data:
  device_id: YOUR_DEVICE_ID
  record_type: url
  content: https://www.home-assistant.io/
```

## Translations

The integration is available in Czech, Dutch, English, French, German, Italian,
Polish, Portuguese (European and Brazilian), and Spanish.

English is written by hand. **Every other language is machine-translated** and
has not been reviewed by a native speaker, so expect the occasional awkward or
plainly wrong phrasing. Corrections are very welcome, and they stick:

- Edit the relevant file in `custom_components/opendisplay/translations/` and
  open a pull request. There is no need to touch anything else.
- **Your wording will not be overwritten.** The translation workflow records a
  fingerprint of what it generated, so it can tell its own output from a human
  edit. Once you have corrected a string it is treated as yours. If the English
  source later changes, the workflow flags the string for review rather than
  replacing your version.

One style note if you are correcting a string: translations deliberately avoid
the familiar/polite distinction (German du/Sie, French tu/vous, and so on) by
using impersonal phrasing, such as infinitives for instructions. Please keep
that style.

Missing a language? Open an issue and we will add it.

See [CONTRIBUTING.md](CONTRIBUTING.md) for how the translation
workflow is maintained.

## Contributing

Pull requests are encouraged, and bug reports and feature requests are welcome.
See [CONTRIBUTING.md](CONTRIBUTING.md) for the commit conventions and
maintainer notes, or join the
[Discord server](https://discord.com/invite/tw48NCrRxH) to discuss ideas and
get help.
