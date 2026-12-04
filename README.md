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

## Installation

Zero third-party Python dependencies — only **Python 3.10+** is required.

```bash
git clone https://github.com/momochisoundpost/usb-audio-probe.git
cd usb-audio-probe

# Verify offline self-tests
python -m usb_audio_probe --self-test

# Optional: install `usb-audio-probe` CLI entry point
pip install -e . --no-build-isolation --no-deps
```

### Linux Deep-Probe Setup (Recommended)

Elevated Linux provides the deepest hardware visibility (raw EP0 entity walks, raw HID Report Descriptors, live 8-URB isochronous streaming, explicit/implicit feedback decoding, and real clock drift):

```bash
# Debian / Ubuntu
sudo apt install libusb-1.0-0

# Arch / Fedora
# sudo pacman -S libusb
# sudo dnf install libusb1

# Run deep probe (detaches snd-usb-audio safely and reattaches on exit/Ctrl-C)
sudo python3 -m usb_audio_probe
```

### Windows Setup

Works out of the box on Windows 10/11 (and Windows 7/8.1 with Python 3.10+) with **no driver replacement** needed for Hub IOCTL descriptors, multi-TLC `hid.dll` caps, KS topology, and WASAPI format/rate-switch/drift probing:

```powershell
python -m usb_audio_probe
```

*(Optional: if the interface is already bound to WinUSB—for example inside a test VM—pass `--winusb` to enable direct EP0 entity probing.)*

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

## AI Agent Prompt (Hardware Recon & Driver Preparation)

Paste the prompt below into any AI coding agent (Antigravity, Claude Code, Codex, Cursor, Windsurf, Gemini CLI) to have it install `usb-audio-probe`, profile your plugged-in USB audio interface, reverse-engineer its protocol and hidden features, and prepare a grounded driver architecture plan before writing any driver code.

````markdown
You are helping me reverse-engineer my USB audio interface and prepare a dedicated driver (Windows WDM/WaveRT + ASIO, Linux `snd-usb-audio` quirk/mixer tool, or userspace DSP/HID controller) using `usb-audio-probe`.

## Mandatory Rules

1. **Require live plugged-in hardware:** Confirm with me that the target USB audio interface is physically plugged in before probing.
2. **Never guess hardware parameters:** Never invent or assume VID/PID, `bcdADC`, endpoints, `wMaxPacketSize`, `bSubslotSize`, channel counts, feedback format (`10.14` vs `16.16`), clock domains, or entity IDs. Every hardware fact must come directly from the generated `.md` / `.json` dossier.
3. **Never write driver code before Phase 3 approval:** Complete hardware recon and present the Driver Architecture & Bring-Up Plan first.

---

## Phase 1 — Setup & Target Selection

1. If `usb-audio-probe` is not already in the workspace, clone and verify it:
   ```bash
   git clone https://github.com/momochisoundpost/usb-audio-probe.git
   cd usb-audio-probe
   python -m usb_audio_probe --self-test
   ```
   (On Linux, ensure `libusb-1.0` is installed.)
2. Enumerate connected USB audio devices:
   ```bash
   python -m usb_audio_probe --list
   ```
3. Show me the detected devices and ask me to confirm the target `VID:PID` (or ask me to plug it in if missing).

---

## Phase 2 — Deep Hardware Probing

Once I confirm `<VID>` and `<PID>`:

- **On Linux (preferred for deepest visibility):** Run with `sudo` so `usb-audio-probe` can snapshot ALSA `/proc/asound`, detach `snd-usb-audio`, walk all UAC/HID/DFU EP0 controls, run live 8-URB isochronous + feedback + clock-drift probes, and cleanly reattach the kernel driver on exit:
  ```bash
  sudo python3 -m usb_audio_probe --vid <VID> --pid <PID> --vendor-probe --out-dir ./reports
  ```
  *(If active isochronous streaming is not desired or fails on a specific host controller, retry with `--quick`.)*
- **On Windows:** Run non-destructively (keeps inbox `usbaudio`/`usbaudio2` intact):
  ```powershell
  python -m usb_audio_probe --vid <VID> --pid <PID> --out-dir ./reports
  ```
  *(If WinUSB is already bound to the interface in a test VM, add `--winusb --vendor-probe`.)*

Read **both** output files (`./reports/<slug>.md` and `./reports/<slug>.json`) completely before analyzing.

---

## Phase 3 — Reverse-Engineering Analysis & Driver Preparation Plan

Using only facts verified in the `.md` and `.json` dossier, produce a structured **Driver Preparation Brief** covering:

1. **Hardware & USB Protocol Profile:**
   - VID/PID/`bcdDevice`, USB speed (FS/HS/SS), UAC version (`1.0` / `2.0` / `3.0`), chipset fingerprint, and any non-contiguous alt-settings or unparsed vendor descriptor blocks.
2. **Isochronous Streaming & Clocking Architecture:**
   - Playback (OUT) & Capture (IN) channel counts, bit depths, subslot sizes (e.g., 3-byte packed 24-bit vs 4-byte 32-bit), `wMaxPacketSize`, and `bInterval`.
   - Sync model: **Synchronous OUT** (microframe cadence) vs **Asynchronous OUT with Explicit Feedback** (exact measured `10.14` vs `16.16` format and HS `10.14` quirk if present) vs **Implicit Feedback** vs **Adaptive/No-Sync**.
   - Clock topology (`ClockSource` / `ClockSelector` / `ClockMultiplier` IDs, dual clock domains, measured relative drift in ppm, rate-switch latency, and whether a kernel/userspace SRC + drift FIFO is required).
3. **Hidden & Undocumented Capabilities:**
   - **Native DSD / DoP:** Flag any `RAW_DATA` / secondary 32-bit DSD alt-settings (noting `0x69` DSD silence requirement) and valid playback DoP rates.
   - **DSP Mixers & Feature/Extension Units:** List all Feature Units (`bmaControls`, dB ranges), Mixer Units (matrix routing / direct monitoring), and Extension Units with their live EP0 responses or `STALL` errors.
   - **Sidechannels:** Detail any vendor HID interfaces (`0xFF00–0xFFFF` usage pages, report IDs, IN/OUT/Feature report sizes), MIDI interfaces, or DFU interfaces (`0xFE/0x01`), and outline next steps to reverse-engineer vendor HID packets (e.g., Wireshark/USBPcap capture of the stock Windows control panel).
4. **Firmware Quirks & OS Stack Traps:**
   - Summarize any endpoint stalls (e.g., inbox `usbaudio2.sys` capture stalls), `STALL`/`TIMEOUT` EP0 controls, or clock-lock issues observed in Sections 3, 5, and 7.
5. **Recommended Driver Implementation Path:**
   - Recommend the cleanest build target based on my goal (e.g., Windows WDM/WaveRT + ASIO 2.3 driver, Linux `snd-usb-audio` quirk patch, or cross-platform userspace HID/DSP mixer daemon), list the exact hardware constants/structs needed from the JSON dossier, and outline the phased implementation & human-hardware verification plan.

Stop after presenting the Driver Preparation Brief and ask me to confirm the target OS and driver scope before scaffolding or editing any driver code.
````

## Development & Testing

```bash
python -m unittest discover -s tests -v
python -m usb_audio_probe --self-test
```
