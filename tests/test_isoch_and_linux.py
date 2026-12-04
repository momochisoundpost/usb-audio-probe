from __future__ import annotations

import ctypes
import struct
import tempfile
import unittest
from pathlib import Path
from typing import Any, Optional
from unittest import mock

from tests.fixtures.descriptors import (
    DS_ORCA_CONFIG_HEX,
    build_uac2_xmos_dsd_async_config,
)
from usb_audio_probe.backends import linux_libusb
from usb_audio_probe.backends.base import UsbTransportError
from usb_audio_probe.backends.linux_libusb import (
    LIBUSB_ERROR_ACCESS,
    LIBUSB_ERROR_PIPE,
    LIBUSB_SUCCESS,
    LIBUSB_TRANSFER_COMPLETED,
    LIBUSB_TRANSFER_ERROR,
    LibusbControlTransport,
    LibusbIsochSession,
    LinuxLibusbBackend,
    _LibusbConfigDescriptor,
    _LibusbDeviceDescriptor,
    _LibusbInterface,
    _LibusbInterfaceDescriptor,
    _LibusbIsoPacketDescriptor,
    _LibusbTransfer,
    _get_iso_packet_array,
)
from usb_audio_probe.backends.linux_os import collect_linux_os_stack
from usb_audio_probe.descriptors.parser import parse_config_descriptor
from usb_audio_probe.descriptors.quirks import analyze_architecture
from usb_audio_probe.models import AudioInterface, DeviceInfo, HidInterfaceInfo, ParsedDescriptors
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
        in_frame_bytes: Optional[int] = None,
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
            "in_frame_bytes": in_frame_bytes,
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

    def test_libusb_transfer_iso_packet_desc_offset(self) -> None:
        self.assertEqual(
            _LibusbTransfer.iso_packet_desc.offset,
            _LibusbTransfer.num_iso_packets.offset + ctypes.sizeof(ctypes.c_int),
        )

    def test_full_duplex_sets_fd_rate_and_passes_in_frame_bytes(self) -> None:
        parsed = parse_config_descriptor(bytes.fromhex(DS_ORCA_CONFIG_HEX))
        dev = DeviceInfo(vid=0x0D8C, pid=0x0270, speed="HighSpeed")
        summary = analyze_architecture(dev, parsed)
        session = FakeIsochSession(
            initial_rate_hz=48000,
            valid_clocks={0x0D, 0x0F},
            supported_rates=[44100, 48000],
        )

        report = run_active_isoch_probe(
            session,
            parsed,
            summary,
            speed="HighSpeed",
            rates=[44100, 48000],
            drift_seconds=2,
        )

        self.assertEqual(report.full_duplex_rate_hz, 44100)
        self.assertEqual(report.full_duplex_duration_s, 2.0)

        # Last stream_isoch call is the full-duplex run (both out_ep and in_ep set)
        fd_call = session.stream_calls[-1]
        self.assertIsNotNone(fd_call["out_ep"])
        self.assertIsNotNone(fd_call["in_ep"])
        self.assertEqual(fd_call["sample_rate"], 44100)
        self.assertEqual(fd_call["in_frame_bytes"], 4)  # 2ch * 2B (16-bit alt 1)

        # Verify SET_CUR switched both CS 0x0D and CS 0x0F to 44100 before full-duplex run
        # (after step 2 ended on 48000)
        rate_writes = [
            ((w_idx >> 8) & 0xFF, struct.unpack("<I", data)[0])
            for (_, _, w_val, w_idx, data) in session.control_out_calls
            if ((w_val >> 8) & 0xFF) == 0x01 and len(data) == 4
        ]
        # Before the final restoration writes (back to 48000), the full-duplex setup wrote 44100
        # to both CS 0x0D and CS 0x0F
        self.assertIn((0x0D, 44100), rate_writes[-4:-2])
        self.assertIn((0x0F, 44100), rate_writes[-4:-2])

    def test_libusb_stream_isoch_accounting_status_and_inflight_free_guard(self) -> None:
        class FakeLibusb:
            def __init__(self, *, leak_one_inflight: bool = False) -> None:
                self.leak_one_inflight = leak_one_inflight
                self._allocs: list[ctypes.Array[ctypes.c_char]] = []
                self.submitted: list[int] = []
                self.cancelled: list[int] = []
                self.freed: list[int] = []
                self._pending: list[ctypes.POINTER(_LibusbTransfer)] = []
                self.stuck_addr: Optional[int] = None

            def libusb_kernel_driver_active(self, handle: Any, if_num: int) -> int:
                return 0

            def libusb_claim_interface(self, handle: Any, if_num: int) -> int:
                return LIBUSB_SUCCESS

            def libusb_release_interface(self, handle: Any, if_num: int) -> int:
                return LIBUSB_SUCCESS

            def libusb_set_interface_alt_setting(
                self, handle: Any, if_num: int, alt: int
            ) -> int:
                return LIBUSB_SUCCESS

            def libusb_close(self, handle: Any) -> None:
                pass

            def libusb_exit(self, ctx: Any) -> None:
                pass

            def libusb_alloc_transfer(self, num_iso: int) -> ctypes.POINTER(_LibusbTransfer):
                total = (
                    _LibusbTransfer.iso_packet_desc.offset
                    + num_iso * ctypes.sizeof(_LibusbIsoPacketDescriptor)
                )
                raw = ctypes.create_string_buffer(total)
                self._allocs.append(raw)
                return ctypes.cast(raw, ctypes.POINTER(_LibusbTransfer))

            def libusb_submit_transfer(self, xfer: ctypes.POINTER(_LibusbTransfer)) -> int:
                self.submitted.append(ctypes.addressof(xfer.contents))
                self._pending.append(xfer)
                return LIBUSB_SUCCESS

            def libusb_cancel_transfer(self, xfer: ctypes.POINTER(_LibusbTransfer)) -> int:
                self.cancelled.append(ctypes.addressof(xfer.contents))
                return LIBUSB_SUCCESS

            def libusb_free_transfer(self, xfer: ctypes.POINTER(_LibusbTransfer)) -> None:
                self.freed.append(ctypes.addressof(xfer.contents))

            def libusb_handle_events_timeout_completed(
                self, ctx: Any, tv: Any, completed: Any
            ) -> int:
                if not self._pending:
                    return LIBUSB_SUCCESS
                if self.leak_one_inflight and self.stuck_addr is None and len(self._pending) > 1:
                    self.stuck_addr = ctypes.addressof(self._pending[-1].contents)
                batch = [
                    x for x in self._pending if ctypes.addressof(x.contents) != self.stuck_addr
                ]
                self._pending = [
                    x for x in self._pending if ctypes.addressof(x.contents) == self.stuck_addr
                ]
                for xfer in batch:
                    pkt_count = xfer.contents.num_iso_packets
                    iso_arr = _get_iso_packet_array(xfer, pkt_count)
                    for i in range(pkt_count):
                        if i == 0:
                            # Simulate a non-completed error packet that must be ignored
                            iso_arr[i].status = LIBUSB_TRANSFER_ERROR
                            iso_arr[i].actual_length = 48
                        else:
                            iso_arr[i].status = LIBUSB_TRANSFER_COMPLETED
                            # IN uses 6-byte frames (24B = 4 frames/pkt), OUT uses 4-byte frames (24B = 6 frames/pkt)
                            iso_arr[i].actual_length = 24
                    xfer.contents.callback(xfer)
                return LIBUSB_SUCCESS

        # 1) Full-duplex OUT (4B/frame) + IN (6B/frame): verify IN-only frame count & status check
        fake_lib = FakeLibusb(leak_one_inflight=False)
        with mock.patch.object(linux_libusb, "ISOCH_NUM_URBS", 1), mock.patch.object(
            linux_libusb, "ISOCH_HS_PACKETS_PER_URB", 4
        ):
            session = LibusbIsochSession(fake_lib, ctypes.c_void_p(1), ctypes.c_void_p(2), [1])
            try:
                stats = session.stream_isoch(
                    out_ep=0x03,
                    out_payload_byte=0x00,
                    out_mps=104,
                    in_ep=0x81,
                    in_mps=156,
                    fb_ep=None,
                    fb_mps=0,
                    sample_rate=48000,
                    frame_bytes=4,
                    uframes_per_sec=8000,
                    duration_s=0.05,
                    in_frame_bytes=6,
                )
            finally:
                session.close()

        # 3 completed packets per URB (packet 0 had LIBUSB_TRANSFER_ERROR and must be ignored)
        # IN: 3 * (24 // 6) = 12 frames; OUT: 3 * (24 // 4) = 18 frames
        # Full-duplex total_frames must equal in_total_frames (never out + in = 30!)
        self.assertGreaterEqual(stats["in_total_frames"], 12)
        self.assertGreaterEqual(stats["out_total_frames"], 18)
        self.assertEqual(stats["total_frames"], stats["in_total_frames"])
        self.assertEqual(len(fake_lib.freed), 2)

        # 2) Stuck-inflight transfer after drain timeout must NOT be freed
        fake_lib_stuck = FakeLibusb(leak_one_inflight=True)
        with mock.patch.object(linux_libusb, "ISOCH_NUM_URBS", 2), mock.patch.object(
            linux_libusb, "ISOCH_HS_PACKETS_PER_URB", 4
        ), mock.patch.object(linux_libusb, "DEFAULT_ISOCH_DRAIN_TIMEOUT_MS", 50):
            session2 = LibusbIsochSession(
                fake_lib_stuck, ctypes.c_void_p(1), ctypes.c_void_p(2), [1]
            )
            try:
                session2.stream_isoch(
                    out_ep=0x03,
                    out_payload_byte=0x00,
                    out_mps=104,
                    in_ep=None,
                    in_mps=0,
                    fb_ep=None,
                    fb_mps=0,
                    sample_rate=48000,
                    frame_bytes=4,
                    uframes_per_sec=8000,
                    duration_s=0.05,
                )
            finally:
                session2.close()

        # 2 transfers allocated; 1 completed (freed), 1 stayed inflight (must NOT be freed)
        self.assertEqual(len(fake_lib_stuck.freed), 1)
        stuck_addr = ctypes.addressof(fake_lib_stuck._pending[0].contents)
        self.assertNotIn(stuck_addr, fake_lib_stuck.freed)

    def test_signal_handler_is_non_reentrant_during_teardown(self) -> None:
        class DummyLib:
            def libusb_kernel_driver_active(self, h: Any, i: int) -> int:
                return 0

            def libusb_claim_interface(self, h: Any, i: int) -> int:
                return LIBUSB_SUCCESS

            def libusb_release_interface(self, h: Any, i: int) -> int:
                return LIBUSB_SUCCESS

            def libusb_close(self, h: Any) -> None:
                pass

            def libusb_exit(self, c: Any) -> None:
                pass

        session = LibusbIsochSession(DummyLib(), ctypes.c_void_p(1), ctypes.c_void_p(2), [])
        try:
            with self.assertRaises(KeyboardInterrupt):
                session._handle_signal(2, None)
            # Second signal during teardown must be ignored (no KeyboardInterrupt)
            session._handle_signal(2, None)
            session._handle_signal(15, None)
        finally:
            session.close()

    def test_libusb_control_transport_detaches_claims_releases_and_reattaches(self) -> None:
        events: list[tuple[str, int]] = []

        class TrackingLib:
            def __init__(self, active_ifs: set[int]) -> None:
                self._active = active_ifs
                self.closed = False
                self.exited = False

            def libusb_kernel_driver_active(self, handle: Any, if_num: int) -> int:
                events.append(("active", if_num))
                return 1 if if_num in self._active else 0

            def libusb_detach_kernel_driver(self, handle: Any, if_num: int) -> int:
                events.append(("detach", if_num))
                return LIBUSB_SUCCESS

            def libusb_claim_interface(self, handle: Any, if_num: int) -> int:
                events.append(("claim", if_num))
                return LIBUSB_SUCCESS

            def libusb_release_interface(self, handle: Any, if_num: int) -> int:
                events.append(("release", if_num))
                return LIBUSB_SUCCESS

            def libusb_attach_kernel_driver(self, handle: Any, if_num: int) -> int:
                events.append(("attach", if_num))
                return LIBUSB_SUCCESS

            def libusb_close(self, handle: Any) -> None:
                self.closed = True

            def libusb_exit(self, ctx: Any) -> None:
                self.exited = True

        # IF 0 (AC) and IF 3 (HID) have active kernel drivers; IF 4 (DFU) does not
        fake_lib = TrackingLib(active_ifs={0, 3})
        parsed = ParsedDescriptors(
            ac_interfaces=[0],
            hid_interfaces=[HidInterfaceInfo(if_num=3)],
            dfu_interfaces=[{"if_num": 4}],
        )
        dev = DeviceInfo(vid=0x20B1, pid=0x0008, bus=1, address=5)
        backend = LinuxLibusbBackend()

        with mock.patch.object(
            backend,
            "_open_matching_device",
            return_value=(fake_lib, ctypes.c_void_p(10), ctypes.c_void_p(20), dev),
        ):
            transport = backend.open_control_transport(dev, parsed)
            self.assertIsInstance(transport, LibusbControlTransport)
            assert isinstance(transport, LibusbControlTransport)

            # Signal handler must be non-reentrant
            with self.assertRaises(KeyboardInterrupt):
                transport._handle_signal(2, None)
            transport._handle_signal(2, None)
            transport._handle_signal(15, None)

            transport.close()

        self.assertEqual(
            events,
            [
                ("active", 0),
                ("detach", 0),
                ("claim", 0),
                ("active", 3),
                ("detach", 3),
                ("claim", 3),
                ("active", 4),
                ("claim", 4),
                ("release", 4),
                ("release", 3),
                ("release", 0),
                ("attach", 3),
                ("attach", 0),
            ],
        )
        self.assertTrue(fake_lib.closed)
        self.assertTrue(fake_lib.exited)

        # open_control_transport must propagate UsbTransportError (e.g. ACCESS_DENIED)
        with mock.patch.object(
            backend,
            "_open_matching_device",
            side_effect=UsbTransportError("ACCESS_DENIED", "libusb_open: ACCESS_DENIED (-3)"),
        ):
            with self.assertRaises(UsbTransportError) as err_ctx:
                backend.open_control_transport(dev, parsed)
            self.assertEqual(err_ctx.exception.code, "ACCESS_DENIED")

    def test_linux_list_devices_filters_to_usb_audio_only(self) -> None:
        # Build two mock libusb devices: dev 1 (Audio 0x01) and dev 2 (HID-only 0x03)
        audio_alt = _LibusbInterfaceDescriptor(bInterfaceClass=0x01)
        audio_if = _LibusbInterface(altsetting=ctypes.pointer(audio_alt), num_altsetting=1)
        audio_cfg = _LibusbConfigDescriptor(bNumInterfaces=1, interface=ctypes.pointer(audio_if))

        hid_alt = _LibusbInterfaceDescriptor(bInterfaceClass=0x03)
        hid_if = _LibusbInterface(altsetting=ctypes.pointer(hid_alt), num_altsetting=1)
        hid_cfg = _LibusbConfigDescriptor(bNumInterfaces=1, interface=ctypes.pointer(hid_if))

        freed_cfgs: list[int] = []

        class MockListLib:
            def __init__(self) -> None:
                self._dev_arr = (ctypes.c_void_p * 2)(101, 202)

            def libusb_init(self, ctx_ptr: Any) -> int:
                ctx_ptr._obj.value = 1
                return LIBUSB_SUCCESS

            def libusb_exit(self, ctx: Any) -> None:
                pass

            def libusb_get_device_list(self, ctx: Any, list_ptr: Any) -> int:
                addr = ctypes.c_void_p(ctypes.addressof(self._dev_arr))
                ctypes.memmove(list_ptr, ctypes.byref(addr), ctypes.sizeof(ctypes.c_void_p))
                return 2

            def libusb_free_device_list(self, dev_list: Any, unref: int) -> None:
                pass

            def libusb_get_device_descriptor(self, dev: int, desc_ptr: Any) -> int:
                d = desc_ptr._obj
                if dev == 101:
                    d.idVendor = 0x0D8C
                    d.idProduct = 0x0270
                    d.bcdUSB = 0x0200
                    d.iManufacturer = 1
                    d.iProduct = 2
                else:
                    d.idVendor = 0x046D
                    d.idProduct = 0xC52B
                    d.bcdUSB = 0x0200
                return LIBUSB_SUCCESS

            def libusb_get_active_config_descriptor(self, dev: int, cfg_ptr: Any) -> int:
                cfg = audio_cfg if dev == 101 else hid_cfg
                addr = ctypes.c_void_p(ctypes.addressof(cfg))
                ctypes.memmove(cfg_ptr, ctypes.byref(addr), ctypes.sizeof(ctypes.c_void_p))
                return LIBUSB_SUCCESS

            def libusb_free_config_descriptor(self, cfg_ptr: Any) -> None:
                freed_cfgs.append(ctypes.addressof(cfg_ptr.contents))

            def libusb_get_device_speed(self, dev: int) -> int:
                return 3

            def libusb_get_bus_number(self, dev: int) -> int:
                return 1

            def libusb_get_device_address(self, dev: int) -> int:
                return 7 if dev == 101 else 8

            def libusb_open(self, dev: int, handle_ptr: Any) -> int:
                handle_ptr._obj.value = 500
                return LIBUSB_SUCCESS

            def libusb_close(self, handle: Any) -> None:
                pass

            def libusb_get_string_descriptor_ascii(
                self, handle: Any, idx: int, buf: Any, length: int
            ) -> int:
                table = {1: b"Dolphin Sound", 2: b"DS-ORCA MK3"}
                raw = table.get(idx)
                if raw is None:
                    return LIBUSB_ERROR_PIPE
                ctypes.memmove(buf, raw, len(raw))
                return len(raw)

        backend = LinuxLibusbBackend()
        backend._lib = MockListLib()  # type: ignore[assignment]
        devices = backend.list_devices()

        self.assertEqual(len(devices), 1)
        self.assertEqual(devices[0].vid, 0x0D8C)
        self.assertEqual(devices[0].pid, 0x0270)
        self.assertEqual(devices[0].manufacturer, "Dolphin Sound")
        self.assertEqual(devices[0].product, "DS-ORCA MK3")
        self.assertEqual(len(freed_cfgs), 2)

    def test_linux_read_descriptors_populates_strings_and_hid_report_descriptor(self) -> None:
        raw_cfg = bytes.fromhex(DS_ORCA_CONFIG_HEX)
        # 18-byte USB Device Descriptor with iManufacturer=1, iProduct=2, iSerialNumber=3
        raw_dev = bytes(
            [
                18, 0x01, 0x00, 0x02, 0xEF, 0x02, 0x01, 64,
                0x8C, 0x0D, 0x70, 0x02, 0x04, 0x01, 1, 2, 3, 1,
            ]
        )
        # Vendor 0xFF00 HID Report Descriptor with Feature Report ID 5 (16 bytes)
        raw_hid_report = bytes.fromhex("0600ff0901a101850575089510b102c0")

        def _make_mock_lib(*, fail_hid: bool = False) -> tuple[Any, list[tuple[str, int]]]:
            hid_events: list[tuple[str, int]] = []

            class MockReadLib:
                def libusb_control_transfer(
                    self,
                    handle: Any,
                    bm_req: int,
                    b_req: int,
                    w_val: int,
                    w_idx: int,
                    buf_ptr: Any,
                    length: int,
                    timeout: int,
                ) -> int:
                    if bm_req == 0x80 and b_req == 0x06 and w_val == 0x0100:
                        data = raw_dev[:length]
                    elif bm_req == 0x80 and b_req == 0x06 and w_val == 0x0200:
                        data = raw_cfg[:length]
                    elif bm_req == 0x81 and b_req == 0x06 and w_val == 0x2200:
                        if fail_hid:
                            return LIBUSB_ERROR_ACCESS
                        data = raw_hid_report[:length]
                    else:
                        return LIBUSB_ERROR_PIPE
                    ctypes.memmove(buf_ptr, data, len(data))
                    return len(data)

                def libusb_get_string_descriptor_ascii(
                    self, handle: Any, idx: int, buf: Any, length: int
                ) -> int:
                    table = {1: b"Dolphin Sound", 2: b"DS-ORCA MK3", 3: b"SN-999"}
                    raw = table.get(idx)
                    if raw is None:
                        return LIBUSB_ERROR_PIPE
                    ctypes.memmove(buf, raw, len(raw))
                    return len(raw)

                def libusb_kernel_driver_active(self, handle: Any, if_num: int) -> int:
                    hid_events.append(("active", if_num))
                    return 1

                def libusb_detach_kernel_driver(self, handle: Any, if_num: int) -> int:
                    hid_events.append(("detach", if_num))
                    return LIBUSB_SUCCESS

                def libusb_claim_interface(self, handle: Any, if_num: int) -> int:
                    hid_events.append(("claim", if_num))
                    return LIBUSB_SUCCESS

                def libusb_release_interface(self, handle: Any, if_num: int) -> int:
                    hid_events.append(("release", if_num))
                    return LIBUSB_SUCCESS

                def libusb_attach_kernel_driver(self, handle: Any, if_num: int) -> int:
                    hid_events.append(("attach", if_num))
                    return LIBUSB_SUCCESS

                def libusb_close(self, handle: Any) -> None:
                    pass

                def libusb_exit(self, ctx: Any) -> None:
                    pass

            return MockReadLib(), hid_events

        # 1) Happy path: strings + HID Report Descriptor parsed, HID interface detached & reattached
        mock_lib, hid_events = _make_mock_lib(fail_hid=False)
        dev_info = DeviceInfo(vid=0x0D8C, pid=0x0270, speed="HighSpeed")
        backend = LinuxLibusbBackend()
        with mock.patch.object(
            backend,
            "_open_matching_device",
            return_value=(mock_lib, ctypes.c_void_p(1), ctypes.c_void_p(2), dev_info),
        ):
            info, parsed = backend.read_descriptors(0x0D8C, 0x0270)

        self.assertEqual(parsed.strings, {1: "Dolphin Sound", 2: "DS-ORCA MK3", 3: "SN-999"})
        self.assertEqual(info.manufacturer, "Dolphin Sound")
        self.assertEqual(info.product, "DS-ORCA MK3")
        self.assertEqual(info.serial, "SN-999")
        self.assertEqual(len(parsed.hid_interfaces), 1)
        hid_if = parsed.hid_interfaces[0]
        self.assertEqual(hid_if.source, "raw_descriptor")
        self.assertEqual(hid_if.raw_descriptor_hex, raw_hid_report.hex())
        self.assertEqual(hid_if.parsed_caps.get("vendor_usage_pages"), [0xFF00])
        self.assertEqual(hid_if.parsed_caps.get("feature_report_ids"), [5])
        self.assertIsNone(hid_if.error)
        self.assertEqual(
            hid_events,
            [
                ("active", hid_if.if_num),
                ("detach", hid_if.if_num),
                ("claim", hid_if.if_num),
                ("release", hid_if.if_num),
                ("attach", hid_if.if_num),
            ],
        )

        # 2) HID GET_DESCRIPTOR failure falls back cleanly without failing read_descriptors
        mock_lib_fail, hid_events_fail = _make_mock_lib(fail_hid=True)
        dev_info2 = DeviceInfo(vid=0x0D8C, pid=0x0270, speed="HighSpeed")
        with mock.patch.object(
            backend,
            "_open_matching_device",
            return_value=(mock_lib_fail, ctypes.c_void_p(1), ctypes.c_void_p(2), dev_info2),
        ):
            _, parsed_fail = backend.read_descriptors(0x0D8C, 0x0270)

        self.assertEqual(len(parsed_fail.hid_interfaces), 1)
        self.assertIsNone(parsed_fail.hid_interfaces[0].raw_descriptor_hex)
        self.assertIn("ACCESS_DENIED", parsed_fail.hid_interfaces[0].error or "")
        self.assertIn(("release", parsed_fail.hid_interfaces[0].if_num), hid_events_fail)
        self.assertIn(("attach", parsed_fail.hid_interfaces[0].if_num), hid_events_fail)


if __name__ == "__main__":
    unittest.main()
