from __future__ import annotations

from typing import Any

from usb_audio_probe.models import (
    AudioEndpoint,
    AudioInterface,
    ParsedDescriptors,
    TopologyEntity,
)

_UAC1_FU_CONTROL_BITS = (
    (0, "mute"),
    (1, "volume"),
    (2, "bass"),
    (3, "mid"),
    (4, "treble"),
    (5, "graphic_eq"),
    (6, "auto_gain"),
    (7, "delay"),
    (8, "bass_boost"),
    (9, "loudness"),
)


def _u16(buf: bytes, off: int) -> int:
    return int.from_bytes(buf[off : off + 2], "little")


def _u24(buf: bytes, off: int) -> int:
    return int.from_bytes(buf[off : off + 3], "little")


def _decode_uac1_fu_controls(bma_controls: list[int]) -> dict[str, Any]:
    decoded: dict[str, Any] = {}
    for ch, mask in enumerate(bma_controls):
        ch_caps = [name for bit, name in _UAC1_FU_CONTROL_BITS if mask & (1 << bit)]
        if ch_caps:
            decoded[f"ch{ch}"] = ch_caps
    return decoded


def parse_uac1_ac_descriptor(desc: bytes, parsed: ParsedDescriptors) -> bool:
    """Parse a UAC 1.0 Audio Control class-specific interface descriptor (0x24)."""
    if len(desc) < 3 or desc[1] != 0x24:
        return False

    subtype = desc[2]

    if subtype == 0x01:  # HEADER
        if len(desc) < 8:
            return False
        parsed.ac_bcd_adc = _u16(desc, 3)
        parsed.uac_version = "1.0"
        return True

    if subtype == 0x02:  # INPUT_TERMINAL
        if len(desc) < 12:
            return False
        parsed.entities.append(
            TopologyEntity(
                unit_id=desc[3],
                kind="InputTerminal",
                uac_version="1.0",
                terminal_type=_u16(desc, 4),
                assoc_terminal=desc[6],
                channels=desc[7],
                channel_config=_u16(desc, 8),
                extra={"i_channel_names": desc[10], "i_terminal": desc[11]},
                raw_hex=desc.hex(),
            )
        )
        return True

    if subtype == 0x03:  # OUTPUT_TERMINAL
        if len(desc) < 9:
            return False
        src_id = desc[7]
        parsed.entities.append(
            TopologyEntity(
                unit_id=desc[3],
                kind="OutputTerminal",
                uac_version="1.0",
                terminal_type=_u16(desc, 4),
                assoc_terminal=desc[6],
                source_ids=[src_id] if src_id else [],
                extra={"i_terminal": desc[8]},
                raw_hex=desc.hex(),
            )
        )
        return True

    if subtype == 0x04:  # MIXER_UNIT
        if len(desc) < 10:
            return False
        nr_in = desc[4]
        if len(desc) < 5 + nr_in:
            return False
        src_ids = list(desc[5 : 5 + nr_in])
        p = 5 + nr_in
        channels = desc[p] if p < len(desc) else None
        ch_cfg = _u16(desc, p + 1) if p + 3 <= len(desc) else None
        parsed.entities.append(
            TopologyEntity(
                unit_id=desc[3],
                kind="MixerUnit",
                uac_version="1.0",
                source_ids=src_ids,
                channels=channels,
                channel_config=ch_cfg,
                extra={"i_mixer": desc[-1]},
                raw_hex=desc.hex(),
            )
        )
        return True

    if subtype == 0x05:  # SELECTOR_UNIT
        if len(desc) < 6:
            return False
        nr_in = desc[4]
        if len(desc) < 5 + nr_in:
            return False
        src_ids = list(desc[5 : 5 + nr_in])
        parsed.entities.append(
            TopologyEntity(
                unit_id=desc[3],
                kind="SelectorUnit",
                uac_version="1.0",
                source_ids=src_ids,
                extra={"i_selector": desc[-1]},
                raw_hex=desc.hex(),
            )
        )
        return True

    if subtype == 0x06:  # FEATURE_UNIT
        if len(desc) < 7:
            return False
        src_id = desc[4]
        ctrl_size = desc[5]
        bma: list[int] = []
        if ctrl_size > 0:
            body_end = len(desc) - 1  # last byte is iFeature
            pos = 6
            while pos + ctrl_size <= body_end:
                bma.append(int.from_bytes(desc[pos : pos + ctrl_size], "little"))
                pos += ctrl_size
        parsed.entities.append(
            TopologyEntity(
                unit_id=desc[3],
                kind="FeatureUnit",
                uac_version="1.0",
                source_ids=[src_id] if src_id else [],
                controls=_decode_uac1_fu_controls(bma),
                bma_controls=bma,
                extra={"control_size": ctrl_size, "i_feature": desc[-1]},
                raw_hex=desc.hex(),
            )
        )
        return True

    if subtype == 0x07:  # PROCESSING_UNIT
        if len(desc) < 13:
            return False
        proc_type = _u16(desc, 4)
        nr_in = desc[6]
        if len(desc) < 7 + nr_in:
            return False
        src_ids = list(desc[7 : 7 + nr_in])
        p = 7 + nr_in
        channels = desc[p] if p < len(desc) else None
        ch_cfg = _u16(desc, p + 1) if p + 3 <= len(desc) else None
        parsed.entities.append(
            TopologyEntity(
                unit_id=desc[3],
                kind="ProcessingUnit",
                uac_version="1.0",
                source_ids=src_ids,
                channels=channels,
                channel_config=ch_cfg,
                extra={"process_type": proc_type, "i_processing": desc[-1]},
                raw_hex=desc.hex(),
            )
        )
        return True

    if subtype == 0x08:  # EXTENSION_UNIT
        if len(desc) < 13:
            return False
        ext_code = _u16(desc, 4)
        nr_in = desc[6]
        if len(desc) < 7 + nr_in:
            return False
        src_ids = list(desc[7 : 7 + nr_in])
        p = 7 + nr_in
        channels = desc[p] if p < len(desc) else None
        ch_cfg = _u16(desc, p + 1) if p + 3 <= len(desc) else None
        parsed.entities.append(
            TopologyEntity(
                unit_id=desc[3],
                kind="ExtensionUnit",
                uac_version="1.0",
                source_ids=src_ids,
                channels=channels,
                channel_config=ch_cfg,
                extra={"extension_code": ext_code, "i_extension": desc[-1]},
                raw_hex=desc.hex(),
            )
        )
        return True

    return False


def parse_uac1_as_descriptor(desc: bytes, cur_if: AudioInterface) -> bool:
    """Parse a UAC 1.0 Audio Streaming class-specific interface descriptor (0x24)."""
    if len(desc) < 3 or desc[1] != 0x24:
        return False

    subtype = desc[2]

    if subtype == 0x01:  # AS_GENERAL
        if len(desc) < 7:
            return False
        cur_if.terminal_link = desc[3]
        cur_if.delay = desc[4]
        cur_if.format_tag = _u16(desc, 5)
        return True

    if subtype == 0x02:  # FORMAT_TYPE
        if len(desc) < 8:
            return False
        fmt_type = desc[3]
        cur_if.format_type = fmt_type
        if fmt_type == 1:  # FORMAT_TYPE_I
            cur_if.channels = desc[4]
            cur_if.subslot_size = desc[5]
            cur_if.bit_resolution = desc[6]
            sam_freq_type = desc[7]
            if sam_freq_type == 0:
                if len(desc) >= 14:
                    cur_if.continuous_rate_min = _u24(desc, 8)
                    cur_if.continuous_rate_max = _u24(desc, 11)
            else:
                rates: list[int] = []
                pos = 8
                for _ in range(sam_freq_type):
                    if pos + 3 > len(desc):
                        break
                    rates.append(_u24(desc, pos))
                    pos += 3
                cur_if.sample_rates = rates
        return True

    return False


def parse_uac1_cs_endpoint(desc: bytes, ep: AudioEndpoint) -> bool:
    """Parse a UAC 1.0 class-specific Audio Data Endpoint descriptor (0x25)."""
    if len(desc) < 7 or desc[1] != 0x25 or desc[2] != 0x01:
        return False
    ep.cs_attributes = desc[3]
    ep.lock_delay_units = desc[4]
    ep.lock_delay = _u16(desc, 5)
    return True
