"""Filtering the recordings list by tone and by tone-out page."""
from __future__ import annotations

import time
import uuid
from pathlib import Path

from sqlalchemy import select

from sentrysdr.models import Recording, ToneOut, ToneTable


def store_call(ctx, tmp_path, tone=None, pages=None):
    """A call through the real ingest path, with an optional tone and pages."""
    audio = Path(tmp_path) / f"{uuid.uuid4()}.mp3"
    audio.write_bytes(b"ID3fake")
    started = time.time()
    meta = {"id": str(uuid.uuid4()), "serial": "SER1", "source_id": None, "source_name": "S",
            "target_id": None, "target_name": "Dispatch", "recorder_name": "r",
            "frequency_hz": 453_750_000, "modulation": "nfm",
            "started_at": started, "ended_at": started + 6, "duration": 6.0,
            "tone": tone, "pages": pages}
    assert ctx.store_call(meta, audio, "node")
    return meta["id"]


def add_recording(ctx, tone=None, tone_outs=None, target_id=None):
    """A bare Recording row, for ids the table doesn't have to produce."""
    with ctx.db() as session:
        started = time.time()
        recording = Recording(id=str(uuid.uuid4()), node_name="node", serial="SER1", source_name="S",
                              target_id=target_id, target_name="Dispatch", recorder_name="r", frequency_hz=453_750_000,
                              modulation="nfm", started_at=started, ended_at=started + 6, duration=6.0,
                              rel_path="2026/01/x.mp3", size_bytes=100, tone=tone, tone_outs=tone_outs)
        session.add(recording)
        session.commit()
        return recording.id


def test_data_only_entry_has_no_audio_or_uploads(admin, ctx):
    started = time.time()
    meta = {"serial": "SER1", "source_id": None, "source_name": "P25", "target_id": None,
            "target_name": "Control", "recorder_name": "r", "frequency_hz": 452_075_000,
            "modulation": "p25p1", "at": started,
            "note": "Network Status Broadcast · WACN [BB800] SYSID [280] Site [004]"}
    assert ctx.store_data_event(meta, "node")
    assert not ctx.store_data_event(meta, "node")  # the same status repeats
    rows = admin.get("/api/recordings", params={"data_only": "true"}).json()
    assert rows["total"] == 1
    call = rows["items"][0]
    assert call["data_only"] is True and call["data_note"].startswith("Network Status Broadcast")
    assert call["uploads"] == [] and call["size_bytes"] == 0
    assert admin.get("/api/recordings", params={"data_only": "false"}).json()["total"] == 0
    assert admin.get(f"/api/recordings/{call['id']}/audio").status_code == 404


def test_filter_by_exact_tone(admin, ctx, tmp_path):
    first = store_call(ctx, tmp_path, tone="179.9 Hz")
    store_call(ctx, tmp_path, tone="DCS 023N")
    assert [r["id"] for r in admin.get("/api/recordings", params={"tone": "179.9 Hz"}).json()["items"]] == [first]
    # Partial text does not match: the whole stored label has to.
    assert admin.get("/api/recordings", params={"tone": "179.9"}).json()["items"] == []


def test_filter_by_tone_out_page(admin, ctx, tmp_path):
    with ctx.db() as session:
        # A new database seeds one default tone table; its rows name the pages.
        table_id = session.scalar(select(ToneTable.id).where(ToneTable.is_default))
        page = ToneOut(table_id=table_id, name="Station 5", a_hz=1006.9, b_hz=1530.0)
        session.add(page)
        session.commit()
        page_id = page.id
    call = store_call(ctx, tmp_path, pages=[{"a": 1008.1, "b": 1531.0, "at": 0.4}])
    store_call(ctx, tmp_path)
    items = admin.get("/api/recordings", params={"tone_out": page_id}).json()["items"]
    assert [r["id"] for r in items] == [call]
    assert items[0]["tone_outs"][0]["label"].startswith("Station 5")


def test_tone_out_id_3_does_not_match_13(admin, ctx):
    add_recording(ctx, tone_outs=[{"id": 13, "a": 1008.1, "b": 1531.0, "at": 0.4, "name": "Thirteen"}])
    third = add_recording(ctx, tone_outs=[{"id": 3, "a": 1006.9, "b": 1530.0, "at": 0.4, "name": "Three"}])
    assert [r["id"] for r in admin.get("/api/recordings", params={"tone_out": 3}).json()["items"]] == [third]
    assert admin.get("/api/recordings", params={"tone_out": 13}).json()["total"] == 1


def test_tone_composes_with_limit(admin, ctx, tmp_path):
    store_call(ctx, tmp_path, tone="179.9 Hz")
    store_call(ctx, tmp_path, tone="179.9 Hz")
    plain = store_call(ctx, tmp_path)
    items = admin.get("/api/recordings", params={"tone": "179.9 Hz", "limit": 1}).json()
    assert items["total"] == 2 and len(items["items"]) == 1
    # A plain call is still reachable once the tone filter is off.
    assert admin.get("/api/recordings", params={"call": plain}).json()["total"] == 1


def test_bad_tone_out_is_rejected(admin):
    assert admin.get("/api/recordings", params={"tone_out": "abc"}).status_code == 422


def test_two_unknown_tone_outs_in_one_call(admin, ctx, tmp_path):
    # Real paging channels send repeats and odd pairs: two pages that matched no table row
    # both come back, in order, each unknown — the page's own chips must tolerate them.
    id_ = store_call(ctx, tmp_path, pages=[{"a": 345.4, "b": 385.1, "at": 1.0}, {"a": 1082.0, "b": 910.0, "at": 9.5}])
    items = admin.get("/api/recordings", params={"call": id_}).json()["items"]
    outs = items[0]["tone_outs"]
    assert [(p["id"], p["at"]) for p in outs] == [(None, 1.0), (None, 9.5)]
    assert outs[0]["label"] == "Unknown tone-out (345.4 / 385.1 Hz)"
