from __future__ import annotations

from typing import Optional

from usb_audio_probe.models import (
    ArchitectureSummary,
    AudioEndpoint,
    AudioInterface,
    ChipsetGuess,
    DeviceInfo,
    DsdCapability,
    ParsedDescriptors,
    TopologyEntity,
)

_CHIPSET_VID_MAP: dict[int, tuple[str, str]] = {
    0x20B1: ("XMOS", "XMOS Ltd. (often paired with Thesycon USB Audio 2.0 firmware)"),
    0x0D8C: ("C-Media", "C-Media Electronics, Inc."),
    0x2FC6: ("Comtrue", "Comtrue Inc."),
    0x262A: ("Savitech", "Savitech Corp. (Bravo)"),
    0x0BDA: ("Realtek", "Realtek Semiconductor Corp."),
    0x0572: ("Conexant/Synaptics", "Conexant Systems, Inc."),
    0x06CB: ("Conexant/Synaptics", "Synaptics, Inc. (Conexant audio)"),
}

_CHIPSET_STRING_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("XMOS", ("xmos", "thesycon")),
    ("C-Media", ("c-media", "cmedia", "cm66", "cm65")),
    ("Comtrue", ("comtrue", "ct76")),
    ("Savitech", ("savitech", "bravo")),
    ("Realtek", ("realtek", "alc")),
    ("Conexant/Synaptics", ("conexant", "synaptics", "cx20")),
)


def _uac_prefix(uac_version: str) -> str:
    if uac_version == "2.0":
        return "UAC2"
    if uac_version == "1.0":
        return "UAC1"
    if uac_version == "3.0":
        return "UAC3"
    return "UAC"


def _speed_label(speed: str) -> str:
    norm = (speed or "").strip().lower()
    if norm in ("highspeed", "high-speed", "high", "hs"):
        return "High-Speed"
    if norm in ("fullspeed", "full-speed", "full", "fs"):
        return "Full-Speed"
    if norm in ("superspeedplus", "superspeed+", "ssp"):
        return "SuperSpeed+"
    if norm in ("superspeed", "super-speed", "ss"):
        return "SuperSpeed"
    if norm in ("lowspeed", "low-speed", "low", "ls"):
        return "Low-Speed"
    return "Unknown-Speed"


def _is_hs_or_faster(speed: str) -> bool:
    return _speed_label(speed) in ("High-Speed", "SuperSpeed", "SuperSpeed+")


def _active_streaming_interfaces(parsed: ParsedDescriptors) -> list[AudioInterface]:
    return [
        iface
        for iface in parsed.audio_interfaces
        if iface.subclass == 0x02 and (iface.alt_setting > 0 or bool(iface.endpoints))
    ]


def _iface_direction(iface: AudioInterface) -> str:
    if iface.direction in ("out", "in"):
        return iface.direction
    for ep in iface.endpoints:
        if not ep.is_feedback and ep.direction in ("out", "in"):
            return ep.direction
    return ""


def _data_endpoints(iface: AudioInterface, direction: Optional[str] = None) -> list[AudioEndpoint]:
    eps = [
        ep
        for ep in iface.endpoints
        if ep.transfer_type == "isoch"
        and not ep.is_feedback
        and ep.usage_type != "feedback"
    ]
    if direction is not None:
        eps = [ep for ep in eps if ep.direction == direction]
    return eps


def _feedback_endpoints(iface: AudioInterface) -> list[AudioEndpoint]:
    return [
        ep
        for ep in iface.endpoints
        if ep.transfer_type == "isoch"
        and (ep.is_feedback or ep.usage_type == "feedback")
    ]


def _classify_streaming_architecture(
    device: DeviceInfo,
    parsed: ParsedDescriptors,
    active_streams: list[AudioInterface],
) -> tuple[str, bool, bool]:
    prefix = _uac_prefix(parsed.uac_version)
    speed_lbl = _speed_label(device.speed)

    out_ifaces = [iface for iface in active_streams if _iface_direction(iface) == "out"]
    in_ifaces = [iface for iface in active_streams if _iface_direction(iface) == "in"]

    out_eps = [ep for iface in out_ifaces for ep in _data_endpoints(iface, "out")]
    in_eps = [ep for iface in in_ifaces for ep in _data_endpoints(iface, "in")]

    has_explicit_fb = any(bool(_feedback_endpoints(iface)) for iface in out_ifaces)
    has_implicit_fb_attr = any(ep.usage_type == "implicit_feedback" for ep in in_eps)
    in_ep_addrs = {ep.address for ep in in_eps}
    has_synch_to_in_data = any(ep.synch_address in in_ep_addrs for ep in out_eps if ep.synch_address)
    has_implicit_fb = has_implicit_fb_attr or has_synch_to_in_data or (
        any(ep.sync_type == "async" for ep in out_eps)
        and not has_explicit_fb
        and bool(in_eps)
    )

    if out_eps:
        out_syncs = {ep.sync_type for ep in out_eps if ep.sync_type}
        if "async" in out_syncs:
            if has_explicit_fb:
                mode = "Async-OUT (Explicit Feedback)"
            elif has_implicit_fb:
                mode = "Async-OUT (Implicit Feedback)"
            else:
                mode = "Async-OUT (No Feedback Endpoint)"
        elif "sync" in out_syncs:
            mode = "Sync-OUT"
        elif "adaptive" in out_syncs:
            mode = "Adaptive-OUT"
        else:
            mode = "No-Sync-OUT"
    elif in_eps:
        in_syncs = {ep.sync_type for ep in in_eps if ep.sync_type}
        if "async" in in_syncs:
            mode = "Async-IN"
        elif "sync" in in_syncs:
            mode = "Sync-IN"
        elif "adaptive" in in_syncs:
            mode = "Adaptive-IN"
        else:
            mode = "Capture-Only"
    else:
        mode = "(No Streaming Endpoints)"

    return f"{prefix} {speed_lbl} {mode}", has_explicit_fb, has_implicit_fb


def _dsd_rate_label_from_bitclock(bit_clock_hz: int) -> Optional[str]:
    if bit_clock_hz <= 0:
        return None
    if bit_clock_hz >= 22_579_200:
        return "DSD512"
    if bit_clock_hz >= 11_289_600:
        return "DSD256"
    if bit_clock_hz >= 5_644_800:
        return "DSD128"
    if bit_clock_hz >= 2_822_400:
        return "DSD64"
    return None


def _dop_rate_label_from_pcm_rate(pcm_rate_hz: int) -> Optional[str]:
    if pcm_rate_hz >= 705_600:
        return "DSD256"
    if pcm_rate_hz >= 352_800:
        return "DSD128"
    if pcm_rate_hz >= 176_400:
        return "DSD64"
    return None


def _detect_dsd_capabilities(
    device: DeviceInfo,
    parsed: ParsedDescriptors,
    active_streams: list[AudioInterface],
) -> tuple[list[DsdCapability], list[str]]:
    caps: list[DsdCapability] = []
    notes: list[str] = []

    pcm_24_ifaces: set[int] = set()
    raw_dsd_ifaces: set[int] = set()
    for iface in active_streams:
        if iface.formats_bm is not None and (iface.formats_bm & 0x80000000):
            raw_dsd_ifaces.add(iface.if_num)
        if iface.bit_resolution >= 24 and (
            (iface.formats_bm is not None and (iface.formats_bm & 0x00000001))
            or iface.format_tag == 0x0001
        ):
            pcm_24_ifaces.add(iface.if_num)

    for iface in active_streams:
        explicit_rates = list(iface.sample_rates)
        if iface.continuous_rate_max:
            explicit_rates.append(iface.continuous_rate_max)
        max_iface_rate = max(explicit_rates) if explicit_rates else 0

        is_raw_data = bool(iface.formats_bm is not None and (iface.formats_bm & 0x80000000))
        is_non_pcm_32_raw = bool(
            parsed.uac_version == "2.0"
            and iface.formats_bm is not None
            and (iface.formats_bm & 0x00000001) == 0
            and not is_raw_data
            and iface.subslot_size == 4
            and iface.bit_resolution in (32, 1)
        )

        if is_raw_data or is_non_pcm_32_raw:
            max_dsd_rate = (
                _dsd_rate_label_from_bitclock(max_iface_rate * iface.bit_resolution)
                if max_iface_rate > 0 and iface.bit_resolution > 0
                else None
            )
            reason = (
                "UAC2 RAW_DATA (bmFormats=0x80000000)"
                if is_raw_data
                else f"Secondary 4B/{iface.bit_resolution}-bit non-PCM raw alt-setting"
            )
            caps.append(
                DsdCapability(
                    mode="native",
                    if_num=iface.if_num,
                    alt_setting=iface.alt_setting,
                    max_dsd_rate=max_dsd_rate,
                    notes=f"{reason}, {iface.channels}ch, subslot={iface.subslot_size}B, bit_res={iface.bit_resolution}",
                )
            )
            continue

        is_pcm = (
            (iface.formats_bm is not None and bool(iface.formats_bm & 0x00000001))
            or iface.format_tag == 0x0001
        )
        if is_pcm and iface.subslot_size == 4 and iface.bit_resolution == 32:
            if (
                iface.if_num in pcm_24_ifaces
                and iface.if_num not in raw_dsd_ifaces
                and (device.vid == 0x20B1 or bool(parsed.dfu_interfaces))
            ):
                notes.append(
                    f"IF {iface.if_num} Alt {iface.alt_setting} declares 4B/32-bit PCM alongside 24-bit PCM "
                    f"(secondary 32-bit alt-setting may carry vendor-specific Native DSD on XMOS/Thesycon)"
                )

        if is_pcm and iface.bit_resolution >= 24:
            direction = _iface_direction(iface) or "unknown"
            if max_iface_rate > 0:
                dop_rate = _dop_rate_label_from_pcm_rate(max_iface_rate)
                if dop_rate is not None:
                    caps.append(
                        DsdCapability(
                            mode="dop",
                            if_num=iface.if_num,
                            alt_setting=iface.alt_setting,
                            max_dsd_rate=dop_rate,
                            notes=(
                                f"{iface.bit_resolution}-bit PCM ({direction}) at {max_iface_rate} Hz "
                                f"supports DoP up to {dop_rate}"
                            ),
                        )
                    )
            elif parsed.uac_version == "2.0" and _is_hs_or_faster(device.speed):
                caps.append(
                    DsdCapability(
                        mode="dop",
                        if_num=iface.if_num,
                        alt_setting=iface.alt_setting,
                        max_dsd_rate=None,
                        notes=(
                            f"{iface.bit_resolution}-bit PCM ({direction}) on {_speed_label(device.speed)} UAC2; "
                            "DoP eligible if ClockSource supports >=176.4 kHz"
                        ),
                    )
                )

    return caps, notes


def _fingerprint_chipset(
    device: DeviceInfo,
    parsed: ParsedDescriptors,
    strings: dict[int, str],
    has_explicit_fb: bool,
    has_native_dsd: bool,
) -> list[ChipsetGuess]:
    text_sources: list[str] = []
    if device.manufacturer:
        text_sources.append(f"manufacturer={device.manufacturer!r}")
    if device.product:
        text_sources.append(f"product={device.product!r}")
    for idx, val in sorted(strings.items()):
        if val:
            text_sources.append(f"str[{idx}]={val!r}")
    combined_text = " ".join(text_sources).lower()

    has_dfu = bool(parsed.dfu_interfaces)
    has_hid = bool(parsed.hid_interfaces)
    has_mixer = any(e.kind == "MixerUnit" for e in parsed.entities)
    has_xu = any(e.kind == "ExtensionUnit" for e in parsed.entities)
    has_sync_out = any(
        ep.direction == "out" and ep.sync_type == "sync"
        for iface in parsed.audio_interfaces
        if iface.subclass == 0x02
        for ep in iface.endpoints
    )

    guesses: list[ChipsetGuess] = []
    vid_entry = _CHIPSET_VID_MAP.get(device.vid)

    if vid_entry is not None:
        family, vendor_desc = vid_entry
        reasons = [f"Heuristic VID match: 0x{device.vid:04X} -> {vendor_desc}"]
        corroborations = 0

        if family == "XMOS":
            if has_dfu:
                reasons.append("Heuristic descriptor clue: DFU interface (0xFE/0x01) present")
                corroborations += 1
            if has_native_dsd:
                reasons.append("Heuristic descriptor clue: 32-bit RAW_DATA Native DSD alt-setting present")
                corroborations += 1
            if has_explicit_fb:
                reasons.append("Heuristic descriptor clue: Async OUT with explicit feedback endpoint")
                corroborations += 1
            if has_xu:
                reasons.append("Heuristic descriptor clue: UAC2 Extension Unit present")
                corroborations += 1
        elif family == "C-Media":
            if has_sync_out:
                reasons.append("Heuristic descriptor clue: Synchronous Isoch OUT without feedback endpoint")
                corroborations += 1
            if has_mixer:
                reasons.append("Heuristic descriptor clue: Hardware MixerUnit present")
                corroborations += 1
            if has_hid:
                reasons.append("Heuristic descriptor clue: HID sidechannel interface present")
                corroborations += 1

        for kw_family, keywords in _CHIPSET_STRING_KEYWORDS:
            if kw_family == family and any(kw in combined_text for kw in keywords):
                reasons.append(f"Heuristic string match for {family} in USB strings")
                corroborations += 1
                break

        confidence = "high" if corroborations >= 1 else "medium"
        guesses.append(ChipsetGuess(family=family, confidence=confidence, reasons=reasons))
        return guesses

    # No direct VID match: try string heuristics first
    for kw_family, keywords in _CHIPSET_STRING_KEYWORDS:
        matched_kws = [kw for kw in keywords if kw in combined_text]
        if matched_kws:
            reasons = [
                f"Heuristic string match ({', '.join(matched_kws)}) with unmapped VID 0x{device.vid:04X}"
            ]
            if kw_family == "XMOS" and (has_dfu or has_native_dsd or has_explicit_fb):
                reasons.append("Corroborated by XMOS-style DFU/RAW_DATA/Async-Feedback descriptors")
                conf = "medium"
            else:
                conf = "low"
            guesses.append(ChipsetGuess(family=kw_family, confidence=conf, reasons=reasons))

    if guesses:
        return guesses

    # Structural XMOS/Thesycon fallback heuristic when OEM uses custom VID
    if has_dfu and has_native_dsd and has_explicit_fb:
        return [
            ChipsetGuess(
                family="XMOS",
                confidence="low",
                reasons=[
                    f"Heuristic descriptor pattern match (unmapped VID 0x{device.vid:04X}): "
                    "DFU interface + 32-bit RAW_DATA DSD alt + Async-OUT Explicit Feedback "
                    "(typical of OEM-rebranded XMOS/Thesycon firmware)"
                ],
            )
        ]

    return [
        ChipsetGuess(
            family="Unknown",
            confidence="low",
            reasons=[
                f"Heuristic: unmapped USB VID 0x{device.vid:04X} (PID 0x{device.pid:04X}) "
                "and no matching chipset strings or signature descriptor patterns"
            ],
        )
    ]


def _format_entity_feature(ent: TopologyEntity) -> Optional[str]:
    srcs = ", ".join(f"0x{s:02X}" for s in ent.source_ids)
    name_note = f" '{ent.name}'" if ent.name else ""

    if ent.kind == "MixerUnit":
        ch_note = f", {ent.channels}ch" if ent.channels else ""
        role_note = "monitor/hardware mixer" if len(ent.source_ids) >= 2 else "hardware mixer"
        return f"Mixer Unit 0x{ent.unit_id:02X}{name_note} ({role_note}, sources=[{srcs}]{ch_note})"

    if ent.kind == "ExtensionUnit":
        ext_code = ent.extra.get("extension_code")
        code_txt = f"code=0x{ext_code:04X}, " if isinstance(ext_code, int) else ""
        return f"Extension Unit 0x{ent.unit_id:02X}{name_note} ({code_txt}sources=[{srcs}])"

    if ent.kind == "ProcessingUnit":
        proc_type = ent.extra.get("process_type")
        type_txt = f"type=0x{proc_type:04X}, " if isinstance(proc_type, int) else ""
        return f"Processing Unit 0x{ent.unit_id:02X}{name_note} ({type_txt}sources=[{srcs}])"

    if ent.kind == "EffectUnit":
        eff_type = ent.extra.get("effect_type")
        type_txt = f"type=0x{eff_type:04X}, " if isinstance(eff_type, int) else ""
        return f"Effect Unit 0x{ent.unit_id:02X}{name_note} ({type_txt}sources=[{srcs}])"

    if ent.kind == "SelectorUnit":
        return f"Selector Unit 0x{ent.unit_id:02X}{name_note} (sources=[{srcs}])"

    if ent.kind == "SampleRateConverter":
        clk_in = ent.extra.get("clock_in_id")
        clk_out = ent.extra.get("clock_out_id")
        return (
            f"Sample Rate Converter 0x{ent.unit_id:02X}{name_note} "
            f"(sources=[{srcs}], clock_in=0x{clk_in or 0:02X}, clock_out=0x{clk_out or 0:02X})"
        )

    return None


def _discover_hidden_features(parsed: ParsedDescriptors) -> list[str]:
    features: list[str] = []

    for ent in parsed.entities:
        desc = _format_entity_feature(ent)
        if desc:
            features.append(desc)

    for dfu in parsed.dfu_interfaces:
        if_num = dfu.get("if_num")
        proto = dfu.get("protocol", 0)
        mode = "Runtime" if proto == 1 else "DFU Mode" if proto == 2 else f"protocol=0x{proto:02X}"
        func = dfu.get("dfu_functional")
        extra = ""
        if isinstance(func, dict) and "transfer_size" in func:
            extra = f", transfer_size={func['transfer_size']}B"
        features.append(f"DFU interface IF {if_num} ({mode}{extra})")

    for midi in parsed.midi_interfaces:
        if_num = midi.get("if_num")
        eps = ", ".join(f"0x{ep:02X}" for ep in midi.get("endpoints", []))
        ep_txt = f", endpoints=[{eps}]" if eps else ""
        features.append(f"MIDI Streaming interface IF {if_num}{ep_txt}")

    for vend in parsed.vendor_interfaces:
        if_num = vend.get("if_num")
        features.append(
            f"Vendor-specific interface IF {if_num} "
            f"(subclass=0x{vend.get('subclass', 0):02X}, protocol=0x{vend.get('protocol', 0):02X})"
        )

    for hid in parsed.hid_interfaces:
        caps = hid.parsed_caps or {}
        vendor_pages: list[int] = list(caps.get("vendor_usage_pages") or [])
        single_up = caps.get("usage_page")
        if isinstance(single_up, int) and 0xFF00 <= single_up <= 0xFFFF and single_up not in vendor_pages:
            vendor_pages.append(single_up)
        feature_ids: list[int] = list(caps.get("feature_report_ids") or [])
        feature_bytes: dict[int, int] = dict(caps.get("feature_report_bytes") or {})

        details: list[str] = []
        if vendor_pages:
            pages_txt = ", ".join(f"0x{p:04X}" for p in sorted(set(vendor_pages)))
            details.append(f"vendor usage page(s) {pages_txt}")
        if feature_ids:
            rep_parts = [
                f"ID {rid} ({feature_bytes[rid]}B)" if rid in feature_bytes else f"ID {rid}"
                for rid in feature_ids
            ]
            details.append(f"Feature report(s): {', '.join(rep_parts)}")
        if hid.endpoints:
            eps = ", ".join(f"0x{ep.address:02X}" for ep in hid.endpoints)
            details.append(f"endpoints=[{eps}]")

        tag = "vendor HID sidechannel" if (vendor_pages or feature_ids) else "HID sidechannel"
        detail_txt = f" ({'; '.join(details)})" if details else ""
        features.append(f"HID interface IF {hid.if_num} — {tag}{detail_txt}")

    return features


def _collect_quirks(
    device: DeviceInfo,
    parsed: ParsedDescriptors,
    active_streams: list[AudioInterface],
    dsd_notes: list[str],
    has_explicit_fb: bool,
) -> list[str]:
    quirks: list[str] = []

    out_ifaces = [iface for iface in active_streams if _iface_direction(iface) == "out"]
    in_ifaces = [iface for iface in active_streams if _iface_direction(iface) == "in"]

    if out_ifaces:
        max_out_ch = max(iface.channels for iface in out_ifaces)
        out_pkts = [ep.max_packet_size for iface in out_ifaces for ep in _data_endpoints(iface, "out")]
        max_out_pkt = max(out_pkts) if out_pkts else 0
        quirks.append(f"Playback (OUT): max {max_out_ch}ch, max wMaxPacketSize={max_out_pkt}B")

    if in_ifaces:
        max_in_ch = max(iface.channels for iface in in_ifaces)
        in_pkts = [ep.max_packet_size for iface in in_ifaces for ep in _data_endpoints(iface, "in")]
        max_in_pkt = max(in_pkts) if in_pkts else 0
        quirks.append(f"Capture (IN): max {max_in_ch}ch, max wMaxPacketSize={max_in_pkt}B")

    out_syncs = {ep.sync_type for iface in out_ifaces for ep in _data_endpoints(iface, "out") if ep.sync_type}
    in_syncs = {ep.sync_type for iface in in_ifaces for ep in _data_endpoints(iface, "in") if ep.sync_type}

    if "sync" in out_syncs and not has_explicit_fb:
        quirks.append(
            "Playback uses Synchronous Isoch OUT without a feedback endpoint; "
            "host must pace audio frames to USB SOF/microframe cadence"
        )

    if out_syncs and in_syncs and out_syncs != in_syncs:
        quirks.append(
            f"Asymmetric full-duplex sync: Playback={sorted(out_syncs)} vs Capture={sorted(in_syncs)}"
        )

    fb_eps = [ep for iface in out_ifaces for ep in _feedback_endpoints(iface)]
    if fb_eps:
        seen_fb: set[tuple[int, int, int]] = set()
        fb_parts: list[str] = []
        for ep in fb_eps:
            key = (ep.address, ep.max_packet_size, ep.interval)
            if key not in seen_fb:
                seen_fb.add(key)
                fb_parts.append(
                    f"0x{ep.address:02X} (wMaxPacketSize={ep.max_packet_size}B, bInterval={ep.interval})"
                )
        quirks.append(f"Explicit feedback endpoint(s): {', '.join(fb_parts)}")
        if _is_hs_or_faster(device.speed) and any(ep.max_packet_size == 3 for ep in fb_eps):
            quirks.append(
                "High-Speed feedback endpoint has wMaxPacketSize=3B (likely 10.14 firmware quirk instead of 4-byte 16.16)"
            )

    clocks = [e for e in parsed.entities if e.kind == "ClockSource"]
    selectors = [e for e in parsed.entities if e.kind == "ClockSelector"]
    if len(clocks) > 1 and not selectors:
        ids = ", ".join(f"0x{c.unit_id:02X}" for c in clocks)
        quirks.append(f"Multiple independent ClockSource entities ({ids}) without a ClockSelector")
    elif selectors:
        sel_txt = ", ".join(f"0x{s.unit_id:02X}" for s in selectors)
        quirks.append(f"Switchable clock domain via ClockSelector ({sel_txt})")

    packed_24 = [
        f"IF {iface.if_num} Alt {iface.alt_setting}"
        for iface in active_streams
        if iface.subslot_size == 3 and iface.bit_resolution == 24
    ]
    if packed_24:
        quirks.append(f"24-bit packed 3-byte subslot format on {', '.join(packed_24)}")

    all_stream_if_nums = {iface.if_num for iface in parsed.audio_interfaces if iface.subclass == 0x02}
    alt0_if_nums = {
        iface.if_num
        for iface in parsed.audio_interfaces
        if iface.subclass == 0x02 and iface.alt_setting == 0
    }
    missing_alt0 = sorted(all_stream_if_nums - alt0_if_nums)
    if missing_alt0:
        quirks.append(
            f"Streaming interface(s) missing zero-bandwidth Alt 0: {', '.join(f'IF {n}' for n in missing_alt0)}"
        )

    quirks.extend(dsd_notes)

    if parsed.unknown_descriptors:
        quirks.append(
            f"{len(parsed.unknown_descriptors)} unrecognized/vendor descriptor block(s) preserved in raw hex"
        )
    if parsed.parse_warnings:
        quirks.append(f"{len(parsed.parse_warnings)} descriptor parse warning(s) recorded")

    return quirks


def analyze_architecture(
    device: DeviceInfo,
    parsed: ParsedDescriptors,
    strings: dict[int, str] | None = None,
) -> ArchitectureSummary:
    """Classify USB audio streaming architecture, chipset heuristics, DSD/DoP, and hidden features."""
    merged_strings: dict[int, str] = dict(parsed.strings)
    if strings:
        merged_strings.update(strings)

    active_streams = _active_streaming_interfaces(parsed)
    streaming_arch, has_explicit_fb, _ = _classify_streaming_architecture(
        device, parsed, active_streams
    )

    out_channels = [
        iface.channels
        for iface in active_streams
        if _iface_direction(iface) == "out" and iface.channels > 0
    ]
    in_channels = [
        iface.channels
        for iface in active_streams
        if _iface_direction(iface) == "in" and iface.channels > 0
    ]

    playback_channels = max(out_channels) if out_channels else 0
    capture_channels = max(in_channels) if in_channels else 0

    all_rates: list[int] = []
    for iface in active_streams:
        all_rates.extend(iface.sample_rates)
        if iface.continuous_rate_max:
            all_rates.append(iface.continuous_rate_max)
    max_sample_rate_hz = max(all_rates) if all_rates else 0

    bit_depths = [iface.bit_resolution for iface in active_streams if iface.bit_resolution > 0]
    max_bit_depth = max(bit_depths) if bit_depths else 0

    dsd_caps, dsd_notes = _detect_dsd_capabilities(device, parsed, active_streams)
    has_native_dsd = any(cap.mode == "native" for cap in dsd_caps)

    chipset_guesses = _fingerprint_chipset(
        device, parsed, merged_strings, has_explicit_fb, has_native_dsd
    )
    hidden_features = _discover_hidden_features(parsed)
    quirks = _collect_quirks(device, parsed, active_streams, dsd_notes, has_explicit_fb)

    return ArchitectureSummary(
        uac_version=parsed.uac_version,
        streaming_architecture=streaming_arch,
        playback_channels=playback_channels,
        capture_channels=capture_channels,
        max_sample_rate_hz=max_sample_rate_hz,
        max_bit_depth=max_bit_depth,
        chipset_guesses=chipset_guesses,
        dsd_capabilities=dsd_caps,
        hidden_features=hidden_features,
        quirks=quirks,
    )
