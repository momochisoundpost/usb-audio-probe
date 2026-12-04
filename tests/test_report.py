from __future__ import annotations

import unittest

from tests.fixtures.descriptors import build_uac2_xmos_dsd_async_config
from usb_audio_probe.descriptors.parser import parse_config_descriptor
from usb_audio_probe.descriptors.quirks import analyze_architecture
from usb_audio_probe.models import (
    DeviceInfo,
    Ep0ControlResult,
    Ep0ProbeReport,
    FeedbackStats,
    HidInterfaceInfo,
    IsochProbeReport,
    IsochStreamResult,
    OsStackReport,
    ParsedDescriptors,
    ProbeDossier,
    RawDescriptorBlock,
)
from usb_audio_probe.report.markdown import render_markdown_report


def _build_rich_xmos_dossier() -> ProbeDossier:
    raw_cfg = build_uac2_xmos_dsd_async_config()
    parsed = parse_config_descriptor(raw_cfg)
    parsed.raw_device_hex = "12010002ef020140b1200830100201020301"
    parsed.raw_bos_hex = "050f0c000107100202000000"
    parsed.strings = {
        1: "XMOS Audio",
        2: "Reference DSD DAC",
        3: "SN-000123",
    }
    parsed.hid_interfaces.append(
        HidInterfaceInfo(
            if_num=3,
            alt_setting=0,
            subclass=0,
            protocol=0,
            name="Vendor HID",
            source="raw_descriptor",
            raw_descriptor_hex="0600ff0901a1018505b102c0",
            parsed_caps={
                "vendor_usage_pages": [0xFF00],
                "feature_report_ids": [5],
                "feature_report_bytes": {5: 16},
            },
        )
    )
    parsed.unknown_descriptors.append(
        RawDescriptorBlock(
            offset=len(raw_cfg),
            length=6,
            desc_type=0xFF,
            desc_subtype=0x01,
            interface_num=0,
            alt_setting=0,
            raw_hex="06ff01020304",
            note="Vendor custom block",
        )
    )

    device = DeviceInfo(
        vid=0x20B1,
        pid=0x3008,
        bcd_device=0x0210,
        bcd_usb=0x0200,
        speed="HighSpeed",
        device_class=0xEF,
        device_subclass=0x02,
        device_protocol=0x01,
        max_packet_size0=64,
        manufacturer="XMOS Audio",
        product="Reference DSD DAC",
        serial="SN-000123",
        bus=1,
        address=7,
    )
    arch = analyze_architecture(device, parsed)

    ep0 = Ep0ProbeReport(
        transport="winusb",
        vendor_probe_enabled=True,
        results=[
            Ep0ControlResult(
                unit_id=0x29,
                unit_kind="ClockSource",
                if_num=0,
                control_name="CS_SAM_FREQ_CONTROL",
                control_selector=0x01,
                channel=0,
                request_type="CUR",
                status="ok",
                raw_hex="80bb0000",
                decoded_value=48000,
            ),
            Ep0ControlResult(
                unit_id=0x30,
                unit_kind="ExtensionUnit",
                if_num=0,
                control_name="XU_VENDOR_PARAM",
                control_selector=0x01,
                channel=0,
                request_type="CUR",
                status="error",
                error="STALL (Win32 error 31)",
            ),
        ],
        errors=["EP0 unit 0x30 selector 0x01 returned STALL (Win32 error 31)"],
    )

    isoch = IsochProbeReport(
        executed=True,
        streams=[
            IsochStreamResult(
                if_num=1,
                alt_setting=1,
                direction="out",
                sample_rate=48000,
                payload_mode="pcm_silence",
                status="ok",
                settle_ms=12.5,
                packets_submitted=400,
                packets_completed=400,
                zero_length_packets=0,
                non_zero_audio_packets=0,
                total_bytes=192000,
                total_frames=24000,
                min_packet_bytes=48,
                max_packet_bytes=56,
                measured_rate_hz=48001.2,
                feedback=FeedbackStats(
                    ep_address=0x81,
                    format="10.14",
                    packet_bytes=3,
                    samples=100,
                    min_hz=47998.5,
                    max_hz=48003.1,
                    mean_hz=48001.2,
                    jitter_ppm=42.0,
                    raw_samples_hex=["008001", "018001"],
                    quirks=["High-Speed feedback packet is 3 bytes (10.14 quirk instead of 4-byte 16.16)"],
                ),
            ),
            IsochStreamResult(
                if_num=1,
                alt_setting=3,
                direction="out",
                sample_rate=48000,
                payload_mode="dsd_silence_0x69",
                status="ok",
                packets_submitted=200,
                packets_completed=200,
                total_bytes=192000,
                total_frames=24000,
            ),
        ],
        full_duplex_rate_hz=48000,
        full_duplex_duration_s=1.0,
        full_duplex_drift_ppm=12.4,
        clock_switches=["CX 0x28: pin 2 -> pin 1 (CS 0x29)"],
    )

    os_stack = OsStackReport(
        os_name="Windows 11",
        elevated=True,
        bound_drivers={"MI_00": "usbaudio2", "MI_03": "HidUsb"},
        ks_filters=[
            {
                "path": r"\\?\usb#vid_20b1&pid_3008",
                "friendly_name": "Reference DSD DAC",
                "data_ranges": [{"min_sr": 44100, "max_sr": 384000}],
            }
        ],
        wasapi_endpoints=[
            {
                "direction": "render",
                "name": "Speakers (Reference DSD DAC)",
                "mix_format": {"sample_rate": 48000, "bits": 32, "channels": 2},
                "volume": {"master_db": -6.0, "mute": False},
                "format_matrix": {
                    "48000": {
                        "PCM24_in_32": {"excl": True, "shared": True},
                    }
                },
            }
        ],
        notes=["Test-signing disabled"],
    )

    return ProbeDossier(
        generated_at="2026-12-04T00:00:00Z",
        tool_version="0.1.0",
        host_os="Windows",
        probe_mode="deep",
        device=device,
        descriptors=parsed,
        architecture=arch,
        ep0=ep0,
        isoch=isoch,
        os_stack=os_stack,
    )


class TestMarkdownReport(unittest.TestCase):
    def test_markdown_contains_all_eight_spec_sections(self) -> None:
        dossier = _build_rich_xmos_dossier()
        md = render_markdown_report(dossier)

        expected_headings = [
            "## 1. AI Driver-Builder Summary",
            "## 2. USB Device, BOS & String Descriptors",
            "## 3. Audio Control Topology & Live EP0 Values",
            "## 4. Streaming Interfaces, Endpoints & DSD Capability Matrix",
            "## 5. Active Isochronous Streaming, Feedback & Clock Drift",
            "## 6. Hidden Features, Extension Units, HID & Vendor Findings",
            "## 7. OS Audio Stack View",
            "## 8. Raw Configuration & Unparsed Descriptors (Hex)",
        ]

        last_pos = -1
        for heading in expected_headings:
            pos = md.find(heading)
            self.assertNotEqual(pos, -1, f"Missing heading: {heading}")
            self.assertGreater(pos, last_pos, f"Heading out of order: {heading}")
            last_pos = pos

        # Section 3 must contain a Mermaid flowchart LR block with quoted node labels and no HTML tags
        sec3_start = md.find("## 3. Audio Control Topology & Live EP0 Values")
        sec4_start = md.find("## 4. Streaming Interfaces, Endpoints & DSD Capability Matrix")
        sec3 = md[sec3_start:sec4_start]
        self.assertIn("```mermaid", sec3)
        self.assertIn("flowchart LR", sec3)
        self.assertRegex(sec3, r'e_0x[0-9A-Fa-f]+\["[^"\n]+"\]')
        self.assertNotIn("<br", sec3.lower())

    def test_markdown_surfaces_dsd_quirk_and_errors_explicitly(self) -> None:
        dossier = _build_rich_xmos_dossier()
        md = render_markdown_report(dossier)

        # Native DSD alt-setting (IF 1 Alt 3, RAW_DATA / native)
        self.assertIn("native", md.lower())
        self.assertIn("Alt 3", md)
        # Feedback format + 10.14 quirk note
        self.assertIn("10.14", md)
        # EP0 STALL error string verbatim
        self.assertIn("STALL (Win32 error 31)", md)
        # raw_config_hex verbatim
        self.assertIn(dossier.descriptors.raw_config_hex, md)

    def test_markdown_handles_minimal_dossier_and_skipped_sections(self) -> None:
        dossier = ProbeDossier(
            generated_at="2026-12-04T00:00:00Z",
            host_os="Linux",
            probe_mode="quick",
            device=DeviceInfo(vid=0x1234, pid=0x5678, speed="FullSpeed"),
            descriptors=ParsedDescriptors(raw_config_hex="0902090001010080fa"),
            architecture=None,
            ep0=None,
            isoch=IsochProbeReport(executed=False, skip_reason="--quick"),
            os_stack=None,
        )

        md = render_markdown_report(dossier)

        self.assertIn("## 1. AI Driver-Builder Summary", md)
        self.assertIn("## 8. Raw Configuration & Unparsed Descriptors (Hex)", md)
        self.assertIn("0902090001010080fa", md)
        self.assertIn("--quick", md)
        self.assertIn("Skipped", md)
        self.assertIn("Unavailable", md)

    def test_markdown_renders_wasapi_rate_switch_and_simultaneous_drift(self) -> None:
        dossier = _build_rich_xmos_dossier()
        assert dossier.os_stack is not None
        dossier.os_stack.wasapi_endpoints = [
            {
                "direction": "render",
                "name": "Speakers (Reference DSD DAC)",
                "mix_format": {"rate": 48000, "bits": 24, "channels": 2},
                "volume": {"ok": True, "cur_db": -6.0, "mute": False},
                "rate_switch_latencies": [
                    {"rate": 44100, "ok": True, "ms": 14.25},
                    {"rate": 192000, "ok": False, "hr": "0x88890008"},
                ],
                "simultaneous_drift": {
                    "ok": True,
                    "mode": "Exclusive(EventCallback)",
                    "nominal_hz": 48000,
                    "measured_seconds": 15.0,
                    "pb_actual_hz": 48001.25,
                    "cap_actual_hz": 47999.75,
                    "rel_drift_ppm": -31.25,
                    "cap_stalled": False,
                },
            },
            {
                "direction": "render",
                "name": "Speakers (Stalled Capture DAC)",
                "mix_format": {"rate": 48000, "bits": 16, "channels": 2},
                "volume": {"ok": True, "cur_db": 0.0, "mute": False},
                "simultaneous_drift": {
                    "ok": True,
                    "mode": "Exclusive(EventCallback)",
                    "nominal_hz": 48000,
                    "measured_seconds": 15.0,
                    "pb_actual_hz": 48000.5,
                    "cap_stalled": True,
                    "cap_note": "Capture endpoint stalled at 0 packets in WASAPI Exclusive EventCallback mode.",
                },
            },
        ]

        md = render_markdown_report(dossier)
        sec7_start = md.find("## 7. OS Audio Stack View")
        sec8_start = md.find("## 8. Raw Configuration & Unparsed Descriptors (Hex)")
        sec7 = md[sec7_start:sec8_start]

        # Rate-switch latency table
        self.assertIn("WASAPI Rate-Switch Latencies", sec7)
        self.assertIn("| 44100 | OK | 14.25 | - |", sec7)
        self.assertIn("| 192000 | Failed | - | `0x88890008` |", sec7)

        # Simultaneous drift (normal + stalled capture)
        self.assertIn("WASAPI Simultaneous Full-Duplex Drift", sec7)
        self.assertIn("48001.2500 Hz", sec7)
        self.assertIn("47999.7500 Hz", sec7)
        self.assertIn("-31.25 ppm", sec7)
        self.assertIn("**Capture Stalled:** `False`", sec7)
        self.assertIn("**Capture Stalled:** `True`", sec7)
        self.assertIn(
            "Capture endpoint stalled at 0 packets in WASAPI Exclusive EventCallback mode.",
            sec7,
        )


if __name__ == "__main__":
    unittest.main()
