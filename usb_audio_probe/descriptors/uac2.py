from __future__ import annotations

from typing import Any

from usb_audio_probe.models import (
    AudioEndpoint,
    AudioInterface,
    ParsedDescriptors,
    TopologyEntity,
)

_ACCESS_MAP = {
    0: "none",
    1: "ro",
    2: "reserved",
    3: "rw",
}

_UAC2_FU_CONTROL_SHIFTS = (
    (0, "mute"),
    (2, "volume"),
    (4, "bass"),
    (6, "mid"),
    (8, "treble"),
    (10, "graphic_eq"),
    (12, "auto_gain"),
    (14, "delay"),
    (16, "bass_boost"),
    (18, "loudness"),
    (20, "input_gain"),
    (22, "input_gain_pad"),
    (24, "phase_inverter"),
    (26, "underflow"),
    (28, "overflow"),
)


def _u16(buf: bytes, off: int) -> int:
    return int.from_bytes(buf[off : off + 2], "little")


def _u32(buf: bytes, off: int) -> int:
    return int.from_bytes(buf[off : off + 4], "little")


def _decode_2bit(val: int, shift: int) -> str:
    return _ACCESS_MAP[(val >> shift) & 0x03]


def _decode_uac2_fu_controls(bma_controls: list[int]) -> dict[str, Any]:
    decoded: dict[str, Any] = {}
    for ch, mask in enumerate(bma_controls):
        ch_caps: dict[str, str] = {}
        for shift, name in _UAC2_FU_CONTROL_SHIFTS:
            access = _decode_2bit(mask, shift)
            if access != "none":
                ch_caps[name] = access
        if ch_caps:
            decoded[f"ch{ch}"] = ch_caps
    return decoded


def parse_uac2_ac_descriptor(desc: bytes, parsed: ParsedDescriptors) -> bool:
    """Parse a UAC 2.0 Audio Control class-specific interface descriptor (0x24)."""
    if len(desc) < 3 or desc[1] != 0x24:
        return False

    subtype = desc[2]

    if subtype == 0x01:  # HEADER
        if len(desc) < 9:
            return False
        parsed.ac_bcd_adc = _u16(desc, 3)
        parsed.uac_version = "2.0"
        return True

    if subtype == 0x02:  # INPUT_TERMINAL
        if len(desc) < 17:
            return False
        bm_ctrl = _u16(desc, 14)
        parsed.entities.append(
            TopologyEntity(
                unit_id=desc[3],
                kind="InputTerminal",
                uac_version="2.0",
                terminal_type=_u16(desc, 4),
                assoc_terminal=desc[6],
                clock_id=desc[7],
                channels=desc[8],
                channel_config=_u32(desc, 9),
                controls={"raw": bm_ctrl},
                extra={"i_channel_names": desc[13], "i_terminal": desc[16]},
                raw_hex=desc.hex(),
            )
        )
        return True

    if subtype == 0x03:  # OUTPUT_TERMINAL
        if len(desc) < 12:
            return False
        src_id = desc[7]
        bm_ctrl = _u16(desc, 9)
        parsed.entities.append(
            TopologyEntity(
                unit_id=desc[3],
                kind="OutputTerminal",
                uac_version="2.0",
                terminal_type=_u16(desc, 4),
                assoc_terminal=desc[6],
                source_ids=[src_id] if src_id else [],
                clock_id=desc[8],
                controls={"raw": bm_ctrl},
                extra={"i_terminal": desc[11]},
                raw_hex=desc.hex(),
            )
        )
        return True

    if subtype == 0x04:  # MIXER_UNIT
        if len(desc) < 13:
            return False
        nr_in = desc[4]
        if len(desc) < 5 + nr_in:
            return False
        src_ids = list(desc[5 : 5 + nr_in])
        p = 5 + nr_in
        channels = desc[p] if p < len(desc) else None
        ch_cfg = _u32(desc, p + 1) if p + 5 <= len(desc) else None
        bm_ctrl = desc[-2] if len(desc) >= p + 8 else 0
        parsed.entities.append(
            TopologyEntity(
                unit_id=desc[3],
                kind="MixerUnit",
                uac_version="2.0",
                source_ids=src_ids,
                channels=channels,
                channel_config=ch_cfg,
                controls={"raw": bm_ctrl},
                extra={"i_mixer": desc[-1]},
                raw_hex=desc.hex(),
            )
        )
        return True

    if subtype == 0x05:  # SELECTOR_UNIT
        if len(desc) < 7:
            return False
        nr_in = desc[4]
        if len(desc) < 5 + nr_in:
            return False
        src_ids = list(desc[5 : 5 + nr_in])
        bm_ctrl = desc[5 + nr_in] if len(desc) > 5 + nr_in else 0
        parsed.entities.append(
            TopologyEntity(
                unit_id=desc[3],
                kind="SelectorUnit",
                uac_version="2.0",
                source_ids=src_ids,
                controls={"selector": _decode_2bit(bm_ctrl, 0), "raw": bm_ctrl},
                extra={"i_selector": desc[-1]},
                raw_hex=desc.hex(),
            )
        )
        return True

    if subtype == 0x06:  # FEATURE_UNIT
        if len(desc) < 10:
            return False
        src_id = desc[4]
        bma: list[int] = []
        body_end = len(desc) - 1  # last byte is iFeature
        pos = 5
        while pos + 4 <= body_end:
            bma.append(_u32(desc, pos))
            pos += 4
        parsed.entities.append(
            TopologyEntity(
                unit_id=desc[3],
                kind="FeatureUnit",
                uac_version="2.0",
                source_ids=[src_id] if src_id else [],
                controls=_decode_uac2_fu_controls(bma),
                bma_controls=bma,
                extra={"i_feature": desc[-1]},
                raw_hex=desc.hex(),
            )
        )
        return True

    if subtype == 0x07:  # EFFECT_UNIT
        if len(desc) < 16:
            return False
        eff_type = _u16(desc, 4)
        src_id = desc[6]
        bma_eff: list[int] = []
        body_end = len(desc) - 1
        pos = 7
        while pos + 4 <= body_end:
            bma_eff.append(_u32(desc, pos))
            pos += 4
        parsed.entities.append(
            TopologyEntity(
                unit_id=desc[3],
                kind="EffectUnit",
                uac_version="2.0",
                source_ids=[src_id] if src_id else [],
                bma_controls=bma_eff,
                extra={"effect_type": eff_type, "i_effects": desc[-1]},
                raw_hex=desc.hex(),
            )
        )
        return True

    if subtype == 0x08:  # PROCESSING_UNIT
        if len(desc) < 17:
            return False
        proc_type = _u16(desc, 4)
        nr_in = desc[6]
        if len(desc) < 7 + nr_in:
            return False
        src_ids = list(desc[7 : 7 + nr_in])
        p = 7 + nr_in
        channels = desc[p] if p < len(desc) else None
        ch_cfg = _u32(desc, p + 1) if p + 5 <= len(desc) else None
        bm_ctrl = _u16(desc, p + 6) if p + 8 <= len(desc) else 0
        parsed.entities.append(
            TopologyEntity(
                unit_id=desc[3],
                kind="ProcessingUnit",
                uac_version="2.0",
                source_ids=src_ids,
                channels=channels,
                channel_config=ch_cfg,
                controls={"raw": bm_ctrl},
                extra={"process_type": proc_type, "i_processing": desc[-1]},
                raw_hex=desc.hex(),
            )
        )
        return True

    if subtype == 0x09:  # EXTENSION_UNIT
        if len(desc) < 16:
            return False
        ext_code = _u16(desc, 4)
        nr_in = desc[6]
        if len(desc) < 7 + nr_in:
            return False
        src_ids = list(desc[7 : 7 + nr_in])
        p = 7 + nr_in
        channels = desc[p] if p < len(desc) else None
        ch_cfg = _u32(desc, p + 1) if p + 5 <= len(desc) else None
        bm_ctrl = desc[p + 6] if p + 7 <= len(desc) else 0
        parsed.entities.append(
            TopologyEntity(
                unit_id=desc[3],
                kind="ExtensionUnit",
                uac_version="2.0",
                source_ids=src_ids,
                channels=channels,
                channel_config=ch_cfg,
                controls={"raw": bm_ctrl},
                extra={"extension_code": ext_code, "i_extension": desc[-1]},
                raw_hex=desc.hex(),
            )
        )
        return True

    if subtype == 0x0A:  # CLOCK_SOURCE
        if len(desc) < 8:
            return False
        bm_ctrl = desc[5]
        parsed.entities.append(
            TopologyEntity(
                unit_id=desc[3],
                kind="ClockSource",
                uac_version="2.0",
                clock_id=desc[3],
                clock_attributes=desc[4],
                assoc_terminal=desc[6],
                controls={
                    "sampling_freq": _decode_2bit(bm_ctrl, 0),
                    "clock_validity": _decode_2bit(bm_ctrl, 2),
                    "raw": bm_ctrl,
                },
                extra={"i_clock_source": desc[7]},
                raw_hex=desc.hex(),
            )
        )
        return True

    if subtype == 0x0B:  # CLOCK_SELECTOR
        if len(desc) < 7:
            return False
        nr_in = desc[4]
        if len(desc) < 5 + nr_in:
            return False
        src_ids = list(desc[5 : 5 + nr_in])
        bm_ctrl = desc[5 + nr_in] if len(desc) > 5 + nr_in else 0
        parsed.entities.append(
            TopologyEntity(
                unit_id=desc[3],
                kind="ClockSelector",
                uac_version="2.0",
                clock_id=desc[3],
                source_ids=src_ids,
                controls={"clock_selector": _decode_2bit(bm_ctrl, 0), "raw": bm_ctrl},
                extra={"i_clock_selector": desc[-1]},
                raw_hex=desc.hex(),
            )
        )
        return True

    if subtype == 0x0C:  # CLOCK_MULTIPLIER
        if len(desc) < 7:
            return False
        src_id = desc[4]
        bm_ctrl = desc[5]
        parsed.entities.append(
            TopologyEntity(
                unit_id=desc[3],
                kind="ClockMultiplier",
                uac_version="2.0",
                clock_id=desc[3],
                source_ids=[src_id] if src_id else [],
                controls={
                    "numerator": _decode_2bit(bm_ctrl, 0),
                    "denominator": _decode_2bit(bm_ctrl, 2),
                    "raw": bm_ctrl,
                },
                extra={"i_clock_multiplier": desc[6]},
                raw_hex=desc.hex(),
            )
        )
        return True

    if subtype == 0x0D:  # SAMPLE_RATE_CONVERTER
        if len(desc) < 8:
            return False
        src_id = desc[4]
        clk_in = desc[5]
        clk_out = desc[6]
        parsed.entities.append(
            TopologyEntity(
                unit_id=desc[3],
                kind="SampleRateConverter",
                uac_version="2.0",
                source_ids=[src_id] if src_id else [],
                clock_id=clk_out,
                extra={
                    "clock_in_id": clk_in,
                    "clock_out_id": clk_out,
                    "i_src": desc[7],
                },
                raw_hex=desc.hex(),
            )
        )
        return True

    return False


def parse_uac2_as_descriptor(desc: bytes, cur_if: AudioInterface) -> bool:
    """Parse a UAC 2.0 Audio Streaming class-specific interface descriptor (0x24)."""
    if len(desc) < 3 or desc[1] != 0x24:
        return False

    subtype = desc[2]

    if subtype == 0x01:  # AS_GENERAL
        if len(desc) < 16:
            return False
        cur_if.terminal_link = desc[3]
        cur_if.format_type = desc[5]
        cur_if.formats_bm = _u32(desc, 6)
        cur_if.channels = desc[10]
        cur_if.channel_config = _u32(desc, 11)
        return True

    if subtype == 0x02:  # FORMAT_TYPE
        if len(desc) < 4:
            return False
        fmt_type = desc[3]
        cur_if.format_type = fmt_type
        if fmt_type in (1, 3) and len(desc) >= 6:
            cur_if.subslot_size = desc[4]
            cur_if.bit_resolution = desc[5]
        return True

    return False


def parse_uac2_cs_endpoint(desc: bytes, ep: AudioEndpoint) -> bool:
    """Parse a UAC 2.0 class-specific Audio Data Endpoint descriptor (0x25)."""
    if len(desc) < 8 or desc[1] != 0x25 or desc[2] != 0x01:
        return False
    ep.cs_attributes = desc[3]
    ep.cs_controls = desc[4]
    ep.lock_delay_units = desc[5]
    ep.lock_delay = _u16(desc, 6)
    return True
