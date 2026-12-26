"""Supervises the external radio tools: one worker per configured SDR serial.

Call detection relies on rtl_fm writing nothing while its squelch is closed
(verified on real hardware): a gap longer than ``hang_seconds`` ends the call.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import signal
import sys
import tempfile
import time
import uuid
from array import array
from pathlib import Path
from typing import Awaitable, Callable

from . import aio
from . import acars, capabilities, feeds, pipelines, sdr, subaudible, toneouts, unitids
from .config import Config

log = logging.getLogger("sentrysdr.engine")

READ_SIZE = 4096
HEARD_MAX = 300  # the status line's share of a source row
HEARD_PUBLISH_SECONDS = 1.0  # dsd-fme prints a sync every ~180 ms; the browser needs far fewer
DATA_EVENT_MAX = 500  # one decoded data message's text
DATA_HEADERS = ("Network Status Broadcast", "RFSS Status Broadcast", "Adjacent Status Broadcast",
                "Synchronization Broadcast", "System Information", "Identifier Update", "MFID")
RESTART_MIN = 2.0
RESTART_MAX = 60.0
PRESENCE_SECONDS = 3.0  # how often a running SDR checks its stick is still plugged in
UNPLUGGED = ("SDR not connected", "SDR disconnected")
AIS_EXPIRY_SECONDS = 900
SQUELCH_STUCK_SECONDS = 600
SQUELCH_STUCK_WARNING = "Squelch has been open for over 10 minutes. If nothing is transmitting, measure this SDR and raise its squelch."
MEASURE_SECONDS = 6.0
MEASURE_ATTEMPTS = 3
DETECT_SECONDS = 8.0
FEED_CHECK_EVERY = 5  # ADS-B loop turns (2 s each) between feed connection checks
RTL_TCP_CHECK_SECONDS = 2.0  # how often an rtl_tcp worker looks for a connected program
# Signs that a stick didn't open cleanly: USB timeouts (-7), librtlsdr resetting it,
# or a setup step failing. Seen on real hardware after a tool was killed without
# closing the stick. It may then send nothing, which looks the same as a closed squelch.
USB_FAULT_MARKERS = ("failed with -7", "Resetting device", "Failed to set")
# A tool prints these as it exits, and the errors that follow them are normal.
EXIT_MARKERS = ("User cancel", "Signal caught")
# librtlsdr prints these when the kernel won't give it USB buffer memory: every SDR on a host
# shares the usbfs_memory_mb limit (16 MB by default), so the last tool to start fails with
# "lost device" though nothing is wrong with the stick.
USBFS_MARKERS = ("Failed to submit transfer", "usbfs_memory_mb")
USBFS_FAULT = ("couldn't get USB buffer memory: this host's limit is used up by its other SDRs. "
               "Raise usbfs_memory_mb (README, \"USB buffer memory\").")
TAIL_LINES = 5
FAULT_LENGTH = 300
RESET_SETTLE_SECONDS = 3.0
# Sticks opening at the same moment compete on the USB bus: on every hub tested, four opening
# together took up to 4.8 s and hit USB timeouts and hub port resets, and one at a time never did.
# So the SDRs on one machine start this far apart, each after the last has finished opening (about 1.2 s).
START_GAP_SECONDS = 1.5
RESET_RESTART_GAP = 60.0  # at most one automatic restart a minute, so a stick that always resets can't loop
# Changing any of these restarts the tool: they are read when it starts. Volume and the tone filter are read live,
# and names are only labels.
RADIO_KEYS = ("kind", "frequency_hz", "modulation", "squelch", "gain_db", "ppm", "channels", "feeds", "feeder_uuid", "rtl_tcp_port",
              "rate", "multi", "uat_in")
MULTI_STATUS_SECONDS = 1.0  # how often a multi-channel SDR's levels are published
LOAD_SMOOTHING = 0.05  # each block's share of the processing load figure: a few seconds' average
LOAD_PUBLISH_SECONDS = 1.0  # how often a worker's processing load is published
MULTI_READ_TIMEOUT = 5.0  # rtl_sdr sends a block every 50 ms or so; this long with nothing means it's stuck


def multi_layout(spec: dict | None) -> tuple | None:
    """What needs a retune on a multi-channel SDR. Squelch, volume and names change without one."""
    if not spec or spec.get("kind") != "multi":
        return None
    return (spec["frequency_hz"], spec["rate"], spec.get("gain_db"), spec.get("ppm"),
            tuple((c["target_id"], c["frequency_hz"], c["modulation"]) for c in spec["multi"]))


class MultiViewer:
    """The web tuner on a recording multi-channel SDR: listeners pick their own channel in its span.

    Commands come from the tuner hub, on the event loop, and wait here until the recording loop
    applies them between blocks. Nothing a viewer sends can move the SDR.
    """

    MAX_LISTENERS = 16

    def __init__(self):
        self.pending: list[dict] = []
        self.watching = False

    def command(self, message: dict) -> None:
        if message.get("op") in ("sync", "listen", "leave") and len(self.pending) < 256:
            self.pending.append(message)  # centre, rate and gain are ignored: the channels decide those

    def apply(self, dsp, clean_settings) -> None:
        """Bring the DSP's viewer receivers in line with what the hub asked for. Keys are ("view", listener)."""
        pending, self.pending = self.pending, []
        for message in pending:
            op = message.get("op")
            if op == "sync":
                self.watching = bool(message.get("watching"))
                wanted = {}
                for key, raw in list((message.get("listeners") or {}).items())[: self.MAX_LISTENERS]:
                    settings = clean_settings(raw) if isinstance(raw, dict) and str(key).isdigit() else None
                    if settings is not None:
                        wanted[("view", int(key))] = settings
                for key in [k for k in dsp.receivers if isinstance(k, tuple) and k not in wanted]:
                    dsp.leave(key)
                for key, settings in wanted.items():
                    if key not in dsp.receivers or dsp.receivers[key].settings != settings:
                        dsp.listen(key, settings)
            elif op == "listen" and isinstance(message.get("listener"), int):
                settings = clean_settings(message)
                viewers = sum(1 for k in dsp.receivers if isinstance(k, tuple))
                key = ("view", message["listener"])
                if settings is not None and (key in dsp.receivers or viewers < self.MAX_LISTENERS):
                    dsp.listen(key, settings)
            elif op == "leave":
                dsp.leave(("view", message.get("listener")))


class Resampler:
    """Linear interpolation to exactly PCM_RATE: the tuner's channel rates are close to it, not equal."""

    def __init__(self, rate_in: float, rate_out: int = pipelines.PCM_RATE):
        import numpy as np
        self.np = np
        self.step = rate_in / rate_out
        self.position = 0.0  # where the next output sample falls, counting from the last input sample kept
        self.last = np.zeros(1, dtype=np.float32)

    def __call__(self, samples):
        np = self.np
        joined = np.concatenate((self.last, samples.astype(np.float32, copy=False)))
        end = len(joined) - 1
        if end < 1 or self.position > end:
            self.position -= len(samples)
            self.last = joined[-1:]
            return np.zeros(0, dtype=np.float32)
        positions = np.arange(self.position, end, self.step)
        out = np.interp(positions, np.arange(len(joined)), joined).astype(np.float32)
        self.position = positions[-1] + self.step - end if len(positions) else self.position - len(samples)
        self.last = joined[-1:]
        return out

CallSink = Callable[[dict, Path], Awaitable[None]]
PcmSink = Callable[[str, bytes, int], None]
TrackSink = Callable[[str, str, dict], None]
Status = Callable[[str, dict], None]


class MeasureError(Exception):
    """A noise measurement could not be taken. The message is shown to the user."""


async def stop_process(proc: asyncio.subprocess.Process | None, timeout: float = 5.0) -> None:
    if proc is None or proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        proc.send_signal(signal.SIGTERM)
    try:
        await aio.wait_for(proc.wait(), timeout)
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()


class ToolTail(list):
    """A tool's last few lines of output, and whether it ran out of USB buffer memory."""
    usbfs = False


def exit_message(tool: str, returncode, tail: list[str]) -> str:
    """Why a tool stopped: a known cause in words, otherwise its last lines, newest last."""
    if getattr(tail, "usbfs", False):
        return f"{tool} {USBFS_FAULT}"
    lines: list[str] = []
    for line in tail:
        line = re.sub(r"^<\d>", "", line).strip()  # AIS-catcher's log-level prefix
        if line and (not lines or lines[-1] != line):
            lines.append(line)
    message = f"{tool} exited ({returncode})"
    while lines and len(message) + len(" / ".join(lines)) + 1 > FAULT_LENGTH:
        lines.pop(0)  # the newest lines matter most
    return f"{message} {' / '.join(lines)}".strip()


async def _drained(*readers: asyncio.Task) -> None:
    """Give a stopped tool's stderr readers a moment to read its last lines: the exit message needs them."""
    if readers:
        await asyncio.wait(readers, timeout=1.0)


async def _log_stderr(serial: str, stream, tail: list[str], on_reset: Callable[[], None] | None = None,
                      on_line: Callable[[str], None] | None = None) -> None:
    # Reads chunks, not lines: readline fails on a very long line, and if this stops
    # draining the pipe fills and the tool hangs.
    pending = b""
    exiting = False
    while True:
        chunk = await stream.read(4096)
        lines = (pending + chunk).split(b"\n")
        pending = lines.pop()[-4096:]
        if not chunk and pending:
            lines.append(pending)  # a last line with no newline after it, as the tool exits
        for line in lines:
            text = line.decode(errors="replace").strip()[:500]
            if text:
                tail.append(text)
                del tail[:-TAIL_LINES]
                if isinstance(tail, ToolTail) and any(marker in text for marker in USBFS_MARKERS):
                    tail.usbfs = True
                log.debug("[%s] %s", serial, text)
                exiting = exiting or any(marker in text for marker in EXIT_MARKERS)
                if on_reset and not exiting and any(marker in text for marker in USB_FAULT_MARKERS):
                    on_reset()
                if on_line:
                    on_line(text)
        if not chunk:
            break


class PcmFramer:
    """Turn arbitrary pipe reads into whole mono 16-bit samples.

    A read can end partway through a sample, which would shift every later byte and
    turn the audio into static. Two-slot modes carry one slot per channel, and usually
    only one slot is active, so they're summed rather than averaged to keep the level.
    """

    def __init__(self, channels: int = 1):
        self.frame_bytes = 2 * channels
        self.channels = channels
        self.leftover = b""

    def __call__(self, chunk: bytes) -> bytes:
        data = self.leftover + chunk
        whole = len(data) - len(data) % self.frame_bytes
        self.leftover = data[whole:]
        data = data[:whole]
        if self.channels == 1 or not data:
            return data
        samples = array("h")
        samples.frombytes(data)
        if sys.byteorder == "big":
            samples.byteswap()
        mixed = array("h", (max(-32768, min(32767, left + right)) for left, right in zip(samples[::2], samples[1::2])))
        if sys.byteorder == "big":
            mixed.byteswap()
        return mixed.tobytes()


P25_UNIT_PATTERNS = (
    re.compile(r"\bGroup Voice Channel User\b.*?\bSource\s+(\d{1,8})\b", re.IGNORECASE),
    re.compile(r"\bUnit to Unit Voice Channel User\b.*?\b(?:Source|SRC:)\s*(\d{1,8})\b", re.IGNORECASE),
    re.compile(r"\bGroup Regroup Channel User\b.*?\b(?:Source|SRC:)\s*(\d{1,8})\b", re.IGNORECASE),
)


def clean_unit_id(value) -> str | None:
    """A P25 24-bit source/unit ID as a string, or None for zero or invalid values."""
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return str(number) if 0 < number <= 0xFFFFFF else None


def clean_unit_ids(values, primary=None) -> list[str]:
    """Every distinct valid unit ID, in first-heard order."""
    raw = [] if values is None else ([values] if isinstance(values, (str, int)) else list(values))
    if primary is not None:
        raw.insert(0, primary)
    found: list[str] = []
    for value in raw:
        unit = clean_unit_id(value)
        if unit and unit not in found:
            found.append(unit)
    return found


def _p25_unit_id(text: str) -> str | None:
    for pattern in P25_UNIT_PATTERNS:
        found = pattern.search(text)
        if found:
            unit = clean_unit_id(found.group(1))
            if unit:
                return unit
    return None


class DecoderHeard:
    """A one-line summary of what a digital decoder last heard, from its stderr.

    A control channel produces no voice, so dsd-fme's frame-sync lines are the only
    sign that the target is alive. They name the protocol and, for P25, the system
    and site; the message line that follows adds what was decoded (a TSBK type, an
    HDU, a Synchronization Broadcast with its clock).
    """

    def __init__(self):
        self.at: float | None = None
        self.note = ""
        self._base = ""
        self._detail_text = ""
        self._clock = ""
        self._detail = 0
        self._packet: list[str] = []
        self._packet_at = 0.0
        self._events: list[dict] = []
        self._sync_at = 0.0
        self._sync_base = ""
        self._sync_has_detail = False
        self._fallback_at = 0.0
        self.unit_id: str | None = None
        self.unit_at = 0.0

    def _flush_packet(self) -> None:
        if not self._packet:
            return
        text = " · ".join(self._packet)[:DATA_EVENT_MAX]
        kind = self._packet[0].split(" - ", 1)[0].split(" TSBK", 1)[0][:80]
        self._events.append({"at": self._packet_at or time.time(), "kind": kind, "text": text})
        self._packet = []

    def take_events(self) -> list[dict]:
        events, self._events = self._events, []
        return events

    def _compose(self) -> str:
        return " · ".join(part for part in (self._base, self._detail_text, self._clock) if part)[:HEARD_MAX]

    def feed(self, line: str) -> bool:
        # dsd-fme prefixes its sync lines with a clock: "15:49:56 Sync: +P25p1 ...".
        text = re.sub(r"\x1b\[[0-9;]*m", "", line)
        text = re.sub(r"^\[?\d{1,2}:\d{2}:\d{2}\]?\s+", "", text).strip()
        if not text or text.startswith(("Sync: no sync", "Total ", "Exiting.")):
            return False
        unit = _p25_unit_id(text)
        if unit is not None:
            self.unit_id, self.unit_at = unit, time.time()
        if text.startswith("Sync:"):
            self._flush_packet()
            now = time.time()
            # A control channel that never prints a decoded message still has its site
            # and system in each sync. Log one of those every 30 s so the recordings
            # list shows the channel is alive; a real message replaces it in that turn.
            if (self._sync_at and not self._sync_has_detail and now - self._fallback_at >= 30
                    and any(part in self._sync_base for part in ("WACN", "SYS", "Site"))):
                self._events.append({"at": self._sync_at, "kind": "Control channel", "text": self._sync_base})
                self._fallback_at = now
            self.at = now
            self._sync_at, self._sync_base, self._sync_has_detail = now, _heard_summary(text), False
            self._base = self._sync_base
            self._detail = 0
            if not self.note:  # keep the last complete message; a bare sync alone says less
                self.note = self._compose()
            return True
        data_header = next((header for header in DATA_HEADERS if text.startswith(header)), None)
        packet_line = False
        if data_header is not None:
            self._flush_packet()
            self._packet = [text]
            self._packet_at = time.time()
            self._sync_has_detail = True
            packet_line = True
        elif self._packet and not text.startswith(
                ("Audio ", "Decoding ", "Enabling ", "Build Version", "MBElib", "CODEC2", "Sync:")):
            # The lines after a status/TSBK header are its fields, until the next
            # header or sync. Keep them with the message for the recordings log.
            self._packet.append(text)
            packet_line = True
        if self.at is not None and self._detail < 2 and not text.startswith(
                ("Audio ", "Decoding ", "Enabling ", "Build Version", "MBElib", "CODEC2")):
            if self._detail == 0:
                self._detail_text = text
                self._detail = 1
                self.note = self._compose()
                return True
            if text.startswith("Date:"):  # Synchronization Broadcast: "Date: ... Time: ... UTC"
                self._clock = re.sub(r"\s+", " ", text[5:].replace("Time:", "", 1)).strip()
                self._detail = 2
                self.note = self._compose()
                return True
        return packet_line


def _heard_summary(line: str) -> str:
    """'Sync: +P25p1 WACN: BB800; SYS: 280; ... TSBK' as 'P25p1 · WACN BB800 · ... · TSBK'."""
    match = re.match(r"Sync:\s*([+-]?[A-Za-z0-9]+)\b(.*)", line)
    if not match:
        return line[:HEARD_MAX]
    parts = [match.group(1).lstrip("+-")]
    rest = match.group(2)
    for label, pattern in (
            ("WACN", r"\bWACN:\s*([0-9A-F]+)"), ("SYS", r"\bSYS:\s*(\d+)"),
            ("NAC", r"\bNAC(?:/CC)?:\s*([0-9A-F]+)"), ("RFSS", r"\bRFSS:\s*(\d+)"),
            ("Site", r"\bSite:\s*(\d+)")):
        found = re.search(pattern, rest, re.IGNORECASE)
        if found:
            parts.append(f"{label} {found.group(1)}")
    for kind in ("TSBK", "VPDU", "CSBK", "HDU", "LDU1", "LDU2"):
        if re.search(rf"\b{kind}\b", rest):
            parts.append(kind)
            break
    found = re.search(r"\bduid:\s*([0-9A-F]+)", rest, re.IGNORECASE)
    if found:
        parts.append(f"DUID {found.group(1).upper()}")
    return " · ".join(parts)[:HEARD_MAX]


class VolumeControl:
    """Scale 16-bit audio. At 0 dB it passes the audio through untouched.

    A tuning offset puts a large DC step on each call, and scaling that would clip the
    voice for the first seconds, so a boost also removes DC. Peaks limit at full scale.
    """

    DC_POLE = 0.995  # about 13 Hz at 16 kHz, well below voice

    def __init__(self):
        self.previous_in = 0.0
        self.previous_out = 0.0

    def __call__(self, chunk: bytes, db: float) -> bytes:
        if not db:
            self.previous_in = self.previous_out = 0.0
            return chunk
        samples = array("h")
        samples.frombytes(chunk)
        if sys.byteorder == "big":
            samples.byteswap()
        factor = 10 ** (db / 20)
        previous_in, previous_out, pole = self.previous_in, self.previous_out, self.DC_POLE
        for index, value in enumerate(samples):
            previous_out = value - previous_in + pole * previous_out
            previous_in = value
            scaled = int(previous_out * factor)
            samples[index] = 32767 if scaled > 32767 else -32768 if scaled < -32768 else scaled
        self.previous_in, self.previous_out = previous_in, previous_out
        if sys.byteorder == "big":
            samples.byteswap()
        return samples.tobytes()


class AudioFilter:
    """An analog channel's audio filters, on 16-bit audio: FM de-emphasis and the tone filter
    (pipelines.audio_stages), worked through without rounding between them.

    Chosen per chunk, so changing a target's tone filter needs no restart. With nothing to do,
    the audio passes through untouched. Plain Python: about 1.3 ms a second of audio a stage on
    a laptop, and rtl_fm only sends audio while its squelch is open.
    """

    def __init__(self):
        self.key: tuple | None = None
        self.stages: list[tuple] = []
        self.state: list[list[float]] = []

    def __call__(self, chunk: bytes, modulation: str, tone_filter: str | None, rate: int) -> bytes:
        key = (modulation, tone_filter, rate)
        if self.key != key:
            self.key = key
            self.stages = pipelines.audio_stages(modulation, tone_filter, rate)
            self.state = [[0.0, 0.0, 0.0, 0.0] for _ in self.stages]
        if not self.stages:
            return chunk
        samples = array("h")
        samples.frombytes(chunk)
        if sys.byteorder == "big":
            samples.byteswap()
        values: list = samples.tolist()
        for (b0, b1, b2, a1, a2), state in zip(self.stages, self.state):
            x1, x2, y1, y2 = state
            if b1 == b2 == a2 == 0:  # one pole: de-emphasis
                for index, x in enumerate(values):
                    y1 = b0 * x - a1 * y1
                    values[index] = y1
            else:
                for index, x in enumerate(values):
                    y = b0 * x + b1 * x1 + b2 * x2 - a1 * y1 - a2 * y2
                    x2, x1, y2, y1 = x1, x, y1, y
                    values[index] = y
            state[:] = (x1, x2, y1, y2)
        samples = array("h", (32767 if v > 32767 else -32768 if v < -32768 else int(v) for v in values))
        if sys.byteorder == "big":
            samples.byteswap()
        return samples.tobytes()


class CallWriter:
    """Accumulates PCM for one call, then encodes it to MP3."""

    def __init__(self, cfg: Config, spec: dict, serial: str, rate: int, tmp_dir: Path, sink: CallSink,
                 subaudio_rate: float = subaudible.RATE):
        self.cfg, self.spec, self.serial, self.rate, self.sink = cfg, spec, serial, rate, sink
        # The call's CTCSS tone or DCS code, collected only when its target has tone squelch.
        rule = spec.get("tone_squelch")
        # A tone or code to keep: the whole call is checked. Detect only: the first seconds
        # usually name it, but a scratchy opening gets a longer listen before giving up.
        self.strict = bool(rule) and rule != "detect"
        seconds = (min(cfg.max_call_seconds + 5, subaudible.MAX_COLLECT_SECONDS) if self.strict
                   else subaudible.DETECT_SECONDS)
        self.subaudio = subaudible.Collector(subaudio_rate, seconds) if rule else None
        # Pages in the call, only when its target decodes tone-outs.
        self.toneouts = toneouts.Detector(rate) if spec.get("tone_outs") else None
        # MDC1200 and GE-Star unit ID bursts anywhere in analog FM calls.
        self.unitids = (unitids.Detector(spec.get("mdc"), spec.get("ge_star"), spec.get("ge_star_format") or "B")
                        if spec.get("mdc") or spec.get("ge_star") else None)
        self.id = str(uuid.uuid4())
        self.started_at = time.time()
        self.unit_ids: list[str] = []  # P25 or analog source/unit IDs, in first-heard order
        self.unit_id: str | None = None  # the first unit ID, for single-source consumers
        self.raw_path = tmp_dir / f"{self.id}.raw"
        self.handle = open(self.raw_path, "wb")
        self.bytes = 0

    @property
    def duration(self) -> float:
        return self.bytes / (2 * self.rate)

    def add_unit_id(self, value) -> None:
        unit = clean_unit_id(value)
        if unit and unit not in self.unit_ids:
            self.unit_ids.append(unit)
            if self.unit_id is None:
                self.unit_id = unit

    def _keep(self, spans: list[tuple[float, float]]) -> float:
        """Cut the recording down to these stretches, as a scanner's tone squelch would have
        heard it. Returns how much was cut from the start, for the call's start time.
        Tone squelch is FM only, so the audio is mono 16-bit."""
        if not spans:
            self.bytes = 0
            return 0.0
        data = self.raw_path.read_bytes()
        cut = lambda t: max(0, min(len(data), int(t * self.rate) * 2))  # noqa: E731
        kept = b"".join(data[cut(start):cut(end)] for start, end in spans)
        if len(kept) != len(data):
            self.raw_path.write_bytes(kept)
            self.bytes = len(kept)
        return spans[0][0]

    def write(self, chunk: bytes) -> None:
        if self.toneouts is not None:
            self.toneouts.feed(chunk)
        self.handle.write(chunk)
        self.bytes += len(chunk)

    def feed_signaling(self, chunk: bytes) -> None:
        """Give the in-band unit ID detector the audio before tone filtering or volume."""
        if self.unitids is not None:
            self.unitids.feed(chunk)

    async def finish(self) -> bool:
        self.handle.close()
        try:
            if self.duration < self.cfg.min_call_seconds:
                return False
            trimmed = 0.0
            if self.strict:
                # The call's whole length: the collector stops at MAX_COLLECT_SECONDS, but a span
                # still on the air there must reach the recording's end, not the collected tail.
                spans, tone = await asyncio.to_thread(subaudible.kept_spans, self.subaudio.samples, self.subaudio.rate,
                                                      self.spec["tone_squelch"], self.duration)
                trimmed = await asyncio.to_thread(self._keep, spans)
                if self.duration < self.cfg.min_call_seconds:
                    log.info("[%s] call on %s dropped: no %s in it", self.serial, self.spec.get("target_name"),
                             self.spec["tone_squelch"])
                    return False
            else:
                # 51 Goertzel passes over up to ten minutes of samples: like its siblings, off the loop.
                tone = await asyncio.to_thread(self.subaudio.identify) if self.subaudio is not None else None
            mp3 = self.raw_path.with_suffix(".mp3")
            gain = 0.0
            if self.spec.get("level_calls"):
                # The target's volume is already in the samples; adding it to the target keeps it as a trim.
                # Reading the recording in the thread too: a long call is tens of MB the loop must not block on.
                gain = await asyncio.to_thread(
                    lambda: pipelines.call_level_gain(self.raw_path.read_bytes(), self.rate,
                                                      self.spec.get("volume_db") or 0.0))
            proc = await asyncio.create_subprocess_exec(
                *pipelines.encode_args(self.cfg, str(self.raw_path), self.rate, str(mp3), gain),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE, env=self.cfg.tool_env(),
            )
            try:
                _, err = await aio.wait_for(proc.communicate(), 60)
            except asyncio.TimeoutError:
                # A hung encode would hold stop(), and with it every retune and shutdown.
                log.error("[%s] encoding timed out after 60 s: %s", self.serial, self.spec.get("target_name"))
                await stop_process(proc)
                mp3.unlink(missing_ok=True)
                return False
            if proc.returncode != 0:
                log.error("[%s] encoding failed: %s", self.serial, err.decode(errors="replace")[:300])
                mp3.unlink(missing_ok=True)
                return False
            if self.unitids is not None:
                for unit in await asyncio.to_thread(self.unitids.finish_all):
                    self.add_unit_id(unit)
            spec = self.spec
            meta = {
                "id": self.id,
                "serial": self.serial,
                "source_id": spec["source_id"],
                "source_name": spec["source_name"],
                "target_id": spec["target_id"],
                "target_name": spec["target_name"],
                "recorder_name": spec["recorder_name"],
                "frequency_hz": spec["frequency_hz"],
                "modulation": spec["modulation"],
                "started_at": self.started_at + trimmed,
                "ended_at": self.started_at + trimmed + self.duration,
                "duration": self.duration,
            }
            if self.unit_ids:
                meta["unit_id"] = self.unit_id
                meta["unit_ids"] = list(self.unit_ids)
            if tone is not None:
                meta["tone"] = subaudible.label(tone)
            pages = self.toneouts.pages() if self.toneouts is not None else []
            for page in pages:
                page["at"] = round(max(0.0, page["at"] - trimmed), 2)
            if pages:
                meta["pages"] = pages
                log.info("[%s] tone-out on %s: %s", self.serial, spec.get("target_name"), pages)
            await self.sink(meta, mp3)
            return True
        finally:
            self.raw_path.unlink(missing_ok=True)


class Worker:
    """Owns one SDR. Runs whichever pipeline its current spec requires."""

    def __init__(self, supervisor: "Supervisor", serial: str):
        self.measuring = False
        self.sup = supervisor
        self.cfg = supervisor.cfg
        self.serial = serial
        self.spec: dict | None = None
        self.task: asyncio.Task | None = None
        self.tuner = None  # a TunerSession while this SDR is a web tuner
        self.tuner_saved: dict = {}
        self.state = "idle"
        self.error = ""
        self.in_call = False
        self.call_started: float | None = None
        self.last_call_at: float | None = None
        self.last_heard_at: float | None = None  # the decoder last locked onto any frame, voice or data
        self.heard = ""  # what that frame was, for a source with no call to show
        self._heard_published = 0.0
        self.note = ""  # an informational warning that outlives the error field
        self.feed_status: dict = {}
        self.rtl_tcp: dict = {}  # address and whether a client is connected, while serving rtl_tcp
        self.channel_status: dict = {}  # multi-channel: {target_id: in_call, call_started, last_call_at, level_db}
        self.level_watch: dict[int, list[float]] = {}  # multi-channel channels being measured: their levels, as they come
        self.load: float | None = None  # processing time over audio or radio time, smoothed
        self._saving: set[asyncio.Task] = set()  # finished calls being encoded and stored
        self._decoder_writer: CallWriter | None = None  # the active digital call, for decoder metadata
        # Serializes every stop→start pair, so apply, restart and a measurement resume can't
        # create two concurrent _run tasks for one serial.
        self._lifecycle = asyncio.Lock()
        self._reset_seen = asyncio.Event()
        self._last_reset_restart = -RESET_RESTART_GAP

    def _note_load(self, elapsed: float, covered: float) -> None:
        """Record engine processing time over the audio or radio time it covered, smoothed."""
        if covered <= 0:
            return
        sample = elapsed / covered
        self.load = sample if self.load is None else self.load + (sample - self.load) * LOAD_SMOOTHING

    def snapshot(self) -> dict:
        return {
            "state": self.state,
            "error": self.error,
            "in_call": self.in_call,
            "call_started": self.call_started,
            "last_call_at": self.last_call_at,
            "last_heard_at": self.last_heard_at,
            "heard": self.heard,
            "note": self.note,
            "feeds": self.feed_status,
            "rtl_tcp": self.rtl_tcp,
            "recorder_id": self.spec["recorder_id"] if self.spec else None,
            "target_id": self.spec["target_id"] if self.spec else None,
            "channels": {key: dict(value) for key, value in self.channel_status.items()},  # a copy: it changes as calls do
            "load": round(self.load, 3) if self.load is not None else None,
        }

    def _publish(self, state: str | None = None, error: str | None = None) -> None:
        if state is not None:
            self.state = state
        if error is not None:
            self.error = error
        self.sup.status(self.serial, self.snapshot())

    def _decoder_line(self, heard: DecoderHeard, line: str) -> None:
        previous_unit_at = heard.unit_at
        fed = heard.feed(line)
        if heard.unit_at != previous_unit_at and self._decoder_writer is not None:
            writer = self._decoder_writer
            if heard.unit_at >= writer.started_at - 0.5:
                writer.add_unit_id(heard.unit_id)
        for event in heard.take_events():
            self.sup.data(self.serial, self.spec or {}, event)
        if not fed:
            return
        self.last_heard_at = heard.at
        self.heard = heard.note
        now = time.monotonic()
        if not self._heard_published or now - self._heard_published >= HEARD_PUBLISH_SECONDS:
            self._heard_published = now
            self._publish()

    async def apply(self, spec: dict | None) -> None:
        if self.measuring:
            self.spec = spec  # started when the measurement finishes
            return
        current = self.spec
        same_radio = (
            current is not None and spec is not None
            and all(current.get(k) == spec.get(k) for k in RADIO_KEYS)
        )
        if same_radio or (multi_layout(current) is not None and multi_layout(current) == multi_layout(spec)):
            self.spec = spec  # names, or a channel's squelch or volume: no retune, no dropped audio
            return
        if current is None and spec is None:
            return
        async with self._lifecycle:
            await self.stop()
            self.spec = spec
            self.channel_status = {}
            self.load = None
            self.last_heard_at, self.heard, self._heard_published = None, "", 0.0
            if spec is None:
                self.feed_status, self.rtl_tcp = {}, {}  # nothing is running, so nothing is feeding or listening
                self._publish("idle", "")
            else:
                self.task = asyncio.create_task(self._run(spec), name=f"sdr-{self.serial}")

    async def restart(self) -> None:
        """Stop this SDR's tool and start it again, with a fresh retry delay. For a stuck stick."""
        if self.measuring:
            raise MeasureError("This SDR is being measured. Try again in a moment.")
        async with self._lifecycle:
            await self.stop()
            self._last_reset_restart = -RESET_RESTART_GAP
            if self.spec is not None:
                self.task = asyncio.create_task(self._run(self.spec), name=f"sdr-{self.serial}")

    async def stop(self) -> None:
        if self.task:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task
            self.task = None
        # A retune or shutdown must not lose a call that was still being saved.
        if self._saving:
            await asyncio.gather(*list(self._saving), return_exceptions=True)

    @contextlib.asynccontextmanager
    async def _paused(self, state: str):
        """Stop this SDR's assignment, hand over its device index, then resume."""
        if self.measuring:
            raise MeasureError("This SDR is busy with another measurement. Try again in a moment.")
        self.measuring = True
        try:
            # Hold the lifecycle lock for the whole pause. apply() and restart() either
            # see measuring and defer, or wait here; neither can start a second _run task.
            async with self._lifecycle:
                try:
                    await self.stop()  # saves a call in progress
                    self.in_call, self.call_started = False, None
                    self._publish(state, "")
                    async with self.sup.starting():
                        devices = await asyncio.to_thread(self.sup.enumerate)
                    index = sdr.index_for_serial(self.serial, devices)
                    if index is None:
                        raise MeasureError("This SDR isn't connected, or its serial is duplicated.")
                    yield index
                finally:
                    self.measuring = False  # before releasing the lock, so a waiting apply restarts the new spec
                    if self.spec is not None:
                        self.task = asyncio.create_task(self._run(self.spec), name=f"sdr-{self.serial}")
                    else:
                        self._publish("idle", "")
        finally:
            self.measuring = False

    async def measure(self, frequency_hz: int, modulation: str, gain_db: float | None, ppm: int) -> dict:
        """Read the noise level. A running multi-channel channel is read live; otherwise pause, read, resume."""
        spec = self.spec
        if spec and spec.get("kind") == "multi" and self.task and not self.task.done():
            channel = next((c for c in spec["multi"] if c["frequency_hz"] == frequency_hz and c["modulation"] == modulation), None)
            if channel is not None:
                return await self._measure_live(channel["target_id"], spec.get("gain_db"))
        async with self._paused("measuring") as index:
            args = pipelines.measure_args(self.cfg, index, frequency_hz, modulation, gain_db, ppm)
            return await self._read_levels(args, pipelines.measure_rate(modulation))

    async def _measure_live(self, target_id: int, gain_db: float | None) -> dict:
        """A multi-channel channel's levels for MEASURE_SECONDS, from the running stream: nothing stops."""
        if target_id in self.level_watch:
            raise MeasureError("That channel is already being measured. Try again in a moment.")
        levels: list[float] = []
        self.level_watch[target_id] = levels
        try:
            await asyncio.sleep(MEASURE_SECONDS)
        finally:
            self.level_watch.pop(target_id, None)
        if len(levels) < 5:
            raise MeasureError("No samples from the SDR. Check that it's listening.")
        return {**pipelines.db_summary(levels), "live": True, "gain_db": gain_db}

    async def detect(self) -> dict:
        """Pause this SDR's assignment, read its tuner and gain steps, then resume."""
        async with self._paused("detecting") as index:
            args = [self.cfg.binary("rtl_test") or "rtl_test", "-d", str(index), "-t"]
            for attempt in range(MEASURE_ATTEMPTS):
                if attempt:
                    await asyncio.sleep(1.0)  # the stick can take a moment to be released
                text = await self._read_text(args, DETECT_SECONDS)
                found = capabilities.parse_rtl_test(text)
                if found["tuner"]:
                    return found
            last = [line for line in text.splitlines() if line.strip()]
            raise MeasureError(f"Couldn't read the tuner. {last[-1] if last else ''}".strip()[:300])

    async def _read_text(self, args: list[str], seconds: float) -> str:
        """Run a tool briefly and return what it printed. Stops early once the gain steps are out."""
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, env=self.cfg.tool_env(),
        )
        out = b""
        deadline = time.monotonic() + seconds
        try:
            while (remaining := deadline - time.monotonic()) > 0 and len(out) < 65536:
                try:
                    chunk = await aio.wait_for(proc.stdout.read(4096), remaining)
                except asyncio.TimeoutError:
                    break
                if not chunk:
                    break
                out += chunk
                if b"Supported gain values" in out and out.endswith(b"\n"):
                    break  # an E4000 would go on to a long benchmark
        finally:
            await stop_process(proc)  # SIGTERM lets rtl_test close the stick cleanly
        return out.decode(errors="replace")

    async def _read_levels(self, args: list[str], rate: int) -> dict:
        tail = ToolTail()
        for attempt in range(MEASURE_ATTEMPTS):
            if attempt:
                await asyncio.sleep(1.0)  # the stick can take a moment to be released
            proc = await asyncio.create_subprocess_exec(
                *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            drain = asyncio.create_task(_log_stderr(self.serial, proc.stderr, tail))
            pcm = bytearray()
            deadline = time.monotonic() + MEASURE_SECONDS + 1  # the first second is discarded
            try:
                while (remaining := deadline - time.monotonic()) > 0:
                    try:
                        chunk = await aio.wait_for(proc.stdout.read(65536), remaining)
                    except asyncio.TimeoutError:
                        break
                    if not chunk:
                        break
                    pcm += chunk
            finally:
                await stop_process(proc)
                drain.cancel()
            levels = await asyncio.to_thread(pipelines.signal_levels, bytes(pcm), rate)
            if levels:
                return pipelines.measure_summary(levels, rate)
        if tail.usbfs:
            raise MeasureError(f"The SDR {USBFS_FAULT}")
        raise MeasureError(f"No samples from the SDR. {tail[-1] if tail else ''}".strip()[:300])

    def _on_reset(self) -> None:
        self._reset_seen.set()

    def _set_note(self, text: str) -> None:
        self.note = text
        self._publish()

    async def _wait_until_unplugged(self) -> None:
        """Returns once this SDR's stick has been unplugged. Some tools hang rather than exit when that happens."""
        while True:
            await asyncio.sleep(PRESENCE_SECONDS)
            present = await asyncio.to_thread(self.sup.present)
            if present is not None and self.serial not in present:
                return

    async def _watch_resets(self, pipeline: Awaitable[str]) -> str | None:
        """Run a pipeline, watching for a stick that opened badly or was unplugged.

        USB errors on open restart it once so it opens cleanly. An unplugged stick
        stops it, so the retry loop can start it again once the stick is back.
        Returns None to restart straight away, otherwise why the pipeline ended.
        """
        self._reset_seen.clear()
        task = asyncio.ensure_future(pipeline)
        watcher = asyncio.create_task(self._reset_seen.wait())
        gone = asyncio.create_task(self._wait_until_unplugged())
        waiting = {task, watcher, gone}
        try:
            while True:
                done, _ = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
                if task in done:
                    return task.result()
                if gone in done:
                    log.warning("[%s] SDR unplugged; stopping its tool until it's back", self.serial)
                    return "SDR disconnected"
                waiting.discard(watcher)
                await asyncio.sleep(RESET_SETTLE_SECONDS)  # let the open finish before stopping it
                clock = time.strftime("%H:%M")
                if time.monotonic() - self._last_reset_restart < RESET_RESTART_GAP:
                    log.warning("[%s] USB errors again on start; left running", self.serial)
                    self._set_note(f"USB errors on start twice in a row at {clock}. If it records nothing, check its USB connection.")
                    # Still watching, so a further fault can stop it: arm a fresh watcher.
                    self._reset_seen.clear()
                    watcher = asyncio.create_task(self._reset_seen.wait())
                    waiting.add(watcher)
                    continue  # still watching for it being unplugged
                self._last_reset_restart = time.monotonic()
                log.warning("[%s] USB errors on start; restarting it so it opens cleanly", self.serial)
                self._set_note(f"USB errors on start at {clock}, so it was restarted. If it records nothing, check its USB connection.")
                return None
        finally:
            watcher.cancel()
            gone.cancel()
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    async def _run(self, spec: dict) -> None:
        delay = RESTART_MIN
        pipeline = {"adsb": self._run_uat if spec["modulation"] == "uat" else self._run_adsb,
                    "ais": self._run_ais, "acars": self._run_acars,
                    "rtltcp": self._run_rtltcp, "tuner": self._run_tuner, "multi": self._run_multi}.get(spec["kind"], self._run_audio)
        self._set_note("")  # a new assignment starts with a clean slate
        self.feed_status = {}
        self.rtl_tcp = {}
        while True:
            started = time.monotonic()
            error = ""
            try:
                # The cheap sysfs check first: enumerating briefly opens every stick, busy ones too.
                present = await asyncio.to_thread(self.sup.present)
                if present is None or self.serial in present:
                    async with self.sup.starting():  # the tool is started straight after, so it opens alone
                        devices = await asyncio.to_thread(self.sup.enumerate)
                else:
                    devices = []
                index = sdr.index_for_serial(self.serial, devices)
                if index is None:
                    if sdr.has_duplicate(self.serial, devices):
                        error = "duplicate serial: set unique serials with rtl_eeprom -s"
                    else:
                        error = "SDR not connected"
                else:
                    error = await self._watch_resets(pipeline(index, spec))
                    if error is None:
                        await asyncio.sleep(1.0)  # the stick can take a moment to be released
                        continue
            except asyncio.CancelledError:
                raise
            except FileNotFoundError as exc:
                # The filename can be missing here, so the whole message names the tool better.
                error = f"tool not installed: {exc.filename or exc}"[:300]
            except Exception as exc:  # keep supervising through any fault
                log.exception("[%s] pipeline failure", self.serial)
                error = str(exc)[:300]
            if time.monotonic() - started > RESTART_MAX:
                delay = RESTART_MIN
            if error in UNPLUGGED:
                # Waiting for a stick to come back: check often, and say so once rather than every time.
                if self.error != error:
                    log.warning("[%s] %s; starting it again when it's back", self.serial, error)
                self._publish("error", error)
                await asyncio.sleep(RESTART_MIN)
                delay = RESTART_MIN
                continue
            self._publish("error", error or "pipeline exited")
            log.warning("[%s] restarting in %.0fs: %s", self.serial, delay, self.error)
            await asyncio.sleep(delay)
            delay = min(delay * 2, RESTART_MAX)

    async def _run_audio(self, index: int, spec: dict) -> str:
        cfg = self.cfg
        self.load = None
        rate = pipelines.pcm_rate(spec)
        framer = PcmFramer(pipelines.pcm_channels(spec))
        volume = VolumeControl()
        audio_filter = AudioFilter()
        digital = spec["modulation"] in pipelines.DIGITAL
        heard = DecoderHeard() if digital else None
        tail = ToolTail()
        procs: list[asyncio.subprocess.Process] = []
        tasks: list[asyncio.Task] = []
        writer: CallWriter | None = None
        try:
            if digital:
                read_fd, write_fd = os.pipe()
                try:
                    tuner = await asyncio.create_subprocess_exec(
                        *pipelines.rtl_fm_args(cfg, index, spec),
                        stdout=write_fd, stderr=asyncio.subprocess.PIPE, env=cfg.tool_env(),
                    )
                    procs.append(tuner)
                    tasks.append(asyncio.create_task(_log_stderr(self.serial, tuner.stderr, tail, self._on_reset)))
                    proc = await asyncio.create_subprocess_exec(
                        *pipelines.dsd_args(cfg, spec),
                        stdin=read_fd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                        env=cfg.tool_env(),
                    )
                finally:
                    os.close(read_fd)
                    os.close(write_fd)
            else:
                proc = await asyncio.create_subprocess_exec(
                    *pipelines.rtl_fm_args(cfg, index, spec),
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=cfg.tool_env(),
                )

            procs.append(proc)
            tasks.append(asyncio.create_task(_log_stderr(
                self.serial, proc.stderr, tail, self._on_reset,
                on_line=(lambda text: self._decoder_line(heard, text)) if heard is not None else None,
            )))
            self._publish("listening", "")
            open_since: float | None = None
            last_load_publish = 0.0
            shown = False  # a blip shorter than min_call_seconds is not a call, so don't show ON AIR
            warn_stuck = spec["squelch"] is not None and not digital

            while True:
                try:
                    chunk = await aio.wait_for(proc.stdout.read(READ_SIZE), cfg.hang_seconds)
                except asyncio.TimeoutError:
                    open_since = None
                    if writer:
                        self._save(writer)
                        if self._decoder_writer is writer:
                            self._decoder_writer = None
                        writer, shown = None, False
                    if self.error:
                        self._publish(error="")
                    continue
                if not chunk:
                    break
                load_start = time.perf_counter()
                chunk = framer(chunk)
                if not chunk:
                    continue
                # Read each time: changing a target's volume or tone filter needs no retune.
                live = self.spec or spec
                if writer is None:
                    writer = CallWriter(cfg, live, self.serial, rate, self.sup.tmp_dir, self.sup.call_sink)
                    if heard is not None and heard.unit_id and heard.unit_at >= writer.started_at - 0.5:
                        writer.add_unit_id(heard.unit_id)
                    self._decoder_writer = writer
                    shown = False
                if not digital:
                    writer.feed_signaling(chunk)  # before the tone filter and volume
                if writer.subaudio is not None and not digital:
                    writer.subaudio.feed(chunk)  # before the tone filter takes the tone out
                if not digital:
                    chunk = audio_filter(chunk, spec["modulation"], live.get("tone_filter"), rate)
                chunk = volume(chunk, live.get("volume_db", 0))
                writer.write(chunk)
                self._note_load(time.perf_counter() - load_start, len(chunk) / (2 * rate))
                if time.monotonic() - last_load_publish >= LOAD_PUBLISH_SECONDS:
                    last_load_publish = time.monotonic()
                    self._publish()
                if not shown and writer.duration >= cfg.min_call_seconds:
                    # On air only once the call is long enough to be kept, as a multi-channel does.
                    shown = True
                    self.in_call, self.call_started = True, writer.started_at
                    self._publish()
                self.sup.pcm(self.serial, chunk, rate)
                # Measured across max_call_seconds splits, which don't close the squelch.
                open_since = open_since or time.monotonic()
                if warn_stuck and not self.error and time.monotonic() - open_since >= SQUELCH_STUCK_SECONDS:
                    self._publish(error=SQUELCH_STUCK_WARNING)
                if writer.duration >= cfg.max_call_seconds:
                    self._save(writer)  # stuck carriers and continuous mode
                    if self._decoder_writer is writer:
                        self._decoder_writer = None
                    writer, shown = None, False
            await asyncio.gather(*(p.wait() for p in procs), return_exceptions=True)
            await _drained(*tasks)
            return exit_message("radio process", proc.returncode, tail)
        finally:
            for proc_ in procs:
                await stop_process(proc_)
            for task in tasks:
                task.cancel()
            if writer:
                # Saved in its own task, which stop() waits for, so a retune or shutdown keeps it.
                if self._decoder_writer is writer:
                    self._decoder_writer = None
                self._save(writer)

    async def _run_multi(self, index: int, spec: dict) -> str:
        """Several voice channels from one SDR: rtl_sdr's samples through the web tuner's DSP.

        Each channel has its own squelch, calls, volume and live stream. A closed squelch gives
        exact zeros, which is how a channel's call ends, as rtl_fm's silence does for one channel.
        """
        try:
            import numpy as np
            from . import tuner, tuner_session
        except ImportError:
            return "multi-channel needs numpy, which isn't installed (there's none for 32-bit Raspberry Pi OS)"
        cfg = self.cfg
        dsp = tuner.Tuner(spec["rate"], spec["frequency_hz"])
        widths = {"nfm": 12_500, "fm": 16_000, "am": 10_000}
        states: dict[int, dict] = {}
        for channel in spec["multi"]:
            mode = "am" if channel["modulation"] == "am" else "nfm"
            dsp.listen(channel["target_id"], tuner.Settings(
                frequency_hz=channel["frequency_hz"], mode=mode, bandwidth_hz=widths[channel["modulation"]],
                squelch_db=channel["squelch"], tone_filter=channel.get("tone_filter"),
                subaudio=bool(channel.get("tone_squelch"))))
            states[channel["target_id"]] = {
                "resample": Resampler(dsp.receivers[channel["target_id"]].audio_rate), "volume": VolumeControl(),
                "writer": None, "last_open": 0.0, "open_since": None, "last_call_at": None,
            }
        tail = ToolTail()
        proc = await asyncio.create_subprocess_exec(
            *pipelines.rtl_sdr_args(cfg, index, spec), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env=self.cfg.tool_env(),
        )

        reader = asyncio.create_task(_log_stderr(self.serial, proc.stderr, tail, self._on_reset))
        self._publish("listening", "")
        viewer = MultiViewer()
        self.tuner = viewer  # the web tuner can open this SDR, view-only
        center, rate = spec["frequency_hz"], spec["rate"]

        def tuner_state() -> None:
            channels = [{"frequency_hz": c["frequency_hz"], "name": c["target_name"], "modulation": c["modulation"]}
                        for c in (self.spec or spec).get("multi", [])]
            self.sup.tuner_out(self.serial, "json", {"t": "state", "running": True, "center_hz": center, "rate": rate,
                                                     "gain_db": spec.get("gain_db"), "error": "", "view_only": True,
                                                     "channels": channels})
        tuner_state()
        stated = viewer_status = time.monotonic()
        leftover = b""
        published = 0.0
        try:
            while True:
                try:
                    chunk = await aio.wait_for(proc.stdout.read(262144), MULTI_READ_TIMEOUT)
                except asyncio.TimeoutError:
                    return "rtl_sdr stopped sending samples"
                if not chunk:
                    break
                data = leftover + chunk
                leftover = data[len(data) & ~1:]  # I and Q come in pairs: keep a split pair for next time
                viewer.apply(dsp, tuner_session.clean_settings)
                started = time.perf_counter()
                rows, audio = await asyncio.to_thread(dsp.feed, data[: len(data) & ~1])
                # Processing time over the length of radio it covered. Over 1 would mean falling behind.
                block = time.perf_counter() - started
                radio = (len(data) // 2) / spec["rate"]
                self._note_load(block, radio)
                now_ = time.monotonic()
                current = {c["target_id"]: c for c in (self.spec or spec).get("multi", [])}
                if viewer.watching:
                    for row in rows:
                        self.sup.tuner_out(self.serial, "frame", tuner_session.waterfall_frame(center, rate, row))
                for key, pieces in audio.items():
                    if isinstance(key, tuple) and pieces:  # a tuner viewer's own channel
                        receiver = dsp.receivers[key]
                        self.sup.tuner_out(self.serial, "frame", tuner_session.audio_frame(
                            key[1], receiver.audio_rate, 2 if receiver.settings.mode == "wfm_stereo" else 1,
                            receiver.level_db, receiver.open, tuner.mulaw(np.concatenate(pieces))))
                if now_ - viewer_status >= tuner_session.STATUS_SECONDS:
                    viewer_status = now_
                    for key, receiver in dsp.receivers.items():
                        if isinstance(key, tuple):
                            status = {"t": "rx", "listener": key[1], "level_db": round(receiver.level_db, 1),
                                      "open": receiver.open, "inside": receiver.inside, "stereo": receiver.stereo}
                            if receiver.rds is not None:
                                status["rds"] = receiver.rds.text.view()
                            if receiver.morse is not None:
                                status["morse"] = receiver.morse.view()
                            self.sup.tuner_out(self.serial, "json", status)
                if now_ - stated >= tuner_session.STATE_SECONDS:
                    stated = now_
                    tuner_state()
                for target_id, pieces in audio.items():
                    if isinstance(target_id, tuple):
                        continue
                    state, channel = states[target_id], current.get(target_id)
                    receiver = dsp.receivers[target_id]
                    if channel is not None:
                        receiver.settings.squelch_db = channel["squelch"]  # a changed squelch applies straight away
                        receiver.set_tone_filter(channel.get("tone_filter"))  # and so does a tone filter
                        receiver.set_subaudio(bool(channel.get("tone_squelch")))  # and tone squelch
                    if not pieces:
                        continue
                    samples = state["resample"](np.concatenate(pieces))
                    sub, receiver.sub_out = receiver.sub_out, []
                    if not len(samples):
                        continue
                    if np.any(samples):
                        pcm = (np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes()
                        self._channel_audio(spec, channel or {}, target_id, state, pcm, now_, receiver.sub_rate)
                        writer = state["writer"]
                        if sub and writer is not None and writer.subaudio is not None:
                            writer.subaudio.extend(np.concatenate(sub))
                    elif state["writer"] and now_ - state["last_open"] >= cfg.hang_seconds:
                        self._channel_end(target_id, state)
                for target_id, levels in self.level_watch.items():
                    receiver = dsp.receivers.get(target_id)
                    if receiver is not None:
                        levels.append(receiver.level_db)
                if now_ - published >= MULTI_STATUS_SECONDS:
                    published = now_
                    self._channel_publish(dsp, states)
            await proc.wait()
            await _drained(reader)
            return exit_message("rtl_sdr", proc.returncode, tail)
        finally:
            self.tuner = None
            self.sup.tuner_out(self.serial, "json", {"t": "state", "running": False})
            await stop_process(proc)
            reader.cancel()
            for target_id, state in states.items():
                if state["writer"]:
                    self._channel_end(target_id, state)

    def _channel_audio(self, spec: dict, channel: dict, target_id: int, state: dict, pcm: bytes, now_: float,
                       sub_rate: float = subaudible.RATE) -> None:
        cfg = self.cfg
        raw_pcm = pcm
        if state["writer"] is None:
            call_spec = {**spec, **{k: channel[k] for k in ("recorder_id", "recorder_name", "target_id", "target_name",
                                                           "frequency_hz", "modulation", "tone_squelch",
                                                           "level_calls", "volume_db", "tone_outs",
                                                           "mdc", "ge_star", "ge_star_format") if k in channel}}
            state["writer"] = CallWriter(cfg, call_spec, self.serial, pipelines.PCM_RATE, self.sup.tmp_dir, self.sup.call_sink,
                                         subaudio_rate=sub_rate)
            state["shown"] = False
        state["writer"].feed_signaling(raw_pcm)
        pcm = state["volume"](raw_pcm, channel.get("volume_db", 0))
        state["writer"].write(pcm)
        if not state["shown"] and state["writer"].duration >= cfg.min_call_seconds:
            # On air once it's long enough to keep: a blip shorter than that isn't saved, so it isn't shown.
            state["shown"] = True
            self.channel_status.setdefault(str(target_id), {}).update(in_call=True, call_started=state["writer"].started_at)
            self._sync_call_state()
        state["last_open"] = now_
        self.sup.pcm(f"{self.serial}#{target_id}", pcm, pipelines.PCM_RATE)
        state["open_since"] = state["open_since"] or now_
        if channel.get("squelch") is not None and now_ - state["open_since"] >= SQUELCH_STUCK_SECONDS and not self.error:
            self._publish(error=f"{channel.get('target_name', 'A channel')}: {SQUELCH_STUCK_WARNING}")
        if state["writer"].duration >= cfg.max_call_seconds:
            self._channel_end(target_id, state, still_open=True)

    def _channel_end(self, target_id: int, state: dict, still_open: bool = False) -> None:
        writer, state["writer"] = state["writer"], None
        if not still_open:
            state["open_since"] = None
        if state.get("shown"):
            self.channel_status.setdefault(str(target_id), {}).update(in_call=False, call_started=None)
            self._sync_call_state()
        task = asyncio.create_task(self._finish(writer, target_id), name=f"save-{writer.id}")
        self._saving.add(task)
        task.add_done_callback(self._saving.discard)

    def _sync_call_state(self) -> None:
        """The SDR is on air while any channel is; its last call is the latest of theirs."""
        calls = self.channel_status.values()
        self.in_call = any(c.get("in_call") for c in calls)
        started = [c["call_started"] for c in calls if c.get("call_started")]
        self.call_started = min(started) if started else None
        ended = [c["last_call_at"] for c in calls if c.get("last_call_at")]
        self.last_call_at = max(ended) if ended else self.last_call_at
        if self.error and not self.in_call and SQUELCH_STUCK_WARNING in self.error:
            self.error = ""
        self._publish()

    def _channel_publish(self, dsp, states: dict) -> None:
        for target_id in states:
            receiver = dsp.receivers.get(target_id)
            if receiver is not None:
                self.channel_status.setdefault(str(target_id), {})["level_db"] = round(receiver.level_db, 1)
        self._publish()

    def _save(self, writer: CallWriter) -> None:
        """End a call now and save it in the background.

        Saving in its own task means the next call isn't missed while this one is
        encoded, and a retune or shutdown can't interrupt it halfway: stop() waits.
        """
        self.in_call, self.call_started = False, None
        self._publish()
        task = asyncio.create_task(self._finish(writer), name=f"save-{writer.id}")
        self._saving.add(task)
        task.add_done_callback(self._saving.discard)

    async def _finish(self, writer: CallWriter, target_id: int | None = None) -> None:
        try:
            saved = await writer.finish()
        except Exception:
            log.exception("[%s] failed to save call %s", self.serial, writer.id)
            return
        if not saved:
            return
        # Last activity means a call that was actually saved, not one that passed by.
        if target_id is not None:
            self.channel_status.setdefault(str(target_id), {})["last_call_at"] = time.time()
            self._sync_call_state()
        else:
            self.last_call_at = time.time()
            self._publish()

    async def _run_uat(self, index: int, spec: dict) -> str:
        """978 UAT: dump978-fa demodulates the stick and serves raw UAT on a loopback port.

        readsb is the only thing here that turns UAT into aircraft, so it always reads this
        port: the node's 1090 readsb gets a uat_in connector (the assignment wiring decides),
        and a 978 receiver alone on a machine runs a net-only readsb of its own instead.
        """
        port = spec["rtl_tcp_port"]
        tail = ToolTail()
        dump = await asyncio.create_subprocess_exec(
            *pipelines.uat_args(self.cfg, self.serial, spec, port),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE, env=self.cfg.tool_env(),
        )
        procs, tasks = [dump], [asyncio.create_task(_log_stderr(self.serial, dump.stderr, tail, self._on_reset))]
        json_dir: str | None = None
        try:
            if spec.get("own_readsb"):
                json_dir = tempfile.mkdtemp(prefix=f"uat-{self.serial}-", dir=self.sup.tmp_dir)
                readsb = await asyncio.create_subprocess_exec(
                    *pipelines.readsb_args(self.cfg, index, {**spec, "uat_in": port}, json_dir, net_only=True),
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE, env=self.cfg.tool_env(),
                )
                procs.append(readsb)
                tasks.append(asyncio.create_task(_log_stderr(self.serial, readsb.stderr, tail, self._on_reset)))
            self._publish("listening", "")
            settings = spec.get("feeds") or {}
            addresses = ({key: await asyncio.to_thread(feeds.resolve, feeds.aggregator_hosts(key))
                          for key in settings.get("aggregators") or []} if json_dir else {})
            path = Path(json_dir) / "aircraft.json" if json_dir else None
            checks = 0
            fed = None  # whether something (readsb) is reading the raw UAT port
            while all(proc.returncode is None for proc in procs):
                try:
                    # Either tool stopping ends it: a demodulator nobody reads is nothing.
                    await aio.wait_for(asyncio.gather(*(proc.wait() for proc in procs)), 2.0)
                except asyncio.TimeoutError:
                    pass
                if path is not None:
                    if (addresses or settings.get("beast_port")) and checks % FEED_CHECK_EVERY == 0:
                        await self._check_feeds(procs[1].pid, addresses, settings.get("beast_port"))
                    with contextlib.suppress(OSError, ValueError):
                        data = json.loads(await asyncio.to_thread(path.read_text))
                        self.sup.tracks("adsb", self.serial, {"aircraft": data.get("aircraft", [])})
                else:
                    # Merged into the node's 1090 receiver: its readsb connects to the port.
                    connected = any(local[1] == port for local, _ in await asyncio.to_thread(feeds.established, dump.pid))
                    if connected != fed:
                        fed = connected
                        self._set_note("" if connected else "nothing is reading this 978 data; is the 1090 receiver running?")
                checks += 1
            dead = next((proc for proc in procs if proc.returncode is not None), dump)
            await _drained(*tasks)
            return exit_message("dump978-fa" if dead is dump else "readsb", dead.returncode, tail)
        finally:
            for proc in procs:
                await stop_process(proc)
            for task in tasks:
                task.cancel()
            if json_dir:
                shutil.rmtree(json_dir, ignore_errors=True)

    async def _run_adsb(self, index: int, spec: dict) -> str:
        json_dir = tempfile.mkdtemp(prefix=f"adsb-{self.serial}-", dir=self.sup.tmp_dir)
        tail = ToolTail()
        proc = await asyncio.create_subprocess_exec(
            *pipelines.readsb_args(self.cfg, index, spec, json_dir),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE, env=self.cfg.tool_env(),
        )
        reader = asyncio.create_task(_log_stderr(self.serial, proc.stderr, tail, self._on_reset))
        path = Path(json_dir) / "aircraft.json"
        self._publish("listening", "")
        settings = spec.get("feeds") or {}
        addresses = {key: await asyncio.to_thread(feeds.resolve, feeds.aggregator_hosts(key))
                     for key in settings.get("aggregators") or []}
        checks = 0
        try:
            while proc.returncode is None:
                try:
                    await aio.wait_for(proc.wait(), 2.0)
                except asyncio.TimeoutError:
                    pass
                if (addresses or settings.get("beast_port")) and checks % FEED_CHECK_EVERY == 0:
                    await self._check_feeds(proc.pid, addresses, settings.get("beast_port"))
                checks += 1
                with contextlib.suppress(OSError, ValueError):
                    data = json.loads(await asyncio.to_thread(path.read_text))
                    self.sup.tracks("adsb", self.serial, {"aircraft": data.get("aircraft", [])})
            await _drained(reader)
            return exit_message("readsb", proc.returncode, tail)
        finally:
            await stop_process(proc)
            reader.cancel()
            shutil.rmtree(json_dir, ignore_errors=True)

    async def _run_rtltcp(self, index: int, spec: dict) -> str:
        """Hand the stick to rtl_tcp, so a program such as GQRX can use it over the network."""
        tail = ToolTail()
        port = spec["rtl_tcp_port"]
        proc = await asyncio.create_subprocess_exec(
            *pipelines.rtltcp_args(self.cfg, index, spec),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE, env=self.cfg.tool_env(),
        )
        self.rtl_tcp = {"address": f"{self.cfg.rtl_tcp_bind}:{port}", "client": False}
        reader = asyncio.create_task(_log_stderr(self.serial, proc.stderr, tail, self._on_reset))
        self._publish("listening", "")
        try:
            while proc.returncode is None:
                try:
                    await aio.wait_for(proc.wait(), RTL_TCP_CHECK_SECONDS)
                except asyncio.TimeoutError:
                    pass
                # rtl_tcp's own messages go to a buffered stdout, so count connections to its port instead.
                connected = any(local[1] == port for local, _ in await asyncio.to_thread(feeds.established, proc.pid))
                if connected != self.rtl_tcp.get("client"):
                    self.rtl_tcp = {**self.rtl_tcp, "client": connected}
                    if connected:
                        self.last_call_at = time.time()
                    self._publish()
            await _drained(reader)
            return exit_message("rtl_tcp", proc.returncode, tail)
        finally:
            await stop_process(proc)
            reader.cancel()

    async def _run_tuner(self, index: int, spec: dict) -> str:
        """The web tuner: rtl_tcp on loopback, read by a TunerSession that steers it live."""
        try:
            from . import tuner, tuner_session
        except ImportError:
            return "the web tuner needs numpy: install it into SentrySDR's venv (README, \"Web tuner\")"
        # Where the last session left the stick, so a restart doesn't throw away someone's tuning.
        # The rate always starts at the platform default: the owner can bump it for this session.
        saved = self.tuner_saved if self.tuner_saved.get("target_id") == spec["target_id"] else {}
        center = saved.get("center_hz", spec["frequency_hz"])
        rate = tuner.DEFAULT_RATE
        gain = saved.get("gain_db", spec.get("gain_db"))
        port = tuner_session.free_port()
        tail = ToolTail()
        proc = await asyncio.create_subprocess_exec(
            *pipelines.tuner_args(self.cfg, index, spec, port, rate, center),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE, env=self.cfg.tool_env(),
        )
        reader = asyncio.create_task(_log_stderr(self.serial, proc.stderr, tail, self._on_reset))
        session = tuner_session.TunerSession(port, center, rate, gain, lambda kind, data: self.sup.tuner_out(self.serial, kind, data),
                                             asyncio.get_running_loop())
        session.start()
        self.tuner = session
        self._publish("listening", "")
        try:
            while proc.returncode is None and session.alive():
                try:
                    await aio.wait_for(proc.wait(), 1.0)
                except asyncio.TimeoutError:
                    pass
                self.tuner_saved = {"target_id": spec["target_id"], "center_hz": session.center_hz,
                                    "rate": session.rate, "gain_db": session.gain_db}
            if proc.returncode is None:
                return session.error or "the tuner stopped"
            await _drained(reader)
            return exit_message("rtl_tcp", proc.returncode, tail)
        finally:
            self.tuner = None
            await session.stop()
            self.sup.tuner_out(self.serial, "json", {"t": "state", "running": False})
            await stop_process(proc)
            reader.cancel()

    async def _run_acars(self, index: int, spec: dict) -> str:
        tail = ToolTail()
        proc = await asyncio.create_subprocess_exec(
            *pipelines.acars_args(self.cfg, index, spec),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=self.cfg.tool_env(),
            limit=acars.MAX_LINE * 2,
        )
        reader = asyncio.create_task(_log_stderr(self.serial, proc.stderr, tail, self._on_reset))
        self._publish("listening", "")
        try:
            while True:
                try:
                    line = await proc.stdout.readline()
                except ValueError:  # a line over the limit; readline has already dropped it
                    continue
                if not line:
                    break
                message = acars.parse_line(line)
                if message is not None:
                    self.last_call_at = time.time()
                    self.sup.tracks("acars", self.serial, {"message": message, "target_id": spec["target_id"]})
            await proc.wait()
            await _drained(reader)
            return exit_message("acarsdec", proc.returncode, tail)
        finally:
            await stop_process(proc)
            reader.cancel()

    async def _check_feeds(self, pid: int, addresses: dict[str, set[str]], beast_port: int | None) -> None:
        """Which aggregators readsb is connected to, and how many local programs read its Beast port."""
        connections = await asyncio.to_thread(feeds.established, pid)
        remotes = {remote[0] for local, remote in connections if local[1] != beast_port}
        status = {"aggregators": {key: bool(found & remotes) for key, found in addresses.items()}}
        if beast_port:
            status["local_clients"] = sum(1 for local, _ in connections if local[1] == beast_port)
        if status != self.feed_status:
            self.feed_status = status
            self._publish()

    async def _run_ais(self, index: int, spec: dict) -> str:
        tail = ToolTail()
        proc = await asyncio.create_subprocess_exec(
            *pipelines.ais_args(self.cfg, index, spec),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=self.cfg.tool_env(),
        )
        reader = asyncio.create_task(_log_stderr(self.serial, proc.stderr, tail, self._on_reset))
        settings = spec.get("feeds") or {}
        if settings.get("udp") or settings.get("community"):
            # UDP has no connection to check, so this only says what is being sent.
            self.feed_status = {"sending": [d["service"] for d in settings.get("udp") or []] + (["community"] if settings.get("community") else [])}
        vessels: dict[str, dict] = {}
        last_push = 0.0
        self._publish("listening", "")
        try:
            while line := await proc.stdout.readline():
                merge_ais_message(vessels, line)
                now = time.time()
                if now - last_push >= 2.0:
                    last_push = now
                    for mmsi in [m for m, v in vessels.items() if now - v["seen_at"] > AIS_EXPIRY_SECONDS]:
                        del vessels[mmsi]
                    self.sup.tracks("ais", self.serial, {"vessels": list(vessels.values())})
            await proc.wait()
            await _drained(reader)
            return exit_message("AIS-catcher", proc.returncode, tail)
        finally:
            await stop_process(proc)
            reader.cancel()


AIS_FIELDS = ("lat", "lon", "speed", "heading", "course", "shipname", "callsign", "destination", "shiptype", "status")


def merge_ais_message(vessels: dict[str, dict], line: bytes) -> None:
    """Merge one AIS-catcher JSON message; static and position data arrive separately."""
    try:
        message = json.loads(line)
        mmsi = str(message["mmsi"])
    except (ValueError, KeyError, TypeError):
        return
    vessel = vessels.setdefault(mmsi, {"mmsi": mmsi})
    for field in AIS_FIELDS:
        if field in message:
            vessel[field] = message[field]
    vessel["seen_at"] = time.time()


async def benchmark_machine() -> dict:
    """How much multi-channel this machine can do. No stick needed, so nothing pauses."""
    try:
        from . import tuner
    except ImportError:
        raise MeasureError("Multi-channel needs numpy, which isn't installed on this machine.") from None
    return await asyncio.to_thread(tuner.benchmark, pipelines.MULTI_MAX_CHANNELS)


class Supervisor:
    """Applies desired assignments, and only ever touches configured serials."""

    def __init__(self, cfg: Config, call_sink: CallSink, pcm: PcmSink, tracks: TrackSink, status: Status,
                 enumerate_fn: Callable[[], list[str]] = sdr.enumerate_serials,
                 present_fn: Callable[[], set[str] | None] | None = None,
                 tuner_out: Callable[[str, str, object], None] | None = None,
                 data_sink: Callable[[str, dict, dict], None] | None = None):
        self.cfg, self.call_sink, self.pcm, self.tracks, self.status = cfg, call_sink, pcm, tracks, status
        # A decoded data message: (serial, its running spec, {"at", "kind", "text"}).
        self.data = data_sink or (lambda *_: None)
        # A web tuner's output: (serial, "frame", bytes) or (serial, "json", dict).
        self.tuner_out = tuner_out or (lambda *_: None)
        self.enumerate = enumerate_fn
        # Real sticks are checked in sysfs, which opens nothing. A stand-in list answers for itself.
        if present_fn is None:
            present_fn = sdr.present_serials if enumerate_fn is sdr.enumerate_serials else (lambda: set(enumerate_fn()))
        self.present = present_fn
        self.tmp_dir = cfg.recordings_dir / ".tmp"
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        for leftover in self.tmp_dir.iterdir():
            if leftover.is_dir():
                shutil.rmtree(leftover, ignore_errors=True)
            else:
                leftover.unlink(missing_ok=True)
        self.workers = {serial: Worker(self, serial) for serial in cfg.serials}
        self._start_lock = asyncio.Lock()
        self._next_start = 0.0

    @contextlib.asynccontextmanager
    async def starting(self):
        """One SDR at a time finds its stick and starts its tool, START_GAP_SECONDS apart.

        Held while the stick list is read, which briefly opens every stick. The tool starts
        straight after, and the next SDR waits until it has had time to open.
        """
        async with self._start_lock:
            wait = self._next_start - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                yield
            finally:
                self._next_start = time.monotonic() + START_GAP_SECONDS

    async def apply(self, assignments: dict[str, dict | None]) -> None:
        for serial, worker in self.workers.items():
            await worker.apply(assignments.get(serial))

    async def measure(self, serial: str, **request) -> dict:
        worker = self.workers.get(serial)
        if worker is None:
            raise MeasureError("That SDR isn't in sdr.serials on this node.")
        if request.get("op") == "detect":
            return await worker.detect()
        if request.get("op") == "benchmark":
            return await benchmark_machine()
        return await worker.measure(**request)

    def tuner_command(self, serial: str, message: dict) -> bool:
        """Steer a running web tuner. False when that SDR isn't running one."""
        worker = self.workers.get(serial)
        if worker is None or worker.tuner is None:
            return False
        worker.tuner.command(message)
        return True

    async def restart(self, serial: str) -> None:
        worker = self.workers.get(serial)
        if worker is None:
            raise MeasureError("That SDR isn't in sdr.serials on this node.")
        await worker.restart()

    async def shutdown(self) -> None:
        await asyncio.gather(*(w.stop() for w in self.workers.values()), return_exceptions=True)
