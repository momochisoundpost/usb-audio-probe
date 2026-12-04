from __future__ import annotations

from typing import Any, Optional

from usb_audio_probe.descriptors.uac1 import (
    parse_uac1_ac_descriptor,
    parse_uac1_as_descriptor,
    parse_uac1_cs_endpoint,
)
from usb_audio_probe.descriptors.uac2 import (
    parse_uac2_ac_descriptor,
    parse_uac2_as_descriptor,
    parse_uac2_cs_endpoint,
)
from usb_audio_probe.models import (
    AudioEndpoint,
    AudioInterface,
    HidInterfaceInfo,
    ParsedDescriptors,
    RawDescriptorBlock,
    TopologyEdge,
)

_TRANSFER_TYPES = {
    0: "control",
    1: "isoch",
    2: "bulk",
    3: "interrupt",
}

_SYNC_TYPES = {
    0: "none",
    1: "async",
    2: "adaptive",
    3: "sync",
}

_USAGE_TYPES = {
    0: "data",
    1: "feedback",
    2: "implicit_feedback",
    3: "reserved",
}


def _u16(buf: bytes, off: int) -> int:
    return int.from_bytes(buf[off : off + 2], "little")


def _parse_endpoint(desc: bytes) -> AudioEndpoint:
    addr = desc[2]
    attrs = desc[3]
    xfer = _TRANSFER_TYPES[attrs & 0x03]
    sync = ""
    usage = ""
    is_fb = False
    if xfer == "isoch":
        sync = _SYNC_TYPES[(attrs >> 2) & 0x03]
        usage = _USAGE_TYPES[(attrs >> 4) & 0x03]
        is_fb = ((attrs >> 4) & 0x03) == 1

    return AudioEndpoint(
        address=addr,
        direction="in" if (addr & 0x80) else "out",
        attributes=attrs,
        transfer_type=xfer,
        sync_type=sync,
        usage_type=usage,
        max_packet_size=_u16(desc, 4),
        interval=desc[6],
        refresh=desc[7] if len(desc) >= 9 else 0,
        synch_address=desc[8] if len(desc) >= 9 else 0,
        is_feedback=is_fb,
        raw_hex=desc.hex(),
    )


def _build_topology_edges(parsed: ParsedDescriptors) -> None:
    for entity in parsed.entities:
        if entity.kind in ("ClockSelector", "ClockMultiplier"):
            for src in entity.source_ids:
                parsed.edges.append(
                    TopologyEdge(source_id=src, target_id=entity.unit_id, kind="clock")
                )
        else:
            for src in entity.source_ids:
                parsed.edges.append(
                    TopologyEdge(source_id=src, target_id=entity.unit_id, kind="audio")
                )
            if entity.kind == "SampleRateConverter":
                clk_in = entity.extra.get("clock_in_id")
                clk_out = entity.extra.get("clock_out_id")
                if clk_in:
                    parsed.edges.append(
                        TopologyEdge(
                            source_id=clk_in,
                            target_id=entity.unit_id,
                            kind="clock",
                            label="in",
                        )
                    )
                if clk_out:
                    parsed.edges.append(
                        TopologyEdge(
                            source_id=clk_out,
                            target_id=entity.unit_id,
                            kind="clock",
                            label="out",
                        )
                    )
            elif entity.clock_id and entity.kind != "ClockSource":
                parsed.edges.append(
                    TopologyEdge(
                        source_id=entity.clock_id,
                        target_id=entity.unit_id,
                        kind="clock",
                    )
                )


def parse_config_descriptor(data: bytes) -> ParsedDescriptors:
    """Safely walk a USB Configuration Descriptor tree (UAC 1/2/3, HID, MIDI, DFU)."""
    parsed = ParsedDescriptors(raw_config_hex=data.hex())

    cur_audio_if: Optional[AudioInterface] = None
    cur_hid_if: Optional[HidInterfaceInfo] = None
    cur_midi_if: Optional[dict[str, Any]] = None
    cur_dfu_if: Optional[dict[str, Any]] = None
    cur_vendor_if: Optional[dict[str, Any]] = None
    cur_ep: Optional[AudioEndpoint] = None
    cur_if_num: Optional[int] = None
    cur_alt_setting: Optional[int] = None

    offset = 0
    total = len(data)
    while offset < total:
        if offset + 2 > total:
            parsed.parse_warnings.append(
                f"Trailing 1-byte fragment at offset {offset} (total={total})"
            )
            break

        b_len = data[offset]
        b_type = data[offset + 1]

        if b_len < 2:
            parsed.parse_warnings.append(
                f"Invalid descriptor bLength={b_len} (type=0x{b_type:02x}) at offset {offset}"
            )
            break

        if offset + b_len > total:
            parsed.parse_warnings.append(
                f"Truncated descriptor bLength={b_len} (type=0x{b_type:02x}) "
                f"at offset {offset} exceeds buffer size {total}"
            )
            break

        desc = data[offset : offset + b_len]

        if b_type == 0x02:  # CONFIGURATION
            if b_len < 9:
                parsed.parse_warnings.append(
                    f"Short Configuration descriptor ({b_len} bytes) at offset {offset}"
                )

        elif b_type == 0x0B:  # INTERFACE_ASSOCIATION (IAD)
            if b_len >= 8 and desc[4] == 0x01:  # Audio function
                proto = desc[6]
                if proto == 0x30:
                    parsed.uac_version = "3.0"
                elif proto == 0x20 and parsed.uac_version == "unknown":
                    parsed.uac_version = "2.0"
                elif proto == 0x00 and parsed.uac_version == "unknown":
                    parsed.uac_version = "1.0"

        elif b_type == 0x04:  # INTERFACE
            if b_len < 9:
                parsed.parse_warnings.append(
                    f"Short Interface descriptor ({b_len} bytes) at offset {offset}"
                )
            else:
                if_num = desc[2]
                alt_setting = desc[3]
                if_class = desc[5]
                if_subclass = desc[6]
                if_protocol = desc[7]

                cur_audio_if = None
                cur_hid_if = None
                cur_midi_if = None
                cur_dfu_if = None
                cur_vendor_if = None
                cur_ep = None
                cur_if_num = if_num
                cur_alt_setting = alt_setting

                if if_class == 0x01:  # USB Audio
                    if if_protocol == 0x30:
                        parsed.uac_version = "3.0"
                    elif if_protocol == 0x20 and parsed.uac_version == "unknown":
                        parsed.uac_version = "2.0"
                    elif if_protocol == 0x00 and parsed.uac_version == "unknown":
                        parsed.uac_version = "1.0"

                    if if_subclass in (0x01, 0x02):
                        if if_subclass == 0x01 and if_num not in parsed.ac_interfaces:
                            parsed.ac_interfaces.append(if_num)
                        cur_audio_if = AudioInterface(
                            if_num=if_num,
                            alt_setting=alt_setting,
                            interface_class=if_class,
                            subclass=if_subclass,
                            protocol=if_protocol,
                        )
                        parsed.audio_interfaces.append(cur_audio_if)
                    elif if_subclass == 0x03:  # MIDI Streaming
                        cur_midi_if = {
                            "if_num": if_num,
                            "alt_setting": alt_setting,
                            "class": if_class,
                            "subclass": if_subclass,
                            "protocol": if_protocol,
                            "endpoints": [],
                            "raw_blocks": [],
                        }
                        parsed.midi_interfaces.append(cur_midi_if)
                    else:
                        parsed.unknown_descriptors.append(
                            RawDescriptorBlock(
                                offset=offset,
                                length=b_len,
                                desc_type=b_type,
                                interface_num=if_num,
                                alt_setting=alt_setting,
                                raw_hex=desc.hex(),
                                note=f"Unsupported Audio subclass 0x{if_subclass:02x}",
                            )
                        )
                elif if_class == 0x03:  # HID
                    cur_hid_if = HidInterfaceInfo(
                        if_num=if_num,
                        alt_setting=alt_setting,
                        subclass=if_subclass,
                        protocol=if_protocol,
                    )
                    parsed.hid_interfaces.append(cur_hid_if)
                elif if_class == 0xFE and if_subclass == 0x01:  # DFU
                    cur_dfu_if = {
                        "if_num": if_num,
                        "alt_setting": alt_setting,
                        "class": if_class,
                        "subclass": if_subclass,
                        "protocol": if_protocol,
                        "raw_blocks": [],
                    }
                    parsed.dfu_interfaces.append(cur_dfu_if)
                elif if_class == 0xFF:  # Vendor-specific
                    cur_vendor_if = {
                        "if_num": if_num,
                        "alt_setting": alt_setting,
                        "class": if_class,
                        "subclass": if_subclass,
                        "protocol": if_protocol,
                        "endpoints": [],
                        "raw_blocks": [],
                    }
                    parsed.vendor_interfaces.append(cur_vendor_if)
                else:
                    parsed.unknown_descriptors.append(
                        RawDescriptorBlock(
                            offset=offset,
                            length=b_len,
                            desc_type=b_type,
                            interface_num=if_num,
                            alt_setting=alt_setting,
                            raw_hex=desc.hex(),
                            note=f"Unhandled interface class 0x{if_class:02x}",
                        )
                    )

        elif b_type == 0x05:  # ENDPOINT
            if b_len < 7:
                parsed.parse_warnings.append(
                    f"Short Endpoint descriptor ({b_len} bytes) at offset {offset}"
                )
            else:
                ep = _parse_endpoint(desc)
                cur_ep = ep
                if cur_audio_if is not None:
                    cur_audio_if.endpoints.append(ep)
                    if (
                        cur_audio_if.subclass == 0x02
                        and not ep.is_feedback
                        and not cur_audio_if.direction
                    ):
                        cur_audio_if.direction = ep.direction
                elif cur_hid_if is not None:
                    cur_hid_if.endpoints.append(ep)
                elif cur_midi_if is not None:
                    cur_midi_if["endpoints"].append(ep.address)
                elif cur_vendor_if is not None:
                    cur_vendor_if["endpoints"].append(ep.address)
                else:
                    parsed.unknown_descriptors.append(
                        RawDescriptorBlock(
                            offset=offset,
                            length=b_len,
                            desc_type=b_type,
                            interface_num=cur_if_num,
                            alt_setting=cur_alt_setting,
                            raw_hex=desc.hex(),
                            note="Orphan endpoint descriptor",
                        )
                    )

        elif b_type == 0x24:  # CS_INTERFACE
            block = RawDescriptorBlock(
                offset=offset,
                length=b_len,
                desc_type=b_type,
                desc_subtype=desc[2] if b_len >= 3 else None,
                interface_num=cur_if_num,
                alt_setting=cur_alt_setting,
                raw_hex=desc.hex(),
            )
            if cur_audio_if is not None:
                cur_audio_if.raw_blocks.append(block)
                if cur_audio_if.protocol == 0x30:
                    parsed.uac_version = "3.0"
                elif cur_audio_if.protocol == 0x20:
                    before = len(parsed.entities)
                    if cur_audio_if.subclass == 0x01:
                        handled = parse_uac2_ac_descriptor(desc, parsed)
                        for ent in parsed.entities[before:]:
                            ent.if_num = cur_audio_if.if_num
                    else:
                        handled = parse_uac2_as_descriptor(desc, cur_audio_if)
                    if not handled:
                        parsed.unknown_descriptors.append(block)
                else:
                    before = len(parsed.entities)
                    if cur_audio_if.subclass == 0x01:
                        handled = parse_uac1_ac_descriptor(desc, parsed)
                        for ent in parsed.entities[before:]:
                            ent.if_num = cur_audio_if.if_num
                    else:
                        handled = parse_uac1_as_descriptor(desc, cur_audio_if)
                    if not handled:
                        parsed.unknown_descriptors.append(block)
            elif cur_midi_if is not None:
                cur_midi_if["raw_blocks"].append(desc.hex())
            elif cur_dfu_if is not None:
                cur_dfu_if["raw_blocks"].append(desc.hex())
            elif cur_vendor_if is not None:
                cur_vendor_if["raw_blocks"].append(desc.hex())
            else:
                parsed.unknown_descriptors.append(block)

        elif b_type == 0x25:  # CS_ENDPOINT
            handled = False
            if cur_audio_if is not None and cur_ep is not None:
                if cur_audio_if.protocol == 0x30:
                    cur_audio_if.raw_blocks.append(
                        RawDescriptorBlock(
                            offset=offset,
                            length=b_len,
                            desc_type=b_type,
                            desc_subtype=desc[2] if b_len >= 3 else None,
                            interface_num=cur_if_num,
                            alt_setting=cur_alt_setting,
                            raw_hex=desc.hex(),
                        )
                    )
                    handled = True
                elif cur_audio_if.protocol == 0x20:
                    handled = parse_uac2_cs_endpoint(desc, cur_ep)
                else:
                    handled = parse_uac1_cs_endpoint(desc, cur_ep)
            elif cur_midi_if is not None:
                cur_midi_if["raw_blocks"].append(desc.hex())
                handled = True
            if not handled:
                parsed.unknown_descriptors.append(
                    RawDescriptorBlock(
                        offset=offset,
                        length=b_len,
                        desc_type=b_type,
                        desc_subtype=desc[2] if b_len >= 3 else None,
                        interface_num=cur_if_num,
                        alt_setting=cur_alt_setting,
                        raw_hex=desc.hex(),
                    )
                )

        elif b_type == 0x21:  # HID or DFU Functional descriptor
            if cur_hid_if is not None and b_len >= 9:
                num_desc = desc[5]
                sub_descs: list[dict[str, int]] = []
                pos = 6
                for _ in range(num_desc):
                    if pos + 3 > b_len:
                        break
                    sub_descs.append(
                        {"type": desc[pos], "length": _u16(desc, pos + 1)}
                    )
                    pos += 3
                cur_hid_if.parsed_caps["hid_descriptor"] = {
                    "bcd_hid": _u16(desc, 2),
                    "country_code": desc[4],
                    "num_descriptors": num_desc,
                    "descriptors": sub_descs,
                }
            elif cur_dfu_if is not None and b_len >= 9:
                cur_dfu_if["dfu_functional"] = {
                    "attributes": desc[2],
                    "detach_timeout_ms": _u16(desc, 3),
                    "transfer_size": _u16(desc, 5),
                    "bcd_dfu": _u16(desc, 7),
                }
            else:
                parsed.unknown_descriptors.append(
                    RawDescriptorBlock(
                        offset=offset,
                        length=b_len,
                        desc_type=b_type,
                        interface_num=cur_if_num,
                        alt_setting=cur_alt_setting,
                        raw_hex=desc.hex(),
                    )
                )

        elif b_type == 0x30:  # SuperSpeed Endpoint Companion
            block = RawDescriptorBlock(
                offset=offset,
                length=b_len,
                desc_type=b_type,
                interface_num=cur_if_num,
                alt_setting=cur_alt_setting,
                raw_hex=desc.hex(),
                note="SuperSpeed Endpoint Companion",
            )
            if cur_audio_if is not None:
                cur_audio_if.raw_blocks.append(block)
            else:
                parsed.unknown_descriptors.append(block)

        else:
            parsed.unknown_descriptors.append(
                RawDescriptorBlock(
                    offset=offset,
                    length=b_len,
                    desc_type=b_type,
                    desc_subtype=desc[2] if b_len >= 3 else None,
                    interface_num=cur_if_num,
                    alt_setting=cur_alt_setting,
                    raw_hex=desc.hex(),
                )
            )

        offset += b_len

    _build_topology_edges(parsed)
    return parsed
