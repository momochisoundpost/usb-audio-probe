from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any, Optional

from tests.fixtures.descriptors import DS_ORCA_CONFIG_HEX
from usb_audio_probe.backends.base import ControlTransport, UsbTransportError
from usb_audio_probe.backends.windows import WindowsBackend
from usb_audio_probe.cli import (
    interactive_select_device,
    main,
    parse_vid_pid_input,
)
from usb_audio_probe.descriptors.parser import parse_config_descriptor
from usb_audio_probe.descriptors.quirks import analyze_architecture
from usb_audio_probe.models import (
    SCHEMA_VERSION,
    DeviceInfo,
    IsochProbeReport,
    OsStackReport,
    ParsedDescriptors,
    ProbeDossier,
)
from usb_audio_probe.report.json_io import load_dossier_json, write_dossier_json


class _FakeControlTransport:
    name = "fake_ep0"

    def __init__(self) -> None:
        self.closed = False
        self.calls: list[tuple[int, int, int, int, int]] = []

    def control_in(
        self,
        bm_request_type: int,
        b_request: int,
        w_value: int,
        w_index: int,
        length: int,
        timeout_ms: int = 1000,
    ) -> bytes:
        self.calls.append((bm_request_type, b_request, w_value, w_index, length))
        raise UsbTransportError("STALL", "fake stall")

    def close(self) -> None:
        self.closed = True


class _FakeBackend:
    """In-memory ProbeBackend recording call order for CLI pipeline verification."""

    def __init__(
        self,
        devices: Optional[list[DeviceInfo]] = None,
        control_transport: Optional[ControlTransport] = None,
        raise_on_control: Optional[UsbTransportError] = None,
    ) -> None:
        self._devices = devices if devices is not None else [
            DeviceInfo(
                vid=0x0D8C,
                pid=0x0270,
                bcd_device=0x0104,
                bcd_usb=0x0200,
                speed="HighSpeed",
                manufacturer="Dolphin Sound",
                product="DS-ORCA MK3",
                bus=2,
                address=5,
            )
        ]
        self._control_transport = control_transport
        self._raise_on_control = raise_on_control
        self.call_order: list[str] = []
        self.last_isoch_kwargs: dict[str, Any] = {}

    def list_devices(self) -> list[DeviceInfo]:
        self.call_order.append("list_devices")
        return list(self._devices)

    def read_descriptors(
        self,
        vid: int,
        pid: int,
        bus: Optional[int] = None,
        addr: Optional[int] = None,
    ) -> tuple[DeviceInfo, ParsedDescriptors]:
        self.call_order.append("read_descriptors")
        raw_cfg = bytes.fromhex(DS_ORCA_CONFIG_HEX)
        parsed = parse_config_descriptor(raw_cfg)
        parsed.raw_device_hex = "12010002ef0201408c0d7002040101020301"
        dev = DeviceInfo(
            vid=vid,
            pid=pid,
            bcd_device=0x0104,
            bcd_usb=0x0200,
            speed="HighSpeed",
            manufacturer="Dolphin Sound",
            product="DS-ORCA MK3",
            bus=bus if bus is not None else 2,
            address=addr if addr is not None else 5,
        )
        return dev, parsed

    def probe_os_stack(
        self,
        device: DeviceInfo,
        parsed: ParsedDescriptors,
    ) -> OsStackReport:
        self.call_order.append("probe_os_stack")
        return OsStackReport(
            os_name="linux",
            elevated=True,
            bound_drivers={"1-1:1.0": "snd-usb-audio"},
        )

    def open_control_transport(
        self,
        device: DeviceInfo,
        parsed: ParsedDescriptors,
    ) -> Optional[ControlTransport]:
        self.call_order.append("open_control_transport")
        if self._raise_on_control is not None:
            raise self._raise_on_control
        return self._control_transport

    def probe_isoch_streaming(
        self,
        device: DeviceInfo,
        parsed: ParsedDescriptors,
        rates: Optional[list[int]] = None,
        duration_s: float = 1.0,
    ) -> IsochProbeReport:
        self.call_order.append("probe_isoch_streaming")
        self.last_isoch_kwargs = {"rates": rates, "duration_s": duration_s}
        return IsochProbeReport(
            executed=True,
            full_duplex_rate_hz=48000,
            full_duplex_duration_s=duration_s,
            full_duplex_drift_ppm=0.5,
        )


class TestParseVidPid(unittest.TestCase):
    def test_parse_vid_pid_flexible_formats(self) -> None:
        for text in (
            "0D8C:0270",
            "0x0d8c:0x0270",
            "0d8c 0270",
            "0x0d8c 0x0270",
            "VID_0D8C&PID_0270",
            "  vid_0d8c&pid_0270  ",
        ):
            with self.subTest(text=text):
                self.assertEqual(parse_vid_pid_input(text), (0x0D8C, 0x0270))

        for bad in ("nothex", "10000:0001", "0D8C:10000", "", "0D8C", "ZZZZ:0001"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_vid_pid_input(bad)


class TestInteractiveSelector(unittest.TestCase):
    def test_interactive_selector_picks_numbered_device(self) -> None:
        devices = [
            DeviceInfo(
                vid=0x0D8C,
                pid=0x0270,
                manufacturer="Dolphin Sound",
                product="DS-ORCA MK3",
                speed="HighSpeed",
                bus=1,
                address=4,
            ),
            DeviceInfo(
                vid=0x20B1,
                pid=0x3008,
                manufacturer="XMOS",
                product="Reference DAC",
                speed="HighSpeed",
                bus=2,
                address=9,
            ),
        ]
        answers = iter(["1"])
        lines: list[str] = []

        selected = interactive_select_device(
            devices,
            input_fn=lambda _prompt="": next(answers),
            output_fn=lines.append,
        )

        self.assertEqual(selected, (0x0D8C, 0x0270, 1, 4))
        rendered = "\n".join(lines)
        self.assertIn("0D8C:0270", rendered)
        self.assertIn("DS-ORCA MK3", rendered)
        self.assertIn("[M]", rendered)
        self.assertIn("[Q]", rendered)

    def test_interactive_selector_manual_entry_and_retry_on_garbage(self) -> None:
        answers = iter(["bad", "m", "nope", "20B1:3008"])
        lines: list[str] = []

        selected = interactive_select_device(
            [],
            input_fn=lambda _prompt="": next(answers),
            output_fn=lines.append,
        )

        self.assertEqual(selected, (0x20B1, 0x3008, None, None))
        rendered = "\n".join(lines).lower()
        self.assertIn("no usb audio", rendered)

    def test_interactive_selector_quit_returns_none(self) -> None:
        answers = iter(["q"])
        lines: list[str] = []

        selected = interactive_select_device(
            [],
            input_fn=lambda _prompt="": next(answers),
            output_fn=lines.append,
        )

        self.assertIsNone(selected)


class TestCliMain(unittest.TestCase):
    def test_cli_from_dump_renders_markdown_offline(self) -> None:
        raw_cfg = bytes.fromhex(DS_ORCA_CONFIG_HEX)
        parsed = parse_config_descriptor(raw_cfg)
        dev = DeviceInfo(
            vid=0x0D8C,
            pid=0x0270,
            bcd_device=0x0104,
            bcd_usb=0x0200,
            speed="HighSpeed",
            manufacturer="Dolphin Sound",
            product="DS-ORCA MK3",
        )
        dossier = ProbeDossier(
            schema_version=SCHEMA_VERSION,
            generated_at="2026-12-04T00:00:00Z",
            host_os="linux",
            probe_mode="quick",
            device=dev,
            descriptors=parsed,
            architecture=analyze_architecture(dev, parsed),
        )

        with tempfile.TemporaryDirectory() as td:
            dump_path = Path(td) / "fixture.json"
            md_path = Path(td) / "rendered.md"
            write_dossier_json(dossier, dump_path)

            lines: list[str] = []
            rc = main(
                ["--from-dump", str(dump_path), "--report", str(md_path)],
                output_fn=lines.append,
            )

            self.assertEqual(rc, 0)
            self.assertTrue(md_path.is_file())
            content = md_path.read_text(encoding="utf-8")
            self.assertIn("## 1. AI Driver-Builder Summary", content)
            self.assertIn("DS-ORCA MK3", content)

    def test_cli_non_tty_without_target_exits_nonzero(self) -> None:
        lines: list[str] = []
        rc = main([], is_tty=False, output_fn=lines.append)

        self.assertEqual(rc, 2)
        rendered = "\n".join(lines).lower()
        self.assertIn("usage", rendered)

    def test_cli_full_pipeline_with_fake_backend(self) -> None:
        transport = _FakeControlTransport()
        backend = _FakeBackend(control_transport=transport)
        lines: list[str] = []

        with tempfile.TemporaryDirectory() as td:
            rc = main(
                [
                    "--vid",
                    "0x0D8C",
                    "--pid",
                    "0x0270",
                    "--out-dir",
                    td,
                    "--quick",
                ],
                backend=backend,
                is_tty=False,
                output_fn=lines.append,
            )

            self.assertEqual(rc, 0)
            # probe_os_stack MUST run before open_control_transport
            self.assertIn("probe_os_stack", backend.call_order)
            self.assertIn("open_control_transport", backend.call_order)
            self.assertLess(
                backend.call_order.index("probe_os_stack"),
                backend.call_order.index("open_control_transport"),
            )
            # --quick skips active isochronous streaming
            self.assertNotIn("probe_isoch_streaming", backend.call_order)
            # Transport was closed cleanly
            self.assertTrue(transport.closed)

            json_files = list(Path(td).glob("*.json"))
            md_files = list(Path(td).glob("*.md"))
            self.assertEqual(len(json_files), 1)
            self.assertEqual(len(md_files), 1)

            loaded = load_dossier_json(json_files[0])
            self.assertEqual(loaded.device.vid, 0x0D8C)
            self.assertEqual(loaded.device.pid, 0x0270)
            self.assertIsNotNone(loaded.architecture)
            self.assertIsNotNone(loaded.os_stack)
            self.assertIsNotNone(loaded.isoch)
            self.assertFalse(loaded.isoch.executed)

            md_text = md_files[0].read_text(encoding="utf-8")
            self.assertIn("## 1. AI Driver-Builder Summary", md_text)

    def test_cli_deep_pipeline_runs_isoch_and_handles_unavailable_ep0(self) -> None:
        backend = _FakeBackend(
            raise_on_control=UsbTransportError("UNAVAILABLE", "WinUSB not bound")
        )
        lines: list[str] = []

        with tempfile.TemporaryDirectory() as td:
            rc = main(
                [
                    "--vid",
                    "0D8C",
                    "--pid",
                    "0270",
                    "--out-dir",
                    td,
                    "--drift-seconds",
                    "3",
                    "--rates",
                    "44100,48000",
                ],
                backend=backend,
                is_tty=False,
                output_fn=lines.append,
            )

            self.assertEqual(rc, 0)
            self.assertIn("probe_isoch_streaming", backend.call_order)
            self.assertEqual(backend.last_isoch_kwargs["rates"], [44100, 48000])
            self.assertEqual(backend.last_isoch_kwargs["duration_s"], 3.0)

            json_files = list(Path(td).glob("*.json"))
            self.assertEqual(len(json_files), 1)
            loaded = load_dossier_json(json_files[0])
            self.assertIsNotNone(loaded.ep0)
            self.assertEqual(loaded.ep0.transport, "none")
            self.assertTrue(any("WinUSB not bound" in e for e in loaded.ep0.errors))
            self.assertIsNotNone(loaded.isoch)
            self.assertTrue(loaded.isoch.executed)

    def test_cli_list_devices_prints_formatted_entries(self) -> None:
        backend = _FakeBackend()
        lines: list[str] = []

        rc = main(["--list"], backend=backend, is_tty=False, output_fn=lines.append)

        self.assertEqual(rc, 0)
        self.assertEqual(backend.call_order, ["list_devices"])
        rendered = "\n".join(lines)
        self.assertIn("0D8C:0270", rendered)
        self.assertIn("DS-ORCA MK3", rendered)

    def test_cli_interactive_tty_flow_with_mode_prompt(self) -> None:
        transport = _FakeControlTransport()
        backend = _FakeBackend(control_transport=transport)
        answers = iter(["1", "qv"])
        lines: list[str] = []

        with tempfile.TemporaryDirectory() as td:
            rc = main(
                ["--out-dir", td],
                backend=backend,
                is_tty=True,
                input_fn=lambda _prompt="": next(answers),
                output_fn=lines.append,
            )

            self.assertEqual(rc, 0)
            self.assertNotIn("probe_isoch_streaming", backend.call_order)
            json_files = list(Path(td).glob("*.json"))
            self.assertEqual(len(json_files), 1)
            loaded = load_dossier_json(json_files[0])
            self.assertEqual(loaded.probe_mode, "quick+vendor")
            self.assertIsNotNone(loaded.ep0)
            self.assertTrue(loaded.ep0.vendor_probe_enabled)

    def test_cli_windows_backend_gates_ep0_on_winusb_flags(self) -> None:
        class _FakeWindowsBackend(WindowsBackend):
            def __init__(self, transport: _FakeControlTransport) -> None:
                self.transport = transport
                self.open_control_calls: list[Optional[str]] = []

            def read_descriptors(
                self,
                vid: int,
                pid: int,
                bus: Optional[int] = None,
                addr: Optional[int] = None,
            ) -> tuple[DeviceInfo, ParsedDescriptors]:
                raw_cfg = bytes.fromhex(DS_ORCA_CONFIG_HEX)
                parsed = parse_config_descriptor(raw_cfg)
                dev = DeviceInfo(
                    vid=vid,
                    pid=pid,
                    bcd_device=0x0104,
                    bcd_usb=0x0200,
                    speed="HighSpeed",
                    manufacturer="Dolphin Sound",
                    product="DS-ORCA MK3",
                )
                return dev, parsed

            def probe_os_stack(
                self,
                device: DeviceInfo,
                parsed: ParsedDescriptors,
                drift_seconds: float = 15.0,
                rates: Optional[list[int]] = None,
            ) -> OsStackReport:
                return OsStackReport(os_name="windows", elevated=False)

            def open_control_transport(
                self,
                device: DeviceInfo,
                parsed: Optional[ParsedDescriptors] = None,
                winusb_guid: Optional[str] = None,
            ) -> ControlTransport:
                self.open_control_calls.append(winusb_guid)
                return self.transport

        with tempfile.TemporaryDirectory() as td:
            # 1) Without --winusb or --winusb-guid: skip WinUSB EP0 probing
            t1 = _FakeControlTransport()
            b1 = _FakeWindowsBackend(t1)
            out1 = Path(td) / "no_winusb"
            rc1 = main(
                ["--vid", "0D8C", "--pid", "0270", "--quick", "--out-dir", str(out1)],
                backend=b1,
                is_tty=False,
                output_fn=lambda _s: None,
            )
            self.assertEqual(rc1, 0)
            self.assertEqual(b1.open_control_calls, [])
            loaded1 = load_dossier_json(next(out1.glob("*.json")))
            self.assertIsNotNone(loaded1.ep0)
            self.assertEqual(loaded1.ep0.transport, "none")
            self.assertTrue(any("--winusb" in e for e in loaded1.ep0.errors))

            # 2) With --winusb: open_control_transport is invoked
            t2 = _FakeControlTransport()
            b2 = _FakeWindowsBackend(t2)
            out2 = Path(td) / "with_winusb"
            rc2 = main(
                ["--vid", "0D8C", "--pid", "0270", "--quick", "--winusb", "--out-dir", str(out2)],
                backend=b2,
                is_tty=False,
                output_fn=lambda _s: None,
            )
            self.assertEqual(rc2, 0)
            self.assertEqual(b2.open_control_calls, [None])
            self.assertTrue(t2.closed)

            # 3) With --winusb-guid: open_control_transport is invoked with the GUID
            guid = "{12345678-1234-1234-1234-1234567890AB}"
            t3 = _FakeControlTransport()
            b3 = _FakeWindowsBackend(t3)
            out3 = Path(td) / "with_guid"
            rc3 = main(
                [
                    "--vid",
                    "0D8C",
                    "--pid",
                    "0270",
                    "--quick",
                    "--winusb-guid",
                    guid,
                    "--out-dir",
                    str(out3),
                ],
                backend=b3,
                is_tty=False,
                output_fn=lambda _s: None,
            )
            self.assertEqual(rc3, 0)
            self.assertEqual(b3.open_control_calls, [guid])
            self.assertTrue(t3.closed)


if __name__ == "__main__":
    unittest.main()
