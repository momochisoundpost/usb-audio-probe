from __future__ import annotations

from typing import Optional, Protocol, runtime_checkable

from usb_audio_probe.models import (
    DeviceInfo,
    IsochProbeReport,
    OsStackReport,
    ParsedDescriptors,
)


class UsbTransportError(RuntimeError):
    """Structured USB transport failure carrying a normalized error code."""

    def __init__(self, code: str, message: Optional[str] = None) -> None:
        self.code: str = code
        super().__init__(message if message is not None else code)


@runtime_checkable
class ControlTransport(Protocol):
    """Read-only USB EP0 control-IN transport interface."""

    def control_in(
        self,
        bm_request_type: int,
        b_request: int,
        w_value: int,
        w_index: int,
        length: int,
        timeout_ms: int = 1000,
    ) -> bytes: ...


@runtime_checkable
class ProbeBackend(Protocol):
    """Platform backend contract for device discovery, descriptors, EP0, OS stack, and isoch."""

    def list_devices(self) -> list[DeviceInfo]: ...

    def read_descriptors(
        self,
        vid: int,
        pid: int,
        bus: Optional[int] = None,
        addr: Optional[int] = None,
    ) -> tuple[DeviceInfo, ParsedDescriptors]: ...

    def probe_os_stack(
        self,
        device: DeviceInfo,
        parsed: ParsedDescriptors,
    ) -> OsStackReport: ...

    def open_control_transport(
        self,
        device: DeviceInfo,
        parsed: ParsedDescriptors,
    ) -> Optional[ControlTransport]: ...

    def probe_isoch_streaming(
        self,
        device: DeviceInfo,
        parsed: ParsedDescriptors,
        rates: Optional[list[int]] = None,
        duration_s: float = 1.0,
    ) -> IsochProbeReport: ...
