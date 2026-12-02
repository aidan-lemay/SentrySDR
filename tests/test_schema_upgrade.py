"""Upgraded databases must end up with the indexes the models declare."""
from __future__ import annotations

from pathlib import Path

from sqlalchemy import MetaData, create_engine, inspect, select, text

from sentrysdr.models import Base, ToneOut, ToneTable


def make_old_database(db_path: Path, drop_index: str) -> None:
    """Tables as an older server would have them: same columns that existed then, but an
    index the models now declare is missing."""
    old_meta = MetaData()
    for table in Base.metadata.sorted_tables:
        copy = table.to_metadata(old_meta)
        for index in list(copy.indexes):
            if index.name == drop_index:
                copy.indexes.discard(index)
    engine = create_engine(f"sqlite:///{db_path}")
    old_meta.create_all(engine)
    engine.dispose()


def make_tone_out_database(db_path: Path) -> None:
    """Like an older server: tone-out rows with no table column, and no tone tables at all."""
    old_meta = MetaData()
    for table in Base.metadata.sorted_tables:
        copy = table.to_metadata(old_meta)
        if table.name == "tone_outs":
            copy._columns.remove(copy.columns["table_id"])
            for constraint in list(copy.constraints):
                if {c.name for c in constraint.columns} == {"table_id"}:
                    copy.constraints.discard(constraint)
    engine = create_engine(f"sqlite:///{db_path}")
    old_meta.create_all(engine, tables=[t for t in old_meta.sorted_tables if t.name != "tone_tables"])
    with engine.begin() as connection:
        for name, a_hz in ("Station 5", 1006.9), ("Station 6", 1563.2):
            connection.execute(text("INSERT INTO tone_outs (name, a_hz, b_hz, notes) VALUES (:n, :a, NULL, '')"),
                               {"n": name, "a": a_hz})
    engine.dispose()


def test_tone_out_rows_join_a_default_table(tmp_path):
    db_path = tmp_path / "db.sqlite3"
    make_tone_out_database(db_path)

    from sentrysdr.models import make_session_factory
    factory = make_session_factory(db_path)
    with factory() as session:
        default = session.scalar(select(ToneTable).where(ToneTable.is_default))
        assert default is not None
        rows = session.scalars(select(ToneOut)).all()
        assert len(rows) == 2 and all(row.table_id == default.id for row in rows)

    # Running the upgrade again doesn't make a second default table.
    make_session_factory(db_path)
    with factory() as session:
        assert len(session.scalars(select(ToneTable).where(ToneTable.is_default)).all()) == 1


def test_upgrade_creates_ended_at_index(tmp_path):
    db_path = tmp_path / "db.sqlite3"
    make_old_database(db_path, "ix_recordings_ended_at")

    engine = create_engine(f"sqlite:///{db_path}")
    names = {index["name"] for index in inspect(engine).get_indexes("recordings")}
    assert "ix_recordings_ended_at" not in names

    from sentrysdr.models import make_session_factory
    make_session_factory(db_path)
    names = {index["name"] for index in inspect(engine).get_indexes("recordings")}
    engine.dispose()
    assert "ix_recordings_ended_at" in names


def test_upgrade_delivers_every_declared_index(tmp_path):
    db_path = tmp_path / "db.sqlite3"
    make_old_database(db_path, "ix_recordings_ended_at")

    from sentrysdr.models import make_session_factory
    make_session_factory(db_path)

    engine = create_engine(f"sqlite:///{db_path}")
    inspector = inspect(engine)
    for table in Base.metadata.sorted_tables:
        live = {(index["name"], tuple(sorted(index["column_names"]))) for index in inspector.get_indexes(table.name)}
        for index in table.indexes:
            assert any(name == index.name and columns == tuple(sorted(c.name for c in index.columns)) for name, columns in live), \
                f"{table.name}: missing declared index {index.name}"
    engine.dispose()

def make_pre_peer_database(db_path: Path) -> None:
    """Tables as a server before peers existed: no peer columns on nodes, no peer_links."""
    old_meta = MetaData()
    for table in Base.metadata.sorted_tables:
        copy = table.to_metadata(old_meta)
        if table.name == "nodes":
            for name in ("is_peer", "grants"):
                copy._columns.remove(copy.columns[name])
    engine = create_engine(f"sqlite:///{db_path}")
    old_meta.create_all(engine, tables=[t for t in old_meta.sorted_tables if t.name != "peer_links"])
    engine.dispose()


def test_upgrade_adds_peer_columns_and_table(tmp_path):
    db_path = tmp_path / "db.sqlite3"
    make_pre_peer_database(db_path)
    engine = create_engine(f"sqlite:///{db_path}")
    inspector = inspect(engine)
    assert "peer_links" not in inspector.get_table_names()
    assert {"is_peer", "grants"} - {c["name"] for c in inspector.get_columns("nodes")}
    engine.dispose()

    from sentrysdr.models import PeerLink, make_session_factory
    make_session_factory(db_path)
    engine = create_engine(f"sqlite:///{db_path}")
    inspector = inspect(engine)
    assert "peer_links" in inspector.get_table_names()
    nodes = [c["name"] for c in inspector.get_columns("nodes")]
    assert {"is_peer", "grants"} <= set(nodes)
    engine.dispose()

    # A second run is a no-op: no column added twice, and what's stored survives it.
    factory = make_session_factory(db_path)
    with factory() as session:
        session.add(PeerLink(name="friend"))
        session.commit()
    make_session_factory(db_path)
    engine = create_engine(f"sqlite:///{db_path}")
    inspector = inspect(engine)
    assert [c["name"] for c in inspector.get_columns("nodes")] == nodes
    engine.dispose()
    with factory() as session:
        assert len(session.scalars(select(PeerLink)).all()) == 1
