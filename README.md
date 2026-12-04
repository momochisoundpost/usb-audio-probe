# usb-audio-probe

Cross-platform USB Audio Class (UAC 1.0, UAC 2.0, and UAC 3.0) hardware profiler for driver development, reverse engineering, and AI-assisted driver porting.

Zero third-party Python dependencies — runs on **Python 3.10+** standard library only.

## Features

- **Full Descriptor Parser:** Decodes UAC 1.0, UAC 2.0, and UAC 3.0 AudioControl/AudioStreaming descriptors, topology graphs, HID report descriptors, MIDI/DFU/vendor interfaces, and preserves unknown descriptor blocks verbatim in hex.
- **Architecture & Quirk Analyzer:** Classifies streaming sync models (Async/Explicit Feedback, Implicit Feedback, Synchronous OUT / Async IN, Adaptive), fingerprints common USB audio chipsets (XMOS, C-Media, Comtrue, Savitech, Realtek, Conexant/Synaptics), detects DSD (DoP & Native) and hidden vendor/HID/DFU capabilities.
- **Read-Only EP0 Control Prober:** Dynamically walks parsed UAC entities (Clock Sources/Selectors/Multipliers, Feature Units, Mixers, Selectors) using strictly read-only IN requests. Optional `--vendor-probe` enables read-only Extension Unit, HID Feature Report, and DFU status queries.
- **OS Audio Stack Probing:**
  - **Linux:** Captures ALSA `/proc/asound` cards, `stream*` status, and sysfs bound drivers *before* detaching `snd-usb-audio`, then runs an optional `libusb-1.0` 8-URB active isochronous & clock-drift probe with signal-safe kernel driver reattach.
  - **Windows:** Enumerates USB descriptors via SetupAPI + Hub IOCTLs, HID caps via `hid.dll`, Kernel Streaming (KS) volume/mute/pin properties, WASAPI format matrix & exclusive-mode clock drift, and optional WinUSB EP0 probing (`--winusb`).
- **AI-Ready Dossiers:** Emits both a versioned JSON sidecar (`schema_version: "1.0"`) and an 8-section Markdown report (with Mermaid topology graph) that can be re-rendered offline via `--from-dump`.

## Quickstart

### Interactive Mode (TTY)

Run with no target flags in an interactive terminal to pick a connected USB audio device (or enter a `VID:PID` manually):

```bash
python -m usb_audio_probe
```

### Non-Interactive CLI (Scripts & AI Agents)

```bash
# List detected USB audio devices
python -m usb_audio_probe --list

# Quick descriptor + OS stack + EP0 probe (skip active isoch streaming)
python -m usb_audio_probe --vid 0x0D8C --pid 0x0270 --quick --out-dir ./reports

# Deep probe with custom sample rates and drift duration
python -m usb_audio_probe --vid 0D8C --pid 0270 --rates 44100,48000,96000 --drift-seconds 10

# Enable opt-in read-only vendor Extension Unit / HID Feature / DFU status queries
python -m usb_audio_probe --vid 20B1 --pid 3008 --vendor-probe

# Re-render Markdown offline from an existing JSON dossier
python -m usb_audio_probe --from-dump ./reports/ds-orca-mk3-0d8c-0270.json

# Run built-in offline self-test suite
python -m usb_audio_probe --self-test
```

## CLI Flags

| Flag | Description |
|---|---|
| `--list` | List detected USB audio devices and exit. |
| `--vid <hex>` / `--pid <hex>` | Target USB Vendor ID and Product ID (accepts `0x0D8C` or `0D8C`). |
| `--bus <int>` / `--addr <int>` | Disambiguate identical devices by USB bus/address. |
| `--out-dir <dir>` | Directory for `<slug>.json` and `<slug>.md` (default: `./reports`). |
| `--report <path>` | Explicit output path for the Markdown report. |
| `--json <path>` | Explicit output path for the JSON dossier. |
| `--quick`, `--no-isoch` | Skip active isochronous streaming and clock-drift measurement. |
| `--drift-seconds <float>` | Full-duplex drift measurement duration (default: `10` Linux, `15` Windows). |
| `--rates <csv>` | Comma-separated sample rates in Hz (e.g. `44100,48000,96000`). |
| `--vendor-probe` | Opt-in read-only probing of Extension Units, HID Feature Reports, and DFU status. |
| `--winusb` | Probe EP0 via WinUSB on Windows (when device is bound to WinUSB). |
| `--winusb-guid <guid>` | Custom WinUSB `DeviceInterfaceGUID` on Windows. |
| `--from-dump <path.json>` | Load an existing JSON dossier and re-render its Markdown report offline. |
| `--self-test` | Run the offline `unittest` suite and exit (`0` = pass, `1` = fail). |

## Platform Notes

- **Linux:** Requires `libusb-1.0.so.0` installed on the system. Reading descriptors and `/proc/asound` works for users with USB device read access; active isochronous streaming requires `sudo` / `root` so `libusb` can temporarily detach `snd-usb-audio` and reattach it on exit (`finally` + `SIGINT`/`SIGTERM` cleanup).
- **Windows:** Runs without replacing the inbox audio driver (`usbaudio2.sys` / `usbaudio.sys`) for descriptor, HID, KS, and WASAPI probing. Raw EP0 control transfers require a WinUSB-bound interface (`--winusb`).

## Development & Testing

```bash
python -m unittest discover -s tests -v
python -m usb_audio_probe --self-test
```
