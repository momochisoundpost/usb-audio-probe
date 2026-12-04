import unittest

from tests.fixtures.descriptors import (
    DS_ORCA_CONFIG_HEX,
    build_uac1_stereo_config,
    build_uac2_xmos_dsd_async_config,
    build_uac3_stub_config,
    build_vendor_hid_report_desc,
)
from usb_audio_probe.descriptors.hid import parse_hid_report_descriptor
from usb_audio_probe.descriptors.parser import parse_config_descriptor


class TestDescriptorParsers(unittest.TestCase):
    def test_parse_ds_orca_real_uac2_config(self) -> None:
        raw = bytes.fromhex(DS_ORCA_CONFIG_HEX)
        self.assertEqual(len(raw), 421)

        parsed = parse_config_descriptor(raw)
        self.assertEqual(parsed.uac_version, "2.0")
        self.assertEqual(parsed.ac_bcd_adc, 0x0200)
        self.assertEqual(parsed.parse_warnings, [])

        clock_sources = [e for e in parsed.entities if e.kind == "ClockSource"]
        self.assertEqual(sorted(e.unit_id for e in clock_sources), [0x0D, 0x0F])

        feature_units = [e for e in parsed.entities if e.kind == "FeatureUnit"]
        self.assertEqual(sorted(e.unit_id for e in feature_units), [0x09, 0x0B, 0x11])

        mixers = [e for e in parsed.entities if e.kind == "MixerUnit"]
        self.assertEqual([e.unit_id for e in mixers], [0x12])

        # 4 distinct interfaces: IF 0 (AC), IF 1 (AS Play), IF 2 (AS Cap), IF 3 (HID)
        all_if_nums = {i.if_num for i in parsed.audio_interfaces} | {
            h.if_num for h in parsed.hid_interfaces
        }
        self.assertEqual(all_if_nums, {0, 1, 2, 3})

        self.assertEqual(len(parsed.hid_interfaces), 1)
        hid_if = parsed.hid_interfaces[0]
        self.assertEqual(hid_if.if_num, 3)
        self.assertEqual(len(hid_if.endpoints), 1)
        self.assertEqual(hid_if.endpoints[0].address, 0x84)
        self.assertEqual(hid_if.endpoints[0].transfer_type, "interrupt")

        # Verify AC interrupt endpoint on IF 0 also has transfer_type="interrupt"
        ac_ifs = [i for i in parsed.audio_interfaces if i.if_num == 0]
        self.assertEqual(len(ac_ifs), 1)
        self.assertEqual(len(ac_ifs[0].endpoints), 1)
        self.assertEqual(ac_ifs[0].endpoints[0].address, 0x8F)
        self.assertEqual(ac_ifs[0].endpoints[0].transfer_type, "interrupt")

        # Topology audio edges
        audio_edges = {(e.source_id, e.target_id) for e in parsed.edges if e.kind == "audio"}
        for expected in [(0x01, 0x12), (0x11, 0x12), (0x12, 0x09), (0x09, 0x05)]:
            self.assertIn(expected, audio_edges)

    def test_parse_uac2_xmos_dsd_async_config(self) -> None:
        raw = build_uac2_xmos_dsd_async_config()
        parsed = parse_config_descriptor(raw)

        self.assertEqual(parsed.uac_version, "2.0")
        self.assertEqual(parsed.ac_bcd_adc, 0x0200)
        self.assertEqual(parsed.parse_warnings, [])

        cx = [e for e in parsed.entities if e.kind == "ClockSelector"]
        self.assertEqual(len(cx), 1)
        self.assertEqual(cx[0].unit_id, 0x28)
        self.assertEqual(cx[0].source_ids, [0x29, 0x2A])

        xu = [e for e in parsed.entities if e.kind == "ExtensionUnit"]
        self.assertEqual(len(xu), 1)
        self.assertEqual(xu[0].unit_id, 0x30)

        # Async OUT EP + explicit Feedback IN EP on Alt 1
        alt1 = [i for i in parsed.audio_interfaces if i.if_num == 1 and i.alt_setting == 1]
        self.assertEqual(len(alt1), 1)
        out_eps = [ep for ep in alt1[0].endpoints if ep.direction == "out"]
        fb_eps = [ep for ep in alt1[0].endpoints if ep.direction == "in"]
        self.assertEqual(len(out_eps), 1)
        self.assertEqual(out_eps[0].attributes & 0x0C, 0x04)
        self.assertEqual(out_eps[0].sync_type, "async")
        self.assertEqual(out_eps[0].transfer_type, "isoch")
        self.assertEqual(len(fb_eps), 1)
        self.assertEqual(fb_eps[0].attributes & 0x30, 0x10)
        self.assertTrue(fb_eps[0].is_feedback)
        self.assertEqual(fb_eps[0].usage_type, "feedback")

        # Alt 3 RAW_DATA (Native DSD)
        alt3 = [i for i in parsed.audio_interfaces if i.if_num == 1 and i.alt_setting == 3]
        self.assertEqual(len(alt3), 1)
        self.assertEqual(alt3[0].formats_bm, 0x80000000)
        self.assertEqual(alt3[0].subslot_size, 4)
        self.assertEqual(alt3[0].bit_resolution, 32)

        # DFU interface (0xFE / 0x01)
        self.assertEqual(len(parsed.dfu_interfaces), 1)
        self.assertEqual(parsed.dfu_interfaces[0]["class"], 0xFE)
        self.assertEqual(parsed.dfu_interfaces[0]["subclass"], 0x01)

    def test_parse_uac1_stereo_config(self) -> None:
        raw = build_uac1_stereo_config()
        parsed = parse_config_descriptor(raw)

        self.assertEqual(parsed.uac_version, "1.0")
        self.assertEqual(parsed.ac_bcd_adc, 0x0100)
        self.assertEqual(parsed.parse_warnings, [])

        alt1 = [i for i in parsed.audio_interfaces if i.if_num == 1 and i.alt_setting == 1]
        self.assertEqual(len(alt1), 1)
        self.assertEqual(alt1[0].sample_rates, [44100, 48000, 96000])
        self.assertEqual(alt1[0].format_tag, 0x0001)
        self.assertEqual(alt1[0].subslot_size, 2)
        self.assertEqual(alt1[0].bit_resolution, 16)

        fus = [e for e in parsed.entities if e.kind == "FeatureUnit"]
        self.assertEqual(len(fus), 1)
        self.assertEqual(fus[0].extra.get("control_size"), 1)
        self.assertEqual(fus[0].bma_controls, [0x01, 0x02, 0x02])

        self.assertEqual(len(alt1[0].endpoints), 1)
        ep = alt1[0].endpoints[0]
        self.assertEqual(ep.transfer_type, "isoch")
        self.assertTrue(bool(ep.cs_attributes & 0x01))

    def test_parse_uac3_stub_identified_cleanly(self) -> None:
        raw = build_uac3_stub_config()
        parsed = parse_config_descriptor(raw)

        self.assertEqual(parsed.uac_version, "3.0")
        self.assertEqual(parsed.raw_config_hex, raw.hex())
        self.assertTrue(any(i.raw_blocks for i in parsed.audio_interfaces))

    def test_truncated_and_unknown_descriptors_never_crash(self) -> None:
        base = build_uac1_stereo_config()
        unknown_desc = bytes([0x04, 0xFF, 0xDE, 0xAD])
        unknown_offset = len(base)

        # Case 1: unknown 0xFF followed by bLength=0 infinite-loop hazard
        raw_zero = base + unknown_desc + bytes([0x00, 0x04, 0x00])
        parsed_zero = parse_config_descriptor(raw_zero)
        self.assertGreaterEqual(len(parsed_zero.audio_interfaces), 2)
        self.assertTrue(
            any(
                b.desc_type == 0xFF
                and b.offset == unknown_offset
                and b.raw_hex == "04ffdead"
                for b in parsed_zero.unknown_descriptors
            )
        )
        self.assertTrue(len(parsed_zero.parse_warnings) > 0)

        # Case 2: unknown 0xFF followed by truncated tail (bLength=20, only 3 bytes remain)
        raw_trunc = base + unknown_desc + bytes([0x14, 0x24, 0x01])
        parsed_trunc = parse_config_descriptor(raw_trunc)
        self.assertGreaterEqual(len(parsed_trunc.audio_interfaces), 2)
        self.assertTrue(
            any(
                b.desc_type == 0xFF
                and b.offset == unknown_offset
                and b.raw_hex == "04ffdead"
                for b in parsed_trunc.unknown_descriptors
            )
        )
        self.assertTrue(len(parsed_trunc.parse_warnings) > 0)

    def test_parse_hid_report_descriptor(self) -> None:
        raw = build_vendor_hid_report_desc()
        caps = parse_hid_report_descriptor(raw)

        self.assertEqual(caps["vendor_usage_pages"], [0xFF00])
        self.assertEqual(caps["feature_report_ids"], [5])
        self.assertEqual(caps["feature_report_bytes"].get(5), 16)
        self.assertTrue(len(caps["input_report_ids"]) > 0)
        self.assertIn(1, caps["input_report_ids"])


if __name__ == "__main__":
    unittest.main()
