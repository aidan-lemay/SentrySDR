"""Database schema. Timestamps are UTC epoch seconds."""
from __future__ import annotations

import json
import time
from pathlib import Path

from sqlalchemy import JSON, ForeignKey, Index, String, create_engine, event, inspect, text, UniqueConstraint
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker


class Base(DeclarativeBase):
    pass


def now() -> float:
    return time.time()


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(254), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(120))
    password_hash: Mapped[str] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending|active|denied|disabled
    role: Mapped[str] = mapped_column(String(16), default="listener")  # admin|operator|listener
    perm_overrides: Mapped[dict] = mapped_column(JSON, default=dict)
    must_change_password: Mapped[bool] = mapped_column(default=False)
    totp_secret_enc: Mapped[str | None] = mapped_column(String(512), nullable=True)
    totp_enabled: Mapped[bool] = mapped_column(default=False)
    totp_last_step: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[float] = mapped_column(default=now)
    last_login_at: Mapped[float | None] = mapped_column(nullable=True)
    last_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    signup_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    alerts_seen_at: Mapped[float | None] = mapped_column(nullable=True)
    # Email alerts: sent only to an address this user has confirmed (email_verified == email).
    email_alerts: Mapped[bool | None] = mapped_column(nullable=True)
    email_verified: Mapped[str | None] = mapped_column(String(254), nullable=True)
    email_confirm_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    email_confirm_address: Mapped[str | None] = mapped_column(String(254), nullable=True)
    email_confirm_expires: Mapped[float | None] = mapped_column(nullable=True)
    email_window: Mapped[int | None] = mapped_column(nullable=True)  # minutes between emails
    email_important: Mapped[bool | None] = mapped_column(nullable=True)  # also things marked important
    email_since: Mapped[float | None] = mapped_column(nullable=True)  # nothing older is emailed
    email_last_sent_at: Mapped[float | None] = mapped_column(nullable=True)
    # Aircraft and ship emergencies: which codes (None = the defaults), how far away (None = anywhere), and email.
    emergency_codes: Mapped[list | None] = mapped_column(JSON, nullable=True)
    emergency_km: Mapped[int | None] = mapped_column(nullable=True)
    # How this user arranges the Sources page: order, groups, which groups are collapsed. Theirs alone.
    source_layout: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    email_emergencies: Mapped[bool | None] = mapped_column(nullable=True)


class UserSession(Base):
    __tablename__ = "sessions"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[float] = mapped_column(default=now)
    expires_at: Mapped[float] = mapped_column()
    ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(255), nullable=True)


class Ban(Base):
    __tablename__ = "bans"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(8))  # email|ip
    value: Mapped[str] = mapped_column(String(254))
    reason: Mapped[str] = mapped_column(String(255), default="")
    created_by: Mapped[str] = mapped_column(String(254), default="")
    created_at: Mapped[float] = mapped_column(default=now)


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[float] = mapped_column(default=now, index=True)
    user_id: Mapped[int | None] = mapped_column(nullable=True, index=True)
    email: Mapped[str | None] = mapped_column(String(254), nullable=True)
    ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    action: Mapped[str] = mapped_column(String(64), index=True)
    target: Mapped[str | None] = mapped_column(String(255), nullable=True)
    details: Mapped[dict] = mapped_column(JSON, default=dict)


class Node(Base):
    """A SentrySDR instance. The master has one local node; slaves enroll."""
    __tablename__ = "nodes"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    is_local: Mapped[bool] = mapped_column(default=False)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending|active|revoked
    key_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    enroll_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    enroll_expires_at: Mapped[float | None] = mapped_column(nullable=True)
    serials: Mapped[list] = mapped_column(JSON, default=list)
    last_seen_at: Mapped[float | None] = mapped_column(nullable=True)
    last_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[float] = mapped_column(default=now)
    version: Mapped[str | None] = mapped_column(String(32), nullable=True)  # as the node reported it
    build: Mapped[str | None] = mapped_column(String(16), nullable=True)
    quiet_offline: Mapped[bool | None] = mapped_column(nullable=True)  # known to be offline at times: no warning
    # A revoked node an admin removed from the list. The row stays: its SDR entries refer to it.
    hidden: Mapped[bool | None] = mapped_column(nullable=True)
    # A master-to-master peer (phase 1, feed-only): it shares its sources with us; we never
    # push desired state, restarts, measures or tuner commands back at it.
    is_peer: Mapped[bool] = mapped_column(default=False, server_default=text("0"))
    # The link-level grants the peer sent in its hello: {"tracks", "listen", "calls"} -> bool.
    grants: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class Source(Base):
    __tablename__ = "sources"
    id: Mapped[int] = mapped_column(primary_key=True)
    node_id: Mapped[int] = mapped_column(ForeignKey("nodes.id", ondelete="CASCADE"), index=True)
    serial: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(120))
    description: Mapped[str] = mapped_column(String(500), default="")
    # Retired: these became antennas. Kept empty so older databases still match.
    antenna: Mapped[str] = mapped_column(String(120), default="")
    freq_min_hz: Mapped[int | None] = mapped_column(nullable=True)
    freq_max_hz: Mapped[int | None] = mapped_column(nullable=True)
    gain_db: Mapped[float | None] = mapped_column(nullable=True)  # None = tuner AGC
    ppm: Mapped[int] = mapped_column(default=0)
    antenna_id: Mapped[int | None] = mapped_column(nullable=True)  # Antenna.id, cleared when it's removed
    # What the stick can do. Unset values aren't checked. Not freq_min_hz/freq_max_hz,
    # which are retired: filling those would turn them into an antenna on the next start.
    tuner: Mapped[str | None] = mapped_column(String(40), nullable=True)
    gain_steps: Mapped[list | None] = mapped_column(JSON, nullable=True)
    cap_min_hz: Mapped[int | None] = mapped_column(nullable=True)
    cap_max_hz: Mapped[int | None] = mapped_column(nullable=True)
    uses: Mapped[list | None] = mapped_column(JSON, nullable=True)
    feeder_uuid: Mapped[str | None] = mapped_column(String(36), nullable=True)  # identifies this receiver to aggregators
    rtl_tcp_port: Mapped[int | None] = mapped_column(nullable=True)  # unique per node; the address is in each node's config
    # Where the antenna is, for the map's receiver marker and coverage. Optional.
    lat: Mapped[float | None] = mapped_column(nullable=True)
    lon: Mapped[float | None] = mapped_column(nullable=True)
    alt_m: Mapped[float | None] = mapped_column(nullable=True)
    quiet_offline: Mapped[bool | None] = mapped_column(nullable=True)  # no warning while its stick is unplugged
    # Multi-channel: several voice targets at once, each a base recorder. Otherwise one target, through rtl_fm.
    multichannel: Mapped[bool | None] = mapped_column(nullable=True)
    max_channels: Mapped[int | None] = mapped_column(nullable=True)  # None: pipelines.MULTI_DEFAULT_CHANNELS
    # On a peer's shared source: what the manifest said, {"kind", "modulation", "frequency_hz"}.
    peer_meta: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    __table_args__ = (Index("uq_source_node_serial", "node_id", "serial", unique=True),)


class PeerLink(Base):
    """One master-to-master peer link. Both ends are SentrySDR masters; one codebase
    serves both roles, so the row means different things on each side of the link.

    On the receiver (A, whose admin route made it): node_id is the peer's Node row and
    key_hash the shown-once key's hash. On the sharer (B, which dials out): url and key
    say where to dial and with what, shares its own serials, grants what it sends.
    enabled False means revoked on A, switched off on B. Grants: {"tracks","listen","calls"}.
    """
    __tablename__ = "peer_links"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    node_id: Mapped[int | None] = mapped_column(nullable=True)  # A: the Node row this link fronts
    url: Mapped[str | None] = mapped_column(String(500), nullable=True)  # B: A's address
    key: Mapped[str | None] = mapped_column(String(64), nullable=True)  # B: the raw key, like the slave keeps its node key
    key_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)  # A: hash of the key
    shares: Mapped[list | None] = mapped_column(JSON, nullable=True)  # B: the serials shared with A
    grants: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    enabled: Mapped[bool] = mapped_column(default=True)
    last_error: Mapped[str] = mapped_column(String(500), default="")
    last_seen: Mapped[float | None] = mapped_column(nullable=True)
    created_at: Mapped[float] = mapped_column(default=now)


ANTENNA_UNITS = ("in", "ft", "cm", "m")


class Antenna(Base):
    """A physical antenna. Several SDRs can share one through a splitter."""
    __tablename__ = "antennas"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    kind: Mapped[str] = mapped_column(String(60), default="")  # discone, dipole...
    length: Mapped[float | None] = mapped_column(nullable=True)
    length_unit: Mapped[str] = mapped_column(String(4), default="in")
    notes: Mapped[str] = mapped_column(String(500), default="")
    ranges: Mapped[list] = mapped_column(JSON, default=list)  # [[low_hz, high_hz], ...], sorted


class Target(Base):
    __tablename__ = "targets"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    kind: Mapped[str] = mapped_column(String(8), default="audio")  # audio|adsb|ais
    frequency_hz: Mapped[int] = mapped_column()
    modulation: Mapped[str] = mapped_column(String(12), default="nfm")
    description: Mapped[str | None] = mapped_column(String(500), nullable=True)  # what the channel is used for
    # Retired: rtl_fm's own squelch scale. Converted to squelch_db on upgrade, then left at 0.
    squelch: Mapped[int] = mapped_column(default=0)
    # dB, as the web tuner shows it. None = off: continuous recording.
    squelch_db: Mapped[float | None] = mapped_column(nullable=True)
    volume_db: Mapped[float | None] = mapped_column(nullable=True)  # applied to the audio
    tone_filter: Mapped[str | None] = mapped_column(String(8), nullable=True)  # pipelines.TONE_FILTERS; None is off
    tone_squelch: Mapped[str | None] = mapped_column(String(12), nullable=True)  # subaudible.clean_rule; None is off
    level_calls: Mapped[bool | None] = mapped_column(nullable=True)  # even out each call's level: pipelines.call_level_gain
    decode_tone_outs: Mapped[bool | None] = mapped_column(nullable=True)  # find QC2 and long-tone pages: toneouts.Detector
    decode_mdc: Mapped[bool | None] = mapped_column(nullable=True)  # find MDC1200 unit ID bursts
    decode_ge_star: Mapped[bool | None] = mapped_column(nullable=True)  # find GE-Star unit ID bursts
    ge_star_format: Mapped[str | None] = mapped_column(String(1), nullable=True)  # GE-Star format A-P
    tone_table_id: Mapped[int | None] = mapped_column(ForeignKey("tone_tables.id"), nullable=True)  # which tone table names its pages; None is the default table
    tone_table: Mapped["ToneTable | None"] = relationship()
    clearcut_enabled: Mapped[bool] = mapped_column(default=False)
    # Retired: the ClearCut and RDIO system IDs, typed on each target. Now an UploadSystem each.
    clearcut_system: Mapped[str | None] = mapped_column(String(64), nullable=True)
    clearcut_system_ref: Mapped[int | None] = mapped_column(nullable=True)  # UploadSystem.id
    clearcut_id: Mapped[int | None] = mapped_column(nullable=True)  # talkgroup number
    rdio_enabled: Mapped[bool] = mapped_column(default=False)
    rdio_system: Mapped[int | None] = mapped_column(nullable=True)  # retired, as clearcut_system
    rdio_system_ref: Mapped[int | None] = mapped_column(nullable=True)  # UploadSystem.id
    rdio_talkgroup: Mapped[int | None] = mapped_column(nullable=True)
    broadcastify_enabled: Mapped[bool | None] = mapped_column(nullable=True)
    broadcastify_system_ref: Mapped[int | None] = mapped_column(nullable=True)  # UploadSystem.id
    broadcastify_slot: Mapped[int | None] = mapped_column(nullable=True)  # the node's frequency slot
    acars_channels: Mapped[list | None] = mapped_column(JSON, nullable=True)  # Hz; frequency_hz is the lowest
    airframes_enabled: Mapped[bool | None] = mapped_column(nullable=True)  # feed messages to airframes.io
    feeds: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # ADS-B and AIS sharing, see feeds.clean


class ToneTable(Base):
    """A named group of tone-out rows. Slaves in different places have different QC2 plans,
    so each target that decodes tone-outs picks the table that applies to it."""
    __tablename__ = "tone_tables"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(80), unique=True)
    is_default: Mapped[bool] = mapped_column(default=False)


class ToneOut(Base):
    """A page the master names: a station's or group's A and B tones, or one long tone (b_hz None)."""
    __tablename__ = "tone_outs"
    id: Mapped[int] = mapped_column(primary_key=True)
    table_id: Mapped[int] = mapped_column(ForeignKey("tone_tables.id"))  # which named table this row is in
    name: Mapped[str] = mapped_column(String(120))
    a_hz: Mapped[float] = mapped_column()
    b_hz: Mapped[float | None] = mapped_column(nullable=True)
    notes: Mapped[str] = mapped_column(String(300), default="")


UPLOAD_SERVICES = ("broadcastify", "clearcut", "rdio")


class UploadSystem(Base):
    """One system on an upload service: a Broadcastify Calls node, a ClearCut system or an
    RDIO Scanner system. Its API key is sealed and never leaves the server.

    The table is named for Broadcastify, which had systems first.
    """
    __tablename__ = "broadcastify_systems"
    id: Mapped[int] = mapped_column(primary_key=True)
    service: Mapped[str | None] = mapped_column(String(16), nullable=True)  # UPLOAD_SERVICES; None is broadcastify
    name: Mapped[str] = mapped_column(String(120))
    system_id: Mapped[int] = mapped_column()  # Broadcastify's and RDIO's number; 0 for ClearCut
    code: Mapped[str | None] = mapped_column(String(64), nullable=True)  # ClearCut's system ID, such as us-ny-monroe
    api_key_sealed: Mapped[str] = mapped_column(String(2000))  # empty when moved from settings without a key

    @property
    def kind(self) -> str:
        return self.service or "broadcastify"

    @property
    def label(self) -> str | int:
        """The service's own ID for the system: ClearCut's is text, the others' a number."""
        return (self.code or "") if self.kind == "clearcut" else self.system_id


class SdrProfile(Base):
    """The squelch and gain measured for one stick on one target.

    Noise depends on the stick, the frequency and the gain, so the two values are only
    meaningful together. A profile replaces the target's squelch and the source's gain.
    """
    __tablename__ = "sdr_profiles"
    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id", ondelete="CASCADE"), index=True)
    target_id: Mapped[int] = mapped_column(ForeignKey("targets.id", ondelete="CASCADE"), index=True)
    squelch: Mapped[int] = mapped_column(default=0)  # retired, as Target.squelch
    squelch_db: Mapped[float | None] = mapped_column(nullable=True)  # None = off
    gain_db: Mapped[float | None] = mapped_column(nullable=True)  # None = tuner AGC
    noise_level: Mapped[float | None] = mapped_column(nullable=True)  # retired: rtl_fm's scale
    noise_db: Mapped[float | None] = mapped_column(nullable=True)  # typical noise when measured
    measured_at: Mapped[float | None] = mapped_column(nullable=True)
    updated_by: Mapped[str] = mapped_column(String(320), default="")
    __table_args__ = (Index("uq_profile_source_target", "source_id", "target_id", unique=True),)


class Recorder(Base):
    """Pairs a target with a source. No schedule = the source's base assignment."""
    __tablename__ = "recorders"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id", ondelete="CASCADE"), index=True)
    target_id: Mapped[int] = mapped_column(ForeignKey("targets.id", ondelete="CASCADE"), index=True)
    enabled: Mapped[bool] = mapped_column(default=True)
    schedule_days: Mapped[list | None] = mapped_column(JSON, nullable=True)  # 0=Mon..6=Sun
    schedule_start: Mapped[str | None] = mapped_column(String(5), nullable=True)  # HH:MM
    schedule_end: Mapped[str | None] = mapped_column(String(5), nullable=True)
    locked: Mapped[bool | None] = mapped_column(nullable=True)  # only admins may change it
    # One-off schedules: a window in epoch seconds, with schedule_days empty. Weekly ones leave these empty.
    once_start: Mapped[float | None] = mapped_column(nullable=True)
    once_end: Mapped[float | None] = mapped_column(nullable=True)
    on_end: Mapped[str | None] = mapped_column(String(8), nullable=True)  # "keep": the target stays assigned afterwards
    # On a multi-channel SDR: "add" joins its channels for the window if it fits. None takes the SDR over.
    schedule_mode: Mapped[str | None] = mapped_column(String(8), nullable=True)
    active_since: Mapped[float | None] = mapped_column(nullable=True)  # set while this schedule controls its source
    assigned_by: Mapped[str] = mapped_column(String(254), default="")
    assigned_at: Mapped[float] = mapped_column(default=now)


class Recording(Base):
    """A call. Names are snapshots, so it outlives its source/target/recorder."""
    __tablename__ = "recordings"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    node_name: Mapped[str] = mapped_column(String(120), default="")
    serial: Mapped[str] = mapped_column(String(64), default="")
    source_id: Mapped[int | None] = mapped_column(nullable=True, index=True)
    source_name: Mapped[str] = mapped_column(String(120), default="", index=True)
    target_id: Mapped[int | None] = mapped_column(nullable=True, index=True)
    target_name: Mapped[str] = mapped_column(String(120), default="", index=True)
    recorder_name: Mapped[str] = mapped_column(String(120), default="")
    frequency_hz: Mapped[int] = mapped_column(default=0, index=True)
    modulation: Mapped[str] = mapped_column(String(12), default="")
    started_at: Mapped[float] = mapped_column(index=True)
    ended_at: Mapped[float] = mapped_column(index=True)  # Scanner polls filter+sort on it
    duration: Mapped[float] = mapped_column()
    rel_path: Mapped[str] = mapped_column(String(255))
    size_bytes: Mapped[int] = mapped_column(default=0)
    protected: Mapped[bool] = mapped_column(default=False, index=True)
    transcript: Mapped[str | None] = mapped_column(nullable=True)
    tone: Mapped[str | None] = mapped_column(String(16), nullable=True)  # the CTCSS tone or DCS code heard, as subaudible.label
    # Pages heard in the call, named from the Tone-outs table when it was stored: [{a, b, at, id, name}].
    tone_outs: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # A decoded data packet, not a voice call: no audio file, no uploads. data_note is
    # the decoder's message (site identity, synchronization broadcast, and so on).
    data_only: Mapped[bool | None] = mapped_column(nullable=True)
    data_note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    unit_id: Mapped[str | None] = mapped_column(String(32), nullable=True)  # first source/unit ID
    unit_ids: Mapped[list | None] = mapped_column(JSON, nullable=True)  # every distinct source/unit ID heard
    # Snapshots, so transcripts can still be found after the target is deleted.
    clearcut_system: Mapped[str | None] = mapped_column(String(64), nullable=True)
    clearcut_talkgroup: Mapped[int | None] = mapped_column(nullable=True)
    clearcut_call_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    transcript_at: Mapped[float | None] = mapped_column(nullable=True)  # when the transcript arrived, for alerts
    # Marked important by hand. Anyone's keywords can also make it important to them.
    important: Mapped[bool | None] = mapped_column(nullable=True)
    important_at: Mapped[float | None] = mapped_column(nullable=True)
    important_by: Mapped[str | None] = mapped_column(String(254), nullable=True)


class AcarsMessage(Base):
    """One decoded ACARS message. Copies of the names are kept, like recordings."""
    __tablename__ = "acars_messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    received_at: Mapped[float] = mapped_column(index=True)
    node_name: Mapped[str] = mapped_column(String(120), default="")
    serial: Mapped[str] = mapped_column(String(64), default="")
    source_name: Mapped[str] = mapped_column(String(120), default="")
    target_id: Mapped[int | None] = mapped_column(nullable=True)
    target_name: Mapped[str] = mapped_column(String(120), default="")
    frequency_hz: Mapped[int] = mapped_column(default=0)
    level: Mapped[float | None] = mapped_column(nullable=True)
    mode: Mapped[str] = mapped_column(String(4), default="")
    label: Mapped[str] = mapped_column(String(4), default="", index=True)
    block_id: Mapped[str] = mapped_column(String(4), default="")
    msgno: Mapped[str] = mapped_column(String(8), default="")
    tail: Mapped[str] = mapped_column(String(16), default="", index=True)  # without the leading dot
    flight: Mapped[str] = mapped_column(String(16), default="", index=True)
    text: Mapped[str] = mapped_column(String(4000), default="")
    has_text: Mapped[bool] = mapped_column(default=False, index=True)
    fed: Mapped[bool | None] = mapped_column(nullable=True)  # sent to airframes.io
    important: Mapped[bool | None] = mapped_column(nullable=True)
    important_at: Mapped[float | None] = mapped_column(nullable=True)
    important_by: Mapped[str | None] = mapped_column(String(254), nullable=True)


class UserKeyword(Base):
    """A word or phrase one user wants flagged in call transcripts or ACARS messages."""
    __tablename__ = "user_keywords"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    word: Mapped[str] = mapped_column(String(80))
    applies: Mapped[str] = mapped_column(String(8), default="both")  # calls|messages|both
    email: Mapped[bool | None] = mapped_column(nullable=True)  # also emailed, not only flagged
    created_at: Mapped[float] = mapped_column(default=now)


class UserWatch(Base):
    """Email one user about every call on a channel, or every ACARS message from an aircraft."""
    __tablename__ = "user_watches"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(8))  # channel|aircraft|toneout
    target_id: Mapped[int | None] = mapped_column(ForeignKey("targets.id", ondelete="CASCADE"), nullable=True)
    value: Mapped[str] = mapped_column(String(16), default="")  # a registration or flight; a tone-out's id, or "any"
    created_at: Mapped[float] = mapped_column(default=now)


class UserBookmark(Base):
    """A frequency one user saved in the web tuner. Kept on the master, so it's the same on every SDR."""
    __tablename__ = "user_bookmarks"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    frequency_hz: Mapped[int] = mapped_column()
    mode: Mapped[str] = mapped_column(String(12), default="nfm")
    bandwidth_hz: Mapped[int | None] = mapped_column(nullable=True)
    folder: Mapped[str] = mapped_column(String(60), default="")  # the first of folders, from before there could be several
    folders: Mapped[list | None] = mapped_column(JSON, nullable=True)  # names, like GQRX's tags
    notes: Mapped[str] = mapped_column(String(500), default="")
    created_at: Mapped[float] = mapped_column(default=now)


class BookmarkFolder(Base):
    """A bookmark folder's color, one user's own. Folders themselves are the names bookmarks carry."""
    __tablename__ = "bookmark_folders"
    __table_args__ = (UniqueConstraint("user_id", "name"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(60))
    color: Mapped[str] = mapped_column(String(7))


class AlertSent(Base):
    """A call or message already emailed to a user, so it goes once."""
    __tablename__ = "alerts_sent"
    __table_args__ = (UniqueConstraint("user_id", "kind", "item_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(9))  # call|message|emergency
    item_id: Mapped[str] = mapped_column(String(64))
    sent_at: Mapped[float] = mapped_column(default=now, index=True)


class EmailLog(Base):
    """Each email sent to a user, for the daily limit."""
    __tablename__ = "email_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(12))  # alert|confirm|test
    sent_at: Mapped[float] = mapped_column(default=now, index=True)


class TrackEmergency(Base):
    """One aircraft or ship emergency, from first seen until it stopped. Kept as long as ACARS messages."""
    __tablename__ = "track_emergencies"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(8))  # adsb|ais
    ident: Mapped[str] = mapped_column(String(16), index=True)  # ICAO hex or MMSI
    codes: Mapped[list] = mapped_column(JSON, default=list)
    name: Mapped[str] = mapped_column(String(40), default="")  # flight or ship name
    callsign: Mapped[str] = mapped_column(String(20), default="")  # registration or radio callsign
    node_id: Mapped[int | None] = mapped_column(nullable=True)
    serial: Mapped[str] = mapped_column(String(64), default="")
    source_name: Mapped[str] = mapped_column(String(120), default="")
    first_seen: Mapped[float] = mapped_column(default=now, index=True)
    last_seen: Mapped[float] = mapped_column(default=now)
    ended_at: Mapped[float | None] = mapped_column(nullable=True)
    lat: Mapped[float | None] = mapped_column(nullable=True)
    lon: Mapped[float | None] = mapped_column(nullable=True)
    altitude: Mapped[float | None] = mapped_column(nullable=True)  # feet, aircraft only
    distance_km: Mapped[float | None] = mapped_column(nullable=True)  # from the SDR that first heard it


class WarningMute(Base):
    """One admin's choice not to see one warning, until a time or (until None) for good."""
    __tablename__ = "warning_mutes"
    __table_args__ = (UniqueConstraint("user_id", "key"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    key: Mapped[str] = mapped_column(String(120))
    text: Mapped[str] = mapped_column(String(500), default="")  # the warning as it was, for when it's gone
    until: Mapped[float | None] = mapped_column(nullable=True)
    created_at: Mapped[float] = mapped_column(default=now)


class UploadJob(Base):
    __tablename__ = "upload_jobs"
    id: Mapped[int] = mapped_column(primary_key=True)
    recording_id: Mapped[str] = mapped_column(ForeignKey("recordings.id", ondelete="CASCADE"), index=True)
    destination: Mapped[str] = mapped_column(String(16))  # clearcut|rdio
    status: Mapped[str] = mapped_column(String(12), default="pending", index=True)  # pending|done|failed
    attempts: Mapped[int] = mapped_column(default=0)
    next_attempt_at: Mapped[float] = mapped_column(default=now)
    last_error: Mapped[str] = mapped_column(String(500), default="")
    failed_at: Mapped[float | None] = mapped_column(nullable=True)  # when it gave up, for acknowledging failures
    completed_at: Mapped[float | None] = mapped_column(nullable=True)  # when it finished (done), for upload activity


class KeepAliveSchedule(Base):
    """A fake Broadcastify call sent after a target has had no Broadcastify upload for a while."""
    __tablename__ = "keepalive_schedules"
    id: Mapped[int] = mapped_column(primary_key=True)
    target_id: Mapped[int] = mapped_column(ForeignKey("targets.id", ondelete="CASCADE"), unique=True, index=True)
    enabled: Mapped[bool] = mapped_column(default=True)
    interval_seconds: Mapped[int] = mapped_column()
    audio_rel_path: Mapped[str] = mapped_column(String(255), default="")
    audio_name: Mapped[str] = mapped_column(String(255), default="")
    audio_duration: Mapped[float] = mapped_column(default=0.0)
    audio_size: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[float] = mapped_column(default=now)
    updated_at: Mapped[float] = mapped_column(default=now)
    last_sent_at: Mapped[float | None] = mapped_column(nullable=True)
    next_attempt_at: Mapped[float] = mapped_column(default=0.0)
    last_error: Mapped[str] = mapped_column(String(500), default="")


class KeepAliveFire(Base):
    """One keep-alive attempt, scheduled or manual, for the admin log."""
    __tablename__ = "keepalive_fires"
    id: Mapped[int] = mapped_column(primary_key=True)
    schedule_id: Mapped[int] = mapped_column(ForeignKey("keepalive_schedules.id", ondelete="CASCADE"), index=True)
    at: Mapped[float] = mapped_column(default=now, index=True)
    trigger: Mapped[str] = mapped_column(String(12))  # auto|manual
    status: Mapped[str] = mapped_column(String(12))  # sent|failed
    detail: Mapped[str] = mapped_column(String(500), default="")


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(String(2000))


def _add_missing_columns(engine) -> None:
    """Add columns new in this version. Only nullable columns may be added later."""
    inspector = inspect(engine)
    with engine.begin() as connection:
        for table in Base.metadata.sorted_tables:
            existing = {column["name"] for column in inspector.get_columns(table.name)}
            for column in table.columns:
                if column.name not in existing:
                    kind = column.type.compile(dialect=engine.dialect)
                    connection.execute(text(f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" {kind}'))


def _add_missing_indexes(engine) -> None:
    """create_all only indexes tables it creates, so a server upgraded from an older version
    has columns (some just added by _add_missing_columns) without their indexes. Diff the live
    schema against the models and create whatever is missing."""
    inspector = inspect(engine)
    if set(inspector.get_table_names()) < {table.name for table in Base.metadata.sorted_tables}:
        return  # create_all makes any whole table, indexes included; diff only pre-existing ones
    with engine.begin() as connection:
        for table in Base.metadata.sorted_tables:
            live = [(set(index["column_names"]), bool(index["unique"])) for index in inspector.get_indexes(table.name)]
            for index in table.indexes:
                spec = ({column.name for column in index.columns}, bool(index.unique))
                if spec in live:
                    continue
                columns = ", ".join(f'"{column.name}"' for column in index.columns)
                connection.execute(text(
                    f'CREATE INDEX IF NOT EXISTS "{index.name}" ON "{table.name}" ({columns})'))
            # SQLite can't add a constraint to a live table; a unique index does the same job.
            have = {tuple(constraint["column_names"]) for constraint in inspector.get_unique_constraints(table.name)}
            for constraint in table.constraints:
                if not isinstance(constraint, UniqueConstraint):
                    continue
                columns = tuple(column.name for column in constraint.columns)
                if columns in have:
                    continue
                if any(spec[0] == set(columns) and spec[1] for spec in live):
                    continue
                name = f'uq_{table.name}_{"_".join(columns)}'
                quoted = ", ".join(f'"{column}"' for column in columns)
                connection.execute(text(
                    f'CREATE UNIQUE INDEX IF NOT EXISTS "{name}" ON "{table.name}" ({quoted})'))


def _retire_lock_passwords(engine) -> None:
    """Locks used to have passwords. Keep what's locked, but don't keep the hashes."""
    if "lock_hash" not in {column["name"] for column in inspect(engine).get_columns("recorders")}:
        return
    with engine.begin() as connection:
        connection.execute(text("UPDATE recorders SET locked = 1 WHERE lock_hash IS NOT NULL"))
        connection.execute(text("UPDATE recorders SET lock_hash = NULL"))
    try:
        with engine.begin() as connection:
            connection.execute(text('ALTER TABLE recorders DROP COLUMN lock_hash'))
    except OperationalError:
        pass  # an older SQLite: the column stays, empty and unused


def _convert_source_antennas(engine) -> None:
    """Sources used to hold an antenna type and one range. Turn those into antennas."""
    from .pipelines import FREQ_MAX_HZ
    with engine.begin() as connection:
        rows = connection.execute(text(
            "SELECT id, name, antenna, freq_min_hz, freq_max_hz FROM sources WHERE antenna_id IS NULL "
            "AND (COALESCE(antenna, '') != '' OR freq_min_hz IS NOT NULL OR freq_max_hz IS NOT NULL)"
        )).all()
        made: dict[tuple, int] = {}
        for source_id, source_name, kind, low, high in rows:
            kind = (kind or "").strip()[:60]
            ranges = [[low or 0, high or FREQ_MAX_HZ]] if (low or high) else []
            key = (kind, low, high)
            # Sticks described the same way most likely share one antenna, but only when it has a type.
            antenna_id = made.get(key) if kind else None
            if antenna_id is None:
                antenna_id = connection.execute(Antenna.__table__.insert().values(
                    name=(kind or f"{source_name} antenna")[:120], kind=kind, length=None,
                    length_unit="in", notes="", ranges=ranges,
                )).inserted_primary_key[0]
                made[key] = antenna_id
            connection.execute(
                text("UPDATE sources SET antenna_id = :a, antenna = '', freq_min_hz = NULL, freq_max_hz = NULL WHERE id = :s"),
                {"a": antenna_id, "s": source_id},
            )


def _convert_squelch_to_db(engine) -> None:
    """Squelch and noise used to be on rtl_fm's own scale, which differs between modes. Make them dB.

    Each converted row has its old value set to 0 (or NULL), so this runs once per row.
    """
    from .pipelines import level_to_db, measure_rate
    with engine.begin() as connection:
        rows = connection.execute(text("SELECT id, kind, modulation, squelch FROM targets WHERE squelch != 0")).all()
        for target_id, kind, modulation, squelch in rows:
            db = level_to_db(squelch, measure_rate(modulation)) if kind == "audio" else None
            connection.execute(text("UPDATE targets SET squelch_db = :d, squelch = 0 WHERE id = :t"), {"d": db, "t": target_id})
        rows = connection.execute(text(
            "SELECT p.id, t.modulation, p.squelch, p.noise_level FROM sdr_profiles p JOIN targets t ON t.id = p.target_id "
            "WHERE p.squelch != 0 OR p.noise_level IS NOT NULL"
        )).all()
        for profile_id, modulation, squelch, noise in rows:
            rate = measure_rate(modulation)
            connection.execute(
                text("UPDATE sdr_profiles SET squelch_db = :d, noise_db = :n, squelch = 0, noise_level = NULL WHERE id = :p"),
                {"d": level_to_db(squelch, rate) if squelch else None, "n": None if noise is None else level_to_db(noise, rate), "p": profile_id},
            )


def _move_upload_keys_to_systems(engine) -> None:
    """ClearCut and RDIO used to have one API key each, in settings, and a system ID typed on
    each target. Make an upload system for each system ID in use, holding that key.

    Each converted target has its old system ID set to NULL, so this runs once per target.
    Keys are copied still sealed. The settings are removed, as nothing reads them now.
    """
    services = (("rdio", "rdio_system", "rdio_system_ref"), ("clearcut", "clearcut_system", "clearcut_system_ref"))
    with engine.begin() as connection:
        connection.execute(text("UPDATE broadcastify_systems SET service = 'broadcastify' WHERE service IS NULL"))
        sealed = dict(connection.execute(text(
            "SELECT key, value FROM settings WHERE key IN ('rdio_api_key', 'clearcut_api_key')")).all())
        for service, old, ref in services:
            made: dict[str, int] = {}
            rows = connection.execute(text(f"SELECT id, {old} FROM targets WHERE {old} IS NOT NULL AND {old} != ''")).all()
            for target_id, value in rows:
                value = str(value)
                if value not in made:
                    numbered = service == "rdio"
                    made[value] = connection.execute(UploadSystem.__table__.insert().values(
                        service=service, name=(f"RDIO system {value}" if numbered else f"ClearCut {value}")[:120],
                        system_id=int(value) if numbered else 0, code=None if numbered else value[:64],
                        api_key_sealed=sealed.get(f"{service}_api_key", ""),
                    )).inserted_primary_key[0]
                connection.execute(text(f"UPDATE targets SET {ref} = :r, {old} = NULL WHERE id = :t"),
                                   {"r": made[value], "t": target_id})
        connection.execute(text("DELETE FROM settings WHERE key IN ('rdio_api_key', 'clearcut_api_key')"))


def _default_tone_filter(engine) -> None:
    """De-emphasis (always on for NFM and FM) lifts a CTCSS tone about 10 dB, so a target without the
    tone filter would hum louder than before. Targets from before the tone filter existed get Medium,
    as new ones do. Once only: a marker in settings, so turning it off later sticks.
    """
    with engine.begin() as connection:
        if connection.execute(text("SELECT 1 FROM settings WHERE key = 'tone_filter_defaulted'")).first():
            return
        connection.execute(text("UPDATE targets SET tone_filter = 'medium' WHERE tone_filter IS NULL AND kind = 'audio' "
                                "AND modulation IN ('nfm', 'fm')"))
        connection.execute(text("INSERT INTO settings (key, value) VALUES ('tone_filter_defaulted', '1')"))


def _drop_retired_uses(engine) -> None:
    """Some stick uses were removed from the app. Take them off sticks that had them."""
    from .capabilities import RETIRED_USES
    with engine.begin() as connection:
        for source_id, uses in connection.execute(text("SELECT id, uses FROM sources WHERE uses IS NOT NULL")).all():
            current = json.loads(uses) if isinstance(uses, str) else uses
            if isinstance(current, list) and set(current) & RETIRED_USES:
                kept = [u for u in current if u not in RETIRED_USES]
                connection.execute(text("UPDATE sources SET uses = :u WHERE id = :s"), {"u": json.dumps(kept), "s": source_id})


def _fill_feeder_uuids(engine) -> None:
    """Each receiver gets a stable random ID, which aggregators use to tell feeders apart."""
    import uuid
    with engine.begin() as connection:
        for (source_id,) in connection.execute(text("SELECT id FROM sources WHERE feeder_uuid IS NULL")).all():
            connection.execute(text("UPDATE sources SET feeder_uuid = :u WHERE id = :s"), {"u": str(uuid.uuid4()), "s": source_id})


RTL_TCP_FIRST_PORT = 1234


def free_rtl_tcp_port(taken: set[int]) -> int:
    port = RTL_TCP_FIRST_PORT
    while port in taken:
        port += 1
    return port


def _fill_rtl_tcp_ports(engine) -> None:
    """Each SDR gets its own rtl_tcp port, so several can serve rtl_tcp on one machine at once."""
    with engine.begin() as connection:
        rows = connection.execute(text("SELECT id, node_id, rtl_tcp_port FROM sources ORDER BY id")).all()
        taken: dict[int, set[int]] = {}
        for _, node_id, port in rows:
            if port:
                taken.setdefault(node_id, set()).add(port)
        for source_id, node_id, port in rows:
            if not port:
                port = free_rtl_tcp_port(taken.setdefault(node_id, set()))
                taken[node_id].add(port)
                connection.execute(text("UPDATE sources SET rtl_tcp_port = :p WHERE id = :s"), {"p": port, "s": source_id})


def _make_default_tone_table(engine) -> None:
    """Tone-out rows are now grouped into named tables. Each server gets one default table,
    and its pre-upgrade tone-out rows all land there. Runs once: existing defaults are kept."""
    with engine.begin() as connection:
        default_id = connection.execute(text("SELECT id FROM tone_tables WHERE is_default")).scalar()
        if default_id is None:
            default_id = connection.execute(
                ToneTable.__table__.insert().values(name="Default", is_default=True)).inserted_primary_key[0]
        connection.execute(text("UPDATE tone_outs SET table_id = :t WHERE table_id IS NULL"), {"t": default_id})


def make_session_factory(db_path: Path):
    db_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 30},
        # Browser asset requests, background writes and node sockets share this pool;
        # the default 5 + 10 exhausted under a brief SQLite write wait.
        pool_size=10, max_overflow=20,
    )

    @event.listens_for(engine, "connect")
    def _pragmas(conn, _record):
        cursor = conn.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()
        from .keywords import regexp
        conn.create_function("regexp", 2, regexp, deterministic=True)  # whole-word keyword matching

    Base.metadata.create_all(engine)
    _add_missing_columns(engine)
    _retire_lock_passwords(engine)
    _convert_source_antennas(engine)
    _convert_squelch_to_db(engine)
    _move_upload_keys_to_systems(engine)
    _default_tone_filter(engine)
    _drop_retired_uses(engine)
    _fill_feeder_uuids(engine)
    _fill_rtl_tcp_ports(engine)
    _make_default_tone_table(engine)
    _add_missing_indexes(engine)
    try:
        db_path.chmod(0o600)
    except OSError:
        pass
    return sessionmaker(engine, expire_on_commit=False)
