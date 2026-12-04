from __future__ import annotations

import struct
from typing import Any, Callable, Optional

from usb_audio_probe.backends.base import ControlTransport, UsbTransportError
from usb_audio_probe.models import (
    Ep0ControlResult,
    Ep0ProbeReport,
    ParsedDescriptors,
    TopologyEntity,
)

# USB Class-Specific Interface IN request type (Device-to-Host | Class | Interface)
BM_REQ_CLASS_IF_IN = 0xA1

# UAC 2.0 request codes
UAC2_REQ_CUR = 0x01
UAC2_REQ_RANGE = 0x02

# UAC 1.0 request codes
UAC1_GET_CUR = 0x81
UAC1_GET_MIN = 0x82
UAC1_GET_MAX = 0x83
UAC1_GET_RES = 0x84

# HID / DFU read-only class requests
HID_GET_REPORT = 0x01
HID_REPORT_TYPE_FEATURE = 0x03
DFU_GETSTATUS = 0x03

# UAC 2.0 Clock Source / Selector / Multiplier control selectors
CS_SAM_FREQ_CONTROL = 0x01
CS_CLOCK_VALID_CONTROL = 0x02
CX_CLOCK_SELECTOR_CONTROL = 0x01
CM_NUMERATOR_CONTROL = 0x01
CM_DENOMINATOR_CONTROL = 0x02

# UAC 2.0 Mixer / Selector / Processing control selectors
MU_MIXER_CONTROL = 0x01
MU_CLUSTER_CONTROL = 0x02
SU_SELECTOR_CONTROL = 0x01
PU_ENABLE_CONTROL = 0x01

# Feature Unit control definitions:
# (bit_shift_uac2, bit_index_uac1, selector, name, layout)
# layout: "bool" (1B), "s16_db" (2B 1/256 dB + range/min/max/res), "s8" (1B signed), "u16" (2B unsigned), "raw"
_FU_CONTROLS: tuple[tuple[int, int, int, str, str], ...] = (
    (0, 0, 0x01, "mute", "bool"),
    (2, 1, 0x02, "volume", "s16_db"),
    (4, 2, 0x03, "bass", "s8"),
    (6, 3, 0x04, "mid", "s8"),
    (8, 4, 0x05, "treble", "s8"),
    (10, 5, 0x06, "graphic_eq", "raw"),
    (12, 6, 0x07, "auto_gain", "bool"),
    (14, 7, 0x08, "delay", "u16"),
    (16, 8, 0x09, "bass_boost", "bool"),
    (18, 9, 0x0A, "loudness", "bool"),
    (20, -1, 0x0B, "input_gain", "s16_db"),
    (22, -1, 0x0C, "input_gain_pad", "s16_db"),
    (24, -1, 0x0D, "phase_inverter", "bool"),
    (26, -1, 0x0E, "underflow", "u8"),
    (28, -1, 0x0F, "overflow", "u8"),
)


def decode_uac2_s16_range(raw: bytes) -> list[dict[str, float]]:
    """Decode a UAC 2.0 Layout 2 (16-bit signed 1/256 dB) RANGE parameter block."""
    if len(raw) < 2:
        return []
    count = struct.unpack_from("<H", raw, 0)[0]
    ranges: list[dict[str, float]] = []
    pos = 2
    for _ in range(count):
        if pos + 6 > len(raw):
            break
        w_min, w_max, w_res = struct.unpack_from("<hhh", raw, pos)
        ranges.append(
            {
                "min_db": w_min / 256.0,
                "max_db": w_max / 256.0,
                "res_db": w_res / 256.0,
            }
        )
        pos += 6
    return ranges


def decode_uac2_u32_range(raw: bytes) -> list[dict[str, int]]:
    """Decode a UAC 2.0 Layout 3 (32-bit unsigned) RANGE parameter block."""
    if len(raw) < 2:
        return []
    count = struct.unpack_from("<H", raw, 0)[0]
    ranges: list[dict[str, int]] = []
    pos = 2
    for _ in range(count):
        if pos + 12 > len(raw):
            break
        d_min, d_max, d_res = struct.unpack_from("<III", raw, pos)
        ranges.append({"min": d_min, "max": d_max, "res": d_res})
        pos += 12
    return ranges


def _safe_control_in(
    transport: ControlTransport,
    bm_request_type: int,
    b_request: int,
    w_value: int,
    w_index: int,
    length: int,
    timeout_ms: int = 1000,
) -> bytes:
    """Enforce strict read-only, non-vendor EP0 IN safety boundary."""
    if (bm_request_type & 0x80) == 0:
        raise ValueError(
            f"Refusing OUT control transfer (bmRequestType=0x{bm_request_type:02X})"
        )
    req_type = bm_request_type & 0x60
    if req_type in (0x40, 0x60):
        raise ValueError(
            f"Refusing vendor/reserved control transfer (bmRequestType=0x{bm_request_type:02X})"
        )
    return transport.control_in(
        bm_request_type, b_request, w_value, w_index, length, timeout_ms=timeout_ms
    )


def _decode_s16_db(raw: bytes) -> Optional[float]:
    if len(raw) < 2:
        return None
    return struct.unpack_from("<h", raw, 0)[0] / 256.0


def _decode_u32(raw: bytes) -> Optional[int]:
    if len(raw) < 4:
        return None
    return struct.unpack_from("<I", raw, 0)[0]


def _decode_u16(raw: bytes) -> Optional[int]:
    if len(raw) < 2:
        return None
    return struct.unpack_from("<H", raw, 0)[0]


def _decode_s8(raw: bytes) -> Optional[int]:
    if len(raw) < 1:
        return None
    return struct.unpack_from("<b", raw, 0)[0]


def _decode_u8(raw: bytes) -> Optional[int]:
    if len(raw) < 1:
        return None
    return raw[0]


def _decode_bool(raw: bytes) -> Optional[bool]:
    if len(raw) < 1:
        return None
    return bool(raw[0])


def _decode_uac2_cluster(raw: bytes) -> Optional[dict[str, int]]:
    if len(raw) < 6:
        return None
    return {
        "channels": raw[0],
        "channel_config": struct.unpack_from("<I", raw, 1)[0],
        "i_channel_names": raw[5],
    }


def _decode_dfu_status(raw: bytes) -> Optional[dict[str, int]]:
    if len(raw) < 6:
        return None
    return {
        "status": raw[0],
        "poll_timeout_ms": int.from_bytes(raw[1:4], "little"),
        "state": raw[4],
        "string_index": raw[5],
    }


def _record_query(
    transport: ControlTransport,
    report: Ep0ProbeReport,
    *,
    unit_id: Optional[int],
    unit_kind: str,
    if_num: int,
    control_name: str,
    control_selector: int,
    channel: int,
    request_type: str,
    b_request: int,
    w_value: int,
    w_index: int,
    length: int,
    decoder: Optional[Callable[[bytes], Any]] = None,
) -> Ep0ControlResult:
    try:
        raw = _safe_control_in(
            transport,
            BM_REQ_CLASS_IF_IN,
            b_request,
            w_value,
            w_index,
            length,
        )
    except UsbTransportError as exc:
        target = f"0x{unit_id:02X}" if unit_id is not None else f"IF{if_num}"
        report.errors.append(
            f"{unit_kind} {target} {control_name} ch{channel} {request_type}: {exc.code}"
        )
        res = Ep0ControlResult(
            unit_id=unit_id,
            unit_kind=unit_kind,
            if_num=if_num,
            control_name=control_name,
            control_selector=control_selector,
            channel=channel,
            request_type=request_type,
            status="error",
            error=exc.code,
            raw_hex=None,
            decoded_value=None,
        )
        report.results.append(res)
        return res

    decoded = decoder(raw) if decoder is not None else raw.hex()
    res = Ep0ControlResult(
        unit_id=unit_id,
        unit_kind=unit_kind,
        if_num=if_num,
        control_name=control_name,
        control_selector=control_selector,
        channel=channel,
        request_type=request_type,
        status="ok",
        error=None,
        raw_hex=raw.hex(),
        decoded_value=decoded,
    )
    report.results.append(res)
    return res


def _resolve_if_num(entity: TopologyEntity, parsed: ParsedDescriptors) -> int:
    if entity.if_num is not None:
        return entity.if_num
    if parsed.ac_interfaces:
        return parsed.ac_interfaces[0]
    return 0


def _mixer_mcns_uac2(entity: TopologyEntity) -> list[int]:
    """Extract programmable MCN indices from a UAC 2.0 Mixer Unit descriptor, defaulting to [0]."""
    if entity.raw_hex:
        try:
            desc = bytes.fromhex(entity.raw_hex)
            if len(desc) >= 13:
                nr_in = desc[4]
                bm_start = 5 + nr_in + 6  # after bNrChannels(1) + bmChannelConfig(4) + iChannelNames(1)
                bm_end = len(desc) - 2    # before bmControls(1) + iMixer(1)
                if bm_start < bm_end:
                    mcns: list[int] = []
                    bit_idx = 0
                    for byte_val in desc[bm_start:bm_end]:
                        for bit in range(8):
                            if byte_val & (1 << bit):
                                mcns.append(bit_idx)
                            bit_idx += 1
                    if mcns:
                        return mcns
        except ValueError:
            pass
    return [0]


def _probe_uac2_entity(
    transport: ControlTransport,
    entity: TopologyEntity,
    if_num: int,
    report: Ep0ProbeReport,
    vendor_probe: bool,
) -> None:
    w_index = (entity.unit_id << 8) | (if_num & 0xFF)

    if entity.kind == "ClockSource":
        if entity.controls.get("sampling_freq", "ro") != "none":
            _record_query(
                transport,
                report,
                unit_id=entity.unit_id,
                unit_kind=entity.kind,
                if_num=if_num,
                control_name="sampling_freq",
                control_selector=CS_SAM_FREQ_CONTROL,
                channel=0,
                request_type="CUR",
                b_request=UAC2_REQ_CUR,
                w_value=(CS_SAM_FREQ_CONTROL << 8) | 0,
                w_index=w_index,
                length=4,
                decoder=_decode_u32,
            )
            _record_query(
                transport,
                report,
                unit_id=entity.unit_id,
                unit_kind=entity.kind,
                if_num=if_num,
                control_name="sampling_freq",
                control_selector=CS_SAM_FREQ_CONTROL,
                channel=0,
                request_type="RANGE",
                b_request=UAC2_REQ_RANGE,
                w_value=(CS_SAM_FREQ_CONTROL << 8) | 0,
                w_index=w_index,
                length=256,
                decoder=decode_uac2_u32_range,
            )
        if entity.controls.get("clock_validity", "ro") != "none":
            _record_query(
                transport,
                report,
                unit_id=entity.unit_id,
                unit_kind=entity.kind,
                if_num=if_num,
                control_name="clock_valid",
                control_selector=CS_CLOCK_VALID_CONTROL,
                channel=0,
                request_type="CUR",
                b_request=UAC2_REQ_CUR,
                w_value=(CS_CLOCK_VALID_CONTROL << 8) | 0,
                w_index=w_index,
                length=1,
                decoder=_decode_bool,
            )
        return

    if entity.kind == "ClockSelector":
        _record_query(
            transport,
            report,
            unit_id=entity.unit_id,
            unit_kind=entity.kind,
            if_num=if_num,
            control_name="clock_selector",
            control_selector=CX_CLOCK_SELECTOR_CONTROL,
            channel=0,
            request_type="CUR",
            b_request=UAC2_REQ_CUR,
            w_value=(CX_CLOCK_SELECTOR_CONTROL << 8) | 0,
            w_index=w_index,
            length=1,
            decoder=_decode_u8,
        )
        return

    if entity.kind == "ClockMultiplier":
        if entity.controls.get("numerator", "ro") != "none":
            _record_query(
                transport,
                report,
                unit_id=entity.unit_id,
                unit_kind=entity.kind,
                if_num=if_num,
                control_name="numerator",
                control_selector=CM_NUMERATOR_CONTROL,
                channel=0,
                request_type="CUR",
                b_request=UAC2_REQ_CUR,
                w_value=(CM_NUMERATOR_CONTROL << 8) | 0,
                w_index=w_index,
                length=2,
                decoder=_decode_u16,
            )
        if entity.controls.get("denominator", "ro") != "none":
            _record_query(
                transport,
                report,
                unit_id=entity.unit_id,
                unit_kind=entity.kind,
                if_num=if_num,
                control_name="denominator",
                control_selector=CM_DENOMINATOR_CONTROL,
                channel=0,
                request_type="CUR",
                b_request=UAC2_REQ_CUR,
                w_value=(CM_DENOMINATOR_CONTROL << 8) | 0,
                w_index=w_index,
                length=2,
                decoder=_decode_u16,
            )
        return

    if entity.kind == "FeatureUnit":
        for ch, mask in enumerate(entity.bma_controls):
            for shift, _, selector, name, layout in _FU_CONTROLS:
                access = (mask >> shift) & 0x03
                if access not in (1, 3):
                    continue
                w_val = (selector << 8) | (ch & 0xFF)
                if layout == "bool":
                    _record_query(
                        transport,
                        report,
                        unit_id=entity.unit_id,
                        unit_kind=entity.kind,
                        if_num=if_num,
                        control_name=name,
                        control_selector=selector,
                        channel=ch,
                        request_type="CUR",
                        b_request=UAC2_REQ_CUR,
                        w_value=w_val,
                        w_index=w_index,
                        length=1,
                        decoder=_decode_bool,
                    )
                elif layout == "s16_db":
                    _record_query(
                        transport,
                        report,
                        unit_id=entity.unit_id,
                        unit_kind=entity.kind,
                        if_num=if_num,
                        control_name=name,
                        control_selector=selector,
                        channel=ch,
                        request_type="CUR",
                        b_request=UAC2_REQ_CUR,
                        w_value=w_val,
                        w_index=w_index,
                        length=2,
                        decoder=_decode_s16_db,
                    )
                    _record_query(
                        transport,
                        report,
                        unit_id=entity.unit_id,
                        unit_kind=entity.kind,
                        if_num=if_num,
                        control_name=name,
                        control_selector=selector,
                        channel=ch,
                        request_type="RANGE",
                        b_request=UAC2_REQ_RANGE,
                        w_value=w_val,
                        w_index=w_index,
                        length=64,
                        decoder=decode_uac2_s16_range,
                    )
                elif layout == "s8":
                    _record_query(
                        transport,
                        report,
                        unit_id=entity.unit_id,
                        unit_kind=entity.kind,
                        if_num=if_num,
                        control_name=name,
                        control_selector=selector,
                        channel=ch,
                        request_type="CUR",
                        b_request=UAC2_REQ_CUR,
                        w_value=w_val,
                        w_index=w_index,
                        length=1,
                        decoder=_decode_s8,
                    )
                elif layout == "u16":
                    _record_query(
                        transport,
                        report,
                        unit_id=entity.unit_id,
                        unit_kind=entity.kind,
                        if_num=if_num,
                        control_name=name,
                        control_selector=selector,
                        channel=ch,
                        request_type="CUR",
                        b_request=UAC2_REQ_CUR,
                        w_value=w_val,
                        w_index=w_index,
                        length=2,
                        decoder=_decode_u16,
                    )
                elif layout == "u8":
                    _record_query(
                        transport,
                        report,
                        unit_id=entity.unit_id,
                        unit_kind=entity.kind,
                        if_num=if_num,
                        control_name=name,
                        control_selector=selector,
                        channel=ch,
                        request_type="CUR",
                        b_request=UAC2_REQ_CUR,
                        w_value=w_val,
                        w_index=w_index,
                        length=1,
                        decoder=_decode_u8,
                    )
                else:
                    _record_query(
                        transport,
                        report,
                        unit_id=entity.unit_id,
                        unit_kind=entity.kind,
                        if_num=if_num,
                        control_name=name,
                        control_selector=selector,
                        channel=ch,
                        request_type="CUR",
                        b_request=UAC2_REQ_CUR,
                        w_value=w_val,
                        w_index=w_index,
                        length=64,
                        decoder=None,
                    )
        return

    if entity.kind == "MixerUnit":
        for mcn in _mixer_mcns_uac2(entity):
            w_val = (MU_MIXER_CONTROL << 8) | (mcn & 0xFF)
            _record_query(
                transport,
                report,
                unit_id=entity.unit_id,
                unit_kind=entity.kind,
                if_num=if_num,
                control_name="mixer",
                control_selector=MU_MIXER_CONTROL,
                channel=mcn,
                request_type="CUR",
                b_request=UAC2_REQ_CUR,
                w_value=w_val,
                w_index=w_index,
                length=2,
                decoder=_decode_s16_db,
            )
            _record_query(
                transport,
                report,
                unit_id=entity.unit_id,
                unit_kind=entity.kind,
                if_num=if_num,
                control_name="mixer",
                control_selector=MU_MIXER_CONTROL,
                channel=mcn,
                request_type="RANGE",
                b_request=UAC2_REQ_RANGE,
                w_value=w_val,
                w_index=w_index,
                length=64,
                decoder=decode_uac2_s16_range,
            )
        _record_query(
            transport,
            report,
            unit_id=entity.unit_id,
            unit_kind=entity.kind,
            if_num=if_num,
            control_name="cluster",
            control_selector=MU_CLUSTER_CONTROL,
            channel=0,
            request_type="CUR",
            b_request=UAC2_REQ_CUR,
            w_value=(MU_CLUSTER_CONTROL << 8) | 0,
            w_index=w_index,
            length=6,
            decoder=_decode_uac2_cluster,
        )
        return

    if entity.kind == "SelectorUnit":
        _record_query(
            transport,
            report,
            unit_id=entity.unit_id,
            unit_kind=entity.kind,
            if_num=if_num,
            control_name="selector",
            control_selector=SU_SELECTOR_CONTROL,
            channel=0,
            request_type="CUR",
            b_request=UAC2_REQ_CUR,
            w_value=(SU_SELECTOR_CONTROL << 8) | 0,
            w_index=w_index,
            length=1,
            decoder=_decode_u8,
        )
        return

    if entity.kind == "ProcessingUnit":
        _record_query(
            transport,
            report,
            unit_id=entity.unit_id,
            unit_kind=entity.kind,
            if_num=if_num,
            control_name="enable",
            control_selector=PU_ENABLE_CONTROL,
            channel=0,
            request_type="CUR",
            b_request=UAC2_REQ_CUR,
            w_value=(PU_ENABLE_CONTROL << 8) | 0,
            w_index=w_index,
            length=1,
            decoder=_decode_bool,
        )
        return

    if entity.kind == "ExtensionUnit" and vendor_probe:
        for cs in range(0x01, 0x11):
            _record_query(
                transport,
                report,
                unit_id=entity.unit_id,
                unit_kind=entity.kind,
                if_num=if_num,
                control_name=f"extension_cs_{cs:02x}",
                control_selector=cs,
                channel=0,
                request_type="CUR",
                b_request=UAC2_REQ_CUR,
                w_value=(cs << 8) | 0,
                w_index=w_index,
                length=64,
                decoder=None,
            )


def _probe_uac1_entity(
    transport: ControlTransport,
    entity: TopologyEntity,
    if_num: int,
    report: Ep0ProbeReport,
    vendor_probe: bool,
) -> None:
    w_index = (entity.unit_id << 8) | (if_num & 0xFF)

    if entity.kind == "FeatureUnit":
        for ch, mask in enumerate(entity.bma_controls):
            for _, bit_idx, selector, name, layout in _FU_CONTROLS:
                if bit_idx < 0 or not (mask & (1 << bit_idx)):
                    continue
                w_val = (selector << 8) | (ch & 0xFF)
                if layout == "bool":
                    _record_query(
                        transport,
                        report,
                        unit_id=entity.unit_id,
                        unit_kind=entity.kind,
                        if_num=if_num,
                        control_name=name,
                        control_selector=selector,
                        channel=ch,
                        request_type="GET_CUR",
                        b_request=UAC1_GET_CUR,
                        w_value=w_val,
                        w_index=w_index,
                        length=1,
                        decoder=_decode_bool,
                    )
                elif layout == "s16_db":
                    for req_name, req_code in (
                        ("GET_CUR", UAC1_GET_CUR),
                        ("GET_MIN", UAC1_GET_MIN),
                        ("GET_MAX", UAC1_GET_MAX),
                        ("GET_RES", UAC1_GET_RES),
                    ):
                        _record_query(
                            transport,
                            report,
                            unit_id=entity.unit_id,
                            unit_kind=entity.kind,
                            if_num=if_num,
                            control_name=name,
                            control_selector=selector,
                            channel=ch,
                            request_type=req_name,
                            b_request=req_code,
                            w_value=w_val,
                            w_index=w_index,
                            length=2,
                            decoder=_decode_s16_db,
                        )
                elif layout == "s8":
                    for req_name, req_code in (
                        ("GET_CUR", UAC1_GET_CUR),
                        ("GET_MIN", UAC1_GET_MIN),
                        ("GET_MAX", UAC1_GET_MAX),
                        ("GET_RES", UAC1_GET_RES),
                    ):
                        _record_query(
                            transport,
                            report,
                            unit_id=entity.unit_id,
                            unit_kind=entity.kind,
                            if_num=if_num,
                            control_name=name,
                            control_selector=selector,
                            channel=ch,
                            request_type=req_name,
                            b_request=req_code,
                            w_value=w_val,
                            w_index=w_index,
                            length=1,
                            decoder=_decode_s8,
                        )
                elif layout == "u16":
                    for req_name, req_code in (
                        ("GET_CUR", UAC1_GET_CUR),
                        ("GET_MIN", UAC1_GET_MIN),
                        ("GET_MAX", UAC1_GET_MAX),
                        ("GET_RES", UAC1_GET_RES),
                    ):
                        _record_query(
                            transport,
                            report,
                            unit_id=entity.unit_id,
                            unit_kind=entity.kind,
                            if_num=if_num,
                            control_name=name,
                            control_selector=selector,
                            channel=ch,
                            request_type=req_name,
                            b_request=req_code,
                            w_value=w_val,
                            w_index=w_index,
                            length=2,
                            decoder=_decode_u16,
                        )
                else:
                    _record_query(
                        transport,
                        report,
                        unit_id=entity.unit_id,
                        unit_kind=entity.kind,
                        if_num=if_num,
                        control_name=name,
                        control_selector=selector,
                        channel=ch,
                        request_type="GET_CUR",
                        b_request=UAC1_GET_CUR,
                        w_value=w_val,
                        w_index=w_index,
                        length=64,
                        decoder=None,
                    )
        return

    if entity.kind == "MixerUnit":
        for req_name, req_code in (
            ("GET_CUR", UAC1_GET_CUR),
            ("GET_MIN", UAC1_GET_MIN),
            ("GET_MAX", UAC1_GET_MAX),
            ("GET_RES", UAC1_GET_RES),
        ):
            _record_query(
                transport,
                report,
                unit_id=entity.unit_id,
                unit_kind=entity.kind,
                if_num=if_num,
                control_name="mixer",
                control_selector=0,
                channel=0,
                request_type=req_name,
                b_request=req_code,
                w_value=0x0000,
                w_index=w_index,
                length=2,
                decoder=_decode_s16_db,
            )
        return

    if entity.kind == "SelectorUnit":
        _record_query(
            transport,
            report,
            unit_id=entity.unit_id,
            unit_kind=entity.kind,
            if_num=if_num,
            control_name="selector",
            control_selector=0,
            channel=0,
            request_type="GET_CUR",
            b_request=UAC1_GET_CUR,
            w_value=0x0000,
            w_index=w_index,
            length=1,
            decoder=_decode_u8,
        )
        return

    if entity.kind == "ExtensionUnit" and vendor_probe:
        for cs in range(0x01, 0x11):
            _record_query(
                transport,
                report,
                unit_id=entity.unit_id,
                unit_kind=entity.kind,
                if_num=if_num,
                control_name=f"extension_cs_{cs:02x}",
                control_selector=cs,
                channel=0,
                request_type="GET_CUR",
                b_request=UAC1_GET_CUR,
                w_value=(cs << 8) | 0,
                w_index=w_index,
                length=64,
                decoder=None,
            )


def _probe_hid_and_dfu(
    transport: ControlTransport,
    parsed: ParsedDescriptors,
    report: Ep0ProbeReport,
) -> None:
    for hid_if in parsed.hid_interfaces:
        feature_ids = hid_if.parsed_caps.get("feature_report_ids", [])
        feature_bytes = hid_if.parsed_caps.get("feature_report_bytes", {})
        for report_id in feature_ids:
            rid = int(report_id)
            base_len = int(feature_bytes.get(rid, feature_bytes.get(str(rid), 64)))
            req_len = max(1, base_len + (1 if rid != 0 else 0))
            _record_query(
                transport,
                report,
                unit_id=None,
                unit_kind="HidInterface",
                if_num=hid_if.if_num,
                control_name=f"hid_feature_report_{rid}",
                control_selector=rid,
                channel=0,
                request_type="HID_GET_REPORT",
                b_request=HID_GET_REPORT,
                w_value=(HID_REPORT_TYPE_FEATURE << 8) | (rid & 0xFF),
                w_index=hid_if.if_num & 0xFF,
                length=req_len,
                decoder=None,
            )

    for dfu_if in parsed.dfu_interfaces:
        if dfu_if.get("class", 0xFE) != 0xFE or dfu_if.get("subclass", 0x01) != 0x01:
            continue
        if_num = int(dfu_if["if_num"])
        _record_query(
            transport,
            report,
            unit_id=None,
            unit_kind="DfuInterface",
            if_num=if_num,
            control_name="dfu_getstatus",
            control_selector=DFU_GETSTATUS,
            channel=0,
            request_type="DFU_GETSTATUS",
            b_request=DFU_GETSTATUS,
            w_value=0x0000,
            w_index=if_num & 0xFF,
            length=6,
            decoder=_decode_dfu_status,
        )


def probe_ep0_controls(
    transport: ControlTransport,
    parsed: ParsedDescriptors,
    vendor_probe: bool = False,
) -> Ep0ProbeReport:
    """Dynamically walk parsed UAC 1.0/2.0 entities and optional read-only HID/DFU/XU controls."""
    transport_name = str(getattr(transport, "name", type(transport).__name__))
    report = Ep0ProbeReport(
        transport=transport_name,
        vendor_probe_enabled=vendor_probe,
    )

    for entity in parsed.entities:
        if_num = _resolve_if_num(entity, parsed)
        if entity.uac_version == "1.0":
            _probe_uac1_entity(transport, entity, if_num, report, vendor_probe)
        elif entity.uac_version == "2.0":
            _probe_uac2_entity(transport, entity, if_num, report, vendor_probe)

    if vendor_probe:
        _probe_hid_and_dfu(transport, parsed, report)

    return report
