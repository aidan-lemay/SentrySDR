"""Upgraded databases must end up with the indexes the models declare."""
from __future__ import annotations

from pathlib import Path

from sqlalchemy import MetaData, create_engine, inspect

from sentrysdr.models import Base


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
