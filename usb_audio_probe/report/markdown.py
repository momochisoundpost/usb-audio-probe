from __future__ import annotations

import json
import re
from typing import Any, Optional

from usb_audio_probe.models import (
    AudioEndpoint,
    AudioInterface,
    Ep0ProbeReport,
    IsochProbeReport,
    OsStackReport,
    ParsedDescriptors,
    ProbeDossier,
    TopologyEntity,
)

_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _md_cell(value: Any) -> str:
    if value is None:
        return "Unavailable"
    text = str(value).replace("\r\n", " ").replace("\n", " ").replace("|", "\\|")
    return text if text else "Unavailable"


def _mermaid_label(text: str) -> str:
    cleaned = _HTML_TAG_RE.sub("", text)
    cleaned = cleaned.replace("\r\n", " ").replace("\n", " ").replace('"', "'")
    cleaned = cleaned.replace("<", "(").replace(">", ")").strip()
    return cleaned or "Node"


def _fmt_hex(value: Optional[int], width: int = 2) -> str:
    if value is None:
        return "Unavailable"
    return f"0x{value:0{width}X}"


def _fmt_opt_str(value: Optional[str], fallback: str = "Unavailable") -> str:
    if value is None or value == "":
        return fallback
    return value


def _fmt_rates(iface: AudioInterface) -> str:
    parts: list[str] = []
    if iface.sample_rates:
        parts.append(", ".join(f"{r} Hz" for r in iface.sample_rates))
    if iface.continuous_rate_min is not None or iface.continuous_rate_max is not None:
        lo = iface.continuous_rate_min if iface.continuous_rate_min is not None else "?"
        hi = iface.continuous_rate_max if iface.continuous_rate_max is not None else "?"
        parts.append(f"continuous {lo}..{hi} Hz")
    return "; ".join(parts) if parts else "Clock-driven / Unspecified"


def _fmt_endpoint_short(ep: AudioEndpoint) -> str:
    parts = [f"0x{ep.address:02X} ({ep.direction} {ep.transfer_type}"]
    if ep.sync_type:
        parts.append(f" {ep.sync_type}")
    if ep.usage_type:
        parts.append(f" {ep.usage_type}")
    parts.append(f", mps={ep.max_packet_size}B, bInt={ep.interval})")
    return "".join(parts)


def _render_section_1_summary(dossier: ProbeDossier) -> list[str]:
    lines = ["## 1. AI Driver-Builder Summary", ""]
    arch = dossier.architecture
    parsed = dossier.descriptors

    if arch is None:
        lines.append("- **Architecture Summary:** Unavailable (architecture analysis was not populated).")
        lines.append(f"- **UAC Version (Descriptors):** {_fmt_opt_str(parsed.uac_version)}")
        lines.append(f"- **Audio Interfaces Parsed:** {len(parsed.audio_interfaces)}")
        lines.append(f"- **Topology Entities Parsed:** {len(parsed.entities)}")
    else:
        max_rate = f"{arch.max_sample_rate_hz} Hz" if arch.max_sample_rate_hz > 0 else "Unavailable"
        max_bits = f"{arch.max_bit_depth}-bit" if arch.max_bit_depth > 0 else "Unavailable"
        lines.extend(
            [
                "| Property | Value |",
                "|---|---|",
                f"| UAC Version | {_md_cell(arch.uac_version)} |",
                f"| Streaming Architecture | {_md_cell(arch.streaming_architecture)} |",
                f"| Playback Channels (Max) | {arch.playback_channels} |",
                f"| Capture Channels (Max) | {arch.capture_channels} |",
                f"| Max Sample Rate | {max_rate} |",
                f"| Max Bit Depth | {max_bits} |",
            ]
        )
        lines.append("")

        lines.append("### Chipset Heuristics (Best-Effort)")
        if arch.chipset_guesses:
            for guess in arch.chipset_guesses:
                reasons = "; ".join(guess.reasons) if guess.reasons else "No details"
                lines.append(
                    f"- **{guess.family}** (confidence: `{guess.confidence}`): {reasons}"
                )
        else:
            lines.append("- Unavailable (no chipset heuristics recorded).")
        lines.append("")

        lines.append("### DSD / DoP Summary")
        if arch.dsd_capabilities:
            for cap in arch.dsd_capabilities:
                rate_txt = cap.max_dsd_rate or "Rate Unspecified"
                lines.append(
                    f"- `{cap.mode}` on IF {cap.if_num} Alt {cap.alt_setting} "
                    f"({rate_txt}): {cap.notes}"
                )
        else:
            lines.append("- None detected from descriptors.")
        lines.append("")

        lines.append("### Driver-Builder Quirks & Warnings")
        if arch.quirks:
            for quirk in arch.quirks:
                lines.append(f"- {quirk}")
        else:
            lines.append("- None detected.")

    if parsed.parse_warnings:
        lines.append("")
        lines.append("### Descriptor Parse Warnings")
        for warn in parsed.parse_warnings:
            lines.append(f"- {warn}")

    lines.append("")
    return lines


def _render_section_2_device_descriptors(dossier: ProbeDossier) -> list[str]:
    lines = ["## 2. USB Device, BOS & String Descriptors", ""]
    dev = dossier.device
    parsed = dossier.descriptors

    bus_addr = (
        f"{dev.bus}:{dev.address}"
        if dev.bus is not None and dev.address is not None
        else "Unavailable"
    )
    lines.extend(
        [
            "| Field | Value |",
            "|---|---|",
            f"| VID / PID | `0x{dev.vid:04X}` / `0x{dev.pid:04X}` |",
            f"| bcdDevice | `0x{dev.bcd_device:04X}` |",
            f"| bcdUSB | `0x{dev.bcd_usb:04X}` |",
            f"| USB Speed | {_md_cell(dev.speed)} |",
            f"| Device Class / SubClass / Protocol | `0x{dev.device_class:02X}` / `0x{dev.device_subclass:02X}` / `0x{dev.device_protocol:02X}` |",
            f"| bMaxPacketSize0 | {dev.max_packet_size0} |",
            f"| Manufacturer | {_md_cell(dev.manufacturer)} |",
            f"| Product | {_md_cell(dev.product)} |",
            f"| Serial | {_md_cell(dev.serial)} |",
            f"| Bus : Address | {_md_cell(bus_addr)} |",
            f"| Port Path | {_md_cell(dev.port_path)} |",
            f"| Instance ID | {_md_cell(dev.instance_id)} |",
            "",
            "### USB String Descriptors",
        ]
    )

    if parsed.strings:
        lines.extend(["| Index | String |", "|---|---|"])
        for idx in sorted(parsed.strings):
            lines.append(f"| {idx} | {_md_cell(parsed.strings[idx])} |")
    else:
        lines.append("- Unavailable (no USB string descriptors captured).")

    lines.extend(["", "### Device, BOS & Qualifier Descriptors (Hex)"])
    lines.append(
        f"- **Device Descriptor:** `{parsed.raw_device_hex}`"
        if parsed.raw_device_hex
        else "- **Device Descriptor:** Unavailable"
    )
    lines.append(
        f"- **BOS Descriptor:** `{parsed.raw_bos_hex}`"
        if parsed.raw_bos_hex
        else "- **BOS Descriptor:** Unavailable"
    )
    lines.append(
        f"- **Device Qualifier Descriptor:** `{parsed.raw_qualifier_hex}`"
        if parsed.raw_qualifier_hex
        else "- **Device Qualifier Descriptor:** Unavailable"
    )
    lines.append("")
    return lines


def _render_mermaid_topology(parsed: ParsedDescriptors) -> list[str]:
    lines = ["```mermaid", "flowchart LR"]
    known_ids: set[int] = set()

    for ent in parsed.entities:
        known_ids.add(ent.unit_id)
        label_base = ent.kind or "Entity"
        if ent.name:
            label = f"{label_base}: {ent.name} (0x{ent.unit_id:02X})"
        else:
            label = f"{label_base} (0x{ent.unit_id:02X})"
        lines.append(f'    e_0x{ent.unit_id:02X}["{_mermaid_label(label)}"]')

    for edge in parsed.edges:
        for uid in (edge.source_id, edge.target_id):
            if uid not in known_ids:
                known_ids.add(uid)
                lines.append(f'    e_0x{uid:02X}["Unit (0x{uid:02X})"]')

    if not known_ids:
        lines.append('    e_none["No AC Topology Entities"]')

    for edge in parsed.edges:
        src = f"e_0x{edge.source_id:02X}"
        dst = f"e_0x{edge.target_id:02X}"
        if edge.kind == "clock":
            lbl = f"clock: {edge.label}" if edge.label else "clock"
            lines.append(f'    {src} -.->|"{_mermaid_label(lbl)}"| {dst}')
        elif edge.label:
            lines.append(f'    {src} -->|"{_mermaid_label(edge.label)}"| {dst}')
        else:
            lines.append(f"    {src} --> {dst}")

    lines.append("```")
    return lines


def _format_entity_controls(ent: TopologyEntity) -> str:
    if ent.controls:
        return json.dumps(ent.controls, sort_keys=True)
    if ent.bma_controls:
        return ", ".join(f"0x{v:02X}" for v in ent.bma_controls)
    return "None"


def _render_section_3_topology_and_ep0(dossier: ProbeDossier) -> list[str]:
    parsed = dossier.descriptors
    lines = ["## 3. Audio Control Topology & Live EP0 Values", ""]
    ac_ifs = ", ".join(str(n) for n in parsed.ac_interfaces) if parsed.ac_interfaces else "None"
    lines.append(
        f"- **AudioControl Interface(s):** {ac_ifs} (`bcdADC = 0x{parsed.ac_bcd_adc:04X}`)"
    )
    lines.append("")
    lines.append("### Topology Graph")
    lines.extend(_render_mermaid_topology(parsed))
    lines.append("")

    lines.append("### Topology Entities")
    if parsed.entities:
        lines.extend(
            [
                "| Unit ID | Kind | IF | Name | Sources | Clock ID | Channels | Controls |",
                "|---|---|---|---|---|---|---|---|",
            ]
        )
        for ent in parsed.entities:
            srcs = ", ".join(f"0x{s:02X}" for s in ent.source_ids) if ent.source_ids else "-"
            clk = f"0x{ent.clock_id:02X}" if ent.clock_id is not None else "-"
            ch = str(ent.channels) if ent.channels is not None else "-"
            if_txt = str(ent.if_num) if ent.if_num is not None else "-"
            lines.append(
                f"| `0x{ent.unit_id:02X}` | {_md_cell(ent.kind)} | {if_txt} | "
                f"{_md_cell(ent.name or '-')} | {srcs} | {clk} | {ch} | "
                f"`{_md_cell(_format_entity_controls(ent))}` |"
            )
    else:
        lines.append("- Unavailable (no AudioControl entities parsed).")
    lines.append("")

    lines.append("### Live EP0 Control Probe")
    ep0: Optional[Ep0ProbeReport] = dossier.ep0
    if ep0 is None:
        lines.append("- Unavailable (EP0 control probe was not executed).")
    else:
        lines.append(
            f"- **Transport:** `{ep0.transport}` | "
            f"**Vendor Probe Enabled:** `{ep0.vendor_probe_enabled}`"
        )
        if ep0.results:
            lines.extend(
                [
                    "",
                    "| Target | Kind | Control | Sel | Ch | Req | Status | Raw Hex | Decoded | Error |",
                    "|---|---|---|---|---|---|---|---|---|---|",
                ]
            )
            for res in ep0.results:
                target_parts: list[str] = []
                if res.unit_id is not None:
                    target_parts.append(f"unit=0x{res.unit_id:02X}")
                if res.if_num is not None:
                    target_parts.append(f"IF={res.if_num}")
                if res.ep_address is not None:
                    target_parts.append(f"EP=0x{res.ep_address:02X}")
                target_txt = " ".join(target_parts) if target_parts else "-"
                dec_txt = (
                    json.dumps(res.decoded_value)
                    if isinstance(res.decoded_value, (dict, list))
                    else (str(res.decoded_value) if res.decoded_value is not None else "-")
                )
                lines.append(
                    f"| `{target_txt}` | {_md_cell(res.unit_kind or '-')} | "
                    f"{_md_cell(res.control_name)} | `0x{res.control_selector:02X}` | "
                    f"{res.channel} | {_md_cell(res.request_type)} | {_md_cell(res.status)} | "
                    f"`{_md_cell(res.raw_hex or '-')}` | `{_md_cell(dec_txt)}` | "
                    f"{_md_cell(res.error or '-')} |"
                )
        else:
            lines.append("- No EP0 control queries recorded.")

        if ep0.errors:
            lines.append("")
            lines.append("**EP0 Errors:**")
            for err in ep0.errors:
                lines.append(f"- `{err}`")

    lines.append("")
    return lines


def _render_section_4_streaming_and_dsd(dossier: ProbeDossier) -> list[str]:
    parsed = dossier.descriptors
    arch = dossier.architecture
    lines = ["## 4. Streaming Interfaces, Endpoints & DSD Capability Matrix", ""]

    as_ifaces = [iface for iface in parsed.audio_interfaces if iface.subclass == 0x02]
    lines.append("### Audio Streaming Interfaces")
    if as_ifaces:
        lines.extend(
            [
                "| IF | Alt | Dir | TermLink | Format | Ch | Subslot / Bits | Sample Rates | Endpoints |",
                "|---|---|---|---|---|---|---|---|---|",
            ]
        )
        for iface in as_ifaces:
            fmt_parts: list[str] = []
            if iface.format_type is not None:
                fmt_parts.append(f"Type {iface.format_type}")
            if iface.formats_bm is not None:
                fmt_parts.append(f"bm=0x{iface.formats_bm:08X}")
            if iface.format_tag is not None:
                fmt_parts.append(f"tag=0x{iface.format_tag:04X}")
            fmt_txt = ", ".join(fmt_parts) if fmt_parts else "-"
            eps_txt = (
                "; ".join(_fmt_endpoint_short(ep) for ep in iface.endpoints)
                if iface.endpoints
                else "None (0-BW)"
            )
            term_txt = f"0x{iface.terminal_link:02X}" if iface.terminal_link is not None else "-"
            lines.append(
                f"| IF {iface.if_num} | Alt {iface.alt_setting} | {_md_cell(iface.direction or '-')} | "
                f"{term_txt} | {_md_cell(fmt_txt)} | {iface.channels} | "
                f"{iface.subslot_size}B / {iface.bit_resolution}-bit | "
                f"{_md_cell(_fmt_rates(iface))} | {_md_cell(eps_txt)} |"
            )
    else:
        lines.append("- Unavailable (no AudioStreaming interfaces parsed).")
    lines.append("")

    all_eps: list[tuple[int, int, AudioEndpoint]] = [
        (iface.if_num, iface.alt_setting, ep)
        for iface in parsed.audio_interfaces
        for ep in iface.endpoints
    ]
    lines.append("### Endpoint Details")
    if all_eps:
        lines.extend(
            [
                "| IF / Alt | EP | Dir | Type | Sync | Usage | wMaxPacketSize | bInterval | SynchAddr | CS Attrs / LockDelay |",
                "|---|---|---|---|---|---|---|---|---|---|",
            ]
        )
        for if_num, alt, ep in all_eps:
            fb_tag = " [FB]" if ep.is_feedback else ""
            cs_txt = (
                f"attr=0x{ep.cs_attributes:02X}, ctrl=0x{ep.cs_controls:02X}, "
                f"lock={ep.lock_delay} (u={ep.lock_delay_units})"
            )
            lines.append(
                f"| IF {if_num} Alt {alt} | `0x{ep.address:02X}`{fb_tag} | {_md_cell(ep.direction)} | "
                f"{_md_cell(ep.transfer_type)} | {_md_cell(ep.sync_type or '-')} | "
                f"{_md_cell(ep.usage_type or '-')} | {ep.max_packet_size} | {ep.interval} | "
                f"`0x{ep.synch_address:02X}` | `{cs_txt}` |"
            )
    else:
        lines.append("- No endpoints attached to audio interfaces.")
    lines.append("")

    lines.append("### DSD Capability Matrix")
    if arch is None:
        lines.append("- Unavailable (architecture analysis not populated).")
    elif arch.dsd_capabilities:
        lines.extend(
            [
                "| Mode | Interface | Alt Setting | Max DSD Rate | Notes |",
                "|---|---|---|---|---|",
            ]
        )
        for cap in arch.dsd_capabilities:
            lines.append(
                f"| `{cap.mode}` | IF {cap.if_num} | Alt {cap.alt_setting} | "
                f"{_md_cell(cap.max_dsd_rate or 'Unspecified')} | {_md_cell(cap.notes)} |"
            )
    else:
        lines.append("- None detected.")

    lines.append("")
    return lines


def _render_section_5_isoch(dossier: ProbeDossier) -> list[str]:
    lines = ["## 5. Active Isochronous Streaming, Feedback & Clock Drift", ""]
    isoch: Optional[IsochProbeReport] = dossier.isoch

    if isoch is None:
        lines.append("- Unavailable (isochronous probe was not populated).")
        lines.append("")
        return lines

    if not isoch.executed:
        reason = isoch.skip_reason or "not executed"
        lines.append(f"- **Status:** Skipped (`{reason}`)")
        if isoch.warnings:
            lines.append("")
            lines.append("**Warnings:**")
            for warn in isoch.warnings:
                lines.append(f"- {warn}")
        lines.append("")
        return lines

    fd_rate = f"{isoch.full_duplex_rate_hz} Hz" if isoch.full_duplex_rate_hz is not None else "Unavailable"
    fd_dur = f"{isoch.full_duplex_duration_s} s" if isoch.full_duplex_duration_s is not None else "Unavailable"
    fd_drift = (
        f"{isoch.full_duplex_drift_ppm:.3f} ppm"
        if isoch.full_duplex_drift_ppm is not None
        else "Unavailable"
    )
    lines.append(
        f"- **Status:** Executed | **Full-Duplex Rate:** {fd_rate} | "
        f"**Duration:** {fd_dur} | **Clock Drift:** {fd_drift}"
    )

    if isoch.clock_switches:
        lines.append("- **Clock Switches:** " + "; ".join(isoch.clock_switches))
    if isoch.warnings:
        lines.append("- **Warnings:** " + "; ".join(isoch.warnings))
    lines.append("")

    if isoch.streams:
        lines.extend(
            [
                "### Isochronous Stream Runs",
                "| IF / Alt | Dir | Rate | Payload Mode | Status | Pkts (sub/comp/zlp/nz) | Bytes | Frames | Pkt Range (B) | Measured Rate | Settle (ms) | Error |",
                "|---|---|---|---|---|---|---|---|---|---|---|---|",
            ]
        )
        for st in isoch.streams:
            pkts = (
                f"{st.packets_submitted}/{st.packets_completed}/"
                f"{st.zero_length_packets}/{st.non_zero_audio_packets}"
            )
            pkt_rng = (
                f"{st.min_packet_bytes}..{st.max_packet_bytes}"
                if st.min_packet_bytes is not None and st.max_packet_bytes is not None
                else "-"
            )
            m_rate = f"{st.measured_rate_hz:.2f} Hz" if st.measured_rate_hz is not None else "-"
            settle = f"{st.settle_ms:.2f}" if st.settle_ms is not None else "-"
            lines.append(
                f"| IF {st.if_num} Alt {st.alt_setting} | {_md_cell(st.direction)} | "
                f"{st.sample_rate} Hz | `{_md_cell(st.payload_mode)}` | {_md_cell(st.status)} | "
                f"{pkts} | {st.total_bytes} | {st.total_frames} | {pkt_rng} | "
                f"{m_rate} | {settle} | {_md_cell(st.error or '-')} |"
            )
        lines.append("")

        fb_streams = [st for st in isoch.streams if st.feedback is not None]
        lines.append("### Explicit Feedback Measurements")
        if fb_streams:
            lines.extend(
                [
                    "| Stream | EP | Format | Pkt Bytes | Samples | Min / Mean / Max (Hz) | Jitter (ppm) | Sample Hex | Quirks |",
                    "|---|---|---|---|---|---|---|---|---|",
                ]
            )
            for st in fb_streams:
                fb = st.feedback
                assert fb is not None
                hz_rng = (
                    f"{fb.min_hz:.2f} / {fb.mean_hz:.2f} / {fb.max_hz:.2f}"
                    if fb.min_hz is not None and fb.mean_hz is not None and fb.max_hz is not None
                    else "Unavailable"
                )
                jit = f"{fb.jitter_ppm:.2f}" if fb.jitter_ppm is not None else "Unavailable"
                samp_hex = ", ".join(fb.raw_samples_hex[:8]) if fb.raw_samples_hex else "-"
                q_txt = "; ".join(fb.quirks) if fb.quirks else "None"
                lines.append(
                    f"| IF {st.if_num} Alt {st.alt_setting} | `0x{fb.ep_address:02X}` | "
                    f"`{_md_cell(fb.format)}` | {_md_cell(fb.packet_bytes)} | {fb.samples} | "
                    f"{hz_rng} | {jit} | `{_md_cell(samp_hex)}` | {_md_cell(q_txt)} |"
                )
        else:
            lines.append("- None observed (no explicit feedback endpoint sampled).")
    else:
        lines.append("- No isochronous stream runs recorded.")

    lines.append("")
    return lines


def _render_section_6_hidden_and_vendor(dossier: ProbeDossier) -> list[str]:
    parsed = dossier.descriptors
    arch = dossier.architecture
    lines = ["## 6. Hidden Features, Extension Units, HID & Vendor Findings", ""]

    lines.append("### Architectural Hidden Features")
    if arch is None:
        lines.append("- Unavailable (architecture analysis not populated).")
    elif arch.hidden_features:
        for feat in arch.hidden_features:
            lines.append(f"- {feat}")
    else:
        lines.append("- None detected.")
    lines.append("")

    lines.append("### Descriptor Topology Units (Mixer / Selector / Extension / Processing / SRC)")
    interesting_kinds = {
        "MixerUnit",
        "SelectorUnit",
        "ProcessingUnit",
        "ExtensionUnit",
        "EffectUnit",
        "SampleRateConverter",
    }
    special_units = [ent for ent in parsed.entities if ent.kind in interesting_kinds]
    if special_units:
        for ent in special_units:
            srcs = ", ".join(f"0x{s:02X}" for s in ent.source_ids) if ent.source_ids else "none"
            name_part = f" '{ent.name}'" if ent.name else ""
            lines.append(
                f"- **{ent.kind}** `0x{ent.unit_id:02X}`{name_part} "
                f"(sources=[{srcs}], extra=`{json.dumps(ent.extra, sort_keys=True)}`)"
            )
    else:
        lines.append("- None present.")
    lines.append("")

    lines.append("### HID Interfaces")
    if parsed.hid_interfaces:
        lines.extend(
            [
                "| IF | Alt | SubClass/Proto | Name | Source | Parsed Caps | Endpoints | Error |",
                "|---|---|---|---|---|---|---|---|",
            ]
        )
        raw_hid_hex_notes: list[str] = []
        for hid in parsed.hid_interfaces:
            eps = ", ".join(f"0x{ep.address:02X}" for ep in hid.endpoints) if hid.endpoints else "-"
            caps_txt = json.dumps(hid.parsed_caps, sort_keys=True) if hid.parsed_caps else "{}"
            lines.append(
                f"| IF {hid.if_num} | Alt {hid.alt_setting} | "
                f"`0x{hid.subclass:02X}/0x{hid.protocol:02X}` | {_md_cell(hid.name or '-')} | "
                f"`{_md_cell(hid.source)}` | `{_md_cell(caps_txt)}` | {eps} | "
                f"{_md_cell(hid.error or '-')} |"
            )
            if hid.raw_descriptor_hex:
                raw_hid_hex_notes.append(
                    f"- IF {hid.if_num} HID Report Descriptor Hex: `{hid.raw_descriptor_hex}`"
                )
        if raw_hid_hex_notes:
            lines.append("")
            lines.extend(raw_hid_hex_notes)
    else:
        lines.append("- None present.")
    lines.append("")

    lines.append("### MIDI, DFU & Vendor-Specific Interfaces")
    extra_lines: list[str] = []
    for midi in parsed.midi_interfaces:
        eps = ", ".join(f"0x{e:02X}" for e in midi.get("endpoints", []))
        extra_lines.append(
            f"- **MIDI** IF {midi.get('if_num')} Alt {midi.get('alt_setting', 0)} "
            f"(endpoints=[{eps or 'none'}])"
        )
    for dfu in parsed.dfu_interfaces:
        extra_lines.append(
            f"- **DFU** IF {dfu.get('if_num')} Alt {dfu.get('alt_setting', 0)} "
            f"(protocol=0x{dfu.get('protocol', 0):02X}, functional={dfu.get('dfu_functional')})"
        )
    for vend in parsed.vendor_interfaces:
        extra_lines.append(
            f"- **Vendor** IF {vend.get('if_num')} Alt {vend.get('alt_setting', 0)} "
            f"(subclass=0x{vend.get('subclass', 0):02X}, protocol=0x{vend.get('protocol', 0):02X})"
        )
    if extra_lines:
        lines.extend(extra_lines)
    else:
        lines.append("- None present.")

    lines.append("")
    return lines


def _render_section_7_os_stack(dossier: ProbeDossier) -> list[str]:
    lines = ["## 7. OS Audio Stack View", ""]
    os_stack: Optional[OsStackReport] = dossier.os_stack

    if os_stack is None:
        lines.append("- Unavailable (OS audio stack probe was not executed).")
        lines.append("")
        return lines

    lines.append(
        f"- **OS Name:** {_fmt_opt_str(os_stack.os_name)} | **Elevated:** `{os_stack.elevated}`"
    )
    lines.append("")

    lines.append("### Bound Kernel Drivers")
    if os_stack.bound_drivers:
        lines.extend(["| Interface / Node | Driver |", "|---|---|"])
        for key, drv in sorted(os_stack.bound_drivers.items()):
            lines.append(f"| `{_md_cell(key)}` | `{_md_cell(drv)}` |")
    else:
        lines.append("- Unavailable / none discovered.")
    lines.append("")

    if os_stack.alsa_cards:
        lines.append("### ALSA Cards")
        for card in os_stack.alsa_cards:
            lines.append(f"- `{json.dumps(card, sort_keys=True)}`")
        lines.append("")

    if os_stack.ks_filters:
        lines.append("### Kernel Streaming (KS) Filters")
        for filt in os_stack.ks_filters:
            lines.append(f"- `{json.dumps(filt, sort_keys=True)}`")
        lines.append("")

    if os_stack.wasapi_endpoints:
        lines.append("### WASAPI Endpoints")
        for ep in os_stack.wasapi_endpoints:
            direction = ep.get("direction", "unknown")
            name = ep.get("name", "Unknown")
            mix = ep.get("mix_format")
            vol = ep.get("volume")
            matrix = ep.get("format_matrix")
            lines.append(
                f"- **{direction}:** `{name}` | mix_format=`{json.dumps(mix)}` | "
                f"volume=`{json.dumps(vol)}`"
            )
            if matrix:
                lines.append(f"  - format_matrix: `{json.dumps(matrix, sort_keys=True)}`")

            rate_switches = ep.get("rate_switch_latencies")
            if rate_switches:
                lines.append("")
                lines.append(f"#### WASAPI Rate-Switch Latencies (`{name}`)")
                lines.append("| Rate (Hz) | Status | Latency (ms) | Error / HRESULT |")
                lines.append("|---|---|---|---|")
                for sw in rate_switches:
                    sr = sw.get("rate")
                    ok = sw.get("ok")
                    ms = sw.get("ms")
                    hr = sw.get("hr")
                    status_txt = "OK" if ok else "Failed"
                    ms_txt = f"{ms:.2f}" if isinstance(ms, (int, float)) else "-"
                    hr_txt = f"`{_md_cell(hr)}`" if hr else "-"
                    lines.append(
                        f"| {_md_cell(sr)} | {status_txt} | {ms_txt} | {hr_txt} |"
                    )

            drift = ep.get("simultaneous_drift")
            if isinstance(drift, dict) and drift:
                lines.append("")
                lines.append(f"#### WASAPI Simultaneous Full-Duplex Drift (`{name}`)")
                if not drift.get("ok", True):
                    lines.append(
                        f"- **Status:** Failed (`{_md_cell(drift.get('error'))}`)"
                    )
                else:
                    mode_txt = _md_cell(drift.get("mode", "Exclusive"))
                    nom_hz = drift.get("nominal_hz")
                    meas_s = drift.get("measured_seconds")
                    pb_hz = drift.get("pb_actual_hz")
                    cap_hz = drift.get("cap_actual_hz")
                    rel_ppm = drift.get("rel_drift_ppm")
                    cap_stalled = bool(drift.get("cap_stalled"))
                    cap_note = drift.get("cap_note")

                    pb_hz_txt = (
                        f"{pb_hz:.4f} Hz" if isinstance(pb_hz, (int, float)) else "Unavailable"
                    )
                    cap_hz_txt = (
                        f"{cap_hz:.4f} Hz" if isinstance(cap_hz, (int, float)) else "Unavailable"
                    )
                    rel_ppm_txt = (
                        f"{rel_ppm:.2f} ppm" if isinstance(rel_ppm, (int, float)) else "Unavailable"
                    )
                    nom_txt = f"{nom_hz} Hz" if nom_hz is not None else "Unavailable"
                    dur_txt = f"{meas_s} s" if meas_s is not None else "Unavailable"

                    lines.append(
                        f"- **Mode:** `{mode_txt}` | **Nominal:** {nom_txt} | "
                        f"**Duration:** {dur_txt}"
                    )
                    lines.append(
                        f"- **Playback Actual:** {pb_hz_txt} | "
                        f"**Capture Actual:** {cap_hz_txt} | "
                        f"**Relative Drift:** {rel_ppm_txt}"
                    )
                    if cap_stalled:
                        note_part = f" ({_md_cell(cap_note)})" if cap_note else ""
                        lines.append(f"- **Capture Stalled:** `True`{note_part}")
                    else:
                        lines.append("- **Capture Stalled:** `False`")
        lines.append("")

    if os_stack.notes:
        lines.append("### OS Stack Notes")
        for note in os_stack.notes:
            lines.append(f"- {note}")
        lines.append("")

    if os_stack.errors:
        lines.append("### OS Stack Errors")
        for err in os_stack.errors:
            lines.append(f"- `{err}`")
        lines.append("")

    return lines


def _render_section_8_raw_hex(dossier: ProbeDossier) -> list[str]:
    parsed = dossier.descriptors
    lines = ["## 8. Raw Configuration & Unparsed Descriptors (Hex)", ""]

    lines.append("### Full Configuration Descriptor Hex")
    if parsed.raw_config_hex:
        byte_len = len(parsed.raw_config_hex) // 2
        lines.append(f"Total length: {byte_len} bytes")
        lines.append("")
        lines.extend(["```text", parsed.raw_config_hex, "```"])
    else:
        lines.append("- Unavailable (raw_config_hex is empty).")
    lines.append("")

    lines.append("### Unparsed / Unknown Descriptor Blocks")
    if parsed.unknown_descriptors:
        lines.extend(
            [
                "| Offset | Len | Type | SubType | IF / Alt | Note | Raw Hex |",
                "|---|---|---|---|---|---|---|",
            ]
        )
        for blk in parsed.unknown_descriptors:
            sub_txt = _fmt_hex(blk.desc_subtype) if blk.desc_subtype is not None else "-"
            if_alt = (
                f"IF {blk.interface_num} Alt {blk.alt_setting if blk.alt_setting is not None else '?'}"
                if blk.interface_num is not None
                else "-"
            )
            lines.append(
                f"| {blk.offset} | {blk.length} | `0x{blk.desc_type:02X}` | `{sub_txt}` | "
                f"{if_alt} | {_md_cell(blk.note or '-')} | `{_md_cell(blk.raw_hex)}` |"
            )
    else:
        lines.append("- None.")

    lines.append("")
    return lines


def render_markdown_report(dossier: ProbeDossier) -> str:
    """Render an AI-agent-ready 8-section Markdown dossier from a ProbeDossier."""
    title_target = dossier.device.product or f"VID 0x{dossier.device.vid:04X} PID 0x{dossier.device.pid:04X}"
    lines = [
        f"# USB Audio Probe Dossier: {title_target}",
        "",
        f"- **Schema Version:** `{dossier.schema_version}`",
        f"- **Generated At:** `{_fmt_opt_str(dossier.generated_at)}`",
        f"- **Tool Version:** `{_fmt_opt_str(dossier.tool_version)}`",
        f"- **Host OS:** `{_fmt_opt_str(dossier.host_os)}`",
        f"- **Probe Mode:** `{_fmt_opt_str(dossier.probe_mode)}`",
        "",
    ]

    lines.extend(_render_section_1_summary(dossier))
    lines.extend(_render_section_2_device_descriptors(dossier))
    lines.extend(_render_section_3_topology_and_ep0(dossier))
    lines.extend(_render_section_4_streaming_and_dsd(dossier))
    lines.extend(_render_section_5_isoch(dossier))
    lines.extend(_render_section_6_hidden_and_vendor(dossier))
    lines.extend(_render_section_7_os_stack(dossier))
    lines.extend(_render_section_8_raw_hex(dossier))

    return "\n".join(lines)
