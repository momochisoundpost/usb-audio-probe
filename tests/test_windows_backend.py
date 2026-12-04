from __future__ import annotations

import ctypes
import inspect
import struct
import unittest
from pathlib import Path
from unittest import mock

from usb_audio_probe.backends.base import ControlTransport, ProbeBackend, UsbTransportError
from usb_audio_probe.backends.windows import (
    HIDD_ATTRIBUTES,
    HIDP_CAPS,
    KSPROPERTY_DESCRIPTION,
    KSPROPERTY_MEMBERSHEADER,
    KSPROPERTY_STEPPING_LONG,
    PROPVARIANT,
    WinUsbControlTransport,
    WindowsBackend,
    _PROPVARIANT_BLOB,
    _normalize_container_id,
    _select_wasapi_endpoint_match,
    build_hidp_interface_info,
    parse_ks_stepping_long_range,
)
from usb_audio_probe.models import DeviceInfo, ParsedDescriptors


class TestWindowsBackend(unittest.TestCase):
    def test_parse_ks_stepping_long_range(self) -> None:
        hdr_sz = ctypes.sizeof(KSPROPERTY_DESCRIPTION)
        mem_sz = ctypes.sizeof(KSPROPERTY_MEMBERSHEADER)
        step_sz = ctypes.sizeof(KSPROPERTY_STEPPING_LONG)
        self.assertEqual(hdr_sz + mem_sz + step_sz, 68)

        # min=-45.0 dB, max=0.0 dB, step=1.0 dB in 1/65536 dB fixed-point
        min_fp = int(-45.0 * 65536)
        max_fp = int(0.0 * 65536)
        step_fp = int(1.0 * 65536)

        raw = (
            b"\x00" * (hdr_sz + mem_sz)
            + struct.pack("<Iii", step_fp, min_fp, max_fp)
        )
        self.assertEqual(len(raw), 68)

        decoded = parse_ks_stepping_long_range(raw)
        self.assertIsNotNone(decoded)
        assert decoded is not None
        self.assertEqual(decoded["min_db"], -45.0)
        self.assertEqual(decoded["max_db"], 0.0)
        self.assertEqual(decoded["step_db"], 1.0)

        # Short buffer returns None
        self.assertIsNone(parse_ks_stepping_long_range(raw[:67]))
        self.assertIsNone(parse_ks_stepping_long_range(b""))

    def test_build_hidp_interface_info_sets_win32_source(self) -> None:
        caps = {
            "usage_page": 0xFF00,
            "usage": 0x0001,
            "input_report_byte_length": 16,
            "output_report_byte_length": 16,
            "feature_report_byte_length": 64,
        }
        info = build_hidp_interface_info(if_num=3, caps=caps)
        self.assertEqual(info.if_num, 3)
        self.assertEqual(info.source, "win32_hidp")
        self.assertIsNone(info.raw_descriptor_hex)
        self.assertEqual(info.parsed_caps["usage_page"], 0xFF00)
        self.assertEqual(info.parsed_caps["usage"], 0x0001)
        self.assertEqual(info.parsed_caps["input_report_byte_length"], 16)
        self.assertEqual(info.parsed_caps["output_report_byte_length"], 16)
        self.assertEqual(info.parsed_caps["feature_report_byte_length"], 64)

    def test_windows_backend_protocol_and_no_hardcoded_ids(self) -> None:
        backend = WindowsBackend()
        self.assertIsInstance(backend, ProbeBackend)

        dev = DeviceInfo(vid=0x1234, pid=0x5678, speed="HighSpeed")
        parsed = ParsedDescriptors()
        isoch = backend.probe_isoch_streaming(dev, parsed)
        self.assertFalse(isoch.executed)
        self.assertIsNotNone(isoch.skip_reason)
        assert isoch.skip_reason is not None
        self.assertIn("Linux libusb-1.0", isoch.skip_reason)

        # Verify zero hardcoded DS-ORCA MK3 VID/PID or product strings in backends/windows.py
        src_path = Path(inspect.getfile(WindowsBackend))
        src_text = src_path.read_text(encoding="utf-8")
        for forbidden in ("0x0D8C", "0x0270", "0D8C", "0270", "DS-ORCA", "dsorca"):
            self.assertNotIn(
                forbidden.lower(),
                src_text.lower(),
                f"Found forbidden hardcoded identifier {forbidden!r} in {src_path}",
            )

    def test_hid_struct_sizes(self) -> None:
        self.assertEqual(ctypes.sizeof(HIDD_ATTRIBUTES), 12)
        self.assertEqual(ctypes.sizeof(HIDP_CAPS), 64)

    def test_winusb_control_transport_contract_and_error_handling(self) -> None:
        fake_k32 = mock.MagicMock()
        fake_winusb = mock.MagicMock()

        def fake_ctrl_ok(wusb_h, pkt, buf, length, xfer_ptr, overlapped):
            payload = b"\x01\x02\x03\x04"
            ctypes.memmove(buf, payload, len(payload))
            ctypes.memmove(xfer_ptr, struct.pack("<I", len(payload)), 4)
            return 1

        fake_winusb.WinUsb_ControlTransfer.side_effect = fake_ctrl_ok

        transport = WinUsbControlTransport(
            k32=fake_k32,
            winusb=fake_winusb,
            file_handle=100,
            winusb_handle=ctypes.c_void_p(200),
            path=r"\\?\usb#vid_1234&pid_5678",
            instance_id=r"USB\VID_1234&PID_5678\0001",
        )
        self.assertIsInstance(transport, ControlTransport)

        with transport as t:
            data = t.control_in(0xA1, 0x01, 0x0100, 0x0100, 4)
            self.assertEqual(data, b"\x01\x02\x03\x04")

            # Simulate transfer failure -> UsbTransportError
            fake_winusb.WinUsb_ControlTransfer.side_effect = lambda *args: 0
            with mock.patch("ctypes.get_last_error", return_value=121):
                with self.assertRaises(UsbTransportError) as ctx:
                    t.control_in(0xA1, 0x01, 0x0100, 0x0100, 4)
            self.assertEqual(ctx.exception.code, "TIMEOUT")

        # Context exit must free WinUSB handle and close file handle once
        fake_winusb.WinUsb_Free.assert_called_once()
        fake_k32.CloseHandle.assert_called_once_with(100)

    def test_propvariant_layout_32_and_64_bit(self) -> None:
        ptr_size = ctypes.sizeof(ctypes.c_void_p)
        self.assertEqual(PROPVARIANT.vt.offset, 0)
        self.assertEqual(PROPVARIANT.pwszVal.offset, 8)
        self.assertEqual(PROPVARIANT.puuid.offset, 8)
        self.assertEqual(PROPVARIANT.blob.offset + _PROPVARIANT_BLOB.cbSize.offset, 8)
        self.assertEqual(
            PROPVARIANT.blob.offset + _PROPVARIANT_BLOB.pBlobData.offset,
            8 + ptr_size,
        )
        expected_size = 24 if ptr_size == 8 else 16
        self.assertEqual(ctypes.sizeof(PROPVARIANT), expected_size)

    def test_wasapi_endpoint_matching_container_id_swd_and_fallbacks(self) -> None:
        # Sentinel / internal chassis GUIDs must be filtered out
        self.assertIsNone(_normalize_container_id("{00000000-0000-0000-0000-000000000000}"))
        self.assertIsNone(_normalize_container_id("{00000000-0000-0000-ffff-ffffffffffff}"))
        self.assertEqual(
            _normalize_container_id("{a1b2c3d4-1111-2222-3333-444455556666}"),
            "A1B2C3D4-1111-2222-3333-444455556666",
        )

        # Windows 10/11 SWD endpoints: instance_id lacks VID/PID, ContainerId wins
        candidates = [
            {
                "name": "Speakers (Internal Audio)",
                "instance_id": r"SWD\MMDEVAPI\{0.0.0.00000000}.{11111111-1111-1111-1111-111111111111}",
                "container_id": "{00000000-0000-0000-FFFF-FFFFFFFFFFFF}",
            },
            {
                "name": "Speakers (USB Audio Device)",
                "instance_id": r"SWD\MMDEVAPI\{0.0.0.00000000}.{22222222-2222-2222-2222-222222222222}",
                "container_id": "{a1b2c3d4-1111-2222-3333-444455556666}",
            },
        ]
        idx = _select_wasapi_endpoint_match(
            candidates,
            vid_pid_substr="VID_1234&PID_5678",
            container_ids={"A1B2C3D4-1111-2222-3333-444455556666"},
            product_substr=None,
        )
        self.assertEqual(idx, 1)

        # Fallback to VID_XXXX&PID_YYYY in instance_id when container_id is absent
        candidates_inst = [
            {"name": "Other DAC", "instance_id": "SWD\\MMDEVAPI\\{other}", "container_id": None},
            {
                "name": "Generic Speakers",
                "instance_id": r"USB\VID_1234&PID_5678&MI_00\6&1234",
                "container_id": None,
            },
        ]
        self.assertEqual(
            _select_wasapi_endpoint_match(
                candidates_inst,
                vid_pid_substr="VID_1234&PID_5678",
                container_ids=set(),
                product_substr="Other DAC",
            ),
            1,
        )

        # Fallback to friendly name when neither container_id nor instance_id matches
        candidates_name = [
            {"name": "Speakers (Target USB DAC)", "instance_id": "SWD\\MMDEVAPI\\{abc}", "container_id": None},
        ]
        self.assertEqual(
            _select_wasapi_endpoint_match(
                candidates_name,
                vid_pid_substr="VID_1234&PID_5678",
                container_ids=set(),
                product_substr="Target USB DAC",
            ),
            0,
        )


if __name__ == "__main__":
    unittest.main()
