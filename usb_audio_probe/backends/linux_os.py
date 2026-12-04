from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional

from usb_audio_probe.models import OsStackReport


def _read_text_safe(path: Path) -> Optional[str]:
    try:
        if path.is_file():
            return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    return None


def _parse_hex_int(text: Optional[str]) -> Optional[int]:
    if not text:
        return None
    try:
        return int(text.strip(), 16)
    except ValueError:
        return None


def _scan_sysfs(
    vid: int, pid: int, sysfs_root: Path, report: OsStackReport
) -> None:
    usb_devices_dir = sysfs_root / "bus" / "usb" / "devices"
    if not usb_devices_dir.is_dir():
        return

    try:
        entries = sorted(usb_devices_dir.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        report.errors.append(f"sysfs scan failed: {exc}")
        return

    for dev_dir in entries:
        if not dev_dir.is_dir():
            continue
        dev_vid = _parse_hex_int(_read_text_safe(dev_dir / "idVendor"))
        dev_pid = _parse_hex_int(_read_text_safe(dev_dir / "idProduct"))
        if dev_vid != vid or dev_pid != pid:
            continue

        speed = _read_text_safe(dev_dir / "speed") or "unknown"
        bcd_device = _read_text_safe(dev_dir / "bcdDevice") or "unknown"
        manufacturer = _read_text_safe(dev_dir / "manufacturer") or ""
        product = _read_text_safe(dev_dir / "product") or ""
        serial = _read_text_safe(dev_dir / "serial") or ""
        busnum = _read_text_safe(dev_dir / "busnum") or ""
        devnum = _read_text_safe(dev_dir / "devnum") or ""

        meta_parts = [
            f"sysfs={dev_dir.name}",
            f"speed={speed}",
            f"bcdDevice={bcd_device}",
        ]
        if manufacturer:
            meta_parts.append(f"manufacturer={manufacturer}")
        if product:
            meta_parts.append(f"product={product}")
        if serial:
            meta_parts.append(f"serial={serial}")
        if busnum and devnum:
            meta_parts.append(f"bus={busnum}:{devnum}")
        report.notes.append(" ".join(meta_parts))

        # Inspect child interface directories (e.g. 1-2:1.0, 1-2:1.1) for bound kernel drivers
        prefix = f"{dev_dir.name}:"
        for child in entries:
            if not child.name.startswith(prefix) or not child.is_dir():
                continue
            if_num_txt = _read_text_safe(child / "bInterfaceNumber")
            driver_link = child / "driver"
            driver_name = ""
            try:
                if driver_link.is_symlink():
                    driver_name = driver_link.resolve().name
                elif driver_link.is_file():
                    driver_name = _read_text_safe(driver_link) or ""
            except OSError:
                driver_name = ""
            if if_num_txt is not None:
                if_num_val = _parse_hex_int(if_num_txt)
                key = f"IF{if_num_val}" if if_num_val is not None else child.name
            else:
                key = child.name
            if driver_name:
                report.bound_drivers[key] = driver_name


def _scan_proc_asound(
    vid: int, pid: int, proc_asound_root: Path, report: OsStackReport
) -> None:
    if not proc_asound_root.is_dir():
        return

    target_usbid = f"{vid:04x}:{pid:04x}"
    try:
        entries = sorted(proc_asound_root.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        report.errors.append(f"/proc/asound scan failed: {exc}")
        return

    for entry in entries:
        if not entry.is_dir() or not entry.name.startswith("card"):
            continue
        usbid_txt = _read_text_safe(entry / "usbid")
        if not usbid_txt or usbid_txt.lower() != target_usbid:
            continue

        card_info: dict[str, Any] = {
            "card": entry.name,
            "usbid": usbid_txt.lower(),
        }
        suffix = entry.name[4:]
        if suffix.isdigit():
            card_info["card_index"] = int(suffix)

        card_id = _read_text_safe(entry / "id")
        if card_id is not None:
            card_info["id"] = card_id

        usbbus = _read_text_safe(entry / "usbbus")
        if usbbus is not None:
            card_info["usbbus"] = usbbus

        streams: dict[str, str] = {}
        try:
            stream_files = sorted(
                (p for p in entry.iterdir() if p.is_file() and p.name.startswith("stream")),
                key=lambda p: p.name,
            )
        except OSError:
            stream_files = []
        for sf in stream_files:
            content = _read_text_safe(sf)
            if content is not None:
                streams[sf.name] = content
        if streams:
            card_info["streams"] = streams
            if "stream0" in streams:
                card_info["stream0"] = streams["stream0"]

        usbmixer = _read_text_safe(entry / "usbmixer")
        if usbmixer is not None:
            card_info["usbmixer"] = usbmixer

        report.alsa_cards.append(card_info)


def collect_linux_os_stack(
    vid: int,
    pid: int,
    sysfs_root: Path = Path("/sys"),
    proc_asound_root: Path = Path("/proc/asound"),
) -> OsStackReport:
    """Collect Linux ALSA (/proc/asound) and sysfs (/sys/bus/usb) metadata for VID:PID."""
    elevated = bool(os.geteuid() == 0) if hasattr(os, "geteuid") else False
    report = OsStackReport(os_name="linux", elevated=elevated)
    _scan_sysfs(vid, pid, sysfs_root, report)
    _scan_proc_asound(vid, pid, proc_asound_root, report)
    return report
