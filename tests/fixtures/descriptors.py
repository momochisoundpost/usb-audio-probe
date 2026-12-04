from __future__ import annotations

import struct

# Real 421-byte USB Configuration Descriptor captured from Dolphin Sound DS-ORCA MK3
# (VID 0x0D8C, PID 0x0270, REV 0x0104) — copied verbatim from docs/hardware-recon.md line 108.
DS_ORCA_CONFIG_HEX = (
    "0902a50104010080fa080b00030100200009040000010101200009240100020a990000"
    "112402010101000d000000000000400000112402030306000f0203000000004000000c"
    "240305010300090d0000000c2403070101000b0f0000001224060912030000000c0000"
    "000c000000001224060b030f00000000000000000000000008240a0d0707000008240a"
    "0f0307000012240611030f000000000000000000000000102404120201110203000000"
    "0000010007058f0306000409040100000102200b090401010101022000102401010501"
    "010000000203000000000624020102100705030d680001082501000000000009040102"
    "0101022000102401010501010000000203000000000624020103180705030d9c000108"
    "2501000000000009040200000102200609040201010102200010240107050101000000"
    "0203000000000624020102100705810568000108250100000000000904020201010220"
    "0010240107050101000000020300000000062402010318070581059c00010825010000"
    "000000080b03010300000009040300010300000009211101000122300007058403100004"
)


def _wrap_config(body: bytes, num_interfaces: int) -> bytes:
    total_len = 9 + len(body)
    cfg = struct.pack(
        "<BBHBBBBB",
        9,          # bLength
        0x02,       # bDescriptorType = CONFIGURATION
        total_len,  # wTotalLength
        num_interfaces,
        1,          # bConfigurationValue
        0,          # iConfiguration
        0x80,       # bmAttributes (bus powered)
        250,        # bMaxPower (500 mA)
    )
    return cfg + body


def build_uac1_stereo_config() -> bytes:
    """Build a synthetic UAC 1.0 stereo playback configuration descriptor."""
    # AC CS descriptors
    it_usb = struct.pack(
        "<BBBBHBBHBB",
        12, 0x24, 0x02,  # INPUT_TERMINAL
        0x01,            # bTerminalID
        0x0101,          # wTerminalType = USB Streaming
        0x00,            # bAssocTerminal
        2,               # bNrChannels
        0x0003,          # wChannelConfig (L+R)
        0,               # iChannelNames
        0,               # iTerminal
    )
    fu_play = struct.pack(
        "<BBBBBBBBBB",
        10, 0x24, 0x06,  # FEATURE_UNIT
        0x02,            # bUnitID
        0x01,            # bSourceID
        1,               # bControlSize = 1 byte per channel
        0x01,            # bmaControls(0) = Mute
        0x02,            # bmaControls(1) = Volume
        0x02,            # bmaControls(2) = Volume
        0,               # iFeature
    )

    ot_spk = struct.pack(
        "<BBBBHBBB",
        9, 0x24, 0x03,   # OUTPUT_TERMINAL
        0x03,            # bTerminalID
        0x0301,          # wTerminalType = Speaker
        0x00,            # bAssocTerminal
        0x02,            # bSourceID
        0,               # iTerminal
    )
    ac_cs_body = it_usb + fu_play + ot_spk
    ac_header = struct.pack(
        "<BBBHHBB",
        9, 0x24, 0x01,          # HEADER
        0x0100,                 # bcdADC = 1.00
        9 + len(ac_cs_body),    # wTotalLength
        1,                      # bInCollection
        1,                      # baInterfaceNr(1) = IF 1
    )

    # IF 0: Audio Control (UAC 1.0 protocol 0x00)
    if0 = struct.pack("<BBBBBBBBB", 9, 0x04, 0, 0, 0, 0x01, 0x01, 0x00, 0)

    # IF 1 Alt 0: zero-bandwidth Audio Streaming
    if1_alt0 = struct.pack("<BBBBBBBBB", 9, 0x04, 1, 0, 0, 0x01, 0x02, 0x00, 0)

    # IF 1 Alt 1: 16-bit stereo PCM, discrete rates [44100, 48000, 96000]
    if1_alt1 = struct.pack("<BBBBBBBBB", 9, 0x04, 1, 1, 1, 0x01, 0x02, 0x00, 0)
    as_gen = struct.pack(
        "<BBBBBH",
        7, 0x24, 0x01,   # AS_GENERAL
        0x01,            # bTerminalLink
        1,               # bDelay
        0x0001,          # wFormatTag = PCM
    )
    rates = b"".join(r.to_bytes(3, "little") for r in (44100, 48000, 96000))
    fmt_type1 = struct.pack(
        "<BBBBBBBB",
        8 + len(rates), 0x24, 0x02,  # FORMAT_TYPE
        0x01,                        # bFormatType = FORMAT_TYPE_I
        2,                           # bNrChannels
        2,                           # bSubframeSize
        16,                          # bBitResolution
        3,                           # bSamFreqType = 3 discrete rates
    ) + rates
    ep_out = struct.pack(
        "<BBBBHBBB",
        9, 0x05,
        0x01,            # bEndpointAddress = OUT 1
        0x09,            # bmAttributes = Isoch | Adaptive | Data
        388,             # wMaxPacketSize
        1,               # bInterval
        0,               # bRefresh
        0,               # bSynchAddress
    )
    cs_ep = struct.pack(
        "<BBBBBH",
        7, 0x25, 0x01,   # CS_ENDPOINT / EP_GENERAL
        0x01,            # bmAttributes: bit 0 = Sampling Frequency control
        0x01,            # bLockDelayUnits = ms
        4,               # wLockDelay = 4
    )

    body = if0 + ac_header + ac_cs_body + if1_alt0 + if1_alt1 + as_gen + fmt_type1 + ep_out + cs_ep
    return _wrap_config(body, num_interfaces=2)


def build_uac2_xmos_dsd_async_config() -> bytes:
    """Build a synthetic XMOS-style UAC 2.0 Async OUT + Feedback + DSD RAW_DATA + DFU config."""
    # IAD for Audio (IF 0..1)
    iad_audio = struct.pack("<BBBBBBBB", 8, 0x0B, 0, 2, 0x01, 0x00, 0x20, 0)

    # AC Entities:
    # CS 0x29 (Internal clock), CS 0x2A (S/PDIF clock), CX 0x28 (Clock Selector)
    cs_int = struct.pack("<BBBBBBBB", 8, 0x24, 0x0A, 0x29, 0x03, 0x07, 0x00, 0)
    cs_ext = struct.pack("<BBBBBBBB", 8, 0x24, 0x0A, 0x2A, 0x00, 0x05, 0x00, 0)
    cx_sel = struct.pack("<BBBBBBBBB", 9, 0x24, 0x0B, 0x28, 2, 0x29, 0x2A, 0x03, 0)

    # Input Terminal 0x01 (USB Streaming, clock = CX 0x28)
    it_usb = struct.pack(
        "<BBBBHBBBIBHB",
        17, 0x24, 0x02,
        0x01, 0x0101, 0x00, 0x28,
        2, 0x00000003, 0, 0x0000, 0,
    )
    # Extension Unit 0x30 (source = IT 0x01)
    xu_dsp = struct.pack(
        "<BBBBHBBBIBBB",
        16, 0x24, 0x09,
        0x30,
        0x0001,  # wExtensionCode
        1,       # bNrInPins
        0x01,    # baSourceID(1)
        2,       # bNrChannels
        0x00000003,
        0,       # iChannelNames
        0x03,    # bmControls
        0,       # iExtension
    )
    # Output Terminal 0x02 (Speaker, source = XU 0x30, clock = CX 0x28)
    ot_spk = struct.pack(
        "<BBBBHBBBHB",
        12, 0x24, 0x03,
        0x02, 0x0301, 0x00, 0x30, 0x28, 0x0000, 0,
    )

    ac_cs_body = cs_int + cs_ext + cx_sel + it_usb + xu_dsp + ot_spk
    ac_header = struct.pack(
        "<BBBHBHB",
        9, 0x24, 0x01,
        0x0200,
        0x08,  # bCategory = I/O Box
        9 + len(ac_cs_body),
        0x00,
    )

    if0 = struct.pack("<BBBBBBBBB", 9, 0x04, 0, 0, 0, 0x01, 0x01, 0x20, 0)

    # IF 1: Playback Streaming (Alt 0 = 0-BW, Alt 1 = 24-in-32 PCM, Alt 3 = RAW_DATA DSD 32-bit)
    if1_alt0 = struct.pack("<BBBBBBBBB", 9, 0x04, 1, 0, 0, 0x01, 0x02, 0x20, 0)

    if1_alt1 = struct.pack("<BBBBBBBBB", 9, 0x04, 1, 1, 2, 0x01, 0x02, 0x20, 0)
    as_gen_pcm = struct.pack(
        "<BBBBBBIBIB",
        16, 0x24, 0x01,
        0x01,        # bTerminalLink
        0x00,        # bmControls
        0x01,        # bFormatType = Type I
        0x00000001,  # bmFormats = PCM
        2,           # bNrChannels
        0x00000003,  # bmChannelConfig
        0,           # iChannelNames
    )
    fmt_pcm = struct.pack("<BBBBBB", 6, 0x24, 0x02, 0x01, 4, 24)
    ep_out_async = struct.pack("<BBBBHB", 7, 0x05, 0x01, 0x05, 512, 1)  # OUT, Isoch Async Data
    cs_ep_out = struct.pack("<BBBBBBH", 8, 0x25, 0x01, 0x00, 0x00, 0x02, 8)
    ep_fb_in = struct.pack("<BBBBHB", 7, 0x05, 0x81, 0x11, 4, 4)        # IN, Isoch None Explicit Feedback

    if1_alt3 = struct.pack("<BBBBBBBBB", 9, 0x04, 1, 3, 2, 0x01, 0x02, 0x20, 0)
    as_gen_raw = struct.pack(
        "<BBBBBBIBIB",
        16, 0x24, 0x01,
        0x01,        # bTerminalLink
        0x00,
        0x01,        # bFormatType = Type I
        0x80000000,  # bmFormats = RAW_DATA (Native DSD)
        2,
        0x00000003,
        0,
    )
    fmt_raw = struct.pack("<BBBBBB", 6, 0x24, 0x02, 0x01, 4, 32)

    # IF 2: DFU Runtime Interface (Class 0xFE, SubClass 0x01, Protocol 0x01)
    if2_dfu = struct.pack("<BBBBBBBBB", 9, 0x04, 2, 0, 0, 0xFE, 0x01, 0x01, 0)
    dfu_func = struct.pack("<BBBHHH", 9, 0x21, 0x0D, 250, 64, 0x0110)

    body = (
        iad_audio
        + if0 + ac_header + ac_cs_body
        + if1_alt0
        + if1_alt1 + as_gen_pcm + fmt_pcm + ep_out_async + cs_ep_out + ep_fb_in
        + if1_alt3 + as_gen_raw + fmt_raw + ep_out_async + cs_ep_out + ep_fb_in
        + if2_dfu + dfu_func
    )
    return _wrap_config(body, num_interfaces=3)


def build_uac3_stub_config() -> bytes:
    """Build a minimal UAC 3.0 (protocol 0x30) configuration descriptor stub."""
    iad = struct.pack("<BBBBBBBB", 8, 0x0B, 0, 2, 0x01, 0x00, 0x30, 0)
    if0 = struct.pack("<BBBBBBBBB", 9, 0x04, 0, 0, 0, 0x01, 0x01, 0x30, 0)
    # Minimal UAC 3.0 CS_INTERFACE block
    uac3_cs = bytes([6, 0x24, 0x01, 0x00, 0x03, 0x00])
    if1 = struct.pack("<BBBBBBBBB", 9, 0x04, 1, 0, 0, 0x01, 0x02, 0x30, 0)
    return _wrap_config(iad + if0 + uac3_cs + if1, num_interfaces=2)


def build_vendor_hid_report_desc() -> bytes:
    """Build a HID report descriptor with Vendor Usage Page 0xFF00 Feature ID 5 (16B)
    and Consumer Volume Input report ID 1."""
    return bytes([
        # Collection 1: Vendor Usage Page 0xFF00, Feature Report ID 0x05 (16 bytes)
        0x06, 0x00, 0xFF,  # Usage Page (Vendor Defined 0xFF00)
        0x09, 0x01,        # Usage (0x01)
        0xA1, 0x01,        # Collection (Application)
        0x85, 0x05,        #   Report ID (5)
        0x09, 0x02,        #   Usage (0x02)
        0x15, 0x00,        #   Logical Minimum (0)
        0x26, 0xFF, 0x00,  #   Logical Maximum (255)
        0x75, 0x08,        #   Report Size (8)
        0x95, 0x10,        #   Report Count (16) -> 16 bytes
        0xB1, 0x02,        #   Feature (Data, Var, Abs)
        0xC0,              # End Collection
        # Collection 2: Consumer Page 0x0C, Volume Input Report ID 0x01
        0x05, 0x0C,        # Usage Page (Consumer)
        0x09, 0x01,        # Usage (Consumer Control)
        0xA1, 0x01,        # Collection (Application)
        0x85, 0x01,        #   Report ID (1)
        0x09, 0xE9,        #   Usage (Volume Increment)
        0x09, 0xEA,        #   Usage (Volume Decrement)
        0x09, 0xE2,        #   Usage (Mute)
        0x15, 0x00,        #   Logical Minimum (0)
        0x25, 0x01,        #   Logical Maximum (1)
        0x75, 0x01,        #   Report Size (1)
        0x95, 0x03,        #   Report Count (3)
        0x81, 0x02,        #   Input (Data, Var, Abs)
        0x75, 0x05,        #   Report Size (5)
        0x95, 0x01,        #   Report Count (1)
        0x81, 0x03,        #   Input (Const, Var, Abs)
        0xC0,              # End Collection
    ])
