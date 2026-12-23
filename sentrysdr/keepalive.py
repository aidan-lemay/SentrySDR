"""Broadcastify keep-alive: fake calls sent after a target has been quiet for a while.

Fake calls are never stored as Recordings or UploadJobs, so they stay out of the recordings
and upload lists. The schedule keeps its own small fire log and the time it last sent.
"""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

from sqlalchemy import delete, func, select

from .models import KeepAliveFire, KeepAliveSchedule, Recording, UploadJob

MIN_INTERVAL_SECONDS = 60
MAX_INTERVAL_SECONDS = 30 * 86400
MAX_AUDIO_BYTES = 900_000  # leaves room for the multipart form under the 1 MB API body limit
LOG_LIMIT = 100
POLL_SECONDS = 15
TRANSIENT_RETRY_SECONDS = 60
REJECTED_RETRY_SECONDS = 3600


def audio_dir(cfg) -> Path:
    return cfg.data_dir / "keepalive"


def audio_path(cfg, rel: str) -> Path | None:
    """Resolve a stored keep-alive MP3, refusing paths outside its folder."""
    if not rel:
        return None
    root = audio_dir(cfg).resolve()
    path = (root / rel).resolve()
    return path if path.is_relative_to(root) else None


def remove_audio(cfg, rel: str) -> None:
    path = audio_path(cfg, rel)
    if path is not None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def probe_mp3(cfg, path: Path) -> float:
    """The duration of an MP3 file, or ValueError if it isn't readable MP3 audio."""
    command = [cfg.binary("ffprobe") or "ffprobe", "-v", "error", "-print_format", "json",
               "-show_format", "-show_streams", str(path)]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=20, env=cfg.tool_env())
    except FileNotFoundError:
        raise ValueError("ffprobe is not installed, so the audio can't be checked") from None
    except subprocess.TimeoutExpired:
        raise ValueError("Reading the MP3 file timed out") from None
    if result.returncode != 0:
        raise ValueError("The file isn't a readable MP3")
    try:
        info = json.loads(result.stdout or "{}")
    except ValueError:
        raise ValueError("The file isn't a readable MP3") from None
    audio = [stream for stream in info.get("streams") or [] if stream.get("codec_type") == "audio"]
    if not audio or audio[0].get("codec_name") != "mp3":
        raise ValueError("The file must be an MP3 audio file")
    raw = (info.get("format") or {}).get("duration") or audio[0].get("duration")
    try:
        duration = float(raw)
    except (TypeError, ValueError):
        raise ValueError("The MP3's length couldn't be read") from None
    if not (0 < duration < 1_000_000):
        raise ValueError("The MP3's length couldn't be read")
    return round(duration, 3)


def last_genuine_upload(session, target_id: int) -> float | None:
    """When this target's latest real call finished uploading to Broadcastify."""
    row = session.execute(
        select(UploadJob.completed_at, Recording.ended_at)
        .join(Recording, Recording.id == UploadJob.recording_id)
        .where(Recording.target_id == target_id, UploadJob.destination == "broadcastify",
               UploadJob.status == "done")
        .order_by(func.coalesce(UploadJob.completed_at, Recording.ended_at).desc())
        .limit(1)
    ).first()
    if row is None:
        return None
    return row[0] if row[0] is not None else row[1]


def last_upload(session, schedule: KeepAliveSchedule) -> dict | None:
    """The latest Broadcastify upload that kept this target alive: fake or genuine."""
    genuine = last_genuine_upload(session, schedule.target_id)
    fake = schedule.last_sent_at
    if fake is not None and (genuine is None or fake >= genuine):
        return {"at": fake, "kind": "fake"}
    if genuine is not None:
        return {"at": genuine, "kind": "genuine"}
    return None


def next_due_at(session, schedule: KeepAliveSchedule) -> float:
    """When the schedule next becomes eligible: interval after the last upload, or creation."""
    upload = last_upload(session, schedule)
    anchor = upload["at"] if upload else schedule.created_at
    return max(anchor + schedule.interval_seconds, schedule.next_attempt_at or 0.0)


def record_fire(session, schedule_id: int, trigger: str, status: str, detail: str) -> None:
    session.add(KeepAliveFire(schedule_id=schedule_id, at=time.time(), trigger=trigger, status=status,
                              detail=(detail or "")[:500]))
    session.flush()
    stale = session.scalars(
        select(KeepAliveFire.id).where(KeepAliveFire.schedule_id == schedule_id)
        .order_by(KeepAliveFire.id.desc()).offset(LOG_LIMIT)
    ).all()
    if stale:
        session.execute(delete(KeepAliveFire).where(KeepAliveFire.id.in_(stale)))
