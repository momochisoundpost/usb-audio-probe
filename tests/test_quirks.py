import unittest

from tests.fixtures.descriptors import (
    DS_ORCA_CONFIG_HEX,
    build_uac1_stereo_config,
    build_uac2_xmos_dsd_async_config,
    build_vendor_hid_report_desc,
)
from usb_audio_probe.descriptors.hid import parse_hid_report_descriptor
from usb_audio_probe.descriptors.parser import parse_config_descriptor
from usb_audio_probe.descriptors.quirks import analyze_architecture
from usb_audio_probe.models import (
    AudioEndpoint,
    AudioInterface,
    DeviceInfo,
    ParsedDescriptors,
    TopologyEntity,
)


class TestArchitectureAndQuirks(unittest.TestCase):
    def test_ds_orca_classified_sync_out_cmedia(self) -> None:
        parsed = parse_config_descriptor(bytes.fromhex(DS_ORCA_CONFIG_HEX))
        device = DeviceInfo(
            vid=0x0D8C,
            pid=0x0270,
            bcd_device=0x0104,
            bcd_usb=0x0200,
            speed="HighSpeed",
        )

        summary = analyze_architecture(device, parsed)

        self.assertEqual(summary.uac_version, "2.0")
        self.assertEqual(summary.streaming_architecture, "UAC2 High-Speed Sync-OUT")
        self.assertEqual(summary.playback_channels, 2)
        self.assertEqual(summary.capture_channels, 2)
        self.assertEqual(summary.max_bit_depth, 24)
        self.assertTrue(summary.chipset_guesses)
        self.assertEqual(summary.chipset_guesses[0].family, "C-Media")

        features_blob = "\n".join(summary.hidden_features)
        self.assertIn("0x12", features_blob)
        self.assertIn("IF 3", features_blob)

        dop_caps = [d for d in summary.dsd_capabilities if d.mode == "dop"]
        native_caps = [d for d in summary.dsd_capabilities if d.mode == "native"]
        self.assertTrue(dop_caps)
        self.assertEqual(native_caps, [])

        # Confirm no explicit feedback endpoint on playback
        out_if_eps = [
            ep
            for iface in parsed.audio_interfaces
            if iface.subclass == 2 and iface.direction == "out"
            for ep in iface.endpoints
        ]
        self.assertFalse(any(ep.is_feedback for ep in out_if_eps))

    def test_xmos_dsd_async_classified(self) -> None:
        parsed = parse_config_descriptor(build_uac2_xmos_dsd_async_config())
        device = DeviceInfo(
            vid=0x20B1,
            pid=0x3008,
            bcd_device=0x0210,
            bcd_usb=0x0200,
            speed="HighSpeed",
        )

        summary = analyze_architecture(device, parsed)

        self.assertEqual(summary.uac_version, "2.0")
        self.assertEqual(
            summary.streaming_architecture,
            "UAC2 High-Speed Async-OUT (Explicit Feedback)",
        )
        self.assertEqual(summary.playback_channels, 2)
        self.assertTrue(summary.chipset_guesses)
        self.assertEqual(summary.chipset_guesses[0].family, "XMOS")

        native_alts = [
            d.alt_setting for d in summary.dsd_capabilities if d.mode == "native"
        ]
        self.assertIn(3, native_alts)

        features_blob = "\n".join(summary.hidden_features)
        self.assertIn("Extension Unit 0x30", features_blob)
        self.assertIn("DFU", features_blob)

    def test_uac1_full_speed_classified(self) -> None:
        parsed = parse_config_descriptor(build_uac1_stereo_config())
        device = DeviceInfo(
            vid=0x1234,
            pid=0x5678,
            bcd_device=0x0100,
            bcd_usb=0x0110,
            speed="FullSpeed",
        )

        summary = analyze_architecture(device, parsed)

        self.assertEqual(summary.uac_version, "1.0")
        self.assertTrue(summary.streaming_architecture.startswith("UAC1 Full-Speed"))
        self.assertEqual(summary.max_sample_rate_hz, 96000)
        self.assertEqual(summary.max_bit_depth, 16)
        native_caps = [d for d in summary.dsd_capabilities if d.mode == "native"]
        self.assertEqual(native_caps, [])
        self.assertEqual(summary.dsd_capabilities, [])
        self.assertTrue(summary.chipset_guesses)
        self.assertEqual(summary.chipset_guesses[0].family, "Unknown")

    def test_implicit_feedback_and_adaptive_out_classified(self) -> None:
        # Case 1: Async OUT + Implicit Feedback IN
        parsed_implicit = ParsedDescriptors(
            uac_version="2.0",
            audio_interfaces=[
                AudioInterface(
                    if_num=1,
                    alt_setting=1,
                    subclass=2,
                    protocol=0x20,
                    direction="out",
                    formats_bm=0x01,
                    channels=2,
                    subslot_size=4,
                    bit_resolution=24,
                    endpoints=[
                        AudioEndpoint(
                            address=0x01,
                            direction="out",
                            attributes=0x05,
                            transfer_type="isoch",
                            sync_type="async",
                            usage_type="data",
                            max_packet_size=512,
                            interval=1,
                        )
                    ],
                ),
                AudioInterface(
                    if_num=2,
                    alt_setting=1,
                    subclass=2,
                    protocol=0x20,
                    direction="in",
                    formats_bm=0x01,
                    channels=2,
                    subslot_size=4,
                    bit_resolution=24,
                    endpoints=[
                        AudioEndpoint(
                            address=0x81,
                            direction="in",
                            attributes=0x25,
                            transfer_type="isoch",
                            sync_type="async",
                            usage_type="implicit_feedback",
                            max_packet_size=512,
                            interval=1,
                        )
                    ],
                ),
            ],
        )
        summary_implicit = analyze_architecture(
            DeviceInfo(vid=0x1111, pid=0x2222, speed="HighSpeed"),
            parsed_implicit,
        )
        self.assertEqual(
            summary_implicit.streaming_architecture,
            "UAC2 High-Speed Async-OUT (Implicit Feedback)",
        )

        # Case 2: Adaptive OUT on HS UAC2
        parsed_adaptive = ParsedDescriptors(
            uac_version="2.0",
            audio_interfaces=[
                AudioInterface(
                    if_num=1,
                    alt_setting=1,
                    subclass=2,
                    protocol=0x20,
                    direction="out",
                    formats_bm=0x01,
                    channels=2,
                    subslot_size=3,
                    bit_resolution=24,
                    endpoints=[
                        AudioEndpoint(
                            address=0x01,
                            direction="out",
                            attributes=0x09,
                            transfer_type="isoch",
                            sync_type="adaptive",
                            usage_type="data",
                            max_packet_size=256,
                            interval=1,
                        )
                    ],
                )
            ],
        )
        summary_adaptive = analyze_architecture(
            DeviceInfo(vid=0x1111, pid=0x2222, speed="HighSpeed"),
            parsed_adaptive,
        )
        self.assertEqual(
            summary_adaptive.streaming_architecture,
            "UAC2 High-Speed Adaptive-OUT",
        )

    def test_chipset_vid_heuristics_and_vendor_hid_sidechannel(self) -> None:
        for vid, expected_family in [
            (0x2FC6, "Comtrue"),
            (0x262A, "Savitech"),
            (0x0BDA, "Realtek"),
            (0x0572, "Conexant/Synaptics"),
            (0x06CB, "Conexant/Synaptics"),
        ]:
            parsed = parse_config_descriptor(bytes.fromhex(DS_ORCA_CONFIG_HEX))
            parsed.hid_interfaces[0].parsed_caps = parse_hid_report_descriptor(
                build_vendor_hid_report_desc()
            )
            parsed.entities.append(
                TopologyEntity(
                    unit_id=0x21,
                    kind="ProcessingUnit",
                    source_ids=[0x01],
                    extra={"process_type": 0x0001},
                )
            )
            parsed.entities.append(
                TopologyEntity(
                    unit_id=0x22,
                    kind="EffectUnit",
                    source_ids=[0x21],
                    extra={"effect_type": 0x0002},
                )
            )
            parsed.midi_interfaces.append({"if_num": 4, "endpoints": [0x04, 0x85]})

            summary = analyze_architecture(
                DeviceInfo(vid=vid, pid=0x0001, speed="HighSpeed"),
                parsed,
            )
            self.assertEqual(summary.chipset_guesses[0].family, expected_family)
            self.assertTrue(summary.chipset_guesses[0].reasons)
            features_blob = "\n".join(summary.hidden_features)
            self.assertIn("0xFF00", features_blob)
            self.assertIn("Feature", features_blob)
            self.assertIn("Processing Unit 0x21", features_blob)
            self.assertIn("Effect Unit 0x22", features_blob)
            self.assertIn("MIDI", features_blob)

    def test_dop_eligibility_explicit_rates(self) -> None:
        # 24-bit PCM capped at 96 kHz -> NOT DoP capable
        parsed_96k = ParsedDescriptors(
            uac_version="2.0",
            audio_interfaces=[
                AudioInterface(
                    if_num=1,
                    alt_setting=1,
                    subclass=2,
                    protocol=0x20,
                    direction="out",
                    formats_bm=0x01,
                    channels=2,
                    subslot_size=3,
                    bit_resolution=24,
                    sample_rates=[44100, 48000, 96000],
                    endpoints=[
                        AudioEndpoint(
                            address=0x01,
                            direction="out",
                            transfer_type="isoch",
                            sync_type="sync",
                            usage_type="data",
                            max_packet_size=104,
                            interval=1,
                        )
                    ],
                )
            ],
        )
        summary_96k = analyze_architecture(
            DeviceInfo(vid=0x1234, pid=0x0001, speed="HighSpeed"),
            parsed_96k,
        )
        self.assertEqual(summary_96k.dsd_capabilities, [])

        # 24-bit PCM up to 352.8 kHz -> DoP DSD128
        parsed_352k = ParsedDescriptors(
            uac_version="2.0",
            audio_interfaces=[
                AudioInterface(
                    if_num=1,
                    alt_setting=1,
                    subclass=2,
                    protocol=0x20,
                    direction="out",
                    formats_bm=0x01,
                    channels=2,
                    subslot_size=4,
                    bit_resolution=24,
                    sample_rates=[44100, 176400, 352800],
                    endpoints=[
                        AudioEndpoint(
                            address=0x01,
                            direction="out",
                            transfer_type="isoch",
                            sync_type="async",
                            usage_type="data",
                            max_packet_size=512,
                            interval=1,
                        )
                    ],
                )
            ],
        )
        summary_352k = analyze_architecture(
            DeviceInfo(vid=0x1234, pid=0x0001, speed="HighSpeed"),
            parsed_352k,
        )
        dop_caps = [d for d in summary_352k.dsd_capabilities if d.mode == "dop"]
        self.assertEqual(len(dop_caps), 1)
        self.assertEqual(dop_caps[0].max_dsd_rate, "DSD128")

    def test_string_and_structural_chipset_heuristics(self) -> None:
        # String heuristic with unmapped VID
        parsed_uac1 = parse_config_descriptor(build_uac1_stereo_config())
        summary_str = analyze_architecture(
            DeviceInfo(vid=0x1234, pid=0x9999, speed="FullSpeed"),
            parsed_uac1,
            strings={1: "Savitech Corp.", 2: "Bravo-HD"},
        )
        self.assertEqual(summary_str.chipset_guesses[0].family, "Savitech")
        self.assertEqual(summary_str.chipset_guesses[0].confidence, "low")

        # Structural XMOS heuristic with OEM VID (DFU + 32-bit RAW_DATA + Explicit Feedback)
        parsed_xmos = parse_config_descriptor(build_uac2_xmos_dsd_async_config())
        summary_oem = analyze_architecture(
            DeviceInfo(vid=0x152A, pid=0x8750, speed="HighSpeed"),
            parsed_xmos,
        )
        self.assertEqual(summary_oem.chipset_guesses[0].family, "XMOS")
        self.assertEqual(summary_oem.chipset_guesses[0].confidence, "low")


if __name__ == "__main__":
    unittest.main()
