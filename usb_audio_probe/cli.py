from __future__ import annotations

import argparse
import datetime
import platform
import re
import sys
import unittest
from pathlib import Path
from typing import Callable, Optional, Sequence

from usb_audio_probe.backends.base import ProbeBackend, UsbTransportError
from usb_audio_probe.backends.linux_libusb import LinuxLibusbBackend
from usb_audio_probe.backends.windows import WindowsBackend
from usb_audio_probe.descriptors.quirks import analyze_architecture
from usb_audio_probe.models import (
    SCHEMA_VERSION,
    DeviceInfo,
    Ep0ProbeReport,
    IsochProbeReport,
    ProbeDossier,
)
from usb_audio_probe.probers.ep0 import probe_ep0_controls
from usb_audio_probe.report.json_io import (
    load_dossier_json,
    sanitize_slug,
    write_dossier_json,
)
from usb_audio_probe.report.markdown import render_markdown_report

_WIN_VID_PID_RE = re.compile(
    r"^\s*VID_([0-9a-fA-F]+)&PID_([0-9a-fA-F]+)(?:&.*)?\s*$",
    re.IGNORECASE,
)
_PAIR_VID_PID_RE = re.compile(
    r"^\s*(?:0x)?([0-9a-fA-F]+)\s*[:,\s/-]\s*(?:0x)?([0-9a-fA-F]+)\s*$",
    re.IGNORECASE,
)


def parse_vid_pid_input(text: str) -> tuple[int, int]:
    """Parse flexible VID/PID strings into a validated (vid, pid) pair in 0..0xFFFF."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("VID:PID input must be a non-empty string")

    match = _WIN_VID_PID_RE.match(text) or _PAIR_VID_PID_RE.match(text)
    if not match:
        raise ValueError(
            f"Invalid VID:PID format {text!r}; expected e.g. '0D8C:0270', '0x0d8c:0x0270', "
            "'0d8c 0270', or 'VID_0D8C&PID_0270'"
        )

    vid = int(match.group(1), 16)
    pid = int(match.group(2), 16)
    if not (0 <= vid <= 0xFFFF) or not (0 <= pid <= 0xFFFF):
        raise ValueError(
            f"VID/PID out of 16-bit range (0x0000..0xFFFF): 0x{vid:X}:0x{pid:X}"
        )
    return vid, pid


def _parse_u16_hex(value: str) -> int:
    cleaned = value.strip()
    if cleaned.lower().startswith("0x"):
        cleaned = cleaned[2:]
    if not cleaned or not re.fullmatch(r"[0-9a-fA-F]+", cleaned):
        raise argparse.ArgumentTypeError(f"Invalid hex 16-bit value: {value!r}")
    num = int(cleaned, 16)
    if not (0 <= num <= 0xFFFF):
        raise argparse.ArgumentTypeError(f"Value out of 16-bit range (0..0xFFFF): {value!r}")
    return num


def _parse_rates(value: str) -> list[int]:
    rates: list[int] = []
    for part in value.split(","):
        token = part.strip()
        if not token:
            continue
        try:
            rate = int(token, 10)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"Invalid sample rate: {token!r}") from exc
        if rate <= 0:
            raise argparse.ArgumentTypeError(f"Sample rate must be positive: {rate}")
        rates.append(rate)
    if not rates:
        raise argparse.ArgumentTypeError("--rates must specify at least one sample rate")
    return rates


def _format_device_line(index: int, dev: DeviceInfo) -> str:
    label_parts = [p for p in (dev.manufacturer, dev.product) if p]
    name = " ".join(label_parts) if label_parts else "(Unnamed USB Audio Device)"
    loc_parts: list[str] = []
    if dev.bus is not None:
        loc_parts.append(f"bus {dev.bus}")
    if dev.address is not None:
        loc_parts.append(f"addr {dev.address}")
    loc_suffix = f" ({', '.join(loc_parts)})" if loc_parts else ""
    return f"  [{index}] {dev.vid:04X}:{dev.pid:04X}  {name}  [{dev.speed}]{loc_suffix}"


def interactive_select_device(
    devices: list[DeviceInfo],
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> Optional[tuple[int, int, Optional[int], Optional[int]]]:
    """Interactively select a detected USB audio device or enter VID:PID manually."""
    output_fn("USB Audio Probe - Device Selection")
    output_fn("-" * 40)
    if devices:
        for idx, dev in enumerate(devices, start=1):
            output_fn(_format_device_line(idx, dev))
    else:
        output_fn("No USB audio interfaces were detected automatically.")
    output_fn("  [M] Enter VID:PID manually")
    output_fn("  [Q] Quit")

    while True:
        try:
            choice = input_fn("Select device [1..N / M / Q]: ").strip()
        except (EOFError, KeyboardInterrupt):
            output_fn("")
            return None

        low = choice.lower()
        if low in ("q", "quit"):
            return None

        if low in ("m", "manual"):
            while True:
                try:
                    raw_vp = input_fn(
                        "Enter VID:PID (e.g. 0D8C:0270 or VID_0D8C&PID_0270, Q to cancel): "
                    ).strip()
                except (EOFError, KeyboardInterrupt):
                    output_fn("")
                    return None
                if raw_vp.lower() in ("q", "quit"):
                    return None
                try:
                    vid, pid = parse_vid_pid_input(raw_vp)
                    return (vid, pid, None, None)
                except ValueError as exc:
                    output_fn(f"Invalid VID:PID: {exc}")

        if choice.isdigit() and devices:
            idx = int(choice)
            if 1 <= idx <= len(devices):
                dev = devices[idx - 1]
                return (dev.vid, dev.pid, dev.bus, dev.address)

        if devices:
            output_fn(f"Invalid selection {choice!r}. Enter 1-{len(devices)}, M, or Q.")
        else:
            output_fn(f"Invalid selection {choice!r}. Enter M to type VID:PID or Q to quit.")


def _prompt_interactive_mode(
    quick: bool,
    vendor_probe: bool,
    input_fn: Callable[[str], str],
    output_fn: Callable[[str], None],
) -> tuple[bool, bool]:
    """Prompt for optional quick/vendor probe overrides after interactive device selection."""
    output_fn(
        "Probe mode: [Enter] Standard/Deep (default), [Q] Quick (skip isoch), "
        "[V] Standard + Vendor probe, [QV] Quick + Vendor probe"
    )
    try:
        ans = input_fn("Mode [Enter/Q/V]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return quick, vendor_probe
    if "q" in ans:
        quick = True
    if "v" in ans:
        vendor_probe = True
    return quick, vendor_probe


def _default_drift_seconds() -> float:
    return 15.0 if sys.platform == "win32" else 10.0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="usb-audio-probe",
        description=(
            "Cross-platform USB Audio (UAC 1.0/2.0/3.0) hardware profiler for "
            "driver development and reverse engineering."
        ),
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List detected USB audio devices and exit.",
    )
    parser.add_argument(
        "--vid",
        type=_parse_u16_hex,
        default=None,
        help="Target USB Vendor ID in hex (e.g. 0x0D8C or 0D8C).",
    )
    parser.add_argument(
        "--pid",
        type=_parse_u16_hex,
        default=None,
        help="Target USB Product ID in hex (e.g. 0x0270 or 0270).",
    )
    parser.add_argument(
        "--bus",
        type=int,
        default=None,
        help="Optional USB bus number to disambiguate identical devices.",
    )
    parser.add_argument(
        "--addr",
        type=int,
        default=None,
        help="Optional USB device address to disambiguate identical devices.",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path("./reports"),
        help="Output directory for generated <slug>.json and <slug>.md files (default: ./reports).",
    )
    parser.add_argument(
        "--report",
        type=Path,
        default=None,
        help="Explicit output path for the Markdown report.",
    )
    parser.add_argument(
        "--json",
        dest="json_path",
        type=Path,
        default=None,
        help="Explicit output path for the JSON dossier.",
    )
    parser.add_argument(
        "--quick",
        "--no-isoch",
        dest="quick",
        action="store_true",
        help="Skip active isochronous streaming / drift probing.",
    )
    parser.add_argument(
        "--drift-seconds",
        type=float,
        default=_default_drift_seconds(),
        help="Duration in seconds for full-duplex clock drift measurement (default: 10 Linux / 15 Windows).",
    )
    parser.add_argument(
        "--rates",
        type=_parse_rates,
        default=None,
        help="Comma-separated sample rates in Hz to probe (e.g. 44100,48000,96000).",
    )
    parser.add_argument(
        "--vendor-probe",
        action="store_true",
        help="Enable read-only vendor Extension Unit / HID Feature / DFU status probing (off by default).",
    )
    parser.add_argument(
        "--winusb",
        action="store_true",
        help="Use WinUSB interface on Windows for read-only EP0 control probing.",
    )
    parser.add_argument(
        "--winusb-guid",
        type=str,
        default=None,
        help="Custom WinUSB DeviceInterfaceGUID on Windows.",
    )
    parser.add_argument(
        "--from-dump",
        type=Path,
        default=None,
        help="Offline mode: load an existing JSON dossier and re-render its Markdown report.",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Run the built-in offline unittest suite and exit.",
    )
    return parser


def _create_default_backend() -> ProbeBackend:
    if sys.platform == "win32":
        return WindowsBackend()
    if sys.platform.startswith("linux"):
        return LinuxLibusbBackend()
    raise UsbTransportError(
        "UNSUPPORTED_PLATFORM",
        f"No live USB backend available for platform {sys.platform!r}; use --from-dump for offline rendering.",
    )


def _run_self_test() -> int:
    repo_root = Path(__file__).resolve().parent.parent
    tests_dir = repo_root / "tests"
    loader = unittest.TestLoader()
    suite = loader.discover(start_dir=str(tests_dir), top_level_dir=str(repo_root))
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    return 0 if result.wasSuccessful() else 1


def _run_from_dump(
    dump_path: Path,
    report_path: Optional[Path],
    output_fn: Callable[[str], None],
) -> int:
    dossier = load_dossier_json(dump_path)
    md_text = render_markdown_report(dossier)
    target_md = report_path if report_path is not None else dump_path.with_suffix(".md")
    target_md.parent.mkdir(parents=True, exist_ok=True)
    target_md.write_text(md_text, encoding="utf-8")
    output_fn(f"Markdown report written to: {target_md}")
    return 0


def _resolve_host_os_label() -> str:
    return f"{platform.system()} {platform.release()} ({platform.machine()})".strip()


def _probe_ep0_safely(
    active_backend: ProbeBackend,
    device: DeviceInfo,
    parsed,
    *,
    vendor_probe: bool,
    winusb: bool,
    winusb_guid: Optional[str],
) -> Ep0ProbeReport:
    if isinstance(active_backend, WindowsBackend) and not (winusb or winusb_guid is not None):
        return Ep0ProbeReport(
            transport="none",
            vendor_probe_enabled=vendor_probe,
            errors=["Skipped on Windows (--winusb not passed)."],
        )

    transport = None
    try:
        if isinstance(active_backend, WindowsBackend):
            transport = active_backend.open_control_transport(
                device, parsed, winusb_guid=winusb_guid
            )
        else:
            transport = active_backend.open_control_transport(device, parsed)
    except UsbTransportError as exc:
        return Ep0ProbeReport(
            transport="none",
            vendor_probe_enabled=vendor_probe,
            errors=[f"Control transport unavailable ({exc.code}): {exc}"],
        )

    if transport is None:
        return Ep0ProbeReport(
            transport="none",
            vendor_probe_enabled=vendor_probe,
            errors=["Control transport unavailable on this host/driver configuration."],
        )

    try:
        return probe_ep0_controls(transport, parsed, vendor_probe=vendor_probe)
    finally:
        close_fn = getattr(transport, "close", None)
        if callable(close_fn):
            close_fn()


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    backend: Optional[ProbeBackend] = None,
    is_tty: Optional[bool] = None,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.self_test:
        return _run_self_test()

    if args.from_dump is not None:
        try:
            return _run_from_dump(args.from_dump, args.report, output_fn)
        except (OSError, ValueError) as exc:
            output_fn(f"Error loading dump {args.from_dump}: {exc}")
            return 1

    has_vid_pid = args.vid is not None or args.pid is not None
    has_bus_addr = args.bus is not None or args.addr is not None
    has_target = args.list or has_vid_pid or has_bus_addr

    if (args.vid is None) != (args.pid is None):
        output_fn("Error: --vid and --pid must be provided together.")
        output_fn(parser.format_usage().strip())
        return 2

    tty_active = sys.stdin.isatty() if is_tty is None else bool(is_tty)

    if not has_target and not tty_active:
        output_fn(parser.format_help().strip())
        return 2

    try:
        active_backend = backend if backend is not None else _create_default_backend()
    except UsbTransportError as exc:
        output_fn(f"Backend error ({exc.code}): {exc}")
        return 1

    if args.list:
        try:
            devices = active_backend.list_devices()
        except UsbTransportError as exc:
            output_fn(f"Failed to enumerate USB devices ({exc.code}): {exc}")
            return 1
        if not devices:
            output_fn("No USB audio devices detected.")
            return 0
        output_fn(f"Detected {len(devices)} USB audio device(s):")
        for idx, dev in enumerate(devices, start=1):
            output_fn(_format_device_line(idx, dev))
        return 0

    vid: Optional[int] = args.vid
    pid: Optional[int] = args.pid
    bus: Optional[int] = args.bus
    addr: Optional[int] = args.addr
    quick: bool = bool(args.quick)
    vendor_probe: bool = bool(args.vendor_probe)

    if not has_target:
        try:
            devices = active_backend.list_devices()
        except UsbTransportError as exc:
            output_fn(f"Warning: automatic device enumeration failed ({exc.code}): {exc}")
            devices = []
        selected = interactive_select_device(devices, input_fn=input_fn, output_fn=output_fn)
        if selected is None:
            return 0
        vid, pid, bus, addr = selected
        quick, vendor_probe = _prompt_interactive_mode(
            quick, vendor_probe, input_fn=input_fn, output_fn=output_fn
        )
    elif vid is None or pid is None:
        # --bus / --addr specified without --vid / --pid: resolve from list_devices()
        try:
            devices = active_backend.list_devices()
        except UsbTransportError as exc:
            output_fn(f"Failed to enumerate USB devices ({exc.code}): {exc}")
            return 1
        matched = [
            d
            for d in devices
            if (bus is None or d.bus == bus) and (addr is None or d.address == addr)
        ]
        if not matched:
            output_fn(f"No USB audio device found matching bus={bus}, addr={addr}.")
            return 1
        vid = matched[0].vid
        pid = matched[0].pid
        bus = matched[0].bus
        addr = matched[0].address

    assert vid is not None and pid is not None

    try:
        device, parsed = active_backend.read_descriptors(vid, pid, bus=bus, addr=addr)
    except UsbTransportError as exc:
        output_fn(f"Failed to read descriptors for {vid:04X}:{pid:04X} ({exc.code}): {exc}")
        return 1

    arch = analyze_architecture(device, parsed)

    # CRITICAL: probe_os_stack MUST run BEFORE open_control_transport / probe_isoch_streaming
    # so Linux captures ALSA /proc/asound before snd-usb-audio is detached.
    if isinstance(active_backend, WindowsBackend):
        os_stack = active_backend.probe_os_stack(
            device,
            parsed,
            drift_seconds=0.0 if quick else float(args.drift_seconds),
            rates=args.rates,
        )
    else:
        os_stack = active_backend.probe_os_stack(device, parsed)

    ep0_report = _probe_ep0_safely(
        active_backend,
        device,
        parsed,
        vendor_probe=vendor_probe,
        winusb=bool(args.winusb),
        winusb_guid=args.winusb_guid,
    )

    if quick:
        isoch_report = IsochProbeReport(
            executed=False,
            skip_reason="Skipped via --quick / --no-isoch.",
        )
    else:
        try:
            isoch_report = active_backend.probe_isoch_streaming(
                device,
                parsed,
                rates=args.rates,
                duration_s=float(args.drift_seconds),
            )
        except UsbTransportError as exc:
            isoch_report = IsochProbeReport(
                executed=False,
                skip_reason=f"Isochronous probe failed ({exc.code}): {exc}",
            )

    probe_mode = "quick" if quick else "deep"
    if vendor_probe:
        probe_mode += "+vendor"

    dossier = ProbeDossier(
        schema_version=SCHEMA_VERSION,
        generated_at=datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        host_os=_resolve_host_os_label(),
        probe_mode=probe_mode,
        device=device,
        descriptors=parsed,
        architecture=arch,
        ep0=ep0_report,
        isoch=isoch_report,
        os_stack=os_stack,
    )

    slug_base = device.product or device.manufacturer or "usb-audio"
    slug = sanitize_slug(slug_base, device.vid, device.pid)
    json_out = args.json_path if args.json_path is not None else args.out_dir / f"{slug}.json"
    md_out = args.report if args.report is not None else args.out_dir / f"{slug}.md"

    write_dossier_json(dossier, json_out)
    md_text = render_markdown_report(dossier)
    md_out.parent.mkdir(parents=True, exist_ok=True)
    md_out.write_text(md_text, encoding="utf-8")

    output_fn(f"JSON dossier written to:    {json_out}")
    output_fn(f"Markdown report written to: {md_out}")
    return 0
