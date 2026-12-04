from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

SCHEMA_VERSION = "1.0"


@dataclass
class RawDescriptorBlock:
    offset: int = 0
    length: int = 0
    desc_type: int = 0
    desc_subtype: Optional[int] = None
    interface_num: Optional[int] = None
    alt_setting: Optional[int] = None
    raw_hex: str = ""
    note: Optional[str] = None


@dataclass
class DeviceInfo:
    vid: int = 0
    pid: int = 0
    bcd_device: int = 0
    bcd_usb: int = 0
    speed: str = "Unknown"
    device_class: int = 0
    device_subclass: int = 0
    device_protocol: int = 0
    max_packet_size0: int = 0
    manufacturer: Optional[str] = None
    product: Optional[str] = None
    serial: Optional[str] = None
    bus: Optional[int] = None
    address: Optional[int] = None
    port_path: Optional[str] = None
    instance_id: Optional[str] = None


@dataclass
class AudioEndpoint:
    address: int = 0
    direction: str = ""
    attributes: int = 0
    transfer_type: str = "isoch"
    sync_type: str = ""
    usage_type: str = ""
    max_packet_size: int = 0
    interval: int = 0
    refresh: int = 0
    synch_address: int = 0
    is_feedback: bool = False
    cs_attributes: int = 0
    cs_controls: int = 0
    lock_delay_units: int = 0
    lock_delay: int = 0
    raw_hex: str = ""


@dataclass
class AudioInterface:
    if_num: int = 0
    alt_setting: int = 0
    interface_class: int = 1
    subclass: int = 2
    protocol: int = 0
    name: Optional[str] = None
    direction: str = ""
    terminal_link: Optional[int] = None
    delay: Optional[int] = None
    format_type: Optional[int] = None
    format_tag: Optional[int] = None
    formats_bm: Optional[int] = None
    channels: int = 0
    channel_config: int = 0
    subslot_size: int = 0
    bit_resolution: int = 0
    sample_rates: list[int] = field(default_factory=list)
    continuous_rate_min: Optional[int] = None
    continuous_rate_max: Optional[int] = None
    endpoints: list[AudioEndpoint] = field(default_factory=list)
    raw_blocks: list[RawDescriptorBlock] = field(default_factory=list)


@dataclass
class TopologyEntity:
    unit_id: int = 0
    kind: str = ""
    uac_version: str = "2.0"
    if_num: Optional[int] = None
    name: Optional[str] = None
    terminal_type: Optional[int] = None
    assoc_terminal: Optional[int] = None
    clock_id: Optional[int] = None
    source_ids: list[int] = field(default_factory=list)
    channels: Optional[int] = None
    channel_config: Optional[int] = None
    clock_attributes: Optional[int] = None
    controls: dict[str, Any] = field(default_factory=dict)
    bma_controls: list[int] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)
    raw_hex: str = ""


@dataclass
class TopologyEdge:
    source_id: int = 0
    target_id: int = 0
    kind: str = "audio"
    label: Optional[str] = None


@dataclass
class HidInterfaceInfo:
    if_num: int = 0
    alt_setting: int = 0
    subclass: int = 0
    protocol: int = 0
    name: Optional[str] = None
    source: str = "raw_descriptor"
    raw_descriptor_hex: Optional[str] = None
    parsed_caps: dict[str, Any] = field(default_factory=dict)
    endpoints: list[AudioEndpoint] = field(default_factory=list)
    error: Optional[str] = None


@dataclass
class ParsedDescriptors:
    uac_version: str = "unknown"
    ac_bcd_adc: int = 0
    raw_device_hex: str = ""
    raw_config_hex: str = ""
    raw_bos_hex: Optional[str] = None
    raw_qualifier_hex: Optional[str] = None
    strings: dict[int, str] = field(default_factory=dict)
    ac_interfaces: list[int] = field(default_factory=list)
    audio_interfaces: list[AudioInterface] = field(default_factory=list)
    entities: list[TopologyEntity] = field(default_factory=list)
    edges: list[TopologyEdge] = field(default_factory=list)
    hid_interfaces: list[HidInterfaceInfo] = field(default_factory=list)
    midi_interfaces: list[dict[str, Any]] = field(default_factory=list)
    dfu_interfaces: list[dict[str, Any]] = field(default_factory=list)
    vendor_interfaces: list[dict[str, Any]] = field(default_factory=list)
    unknown_descriptors: list[RawDescriptorBlock] = field(default_factory=list)
    parse_warnings: list[str] = field(default_factory=list)


@dataclass
class ChipsetGuess:
    family: str = ""
    confidence: str = "low"
    reasons: list[str] = field(default_factory=list)


@dataclass
class DsdCapability:
    mode: str = ""
    if_num: int = 0
    alt_setting: int = 0
    max_dsd_rate: Optional[str] = None
    notes: str = ""


@dataclass
class ArchitectureSummary:
    uac_version: str = "unknown"
    streaming_architecture: str = ""
    playback_channels: int = 0
    capture_channels: int = 0
    max_sample_rate_hz: int = 0
    max_bit_depth: int = 0
    chipset_guesses: list[ChipsetGuess] = field(default_factory=list)
    dsd_capabilities: list[DsdCapability] = field(default_factory=list)
    hidden_features: list[str] = field(default_factory=list)
    quirks: list[str] = field(default_factory=list)


@dataclass
class Ep0ControlResult:
    unit_id: Optional[int] = None
    unit_kind: str = ""
    if_num: Optional[int] = None
    ep_address: Optional[int] = None
    control_name: str = ""
    control_selector: int = 0
    channel: int = 0
    request_type: str = ""
    status: str = "ok"
    error: Optional[str] = None
    raw_hex: Optional[str] = None
    decoded_value: Any = None


@dataclass
class Ep0ProbeReport:
    transport: str = "none"
    vendor_probe_enabled: bool = False
    results: list[Ep0ControlResult] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


@dataclass
class FeedbackStats:
    ep_address: int = 0
    format: str = "unknown"
    packet_bytes: Optional[int] = None
    samples: int = 0
    min_hz: Optional[float] = None
    max_hz: Optional[float] = None
    mean_hz: Optional[float] = None
    jitter_ppm: Optional[float] = None
    raw_samples_hex: list[str] = field(default_factory=list)
    quirks: list[str] = field(default_factory=list)


@dataclass
class IsochStreamResult:
    if_num: int = 0
    alt_setting: int = 0
    direction: str = ""
    sample_rate: int = 0
    payload_mode: str = "pcm_silence"
    status: str = "ok"
    error: Optional[str] = None
    settle_ms: Optional[float] = None
    packets_submitted: int = 0
    packets_completed: int = 0
    zero_length_packets: int = 0
    non_zero_audio_packets: int = 0
    total_bytes: int = 0
    total_frames: int = 0
    min_packet_bytes: Optional[int] = None
    max_packet_bytes: Optional[int] = None
    measured_rate_hz: Optional[float] = None
    feedback: Optional[FeedbackStats] = None


@dataclass
class IsochProbeReport:
    executed: bool = False
    skip_reason: Optional[str] = None
    streams: list[IsochStreamResult] = field(default_factory=list)
    full_duplex_rate_hz: Optional[int] = None
    full_duplex_duration_s: Optional[float] = None
    full_duplex_drift_ppm: Optional[float] = None
    clock_switches: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class OsStackReport:
    os_name: str = ""
    elevated: bool = False
    bound_drivers: dict[str, str] = field(default_factory=dict)
    alsa_cards: list[dict[str, Any]] = field(default_factory=list)
    ks_filters: list[dict[str, Any]] = field(default_factory=list)
    wasapi_endpoints: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


@dataclass
class ProbeDossier:
    schema_version: str = SCHEMA_VERSION
    generated_at: str = ""
    tool_version: str = "0.1.0"
    host_os: str = ""
    probe_mode: str = ""
    device: DeviceInfo = field(default_factory=DeviceInfo)
    descriptors: ParsedDescriptors = field(default_factory=ParsedDescriptors)
    architecture: Optional[ArchitectureSummary] = None
    ep0: Optional[Ep0ProbeReport] = None
    isoch: Optional[IsochProbeReport] = None
    os_stack: Optional[OsStackReport] = None
