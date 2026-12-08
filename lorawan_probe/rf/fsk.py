"""LoRaWAN FSK (DR7) framing and GFSK modulation. Pure functions.

Bit rate, deviation, sync word, whitening seed and CRC settings follow
RegionAS923.c and the SX126x driver of
https://github.com/Lora-net/LoRaMac-node.
"""

import binascii

import numpy as np

BITRATE = 50_000
DEVIATION_HZ = 25_000
BT = 1.0
PREAMBLE = b"\xaa" * 5
SYNC_WORD = b"\xc1\x94\xc1"
SAMPLE_RATE = 2_000_000

# A real gateway accepts "pn9-reversed" (ff 87 b8 59). The radio drivers only
# set the seed, so they do not show this bit order. The other order stays
# selectable. The first entry is the default.
WHITENING = ("pn9-reversed", "pn9")
DEFAULT_WHITENING = WHITENING[0]


def crc16(data: bytes) -> int:
    """CCITT: polynomial 0x1021, initial value 0x1D0F, inverted."""
    return binascii.crc_hqx(data, 0x1D0F) ^ 0xFFFF


def keystream(length: int, variant: str = DEFAULT_WHITENING) -> bytes:
    """PN9 sequence, x^9 + x^5 + 1, seed 0x1FF."""
    if variant not in WHITENING:
        raise ValueError(f"unknown whitening '{variant}'")
    state = 0x1FF
    out = bytearray()
    for _ in range(length):
        byte = state & 0xFF
        if variant == "pn9-reversed":
            byte = int(f"{byte:08b}"[::-1], 2)
        out.append(byte)
        for _ in range(8):
            bit = (state ^ (state >> 5)) & 1
            state = (state >> 1) | (bit << 8)
    return bytes(out)


def whiten(data: bytes, variant: str = DEFAULT_WHITENING) -> bytes:
    """Whiten or de-whiten (the operation is its own inverse)."""
    return bytes(a ^ b for a, b in zip(data, keystream(len(data), variant)))


def frame(phy_payload: bytes, whitening: str = DEFAULT_WHITENING) -> bytes:
    """Preamble, sync word, then whitened length, payload and CRC."""
    if not 1 <= len(phy_payload) <= 255:
        raise ValueError("the PHY payload must be 1 to 255 bytes")
    body = bytes([len(phy_payload)]) + phy_payload
    body += crc16(body).to_bytes(2, "big")
    return PREAMBLE + SYNC_WORD + whiten(body, whitening)


def modulate(
    data: bytes,
    offset_hz: float,
    sample_rate: int = SAMPLE_RATE,
    amplitude: float = 0.8,
    ramp_s: float = 100e-6,
    lead_s: float = 0.02,
    tail_s: float = 0.2,
) -> np.ndarray:
    """GFSK samples as interleaved signed 8-bit I and Q, MSB first.

    The carrier sits `offset_hz` above the tuned frequency. Silence surrounds
    the burst so the transmitter does not cut it off.
    """
    samples_per_bit = sample_rate // BITRATE
    bits = np.unpackbits(np.frombuffer(data, dtype=np.uint8))
    levels = np.repeat(bits.astype(float) * 2 - 1, samples_per_bit)

    # Gaussian filter with a 3 dB bandwidth of BT * bit rate
    span = 2 * samples_per_bit
    t = np.arange(-span, span + 1) / sample_rate
    bandwidth = BT * BITRATE
    taps = np.exp(-2 * (np.pi * bandwidth * t) ** 2 / np.log(2))
    taps /= taps.sum()

    # The power ramps happen outside the frame, on its first and last level
    ramp = int(round(ramp_s * sample_rate))
    levels = np.pad(levels, ramp + span, mode="edge")
    shaped = np.convolve(levels, taps, mode="valid")

    frequency = offset_hz + DEVIATION_HZ * shaped
    phase = 2 * np.pi * np.cumsum(frequency) / sample_rate
    envelope = np.ones(len(shaped))
    if ramp:
        edge = 0.5 - 0.5 * np.cos(np.pi * np.arange(ramp) / ramp)
        envelope[:ramp] = edge
        envelope[-ramp:] = edge[::-1]
    burst = amplitude * 127 * envelope * np.exp(1j * phase)

    iq = np.zeros(2 * len(burst), dtype=np.int8)
    iq[0::2] = np.round(burst.real)
    iq[1::2] = np.round(burst.imag)
    lead = np.zeros(2 * int(round(lead_s * sample_rate)), dtype=np.int8)
    tail = np.zeros(2 * int(round(tail_s * sample_rate)), dtype=np.int8)
    return np.concatenate([lead, iq, tail])
