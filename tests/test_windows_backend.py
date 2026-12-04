from __future__ import annotations

import ctypes
import inspect
import struct
import unittest
from pathlib import Path
from unittest import mock

from usb_audio_probe.backends import windows as win_backend
from usb_audio_probe.backends.base import ControlTransport, ProbeBackend, UsbTransportError
from usb_audio_probe.backends.windows import (
    HIDD_ATTRIBUTES,
    HIDP_CAPS,
    HIDP_STATUS_SUCCESS,
    KSPROPERTY_DESCRIPTION,
    KSPROPERTY_MEMBERSHEADER,
    KSPROPERTY_STEPPING_LONG,
    PROPVARIANT,
    WinUsbControlTransport,
    WindowsBackend,
    _PROPVARIANT_BLOB,
    _enrich_hid_interfaces_win32,
    _normalize_container_id,
    _select_wasapi_endpoint_match,
    build_hidp_interface_info,
    merge_hidp_caps,
    parse_ks_stepping_long_range,
)
from usb_audio_probe.descriptors.quirks import analyze_architecture
from usb_audio_probe.models import DeviceInfo, HidInterfaceInfo, ParsedDescriptors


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

    def test_enrich_hid_interfaces_aggregates_multi_collection_tlcs_for_quirks(self) -> None:
        # Simulate Vendor 0xFF00 TLC enumerated first, followed by Consumer Control 0x000C TLC on MI_03
        tlcs = [
            (
                r"\\?\hid#vid_1234&pid_5678&mi_03&col01",
                r"HID\VID_1234&PID_5678&MI_03&COL01\7&1",
                HIDP_CAPS(
                    Usage=0x0001,
                    UsagePage=0xFF00,
                    InputReportByteLength=16,
                    OutputReportByteLength=16,
                    FeatureReportByteLength=64,
                ),
            ),
            (
                r"\\?\hid#vid_1234&pid_5678&mi_03&col02",
                r"HID\VID_1234&PID_5678&MI_03&COL02\7&2",
                HIDP_CAPS(
                    Usage=0x0001,
                    UsagePage=0x000C,
                    InputReportByteLength=4,
                    OutputReportByteLength=0,
                    FeatureReportByteLength=0,
                ),
            ),
        ]
        caps_by_handle = {100 + i: tlc[2] for i, tlc in enumerate(tlcs)}
        path_to_handle = {tlc[0]: 100 + i for i, tlc in enumerate(tlcs)}

        fake_k32 = mock.MagicMock()
        fake_k32.CreateFileW.side_effect = lambda path, *args: path_to_handle[path]

        fake_hid = mock.MagicMock()

        def fake_get_attrs(h_hid: int, attrs_ptr: object) -> int:
            attrs = attrs_ptr._obj  # type: ignore[attr-defined]
            attrs.VendorID = 0x1234
            attrs.ProductID = 0x5678
            return 1

        def fake_get_ppd(h_hid: int, ppd_ptr: object) -> int:
            ppd_ptr._obj.value = h_hid  # type: ignore[attr-defined]
            return 1

        def fake_get_caps(ppd: ctypes.c_void_p, caps_ptr: object) -> int:
            src = caps_by_handle[int(ppd.value or 0)]
            ctypes.memmove(caps_ptr, ctypes.byref(src), ctypes.sizeof(HIDP_CAPS))
            return HIDP_STATUS_SUCCESS

        fake_hid.HidD_GetAttributes.side_effect = fake_get_attrs
        fake_hid.HidD_GetPreparsedData.side_effect = fake_get_ppd
        fake_hid.HidP_GetCaps.side_effect = fake_get_caps

        parsed = ParsedDescriptors(hid_interfaces=[HidInterfaceInfo(if_num=3)])
        with mock.patch.object(
            win_backend, "_setup_win32_apis", return_value=(fake_k32, mock.MagicMock())
        ), mock.patch.object(
            win_backend, "_setup_hid_api", return_value=fake_hid
        ), mock.patch.object(
            win_backend,
            "enum_device_interfaces",
            return_value=[(p, inst) for p, inst, _ in tlcs],
        ):
            _enrich_hid_interfaces_win32(0x1234, 0x5678, parsed)

        self.assertEqual(len(parsed.hid_interfaces), 1)
        caps = parsed.hid_interfaces[0].parsed_caps
        self.assertEqual(len(caps["collections"]), 2)
        self.assertEqual(caps["vendor_usage_pages"], [0xFF00])
        self.assertEqual(caps["usage_pages"], [0x000C, 0xFF00])
        self.assertEqual(caps["input_report_byte_length"], 16)
        self.assertEqual(caps["output_report_byte_length"], 16)
        self.assertEqual(caps["feature_report_byte_length"], 64)

        # quirks.py must still detect the 0xFF00 vendor HID sidechannel
        summary = analyze_architecture(DeviceInfo(vid=0x1234, pid=0x5678), parsed)
        joined = "\n".join(summary.hidden_features)
        self.assertIn("vendor HID sidechannel", joined)
        self.assertIn("0xFF00", joined)

        # Also verify reverse enumeration order (Consumer first, Vendor second) via merge_hidp_caps
        merged_rev = merge_hidp_caps(
            {"usage_page": 0x000C, "usage": 1, "input_report_byte_length": 4, "feature_report_byte_length": 0},
            {"usage_page": 0xFF01, "usage": 1, "input_report_byte_length": 2, "feature_report_byte_length": 32},
        )
        self.assertEqual(len(merged_rev["collections"]), 2)
        self.assertEqual(merged_rev["vendor_usage_pages"], [0xFF01])
        self.assertEqual(merged_rev["input_report_byte_length"], 4)
        self.assertEqual(merged_rev["feature_report_byte_length"], 32)


if __name__ == "__main__":
    unittest.main()
