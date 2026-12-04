from __future__ import annotations

import struct
import unittest
from typing import Callable

from tests.fixtures.descriptors import (
    DS_ORCA_CONFIG_HEX,
    build_uac1_stereo_config,
    build_uac2_xmos_dsd_async_config,
    build_vendor_hid_report_desc,
)
from usb_audio_probe.backends.base import ControlTransport, UsbTransportError
from usb_audio_probe.descriptors.hid import parse_hid_report_descriptor
from usb_audio_probe.descriptors.parser import parse_config_descriptor
from usb_audio_probe.models import HidInterfaceInfo
from usb_audio_probe.probers.ep0 import (
    _safe_control_in,
    decode_uac2_s16_range,
    decode_uac2_u32_range,
    probe_ep0_controls,
)


class FakeControlTransport:
    """In-memory ControlTransport recording every EP0 IN transfer."""

    name = "fake"

    def __init__(
        self,
        handler: Callable[[int, int, int, int, int], bytes],
    ) -> None:
        self._handler = handler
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
        return self._handler(bm_request_type, b_request, w_value, w_index, length)


def _pack_u32_range(triplets: list[tuple[int, int, int]]) -> bytes:
    out = struct.pack("<H", len(triplets))
    for lo, hi, res in triplets:
        out += struct.pack("<III", lo, hi, res)
    return out


def _pack_s16_range(triplets: list[tuple[int, int, int]]) -> bytes:
    out = struct.pack("<H", len(triplets))
    for lo, hi, res in triplets:
        out += struct.pack("<hhh", lo, hi, res)
    return out


class TestRangeDecoders(unittest.TestCase):
    def test_decode_uac2_s16_range(self) -> None:
        # -60.0 dB to 0.0 dB in 0.5 dB steps (-15360, 0, 128)
        raw = _pack_s16_range([(-15360, 0, 128)])
        decoded = decode_uac2_s16_range(raw)
        self.assertEqual(
            decoded,
            [{"min_db": -60.0, "max_db": 0.0, "res_db": 0.5}],
        )
        self.assertEqual(decode_uac2_s16_range(b""), [])

    def test_decode_uac2_u32_range(self) -> None:
        raw = _pack_u32_range([(44100, 44100, 0), (48000, 192000, 48000)])
        decoded = decode_uac2_u32_range(raw)
        self.assertEqual(
            decoded,
            [
                {"min": 44100, "max": 44100, "res": 0},
                {"min": 48000, "max": 192000, "res": 48000},
            ],
        )
        self.assertEqual(decode_uac2_u32_range(b"\x01"), [])


class TestSafetyGuard(unittest.TestCase):
    def test_rejects_out_and_vendor_requests(self) -> None:
        transport = FakeControlTransport(lambda *_: b"\x00")
        # OUT request (bit 7 == 0)
        with self.assertRaises(ValueError):
            _safe_control_in(transport, 0x21, 0x01, 0x0100, 0x0D00, 4)
        # Vendor IN requests (0xC0 / 0xC1)
        with self.assertRaises(ValueError):
            _safe_control_in(transport, 0xC0, 0x01, 0x0000, 0x0000, 4)
        with self.assertRaises(ValueError):
            _safe_control_in(transport, 0xC1, 0x01, 0x0000, 0x0000, 4)
        # Vendor OUT request (0x40)
        with self.assertRaises(ValueError):
            _safe_control_in(transport, 0x40, 0x01, 0x0000, 0x0000, 4)
        # None of those should have reached the transport
        self.assertEqual(transport.calls, [])


class TestEp0Prober(unittest.TestCase):
    def test_uac2_dynamic_entity_walk(self) -> None:
        parsed = parse_config_descriptor(bytes.fromhex(DS_ORCA_CONFIG_HEX))
        rates_raw = _pack_u32_range(
            [
                (44100, 44100, 0),
                (48000, 48000, 0),
                (96000, 96000, 0),
                (192000, 192000, 0),
            ]
        )
        vol_range_raw = _pack_s16_range([(-15360, 0, 256)])  # -60.0 to 0.0 dB, 1.0 dB step

        def handler(
            bm_req: int, b_req: int, w_val: int, w_idx: int, length: int
        ) -> bytes:
            unit_id = (w_idx >> 8) & 0xFF
            cs = (w_val >> 8) & 0xFF
            if unit_id in (0x0D, 0x0F):
                if cs == 0x01 and b_req == 0x01:
                    return struct.pack("<I", 48000 if unit_id == 0x0D else 96000)
                if cs == 0x01 and b_req == 0x02:
                    return rates_raw
                if cs == 0x02 and b_req == 0x01:
                    return b"\x01"
            if unit_id in (0x09, 0x0B, 0x11):
                if cs == 0x01 and b_req == 0x01:  # MUTE CUR
                    return b"\x00"
                if cs == 0x02 and b_req == 0x01:  # VOLUME CUR (-6.5 dB = -1664)
                    return struct.pack("<h", -1664)
                if cs == 0x02 and b_req == 0x02:  # VOLUME RANGE
                    return vol_range_raw
            if unit_id == 0x12:
                if cs == 0x01 and b_req == 0x01:  # MU_MIXER_CONTROL CUR (-3.0 dB)
                    return struct.pack("<h", -768)
                if cs == 0x01 and b_req == 0x02:  # MU_MIXER_CONTROL RANGE
                    return vol_range_raw
                if cs == 0x02 and b_req == 0x01:  # MU_CLUSTER_CONTROL CUR
                    return struct.pack("<BIB", 2, 0x00000003, 0)
            raise UsbTransportError("STALL")

        transport = FakeControlTransport(handler)
        report = probe_ep0_controls(transport, parsed, vendor_probe=False)

        self.assertEqual(report.transport, "fake")
        self.assertFalse(report.vendor_probe_enabled)
        self.assertEqual(report.errors, [])

        # Verify all DS-ORCA dynamic entities were walked
        walked_units = {r.unit_id for r in report.results if r.status == "ok"}
        self.assertEqual(walked_units, {0x0D, 0x0F, 0x09, 0x0B, 0x11, 0x12})

        # Verify clock frequency, ranges, and valid flag
        cs0d_cur = [
            r
            for r in report.results
            if r.unit_id == 0x0D and r.control_name == "sampling_freq" and r.request_type == "CUR"
        ]
        self.assertEqual(len(cs0d_cur), 1)
        self.assertEqual(cs0d_cur[0].decoded_value, 48000)

        cs0d_range = [
            r
            for r in report.results
            if r.unit_id == 0x0D and r.control_name == "sampling_freq" and r.request_type == "RANGE"
        ]
        self.assertEqual(len(cs0d_range), 1)
        self.assertEqual(len(cs0d_range[0].decoded_value), 4)
        self.assertEqual(cs0d_range[0].decoded_value[-1]["max"], 192000)

        cs0d_valid = [
            r
            for r in report.results
            if r.unit_id == 0x0D and r.control_name == "clock_valid" and r.request_type == "CUR"
        ]
        self.assertEqual(len(cs0d_valid), 1)
        self.assertTrue(cs0d_valid[0].decoded_value)

        # Verify FU volume CUR and RANGE decoded in dB (1/256 dB)
        fu09_vol_cur = [
            r
            for r in report.results
            if r.unit_id == 0x09 and r.control_name == "volume" and r.request_type == "CUR"
        ]
        self.assertEqual(len(fu09_vol_cur), 2)  # ch1 & ch2
        self.assertAlmostEqual(fu09_vol_cur[0].decoded_value, -6.5)

        fu09_vol_range = [
            r
            for r in report.results
            if r.unit_id == 0x09 and r.control_name == "volume" and r.request_type == "RANGE"
        ]
        self.assertEqual(len(fu09_vol_range), 2)
        self.assertEqual(
            fu09_vol_range[0].decoded_value,
            [{"min_db": -60.0, "max_db": 0.0, "res_db": 1.0}],
        )

        # Verify MIXER 0x12 MCN cell + cluster control
        mix_cur = [
            r
            for r in report.results
            if r.unit_id == 0x12 and r.control_name == "mixer" and r.request_type == "CUR"
        ]
        self.assertGreaterEqual(len(mix_cur), 1)
        self.assertAlmostEqual(mix_cur[0].decoded_value, -3.0)

        mix_cluster = [
            r
            for r in report.results
            if r.unit_id == 0x12 and r.control_name == "cluster" and r.request_type == "CUR"
        ]
        self.assertEqual(len(mix_cluster), 1)
        self.assertEqual(mix_cluster[0].decoded_value["channels"], 2)
        self.assertEqual(mix_cluster[0].decoded_value["channel_config"], 0x00000003)

    def test_ep0_stall_and_timeout_recorded_without_abort(self) -> None:
        parsed = parse_config_descriptor(bytes.fromhex(DS_ORCA_CONFIG_HEX))

        def handler(
            bm_req: int, b_req: int, w_val: int, w_idx: int, length: int
        ) -> bytes:
            unit_id = (w_idx >> 8) & 0xFF
            cs = (w_val >> 8) & 0xFF
            cn = w_val & 0xFF
            if unit_id == 0x09 and cn == 0:
                raise UsbTransportError("STALL", "FU 0x09 CN=0 stalled")
            if unit_id == 0x0F:
                raise UsbTransportError("TIMEOUT", "CS 0x0F timed out")
            if unit_id == 0x0D:
                if cs == 0x01 and b_req == 0x01:
                    return struct.pack("<I", 48000)
                if cs == 0x01 and b_req == 0x02:
                    return _pack_u32_range([(48000, 48000, 0)])
                if cs == 0x02:
                    return b"\x01"
            if unit_id in (0x09, 0x0B, 0x11):
                if cs == 0x01:
                    return b"\x00"
                if cs == 0x02 and b_req == 0x01:
                    return struct.pack("<h", 0)
                if cs == 0x02 and b_req == 0x02:
                    return _pack_s16_range([(-12800, 0, 256)])
            if unit_id == 0x12:
                if cs == 0x01 and b_req == 0x01:
                    return struct.pack("<h", 0)
                if cs == 0x01 and b_req == 0x02:
                    return _pack_s16_range([(-12800, 0, 256)])
                if cs == 0x02:
                    return struct.pack("<BIB", 2, 0x00000003, 0)
            raise UsbTransportError("STALL")

        transport = FakeControlTransport(handler)
        report = probe_ep0_controls(transport, parsed, vendor_probe=False)

        fu09_cn0_errors = [
            r
            for r in report.results
            if r.unit_id == 0x09 and r.channel == 0 and r.status == "error"
        ]
        self.assertGreaterEqual(len(fu09_cn0_errors), 1)
        self.assertEqual(fu09_cn0_errors[0].error, "STALL")

        cs0f_errors = [
            r for r in report.results if r.unit_id == 0x0F and r.status == "error"
        ]
        self.assertGreaterEqual(len(cs0f_errors), 1)
        self.assertTrue(all(r.error == "TIMEOUT" for r in cs0f_errors))

        # Subsequent entities FU 0x0B and MIXER 0x12 must still succeed
        fu0b_ok = [r for r in report.results if r.unit_id == 0x0B and r.status == "ok"]
        mix12_ok = [r for r in report.results if r.unit_id == 0x12 and r.status == "ok"]
        self.assertGreater(len(fu0b_ok), 0)
        self.assertGreater(len(mix12_ok), 0)
        self.assertTrue(any("STALL" in e for e in report.errors))
        self.assertTrue(any("TIMEOUT" in e for e in report.errors))

    def test_vendor_probe_off_by_default_and_scoped_when_on(self) -> None:
        parsed = parse_config_descriptor(build_uac2_xmos_dsd_async_config())
        # Place DFU at IF 4 and attach HID interface with Feature Report ID 5
        parsed.dfu_interfaces[0]["if_num"] = 4
        parsed.hid_interfaces.append(
            HidInterfaceInfo(
                if_num=3,
                parsed_caps=parse_hid_report_descriptor(build_vendor_hid_report_desc()),
            )
        )

        def handler(
            bm_req: int, b_req: int, w_val: int, w_idx: int, length: int
        ) -> bytes:
            unit_id = (w_idx >> 8) & 0xFF
            if_num = w_idx & 0xFF
            cs = (w_val >> 8) & 0xFF
            if unit_id in (0x29, 0x2A):
                if cs == 0x01 and b_req == 0x01:
                    return struct.pack("<I", 48000)
                if cs == 0x01 and b_req == 0x02:
                    return _pack_u32_range([(44100, 192000, 0)])
                if cs == 0x02:
                    return b"\x01"
            if unit_id == 0x28:
                return b"\x01"
            if unit_id == 0x30:
                if cs == 0x01:
                    return b"\xDE\xAD\xBE\xEF"
                raise UsbTransportError("STALL")
            if if_num == 3 and b_req == 0x01 and (w_val >> 8) == 0x03:
                return bytes([w_val & 0xFF]) + b"\x11" * 16
            if if_num == 4 and b_req == 0x03:
                return struct.pack("<B3sBB", 0, (250).to_bytes(3, "little"), 2, 0)
            raise UsbTransportError("STALL")

        # 1. Default vendor_probe=False: ZERO XU / HID / DFU calls
        t_off = FakeControlTransport(handler)
        rep_off = probe_ep0_controls(t_off, parsed)
        self.assertFalse(rep_off.vendor_probe_enabled)
        self.assertFalse(any(r.unit_id == 0x30 for r in rep_off.results))
        self.assertFalse(any(r.unit_kind == "HidInterface" for r in rep_off.results))
        self.assertFalse(any(r.unit_kind == "DfuInterface" for r in rep_off.results))
        for bm_req, b_req, w_val, w_idx, _ in t_off.calls:
            self.assertNotEqual((w_idx >> 8) & 0xFF, 0x30)
            self.assertNotEqual(w_idx & 0xFF, 3)
            self.assertNotEqual(w_idx & 0xFF, 4)

        # 2. vendor_probe=True: strictly bmRequestType == 0xA1, never 0xC0/0xC1 or OUT
        t_on = FakeControlTransport(handler)
        rep_on = probe_ep0_controls(t_on, parsed, vendor_probe=True)
        self.assertTrue(rep_on.vendor_probe_enabled)
        self.assertGreater(len(t_on.calls), len(t_off.calls))
        for bm_req, _, _, _, _ in t_on.calls:
            self.assertEqual(bm_req, 0xA1)
            self.assertTrue(bm_req & 0x80)
            self.assertNotEqual(bm_req & 0x60, 0x40)

        xu_ok = [r for r in rep_on.results if r.unit_id == 0x30 and r.status == "ok"]
        self.assertEqual(len(xu_ok), 1)
        self.assertEqual(xu_ok[0].raw_hex, "deadbeef")

        hid_ok = [
            r for r in rep_on.results if r.unit_kind == "HidInterface" and r.status == "ok"
        ]
        self.assertEqual(len(hid_ok), 1)
        self.assertEqual(hid_ok[0].if_num, 3)
        self.assertEqual(hid_ok[0].control_selector, 5)

        dfu_ok = [
            r for r in rep_on.results if r.unit_kind == "DfuInterface" and r.status == "ok"
        ]
        self.assertEqual(len(dfu_ok), 1)
        self.assertEqual(dfu_ok[0].if_num, 4)
        self.assertEqual(dfu_ok[0].decoded_value["state"], 2)
        self.assertEqual(dfu_ok[0].decoded_value["poll_timeout_ms"], 250)

    def test_uac1_get_cur_min_max_res(self) -> None:
        parsed = parse_config_descriptor(build_uac1_stereo_config())

        def handler(
            bm_req: int, b_req: int, w_val: int, w_idx: int, length: int
        ) -> bytes:
            unit_id = (w_idx >> 8) & 0xFF
            cs = (w_val >> 8) & 0xFF
            if unit_id == 0x02:
                if cs == 0x01 and b_req == 0x81:  # MUTE GET_CUR
                    return b"\x00"
                if cs == 0x02:  # VOLUME
                    if b_req == 0x81:  # GET_CUR: -12.0 dB
                        return struct.pack("<h", -3072)
                    if b_req == 0x82:  # GET_MIN: -60.0 dB
                        return struct.pack("<h", -15360)
                    if b_req == 0x83:  # GET_MAX: 0.0 dB
                        return struct.pack("<h", 0)
                    if b_req == 0x84:  # GET_RES: 0.5 dB
                        return struct.pack("<h", 128)
            raise UsbTransportError("STALL")

        transport = FakeControlTransport(handler)
        report = probe_ep0_controls(transport, parsed)

        self.assertEqual(report.errors, [])
        # Verify 0x81/0x82/0x83/0x84 requests were issued
        b_reqs = {call[1] for call in transport.calls}
        self.assertEqual(b_reqs, {0x81, 0x82, 0x83, 0x84})

        # Verify ch1 volume CUR/MIN/MAX/RES decoded in 1/256 dB
        ch1_vol = {
            r.request_type: r.decoded_value
            for r in report.results
            if r.unit_id == 0x02 and r.control_name == "volume" and r.channel == 1
        }
        self.assertAlmostEqual(ch1_vol["GET_CUR"], -12.0)
        self.assertAlmostEqual(ch1_vol["GET_MIN"], -60.0)
        self.assertAlmostEqual(ch1_vol["GET_MAX"], 0.0)
        self.assertAlmostEqual(ch1_vol["GET_RES"], 0.5)

        # Verify ch0 mute decoded as bool
        ch0_mute = [
            r
            for r in report.results
            if r.unit_id == 0x02 and r.control_name == "mute" and r.channel == 0
        ]
        self.assertEqual(len(ch0_mute), 1)
        self.assertIs(ch0_mute[0].decoded_value, False)


if __name__ == "__main__":
    unittest.main()
