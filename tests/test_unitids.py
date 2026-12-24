"""MDC1200 and GE-Star unit ID decoding from analog FM audio."""
from __future__ import annotations

import math
import random
from array import array

import pytest

from sentrysdr import unitids

RATE = 16_000


def _mdc_crc(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8408 if crc & 1 else crc >> 1
    return crc ^ 0xFFFF


def mdc_samples(unit: int, *, offset: int = 0, noise: int = 0, invert: bool = False, seed: int = 1) -> list[int]:
    payload = bytearray(14)
    payload[0], payload[1] = 0x01, 0x00
    payload[2], payload[3] = (unit >> 8) & 0xFF, unit & 0xFF
    crc = _mdc_crc(payload[:4])
    payload[4], payload[5] = crc & 0xFF, (crc >> 8) & 0xFF
    data_bits = [(payload[i] >> j) & 1 for i in range(14) for j in range(8)]
    interleaved = [0] * 112
    for index, bit in enumerate(data_bits):
        interleaved[(index % 7) * 16 + index // 7] = bit
    leader = bytes([0x55] * 7 + [0x07, 0x09, 0x2A, 0x44, 0x6F])
    bits = [(byte >> (7 - k)) & 1 for byte in leader for k in range(8)] + interleaved
    tones = []
    previous = 0
    for bit in bits:
        tones.append(1 if bit != previous else 0)
        previous = bit
    phase_starts = []
    phase = 0.0
    for tone in tones:
        phase_starts.append(phase)
        frequency = (1200.0 if tone else 1800.0) if invert else (1800.0 if tone else 1200.0)
        phase += 2 * math.pi * frequency / 1200.0
    signal = []
    total = int(len(tones) / 1200.0 * RATE)
    for n in range(total):
        t = n / RATE
        bit = min(int(t * 1200.0), len(tones) - 1)
        frequency = (1200.0 if tones[bit] else 1800.0) if invert else (1800.0 if tones[bit] else 1200.0)
        sample_phase = phase_starts[bit] + 2 * math.pi * frequency * (t - bit / 1200.0)
        signal.append(int(20_000 * math.sin(sample_phase)))
    rng = random.Random(seed)
    samples = [0] * offset + signal + [0] * offset
    if noise:
        samples = [max(-32768, min(32767, value + rng.randint(-noise, noise))) for value in samples]
    return samples


def _ge_star_bits(unit: int, fmt: str) -> tuple[int, int, int, int]:
    raw = unit & 0x7FF
    if fmt == "A" or fmt in "MNOP":
        return raw, 0, 0, 0
    if fmt == "B":
        return raw, int(bool(unit & 8192)), int(bool(unit & 4096)), int(bool(unit & 2048))
    if fmt == "C":
        return raw, int(bool(unit & 4096)), int(bool(unit & 8192)), int(bool(unit & 2048))
    if fmt == "D":
        return raw, int(bool(unit & 4096)), int(bool(unit & 2048)), int(bool(unit & 8192))
    if fmt in "EF":
        return raw, int(bool(unit & 2048)), 0 if fmt == "E" else 1, 0
    if fmt in "GH":
        return raw, int(bool(unit & 4096)), 0 if fmt == "G" else 1, int(bool(unit & 2048))
    tags = {"I": (0, 0), "J": (0, 1), "K": (1, 0), "L": (1, 1)}[fmt]
    return raw, tags[0], tags[1], int(bool(unit & 2048))


def ge_star_samples(unit: int, fmt: str = "B", *, offset: int = 0, noise: int = 0, seed: int = 2) -> list[int]:
    raw, t1, t2, s1 = _ge_star_bits(unit, fmt)
    id_bits = [(raw >> (10 - index)) & 1 for index in range(11)]
    sync = [0, 1, 1, 1, 0]
    data = [t1, t2, s1] + [0] * 13
    bits: list[int] = [1] * 16
    for message in range(3):
        inverted = message % 2 == 1
        sync_bits = sync[:3] + [1 - sync[3], 1 - sync[4]] if inverted else sync
        id_bits_message = [1 - bit for bit in id_bits] if inverted else id_bits
        bits.extend(sync_bits + id_bits_message + data)
    inverted = True  # the trailing half message alternates after the third full message
    sync_bits = sync[:3] + [1 - sync[3], 1 - sync[4]] if inverted else sync
    id_bits_message = [1 - bit for bit in id_bits] if inverted else id_bits
    bits.extend(sync_bits + id_bits_message)
    samples = []
    phase = 0.0
    for bit in bits:
        if bit:
            phase += math.pi
        for n in range(40):
            samples.append(int(20_000 * math.sin(phase + 2 * math.pi * 1600.0 * n / RATE)))
    rng = random.Random(seed)
    samples = [0] * offset + samples + [0] * offset
    if noise:
        samples = [max(-32768, min(32767, value + rng.randint(-noise, noise))) for value in samples]
    return samples


def pcm(samples: list[int]) -> bytes:
    return array("h", samples).tobytes()


@pytest.mark.parametrize("invert", [False, True])
def test_mdc_decoder_reads_unit_id(invert):
    samples = mdc_samples(456, offset=173, noise=400, invert=invert)
    assert unitids.decode_mdc(samples) == "456"


def test_mdc_decoder_ignores_silence():
    assert unitids.decode_mdc([0] * 8000) is None


@pytest.mark.parametrize("fmt,unit", [("B", 12345), ("A", 1234), ("E", 3000), ("G", 5000), ("I", 2500), ("M", 1500)])
def test_ge_star_decoder_reads_unit_id_formats(fmt, unit):
    samples = ge_star_samples(unit, fmt, offset=211, noise=400)
    assert unitids.decode_ge_star(samples, fmt) == str(unit)


def test_ge_star_decoder_ignores_silence():
    assert unitids.decode_ge_star([0] * 8000, "B") is None


def test_unit_id_decoders_ignore_noise_and_voice():
    rng = random.Random(3)
    noise = [rng.randint(-3000, 3000) for _ in range(RATE)]
    voice = [int(6000 * math.sin(2 * math.pi * 300 * n / RATE) + 3000 * math.sin(2 * math.pi * 900 * n / RATE))
             for n in range(RATE)]
    assert unitids.decode_mdc(noise) is None and unitids.decode_ge_star(noise) is None
    assert unitids.decode_mdc(voice) is None and unitids.decode_ge_star(voice) is None


def test_unit_id_detector_toggles():
    mdc = pcm(mdc_samples(456))
    ge_star = pcm(ge_star_samples(12345, "B"))

    detector = unitids.Detector(mdc=True, ge_star=False)
    detector.feed(mdc)
    assert detector.finish() == "456"

    detector = unitids.Detector(mdc=False, ge_star=True)
    detector.feed(ge_star)
    assert detector.finish() == "12345"

    detector = unitids.Detector(mdc=True, ge_star=True)
    detector.feed(ge_star)
    assert detector.finish() == "12345"

    detector = unitids.Detector(mdc=False, ge_star=False)
    detector.feed(mdc)
    assert detector.finish() is None


def test_detector_collects_two_mdc_bursts_in_one_recording():
    audio = pcm(mdc_samples(24, offset=400, noise=200)) + pcm(mdc_samples(4369, offset=400, noise=200))
    detector = unitids.Detector(mdc=True)
    for start in range(0, len(audio), 4096):
        detector.feed(audio[start:start + 4096])
    assert detector.finish_all() == ["24", "4369"]


def test_detector_returns_each_distinct_mdc_id_once():
    audio = pcm(mdc_samples(456)) + pcm(mdc_samples(456))
    detector = unitids.Detector(mdc=True)
    detector.feed(audio)
    assert detector.finish_all() == ["456"]
