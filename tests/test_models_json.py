import json
import tempfile
import unittest
from pathlib import Path

from usb_audio_probe.models import (
    SCHEMA_VERSION,
    ArchitectureSummary,
    AudioEndpoint,
    AudioInterface,
    ChipsetGuess,
    DeviceInfo,
    DsdCapability,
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
    TopologyEdge,
    TopologyEntity,
)
from usb_audio_probe.report.json_io import (
    load_dossier_json,
    sanitize_slug,
    write_dossier_json,
)


class TestModelsAndJsonRoundTrip(unittest.TestCase):
    def test_dossier_round_trip_preserves_hid_source_and_schema(self) -> None:
        dossier = ProbeDossier(
            schema_version="1.0",
            device=DeviceInfo(
                vid=0x0D8C,
                pid=0x0270,
                bcd_device=0x0104,
                bcd_usb=0x0201,
                speed="HighSpeed",
            ),
            descriptors=ParsedDescriptors(
                raw_config_hex="0902",
                unknown_descriptors=[
                    RawDescriptorBlock(
                        offset=0,
                        length=2,
                        desc_type=0xFF,
                        raw_hex="02ff",
                    )
                ],
                hid_interfaces=[
                    HidInterfaceInfo(
                        if_num=3,
                        source="win32_hidp",
                        raw_descriptor_hex=None,
                        parsed_caps={"usage_page": 0xFF00},
                    )
                ],
            ),
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = Path(tmpdir) / "nested" / "dossier.json"
            write_dossier_json(dossier, out_path)
            loaded = load_dossier_json(out_path)

        self.assertEqual(loaded.schema_version, SCHEMA_VERSION)
        self.assertEqual(loaded, dossier)
        self.assertEqual(loaded.device.vid, 0x0D8C)
        self.assertEqual(loaded.device.pid, 0x0270)
        self.assertEqual(loaded.device.bcd_device, 0x0104)
        self.assertEqual(loaded.device.bcd_usb, 0x0201)
        self.assertEqual(loaded.device.speed, "HighSpeed")
        self.assertEqual(loaded.descriptors.raw_config_hex, "0902")
        self.assertEqual(len(loaded.descriptors.unknown_descriptors), 1)
        self.assertEqual(loaded.descriptors.unknown_descriptors[0].desc_type, 0xFF)
        self.assertEqual(len(loaded.descriptors.hid_interfaces), 1)
        self.assertEqual(loaded.descriptors.hid_interfaces[0].source, "win32_hidp")
        self.assertIsNone(loaded.descriptors.hid_interfaces[0].raw_descriptor_hex)
        self.assertEqual(
            loaded.descriptors.hid_interfaces[0].parsed_caps,
            {"usage_page": 0xFF00},
        )

    def test_full_dossier_nested_round_trip(self) -> None:
        dossier = ProbeDossier(
            schema_version=SCHEMA_VERSION,
            generated_at="2026-12-04T00:00:00Z",
            tool_version="0.1.0",
            host_os="linux",
            probe_mode="deep",
            device=DeviceInfo(
                vid=0x20B1,
                pid=0x3008,
                bcd_device=0x0210,
                bcd_usb=0x0200,
                speed="HighSpeed",
                manufacturer="XMOS",
                product="USB Audio 2.0",
                serial="1234",
                bus=1,
                address=4,
            ),
            descriptors=ParsedDescriptors(
                uac_version="2.0",
                raw_device_hex="12010002",
                raw_config_hex="0902",
                raw_bos_hex="050f",
                strings={1: "XMOS", 2: "USB Audio 2.0"},
                audio_interfaces=[
                    AudioInterface(
                        if_num=1,
                        alt_setting=1,
                        subclass=2,
                        protocol=0x20,
                        direction="out",
                        terminal_link=1,
                        format_type=1,
                        format_tag=1,
                        formats_bm=0x00000001,
                        channels=2,
                        subslot_size=4,
                        bit_resolution=24,
                        sample_rates=[44100, 48000, 96000],
                        endpoints=[
                            AudioEndpoint(
                                address=0x01,
                                direction="out",
                                attributes=0x05,
                                sync_type="async",
                                usage_type="data",
                                max_packet_size=512,
                                interval=1,
                                lock_delay_units=1,
                                lock_delay=8,
                            )
                        ],
                    )
                ],
                entities=[
                    TopologyEntity(
                        unit_id=10,
                        kind="ClockSource",
                        uac_version="2.0",
                        clock_id=10,
                        controls={"sampling_freq": "rw"},
                    )
                ],
                edges=[
                    TopologyEdge(source_id=1, target_id=2, kind="audio"),
                    TopologyEdge(source_id=10, target_id=1, kind="clock"),
                ],
                hid_interfaces=[
                    HidInterfaceInfo(
                        if_num=3,
                        source="raw_descriptor",
                        raw_descriptor_hex="0600ff0901",
                        parsed_caps={"usage_page": 0xFF00, "feature_report_ids": [1]},
                    )
                ],
                unknown_descriptors=[
                    RawDescriptorBlock(
                        offset=100,
                        length=4,
                        desc_type=0x24,
                        desc_subtype=0x99,
                        raw_hex="04249900",
                    )
                ],
            ),
            architecture=ArchitectureSummary(
                uac_version="2.0",
                streaming_architecture="UAC2 High-Speed Async-OUT (Explicit Feedback)",
                chipset_guesses=[
                    ChipsetGuess(
                        family="XMOS/Thesycon",
                        confidence="high",
                        reasons=["VID 0x20B1 matches XMOS"],
                    )
                ],
                dsd_capabilities=[
                    DsdCapability(
                        mode="dop",
                        if_num=1,
                        alt_setting=1,
                        max_dsd_rate="DSD128",
                        notes="24-bit PCM at 352.8 kHz supported",
                    )
                ],
                hidden_features=["Extension Unit 0x20"],
                quirks=["3-byte 10.14 feedback on HS"],
            ),
            ep0=Ep0ProbeReport(
                results=[
                    Ep0ControlResult(
                        unit_id=10,
                        unit_kind="ClockSource",
                        control_name="CS_SAM_FREQ_CONTROL",
                        control_selector=0x01,
                        channel=0,
                        request_type="CUR",
                        status="ok",
                        raw_hex="80bb0000",
                        decoded_value=48000,
                    )
                ],
                errors=[],
            ),
            isoch=IsochProbeReport(
                streams=[
                    IsochStreamResult(
                        if_num=1,
                        alt_setting=1,
                        direction="out",
                        sample_rate=48000,
                        status="ok",
                        settle_ms=12.5,
                        packets_submitted=256,
                        packets_completed=256,
                        zero_length_packets=0,
                        non_zero_audio_packets=0,
                        total_frames=24000,
                        measured_rate_hz=48000.5,
                        feedback=FeedbackStats(
                            ep_address=0x81,
                            format="16.16",
                            samples=125,
                            min_hz=47998.0,
                            max_hz=48002.0,
                            mean_hz=48000.1,
                            jitter_ppm=41.6,
                            raw_samples_hex=["00000600"],
                        ),
                    )
                ],
                full_duplex_drift_ppm=1.2,
                clock_switches=["Selector 11 switched 40 -> 10"],
                warnings=[],
            ),
            os_stack=OsStackReport(
                os_name="linux",
                bound_drivers={"1": "snd-usb-audio"},
                alsa_cards=[{"card": 1, "usbid": "20b1:3008"}],
                notes=["Detached and reattached cleanly"],
            ),
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = Path(tmpdir) / "full.json"
            write_dossier_json(dossier, out_path)
            loaded = load_dossier_json(out_path)

        self.assertEqual(loaded, dossier)

    def test_load_dossier_rejects_invalid_schema_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bad_path = Path(tmpdir) / "bad.json"
            bad_path.write_text(json.dumps({"schema_version": "2.0"}), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_dossier_json(bad_path)

            missing_path = Path(tmpdir) / "missing.json"
            missing_path.write_text(json.dumps({}), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_dossier_json(missing_path)

    def test_sanitize_slug(self) -> None:
        self.assertEqual(
            sanitize_slug("DS-ORCA MK3 / Pro!", 0x0D8C, 0x0270),
            "ds-orca-mk3-pro-0d8c-0270",
        )
        self.assertEqual(
            sanitize_slug("", 0x20B1, 0x3008),
            "usb-audio-20b1-3008",
        )
        self.assertEqual(
            sanitize_slug("!!!---///", 0x1234, 0x00AB),
            "usb-audio-1234-00ab",
        )


if __name__ == "__main__":
    unittest.main()
