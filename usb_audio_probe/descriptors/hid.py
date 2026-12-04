from __future__ import annotations

from typing import Any


def parse_hid_report_descriptor(raw: bytes) -> dict[str, Any]:
    """Parse a USB HID 1.11 report descriptor (short items + safe long-item skip)."""
    usage_page = 0
    report_size = 0
    report_count = 0
    report_id = 0
    global_stack: list[tuple[int, int, int, int]] = []
    local_usages: list[int] = []

    usage_pages: set[int] = set()
    vendor_usage_pages: set[int] = set()
    input_bits: dict[int, int] = {}
    output_bits: dict[int, int] = {}
    feature_bits: dict[int, int] = {}
    collections: list[dict[str, Any]] = []
    warnings: list[str] = []

    i = 0
    n = len(raw)
    while i < n:
        prefix = raw[i]
        # Long item: 0xFE <bDataSize> <bLongItemTag> <data...>
        if prefix == 0xFE:
            if i + 3 > n:
                warnings.append(f"Truncated HID long item at offset {i}")
                break
            data_size = raw[i + 1]
            if i + 3 + data_size > n:
                warnings.append(f"Truncated HID long item payload at offset {i}")
                break
            i += 3 + data_size
            continue

        size_code = prefix & 0x03
        size = 4 if size_code == 3 else size_code
        item_type = (prefix >> 2) & 0x03
        tag = (prefix >> 4) & 0x0F

        if i + 1 + size > n:
            warnings.append(f"Truncated HID short item at offset {i}")
            break

        val = int.from_bytes(raw[i + 1 : i + 1 + size], "little") if size > 0 else 0
        i += 1 + size

        if item_type == 1:  # Global
            if tag == 0x0:  # Usage Page
                usage_page = val
                usage_pages.add(val)
                if val >= 0xFF00:
                    vendor_usage_pages.add(val)
            elif tag == 0x7:  # Report Size
                report_size = val
            elif tag == 0x8:  # Report ID
                report_id = val
            elif tag == 0x9:  # Report Count
                report_count = val
            elif tag == 0xA:  # Push
                global_stack.append((usage_page, report_size, report_count, report_id))
            elif tag == 0xB:  # Pop
                if global_stack:
                    usage_page, report_size, report_count, report_id = global_stack.pop()
                else:
                    warnings.append(f"HID Pop on empty global stack at offset {i}")
        elif item_type == 2:  # Local
            if tag == 0x0:  # Usage
                local_usages.append(val)
        elif item_type == 0:  # Main
            bits = report_size * report_count
            if tag == 0x8:  # Input
                input_bits[report_id] = input_bits.get(report_id, 0) + bits
            elif tag == 0x9:  # Output
                output_bits[report_id] = output_bits.get(report_id, 0) + bits
            elif tag == 0xB:  # Feature
                feature_bits[report_id] = feature_bits.get(report_id, 0) + bits
            elif tag == 0xA:  # Collection
                collections.append(
                    {
                        "type": val,
                        "usage_page": usage_page,
                        "usages": list(local_usages),
                    }
                )
            # Clear local state after every Main item per HID 1.11 §6.2.2.8
            local_usages.clear()

    return {
        "usage_pages": sorted(usage_pages),
        "vendor_usage_pages": sorted(vendor_usage_pages),
        "input_report_ids": sorted(input_bits.keys()),
        "output_report_ids": sorted(output_bits.keys()),
        "feature_report_ids": sorted(feature_bits.keys()),
        "input_report_bytes": {
            rid: (bits + 7) // 8 for rid, bits in sorted(input_bits.items())
        },
        "output_report_bytes": {
            rid: (bits + 7) // 8 for rid, bits in sorted(output_bits.items())
        },
        "feature_report_bytes": {
            rid: (bits + 7) // 8 for rid, bits in sorted(feature_bits.items())
        },
        "collections": collections,
        "warnings": warnings,
    }
