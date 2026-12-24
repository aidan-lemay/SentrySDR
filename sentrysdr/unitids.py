"""Analog in-band unit IDs: Motorola MDC1200 and GE-Star.

Both are short data bursts in an analog FM call. The detector spools the call's audio
and scans it in overlapping blocks when the call ends, returning every distinct unit ID
heard. A target with both formats off builds no detector and costs nothing.
"""
from __future__ import annotations

import math
import sys
import tempfile
from array import array

RATE = 16_000
SCAN_BLOCK_SECONDS = 4.0
SCAN_OVERLAP_SECONDS = 1.0
SPOOL_MEMORY_BYTES = 2 * 1024 * 1024
GE_STAR_FORMATS = tuple("ABCDEFGHIJKLMNOP")

# MDC1200: 1200 baud, XOR-precoded 1200/1800 Hz FFSK.
_MDC_BAUD = 1200.0
_MDC_PERIOD = RATE / _MDC_BAUD
_MDC_SYNC_BYTES = (0x07, 0x09, 0x2A, 0x44, 0x6F)
_MDC_SYNC = tuple((byte >> (7 - bit)) & 1 for byte in _MDC_SYNC_BYTES for bit in range(8))
_MDC_SYNC_VALUE = int("".join(str(bit) for bit in _MDC_SYNC), 2)
_MDC_MASK = (1 << 40) - 1


def _wave(freq: float, count: int) -> tuple[list[float], list[float]]:
    return ([math.cos(2 * math.pi * freq * n / RATE) for n in range(count)],
            [math.sin(2 * math.pi * freq * n / RATE) for n in range(count)])


# 1200 and 1800 Hz repeat every 80 samples at 16 kHz; 1600 Hz repeats every 10.
_MDC1200 = _wave(1200.0, 80)
_MDC1800 = _wave(1800.0, 80)
_GE1600 = _wave(1600.0, 10)


def clean_ge_star_format(value) -> str:
    """A GE-Star format letter A through P; B is the industry default."""
    if value in (None, ""):
        return "B"
    letter = str(value).strip().upper()
    if letter not in GE_STAR_FORMATS:
        raise ValueError("GE-Star format must be A through P")
    return letter


def _samples(raw: bytes | bytearray) -> array:
    samples = array("h")
    samples.frombytes(bytes(raw[: len(raw) & ~1]))
    if sys.byteorder == "big":
        samples.byteswap()
    return samples


def _prefix(samples, wave: tuple[list[float], list[float]]) -> tuple[list[float], list[float]]:
    cos, sin = wave
    period = len(cos)
    real = [0.0] * (len(samples) + 1)
    imag = [0.0] * (len(samples) + 1)
    ri = ii = 0.0
    for n, value in enumerate(samples):
        ri += value * cos[n % period]
        ii += value * sin[n % period]
        real[n + 1], imag[n + 1] = ri, ii
    return real, imag


def _mdc_crc(data: bytes) -> int:
    """Reflected CRC-16/CCITT over the four header bytes, as MDC1200 sends it."""
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8408 if crc & 1 else crc >> 1
    return crc ^ 0xFFFF


def _mdc_payload(bits: list[int]) -> bytes | None:
    if len(bits) < 112:
        return None
    deinterleaved = [bits[j * 16 + i] for i in range(16) for j in range(7)]
    data = bytearray(14)
    for index in range(14):
        value = 0
        for bit in range(8):
            if deinterleaved[index * 8 + bit]:
                value |= 1 << bit
        data[index] = value
    if _mdc_crc(data[:4]) != (data[5] << 8 | data[4]):
        return None
    return bytes(data)


def decode_mdc_events(samples) -> list[tuple[float, str]]:
    """Find every distinct MDC1200 frame in these 16 kHz samples, with its approximate time."""
    count = len(samples)
    if count < 80:
        return []
    p12r, p12i = _prefix(samples, _MDC1200)
    p18r, p18i = _prefix(samples, _MDC1800)
    max_bits = int(count / _MDC_PERIOD) + 1
    found: list[tuple[float, str]] = []
    seen: set[str] = set()
    for offset in range(int(math.ceil(_MDC_PERIOD))):
        starts = [int(round(offset + k * _MDC_PERIOD)) for k in range(max_bits + 1)]
        for polarity in (0, 1):
            data: list[int] = []
            previous = 0
            for start, end in zip(starts, starts[1:]):
                if end > count or end <= start:
                    break
                r12 = p12r[end] - p12r[start]
                i12 = p12i[end] - p12i[start]
                r18 = p18r[end] - p18r[start]
                i18 = p18i[end] - p18i[start]
                is_1800 = (r18 * r18 + i18 * i18) > (r12 * r12 + i12 * i12)
                xorb = int(is_1800 != bool(polarity))
                previous ^= xorb
                data.append(previous)
            if len(data) < 152:
                continue
            window = 0
            for index, bit in enumerate(data):
                window = ((window << 1) | bit) & _MDC_MASK
                if index < 39:
                    continue
                distance = (window ^ _MDC_SYNC_VALUE).bit_count()
                if distance > 5 and 40 - distance > 5:
                    continue
                payload_bits = data[index + 1:index + 1 + 112]
                if distance > 5:  # inverted sync: the payload is inverted too
                    payload_bits = [1 - bit for bit in payload_bits]
                payload = _mdc_payload(payload_bits)
                if payload is None:
                    continue
                unit = (payload[2] << 8) | payload[3]
                if unit:
                    ident = str(unit)
                    if ident not in seen:
                        seen.add(ident)
                        found.append((round((offset + (index - 39) * _MDC_PERIOD) / RATE, 2), ident))
    found.sort(key=lambda item: item[0])
    return found


def decode_mdc(samples) -> str | None:
    """Find an MDC1200 frame in these 16 kHz samples and return its unit ID."""
    found = decode_mdc_events(samples)
    return found[0][1] if found else None


_GE_SYNC = (0, 1, 1, 1, 0)
_GE_SYNC_INVERTED = (0, 1, 1, 0, 1)


def _sync_kind(bits: list[int], at: int) -> bool | None:
    """False for a normal sync, True for an inverted one, None if neither."""
    if at + 5 > len(bits):
        return None
    chunk = bits[at:at + 5]
    normal = sum(a != b for a, b in zip(chunk, _GE_SYNC))
    inverted = sum(a != b for a, b in zip(chunk, _GE_SYNC_INVERTED))
    if normal == 0:
        return False
    if inverted == 0:
        return True
    if normal == 1 and inverted > 1:
        return False
    if inverted == 1 and normal > 1:
        return True
    return None


def _ge_star_id(raw: int, t1: int, t2: int, s1: int, fmt: str) -> int | None:
    if fmt == "A":
        value = raw
    elif fmt == "B":
        value = raw + (8192 if t1 else 0) + (4096 if t2 else 0) + (2048 if s1 else 0)
    elif fmt == "C":
        value = raw + (4096 if t1 else 0) + (8192 if t2 else 0) + (2048 if s1 else 0)
    elif fmt == "D":
        value = raw + (4096 if t1 else 0) + (2048 if t2 else 0) + (8192 if s1 else 0)
    elif fmt in ("E", "F"):
        value = raw + (2048 if t1 else 0)
    elif fmt in ("G", "H"):
        value = raw + (4096 if t1 else 0) + (2048 if s1 else 0)
    elif fmt in ("I", "J", "K", "L"):
        value = raw + (2048 if s1 else 0)
    else:  # M through P: 11-bit ID only
        value = raw
    return value if 0 < value <= 16383 else None


def decode_ge_star_events(samples, fmt: str = "B") -> list[tuple[float, str]]:
    """Find every distinct GE-Star burst in these samples, with its approximate time."""
    count = len(samples)
    if count < 40:
        return []
    fmt = clean_ge_star_format(fmt)
    pre_r, pre_i = _prefix(samples, _GE1600)
    found: list[tuple[float, str]] = []
    seen: set[str] = set()
    for offset in range(40):
        for polarity in (0, 1):
            windows = []
            start = offset
            while start + 40 <= count:
                windows.append((pre_r[start + 40] - pre_r[start], pre_i[start + 40] - pre_i[start]))
                start += 40
            if len(windows) < 100:
                continue
            bits = []
            for first, second in zip(windows, windows[1:]):
                flipped = (first[0] * second[0] + first[1] * second[1]) < 0
                bits.append((1 if flipped else 0) ^ polarity)
            limit = len(bits) - 96 - 5 + 1
            for at in range(max(0, limit)):
                if _sync_kind(bits, at) is None:
                    continue
                ids = []
                raws = []
                data_halves = []
                inverted_flags = []
                valid = True
                for message in range(3):
                    pos = at + message * 32
                    inverted = _sync_kind(bits, pos)
                    if inverted is None:
                        valid = False
                        break
                    inverted_flags.append(inverted)
                    id_bits = bits[pos + 5:pos + 16]
                    if inverted:
                        id_bits = [1 - bit for bit in id_bits]
                    raw = int("".join(str(bit) for bit in id_bits), 2)
                    t1, t2, s1 = bits[pos + 16], bits[pos + 17], bits[pos + 18]
                    unit = _ge_star_id(raw, t1, t2, s1, fmt)
                    if unit is None:
                        valid = False
                        break
                    ids.append(unit)
                    raws.append(raw)
                    data_halves.append(bits[pos + 16:pos + 32])
                if not valid:
                    continue
                # Three full messages must repeat the same data half, with the last two sync
                # bits and ID inverted every other message, followed by the half sync.
                if len(set(inverted_flags)) < 2:
                    continue
                if not all(half == data_halves[0] for half in data_halves[1:]):
                    continue
                final_pos = at + 96
                if final_pos + 16 > len(bits):
                    continue
                final_inverted = _sync_kind(bits, final_pos)
                if final_inverted is None or final_inverted == inverted_flags[-1]:
                    continue
                final_bits = bits[final_pos + 5:final_pos + 16]
                if final_inverted:
                    final_bits = [1 - bit for bit in final_bits]
                final_raw = int("".join(str(bit) for bit in final_bits), 2)
                if final_raw != raws[0] or not all(raw == raws[0] for raw in raws[1:]):
                    continue
                for value in ids:
                    if ids.count(value) >= 2:
                        ident = str(value)
                        if ident not in seen:
                            seen.add(ident)
                            found.append((round((offset + at * 40) / RATE, 2), ident))
                        break
    found.sort(key=lambda item: item[0])
    return found


def decode_ge_star(samples, fmt: str = "B") -> str | None:
    """Find a GE-Star burst in these 16 kHz samples and return its unit ID."""
    found = decode_ge_star_events(samples, fmt)
    return found[0][1] if found else None


class Detector:
    """Spools one call's audio and decodes every distinct enabled unit ID at call end."""

    def __init__(self, mdc: bool = False, ge_star: bool = False, ge_star_format: str = "B"):
        self.mdc = bool(mdc)
        self.ge_star = bool(ge_star)
        self.ge_star_format = clean_ge_star_format(ge_star_format)
        self.audio = tempfile.SpooledTemporaryFile(max_size=SPOOL_MEMORY_BYTES) if self.mdc or self.ge_star else None
        self.finished: list[str] | None = None

    def feed(self, chunk: bytes) -> None:
        if self.audio is None or self.finished is not None or not chunk:
            return
        self.audio.write(chunk)

    def finish_all(self) -> list[str]:
        if self.audio is None:
            return []
        if self.finished is not None:
            return list(self.finished)
        block_samples = int(SCAN_BLOCK_SECONDS * RATE)
        step_samples = block_samples - int(SCAN_OVERLAP_SECONDS * RATE)
        found: dict[str, float] = {}
        position = 0
        while True:
            self.audio.seek(position * 2)
            raw = self.audio.read(block_samples * 2)
            if len(raw) < 2:
                break
            samples = _samples(raw)
            offset = position / RATE
            if self.mdc:
                for at, ident in decode_mdc_events(samples):
                    when = offset + at
                    if ident not in found or when < found[ident]:
                        found[ident] = when
            if self.ge_star:
                for at, ident in decode_ge_star_events(samples, self.ge_star_format):
                    when = offset + at
                    if ident not in found or when < found[ident]:
                        found[ident] = when
            if len(samples) < block_samples:
                break
            position += step_samples
        self.audio.close()
        self.audio = None
        self.finished = [ident for ident, _ in sorted(found.items(), key=lambda item: (item[1], item[0]))]
        return list(self.finished)

    def finish(self) -> str | None:
        found = self.finish_all()
        return found[0] if found else None
