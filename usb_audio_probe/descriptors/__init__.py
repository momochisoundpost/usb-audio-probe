from __future__ import annotations

from usb_audio_probe.descriptors.hid import parse_hid_report_descriptor
from usb_audio_probe.descriptors.parser import parse_config_descriptor
from usb_audio_probe.descriptors.uac1 import (
    parse_uac1_ac_descriptor,
    parse_uac1_as_descriptor,
)
from usb_audio_probe.descriptors.uac2 import (
    parse_uac2_ac_descriptor,
    parse_uac2_as_descriptor,
)

__all__ = [
    "parse_config_descriptor",
    "parse_hid_report_descriptor",
    "parse_uac1_ac_descriptor",
    "parse_uac1_as_descriptor",
    "parse_uac2_ac_descriptor",
    "parse_uac2_as_descriptor",
]
