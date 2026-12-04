from __future__ import annotations

import struct
from typing import Any, Optional, Protocol, runtime_checkable

from usb_audio_probe.backends.base import UsbTransportError
from usb_audio_probe.models import (
    ArchitectureSummary,
    AudioEndpoint,
    AudioInterface,
    FeedbackStats,
    IsochProbeReport,
    IsochStreamResult,
    ParsedDescriptors,
    TopologyEntity,
)
from usb_audio_probe.probers.ep0 import (
    BM_REQ_CLASS_IF_IN,
    CS_CLOCK_VALID_CONTROL,
    CS_SAM_FREQ_CONTROL,
    CX_CLOCK_SELECTOR_CONTROL,
    UAC2_REQ_CUR,
    UAC2_REQ_RANGE,
    decode_uac2_u32_range,
)

# Active SET allowlist constants
BM_REQ_CLASS_IF_OUT = 0x21
BM_REQ_CLASS_EP_OUT = 0x22
UAC_REQ_SET_CUR = 0x01
EP_SAMPLING_FREQ_CONTROL = 0x01

DEFAULT_EP0_TIMEOUT_MS = 1000
DEFAULT_ISOCH_DRAIN_TIMEOUT_MS = 2000


def validate_allowed_control_out(
    bm_request_type: int,
    b_request: int,
    w_value: int,
    w_index: int,
    data: bytes,
) -> None:
    """Enforce the active SET allowlist (UAC clock SET_CUR & CX_CLOCK_SELECTOR_CONTROL)."""
    cs = (w_value >> 8) & 0xFF
    if bm_request_type == BM_REQ_CLASS_IF_OUT and b_request == UAC_REQ_SET_CUR:
        # UAC 2.0 CS_SAM_FREQ_CONTROL (4 bytes) or CX_CLOCK_SELECTOR_CONTROL (1 byte)
        if cs == CS_SAM_FREQ_CONTROL and len(data) == 4:
            return
        if cs == CX_CLOCK_SELECTOR_CONTROL and len(data) == 1:
            return
    if bm_request_type == BM_REQ_CLASS_EP_OUT and b_request == UAC_REQ_SET_CUR:
        # UAC 1.0 Endpoint SAMPLING_FREQ_CONTROL (3 bytes)
        if cs == EP_SAMPLING_FREQ_CONTROL and len(data) == 3:
            return
    raise ValueError(
        "Refusing non-allowlisted control OUT transfer: "
        f"bmRequestType=0x{bm_request_type:02X}, bRequest=0x{b_request:02X}, "
        f"wValue=0x{w_value:04X}, wIndex=0x{w_index:04X}, len={len(data)}"
    )


@runtime_checkable
class IsochSession(Protocol):
    """Abstraction over live USB operations required for active isochronous probing."""

    def set_interface(self, if_num: int, alt: int) -> None: ...

    def control_in(
        self,
        bm_request_type: int,
        b_request: int,
        w_value: int,
        w_index: int,
        length: int,
        timeout_ms: int = DEFAULT_EP0_TIMEOUT_MS,
    ) -> bytes: ...

    def control_out_allowed(
        self,
        bm_request_type: int,
        b_request: int,
        w_value: int,
        w_index: int,
        data: bytes,
        timeout_ms: int = DEFAULT_EP0_TIMEOUT_MS,
    ) -> int: ...

    def stream_isoch(
        self,
        out_ep: Optional[int],
        out_payload_byte: Optional[int],
        out_mps: int,
        in_ep: Optional[int],
        in_mps: int,
        fb_ep: Optional[int],
        fb_mps: int,
        sample_rate: int,
        frame_bytes: int,
        uframes_per_sec: int,
        duration_s: float,
        in_frame_bytes: Optional[int] = None,
    ) -> dict[str, Any]: ...


def _is_high_speed(speed: str) -> bool:
    norm = (speed or "").strip().lower()
    return norm in (
        "highspeed",
        "high-speed",
        "high",
        "hs",
        "superspeed",
        "super-speed",
        "ss",
        "superspeedplus",
        "superspeed+",
        "ssp",
    )


def select_silence_byte(
    iface: AudioInterface, dsd_alts: set[tuple[int, int]]
) -> int | None:
    """Return safe silence payload byte for OUT streaming:
    - Format Type II / III -> None (skip OUT streaming by default)
    - Suspected Native DSD / RAW_DATA -> 0x69 (NEVER 0x00!)
    - PCM -> 0x00
    """
    if iface.format_type in (2, 3):
        return None
    if (iface.if_num, iface.alt_setting) in dsd_alts:
        return 0x69
    if iface.formats_bm is not None and bool(iface.formats_bm & 0x80000000):
        return 0x69
    return 0x00


def decode_feedback_packet(
    raw: bytes, speed: str
) -> tuple[float, str, str | None]:
    """Decode USB Audio explicit feedback packet (3-byte 10.14 or 4-byte 16.16 LE)."""
    if len(raw) < 3:
        raise ValueError(f"Feedback packet too short ({len(raw)} bytes; expected 3 or 4)")

    is_hs = _is_high_speed(speed)
    uframes_per_sec = 8000.0 if is_hs else 1000.0

    if len(raw) >= 4:
        val = int.from_bytes(raw[:4], "little")
        effective_hz = (val / 65536.0) * uframes_per_sec
        return effective_hz, "16.16", None

    # 3-byte 10.14 fixed-point
    val = int.from_bytes(raw[:3], "little")
    effective_hz = (val / 16384.0) * uframes_per_sec
    quirk_note: Optional[str] = None
    if is_hs:
        quirk_note = (
            "High-Speed feedback endpoint returned 3-byte 10.14 packet "
            "instead of standard 4-byte 16.16"
        )
    return effective_hz, "10.14", quirk_note


class CadenceAccumulator:
    """Exact integer microframe/frame cadence accumulator (zero float drift)."""

    def __init__(self, sample_rate: int, uframes_per_sec: int) -> None:
        if sample_rate < 0:
            raise ValueError(f"sample_rate must be non-negative, got {sample_rate}")
        if uframes_per_sec <= 0:
            raise ValueError(f"uframes_per_sec must be positive, got {uframes_per_sec}")
        self.sample_rate = int(sample_rate)
        self.uframes_per_sec = int(uframes_per_sec)
        self._base = self.sample_rate // self.uframes_per_sec
        self._rem_step = self.sample_rate % self.uframes_per_sec
        self._acc = 0

    def next_frames(self) -> int:
        frames = self._base
        self._acc += self._rem_step
        if self._acc >= self.uframes_per_sec:
            self._acc -= self.uframes_per_sec
            frames += 1
        return frames


def compute_drift_ppm(actual_hz: float, nominal_hz: float) -> float:
    """Compute clock drift in parts-per-million relative to nominal_hz."""
    if nominal_hz <= 0:
        raise ValueError(f"nominal_hz must be positive, got {nominal_hz}")
    return ((actual_hz - nominal_hz) / nominal_hz) * 1_000_000.0


def _resolve_ac_if(entity: Optional[TopologyEntity], parsed: ParsedDescriptors) -> int:
    if entity is not None and entity.if_num is not None:
        return entity.if_num
    if parsed.ac_interfaces:
        return parsed.ac_interfaces[0]
    return 0


def _iface_direction(iface: AudioInterface) -> str:
    if iface.direction in ("out", "in"):
        return iface.direction
    for ep in iface.endpoints:
        if not ep.is_feedback and ep.direction in ("out", "in"):
            return ep.direction
    return ""


def _data_endpoint(iface: AudioInterface, direction: str) -> Optional[AudioEndpoint]:
    for ep in iface.endpoints:
        if (
            ep.transfer_type == "isoch"
            and not ep.is_feedback
            and ep.usage_type != "feedback"
            and ep.direction == direction
        ):
            return ep
    return None


def _feedback_endpoint(iface: AudioInterface) -> Optional[AudioEndpoint]:
    for ep in iface.endpoints:
        if ep.transfer_type == "isoch" and (
            ep.is_feedback or ep.usage_type == "feedback"
        ):
            return ep
    return None


def _build_feedback_stats(
    fb_ep: int, raw_packets: list[bytes], speed: str
) -> Optional[FeedbackStats]:
    if not raw_packets:
        return None
    hz_values: list[float] = []
    fmt = "unknown"
    pkt_bytes: Optional[int] = None
    quirks: list[str] = []
    raw_hex: list[str] = []

    for pkt in raw_packets:
        if len(pkt) < 3:
            continue
        raw_hex.append(pkt.hex())
        pkt_bytes = len(pkt)
        hz, fmt_tag, quirk = decode_feedback_packet(pkt, speed)
        hz_values.append(hz)
        fmt = fmt_tag
        if quirk and quirk not in quirks:
            quirks.append(quirk)

    if not hz_values:
        return None

    min_hz = min(hz_values)
    max_hz = max(hz_values)
    mean_hz = sum(hz_values) / len(hz_values)
    jitter_ppm = (
        ((max_hz - min_hz) / mean_hz) * 1_000_000.0 if mean_hz > 0 else 0.0
    )
    return FeedbackStats(
        ep_address=fb_ep,
        format=fmt,
        packet_bytes=pkt_bytes,
        samples=len(hz_values),
        min_hz=min_hz,
        max_hz=max_hz,
        mean_hz=mean_hz,
        jitter_ppm=jitter_ppm,
        raw_samples_hex=raw_hex[:16],
        quirks=quirks,
    )


def _query_clock_valid(
    session: IsochSession, cs_id: int, ac_if: int
) -> Optional[bool]:
    try:
        raw = session.control_in(
            BM_REQ_CLASS_IF_IN,
            UAC2_REQ_CUR,
            (CS_CLOCK_VALID_CONTROL << 8) | 0,
            (cs_id << 8) | (ac_if & 0xFF),
            1,
            timeout_ms=DEFAULT_EP0_TIMEOUT_MS,
        )
        return bool(raw[0]) if raw else None
    except UsbTransportError:
        return None


def _query_clock_rates_uac2(
    session: IsochSession, cs_id: int, ac_if: int
) -> list[int]:
    try:
        raw = session.control_in(
            BM_REQ_CLASS_IF_IN,
            UAC2_REQ_RANGE,
            (CS_SAM_FREQ_CONTROL << 8) | 0,
            (cs_id << 8) | (ac_if & 0xFF),
            256,
            timeout_ms=DEFAULT_EP0_TIMEOUT_MS,
        )
    except UsbTransportError:
        return []
    triplets = decode_uac2_u32_range(raw)
    rates: list[int] = []
    for item in triplets:
        r_min = item["min"]
        r_max = item["max"]
        if r_min > 0 and r_min not in rates:
            rates.append(r_min)
        if r_max > 0 and r_max not in rates:
            rates.append(r_max)
    return rates


def _resolve_active_clock_source(
    iface: AudioInterface,
    entities_by_id: dict[int, TopologyEntity],
    active_selector_pin: dict[int, int],
) -> Optional[TopologyEntity]:
    if iface.terminal_link is not None:
        term = entities_by_id.get(iface.terminal_link)
        if term is not None and term.clock_id is not None:
            clk = entities_by_id.get(term.clock_id)
            if clk is not None:
                if clk.kind == "ClockSource":
                    return clk
                if clk.kind == "ClockSelector":
                    pin = active_selector_pin.get(clk.unit_id, 1)
                    if 1 <= pin <= len(clk.source_ids):
                        src = entities_by_id.get(clk.source_ids[pin - 1])
                        if src is not None and src.kind == "ClockSource":
                            return src
    for ent in entities_by_id.values():
        if ent.kind == "ClockSource":
            return ent
    return None


def _set_sample_rate(
    session: IsochSession,
    parsed: ParsedDescriptors,
    cs_ent: Optional[TopologyEntity],
    ac_if: int,
    ep_address: int,
    rate: int,
) -> None:
    if parsed.uac_version == "2.0" and cs_ent is not None:
        w_val = (CS_SAM_FREQ_CONTROL << 8) | 0
        w_idx = (cs_ent.unit_id << 8) | (ac_if & 0xFF)
        rate_bytes = struct.pack("<I", rate)
        validate_allowed_control_out(
            BM_REQ_CLASS_IF_OUT,
            UAC_REQ_SET_CUR,
            w_val,
            w_idx,
            rate_bytes,
        )
        session.control_out_allowed(
            BM_REQ_CLASS_IF_OUT,
            UAC_REQ_SET_CUR,
            w_val,
            w_idx,
            rate_bytes,
            timeout_ms=DEFAULT_EP0_TIMEOUT_MS,
        )
    elif parsed.uac_version == "1.0":
        w_val = (EP_SAMPLING_FREQ_CONTROL << 8) | 0
        w_idx = ep_address
        rate_bytes = rate.to_bytes(3, "little")
        validate_allowed_control_out(
            BM_REQ_CLASS_EP_OUT,
            UAC_REQ_SET_CUR,
            w_val,
            w_idx,
            rate_bytes,
        )
        session.control_out_allowed(
            BM_REQ_CLASS_EP_OUT,
            UAC_REQ_SET_CUR,
            w_val,
            w_idx,
            rate_bytes,
            timeout_ms=DEFAULT_EP0_TIMEOUT_MS,
        )


def run_active_isoch_probe(
    session: IsochSession,
    parsed: ParsedDescriptors,
    summary: ArchitectureSummary,
    speed: str = "HighSpeed",
    rates: list[int] | None = None,
    drift_seconds: int = 10,
) -> IsochProbeReport:
    """Execute bounded active isochronous streaming probe with strict state restoration."""
    report = IsochProbeReport(executed=True)
    uframes_per_sec = 8000 if _is_high_speed(speed) else 1000

    entities_by_id: dict[int, TopologyEntity] = {
        e.unit_id: e for e in parsed.entities
    }
    dsd_alts: set[tuple[int, int]] = {
        (cap.if_num, cap.alt_setting)
        for cap in summary.dsd_capabilities
        if cap.mode == "native"
    }

    saved_selectors: list[tuple[int, int, int]] = []  # (cx_id, ac_if, orig_pin)
    saved_rates: dict[tuple[int, int], int] = {}      # (cs_id, ac_if) -> orig_rate
    touched_interfaces: set[int] = set()
    active_selector_pin: dict[int, int] = {}

    try:
        # 1. Inspect Clock Selectors (UAC 2.0) and switch off invalid external clocks
        if parsed.uac_version == "2.0":
            for ent in parsed.entities:
                if ent.kind != "ClockSelector" or not ent.source_ids:
                    continue
                ac_if = _resolve_ac_if(ent, parsed)
                w_index = (ent.unit_id << 8) | (ac_if & 0xFF)
                try:
                    cur_raw = session.control_in(
                        BM_REQ_CLASS_IF_IN,
                        UAC2_REQ_CUR,
                        (CX_CLOCK_SELECTOR_CONTROL << 8) | 0,
                        w_index,
                        1,
                        timeout_ms=DEFAULT_EP0_TIMEOUT_MS,
                    )
                except UsbTransportError as exc:
                    report.warnings.append(
                        f"CX 0x{ent.unit_id:02X} GET_CUR failed: {exc.code}"
                    )
                    continue
                if not cur_raw:
                    continue

                orig_pin = cur_raw[0]
                active_selector_pin[ent.unit_id] = orig_pin
                cur_cs_id = (
                    ent.source_ids[orig_pin - 1]
                    if 1 <= orig_pin <= len(ent.source_ids)
                    else None
                )

                cur_valid = (
                    _query_clock_valid(session, cur_cs_id, ac_if)
                    if cur_cs_id is not None
                    else False
                )
                if cur_valid is False:
                    target_pin: Optional[int] = None
                    target_cs_id: Optional[int] = None
                    # Prefer an internal clock source that reports valid (or any internal source)
                    for idx, src_id in enumerate(ent.source_ids, start=1):
                        if idx == orig_pin:
                            continue
                        src_ent = entities_by_id.get(src_id)
                        is_internal = bool(
                            src_ent is not None
                            and src_ent.clock_attributes is not None
                            and (src_ent.clock_attributes & 0x03) != 0
                        )
                        src_valid = _query_clock_valid(session, src_id, ac_if)
                        if is_internal and src_valid is not False:
                            target_pin = idx
                            target_cs_id = src_id
                            break
                        if target_pin is None and src_valid is True:
                            target_pin = idx
                            target_cs_id = src_id

                    if target_pin is not None and target_cs_id is not None:
                        saved_selectors.append((ent.unit_id, ac_if, orig_pin))
                        data = bytes([target_pin])
                        w_val = (CX_CLOCK_SELECTOR_CONTROL << 8) | 0
                        validate_allowed_control_out(
                            BM_REQ_CLASS_IF_OUT, UAC_REQ_SET_CUR, w_val, w_index, data
                        )
                        session.control_out_allowed(
                            BM_REQ_CLASS_IF_OUT,
                            UAC_REQ_SET_CUR,
                            w_val,
                            w_index,
                            data,
                            timeout_ms=DEFAULT_EP0_TIMEOUT_MS,
                        )
                        active_selector_pin[ent.unit_id] = target_pin
                        report.clock_switches.append(
                            f"CX 0x{ent.unit_id:02X}: switched pin {orig_pin} "
                            f"(CS 0x{cur_cs_id or 0:02X}, invalid) -> pin {target_pin} "
                            f"(CS 0x{target_cs_id:02X})"
                        )

        # 2. Walk active streaming alt-settings
        active_streams = [
            iface
            for iface in parsed.audio_interfaces
            if iface.subclass == 0x02 and iface.alt_setting > 0 and iface.endpoints
        ]

        primary_out_iface: Optional[AudioInterface] = None
        primary_in_iface: Optional[AudioInterface] = None

        for iface in active_streams:
            direction = _iface_direction(iface)
            if direction not in ("out", "in"):
                continue

            data_ep = _data_endpoint(iface, direction)
            if data_ep is None:
                continue
            fb_ep = _feedback_endpoint(iface) if direction == "out" else None

            if direction == "out":
                silence_byte = select_silence_byte(iface, dsd_alts)
                if silence_byte is None:
                    report.streams.append(
                        IsochStreamResult(
                            if_num=iface.if_num,
                            alt_setting=iface.alt_setting,
                            direction=direction,
                            sample_rate=0,
                            payload_mode="skipped_type2_type3",
                            status="skipped",
                            error="Format Type II/III OUT streaming skipped by default",
                        )
                    )
                    continue
                payload_mode = (
                    "dsd_silence_0x69" if silence_byte == 0x69 else "pcm_silence"
                )
                if primary_out_iface is None and silence_byte == 0x00:
                    primary_out_iface = iface
            else:
                silence_byte = None
                payload_mode = "capture"
                if primary_in_iface is None:
                    primary_in_iface = iface

            # Determine active ClockSource & rates
            cs_ent: Optional[TopologyEntity] = None
            ac_if = 0
            if parsed.uac_version == "2.0":
                cs_ent = _resolve_active_clock_source(
                    iface, entities_by_id, active_selector_pin
                )
                ac_if = _resolve_ac_if(cs_ent, parsed)
                if cs_ent is not None and (cs_ent.unit_id, ac_if) not in saved_rates:
                    try:
                        raw_rate = session.control_in(
                            BM_REQ_CLASS_IF_IN,
                            UAC2_REQ_CUR,
                            (CS_SAM_FREQ_CONTROL << 8) | 0,
                            (cs_ent.unit_id << 8) | (ac_if & 0xFF),
                            4,
                            timeout_ms=DEFAULT_EP0_TIMEOUT_MS,
                        )
                        if len(raw_rate) >= 4:
                            saved_rates[(cs_ent.unit_id, ac_if)] = struct.unpack_from(
                                "<I", raw_rate, 0
                            )[0]
                    except UsbTransportError as exc:
                        report.warnings.append(
                            f"CS 0x{cs_ent.unit_id:02X} initial rate snapshot failed: {exc.code}"
                        )

            if rates:
                target_rates = list(rates)
            elif parsed.uac_version == "2.0" and cs_ent is not None:
                queried = _query_clock_rates_uac2(session, cs_ent.unit_id, ac_if)
                target_rates = queried if queried else [48000]
            elif iface.sample_rates:
                target_rates = list(iface.sample_rates)
            else:
                target_rates = [48000]

            frame_bytes = max(1, iface.channels * max(1, iface.subslot_size))

            for rate in target_rates:
                # Set sample rate via allowlisted control OUT
                try:
                    _set_sample_rate(
                        session, parsed, cs_ent, ac_if, data_ep.address, rate
                    )

                    touched_interfaces.add(iface.if_num)
                    session.set_interface(iface.if_num, iface.alt_setting)

                    stats = session.stream_isoch(
                        out_ep=data_ep.address if direction == "out" else None,
                        out_payload_byte=silence_byte,
                        out_mps=data_ep.max_packet_size if direction == "out" else 0,
                        in_ep=data_ep.address if direction == "in" else None,
                        in_mps=data_ep.max_packet_size if direction == "in" else 0,
                        fb_ep=fb_ep.address if fb_ep is not None else None,
                        fb_mps=fb_ep.max_packet_size if fb_ep is not None else 0,
                        sample_rate=rate,
                        frame_bytes=frame_bytes,
                        uframes_per_sec=uframes_per_sec,
                        duration_s=1.0,
                        in_frame_bytes=frame_bytes if direction == "in" else None,
                    )
                except UsbTransportError as exc:
                    report.streams.append(
                        IsochStreamResult(
                            if_num=iface.if_num,
                            alt_setting=iface.alt_setting,
                            direction=direction,
                            sample_rate=rate,
                            payload_mode=payload_mode,
                            status="error",
                            error=exc.code,
                        )
                    )
                    continue

                fb_stats = None
                raw_fb = stats.get("feedback_packets") or []
                if fb_ep is not None and raw_fb:
                    fb_stats = _build_feedback_stats(fb_ep.address, raw_fb, speed)

                report.streams.append(
                    IsochStreamResult(
                        if_num=iface.if_num,
                        alt_setting=iface.alt_setting,
                        direction=direction,
                        sample_rate=rate,
                        payload_mode=payload_mode,
                        status="ok",
                        settle_ms=stats.get("settle_ms"),
                        packets_submitted=int(stats.get("packets_submitted", 0)),
                        packets_completed=int(stats.get("packets_completed", 0)),
                        zero_length_packets=int(stats.get("zero_length_packets", 0)),
                        non_zero_audio_packets=int(
                            stats.get("non_zero_audio_packets", 0)
                        ),
                        total_bytes=int(stats.get("total_bytes", 0)),
                        total_frames=int(stats.get("total_frames", 0)),
                        min_packet_bytes=stats.get("min_packet_bytes"),
                        max_packet_bytes=stats.get("max_packet_bytes"),
                        measured_rate_hz=stats.get("measured_rate_hz"),
                        feedback=fb_stats,
                    )
                )

                # Return interface to zero-bandwidth alt 0 between tests
                session.set_interface(iface.if_num, 0)

        # 3. Optional full-duplex drift measurement when both OUT and IN exist
        if (
            drift_seconds > 0
            and primary_out_iface is not None
            and primary_in_iface is not None
        ):
            out_ep_obj = _data_endpoint(primary_out_iface, "out")
            in_ep_obj = _data_endpoint(primary_in_iface, "in")
            fb_ep_obj = _feedback_endpoint(primary_out_iface)
            if out_ep_obj is not None and in_ep_obj is not None:
                fd_rate = rates[0] if rates else 48000
                fd_frame_bytes = max(
                    1,
                    primary_out_iface.channels
                    * max(1, primary_out_iface.subslot_size),
                )
                fd_in_frame_bytes = max(
                    1,
                    primary_in_iface.channels
                    * max(1, primary_in_iface.subslot_size),
                )
                try:
                    # Explicitly switch clocks to fd_rate before starting full-duplex drift run
                    if parsed.uac_version == "2.0":
                        out_cs = _resolve_active_clock_source(
                            primary_out_iface, entities_by_id, active_selector_pin
                        )
                        in_cs = _resolve_active_clock_source(
                            primary_in_iface, entities_by_id, active_selector_pin
                        )
                        if out_cs is not None:
                            _set_sample_rate(
                                session,
                                parsed,
                                out_cs,
                                _resolve_ac_if(out_cs, parsed),
                                out_ep_obj.address,
                                fd_rate,
                            )
                        if in_cs is not None and (
                            out_cs is None or in_cs.unit_id != out_cs.unit_id
                        ):
                            _set_sample_rate(
                                session,
                                parsed,
                                in_cs,
                                _resolve_ac_if(in_cs, parsed),
                                in_ep_obj.address,
                                fd_rate,
                            )
                    elif parsed.uac_version == "1.0":
                        _set_sample_rate(
                            session, parsed, None, 0, out_ep_obj.address, fd_rate
                        )
                        _set_sample_rate(
                            session, parsed, None, 0, in_ep_obj.address, fd_rate
                        )

                    touched_interfaces.add(primary_out_iface.if_num)
                    touched_interfaces.add(primary_in_iface.if_num)
                    session.set_interface(
                        primary_out_iface.if_num, primary_out_iface.alt_setting
                    )
                    session.set_interface(
                        primary_in_iface.if_num, primary_in_iface.alt_setting
                    )
                    fd_stats = session.stream_isoch(
                        out_ep=out_ep_obj.address,
                        out_payload_byte=0x00,
                        out_mps=out_ep_obj.max_packet_size,
                        in_ep=in_ep_obj.address,
                        in_mps=in_ep_obj.max_packet_size,
                        fb_ep=fb_ep_obj.address if fb_ep_obj is not None else None,
                        fb_mps=fb_ep_obj.max_packet_size if fb_ep_obj is not None else 0,
                        sample_rate=fd_rate,
                        frame_bytes=fd_frame_bytes,
                        uframes_per_sec=uframes_per_sec,
                        duration_s=float(drift_seconds),
                        in_frame_bytes=fd_in_frame_bytes,
                    )
                    report.full_duplex_rate_hz = fd_rate
                    report.full_duplex_duration_s = float(drift_seconds)
                    measured = fd_stats.get("measured_rate_hz")
                    if isinstance(measured, (int, float)) and measured > 0:
                        report.full_duplex_drift_ppm = compute_drift_ppm(
                            float(measured), float(fd_rate)
                        )
                except UsbTransportError as exc:
                    report.warnings.append(
                        f"Full-duplex drift run failed: {exc.code}"
                    )
                finally:
                    session.set_interface(primary_out_iface.if_num, 0)
                    session.set_interface(primary_in_iface.if_num, 0)
    finally:
        # Always restore alt-setting 0, original sample rates, and original Clock Selectors
        for if_num in sorted(touched_interfaces):
            try:
                session.set_interface(if_num, 0)
            except Exception as exc:  # noqa: BLE001
                report.warnings.append(
                    f"Failed to restore IF {if_num} to alt 0: {exc}"
                )

        for (cs_id, ac_if), orig_rate in saved_rates.items():
            try:
                w_val = (CS_SAM_FREQ_CONTROL << 8) | 0
                w_idx = (cs_id << 8) | (ac_if & 0xFF)
                data = struct.pack("<I", orig_rate)
                session.control_out_allowed(
                    BM_REQ_CLASS_IF_OUT,
                    UAC_REQ_SET_CUR,
                    w_val,
                    w_idx,
                    data,
                    timeout_ms=DEFAULT_EP0_TIMEOUT_MS,
                )
            except Exception as exc:  # noqa: BLE001
                report.warnings.append(
                    f"Failed to restore CS 0x{cs_id:02X} rate {orig_rate}: {exc}"
                )

        for cx_id, ac_if, orig_pin in reversed(saved_selectors):
            try:
                w_val = (CX_CLOCK_SELECTOR_CONTROL << 8) | 0
                w_idx = (cx_id << 8) | (ac_if & 0xFF)
                data = bytes([orig_pin])
                session.control_out_allowed(
                    BM_REQ_CLASS_IF_OUT,
                    UAC_REQ_SET_CUR,
                    w_val,
                    w_idx,
                    data,
                    timeout_ms=DEFAULT_EP0_TIMEOUT_MS,
                )
            except Exception as exc:  # noqa: BLE001
                report.warnings.append(
                    f"Failed to restore CX 0x{cx_id:02X} pin {orig_pin}: {exc}"
                )

    return report
