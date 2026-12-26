"""The radio engine with fake tools, and a real master/slave link over sockets."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import socket
import stat
import sys
import threading
import textwrap
import time
import tomllib
import uuid
from array import array
from pathlib import Path

import httpx
import pytest
import uvicorn

from sentrysdr import engine, pipelines
from sentrysdr.__main__ import cmd_list_sdrs, cmd_measure
from sentrysdr.config import Config
from sentrysdr.context import Context
from sentrysdr.engine import PcmFramer, Supervisor
from sentrysdr.live import LiveHub, silence_needed
from sentrysdr.models import Node, Recorder, Recording, Source, Target
from sentrysdr.slave import TRACKS_BUFFER_MAX, NodeRevoked, Slave, encode_live_frame, ws_url
from sentrysdr.web import create_app
from sentrysdr.web.routes_nodes import decode_live_frame

from .conftest import ADMIN_EMAIL, add_user, client_for, make_config
from .test_unitids import ge_star_samples, mdc_samples, pcm

# Emits two bursts of PCM separated by a silent gap, like a squelch closing.
FAKE_RTL_FM = """\
#!/usr/bin/env python3
import sys, time
out = sys.stdout.buffer
for burst in range(2):
    for _ in range(8):
        out.write(b"\\x10\\x00" * 800); out.flush(); time.sleep(0.05)
    time.sleep(0.8)
time.sleep(60)
"""


def install_tool(directory, name, source):
    directory.mkdir(exist_ok=True)
    path = directory / name
    path.write_text(source)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def spec(**overrides):
    return pipelines.sanitize_spec({
        "recorder_id": 1, "recorder_name": "r", "source_id": 1, "source_name": "s", "target_id": 1,
        "target_name": "K1ABC", "frequency_hz": 444_444_000, "modulation": "nfm", "squelch": -41.1, **overrides,
    })


async def wait_for(condition, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        await asyncio.sleep(0.05)
    return False


def supervisor(cfg, calls, pcm=None, statuses=None, tracks=None, devices=("SER1", "SER2"), data=None):
    async def sink(meta, path):
        calls.append((meta, path.read_bytes()[:3], path.stat().st_size))
    return Supervisor(
        cfg, sink, pcm or (lambda *_: None), tracks or (lambda *_: None),
        (lambda serial, status: statuses.setdefault(serial, []).append(status)) if statuses is not None else (lambda *_: None),
        enumerate_fn=lambda: list(devices), data_sink=data,
    )


# --- call detection --------------------------------------------------------
async def test_each_transmission_becomes_one_mp3_call(tmp_path):
    bins = tmp_path / "bin"
    install_tool(bins, "rtl_fm", FAKE_RTL_FM)
    cfg = make_config(tmp_path, bin_dirs=[bins])
    calls, chunks = [], []
    sup = supervisor(cfg, calls, pcm=lambda serial, data, rate: chunks.append((serial, rate)))
    try:
        await sup.apply({"SER1": spec()})
        assert await wait_for(lambda: len(calls) >= 2)
    finally:
        await sup.shutdown()
    meta, head, size = calls[0]
    assert meta["target_name"] == "K1ABC" and meta["serial"] == "SER1" and 0.3 < meta["duration"] < 1.0
    assert (head == b"ID3" or head[0] == 0xFF) and size > 0
    assert chunks[0] == ("SER1", 16000)
    assert list((cfg.recordings_dir / ".tmp").glob("*.raw")) == []


async def test_single_channel_reports_processing_load(tmp_path):
    bins = tmp_path / "bin"
    install_tool(bins, "rtl_fm", "#!/usr/bin/env python3\nimport sys,time\nwhile True:\n  sys.stdout.buffer.write(b'\\x10\\x00'*1600);sys.stdout.flush();time.sleep(0.05)\n")
    statuses = {}
    sup = supervisor(make_config(tmp_path, bin_dirs=[bins]), [], statuses=statuses)
    try:
        await sup.apply({"SER1": spec(tone_filter="high")})
        assert await wait_for(lambda: any(s.get("load") is not None for s in statuses.get("SER1", [])), timeout=10)
        loads = [s["load"] for s in statuses["SER1"] if s.get("load") is not None]
        assert loads and 0 <= loads[-1] < 1
    finally:
        await sup.shutdown()


async def test_huge_stderr_line_does_not_hang_the_tool(tmp_path):
    bins = tmp_path / "bin"
    install_tool(bins, "rtl_fm", "#!/usr/bin/env python3\nimport sys,time\nsys.stderr.write('x'*300000);sys.stderr.flush()\nfor i in range(10):\n  sys.stderr.write('y'*100000);sys.stdout.buffer.write(b'A'*3200);sys.stdout.flush();time.sleep(0.02)\ntime.sleep(60)\n")
    calls = []
    sup = supervisor(make_config(tmp_path, bin_dirs=[bins]), calls)
    await sup.apply({"SER1": spec()})
    assert await wait_for(lambda: len(calls) == 1)
    await sup.shutdown()


async def test_call_shorter_than_minimum_discarded(tmp_path):
    bins = tmp_path / "bin"
    install_tool(bins, "rtl_fm", "#!/usr/bin/env python3\nimport sys,time\nsys.stdout.buffer.write(b'\\0\\0'*100);sys.stdout.flush();time.sleep(60)\n")
    calls = []
    sup = supervisor(make_config(tmp_path, bin_dirs=[bins], min_call_seconds=0.5), calls)
    await sup.apply({"SER1": spec()})
    await asyncio.sleep(1.0)
    worker = sup.workers["SER1"]
    # A blip shorter than min_call_seconds isn't a call: no ON AIR, no last activity.
    assert not worker.in_call and worker.last_call_at is None
    await sup.shutdown()
    assert calls == []


async def test_retune_saves_call_in_progress(tmp_path):
    bins = tmp_path / "bin"
    install_tool(bins, "rtl_fm", "#!/usr/bin/env python3\nimport sys,time\nwhile True:\n  sys.stdout.buffer.write(b'\\1\\0'*1600);sys.stdout.flush();time.sleep(0.05)\n")
    calls = []
    sup = supervisor(make_config(tmp_path, bin_dirs=[bins]), calls)
    await sup.apply({"SER1": spec()})
    worker = sup.workers["SER1"]
    assert await wait_for(lambda: worker.in_call)
    await asyncio.sleep(0.5)
    await sup.apply({"SER1": spec(frequency_hz=145_000_000)})
    assert await wait_for(lambda: len(calls) == 1)
    assert calls[0][0]["frequency_hz"] == 444_444_000
    await sup.shutdown()


async def test_long_carrier_is_split(tmp_path):
    bins = tmp_path / "bin"
    install_tool(bins, "rtl_fm", "#!/usr/bin/env python3\nimport sys,time\nwhile True:\n  sys.stdout.buffer.write(b'\\1\\0'*1600);sys.stdout.flush();time.sleep(0.05)\n")
    calls = []
    sup = supervisor(make_config(tmp_path, bin_dirs=[bins], max_call_seconds=1), calls)
    await sup.apply({"SER1": spec()})
    assert await wait_for(lambda: len(calls) >= 2)
    await sup.shutdown()


# --- only configured SDRs are touched --------------------------------------
async def test_unconfigured_serial_never_started(tmp_path):
    bins = tmp_path / "bin"
    marker = tmp_path / "started"
    install_tool(bins, "rtl_fm", f"#!/bin/sh\ntouch {marker}\nsleep 60\n")
    sup = supervisor(make_config(tmp_path, bin_dirs=[bins], serials=["SER1"]), [], devices=("SER1", "OTHER"))
    await sup.apply({"OTHER": spec()})
    await asyncio.sleep(0.3)
    await sup.shutdown()
    assert not marker.exists()


async def test_correct_device_index_used(tmp_path):
    bins = tmp_path / "bin"
    out = tmp_path / "args"
    install_tool(bins, "rtl_fm", f"#!/bin/sh\necho \"$@\" > {out}\nsleep 60\n")
    sup = supervisor(make_config(tmp_path, bin_dirs=[bins], serials=["00000001"]), [], devices=("OTHER", "SPARE", "00000001"))
    await sup.apply({"00000001": spec()})
    assert await wait_for(out.exists)
    await sup.shutdown()
    assert out.read_text().startswith("-d 2 ")


async def test_missing_sdr_and_missing_tool_reported_not_fatal(tmp_path):
    statuses = {}
    sup = supervisor(make_config(tmp_path), [], statuses=statuses, devices=())
    await sup.apply({"SER1": spec()})
    assert await wait_for(lambda: any(s["error"] == "SDR not connected" for s in statuses.get("SER1", [])))
    await sup.shutdown()

    statuses = {}
    cfg = make_config(tmp_path, bin_dirs=[tmp_path / "none"])
    cfg.binary = lambda name: f"/nonexistent/{name}"
    sup = supervisor(cfg, [], statuses=statuses)
    await sup.apply({"SER1": spec()})
    assert await wait_for(lambda: any("not installed" in s["error"] for s in statuses.get("SER1", [])))
    await sup.shutdown()


async def test_digital_pipeline_pipes_tuner_into_decoder(tmp_path):
    bins = tmp_path / "bin"
    install_tool(bins, "rtl_fm", "#!/usr/bin/env python3\nimport sys,time\nfor i in range(10):\n  sys.stdout.buffer.write(b'A'*400);sys.stdout.flush();time.sleep(0.02)\ntime.sleep(60)\n")
    # A stand-in decoder: proves stdin is the tuner, and emits its input as audio.
    install_tool(bins, "dsd-fme", "#!/usr/bin/env python3\nimport sys\nwhile d:=sys.stdin.buffer.read1(4096):\n  sys.stdout.buffer.write(d);sys.stdout.flush()\n")
    calls = []
    sup = supervisor(make_config(tmp_path, bin_dirs=[bins]), calls)
    await sup.apply({"SER1": spec(modulation="p25p1")})
    assert await wait_for(lambda: len(calls) == 1)
    await sup.shutdown()
    assert calls[0][0]["modulation"] == "p25p1"


def test_decoder_heard_reads_p25_unit_ids():
    heard = engine.DecoderHeard()
    assert heard.feed("15:49:56 Sync: +P25p1 WACN: BB800; SYS: 280; NAC/CC: 415; LDU1  Group Voice Channel User - Group 123 Source 456 LSD: 00 00")
    assert heard.unit_id == "456" and heard.unit_at
    assert heard.feed("15:49:57 Sync: +P25p1 NAC/CC: 415; LDU1  Unit to Unit Voice Channel User - Target 789 Source 321")
    assert heard.unit_id == "321"
    assert heard.feed("15:49:58 Sync: +P25p1 NAC/CC: 415; LDU1  Unit to Unit Voice Channel User - ExtendedTGT: 789; SRC: 654;")
    assert heard.unit_id == "654"
    assert heard.feed("15:49:59 Sync: +P25p1 NAC/CC: 415; LDU1  Group Voice Channel User - Group 123 Source 0")
    assert heard.unit_id == "654"
    assert engine.clean_unit_id("0") is None and engine.clean_unit_id("16777216") is None


def test_decoder_heard_reports_complete_data_messages():
    heard = engine.DecoderHeard()
    assert heard.feed("15:49:56 Sync: +P25p1 WACN: BB800; SYS: 280; NAC/CC: 415; RFSS: 005; Site: 004;  TSBK")
    assert heard.feed(" Network Status Broadcast TSBK - Abbreviated ")
    assert heard.feed("  WACN [BB800] SYSID [280] NAC [19F]")
    assert heard.feed("15:49:57 Sync: +P25p1 NAC/CC: 415;  TSBK")
    events = heard.take_events()
    assert len(events) == 1
    assert events[0]["kind"] == "Network Status Broadcast"
    assert "WACN [BB800] SYSID [280]" in events[0]["text"]
    assert heard.take_events() == []

    assert heard.feed(" Synchronization Broadcast")
    assert heard.feed("  Date: 2026.12.07 Time: 20:41:07 UTC")
    assert heard.feed("15:50:00 Sync: +P25p1 NAC/CC: 415;  TSBK")
    events = heard.take_events()
    assert len(events) == 1
    assert events[0]["kind"] == "Synchronization Broadcast"
    assert events[0]["text"].endswith("Date: 2026.12.07 Time: 20:41:07 UTC")


def test_a_bare_control_sync_is_logged_periodically(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(engine.time, "time", lambda: clock[0])
    heard = engine.DecoderHeard()
    assert heard.feed("15:49:56 Sync: +P25p1 WACN: BB800; SYS: 280; NAC/CC: 415; RFSS: 005; Site: 004;  TSBK")
    assert heard.take_events() == []
    clock[0] += 31
    assert heard.feed("15:50:27 Sync: +P25p1 WACN: BB800; SYS: 280; NAC/CC: 415; RFSS: 005; Site: 004;  TSBK")
    events = heard.take_events()
    assert len(events) == 1 and events[0]["kind"] == "Control channel"
    assert "Site 004" in events[0]["text"]
    clock[0] += 1
    assert heard.feed("15:50:28 Sync: +P25p1 WACN: BB800; SYS: 280; NAC/CC: 415; RFSS: 005; Site: 004;  TSBK")
    assert heard.take_events() == []  # the 30-second floor holds across syncs


def test_decoder_heard_summarizes_control_data():
    heard = engine.DecoderHeard()
    assert heard.feed("15:49:56 Sync: +P25p1 WACN: BB800; SYS: 280; NAC/CC: 415; RFSS: 005; Site: 004;  TSBK")
    assert heard.at
    assert heard.note == "P25p1 · WACN BB800 · SYS 280 · NAC 415 · RFSS 005 · Site 004 · TSBK"
    assert heard.feed(" Synchronization Broadcast")
    assert heard.feed("  Date: 2026.12.07 Time: 20:41:07 UTC")
    assert heard.note.endswith("2026.12.07 20:41:07 UTC")
    assert heard.feed("15:50:00 Sync: +P25p1 WACN: BB800; SYS: 280; NAC/CC: 415; RFSS: 005; Site: 004;  TSBK")
    assert heard.feed("  MFID 90 (Moto); Opcode: 0E; 0000000000000000")
    assert "MFID 90" in heard.note and heard.note.endswith("2026.12.07 20:41:07 UTC")
    assert not heard.feed("Sync: no sync")


async def test_digital_data_messages_are_emitted(tmp_path):
    bins = tmp_path / "bin"
    install_tool(bins, "rtl_fm", "#!/usr/bin/env python3\nimport time\ntime.sleep(60)\n")
    install_tool(bins, "dsd-fme", """#!/usr/bin/env python3
import sys, time
sys.stderr.write("15:49:56 Sync: +P25p1 WACN: BB800; SYS: 280; NAC/CC: 415; RFSS: 005; Site: 004;  TSBK\\n")
sys.stderr.write(" Network Status Broadcast TSBK - Abbreviated\\n")
sys.stderr.write("  WACN [BB800] SYSID [280] NAC [19F]\\n")
sys.stderr.flush()
time.sleep(1.1)
sys.stderr.write("15:49:57 Sync: +P25p1 NAC/CC: 415;  TSBK\\n")
sys.stderr.flush()
time.sleep(60)
""")
    events = []
    sup = supervisor(make_config(tmp_path, bin_dirs=[bins]), [],
                     data=lambda serial, spec, event: events.append(event))
    try:
        await sup.apply({"SER1": spec(modulation="p25p1")})
        assert await wait_for(lambda: any(e.get("kind") == "Network Status Broadcast" for e in events))
        assert any("WACN [BB800] SYSID [280]" in e["text"] for e in events)
    finally:
        await sup.shutdown()


async def test_p25_voice_call_keeps_unit_id(tmp_path):
    bins = tmp_path / "bin"
    install_tool(bins, "rtl_fm", "#!/usr/bin/env python3\nimport sys,time\nsys.stdout.buffer.write(b'\\x10\\x00'*3200);sys.stdout.buffer.flush();time.sleep(60)\n")
    install_tool(bins, "dsd-fme", """#!/usr/bin/env python3
import sys, time
sys.stderr.write("15:49:56 Sync: +P25p1 WACN: BB800; SYS: 280; NAC/CC: 415; LDU1  Group Voice Channel User - Group 123 Source 456 LSD: 00 00\\n")
sys.stderr.flush()
data = sys.stdin.buffer.read(6400)
sys.stdout.buffer.write(data)
sys.stdout.buffer.flush()
time.sleep(60)
""")
    calls = []
    sup = supervisor(make_config(tmp_path, bin_dirs=[bins]), calls)
    try:
        await sup.apply({"SER1": spec(modulation="p25p1")})
        assert await wait_for(lambda: len(calls) == 1)
        assert calls[0][0]["unit_id"] == "456"
    finally:
        await sup.shutdown()


def test_unit_id_toggles_round_trip_through_specs():
    single = spec(modulation="nfm", mdc=True, ge_star=True, ge_star_format="E")
    assert (single["mdc"], single["ge_star"], single["ge_star_format"]) == (True, True, "E")
    multi = pipelines.sanitize_spec({
        **spec(modulation="nfm"), "kind": "multi", "rate": 250_000,
        "multi": [{"recorder_id": 1, "target_id": 1, "frequency_hz": 444_444_000,
                   "modulation": "nfm", "mdc": True, "ge_star": True, "ge_star_format": "C"}],
    })
    channel = multi["multi"][0]
    assert (channel["mdc"], channel["ge_star"], channel["ge_star_format"]) == (True, True, "C")


async def test_analog_call_decodes_unit_id_when_enabled(tmp_path):
    samples = pcm(mdc_samples(456, offset=40, noise=200))
    calls = []
    cfg = make_config(tmp_path)

    async def sink(meta, path):
        calls.append(meta)

    writer = engine.CallWriter(cfg, spec(modulation="nfm", mdc=True), "SER1", 16000, tmp_path, sink)
    writer.feed_signaling(samples)
    writer.write(b"\x00\x00" * 3200)  # 0.2 s of audio; enough for a call
    assert await writer.finish() is True
    assert calls[0]["unit_id"] == "456" and calls[0]["unit_ids"] == ["456"]


async def test_analog_call_keeps_two_distinct_mdc_unit_ids(tmp_path):
    samples = pcm(mdc_samples(24, offset=400, noise=200)) + pcm(mdc_samples(4369, offset=400, noise=200))
    calls = []
    cfg = make_config(tmp_path)

    async def sink(meta, path):
        calls.append(meta)

    writer = engine.CallWriter(cfg, spec(modulation="nfm", mdc=True), "SER1", 16000, tmp_path, sink)
    writer.feed_signaling(samples)
    writer.write(b"\x00\x00" * 3200)
    assert await writer.finish() is True
    assert calls[0]["unit_id"] == "24" and calls[0]["unit_ids"] == ["24", "4369"]


async def test_analog_call_decodes_ge_star_when_enabled(tmp_path):
    samples = pcm(ge_star_samples(12345, "B", offset=40, noise=200))
    calls = []
    cfg = make_config(tmp_path)

    async def sink(meta, path):
        calls.append(meta)

    writer = engine.CallWriter(cfg, spec(modulation="nfm", ge_star=True, ge_star_format="B"),
                               "SER1", 16000, tmp_path, sink)
    writer.feed_signaling(samples)
    writer.write(b"\x00\x00" * 3200)
    assert await writer.finish() is True
    assert calls[0]["unit_id"] == "12345" and calls[0]["unit_ids"] == ["12345"]


async def test_engine_analog_call_decodes_mdc_unit_id(tmp_path):
    bins = tmp_path / "bin"
    raw = tmp_path / "mdc.raw"
    raw.write_bytes(pcm(mdc_samples(456, offset=40, noise=200)))
    install_tool(bins, "rtl_fm", f"#!/usr/bin/env python3\nimport sys,time\nsys.stdout.buffer.write(open({str(raw)!r},'rb').read());sys.stdout.buffer.flush();time.sleep(60)\n")
    calls = []
    sup = supervisor(make_config(tmp_path, bin_dirs=[bins]), calls)
    try:
        await sup.apply({"SER1": spec(modulation="nfm", mdc=True)})
        assert await wait_for(lambda: len(calls) == 1)
        assert calls[0][0]["unit_id"] == "456" and calls[0][0]["unit_ids"] == ["456"]
    finally:
        await sup.shutdown()


async def test_digital_data_updates_status_without_a_call(tmp_path):
    bins = tmp_path / "bin"
    install_tool(bins, "rtl_fm", "#!/usr/bin/env python3\nimport time\ntime.sleep(60)\n")
    install_tool(bins, "dsd-fme", """#!/usr/bin/env python3
import sys, time
sys.stderr.write("15:49:56 Sync: +P25p1 WACN: BB800; SYS: 280; NAC/CC: 415; RFSS: 005; Site: 004;  TSBK\\n")
sys.stderr.write(" Synchronization Broadcast\\n")
sys.stderr.write("  Date: 2026.12.07 Time: 20:41:07 UTC\\n")
sys.stderr.flush()
time.sleep(1.1)
sys.stderr.write("15:49:57 Sync: +P25p1 NAC/CC: 415;  TSBK\\n")
sys.stderr.flush()
time.sleep(60)
""")
    calls, statuses = [], {}
    sup = supervisor(make_config(tmp_path, bin_dirs=[bins]), calls, statuses=statuses)
    try:
        await sup.apply({"SER1": spec(modulation="p25p1")})
        assert await wait_for(lambda: any(
            s.get("heard", "").endswith("20:41:07 UTC") for s in statuses.get("SER1", [])))
        assert statuses["SER1"][-1]["last_heard_at"]
        assert "WACN BB800" in statuses["SER1"][-1]["heard"]
        assert calls == []
    finally:
        await sup.shutdown()


async def test_ais_pipeline_publishes_vessels(tmp_path):
    bins = tmp_path / "bin"
    install_tool(bins, "AIS-catcher", "#!/usr/bin/env python3\nimport time\nfor i in range(30):\n  print('{\"mmsi\":123,\"lat\":1.0,\"lon\":2.0}',flush=True);time.sleep(0.1)\ntime.sleep(60)\n")
    tracks = []
    sup = supervisor(make_config(tmp_path, bin_dirs=[bins]), [], tracks=lambda *a: tracks.append(a))
    await sup.apply({"SER1": spec(kind="ais", modulation="ais", frequency_hz=162_000_000)})
    assert await wait_for(lambda: tracks)
    await sup.shutdown()
    assert tracks[0][0] == "ais" and tracks[0][2]["vessels"][0]["mmsi"] == "123"


async def test_sdrs_on_one_machine_start_apart(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "START_GAP_SECONDS", 0.4)
    bins, log = tmp_path / "bin", tmp_path / "starts"
    install_tool(bins, "AIS-catcher", f"#!/usr/bin/env python3\nimport time\nopen({str(log)!r}, 'a').write(repr(time.time()) + chr(10))\ntime.sleep(60)\n")
    serials = ["S1", "S2", "S3", "S4"]
    sup = supervisor(make_config(tmp_path, bin_dirs=[bins], serials=serials), [], devices=serials)
    try:
        await sup.apply({s: spec(kind="ais", modulation="ais", frequency_hz=162_000_000) for s in serials})
        assert await wait_for(lambda: log.exists() and len(log.read_text().split()) == 4, timeout=5)
        times = sorted(float(t) for t in log.read_text().split())
        gaps = [b - a for a, b in zip(times, times[1:])]
        assert all(gap >= 0.35 for gap in gaps), gaps
    finally:
        await sup.shutdown()


async def test_a_start_waiting_its_turn_can_be_stopped(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "START_GAP_SECONDS", 30)
    bins = tmp_path / "bin"
    install_tool(bins, "AIS-catcher", "#!/bin/sh\nexec sleep 60\n")  # exec: no child left holding the pipes
    sup = supervisor(make_config(tmp_path, bin_dirs=[bins]), [])
    try:
        await sup.apply({"SER1": spec(kind="ais", modulation="ais", frequency_hz=162_000_000),
                         "SER2": spec(kind="ais", modulation="ais", frequency_hz=162_000_000)})
        await asyncio.sleep(0.3)
        started = time.monotonic()
        await sup.apply({"SER1": None, "SER2": None})  # SER2 is still waiting for the gap
        assert time.monotonic() - started < 5
        assert not sup._start_lock.locked()
    finally:
        await sup.shutdown()


# What librtlsdr and AIS-catcher print when the host's usbfs memory limit is used up.
USBFS_OUTPUT = ("Failed to submit transfer 3!\nPlease increase your allowed usbfs buffer size with the following command:\n"
                "echo 0 > /sys/module/usbcore/parameters/usbfs_memory_mb\n<3>RTLSDR: lost device. Terminating.\n")


async def test_ais_out_of_usb_memory_says_so(tmp_path):
    bins = tmp_path / "bin"
    install_tool(bins, "AIS-catcher", f"#!/usr/bin/env python3\nimport sys\nsys.stderr.write({USBFS_OUTPUT!r})\n")
    sup = supervisor(make_config(tmp_path, bin_dirs=[bins]), [])
    worker = sup.workers["SER1"]
    try:
        await sup.apply({"SER1": spec(kind="ais", modulation="ais", frequency_hz=162_000_000)})
        assert await wait_for(lambda: worker.error)
        assert "usbfs_memory_mb" in worker.error and "USB buffer memory" in worker.error and "lost device" not in worker.error
    finally:
        await sup.shutdown()


def test_exit_message_keeps_the_last_lines():
    tail = engine.ToolTail(["Found 1 device(s)", "Tuned to 162 MHz", "Tuned to 162 MHz", "<3>RTLSDR: lost device. Terminating."])
    assert engine.exit_message("AIS-catcher", 0, tail) == \
        "AIS-catcher exited (0) Found 1 device(s) / Tuned to 162 MHz / RTLSDR: lost device. Terminating."
    long = engine.ToolTail(["x" * 200, "y" * 200, "the last line"])
    message = engine.exit_message("readsb", 1, long)
    assert len(message) <= engine.FAULT_LENGTH and message.endswith("the last line") and "xxx" not in message
    assert engine.exit_message("acarsdec", 0, engine.ToolTail()) == "acarsdec exited (0)"


async def test_a_last_line_without_a_newline_is_kept():
    stream = asyncio.StreamReader()
    stream.feed_data(b"first\nRTLSDR: lost device. Terminating.")
    stream.feed_eof()
    tail = engine.ToolTail()
    await engine._log_stderr("S", stream, tail)
    assert tail == ["first", "RTLSDR: lost device. Terminating."]


async def test_usbfs_lines_are_remembered_after_they_scroll_away():
    stream = asyncio.StreamReader()
    stream.feed_data(b"Failed to submit transfer 0!\n" + b"".join(b"line %d\n" % i for i in range(10)))
    stream.feed_eof()
    tail = engine.ToolTail()
    await engine._log_stderr("S", stream, tail)
    assert tail.usbfs and len(tail) == engine.TAIL_LINES


async def test_adsb_pipeline_reads_written_json(tmp_path):
    bins = tmp_path / "bin"
    install_tool(bins, "readsb", textwrap.dedent("""\
        #!/usr/bin/env python3
        import json, sys, time
        out = sys.argv[sys.argv.index("--write-json") + 1]
        json.dump({"aircraft": [{"hex": "abc123", "lat": 1, "lon": 2}]}, open(out + "/aircraft.json", "w"))
        time.sleep(60)
        """))
    tracks = []
    sup = supervisor(make_config(tmp_path, bin_dirs=[bins]), [], tracks=lambda *a: tracks.append(a))
    await sup.apply({"SER1": spec(kind="adsb", modulation="adsb", frequency_hz=1_090_000_000)})
    assert await wait_for(lambda: tracks)
    await sup.shutdown()
    assert tracks[0][2]["aircraft"][0]["hex"] == "abc123"


async def test_turning_on_a_feed_restarts_readsb_with_it(tmp_path):
    """Ticking the local data port on an ADS-B target that was already running used to change nothing until a restart."""
    bins = tmp_path / "bin"
    runs = tmp_path / "runs"
    install_tool(bins, "readsb", textwrap.dedent(f"""\
        #!/usr/bin/env python3
        import sys, time
        with open({str(runs)!r}, "a") as f:
            f.write(" ".join(sys.argv[1:]) + "\\n")
        time.sleep(60)
        """))
    sup = supervisor(make_config(tmp_path, bin_dirs=[bins]), [])
    adsb = dict(kind="adsb", modulation="adsb", frequency_hz=1_090_000_000)
    try:
        await sup.apply({"SER1": spec(**adsb)})
        assert await wait_for(lambda: runs.exists() and runs.read_text().count("\n") == 1)
        await sup.apply({"SER1": spec(**adsb, feeds={"beast_port": 30005})})
        assert await wait_for(lambda: runs.read_text().count("\n") == 2)
        assert "--net-bo-port 30005" in runs.read_text().splitlines()[-1]
        await sup.apply({"SER1": spec(**adsb, feeds={"beast_port": 30005}, recorder_name="renamed")})
        await asyncio.sleep(1.5)
        assert runs.read_text().count("\n") == 2  # a new name alone still doesn't restart it
    finally:
        await sup.shutdown()


# --- PCM framing -----------------------------------------------------------
def test_framer_never_splits_a_sample():
    framer = PcmFramer()
    assert framer(b"\x01\x02\x03") == b"\x01\x02"
    assert framer(b"\x04") == b"\x03\x04"
    assert framer(b"\x05") == b""


def test_stereo_is_mixed_to_mono_across_split_reads():
    framer = PcmFramer(2)
    frames = array("h", [100, 0, 0, 200, 300, 400]).tobytes()
    assert framer(frames[:5]) + framer(frames[5:]) == array("h", [100, 200, 700]).tobytes()


def test_stereo_mix_clips_instead_of_wrapping():
    framer = PcmFramer(2)
    assert array("h", framer(array("h", [30000, 30000, -30000, -30000]).tobytes())).tolist() == [32767, -32768]


@pytest.mark.parametrize("modulation,channels", [("dmr", 2), ("p25p2", 2), ("p25p1", 1), ("ysf", 1), ("nxdn48", 1), ("dstar", 1), ("nfm", 1)])
def test_channel_count_matches_dsd_fme(modulation, channels):
    assert pipelines.pcm_channels({"modulation": modulation}) == channels


def test_flags_match_the_built_tools(tmp_path):
    cfg = make_config(tmp_path)
    assert pipelines.dsd_args(cfg, {"modulation": "dmr"})[-1] == "-fs"
    args = pipelines.ais_args(cfg, 0, {"gain_db": 28.0, "ppm": 2})
    assert "-q" not in args and args[args.index("-o") + 1] == "5"
    assert args[args.index("-gr") + 1:args.index("-gr") + 3] == ["TUNER", "28"]


def test_tool_env_finds_private_libraries(tmp_path):
    env = make_config(tmp_path, bin_dirs=[tmp_path / "v" / "bin"]).tool_env()
    assert env["LD_LIBRARY_PATH"].split(":")[0] == str((tmp_path / "v" / "lib").resolve())


async def test_dmr_pipeline_records_stereo_as_mono(tmp_path):
    bins = tmp_path / "bin"
    install_tool(bins, "rtl_fm", "#!/usr/bin/env python3\nimport sys,time\nfor i in range(20):\n  sys.stdout.buffer.write(b'A'*640);sys.stdout.flush();time.sleep(0.02)\ntime.sleep(60)\n")
    install_tool(bins, "dsd-fme", "#!/usr/bin/env python3\nimport sys\nwhile d:=sys.stdin.buffer.read1(4096):\n  sys.stdout.buffer.write(d);sys.stdout.flush()\n")
    calls = []
    sup = supervisor(make_config(tmp_path, bin_dirs=[bins]), calls)
    await sup.apply({"SER1": spec(modulation="dmr")})
    assert await wait_for(lambda: len(calls) == 1)
    await sup.shutdown()
    # 20 x 640 bytes of stereo is 3200 frames, or 0.4 s at 8 kHz. Mono handling would double it.
    assert abs(calls[0][0]["duration"] - 0.4) < 0.01


# --- live pacing -----------------------------------------------------------
def test_no_silence_inserted_between_bursts_of_speech():
    assert silence_needed(elapsed=1.0, written=2 * 16000 - 4096, rate=16000) == 0


def test_silence_fills_a_closed_squelch_to_real_time():
    assert silence_needed(elapsed=2.0, written=0, rate=16000) == 64000


def test_silence_is_whole_samples():
    assert silence_needed(elapsed=1.23457, written=1, rate=16000) % 2 == 0


async def test_burst_arrival_keeps_stream_at_real_time(tmp_path):
    """PCM arriving every 128 ms must not gain inserted silence."""
    hub = LiveHub(make_config(tmp_path))
    queue = await hub.subscribe("k")
    stream = hub.streams["k"]
    written = []
    write = stream.proc.stdin.write
    stream.proc.stdin.write = lambda data: (written.append(len(data)), write(data))[1]
    started = time.monotonic()
    while time.monotonic() - started < 1.5:
        hub.feed("k", b"\1\0" * 2048, 16000)
        await asyncio.sleep(0.128)
    elapsed = time.monotonic() - started
    stop_started = time.monotonic()
    await hub.unsubscribe("k", queue)
    assert time.monotonic() - stop_started < 1.0, "stopping a stream must be prompt"
    assert abs(sum(written) - elapsed * 32000) < 32000 * 0.35


# --- live frame format -----------------------------------------------------
def test_live_frame_round_trip():
    assert decode_live_frame(encode_live_frame("SER1", 16000, b"\1\2")) == ("SER1", 16000, b"\1\2")


@pytest.mark.parametrize("frame", [b"", b"\x00abc", b"\xff" * 10, b"\x04a;b;\x00\x00\x3e\x80xx", b"\x04SER1\x00\x00\x00\x01xx"])
def test_malformed_live_frames_rejected(frame):
    assert decode_live_frame(frame) is None


def test_ws_url_scheme():
    assert ws_url("https://m.example.com/sdr/") == "wss://m.example.com/sdr/api/nodes/agent/ws"
    assert ws_url("http://100.64.0.2:8642") == "ws://100.64.0.2:8642/api/nodes/agent/ws"


# --- a real master and slave talking over a socket -------------------------
@pytest.fixture
def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def start_master(tmp_path, port, bins):
    cfg = make_config(
        tmp_path / "master", public_url=f"http://127.0.0.1:{port}", serials=[], bin_dirs=[bins],
        extra_origins=["https://sentry.example.com"],
    )
    (tmp_path / "master").mkdir(exist_ok=True)
    ctx = Context(cfg, enumerate_fn=lambda: [])
    app = create_app(ctx, run_background=True)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    task = asyncio.create_task(server.serve())
    assert await wait_for(lambda: server.started)
    return ctx, app, server, task


async def test_slave_enrols_records_and_uploads_to_master(tmp_path, free_port):
    bins = tmp_path / "bin"
    install_tool(bins, "rtl_fm", FAKE_RTL_FM)
    ctx, app, server, master_task = await start_master(tmp_path, free_port, bins)
    url = f"http://127.0.0.1:{free_port}"
    slave_task = None
    try:
        add_user(ctx, ADMIN_EMAIL, role="admin")
        admin = client_for(app, ADMIN_EMAIL)
        # TestClient addresses the app in-process, so this shares the running ctx.
        response = await asyncio.to_thread(admin.post, "/api/nodes", json={"name": "field-pi"})
        token = response.json()["enrollment_token"]

        (tmp_path / "slave").mkdir()
        cfg = make_config(tmp_path / "slave", role="slave", master_url=url, enrollment_token=token,
                          serials=["FIELD1"], bin_dirs=[bins])
        slave = Slave(cfg, enumerate_fn=lambda: ["FIELD1"])
        slave_task = asyncio.create_task(slave.run())
        assert await wait_for(lambda: ctx.node_links)
        node_id = next(iter(ctx.node_links))
        assert (cfg.data_dir / "node.key").stat().st_mode & 0o077 == 0
        with ctx.db() as session:
            assert session.get(Node, node_id).serials == ["FIELD1"]

        # The enrollment token can't be used a second time.
        again = await asyncio.to_thread(admin.post, "/api/nodes/agent/enroll", json={"token": token})
        assert again.status_code == 403

        # The master's UI configures the slave's SDR, and calls arrive at the master.
        source = (await asyncio.to_thread(admin.post, "/api/sources", json={"node_id": node_id, "serial": "FIELD1", "name": "Airboss"})).json()["id"]
        target = (await asyncio.to_thread(admin.post, "/api/targets", json={"name": "Air Boss", "frequency_hz": 120_000_000, "modulation": "am"})).json()["id"]
        await asyncio.to_thread(admin.post, f"/api/sources/{source}/assign", json={"target_id": target})

        def received():
            with ctx.db() as session:
                return session.query(Recording).count() >= 1
        assert await wait_for(received, 20)
        with ctx.db() as session:
            call = session.query(Recording).first()
            assert (call.node_name, call.target_name, call.source_id) == ("field-pi", "Air Boss", source)
        assert await wait_for(lambda: not list(slave.spool.glob("*.mp3")))
        rows = (await asyncio.to_thread(admin.get, "/api/sources")).json()
        assert rows[0]["node_online"] is True

        # The slave remembers assignments across restarts.
        assert slave.load_assignments()["FIELD1"]["target_name"] == "Air Boss"

        # Revoking cuts the link and the key stops working.
        await asyncio.to_thread(admin.delete, f"/api/nodes/{node_id}")
        assert await wait_for(lambda: not ctx.node_links)
    finally:
        if slave_task:
            slave_task.cancel()
            await asyncio.gather(slave_task, return_exceptions=True)
        server.should_exit = True
        await master_task


async def test_tracks_are_buffered_while_the_link_is_down(tmp_path, caplog):
    slave = Slave(make_config(tmp_path, role="slave", serials=["FIELD1"]), enumerate_fn=lambda: ["FIELD1"])
    assert slave.outgoing is None

    # Stored products survive a master restart; live data does not.
    slave._on_tracks("acars", "FIELD1", {"text": "first"})
    slave._on_tracks("acars", "FIELD1", {"text": "second"})
    slave._on_pcm("FIELD1", b"\x00" * 64, 24_000)
    slave._on_tuner("FIELD1", "frame", b"x")
    assert [json.loads(m)["data"]["text"] for m in slave.tracks_buffer] == ["first", "second"]

    sent = []

    async def send(message):
        sent.append(message)

    await slave._flush_tracks(send)
    assert [json.loads(m)["data"]["text"] for m in sent] == ["first", "second"]
    assert not slave.tracks_buffer

    # The buffer is bounded; the oldest messages drop with a warning.
    with caplog.at_level(logging.WARNING, logger="sentrysdr.slave"):
        for i in range(TRACKS_BUFFER_MAX + 5):
            slave._on_tracks("acars", "FIELD1", {"text": f"m{i}"})
    assert len(slave.tracks_buffer) == TRACKS_BUFFER_MAX
    assert json.loads(slave.tracks_buffer[0])["data"]["text"] == "m5"  # the five oldest dropped
    assert any("tracks buffer full" in record.message for record in caplog.records)

    # Once the link is back, live tracks go straight through again.
    slave.outgoing = asyncio.Queue(512)
    slave._on_tracks("acars", "FIELD1", {"text": "live"})
    assert json.loads(slave.outgoing.get_nowait())["data"]["text"] == "live"


async def test_revocation_stops_the_slave(tmp_path):
    slave = Slave(make_config(tmp_path, role="slave", serials=["FIELD1"]), enumerate_fn=lambda: ["FIELD1"])
    slave.key_file.write_text("dead-key")
    with pytest.raises(NodeRevoked):
        await slave.handle_message({"t": "revoked"})
    assert not slave.key_file.exists()


async def test_revocation_is_terminal_for_run(tmp_path, monkeypatch):
    slave = Slave(make_config(tmp_path, role="slave", serials=["FIELD1"]), enumerate_fn=lambda: ["FIELD1"])
    slave.key_file.write_text("dead-key")

    async def fake_link(key):
        slave.outgoing = asyncio.Queue(512)
        await slave.handle_message({"t": "revoked"})

    monkeypatch.setattr(slave, "_link_once", fake_link)
    with pytest.raises(NodeRevoked):  # run() exits instead of retrying the dead key forever
        await slave.run()
    assert not slave.key_file.exists()


def fake_node(ctx, serials=("FIELD1",)):
    from sentrysdr import security
    key = security.new_token()
    with ctx.db() as session:
        node = Node(name="n", status="active", key_hash=security.hash_token(key), serials=list(serials))
        session.add(node)
        session.commit()
    return key


def call_meta(**overrides):
    return json.dumps({
        "id": str(uuid.uuid4()), "serial": "FIELD1", "started_at": 1.0, "ended_at": 2.0, "duration": 1.0, **overrides,
    })


def upload(client, key, meta, audio=b"ID3audio"):
    return client.post("/api/nodes/agent/calls", headers={"Authorization": f"Bearer {key}"},
                       data={"meta": meta}, files={"audio": ("c.mp3", audio, "audio/mpeg")})


def test_call_upload_validation(ctx, app):
    key = fake_node(ctx)
    client = client_for(app)
    assert upload(client, "wrong-key", call_meta()).status_code == 401
    assert upload(client, key, call_meta()).status_code == 200
    assert upload(client, key, call_meta(serial="NOT-MINE")).status_code == 403
    assert upload(client, key, call_meta(id="../../etc/passwd")).status_code == 422
    assert upload(client, key, call_meta(), audio=b"<script>alert(1)</script>").status_code == 422
    assert upload(client, key, "not json").status_code == 422


def test_call_upload_target_must_belong_to_that_source(ctx, app):
    key = fake_node(ctx)
    client = client_for(app)
    with ctx.db() as session:
        node = session.query(Node).filter_by(name="n").one()
        source = Source(node_id=node.id, serial="FIELD1", name="Field")
        target = Target(name="Borrowed", frequency_hz=155_000_000)
        session.add_all([source, target])
        session.commit()
        source_id, target_id = source.id, target.id
    assert upload(client, key, call_meta(target_id=target_id, source_id=source_id)).status_code == 403
    with ctx.db() as session:
        session.add(Recorder(name="Field", source_id=source_id, target_id=target_id))
        session.commit()
    assert upload(client, key, call_meta(target_id=target_id, source_id=source_id)).status_code == 200


def test_call_upload_keeps_valid_p25_unit_id(ctx, app):
    key = fake_node(ctx)
    client = client_for(app)
    assert upload(client, key, call_meta(unit_id="456")).status_code == 200
    assert upload(client, key, call_meta(unit_id="not-an-id")).status_code == 200
    with ctx.db() as session:
        units = sorted(row.unit_id or "" for row in session.query(Recording).all())
    assert units == ["", "456"]


def test_call_upload_is_idempotent(ctx, app):
    key = fake_node(ctx)
    client = client_for(app)
    meta = call_meta()
    assert upload(client, key, meta).json()["stored"] is True
    assert upload(client, key, meta).json()["stored"] is False
    with ctx.db() as session:
        assert session.query(Recording).count() == 1


def test_expired_enrolment_token_refused(ctx, app):
    from sentrysdr import security
    with ctx.db() as session:
        session.add(Node(name="n", status="pending", enroll_token_hash=security.hash_token("tok"), enroll_expires_at=time.time() - 1))
        session.commit()
    assert client_for(app).post("/api/nodes/agent/enroll", json={"token": "tok"}).status_code == 403


def test_enrolment_guessing_rate_limited(app):
    client = client_for(app)
    codes = [client.post("/api/nodes/agent/enroll", json={"token": f"g{i}"}).status_code for i in range(11)]
    assert codes[:10] == [403] * 10 and codes[10] == 429


def test_slave_ignores_assignment_for_unconfigured_serial(tmp_path):
    cfg = make_config(tmp_path, role="slave", master_url="https://m.example.com", serials=["FIELD1"])
    slave = Slave(cfg, enumerate_fn=lambda: [])
    clean = slave.clean_assignments({"OTHER": spec(), "FIELD1": spec(), "BAD": {"modulation": "x"}})
    assert list(clean) == ["FIELD1"]


def test_slave_spool_limit_drops_oldest(tmp_path):
    cfg = make_config(tmp_path, role="slave", master_url="https://m.example.com", serials=["F"], spool_max_mb=1)
    slave = Slave(cfg, enumerate_fn=lambda: [])
    for index in range(3):
        (slave.spool / f"{index}.mp3").write_bytes(b"x" * 600_000)
        (slave.spool / f"{index}.json").write_text("{}")
    old = slave.spool / "0.mp3"
    import os
    os.utime(old, (1, 1))
    slave._enforce_spool_limit()
    assert not old.exists() and (slave.spool / "2.mp3").exists()


# --- a proxy's size limit must never destroy a recording ---------------------
def spooled_slave(tmp_path, names):
    cfg = Config(role="slave", master_url="https://sentry.example.com", data_dir=tmp_path / "s",
                 recordings_dir=tmp_path / "s" / "rec", log_dir=tmp_path / "s" / "logs")
    slave = Slave(cfg, enumerate_fn=lambda: [])
    for name in names:
        (slave.spool / f"{name}.json").write_text("{}")
        (slave.spool / f"{name}.mp3").write_bytes(b"audio")
    return slave


async def run_upload(slave, handler):
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await slave.upload_spool(client, "key")


@pytest.mark.asyncio
async def test_proxy_413_keeps_the_call_and_lets_the_queue_through(tmp_path):
    slave = spooled_slave(tmp_path, ["a-big", "b-small"])

    def handler(request):
        if b'filename="a-big.mp3"' in request.read():
            return httpx.Response(413, headers={"content-type": "text/html"}, text="<html>413</html>")
        return httpx.Response(200, json={"ok": True})

    await run_upload(slave, handler)
    assert (slave.spool / "a-big.mp3").exists() and (slave.spool / "a-big.json").exists()
    assert not (slave.spool / "b-small.mp3").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [413, 422])
async def test_master_rejection_still_discards_the_call(tmp_path, status):
    slave = spooled_slave(tmp_path, ["bad"])
    await run_upload(slave, lambda request: httpx.Response(status, json={"detail": "no"}))
    assert not (slave.spool / "bad.mp3").exists()


@pytest.mark.asyncio
async def test_kept_call_uploads_once_the_proxy_limit_is_raised(tmp_path):
    slave = spooled_slave(tmp_path, ["big"])
    await run_upload(slave, lambda request: httpx.Response(413, text="too big"))
    assert (slave.spool / "big.mp3").exists()
    await run_upload(slave, lambda request: httpx.Response(200, json={"ok": True}))
    assert not (slave.spool / "big.mp3").exists()


# --- a squelch that never closes ----------------------------------------------
# Writes steadily for a while, then goes quiet as if the squelch closed.
FAKE_STUCK_OPEN = """\
#!/usr/bin/env python3
import sys, time
for _ in range(30):
    sys.stdout.buffer.write(b"\\x10\\x00" * 800); sys.stdout.flush(); time.sleep(0.05)
time.sleep(60)
"""


async def run_stuck(tmp_path, monkeypatch, **spec_overrides):
    monkeypatch.setattr(engine, "SQUELCH_STUCK_SECONDS", 0.3)
    bins = tmp_path / "bin"
    install_tool(bins, "rtl_fm", FAKE_STUCK_OPEN)
    calls, statuses = [], {}
    # A short maximum proves the warning spans the splits, which never close the squelch.
    cfg = make_config(tmp_path, bin_dirs=[bins], max_call_seconds=0.2)
    sup = supervisor(cfg, calls, statuses=statuses)
    try:
        await sup.apply({"SER1": spec(**spec_overrides)})
        assert await wait_for(lambda: any(not s["in_call"] and len(calls) >= 2 for s in statuses.get("SER1", [])))
        await wait_for(lambda: statuses["SER1"][-1]["error"] == "", timeout=3)
    finally:
        history = [s["error"] for s in statuses["SER1"]]
        await sup.shutdown()
    return history


async def test_warns_when_squelch_stays_open_then_clears(tmp_path, monkeypatch):
    history = await run_stuck(tmp_path, monkeypatch, squelch=-39.6)
    assert engine.SQUELCH_STUCK_WARNING in history
    assert history[-1] == ""


async def test_no_warning_for_continuous_recording(tmp_path, monkeypatch):
    assert engine.SQUELCH_STUCK_WARNING not in await run_stuck(tmp_path, monkeypatch, squelch=None)


# --- the measure command -------------------------------------------------------
def measure_cfg(tmp_path, tool):
    bins = tmp_path / "bin"
    install_tool(bins, "rtl_fm", tool)
    return make_config(tmp_path, bin_dirs=[bins], serials=["SER1"])


FAKE_RAW = """\
#!/usr/bin/env python3
import sys, time
for _ in range(100):
    sys.stdout.buffer.write(b"\\x40\\x00\\xc0\\xff" * 800); sys.stdout.flush(); time.sleep(0.02)
"""


def test_measure_prints_a_suggestion(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("sentrysdr.sdr.enumerate_serials", lambda: ["SER1"])
    cfg = measure_cfg(tmp_path, FAKE_RAW)
    assert cmd_measure(cfg, "SER1", 444.85, "nfm", None, 0, 1.0) == 0
    out = capsys.readouterr().out
    assert "typical -39 dB" in out and "Suggested squelch: -33 dB" in out


def test_measure_refuses_an_unlisted_sdr(tmp_path, capsys):
    assert cmd_measure(measure_cfg(tmp_path, FAKE_RAW), "OTHER", 444.85, "nfm", None, 0, 1.0) == 2
    assert "sdr.serials" in capsys.readouterr().err


def test_measure_explains_a_busy_sdr(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("sentrysdr.sdr.enumerate_serials", lambda: ["SER1"])
    cfg = measure_cfg(tmp_path, "#!/bin/sh\necho 'usb_claim_interface error -6' >&2\nexit 1\n")
    assert cmd_measure(cfg, "SER1", 444.85, "nfm", None, 0, 1.0) == 1
    err = capsys.readouterr().err
    assert "clear it or stop the service" in err and "usb_claim_interface" in err


# --- measuring pauses a worker and hands the SDR back ----------------------------
# Raw mode gets constant noise. Anything else stays open, like a squelch on a live call.
FAKE_MODES = """\
#!/usr/bin/env python3
import sys, time
if "raw" in sys.argv:
    for _ in range(200):
        sys.stdout.buffer.write(b"\\x40\\x00\\xc0\\xff" * 800); sys.stdout.flush(); time.sleep(0.02)
    sys.exit(0)
for _ in range(1000):
    sys.stdout.buffer.write(b"\\x10\\x00" * 800); sys.stdout.flush(); time.sleep(0.05)
"""
MEASURE = {"frequency_hz": 441_000_000, "modulation": "nfm", "gain_db": 19.2, "ppm": 0}


def measuring_sup(tmp_path, monkeypatch, tool=FAKE_MODES):
    monkeypatch.setattr(engine, "MEASURE_SECONDS", 1.2)
    bins = tmp_path / "bin"
    install_tool(bins, "rtl_fm", tool)
    calls, statuses = [], {}
    return supervisor(make_config(tmp_path, bin_dirs=[bins]), calls, statuses=statuses), calls, statuses


async def test_measure_saves_the_call_then_resumes_the_assignment(tmp_path, monkeypatch):
    sup, calls, statuses = measuring_sup(tmp_path, monkeypatch)
    try:
        await sup.apply({"SER1": spec()})
        assert await wait_for(lambda: statuses.get("SER1") and statuses["SER1"][-1]["in_call"])
        await asyncio.sleep(0.8)
        result = await sup.measure("SER1", **MEASURE)
        assert result["typical"] == -39.0 and result["suggested"] == -33.0 and result["moved"] is False
        assert "measuring" in [s["state"] for s in statuses["SER1"]]
        assert len(calls) == 1  # the interrupted call was kept
        assert await wait_for(lambda: statuses["SER1"][-1]["state"] == "listening" and statuses["SER1"][-1]["in_call"])
    finally:
        await sup.shutdown()


async def test_measure_leaves_an_unassigned_sdr_idle(tmp_path, monkeypatch):
    sup, _, statuses = measuring_sup(tmp_path, monkeypatch)
    try:
        await sup.measure("SER1", **MEASURE)
        assert statuses["SER1"][-1]["state"] == "idle" and sup.workers["SER1"].task is None
    finally:
        await sup.shutdown()


async def test_assignment_changing_during_a_measurement_waits_for_it(tmp_path, monkeypatch):
    sup, _, statuses = measuring_sup(tmp_path, monkeypatch)
    try:
        running = asyncio.create_task(sup.measure("SER1", **MEASURE))
        assert await wait_for(lambda: sup.workers["SER1"].measuring)
        await sup.apply({"SER1": spec(frequency_hz=444_850_000)})
        assert sup.workers["SER1"].task is None  # nothing else may open the stick yet
        await running
        assert sup.workers["SER1"].spec["frequency_hz"] == 444_850_000
        assert await wait_for(lambda: statuses["SER1"][-1]["state"] == "listening")
    finally:
        await sup.shutdown()


async def test_measuring_twice_at_once_is_refused(tmp_path, monkeypatch):
    sup, _, _ = measuring_sup(tmp_path, monkeypatch)
    try:
        running = asyncio.create_task(sup.measure("SER1", **MEASURE))
        assert await wait_for(lambda: sup.workers["SER1"].measuring)
        with pytest.raises(engine.MeasureError, match="busy"):
            await sup.measure("SER1", **MEASURE)
        await running
    finally:
        await sup.shutdown()


async def test_measure_retries_while_the_stick_is_released(tmp_path, monkeypatch):
    marker = tmp_path / "tried"
    tool = FAKE_MODES.replace('if "raw" in sys.argv:', f"""import os
if not os.path.exists({str(marker)!r}):
    open({str(marker)!r}, "w").close()
    sys.stderr.write("usb_claim_interface error\\n")
    sys.exit(1)
if "raw" in sys.argv:""")
    sup, _, _ = measuring_sup(tmp_path, monkeypatch, tool)
    try:
        assert (await sup.measure("SER1", **MEASURE))["typical"] == -39.0
    finally:
        await sup.shutdown()


async def test_measure_reports_why_it_failed_and_recovers(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "MEASURE_ATTEMPTS", 2)
    tool = "#!/bin/sh\nif echo \"$*\" | grep -q raw; then echo 'usb_claim_interface error -6' >&2; exit 1; fi\nsleep 60\n"
    sup, _, statuses = measuring_sup(tmp_path, monkeypatch, tool)
    try:
        await sup.apply({"SER1": spec()})
        assert await wait_for(lambda: statuses.get("SER1") and statuses["SER1"][-1]["state"] == "listening")
        with pytest.raises(engine.MeasureError, match="usb_claim_interface"):
            await sup.measure("SER1", **MEASURE)
        assert await wait_for(lambda: statuses["SER1"][-1]["state"] == "listening")
    finally:
        await sup.shutdown()


async def test_measure_refuses_a_serial_the_node_does_not_own(tmp_path, monkeypatch):
    sup, _, _ = measuring_sup(tmp_path, monkeypatch)
    with pytest.raises(engine.MeasureError, match="sdr.serials"):
        await sup.measure("NOT-MINE", **MEASURE)


async def test_slave_answers_a_measure_request_and_rejects_bad_ones(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "MEASURE_SECONDS", 1.2)
    bins = tmp_path / "bin"
    install_tool(bins, "rtl_fm", FAKE_MODES)
    cfg = make_config(tmp_path, role="slave", master_url="https://sentry.example.com", bin_dirs=[bins], serials=["FIELD1"])
    slave = Slave(cfg, enumerate_fn=lambda: ["FIELD1"])
    slave.outgoing = asyncio.Queue()
    try:
        await slave.handle_message({"t": "measure", "id": "a1", "serial": "FIELD1", **MEASURE})
        reply = json.loads(await asyncio.wait_for(slave.outgoing.get(), 15))
        assert reply["t"] == "measure_result" and reply["id"] == "a1" and reply["ok"] and reply["result"]["typical"] == -39.0
        for bad in ({"serial": "OTHER", **MEASURE}, {"serial": "FIELD1", **MEASURE, "modulation": "x; rm"}):
            await slave.handle_message({"t": "measure", "id": "a2", **bad})
            reply = json.loads(await asyncio.wait_for(slave.outgoing.get(), 15))
            assert reply["ok"] is False and reply["error"]
    finally:
        await slave.supervisor.shutdown()


# --- stopping a slave keeps the call in progress ---------------------------------
RUN_SLAVE = """\
import asyncio, sys
from pathlib import Path
from sentrysdr.config import Config
from sentrysdr.__main__ import run_slave
from sentrysdr.slave import Slave

root = Path(sys.argv[1])
cfg = Config(role="slave", master_url="http://127.0.0.1:9", enrollment_token="unused", serials=["FIELD1"],
             data_dir=root / "data", recordings_dir=root / "rec", log_dir=root / "logs", bin_dirs=[root / "bin"])
slave = Slave(cfg, enumerate_fn=lambda: ["FIELD1"])
try:
    asyncio.run(run_slave(slave))
except asyncio.CancelledError:
    pass
"""
FAKE_ON_AIR = """\
#!/usr/bin/env python3
import os, sys, time
open(sys.argv[0] + ".pid", "w").write(str(os.getpid()))
while True:
    sys.stdout.buffer.write(b"\\x10\\x00" * 800); sys.stdout.flush(); time.sleep(0.05)
"""


async def test_sigterm_spools_the_call_in_progress_and_stops_the_tool(tmp_path):
    install_tool(tmp_path / "bin", "rtl_fm", FAKE_ON_AIR)
    data = tmp_path / "data"
    data.mkdir()
    (data / "assignments.json").write_text(json.dumps({"FIELD1": spec()}))
    env = {**os.environ, "PYTHONPATH": str(Path(engine.__file__).parent.parent)}
    process = await asyncio.create_subprocess_exec(sys.executable, "-c", RUN_SLAVE, str(tmp_path), env=env)
    pid_file = tmp_path / "bin" / "rtl_fm.pid"
    try:
        assert await wait_for(pid_file.exists, timeout=20)
        await asyncio.sleep(1.5)
        process.send_signal(signal.SIGTERM)
        assert await asyncio.wait_for(process.wait(), 30) == 0
    finally:
        if process.returncode is None:
            process.kill()
    spooled = list((data / "spool").glob("*.json"))
    assert len(spooled) == 1 and spooled[0].with_suffix(".mp3").stat().st_size > 0
    assert json.loads(spooled[0].read_text())["duration"] > 0.5
    tool = int(pid_file.read_text())
    assert await wait_for(lambda: not Path(f"/proc/{tool}").exists())


async def test_stopping_a_slave_cancels_a_measurement_without_reopening_the_stick(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "MEASURE_SECONDS", 30)
    bins = tmp_path / "bin"
    install_tool(bins, "rtl_fm", FAKE_MODES)
    cfg = make_config(tmp_path, role="slave", master_url="http://127.0.0.1:9", enrollment_token="unused",
                      bin_dirs=[bins], serials=["FIELD1"])
    slave = Slave(cfg, enumerate_fn=lambda: ["FIELD1"])
    slave.save_assignments({"FIELD1": spec()})
    running = asyncio.create_task(slave.run())
    worker = slave.supervisor.workers["FIELD1"]
    assert await wait_for(lambda: worker.task is not None)
    await slave.handle_message({"t": "measure", "id": "a", "serial": "FIELD1", **MEASURE})
    assert await wait_for(lambda: worker.measuring)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert not worker.measuring and worker.task is None


# --- changing volume keeps the same radio session ---------------------------------
async def test_changing_volume_applies_without_retuning(tmp_path):
    install_tool(tmp_path / "bin", "rtl_fm", FAKE_ON_AIR)
    chunks, calls, statuses = [], [], {}
    cfg = make_config(tmp_path, bin_dirs=[tmp_path / "bin"])
    sup = supervisor(cfg, calls, pcm=lambda serial, data, rate: chunks.append(data), statuses=statuses)
    try:
        # AM: FM's own filters (DC out, de-emphasis) would change these samples whatever the volume.
        await sup.apply({"SER1": spec(modulation="am")})
        assert await wait_for(lambda: len(chunks) > 2)
        pid = (tmp_path / "bin" / "rtl_fm.pid").read_text()
        assert chunks[-1][:2] == b"\x10\x00"
        await sup.apply({"SER1": spec(modulation="am", volume_db=12)})
        chunks.clear()
        assert await wait_for(lambda: len(chunks) > 40)
        assert chunks[-1][:2] != b"\x10\x00"  # DC is removed once boosted
        assert (tmp_path / "bin" / "rtl_fm.pid").read_text() == pid
    finally:
        await sup.shutdown()


# --- list-sdrs ---------------------------------------------------------------------
def listed_serials(output):
    line = next(l for l in output.splitlines() if l.startswith("serials = "))
    return tomllib.loads(line)["serials"]


def test_list_sdrs_prints_a_line_to_paste_into_the_config(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("sentrysdr.sdr.enumerate_serials", lambda: ["00000001", "18150304"])
    assert cmd_list_sdrs(make_config(tmp_path, serials=["18150304"])) == 0
    out = capsys.readouterr().out
    assert "0: 00000001  [not configured, will not be used]" in out
    assert "1: 18150304  [configured]" in out
    assert "To add all of them" in out and "[sdr]" in out
    assert listed_serials(out) == ["00000001", "18150304"]


def test_list_sdrs_leaves_out_serials_the_app_would_refuse(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("sentrysdr.sdr.enumerate_serials", lambda: ["DUP", "DUP", "", "GOOD"])
    cmd_list_sdrs(make_config(tmp_path))
    out = capsys.readouterr().out
    assert listed_serials(out) == ["GOOD"] and "rtl_eeprom -s" in out


def test_list_sdrs_with_nothing_usable_prints_no_line(tmp_path, monkeypatch, capsys):
    for devices in ([], ["DUP", "DUP"]):
        monkeypatch.setattr("sentrysdr.sdr.enumerate_serials", lambda: devices)
        cmd_list_sdrs(make_config(tmp_path))
        assert "serials = " not in capsys.readouterr().out


# --- a stick that didn't open cleanly ---------------------------------------
@pytest.mark.parametrize("line,flagged", [
    ("rtlsdr_write_reg failed with -7", True), ("Resetting device...", True),
    ("WARNING: Failed to set sample rate.", True), ("Found Rafael Micro R828D tuner", False),
])
async def test_usb_fault_lines(line, flagged):
    stream = asyncio.StreamReader()
    stream.feed_data(f"{line}\n".encode()); stream.feed_eof()
    seen = []
    await engine._log_stderr("S", stream, [], lambda: seen.append(1))
    assert bool(seen) is flagged


async def test_errors_while_exiting_are_ignored():
    stream = asyncio.StreamReader()
    stream.feed_data(b"Signal caught, exiting!\nUser cancel, exiting...\nrtlsdr_demod_write_reg failed with -9\nrtlsdr_write_reg failed with -7\n")
    stream.feed_eof()
    seen = []
    await engine._log_stderr("S", stream, [], lambda: seen.append(1))
    assert seen == []

def resetting_tool(starts, resets_on):
    """A fake rtl_fm that prints librtlsdr's reset message on the given starts (1-based)."""
    return f"""#!/usr/bin/env python3
import sys, time
with open({str(starts)!r}, "a") as f: f.write("x")
n = len(open({str(starts)!r}).read())
if n in {sorted(resets_on)!r}:
    sys.stderr.write("rtlsdr_write_reg failed with -7\\nResetting device...\\n"); sys.stderr.flush()
time.sleep(60)
"""


@pytest.fixture
def fast_reset(monkeypatch):
    monkeypatch.setattr(engine, "RESET_SETTLE_SECONDS", 0.2)


async def test_reset_on_open_restarts_once_and_notes_it(tmp_path, fast_reset):
    bins, starts = tmp_path / "bin", tmp_path / "starts"
    install_tool(bins, "rtl_fm", resetting_tool(starts, {1}))
    sup = supervisor(make_config(tmp_path, bin_dirs=[bins]), [])
    worker = sup.workers["SER1"]
    try:
        await sup.apply({"SER1": spec()})
        assert await wait_for(lambda: starts.exists() and len(starts.read_text()) == 2)
        assert await wait_for(lambda: worker.state == "listening")
        await asyncio.sleep(1.5)
        assert len(starts.read_text()) == 2  # one restart, then left alone
        assert worker.error == "" and "so it was restarted" in worker.note and "USB errors" in worker.note
        assert worker.snapshot()["note"] == worker.note
    finally:
        await sup.shutdown()


async def test_reset_every_open_doesnt_loop(tmp_path, fast_reset):
    bins, starts = tmp_path / "bin", tmp_path / "starts"
    install_tool(bins, "rtl_fm", resetting_tool(starts, {1, 2, 3, 4, 5}))
    sup = supervisor(make_config(tmp_path, bin_dirs=[bins]), [])
    worker = sup.workers["SER1"]
    try:
        await sup.apply({"SER1": spec()})
        assert await wait_for(lambda: "twice in a row" in worker.note)
        await asyncio.sleep(2.0)
        assert len(starts.read_text()) == 2 and worker.state == "listening"
    finally:
        await sup.shutdown()


async def test_new_assignment_clears_the_note(tmp_path, fast_reset):
    bins, starts = tmp_path / "bin", tmp_path / "starts"
    install_tool(bins, "rtl_fm", resetting_tool(starts, {1}))
    sup = supervisor(make_config(tmp_path, bin_dirs=[bins]), [])
    worker = sup.workers["SER1"]
    try:
        await sup.apply({"SER1": spec()})
        assert await wait_for(lambda: worker.note)
        await sup.apply({"SER1": spec(frequency_hz=145_000_000)})
        assert await wait_for(lambda: worker.state == "listening" and worker.note == "")
    finally:
        await sup.shutdown()


async def test_reset_note_reaches_the_sources_page(ctx, admin):
    admin.post("/api/sources", json={"serial": "SER1", "name": "S"}).raise_for_status()
    ctx.status[(ctx.local_node_id, "SER1")] = {"state": "listening", "error": "", "note": "Reset itself on start"}
    assert admin.get("/api/sources").json()[0]["note"] == "Reset itself on start"


# --- detecting a stick's tuner --------------------------------------------------
FAKE_RTL_TEST = """#!/usr/bin/env python3
import sys
import threading
sys.stderr.write("Found 1 device(s):\\nUsing device 0: Generic RTL2832U OEM\\nFound Rafael Micro R828D tuner\\n")
sys.stderr.write("Supported gain values (3): 0.0 19.7 49.6 \\nNo E4000 tuner found, aborting.\\n")
"""


async def test_detect_pauses_reads_and_resumes(tmp_path):
    bins = tmp_path / "bin"
    install_tool(bins, "rtl_test", FAKE_RTL_TEST)
    install_tool(bins, "rtl_fm", "#!/bin/sh\nsleep 60\n")
    sup = supervisor(make_config(tmp_path, bin_dirs=[bins]), [])
    worker = sup.workers["SER1"]
    try:
        await sup.apply({"SER1": spec()})
        assert await wait_for(lambda: worker.state == "listening")
        found = await sup.measure("SER1", op="detect")
        assert found == {"tuner": "R828D", "gain_steps": [0.0, 19.7, 49.6], "freq_min_hz": 24_000_000, "freq_max_hz": 1_766_000_000}
        assert await wait_for(lambda: worker.state == "listening")
    finally:
        await sup.shutdown()


async def test_detect_with_no_tuner_found_is_an_error(tmp_path):
    bins = tmp_path / "bin"
    install_tool(bins, "rtl_test", "#!/bin/sh\necho 'usb_claim_interface error -6'\n")
    sup = supervisor(make_config(tmp_path, bin_dirs=[bins]), [])
    try:
        with pytest.raises(engine.MeasureError, match="usb_claim_interface"):
            await sup.measure("SER1", op="detect")
    finally:
        await sup.shutdown()


async def test_slave_answers_a_detect_request(tmp_path):
    bins = tmp_path / "bin"
    install_tool(bins, "rtl_test", FAKE_RTL_TEST)
    cfg = make_config(tmp_path, role="slave", master_url="https://sentry.example.com", bin_dirs=[bins], serials=["FIELD1"])
    slave = Slave(cfg, enumerate_fn=lambda: ["FIELD1"])
    slave.outgoing = asyncio.Queue()
    try:
        await slave.handle_message({"t": "measure", "id": "d1", "serial": "FIELD1", "op": "detect"})
        reply = json.loads(await asyncio.wait_for(slave.outgoing.get(), 15))
        assert reply["ok"] and reply["result"]["tuner"] == "R828D"
    finally:
        await slave.supervisor.shutdown()


# --- ACARS ------------------------------------------------------------------------
FAKE_ACARSDEC = """#!/usr/bin/env python3
import json, sys, time
open(sys.argv[0] + ".args", "w").write(" ".join(sys.argv[1:]))
print("not json")
print("x" * 70000)
print(json.dumps({"freq": 131.55, "tail": ".N123UA", "text": "HELLO", "label": "H1"}))
sys.stdout.flush()
time.sleep(60)
"""


async def test_acars_worker_passes_messages_on(tmp_path):
    bins = tmp_path / "bin"
    install_tool(bins, "acarsdec", FAKE_ACARSDEC)
    got = []
    sup = supervisor(make_config(tmp_path, bin_dirs=[bins]), [], tracks=lambda kind, serial, data: got.append((kind, serial, data)))
    try:
        await sup.apply({"SER1": spec(kind="acars", modulation="acars", frequency_hz=130_025_000, squelch=None,
                                      channels=[130_025_000, 131_550_000], gain_db=40.2)})
        assert await wait_for(lambda: got)
        await asyncio.sleep(0.3)
    finally:
        await sup.shutdown()
    assert len(got) == 1  # the junk lines are skipped
    kind, serial, data = got[0]
    assert kind == "acars" and serial == "SER1" and data["target_id"] == 1 and data["message"]["tail"] == ".N123UA"
    args = (bins / "acarsdec.args").read_text()
    assert args == "--output json:file:path=- --rtlsdr 0 -g 40.2 130.025 131.550"


# --- feed connection checks -------------------------------------------------------
async def test_established_connections_are_found_and_sorted(tmp_path):
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    port = server.getsockname()[1]
    client = socket.create_connection(("127.0.0.1", port))
    accepted, _ = server.accept()
    try:
        cfg = make_config(tmp_path)
        sup = supervisor(cfg, [])
        worker = sup.workers["SER1"]
        # In this process the client looks like an outbound feed, and the accepted side like a local reader.
        await worker._check_feeds(os.getpid(), {"adsbx": {"127.0.0.1"}, "adsb_fi": {"192.0.2.1"}}, port)
        assert worker.feed_status["aggregators"] == {"adsbx": True, "adsb_fi": False}
        assert worker.feed_status["local_clients"] == 1
        assert worker.snapshot()["feeds"] == worker.feed_status
    finally:
        for s in (client, accepted, server):
            s.close()



# --- what slaves send is checked ---------------------------------------------------
def test_aircraft_data_is_cleaned_and_capped(ctx):
    from sentrysdr import context as context_module
    hostile = {"hex": "a00001", "flight": "<img src=x onerror=alert(1)>", "lat": 43.1, "lon": float("nan"),
               "alt_baro": 1e300, "bad key!": 1, "nested": {"deep": {"deeper": {"x": 1}}}, "list": list(range(100))}
    ctx.update_tracks("adsb", 7, "S", {"aircraft": [hostile] + [{"hex": f"{i:06x}"} for i in range(context_module.MAX_TRACK_ITEMS + 50)]})
    items = ctx.current_tracks("adsb")
    assert len(items) <= context_module.MAX_TRACK_ITEMS
    clean = next(i for i in items if i.get("hex") == "a00001")
    assert "<" not in clean["flight"] and ">" not in clean["flight"]
    assert clean["lon"] is None and clean["alt_baro"] is None and "bad key!" not in clean
    assert clean["nested"] == {"deep": None}  # only two levels kept; readsb's own lists are one level down
    assert len(clean["list"]) == 32


def test_ship_names_keep_apostrophes(ctx):
    ctx.update_tracks("ais", 7, "S", {"vessels": [{"mmsi": 1, "shipname": "O'BRIEN\x00 & SONS"}]})
    assert ctx.current_tracks("ais")[0]["shipname"] == "O'BRIEN & SONS"


def test_acars_floods_are_capped(ctx, monkeypatch):
    from sentrysdr import context as context_module
    monkeypatch.setattr(context_module, "ACARS_LIMIT_PER_MINUTE", 5)
    stored = []
    monkeypatch.setattr(ctx, "ingest_acars", lambda *args: stored.append(args))
    for i in range(20):
        ctx.update_tracks("acars", 7, "S", {"message": {"text": str(i)}})
    assert len(stored) == 5


def test_slave_data_messages_become_data_only_recordings(ctx):
    from sentrysdr.web.routes_nodes import handle_agent_message
    with ctx.db() as session:
        node = Node(id=7, name="field", status="active", serials=["S"])
        source = Source(node_id=7, serial="S", name="Control")
        target = Target(name="P25 control", frequency_hz=452_075_000, modulation="p25p1")
        session.add_all([node, source, target])
        session.flush()
        session.add(Recorder(name="Control", source_id=source.id, target_id=target.id))
        session.commit()
        target_id = target.id
    handle_agent_message(ctx, 7, ["S"], {"t": "data", "serial": "S", "data": {
        "at": time.time(), "target_id": target_id,
        "note": "Network Status Broadcast · WACN [BB800] SYSID [280] Site [004]"}})
    with ctx.db() as session:
        row = session.query(Recording).one()
        assert row.data_only is True and row.data_note.startswith("Network Status Broadcast")
        assert row.target_name == "P25 control" and row.size_bytes == 0


def test_slave_times_are_checked(ctx):
    from sentrysdr.web.routes_nodes import handle_agent_message, _epoch
    handle_agent_message(ctx, 7, ["S"], {"t": "status", "sources": {"S": {"state": "x", "last_call_at": "nan", "call_started": "<b>", "last_heard_at": 1.7e9, "heard": "P25p1"}}})
    assert ctx.status[(7, "S")]["last_call_at"] is None and ctx.status[(7, "S")]["call_started"] is None
    assert ctx.status[(7, "S")]["last_heard_at"] == 1.7e9 and ctx.status[(7, "S")]["heard"] == "P25p1"
    assert _epoch(1.7e9) == 1.7e9 and _epoch(float("inf")) is None and _epoch(-5) is None


async def test_call_being_split_survives_a_shutdown(tmp_path, caplog):
    """A split call was saved twice when a retune or shutdown landed mid-save, and lost.

    Counting calls around the shutdown races with the splits, so check what matters:
    the saved calls add up to all the audio, with nothing lost to a failed save.
    """
    bins = tmp_path / "bin"
    install_tool(bins, "rtl_fm", "#!/usr/bin/env python3\nimport sys,time\nwhile True:\n  sys.stdout.buffer.write(b'\\1\\0'*1600);sys.stdout.flush();time.sleep(0.05)\n")
    calls = []
    cfg = make_config(tmp_path, bin_dirs=[bins], max_call_seconds=1)
    sup = supervisor(cfg, calls)
    await sup.apply({"SER1": spec()})
    assert await wait_for(lambda: len(calls) >= 2)
    await asyncio.sleep(0.4)  # partway into the next call
    stopped_at = time.time()
    await sup.shutdown()
    metas = sorted((meta for meta, _, _ in calls), key=lambda m: m["started_at"])
    span = metas[-1]["ended_at"] - metas[0]["started_at"]
    assert sum(m["duration"] for m in metas) >= span - 0.3  # no gap where a call went missing
    assert metas[-1]["ended_at"] >= stopped_at - 0.3  # the call in progress at shutdown was kept, right up to it
    assert "encoding failed" not in caplog.text and "failed to save" not in caplog.text
    assert list((cfg.recordings_dir / ".tmp").glob("*.raw")) == []


def test_app_never_uses_asyncio_wait_for():
    """On Python 3.11 (Raspberry Pi OS) it can lose a cancellation, so a stop or retune hangs. Use aio.wait_for."""
    root = Path(__file__).resolve().parent.parent / "sentrysdr"
    offenders = [str(p) for p in root.rglob("*.py") if p.name != "aio.py" and "asyncio.wait_for(" in p.read_text()]
    assert offenders == []


# --- rtl_tcp ------------------------------------------------------------------------------
FAKE_RTL_TCP = """#!/usr/bin/env python3
import socket, sys, time
open(sys.argv[0] + ".args", "w").write(" ".join(sys.argv[1:]))
host, port = sys.argv[sys.argv.index("-a") + 1], int(sys.argv[sys.argv.index("-p") + 1])
server = socket.socket(); server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); server.bind((host, port)); server.listen(1)
while True:
    conn, _ = server.accept()
    while conn.recv(1024):
        pass
    conn.close()
"""


async def test_rtl_tcp_worker_reports_clients(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "RTL_TCP_CHECK_SECONDS", 0.2)
    bins = tmp_path / "bin"
    install_tool(bins, "rtl_tcp", FAKE_RTL_TCP)
    probe = socket.socket(); probe.bind(("127.0.0.1", 0)); port = probe.getsockname()[1]; probe.close()
    cfg = make_config(tmp_path, bin_dirs=[bins], rtl_tcp_bind="127.0.0.1")
    sup = supervisor(cfg, [])
    worker = sup.workers["SER1"]
    try:
        await sup.apply({"SER1": spec(kind="rtltcp", modulation="rtltcp", frequency_hz=162_550_000, squelch=None, rtl_tcp_port=port)})
        assert await wait_for(lambda: worker.state == "listening")
        assert worker.rtl_tcp == {"address": f"127.0.0.1:{port}", "client": False}
        await asyncio.sleep(0.5)
        client = socket.create_connection(("127.0.0.1", port))
        assert await wait_for(lambda: worker.rtl_tcp.get("client") is True, 5)
        assert worker.snapshot()["rtl_tcp"]["client"] is True
        client.close()
        assert await wait_for(lambda: worker.rtl_tcp.get("client") is False, 5)
        assert (bins / "rtl_tcp.args").read_text() == f"-a 127.0.0.1 -p {port} -d 0 -f 162550000"
    finally:
        await sup.shutdown()


async def test_going_idle_clears_old_feed_and_rtl_tcp_status(tmp_path):
    bins = tmp_path / "bin"
    install_tool(bins, "rtl_tcp", FAKE_RTL_TCP)
    sup = supervisor(make_config(tmp_path, bin_dirs=[bins]), [])
    worker = sup.workers["SER1"]
    try:
        await sup.apply({"SER1": spec(kind="rtltcp", modulation="rtltcp", frequency_hz=162_550_000, squelch=None, rtl_tcp_port=31251)})
        assert await wait_for(lambda: worker.rtl_tcp)
        worker.feed_status = {"aggregators": {"adsbx": False}}
        await sup.apply({"SER1": None})
        assert worker.state == "idle" and worker.snapshot()["rtl_tcp"] == {} and worker.snapshot()["feeds"] == {}
    finally:
        await sup.shutdown()


# --- an unplugged stick, and restarting by hand ---------------------------------------------
HANGING_TOOL = """#!/usr/bin/env python3
import os, sys, time
open(sys.argv[0] + ".pids", "a").write(str(os.getpid()) + "\\n")
time.sleep(100000)  # like a decoder that hangs instead of exiting when its stick is pulled
"""


async def test_unplugged_stick_stops_a_hung_tool_and_recovers(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "PRESENCE_SECONDS", 0.2)
    monkeypatch.setattr(engine, "RESTART_MIN", 0.3)
    bins = tmp_path / "bin"
    install_tool(bins, "rtl_fm", HANGING_TOOL)
    plugged = {"SER1"}
    cfg = make_config(tmp_path, bin_dirs=[bins])
    sup = Supervisor(cfg, lambda *a: None, lambda *a: None, lambda *a: None, lambda *a: None,
                     enumerate_fn=lambda: sorted(plugged), present_fn=lambda: set(plugged))
    worker = sup.workers["SER1"]
    pids = lambda: (bins / "rtl_fm.pids").read_text().split() if (bins / "rtl_fm.pids").exists() else []
    try:
        await sup.apply({"SER1": spec()})
        assert await wait_for(lambda: worker.state == "listening" and len(pids()) == 1)
        plugged.clear()  # pulled out
        assert await wait_for(lambda: worker.state == "error" and worker.error in engine.UNPLUGGED, 5)
        first = int(pids()[0])
        assert await wait_for(lambda: not os.path.exists(f"/proc/{first}") or open(f"/proc/{first}/stat").read().split()[2] == "Z", 5)
        plugged.add("SER1")  # plugged back in
        assert await wait_for(lambda: worker.state == "listening" and len(pids()) == 2, 5)
        assert worker.error == ""
    finally:
        await sup.shutdown()


async def test_presence_unknown_never_counts_as_unplugged(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "PRESENCE_SECONDS", 0.1)
    bins = tmp_path / "bin"
    install_tool(bins, "rtl_fm", HANGING_TOOL)
    sup = Supervisor(make_config(tmp_path, bin_dirs=[bins]), lambda *a: None, lambda *a: None, lambda *a: None, lambda *a: None,
                     enumerate_fn=lambda: ["SER1"], present_fn=lambda: None)  # not Linux: can't tell
    worker = sup.workers["SER1"]
    try:
        await sup.apply({"SER1": spec()})
        assert await wait_for(lambda: worker.state == "listening")
        await asyncio.sleep(0.6)
        assert worker.state == "listening"
    finally:
        await sup.shutdown()


async def test_restart_starts_the_tool_again(tmp_path):
    bins = tmp_path / "bin"
    install_tool(bins, "rtl_fm", HANGING_TOOL)
    sup = supervisor(make_config(tmp_path, bin_dirs=[bins]), [])
    worker = sup.workers["SER1"]
    pids = lambda: (bins / "rtl_fm.pids").read_text().split() if (bins / "rtl_fm.pids").exists() else []
    try:
        await sup.apply({"SER1": spec()})
        assert await wait_for(lambda: len(pids()) == 1)
        await sup.restart("SER1")
        assert await wait_for(lambda: len(pids()) == 2 and worker.state == "listening")
        with pytest.raises(engine.MeasureError):
            await sup.restart("NOT-MINE")
    finally:
        await sup.shutdown()


async def test_real_sysfs_reading(tmp_path):
    from sentrysdr import sdr
    for name, vendor, product, serial in (("1-1", "0bda", "2838", "AAA"), ("1-2", "0bda", "2832", "BBB"), ("1-3", "046d", "c52b", "MOUSE"), ("1-4", "0bda", "2838", None)):
        d = tmp_path / name; d.mkdir()
        (d / "idVendor").write_text(vendor + "\n"); (d / "idProduct").write_text(product + "\n")
        if serial:
            (d / "serial").write_text(serial + "\n")
    assert sdr.present_serials(str(tmp_path)) == {"AAA", "BBB"}
    assert sdr.present_serials(str(tmp_path / "missing")) is None


async def test_slave_obeys_restart_messages(tmp_path, monkeypatch):
    cfg = make_config(tmp_path, role="slave", master_url="https://sentry.example.com", serials=["FIELD1"])
    slave = Slave(cfg, enumerate_fn=lambda: ["FIELD1"])
    restarted, killed = [], []
    async def fake_restart(serial):
        restarted.append(serial)
    monkeypatch.setattr(slave.supervisor, "restart", fake_restart)
    monkeypatch.setattr(os, "kill", lambda pid, sig: killed.append(sig))
    await slave.handle_message({"t": "restart", "serial": "FIELD1"})
    await slave.handle_message({"t": "restart", "serial": "NOT-MINE"})
    await slave.handle_message({"t": "restart_service"})
    await asyncio.sleep(1.3)
    assert restarted == ["FIELD1"] and killed == [signal.SIGTERM]
    await slave.supervisor.shutdown()


# --- delivery bool and track/ingest threading --------------------------------
def test_outbox_full_drops_and_tuner_send_reports_it(ctx):
    from sentrysdr.web.routes_nodes import NodeLink
    link = NodeLink(ctx, 7, None)
    assert link.send({"t": "live", "serial": "S", "on": True}) is True
    full = asyncio.Queue(1)
    full.put_nowait("queued")
    link.outbox = full
    assert link.send({"t": "x"}) is False
    assert ctx._tuner_send(9, "S", {"op": "center", "hz": 1}) is False  # no link at all
    ctx.node_links[7] = link
    link.outbox = asyncio.Queue(1)
    assert ctx._tuner_send(7, "S", {"op": "center", "hz": 1}) is True
    link.outbox = full
    assert ctx._tuner_send(7, "S", {"op": "center", "hz": 1}) is False


async def test_acars_ingest_runs_off_the_loop(ctx, monkeypatch):
    done = threading.Event()
    seen = []
    monkeypatch.setattr(ctx, "ingest_acars", lambda *args: (seen.append(threading.current_thread()), done.set()))
    ctx.loop = asyncio.get_running_loop()
    ctx.update_tracks("acars", 7, "S", {"message": {"text": "hi"}})
    await asyncio.to_thread(done.wait, 5)
    assert seen and seen[0] is not threading.main_thread()


def test_tracks_survive_concurrent_update_and_read(ctx, monkeypatch):
    monkeypatch.setattr(ctx.trails, "add", lambda *args: None)
    monkeypatch.setattr(ctx.emergencies, "check", lambda *args: None)
    monkeypatch.setattr(ctx, "_widen_coverage", lambda *args: None)
    stop = threading.Event()
    errors, written = [], []

    def writer():
        n = 0
        while not stop.is_set():
            ctx.update_tracks("adsb", 1, "S", {"aircraft": [{"hex": f"{n % 50:06x}"}]})
            n += 1
        written.append(n)

    def reader():
        try:
            for _ in range(300):
                ctx.current_tracks("adsb")
        except Exception as exc:  # e.g. 'dictionary changed size during iteration'
            errors.append(exc)

    threads = [threading.Thread(target=reader) for _ in range(4)] + [threading.Thread(target=writer) for _ in range(4)]
    for t in threads:
        t.start()
    time.sleep(0.2)
    stop.set()
    for t in threads:
        t.join(10)
    assert errors == [] and len(written) == 4 and all(n > 0 for n in written)


# --- a dead live encoder is replaced ------------------------------------------------
async def test_a_dead_live_encoder_is_replaced(tmp_path):
    """The encoder exiting must not leave the stream wedged: a new one takes over and the
    subscriber keeps listening."""
    hub = LiveHub(make_config(tmp_path))
    queue = await hub.subscribe("k")
    stream = hub.streams["k"]
    stream.proc.kill()
    await asyncio.wait_for(stream.proc.wait(), 5)
    hub.feed("k", b"\1\0" * 2048, 16000)
    try:
        chunk = await asyncio.wait_for(queue.get(), 10)  # the new encoder's output reaches the same subscriber
        assert chunk
    finally:
        await hub.unsubscribe("k", queue)


# --- the stop→start race -------------------------------------------------------------
async def test_concurrent_restarts_leave_one_run_task(tmp_path):
    """Two restarts at once must not leave two _run tasks for one serial."""
    sup = supervisor(make_config(tmp_path, bin_dirs=[tmp_path / "none"]), [])
    worker = sup.workers["SER1"]
    worker.spec = spec()
    worker.task = asyncio.create_task(worker._run(worker.spec), name="sdr-SER1")
    try:
        await asyncio.gather(worker.restart(), worker.restart())
        await asyncio.sleep(0.1)
        running = [t for t in asyncio.all_tasks() if t.get_name() == "sdr-SER1"]
        assert len(running) == 1 and running[0] is worker.task
    finally:
        await worker.stop()


# --- 978 UAT ----------------------------------------------------------------
def test_uat_specs_round_trip_through_sanitize():
    alone = spec(kind="adsb", modulation="uat", frequency_hz=978_000_000, rtl_tcp_port=2001, own_readsb=True)
    assert alone["own_readsb"] is True and alone["rtl_tcp_port"] == 2001
    merged = spec(kind="adsb", modulation="adsb", frequency_hz=1_090_000_000, uat_in=2001)
    assert merged["uat_in"] == 2001 and merged["own_readsb"] is False and merged["rtl_tcp_port"] is None
    with pytest.raises(pipelines.SpecError):
        spec(kind="adsb", modulation="uat", frequency_hz=978_000_000)  # no port to serve on
    with pytest.raises(pipelines.SpecError):
        spec(kind="adsb", modulation="adsb", frequency_hz=1_090_000_000, uat_in=99)  # not a usable port
    other = spec(kind="ais", modulation="ais", frequency_hz=162_000_000, uat_in=2001, own_readsb=True)
    assert other["uat_in"] is None and other["own_readsb"] is False  # only ADS-B carries 978 wiring


def _uat_tools(bins, dump_runs, readsb_runs, aircraft=None):
    install_tool(bins, "dump978-fa", textwrap.dedent(f"""\
        #!/usr/bin/env python3
        import sys, time
        with open({str(dump_runs)!r}, "a") as f:
            f.write(" ".join(sys.argv[1:]) + "\\n")
        time.sleep(60)
        """))
    planes = ""
    if aircraft is not None:  # the fake readsb publishes aircraft, as the real one's json does
        planes = ('out = sys.argv[sys.argv.index("--write-json") + 1]\n'
                  f'json.dump({{"aircraft": {aircraft!r}}}, open(out + "/aircraft.json", "w"))')
    install_tool(bins, "readsb", textwrap.dedent(f"""\
        #!/usr/bin/env python3
        import json, sys, time
        with open({str(readsb_runs)!r}, "a") as f:
            f.write(" ".join(sys.argv[1:]) + "\\n")
        PLANES
        time.sleep(60)
        """).replace("PLANES", planes))


async def test_uat_and_1090_on_one_machine_share_one_readsb(tmp_path):
    """One machine, one aircraft decoder: the 1090 receiver's readsb ingests its 978 sibling."""
    bins = tmp_path / "bin"
    dump_runs, readsb_runs = tmp_path / "dump.log", tmp_path / "readsb.log"
    _uat_tools(bins, dump_runs, readsb_runs)
    sup = supervisor(make_config(tmp_path, bin_dirs=[bins]), [])
    try:
        await sup.apply({"SER1": spec(kind="adsb", modulation="adsb", frequency_hz=1_090_000_000, uat_in=2001),
                         "SER2": spec(kind="adsb", modulation="uat", frequency_hz=978_000_000,
                                      rtl_tcp_port=2001, gain_db=42.0)})
        assert await wait_for(lambda: dump_runs.exists() and readsb_runs.exists())
        await asyncio.sleep(0.3)
        assert readsb_runs.read_text().count("\n") == 1  # only the 1090 receiver's
        assert "--net-connector 127.0.0.1,2001,uat_in" in readsb_runs.read_text()
        dump = dump_runs.read_text()
        assert "--sdr driver=rtlsdr,serial=SER2" in dump and "--raw-port 127.0.0.1:2001" in dump
        assert "--sdr-gain 42" in dump and "--sdr-auto-gain" not in dump
    finally:
        await sup.shutdown()


async def test_a_uat_receiver_alone_decodes_aircraft_of_its_own(tmp_path):
    bins = tmp_path / "bin"
    dump_runs, readsb_runs = tmp_path / "dump.log", tmp_path / "readsb.log"
    _uat_tools(bins, dump_runs, readsb_runs, aircraft=[{"hex": "uat123", "lat": 1, "lon": 2}])
    tracks = []
    sup = supervisor(make_config(tmp_path, bin_dirs=[bins]), [], tracks=lambda *a: tracks.append(a))
    try:
        await sup.apply({"SER1": spec(kind="adsb", modulation="uat", frequency_hz=978_000_000,
                                      rtl_tcp_port=2001, own_readsb=True)})
        assert await wait_for(lambda: tracks)
        line = readsb_runs.read_text().splitlines()[-1]
        assert "--net-only" in line and "--net-connector 127.0.0.1,2001,uat_in" in line
        assert tracks[0][2]["aircraft"][0]["hex"] == "uat123"
        assert "--sdr-auto-gain" in dump_runs.read_text()
    finally:
        await sup.shutdown()


async def test_a_new_978_sibling_restarts_the_1090_readsb_with_its_port(tmp_path):
    bins = tmp_path / "bin"
    dump_runs, readsb_runs = tmp_path / "dump.log", tmp_path / "readsb.log"
    _uat_tools(bins, dump_runs, readsb_runs)
    sup = supervisor(make_config(tmp_path, bin_dirs=[bins]), [])
    adsb = dict(kind="adsb", modulation="adsb", frequency_hz=1_090_000_000)
    uat = dict(kind="adsb", modulation="uat", frequency_hz=978_000_000, rtl_tcp_port=2001)
    try:
        await sup.apply({"SER1": spec(**adsb)})
        assert await wait_for(lambda: readsb_runs.exists() and readsb_runs.read_text().count("\n") == 1)
        assert "uat_in" not in readsb_runs.read_text()
        await sup.apply({"SER1": spec(**adsb, uat_in=2001), "SER2": spec(**uat)})
        assert await wait_for(lambda: readsb_runs.read_text().count("\n") == 2)
        assert "--net-connector 127.0.0.1,2001,uat_in" in readsb_runs.read_text().splitlines()[-1]
    finally:
        await sup.shutdown()
