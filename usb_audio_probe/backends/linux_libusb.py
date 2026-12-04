from __future__ import annotations

import ctypes
import ctypes.util
import os
import signal
import threading
import time
from typing import Any, Optional

from usb_audio_probe.backends.base import ControlTransport, ProbeBackend, UsbTransportError
from usb_audio_probe.backends.linux_os import collect_linux_os_stack
from usb_audio_probe.descriptors.hid import parse_hid_report_descriptor
from usb_audio_probe.descriptors.parser import parse_config_descriptor
from usb_audio_probe.descriptors.quirks import analyze_architecture
from usb_audio_probe.models import (
    DeviceInfo,
    IsochProbeReport,
    OsStackReport,
    ParsedDescriptors,
)
from usb_audio_probe.probers.isoch import (
    DEFAULT_EP0_TIMEOUT_MS,
    DEFAULT_ISOCH_DRAIN_TIMEOUT_MS,
    CadenceAccumulator,
    run_active_isoch_probe,
    validate_allowed_control_out,
)

# libusb-1.0 constants
LIBUSB_SUCCESS = 0
LIBUSB_ERROR_IO = -1
LIBUSB_ERROR_INVALID_PARAM = -2
LIBUSB_ERROR_ACCESS = -3
LIBUSB_ERROR_NO_DEVICE = -4
LIBUSB_ERROR_NOT_FOUND = -5
LIBUSB_ERROR_BUSY = -6
LIBUSB_ERROR_TIMEOUT = -7
LIBUSB_ERROR_OVERFLOW = -8
LIBUSB_ERROR_PIPE = -9
LIBUSB_ERROR_INTERRUPTED = -10
LIBUSB_ERROR_NO_MEM = -11
LIBUSB_ERROR_NOT_SUPPORTED = -12

LIBUSB_TRANSFER_TYPE_ISOCHRONOUS = 1
LIBUSB_TRANSFER_COMPLETED = 0
LIBUSB_TRANSFER_ERROR = 1
LIBUSB_TRANSFER_TIMED_OUT = 2
LIBUSB_TRANSFER_CANCELLED = 3
LIBUSB_TRANSFER_STALL = 4
LIBUSB_TRANSFER_NO_DEVICE = 5
LIBUSB_TRANSFER_OVERFLOW = 6

LIBUSB_SPEED_MAP = {
    0: "Unknown",
    1: "LowSpeed",
    2: "FullSpeed",
    3: "HighSpeed",
    4: "SuperSpeed",
    5: "SuperSpeedPlus",
}

LIBUSB_ERROR_CODES = {
    LIBUSB_ERROR_IO: "IO_ERROR",
    LIBUSB_ERROR_INVALID_PARAM: "INVALID_PARAM",
    LIBUSB_ERROR_ACCESS: "ACCESS_DENIED",
    LIBUSB_ERROR_NO_DEVICE: "NO_DEVICE",
    LIBUSB_ERROR_NOT_FOUND: "NOT_FOUND",
    LIBUSB_ERROR_BUSY: "BUSY",
    LIBUSB_ERROR_TIMEOUT: "TIMEOUT",
    LIBUSB_ERROR_OVERFLOW: "OVERFLOW",
    LIBUSB_ERROR_PIPE: "STALL",
    LIBUSB_ERROR_INTERRUPTED: "INTERRUPTED",
    LIBUSB_ERROR_NO_MEM: "NO_MEM",
    LIBUSB_ERROR_NOT_SUPPORTED: "NOT_SUPPORTED",
}

# Isoch ring sizing constants
ISOCH_NUM_URBS = 8
ISOCH_HS_PACKETS_PER_URB = 32
ISOCH_FS_PACKETS_PER_URB = 8


class _LibusbDeviceDescriptor(ctypes.Structure):
    _fields_ = [
        ("bLength", ctypes.c_uint8),
        ("bDescriptorType", ctypes.c_uint8),
        ("bcdUSB", ctypes.c_uint16),
        ("bDeviceClass", ctypes.c_uint8),
        ("bDeviceSubClass", ctypes.c_uint8),
        ("bDeviceProtocol", ctypes.c_uint8),
        ("bMaxPacketSize0", ctypes.c_uint8),
        ("idVendor", ctypes.c_uint16),
        ("idProduct", ctypes.c_uint16),
        ("bcdDevice", ctypes.c_uint16),
        ("iManufacturer", ctypes.c_uint8),
        ("iProduct", ctypes.c_uint8),
        ("iSerialNumber", ctypes.c_uint8),
        ("bNumConfigurations", ctypes.c_uint8),
    ]


class _LibusbInterfaceDescriptor(ctypes.Structure):
    _fields_ = [
        ("bLength", ctypes.c_uint8),
        ("bDescriptorType", ctypes.c_uint8),
        ("bInterfaceNumber", ctypes.c_uint8),
        ("bAlternateSetting", ctypes.c_uint8),
        ("bNumEndpoints", ctypes.c_uint8),
        ("bInterfaceClass", ctypes.c_uint8),
        ("bInterfaceSubClass", ctypes.c_uint8),
        ("bInterfaceProtocol", ctypes.c_uint8),
        ("iInterface", ctypes.c_uint8),
        ("endpoint", ctypes.c_void_p),
        ("extra", ctypes.c_void_p),
        ("extra_length", ctypes.c_int),
    ]


class _LibusbInterface(ctypes.Structure):
    _fields_ = [
        ("altsetting", ctypes.POINTER(_LibusbInterfaceDescriptor)),
        ("num_altsetting", ctypes.c_int),
    ]


class _LibusbConfigDescriptor(ctypes.Structure):
    _fields_ = [
        ("bLength", ctypes.c_uint8),
        ("bDescriptorType", ctypes.c_uint8),
        ("wTotalLength", ctypes.c_uint16),
        ("bNumInterfaces", ctypes.c_uint8),
        ("bConfigurationValue", ctypes.c_uint8),
        ("iConfiguration", ctypes.c_uint8),
        ("bmAttributes", ctypes.c_uint8),
        ("MaxPower", ctypes.c_uint8),
        ("interface", ctypes.POINTER(_LibusbInterface)),
        ("extra", ctypes.c_void_p),
        ("extra_length", ctypes.c_int),
    ]


class _LibusbIsoPacketDescriptor(ctypes.Structure):
    _fields_ = [
        ("length", ctypes.c_uint),
        ("actual_length", ctypes.c_uint),
        ("status", ctypes.c_int),
    ]


class _LibusbTransfer(ctypes.Structure):
    pass


_TRANSFER_CB_TYPE = ctypes.CFUNCTYPE(None, ctypes.POINTER(_LibusbTransfer))

_LibusbTransfer._fields_ = [
    ("dev_handle", ctypes.c_void_p),
    ("flags", ctypes.c_uint8),
    ("endpoint", ctypes.c_uint8),
    ("type", ctypes.c_uint8),
    ("timeout", ctypes.c_uint),
    ("status", ctypes.c_int),
    ("length", ctypes.c_int),
    ("actual_length", ctypes.c_int),
    ("callback", _TRANSFER_CB_TYPE),
    ("user_data", ctypes.c_void_p),
    ("buffer", ctypes.c_void_p),
    ("num_iso_packets", ctypes.c_int),
    ("iso_packet_desc", _LibusbIsoPacketDescriptor * 0),
]


class _Timeval(ctypes.Structure):
    _fields_ = [
        ("tv_sec", ctypes.c_long),
        ("tv_usec", ctypes.c_long),
    ]


def _raise_libusb_error(rc: int, context: str) -> None:
    code = LIBUSB_ERROR_CODES.get(rc, f"LIBUSB_ERR_{rc}")
    raise UsbTransportError(code, f"{context}: {code} ({rc})")


def _load_libusb_cdll() -> ctypes.CDLL:
    """Lazily load libusb-1.0.so.0 via ctypes (never called at import time)."""
    candidates: list[str] = ["libusb-1.0.so.0"]
    found = ctypes.util.find_library("usb-1.0")
    if found and found not in candidates:
        candidates.append(found)

    last_err: Optional[Exception] = None
    for name in candidates:
        try:
            lib = ctypes.CDLL(name)
            _configure_libusb_prototypes(lib)
            return lib
        except OSError as exc:
            last_err = exc
    raise UsbTransportError(
        "LIBUSB_UNAVAILABLE",
        f"Could not load libusb-1.0.so.0: {last_err}",
    )


def _configure_libusb_prototypes(lib: ctypes.CDLL) -> None:
    lib.libusb_init.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
    lib.libusb_init.restype = ctypes.c_int

    lib.libusb_exit.argtypes = [ctypes.c_void_p]
    lib.libusb_exit.restype = None

    lib.libusb_get_device_list.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)),
    ]
    lib.libusb_get_device_list.restype = ctypes.c_ssize_t

    lib.libusb_free_device_list.argtypes = [
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_int,
    ]
    lib.libusb_free_device_list.restype = None

    lib.libusb_get_device_descriptor.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(_LibusbDeviceDescriptor),
    ]
    lib.libusb_get_device_descriptor.restype = ctypes.c_int

    lib.libusb_get_active_config_descriptor.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.POINTER(_LibusbConfigDescriptor)),
    ]
    lib.libusb_get_active_config_descriptor.restype = ctypes.c_int

    lib.libusb_get_config_descriptor.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint8,
        ctypes.POINTER(ctypes.POINTER(_LibusbConfigDescriptor)),
    ]
    lib.libusb_get_config_descriptor.restype = ctypes.c_int

    lib.libusb_free_config_descriptor.argtypes = [
        ctypes.POINTER(_LibusbConfigDescriptor),
    ]
    lib.libusb_free_config_descriptor.restype = None

    lib.libusb_get_bus_number.argtypes = [ctypes.c_void_p]
    lib.libusb_get_bus_number.restype = ctypes.c_uint8

    lib.libusb_get_device_address.argtypes = [ctypes.c_void_p]
    lib.libusb_get_device_address.restype = ctypes.c_uint8

    lib.libusb_get_device_speed.argtypes = [ctypes.c_void_p]
    lib.libusb_get_device_speed.restype = ctypes.c_int

    lib.libusb_open.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    lib.libusb_open.restype = ctypes.c_int

    lib.libusb_close.argtypes = [ctypes.c_void_p]
    lib.libusb_close.restype = None

    lib.libusb_get_string_descriptor_ascii.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint8,
        ctypes.c_char_p,
        ctypes.c_int,
    ]
    lib.libusb_get_string_descriptor_ascii.restype = ctypes.c_int

    lib.libusb_kernel_driver_active.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.libusb_kernel_driver_active.restype = ctypes.c_int

    lib.libusb_detach_kernel_driver.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.libusb_detach_kernel_driver.restype = ctypes.c_int

    lib.libusb_attach_kernel_driver.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.libusb_attach_kernel_driver.restype = ctypes.c_int

    lib.libusb_claim_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.libusb_claim_interface.restype = ctypes.c_int

    lib.libusb_release_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.libusb_release_interface.restype = ctypes.c_int

    lib.libusb_set_interface_alt_setting.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_int,
    ]
    lib.libusb_set_interface_alt_setting.restype = ctypes.c_int

    lib.libusb_control_transfer.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint8,
        ctypes.c_uint8,
        ctypes.c_uint16,
        ctypes.c_uint16,
        ctypes.c_void_p,
        ctypes.c_uint16,
        ctypes.c_uint,
    ]
    lib.libusb_control_transfer.restype = ctypes.c_int

    lib.libusb_alloc_transfer.argtypes = [ctypes.c_int]
    lib.libusb_alloc_transfer.restype = ctypes.POINTER(_LibusbTransfer)

    lib.libusb_free_transfer.argtypes = [ctypes.POINTER(_LibusbTransfer)]
    lib.libusb_free_transfer.restype = None

    lib.libusb_submit_transfer.argtypes = [ctypes.POINTER(_LibusbTransfer)]
    lib.libusb_submit_transfer.restype = ctypes.c_int

    lib.libusb_cancel_transfer.argtypes = [ctypes.POINTER(_LibusbTransfer)]
    lib.libusb_cancel_transfer.restype = ctypes.c_int

    lib.libusb_handle_events_timeout_completed.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(_Timeval),
        ctypes.POINTER(ctypes.c_int),
    ]
    lib.libusb_handle_events_timeout_completed.restype = ctypes.c_int


def _get_iso_packet_array(
    transfer_ptr: ctypes.POINTER(_LibusbTransfer), num_packets: int
) -> ctypes.Array[_LibusbIsoPacketDescriptor]:
    base_addr = ctypes.addressof(transfer_ptr.contents)
    arr_addr = base_addr + _LibusbTransfer.iso_packet_desc.offset
    return (_LibusbIsoPacketDescriptor * num_packets).from_address(arr_addr)


def _device_has_audio_interface(lib: Any, dev: Any) -> bool:
    """Return True if the libusb device's active (or first) config exposes an Audio (0x01) interface."""
    cfg_ptr = ctypes.POINTER(_LibusbConfigDescriptor)()
    rc = lib.libusb_get_active_config_descriptor(dev, ctypes.byref(cfg_ptr))
    if rc != LIBUSB_SUCCESS:
        if hasattr(lib, "libusb_get_config_descriptor"):
            rc = lib.libusb_get_config_descriptor(dev, 0, ctypes.byref(cfg_ptr))
        if rc != LIBUSB_SUCCESS:
            return False
    if not cfg_ptr:
        return False
    try:
        cfg = cfg_ptr.contents
        for if_idx in range(cfg.bNumInterfaces):
            iface = cfg.interface[if_idx]
            for alt_idx in range(iface.num_altsetting):
                if iface.altsetting[alt_idx].bInterfaceClass == 0x01:
                    return True
        return False
    finally:
        lib.libusb_free_config_descriptor(cfg_ptr)


class LibusbControlTransport:
    """Read-only EP0 control-IN transport backed by libusb-1.0 with interface claim/reattach."""

    def __init__(
        self,
        lib: ctypes.CDLL,
        ctx: ctypes.c_void_p,
        handle: ctypes.c_void_p,
        interfaces: Optional[list[int]] = None,
    ) -> None:
        self._lib = lib
        self._ctx = ctx
        self._handle = handle
        self._interfaces = sorted(set(interfaces)) if interfaces else []
        self._detached_interfaces: list[int] = []
        self._claimed_interfaces: list[int] = []
        self._stop_requested = False
        self._closed = False
        self._prev_sigint: Any = None
        self._prev_sigterm: Any = None
        self._signals_installed = False

        if self._interfaces:
            self._install_signal_handlers()
            try:
                for if_num in self._interfaces:
                    active = self._lib.libusb_kernel_driver_active(self._handle, if_num)
                    if active == 1:
                        rc = self._lib.libusb_detach_kernel_driver(self._handle, if_num)
                        if rc != LIBUSB_SUCCESS:
                            _raise_libusb_error(rc, f"detach kernel driver IF {if_num}")
                        self._detached_interfaces.append(if_num)
                    rc = self._lib.libusb_claim_interface(self._handle, if_num)
                    if rc != LIBUSB_SUCCESS:
                        _raise_libusb_error(rc, f"claim interface IF {if_num}")
                    self._claimed_interfaces.append(if_num)
            except Exception:
                self.close()
                raise

    def _install_signal_handlers(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            return
        try:
            self._prev_sigint = signal.getsignal(signal.SIGINT)
            self._prev_sigterm = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGINT, self._handle_signal)
            signal.signal(signal.SIGTERM, self._handle_signal)
            self._signals_installed = True
        except (ValueError, OSError):
            self._signals_installed = False

    def _restore_signal_handlers(self) -> None:
        if not self._signals_installed:
            return
        try:
            if self._prev_sigint is not None:
                signal.signal(signal.SIGINT, self._prev_sigint)
            if self._prev_sigterm is not None:
                signal.signal(signal.SIGTERM, self._prev_sigterm)
        except (ValueError, OSError):
            pass
        self._signals_installed = False

    def _handle_signal(self, signum: int, frame: Any) -> None:
        if self._stop_requested or self._closed:
            return
        self._stop_requested = True
        raise KeyboardInterrupt(f"Signal {signum} received during EP0 control probe")

    def control_in(
        self,
        bm_request_type: int,
        b_request: int,
        w_value: int,
        w_index: int,
        length: int,
        timeout_ms: int = DEFAULT_EP0_TIMEOUT_MS,
    ) -> bytes:
        if self._closed:
            raise UsbTransportError("CLOSED", "libusb handle is closed")
        buf = ctypes.create_string_buffer(max(1, length))
        rc = self._lib.libusb_control_transfer(
            self._handle,
            bm_request_type,
            b_request,
            w_value,
            w_index,
            ctypes.byref(buf),
            length,
            timeout_ms,
        )
        if rc < 0:
            _raise_libusb_error(rc, "libusb_control_transfer(IN)")
        return buf.raw[:rc]

    def close(self) -> None:
        if self._closed:
            return
        self._stop_requested = True
        self._closed = True
        try:
            for if_num in reversed(self._claimed_interfaces):
                try:
                    self._lib.libusb_release_interface(self._handle, if_num)
                except Exception:  # noqa: BLE001
                    pass
            for if_num in reversed(self._detached_interfaces):
                try:
                    self._lib.libusb_attach_kernel_driver(self._handle, if_num)
                except Exception:  # noqa: BLE001
                    pass
        finally:
            if self._handle:
                self._lib.libusb_close(self._handle)
                self._handle = None
            if self._ctx:
                self._lib.libusb_exit(self._ctx)
                self._ctx = None
            self._restore_signal_handlers()

    def __enter__(self) -> LibusbControlTransport:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()


class LibusbIsochSession:
    """Live libusb-1.0 IsochSession with 8-URB async ring and signal-safe kernel reattach."""

    def __init__(
        self,
        lib: ctypes.CDLL,
        ctx: ctypes.c_void_p,
        handle: ctypes.c_void_p,
        interfaces: list[int],
    ) -> None:
        self._lib = lib
        self._ctx = ctx
        self._handle = handle
        self._interfaces = sorted(set(interfaces))
        self._detached_interfaces: list[int] = []
        self._claimed_interfaces: list[int] = []
        self._streaming_interfaces: set[int] = set()
        self._stop_requested = False
        self._closed = False
        self._prev_sigint: Any = None
        self._prev_sigterm: Any = None
        self._signals_installed = False

        self._install_signal_handlers()
        try:
            for if_num in self._interfaces:
                active = self._lib.libusb_kernel_driver_active(self._handle, if_num)
                if active == 1:
                    rc = self._lib.libusb_detach_kernel_driver(self._handle, if_num)
                    if rc != LIBUSB_SUCCESS:
                        _raise_libusb_error(rc, f"detach kernel driver IF {if_num}")
                    self._detached_interfaces.append(if_num)
                rc = self._lib.libusb_claim_interface(self._handle, if_num)
                if rc != LIBUSB_SUCCESS:
                    _raise_libusb_error(rc, f"claim interface IF {if_num}")
                self._claimed_interfaces.append(if_num)
        except Exception:
            self.close()
            raise

    def _install_signal_handlers(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            return
        try:
            self._prev_sigint = signal.getsignal(signal.SIGINT)
            self._prev_sigterm = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGINT, self._handle_signal)
            signal.signal(signal.SIGTERM, self._handle_signal)
            self._signals_installed = True
        except (ValueError, OSError):
            self._signals_installed = False

    def _restore_signal_handlers(self) -> None:
        if not self._signals_installed:
            return
        try:
            if self._prev_sigint is not None:
                signal.signal(signal.SIGINT, self._prev_sigint)
            if self._prev_sigterm is not None:
                signal.signal(signal.SIGTERM, self._prev_sigterm)
        except (ValueError, OSError):
            pass
        self._signals_installed = False

    def _handle_signal(self, signum: int, frame: Any) -> None:
        if self._stop_requested or self._closed:
            return
        self._stop_requested = True
        raise KeyboardInterrupt(f"Signal {signum} received during active isoch probe")

    def set_interface(self, if_num: int, alt: int) -> None:
        if self._closed:
            raise UsbTransportError("CLOSED", "isoch session is closed")
        rc = self._lib.libusb_set_interface_alt_setting(self._handle, if_num, alt)
        if rc != LIBUSB_SUCCESS:
            _raise_libusb_error(rc, f"set_interface(IF {if_num}, alt {alt})")
        if alt != 0:
            self._streaming_interfaces.add(if_num)

    def control_in(
        self,
        bm_request_type: int,
        b_request: int,
        w_value: int,
        w_index: int,
        length: int,
        timeout_ms: int = DEFAULT_EP0_TIMEOUT_MS,
    ) -> bytes:
        if self._closed:
            raise UsbTransportError("CLOSED", "isoch session is closed")
        buf = ctypes.create_string_buffer(max(1, length))
        rc = self._lib.libusb_control_transfer(
            self._handle,
            bm_request_type,
            b_request,
            w_value,
            w_index,
            ctypes.byref(buf),
            length,
            timeout_ms,
        )
        if rc < 0:
            _raise_libusb_error(rc, "libusb_control_transfer(IN)")
        return buf.raw[:rc]

    def control_out_allowed(
        self,
        bm_request_type: int,
        b_request: int,
        w_value: int,
        w_index: int,
        data: bytes,
        timeout_ms: int = DEFAULT_EP0_TIMEOUT_MS,
    ) -> int:
        if self._closed:
            raise UsbTransportError("CLOSED", "isoch session is closed")
        validate_allowed_control_out(bm_request_type, b_request, w_value, w_index, data)
        buf = ctypes.create_string_buffer(data, len(data))
        rc = self._lib.libusb_control_transfer(
            self._handle,
            bm_request_type,
            b_request,
            w_value,
            w_index,
            ctypes.byref(buf),
            len(data),
            timeout_ms,
        )
        if rc < 0:
            _raise_libusb_error(rc, "libusb_control_transfer(OUT)")
        return rc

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
    ) -> dict[str, Any]:
        """Run an 8-URB async isochronous ring (32 uframes/URB HS or 8 frames/URB FS)."""
        if self._closed:
            raise UsbTransportError("CLOSED", "isoch session is closed")

        packets_per_urb = (
            ISOCH_HS_PACKETS_PER_URB
            if uframes_per_sec >= 8000
            else ISOCH_FS_PACKETS_PER_URB
        )
        cadence = CadenceAccumulator(sample_rate, uframes_per_sec)
        fill_byte = 0x00 if out_payload_byte is None else (out_payload_byte & 0xFF)
        out_fb = max(1, frame_bytes)
        in_fb = max(1, in_frame_bytes if in_frame_bytes is not None else frame_bytes)

        stats: dict[str, Any] = {
            "packets_submitted": 0,
            "packets_completed": 0,
            "zero_length_packets": 0,
            "non_zero_audio_packets": 0,
            "total_bytes": 0,
            "total_frames": 0,
            "out_total_frames": 0,
            "in_total_frames": 0,
            "min_packet_bytes": None,
            "max_packet_bytes": None,
            "measured_rate_hz": None,
            "feedback_packets": [],
        }

        active_transfers: dict[int, dict[str, Any]] = {}
        inflight = 0
        stopping = False
        callbacks: list[Any] = []
        start_time = time.monotonic()
        end_time = start_time + max(0.05, float(duration_s))

        def _prepare_out_urb(entry: dict[str, Any]) -> None:
            xfer = entry["xfer"]
            buf = entry["buf"]
            iso_arr = _get_iso_packet_array(xfer, packets_per_urb)
            total_len = 0
            for i in range(packets_per_urb):
                pkt_len = min(out_mps, cadence.next_frames() * out_fb)
                iso_arr[i].length = pkt_len
                iso_arr[i].actual_length = 0
                iso_arr[i].status = 0
                total_len += pkt_len
            ctypes.memset(ctypes.addressof(buf), fill_byte, total_len)
            xfer.contents.length = total_len

        def _prepare_in_urb(entry: dict[str, Any], mps: int, pkt_count: int) -> None:
            xfer = entry["xfer"]
            iso_arr = _get_iso_packet_array(xfer, pkt_count)
            for i in range(pkt_count):
                iso_arr[i].length = mps
                iso_arr[i].actual_length = 0
                iso_arr[i].status = 0
            xfer.contents.length = mps * pkt_count

        def _on_complete(xfer_ptr: ctypes.POINTER(_LibusbTransfer)) -> None:
            nonlocal inflight
            key = ctypes.addressof(xfer_ptr.contents)
            entry = active_transfers.get(key)
            if entry is None:
                return
            entry["inflight"] = False
            inflight -= 1
            role = entry["role"]
            pkt_count = entry["pkt_count"]
            iso_arr = _get_iso_packet_array(xfer_ptr, pkt_count)
            raw_buf = entry["buf"].raw

            offset = 0
            for i in range(pkt_count):
                pkt = iso_arr[i]
                actual = int(pkt.actual_length)
                if role == "fb":
                    if pkt.status == LIBUSB_TRANSFER_COMPLETED and actual >= 3:
                        stats["feedback_packets"].append(raw_buf[offset : offset + actual])
                elif pkt.status == LIBUSB_TRANSFER_COMPLETED:
                    stats["packets_completed"] += 1
                    if actual == 0:
                        stats["zero_length_packets"] += 1
                    else:
                        stats["non_zero_audio_packets"] += 1
                        stats["total_bytes"] += actual
                        role_fb = in_fb if role == "in" else out_fb
                        pkt_frames = actual // role_fb
                        if role == "in":
                            stats["in_total_frames"] += pkt_frames
                        else:
                            stats["out_total_frames"] += pkt_frames
                        if (
                            stats["min_packet_bytes"] is None
                            or actual < stats["min_packet_bytes"]
                        ):
                            stats["min_packet_bytes"] = actual
                        if (
                            stats["max_packet_bytes"] is None
                            or actual > stats["max_packet_bytes"]
                        ):
                            stats["max_packet_bytes"] = actual
                offset += int(pkt.length)

            if not stopping and not self._stop_requested and time.monotonic() < end_time:
                if role == "out":
                    _prepare_out_urb(entry)
                elif role == "in":
                    _prepare_in_urb(entry, in_mps, pkt_count)
                elif role == "fb":
                    _prepare_in_urb(entry, fb_mps, pkt_count)
                rc = self._lib.libusb_submit_transfer(xfer_ptr)
                if rc == LIBUSB_SUCCESS:
                    entry["inflight"] = True
                    inflight += 1
                    if role != "fb":
                        stats["packets_submitted"] += pkt_count

        cb_func = _TRANSFER_CB_TYPE(_on_complete)
        callbacks.append(cb_func)

        def _alloc_and_submit(role: str, ep: int, mps: int, pkt_count: int) -> None:
            nonlocal inflight
            for _ in range(ISOCH_NUM_URBS):
                xfer = self._lib.libusb_alloc_transfer(pkt_count)
                if not xfer:
                    raise UsbTransportError("NO_MEM", "libusb_alloc_transfer failed")
                buf = ctypes.create_string_buffer(max(1, mps * pkt_count))
                xfer.contents.dev_handle = self._handle
                xfer.contents.endpoint = ep
                xfer.contents.type = LIBUSB_TRANSFER_TYPE_ISOCHRONOUS
                xfer.contents.timeout = DEFAULT_ISOCH_DRAIN_TIMEOUT_MS
                xfer.contents.buffer = ctypes.addressof(buf)
                xfer.contents.num_iso_packets = pkt_count
                xfer.contents.callback = cb_func
                entry = {
                    "role": role,
                    "xfer": xfer,
                    "buf": buf,
                    "pkt_count": pkt_count,
                    "inflight": False,
                }
                active_transfers[ctypes.addressof(xfer.contents)] = entry
                if role == "out":
                    _prepare_out_urb(entry)
                else:
                    _prepare_in_urb(entry, mps, pkt_count)
                rc = self._lib.libusb_submit_transfer(xfer)
                if rc != LIBUSB_SUCCESS:
                    _raise_libusb_error(rc, f"libusb_submit_transfer({role} EP 0x{ep:02X})")
                entry["inflight"] = True
                inflight += 1
                if role != "fb":
                    stats["packets_submitted"] += pkt_count

        try:
            if out_ep is not None and out_mps > 0:
                _alloc_and_submit("out", out_ep, out_mps, packets_per_urb)
            if in_ep is not None and in_mps > 0:
                _alloc_and_submit("in", in_ep, in_mps, packets_per_urb)
            if fb_ep is not None and fb_mps > 0:
                _alloc_and_submit("fb", fb_ep, fb_mps, max(1, packets_per_urb // 4))

            tv = _Timeval(0, 20_000)  # 20 ms poll slice
            while not self._stop_requested and time.monotonic() < end_time and inflight > 0:
                self._lib.libusb_handle_events_timeout_completed(
                    self._ctx, ctypes.byref(tv), None
                )
        finally:
            stopping = True
            for entry in active_transfers.values():
                if entry["inflight"]:
                    self._lib.libusb_cancel_transfer(entry["xfer"])

            drain_deadline = time.monotonic() + (DEFAULT_ISOCH_DRAIN_TIMEOUT_MS / 1000.0)
            drain_tv = _Timeval(0, 20_000)
            while inflight > 0 and time.monotonic() < drain_deadline:
                self._lib.libusb_handle_events_timeout_completed(
                    self._ctx, ctypes.byref(drain_tv), None
                )

            for entry in active_transfers.values():
                if not entry["inflight"]:
                    self._lib.libusb_free_transfer(entry["xfer"])
            active_transfers.clear()

        elapsed = max(0.001, time.monotonic() - start_time)
        if in_ep is not None:
            primary_frames = stats["in_total_frames"]
        else:
            primary_frames = stats["out_total_frames"]
        stats["total_frames"] = primary_frames
        if primary_frames > 0:
            stats["measured_rate_hz"] = primary_frames / elapsed
        return stats

    def close(self) -> None:
        if self._closed:
            return
        self._stop_requested = True
        self._closed = True
        try:
            for if_num in sorted(self._streaming_interfaces):
                try:
                    self._lib.libusb_set_interface_alt_setting(self._handle, if_num, 0)
                except Exception:  # noqa: BLE001
                    pass
            for if_num in reversed(self._claimed_interfaces):
                try:
                    self._lib.libusb_release_interface(self._handle, if_num)
                except Exception:  # noqa: BLE001
                    pass
            for if_num in reversed(self._detached_interfaces):
                try:
                    self._lib.libusb_attach_kernel_driver(self._handle, if_num)
                except Exception:  # noqa: BLE001
                    pass
        finally:
            if self._handle:
                self._lib.libusb_close(self._handle)
                self._handle = None
            if self._ctx:
                self._lib.libusb_exit(self._ctx)
                self._ctx = None
            self._restore_signal_handlers()

    def __enter__(self) -> LibusbIsochSession:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()


class LinuxLibusbBackend:
    """Linux ProbeBackend backed by lazily-loaded libusb-1.0.so.0 + /proc/asound & sysfs."""

    def __init__(self) -> None:
        self._lib: Optional[ctypes.CDLL] = None

    def _ensure_libusb(self) -> ctypes.CDLL:
        if self._lib is None:
            self._lib = _load_libusb_cdll()
        return self._lib

    def _open_matching_device(
        self,
        vid: int,
        pid: int,
        bus: Optional[int] = None,
        addr: Optional[int] = None,
    ) -> tuple[ctypes.CDLL, ctypes.c_void_p, ctypes.c_void_p, DeviceInfo]:
        lib = self._ensure_libusb()
        ctx = ctypes.c_void_p()
        rc = lib.libusb_init(ctypes.byref(ctx))
        if rc != LIBUSB_SUCCESS:
            _raise_libusb_error(rc, "libusb_init")

        dev_list = ctypes.POINTER(ctypes.c_void_p)()
        count = lib.libusb_get_device_list(ctx, ctypes.byref(dev_list))
        if count < 0:
            lib.libusb_exit(ctx)
            _raise_libusb_error(int(count), "libusb_get_device_list")

        found_result: Optional[tuple[ctypes.CDLL, ctypes.c_void_p, ctypes.c_void_p, DeviceInfo]] = None
        try:
            for i in range(count):
                dev = dev_list[i]
                desc = _LibusbDeviceDescriptor()
                if lib.libusb_get_device_descriptor(dev, ctypes.byref(desc)) != LIBUSB_SUCCESS:
                    continue
                if desc.idVendor != vid or desc.idProduct != pid:
                    continue
                dev_bus = int(lib.libusb_get_bus_number(dev))
                dev_addr = int(lib.libusb_get_device_address(dev))
                if bus is not None and dev_bus != bus:
                    continue
                if addr is not None and dev_addr != addr:
                    continue

                handle = ctypes.c_void_p()
                rc = lib.libusb_open(dev, ctypes.byref(handle))
                if rc != LIBUSB_SUCCESS:
                    _raise_libusb_error(rc, f"libusb_open({vid:04X}:{pid:04X})")

                speed_code = lib.libusb_get_device_speed(dev)
                info = DeviceInfo(
                    vid=desc.idVendor,
                    pid=desc.idProduct,
                    bcd_device=desc.bcdDevice,
                    bcd_usb=desc.bcdUSB,
                    speed=LIBUSB_SPEED_MAP.get(speed_code, "Unknown"),
                    device_class=desc.bDeviceClass,
                    device_subclass=desc.bDeviceSubClass,
                    device_protocol=desc.bDeviceProtocol,
                    max_packet_size0=desc.bMaxPacketSize0,
                    manufacturer=self._read_ascii_string(lib, handle, desc.iManufacturer),
                    product=self._read_ascii_string(lib, handle, desc.iProduct),
                    serial=self._read_ascii_string(lib, handle, desc.iSerialNumber),
                    bus=dev_bus,
                    address=dev_addr,
                )
                found_result = (lib, ctx, handle, info)
                break
        except Exception:
            lib.libusb_free_device_list(dev_list, 1)
            lib.libusb_exit(ctx)
            raise

        lib.libusb_free_device_list(dev_list, 1)
        if found_result is not None:
            return found_result
        lib.libusb_exit(ctx)
        raise UsbTransportError("NO_DEVICE", f"USB device {vid:04X}:{pid:04X} not found")

    @staticmethod
    def _read_ascii_string(
        lib: ctypes.CDLL, handle: ctypes.c_void_p, index: int
    ) -> Optional[str]:
        if index == 0:
            return None
        buf = ctypes.create_string_buffer(256)
        rc = lib.libusb_get_string_descriptor_ascii(handle, index, buf, len(buf))
        if rc <= 0:
            return None
        return buf.raw[:rc].decode("ascii", errors="replace").strip()

    def list_devices(self) -> list[DeviceInfo]:
        lib = self._ensure_libusb()
        ctx = ctypes.c_void_p()
        rc = lib.libusb_init(ctypes.byref(ctx))
        if rc != LIBUSB_SUCCESS:
            _raise_libusb_error(rc, "libusb_init")

        dev_list = ctypes.POINTER(ctypes.c_void_p)()
        count = lib.libusb_get_device_list(ctx, ctypes.byref(dev_list))
        if count < 0:
            lib.libusb_exit(ctx)
            _raise_libusb_error(int(count), "libusb_get_device_list")

        devices: list[DeviceInfo] = []
        try:
            for i in range(count):
                dev = dev_list[i]
                desc = _LibusbDeviceDescriptor()
                if lib.libusb_get_device_descriptor(dev, ctypes.byref(desc)) != LIBUSB_SUCCESS:
                    continue
                if not _device_has_audio_interface(lib, dev):
                    continue
                speed_code = lib.libusb_get_device_speed(dev)
                info = DeviceInfo(
                    vid=desc.idVendor,
                    pid=desc.idProduct,
                    bcd_device=desc.bcdDevice,
                    bcd_usb=desc.bcdUSB,
                    speed=LIBUSB_SPEED_MAP.get(speed_code, "Unknown"),
                    device_class=desc.bDeviceClass,
                    device_subclass=desc.bDeviceSubClass,
                    device_protocol=desc.bDeviceProtocol,
                    max_packet_size0=desc.bMaxPacketSize0,
                    bus=int(lib.libusb_get_bus_number(dev)),
                    address=int(lib.libusb_get_device_address(dev)),
                )
                handle = ctypes.c_void_p()
                if lib.libusb_open(dev, ctypes.byref(handle)) == LIBUSB_SUCCESS:
                    try:
                        info.manufacturer = self._read_ascii_string(
                            lib, handle, desc.iManufacturer
                        )
                        info.product = self._read_ascii_string(
                            lib, handle, desc.iProduct
                        )
                        info.serial = self._read_ascii_string(
                            lib, handle, desc.iSerialNumber
                        )
                    finally:
                        lib.libusb_close(handle)
                devices.append(info)
        finally:
            lib.libusb_free_device_list(dev_list, 1)
            lib.libusb_exit(ctx)
        return devices

    def read_descriptors(
        self,
        vid: int,
        pid: int,
        bus: Optional[int] = None,
        addr: Optional[int] = None,
    ) -> tuple[DeviceInfo, ParsedDescriptors]:
        lib, ctx, handle, info = self._open_matching_device(vid, pid, bus=bus, addr=addr)
        transport = LibusbControlTransport(lib, ctx, handle)
        try:
            # Standard GET_DESCRIPTOR: Device (0x0100) and Configuration (0x0200)
            raw_dev = transport.control_in(0x80, 0x06, 0x0100, 0, 18)
            cfg_hdr = transport.control_in(0x80, 0x06, 0x0200, 0, 9)
            total_len = int.from_bytes(cfg_hdr[2:4], "little") if len(cfg_hdr) >= 4 else 9
            raw_cfg = transport.control_in(0x80, 0x06, 0x0200, 0, total_len)

            parsed = parse_config_descriptor(raw_cfg)
            parsed.raw_device_hex = raw_dev.hex()

            # Collect USB string descriptors (1..31 + any explicitly referenced indices)
            str_indices: set[int] = set(range(1, 32))
            if len(raw_dev) >= 17:
                for idx in (raw_dev[14], raw_dev[15], raw_dev[16]):
                    if idx > 0:
                        str_indices.add(idx)
            off = 0
            while off + 2 <= len(raw_cfg):
                blen = raw_cfg[off]
                btype = raw_cfg[off + 1]
                if blen < 2 or off + blen > len(raw_cfg):
                    break
                if btype == 0x02 and blen >= 7 and raw_cfg[off + 6] > 0:
                    str_indices.add(raw_cfg[off + 6])
                elif btype == 0x04 and blen >= 9 and raw_cfg[off + 8] > 0:
                    str_indices.add(raw_cfg[off + 8])
                elif btype == 0x0B and blen >= 8 and raw_cfg[off + 7] > 0:
                    str_indices.add(raw_cfg[off + 7])
                off += blen

            strings: dict[int, str] = {}
            for idx in sorted(str_indices):
                val = self._read_ascii_string(lib, handle, idx)
                if val:
                    strings[idx] = val
            parsed.strings = strings
            if len(raw_dev) >= 17:
                if not info.manufacturer and raw_dev[14] in strings:
                    info.manufacturer = strings[raw_dev[14]]
                if not info.product and raw_dev[15] in strings:
                    info.product = strings[raw_dev[15]]
                if not info.serial and raw_dev[16] in strings:
                    info.serial = strings[raw_dev[16]]

            # Fetch & parse HID Report Descriptors (GET_DESCRIPTOR 0x2200) per HID interface
            for hid_if in parsed.hid_interfaces:
                self._fetch_hid_report_descriptor(lib, handle, transport, hid_if)

            return info, parsed
        finally:
            transport.close()

    @staticmethod
    def _fetch_hid_report_descriptor(
        lib: Any,
        handle: ctypes.c_void_p,
        transport: LibusbControlTransport,
        hid_if: Any,
    ) -> None:
        report_len = 4096
        hid_desc = hid_if.parsed_caps.get("hid_descriptor")
        if isinstance(hid_desc, dict):
            for sub in hid_desc.get("descriptors", []):
                if isinstance(sub, dict) and sub.get("type") == 0x22 and sub.get("length", 0) > 0:
                    report_len = int(sub["length"])
                    break

        detached = False
        claimed = False
        if_num = hid_if.if_num
        try:
            active = lib.libusb_kernel_driver_active(handle, if_num)
            if active == 1:
                rc = lib.libusb_detach_kernel_driver(handle, if_num)
                if rc != LIBUSB_SUCCESS:
                    _raise_libusb_error(rc, f"detach kernel driver HID IF {if_num}")
                detached = True
            rc = lib.libusb_claim_interface(handle, if_num)
            if rc != LIBUSB_SUCCESS:
                _raise_libusb_error(rc, f"claim HID IF {if_num}")
            claimed = True

            raw_hid = transport.control_in(0x81, 0x06, 0x2200, if_num, report_len)
            if raw_hid:
                hid_if.raw_descriptor_hex = raw_hid.hex()
                hid_if.source = "raw_descriptor"
                hid_if.parsed_caps.update(parse_hid_report_descriptor(raw_hid))
        except Exception as exc:  # noqa: BLE001
            hid_if.error = str(exc)
        finally:
            if claimed:
                try:
                    lib.libusb_release_interface(handle, if_num)
                except Exception:  # noqa: BLE001
                    pass
            if detached:
                try:
                    lib.libusb_attach_kernel_driver(handle, if_num)
                except Exception:  # noqa: BLE001
                    pass

    def probe_os_stack(
        self,
        device: DeviceInfo,
        parsed: ParsedDescriptors,
    ) -> OsStackReport:
        return collect_linux_os_stack(device.vid, device.pid)

    def open_control_transport(
        self,
        device: DeviceInfo,
        parsed: ParsedDescriptors,
    ) -> Optional[ControlTransport]:
        lib, ctx, handle, _ = self._open_matching_device(
            device.vid, device.pid, bus=device.bus, addr=device.address
        )
        if_nums = sorted(
            {
                *parsed.ac_interfaces,
                *(hid.if_num for hid in parsed.hid_interfaces),
                *(
                    int(dfu["if_num"])
                    for dfu in parsed.dfu_interfaces
                    if isinstance(dfu.get("if_num"), int)
                ),
            }
        )
        return LibusbControlTransport(lib, ctx, handle, interfaces=if_nums)

    def probe_isoch_streaming(
        self,
        device: DeviceInfo,
        parsed: ParsedDescriptors,
        rates: Optional[list[int]] = None,
        duration_s: float = 1.0,
    ) -> IsochProbeReport:
        if hasattr(os, "geteuid") and os.geteuid() != 0:
            return IsochProbeReport(
                executed=False,
                skip_reason="Active isochronous probing requires root privileges on Linux",
            )

        try:
            lib, ctx, handle, _ = self._open_matching_device(
                device.vid, device.pid, bus=device.bus, addr=device.address
            )
        except UsbTransportError as exc:
            return IsochProbeReport(
                executed=False,
                skip_reason=f"Could not open USB device for isoch probe: {exc.code}",
            )

        summary = analyze_architecture(device, parsed)
        if_nums = sorted(
            {
                *parsed.ac_interfaces,
                *(iface.if_num for iface in parsed.audio_interfaces),
            }
        )
        drift_s = int(max(0, round(duration_s)))
        with LibusbIsochSession(lib, ctx, handle, if_nums) as session:
            return run_active_isoch_probe(
                session,
                parsed,
                summary,
                speed=device.speed,
                rates=rates,
                drift_seconds=drift_s,
            )


assert isinstance(LinuxLibusbBackend(), ProbeBackend)
