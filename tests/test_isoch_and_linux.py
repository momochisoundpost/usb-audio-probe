from __future__ import annotations

import struct
import tempfile
import unittest
from pathlib import Path
from typing import Any, Optional

from tests.fixtures.descriptors import build_uac2_xmos_dsd_async_config
from usb_audio_probe.backends.linux_libusb import LinuxLibusbBackend
from usb_audio_probe.backends.linux_os import collect_linux_os_stack
from usb_audio_probe.descriptors.parser import parse_config_descriptor
from usb_audio_probe.descriptors.quirks import analyze_architecture
from usb_audio_probe.models import AudioInterface, DeviceInfo
from usb_audio_probe.probers.isoch import (
    CadenceAccumulator,
    compute_drift_ppm,
    decode_feedback_packet,
    run_active_isoch_probe,
    select_silence_byte,
    validate_allowed_control_out,
)


class FakeIsochSession:
    """Deterministic in-memory IsochSession for unit-testing active isoch probing."""

    def __init__(
        self,
        *,
        initial_selector_pin: int = 2,
        initial_rate_hz: int = 48000,
        valid_clocks: Optional[set[int]] = None,
        supported_rates: Optional[list[int]] = None,
        fail_on_dsd: bool = False,
    ) -> None:
        self.selector_pin = initial_selector_pin
        self.current_rate_hz = initial_rate_hz
        self.valid_clocks = set(valid_clocks if valid_clocks is not None else {0x29})
        self.supported_rates = list(supported_rates if supported_rates is not None else [48000])
        self.fail_on_dsd = fail_on_dsd

        self.set_interface_calls: list[tuple[int, int]] = []
        self.control_out_calls: list[tuple[int, int, int, int, bytes]] = []
        self.stream_calls: list[dict[str, Any]] = []

    def set_interface(self, if_num: int, alt: int) -> None:
        self.set_interface_calls.append((if_num, alt))

    def control_in(
        self,
        bm_request_type: int,
        b_request: int,
        w_value: int,
        w_index: int,
        length: int,
        timeout_ms: int = 1000,
    ) -> bytes:
        unit_id = (w_index >> 8) & 0xFF
        cs = (w_value >> 8) & 0xFF

        # CX 0x28 Clock Selector GET_CUR
        if unit_id == 0x28 and cs == 0x01 and b_request == 0x01:
            return bytes([self.selector_pin])

        # Clock Source CLK_VALID GET_CUR
        if cs == 0x02 and b_request == 0x01:
            return bytes([1 if unit_id in self.valid_clocks else 0])

        # Clock Source SAM_FREQ GET_CUR
        if cs == 0x01 and b_request == 0x01:
            return struct.pack("<I", self.current_rate_hz)

        # Clock Source SAM_FREQ GET_RANGE
        if cs == 0x01 and b_request == 0x02:
            body = b"".join(struct.pack("<III", r, r, 0) for r in self.supported_rates)
            return struct.pack("<H", len(self.supported_rates)) + body

        return b"\x00" * min(length, 4)

    def control_out_allowed(
        self,
        bm_request_type: int,
        b_request: int,
        w_value: int,
        w_index: int,
        data: bytes,
        timeout_ms: int = 1000,
    ) -> int:
        self.control_out_calls.append((bm_request_type, b_request, w_value, w_index, data))
        unit_id = (w_index >> 8) & 0xFF
        cs = (w_value >> 8) & 0xFF

        if unit_id == 0x28 and cs == 0x01 and len(data) == 1:
            self.selector_pin = data[0]
        elif cs == 0x01 and len(data) == 4:
            self.current_rate_hz = struct.unpack("<I", data)[0]
        return len(data)

    def stream_isoch(
        self,
        out_ep: Optional[int],
        out_payload_byte: Optional[int],
        out_mps: int,
        in_ep: Optional[int],
        in_mps: int,
        fb_ep: Optional[int],
        fb_mps: int,
        sample_rate: int,
        frame_bytes: int,
        uframes_per_sec: int,
        duration_s: float,
    ) -> dict[str, Any]:
        call = {
            "out_ep": out_ep,
            "out_payload_byte": out_payload_byte,
            "out_mps": out_mps,
            "in_ep": in_ep,
            "in_mps": in_mps,
            "fb_ep": fb_ep,
            "fb_mps": fb_mps,
            "sample_rate": sample_rate,
            "frame_bytes": frame_bytes,
            "uframes_per_sec": uframes_per_sec,
            "duration_s": duration_s,
        }
        self.stream_calls.append(call)
        if self.fail_on_dsd and out_payload_byte == 0x69:
            raise RuntimeError("Simulated mid-stream failure on DSD alt")

        fb_raw = struct.pack("<I", int(round((sample_rate / uframes_per_sec) * 65536)))
        return {
            "packets_submitted": 256,
            "packets_completed": 256,
            "zero_length_packets": 0,
            "non_zero_audio_packets": 256,
            "total_bytes": sample_rate * frame_bytes,
            "total_frames": sample_rate,
            "min_packet_bytes": (sample_rate // uframes_per_sec) * frame_bytes,
            "max_packet_bytes": ((sample_rate // uframes_per_sec) + 1) * frame_bytes,
            "measured_rate_hz": float(sample_rate),
            "feedback_packets": [fb_raw, fb_raw] if fb_ep is not None else [],
        }


class TestIsochAndLinuxBackends(unittest.TestCase):
    def test_silence_byte_safety_pcm_dsd_and_type2_skip(self) -> None:
        pcm_iface = AudioInterface(
            if_num=1, alt_setting=1, format_type=1, formats_bm=0x00000001
        )
        dsd_raw_iface = AudioInterface(
            if_num=1, alt_setting=3, format_type=1, formats_bm=0x80000000
        )
        dsd_flagged_iface = AudioInterface(
            if_num=1, alt_setting=4, format_type=1, formats_bm=0x00000001
        )
        type2_iface = AudioInterface(
            if_num=1, alt_setting=5, format_type=2, formats_bm=0x00000001
        )
        type3_iface = AudioInterface(
            if_num=1, alt_setting=6, format_type=3, formats_bm=0x00000001
        )

        dsd_alts = {(1, 3), (1, 4)}
        self.assertEqual(select_silence_byte(pcm_iface, dsd_alts), 0x00)
        self.assertEqual(select_silence_byte(dsd_raw_iface, set()), 0x69)
        self.assertEqual(select_silence_byte(dsd_flagged_iface, dsd_alts), 0x69)
        self.assertIsNone(select_silence_byte(type2_iface, dsd_alts))
        self.assertIsNone(select_silence_byte(type3_iface, dsd_alts))

    def test_feedback_decoder_16_16_and_hs_10_14_quirk(self) -> None:
        # 4-byte 16.16 for 48000 Hz HS (6.0 * 8000 -> 0x00060000 LE)
        raw_16_16_hs = struct.pack("<I", 0x00060000)
        hz, fmt, quirk = decode_feedback_packet(raw_16_16_hs, "HighSpeed")
        self.assertAlmostEqual(hz, 48000.0, places=3)
        self.assertEqual(fmt, "16.16")
        self.assertIsNone(quirk)

        # 3-byte 10.14 for 48000 Hz HS (6.0 << 14 = 0x018000 LE)
        raw_10_14_hs = (6 << 14).to_bytes(3, "little")
        hz, fmt, quirk = decode_feedback_packet(raw_10_14_hs, "HighSpeed")
        self.assertAlmostEqual(hz, 48000.0, places=3)
        self.assertEqual(fmt, "10.14")
        self.assertIsNotNone(quirk)
        self.assertIn("10.14", quirk or "")

        # 3-byte 10.14 for 44100 Hz FS (round(44.1 * 16384) LE)
        raw_10_14_fs = round(44.1 * 16384).to_bytes(3, "little")
        hz, fmt, quirk = decode_feedback_packet(raw_10_14_fs, "FullSpeed")
        self.assertAlmostEqual(hz, 44100.0, delta=0.5)
        self.assertEqual(fmt, "10.14")
        self.assertIsNone(quirk)

        # Drift PPM sanity check
        self.assertAlmostEqual(compute_drift_ppm(48004.8, 48000.0), 100.0, places=3)

    def test_cadence_accumulator_exact_average(self) -> None:
        acc = CadenceAccumulator(44100, 8000)
        steps = [acc.next_frames() for _ in range(8000)]
        self.assertEqual(sum(steps), 44100)
        self.assertTrue(set(steps).issubset({5, 6}))
        self.assertEqual(set(steps), {5, 6})

    def test_clock_selector_switch_and_restore_on_exception(self) -> None:
        parsed = parse_config_descriptor(build_uac2_xmos_dsd_async_config())
        dev = DeviceInfo(vid=0x20B1, pid=0x0008, speed="HighSpeed")
        summary = analyze_architecture(dev, parsed)

        session = FakeIsochSession(
            initial_selector_pin=2,       # External CS 0x2A (invalid)
            initial_rate_hz=44100,        # Original rate to restore
            valid_clocks={0x29},          # Internal CS 0x29 is valid; 0x2A is invalid
            supported_rates=[48000],
            fail_on_dsd=True,
        )

        with self.assertRaises(RuntimeError):
            run_active_isoch_probe(
                session,
                parsed,
                summary,
                speed="HighSpeed",
                rates=[48000],
                drift_seconds=0,
            )

        # Selector must have been switched to internal pin 1 during the run
        selector_writes = [
            data[0]
            for (_, _, w_val, w_idx, data) in session.control_out_calls
            if ((w_idx >> 8) & 0xFF) == 0x28 and ((w_val >> 8) & 0xFF) == 0x01
        ]
        self.assertGreaterEqual(len(selector_writes), 2)
        self.assertEqual(selector_writes[0], 1)
        self.assertEqual(selector_writes[-1], 2)

        # DSD alt-setting must have received 0x69 (NEVER 0x00)
        self.assertGreaterEqual(len(session.stream_calls), 2)
        pcm_call = session.stream_calls[0]
        dsd_call = session.stream_calls[1]
        self.assertEqual(pcm_call["out_payload_byte"], 0x00)
        self.assertEqual(dsd_call["out_payload_byte"], 0x69)

        # Finally block must have restored original selector (pin 2), original rate (44100), and alt 0
        self.assertEqual(session.selector_pin, 2)
        self.assertEqual(session.current_rate_hz, 44100)
        self.assertEqual(session.set_interface_calls[-1], (1, 0))

    def test_linux_os_stack_parses_mock_proc_asound_and_sysfs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sysfs = root / "sys"
            proc_asound = root / "proc" / "asound"

            # Mock /sys/bus/usb/devices/1-2
            usb_dev = sysfs / "bus" / "usb" / "devices" / "1-2"
            usb_dev.mkdir(parents=True)
            (usb_dev / "idVendor").write_text("0d8c\n", encoding="utf-8")
            (usb_dev / "idProduct").write_text("0270\n", encoding="utf-8")
            (usb_dev / "speed").write_text("480\n", encoding="utf-8")
            (usb_dev / "bcdDevice").write_text("0104\n", encoding="utf-8")
            (usb_dev / "product").write_text("DS-ORCA MK3\n", encoding="utf-8")
            (usb_dev / "manufacturer").write_text("Dolphin Sound\n", encoding="utf-8")

            # Mock /proc/asound/card1
            card1 = proc_asound / "card1"
            card1.mkdir(parents=True)
            (card1 / "id").write_text("MK3\n", encoding="utf-8")
            (card1 / "usbid").write_text("0d8c:0270\n", encoding="utf-8")
            (card1 / "stream0").write_text(
                "Dolphin Sound DS-ORCA MK3 at usb-0000:00:14.0-2, high speed : USB Audio\n"
                "Playback:\n  Status: Stop\n",
                encoding="utf-8",
            )
            (card1 / "usbmixer").write_text(
                "USB Mixer: usb_id=0x0d8c0270, ctrlif=0, ctlerr=0\n"
                "Unit 9: Playback Volume\n",
                encoding="utf-8",
            )

            report = collect_linux_os_stack(
                0x0D8C, 0x0270, sysfs_root=sysfs, proc_asound_root=proc_asound
            )

            self.assertEqual(report.os_name, "linux")
            self.assertEqual(len(report.alsa_cards), 1)
            card = report.alsa_cards[0]
            self.assertEqual(card["card"], "card1")
            self.assertEqual(card["usbid"], "0d8c:0270")
            self.assertIn("DS-ORCA MK3", card["stream0"])
            self.assertIn("Unit 9: Playback Volume", card["usbmixer"])

            notes_joined = "\n".join(report.notes)
            self.assertIn("1-2", notes_joined)
            self.assertIn("480", notes_joined)
            self.assertIn("0104", notes_joined)
            self.assertIn("DS-ORCA MK3", notes_joined)
            self.assertIn("Dolphin Sound", notes_joined)

    def test_linux_libusb_backend_imports_lazily_on_any_os(self) -> None:
        # Constructing LinuxLibusbBackend must not eagerly load libusb-1.0.so.0
        backend = LinuxLibusbBackend()
        self.assertIsNotNone(backend)

    def test_active_set_allowlist_and_happy_path_feedback(self) -> None:
        # Allowed requests pass
        validate_allowed_control_out(0x21, 0x01, 0x0100, 0x2900, struct.pack("<I", 48000))
        validate_allowed_control_out(0x21, 0x01, 0x0100, 0x2800, b"\x01")
        validate_allowed_control_out(0x22, 0x01, 0x0100, 0x01, (48000).to_bytes(3, "little"))

        # Disallowed requests (volume SET_CUR, vendor OUT) raise ValueError
        with self.assertRaises(ValueError):
            validate_allowed_control_out(0x21, 0x01, 0x0200, 0x0900, b"\x00\x00")
        with self.assertRaises(ValueError):
            validate_allowed_control_out(0x40, 0x01, 0x0000, 0x0000, b"\x01")

        # Happy-path active probe records feedback stats & restores state
        parsed = parse_config_descriptor(build_uac2_xmos_dsd_async_config())
        dev = DeviceInfo(vid=0x20B1, pid=0x0008, speed="HighSpeed")
        summary = analyze_architecture(dev, parsed)
        session = FakeIsochSession(
            initial_selector_pin=2,
            initial_rate_hz=44100,
            valid_clocks={0x29},
            supported_rates=[48000],
            fail_on_dsd=False,
        )
        report = run_active_isoch_probe(
            session, parsed, summary, speed="HighSpeed", rates=[48000], drift_seconds=0
        )
        self.assertTrue(report.executed)
        self.assertEqual(len(report.clock_switches), 1)
        self.assertEqual(len(report.streams), 2)
        self.assertEqual(report.streams[0].payload_mode, "pcm_silence")
        self.assertEqual(report.streams[1].payload_mode, "dsd_silence_0x69")
        self.assertIsNotNone(report.streams[0].feedback)
        assert report.streams[0].feedback is not None
        self.assertEqual(report.streams[0].feedback.format, "16.16")
        self.assertAlmostEqual(report.streams[0].feedback.mean_hz or 0.0, 48000.0, places=2)
        self.assertEqual(session.selector_pin, 2)
        self.assertEqual(session.current_rate_hz, 44100)


if __name__ == "__main__":
    unittest.main()
