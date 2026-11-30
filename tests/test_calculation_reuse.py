import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from sqlalchemy import Column, Integer, MetaData, String, Table, create_engine, select

from mediaforce.core.db_migrations import run_migrations
from mediaforce.core.db_tables import series_metadata
from mediaforce.library import calculation_reuse
from mediaforce.library.calculation_reuse import LibraryCalculations, reuse_library_calculation


def test_saved_inputs_invalidate_for_edits_rollback_and_another_connection(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'inputs.sqlite3'}")
    table = Table("inputs", MetaData(), Column("id", Integer, primary_key=True), Column("value", String))
    table.create(engine)
    calculations = LibraryCalculations()
    calculate = Mock(side_effect=lambda: ["calculated"])
    with engine.connect() as connection:
        connection.execute(table.insert().values(id=1, value="first"))
        connection.commit()

        def read() -> list[str]:
            with calculations.request(connection):
                return reuse_library_calculation(connection, "facts", (select(table),), (), calculate)

        result = read()
        result.append("caller mutation")
        assert read() == ["calculated"]
        calculate.assert_called_once()

        def recomputes() -> None:
            calculate.reset_mock()
            read()
            calculate.assert_called_once()

        connection.execute(table.update().values(value="edited"))
        recomputes()
        connection.rollback()
        recomputes()
        connection.execute(table.insert().values(id=2, value="second"))
        recomputes()
        connection.execute(table.delete().where(table.c.id == 1))
        recomputes()
        connection.commit()
        calculate.reset_mock()
        read()
        calculate.assert_not_called()
        with engine.begin() as writer:
            writer.execute(table.update().values(value="external edit"))
        recomputes()
    engine.dispose()


def test_equal_sqlite_counters_from_other_databases_do_not_reuse_their_rows(tmp_path: Path) -> None:
    table = Table("inputs", MetaData(), Column("value", String))
    calculations = LibraryCalculations()
    for index in range(2):
        engine = create_engine(f"sqlite:///{tmp_path / f'{index}.sqlite3'}")
        table.create(engine)
        with engine.connect() as connection:
            connection.execute(table.insert().values(value=str(index)))
            connection.commit()
            with calculations.request(connection):
                result = reuse_library_calculation(
                    connection, "facts", (select(table),), (), lambda: connection.execute(select(table.c.value)).scalar_one()
                )
                assert result == str(index)
        engine.dispose()


def test_failed_calculation_and_scope_exit_do_not_publish_a_saved_result() -> None:
    engine = create_engine("sqlite://")
    calculate = Mock(side_effect=[RuntimeError("interrupted"), {"facts": []}, {"fresh": True}])
    calculations = LibraryCalculations()
    with engine.connect() as connection:
        with calculations.request(connection):
            with pytest.raises(RuntimeError, match="interrupted"):
                reuse_library_calculation(connection, "facts", (), (), calculate)
            assert reuse_library_calculation(connection, "facts", (), (), calculate) == {"facts": []}
        assert reuse_library_calculation(connection, "facts", (), (), calculate) == {"fresh": True}
    engine.dispose()


def test_query_parameters_and_transaction_rollback_do_not_reuse_other_rows(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'inputs.sqlite3'}")
    table = Table("inputs", MetaData(), Column("id", Integer, primary_key=True), Column("value", String))
    table.create(engine)
    calculations = LibraryCalculations()
    with engine.connect() as connection:
        connection.execute(table.insert(), [{"id": 1, "value": "first"}, {"id": 2, "value": "second"}])
        connection.commit()

        def read(item_id: int) -> str:
            query = select(table.c.value).where(table.c.id == item_id)
            with calculations.request(connection):
                return reuse_library_calculation(
                    connection, "row", (query,), item_id, lambda: connection.execute(query).scalar_one()
                )

        assert read(1) == "first"
        assert read(2) == "second"
        with connection.begin_nested() as transaction:
            connection.execute(table.update().where(table.c.id == 2).values(value="changed"))
            assert read(2) == "changed"
            transaction.rollback()
        assert read(2) == "second"
    engine.dispose()


def test_calculations_use_one_snapshot_and_next_request_sees_committed_edits(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'inputs.sqlite3'}")
    table = Table("inputs", MetaData(), Column("value", String))
    table.create(engine)
    calculations = LibraryCalculations()
    with engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA journal_mode=WAL")
        connection.execute(table.insert().values(value="first"))
        connection.commit()
        with calculations.request(connection):

            def changing_read() -> str:
                with engine.begin() as concurrent_writer:
                    concurrent_writer.execute(table.update().values(value="changed"))
                return connection.execute(select(table.c.value)).scalar_one()

            assert reuse_library_calculation(connection, "row", (select(table),), (), changing_read) == "first"
        with calculations.request(connection):
            assert (
                reuse_library_calculation(
                    connection, "row", (select(table),), (), lambda: connection.execute(select(table.c.value)).scalar_one()
                )
                == "changed"
            )
        with engine.begin() as writer:
            writer.execute(table.update().values(value="first"))
        with calculations.request(connection):
            assert (
                reuse_library_calculation(
                    connection, "row", (select(table),), (), lambda: connection.execute(select(table.c.value)).scalar_one()
                )
                == "first"
            )
    engine.dispose()


def test_work_progress_does_not_prevent_reusing_unchanged_library_calculations(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'work.sqlite3'}")
    schema = MetaData()
    facts = Table("facts", schema, Column("value", Integer))
    work = Table("work", schema, Column("progress", Integer))
    schema.create_all(engine)
    with engine.begin() as setup:
        setup.exec_driver_sql("PRAGMA journal_mode=WAL")
        setup.execute(facts.insert().values(value=1))
        setup.execute(work.insert().values(progress=0))
    calculations = LibraryCalculations()
    calls = 0
    with engine.connect() as connection:

        def calculate() -> int:
            nonlocal calls
            calls += 1
            with engine.begin() as writer:
                writer.execute(work.update().values(progress=calls))
            return connection.execute(select(facts.c.value)).scalar_one()

        for _ in range(3):
            with calculations.request(connection):
                assert reuse_library_calculation(connection, "facts", (select(facts),), (), calculate) == 1
        assert calls == 1
    engine.dispose()


def test_rollback_after_a_write_inside_the_read_snapshot_does_not_reuse_the_written_row(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'rollback.sqlite3'}")
    table = Table("inputs", MetaData(), Column("value", String))
    table.create(engine)
    calculations = LibraryCalculations()
    with engine.connect() as connection:
        connection.execute(table.insert().values(value="first"))
        connection.commit()

        def read() -> str:
            return reuse_library_calculation(
                connection, "facts", (select(table),), (), lambda: connection.execute(select(table.c.value)).scalar_one()
            )

        with calculations.request(connection):
            assert read() == "first"
            with connection.begin_nested() as transaction:
                connection.execute(table.update().values(value="changed"))
                assert read() == "changed"
                transaction.rollback()
            assert read() == "first"
    engine.dispose()


@pytest.mark.parametrize("whole_table", [False, True])
def test_reads_are_reused_across_requests_until_a_tracked_table_changes(tmp_path: Path, whole_table: bool) -> None:
    db_path = tmp_path / "library.sqlite3"
    run_migrations(db_path)
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as setup:
        setup.exec_driver_sql("PRAGMA journal_mode=WAL")
        setup.exec_driver_sql("CREATE TABLE work (progress INTEGER)")
        setup.execute(series_metadata.insert().values(series_prefix="tv/Show", updated_at="first"))
    calculations = LibraryCalculations()
    query = select(series_metadata.c.series_prefix, series_metadata.c.updated_at).order_by(series_metadata.c.series_prefix)

    def read() -> list[tuple[str, str]]:
        with engine.connect() as connection, calculations.request(connection):
            return reuse_library_calculation(connection, "series", (series_metadata if whole_table else query,), (), lambda: [tuple(row) for row in connection.execute(query)])

    def write(*statements: str) -> None:
        with engine.begin() as writer:
            for statement in statements:
                writer.exec_driver_sql(statement)

    with patch("mediaforce.library.calculation_reuse._saved_input_digest", wraps=calculation_reuse._saved_input_digest) as reads:
        assert read() == [("tv/Show", "first")]
        write("INSERT INTO work VALUES (1)")
        assert read() == [("tv/Show", "first")]
        assert reads.call_count == (0 if whole_table else 1)

        write("INSERT INTO series_metadata (series_prefix, updated_at) VALUES ('tv/Other', 'added')")
        assert read() == [("tv/Other", "added"), ("tv/Show", "first")]
        write("UPDATE series_metadata SET updated_at = 'edited' WHERE series_prefix = 'tv/Show'")
        assert read() == [("tv/Other", "added"), ("tv/Show", "edited")]
        write("DELETE FROM series_metadata WHERE series_prefix = 'tv/Other'")
        assert read() == [("tv/Show", "edited")]

        with engine.connect() as reader:
            triggers = reader.exec_driver_sql(
                "SELECT sql FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'series_metadata' AND name LIKE '%change_token%'"
            ).scalars().all()
        drop_triggers = [f"DROP TRIGGER series_metadata_change_token_{change}" for change in ("insert", "update", "delete")]
        write(*drop_triggers)
        assert read() == [("tv/Show", "edited")]
        write("UPDATE series_metadata SET updated_at = 'untracked edit'")
        assert read() == [("tv/Show", "untracked edit")]
        write(*triggers)
        assert read() == [("tv/Show", "untracked edit")]
        write(*drop_triggers, "UPDATE series_metadata SET updated_at = 'edit while untracked'", *triggers)
        assert read() == [("tv/Show", "edit while untracked")]

        backup = tmp_path / "backup.sqlite3"
        write("PRAGMA wal_checkpoint(TRUNCATE)")
        shutil.copyfile(db_path, backup)
        write("UPDATE series_metadata SET updated_at = 'live edit'")
        assert read() == [("tv/Show", "live edit")]
        with closing(sqlite3.connect(backup)) as restored:
            restored.execute("UPDATE series_metadata SET updated_at = 'restored edit'")
            restored.commit()
        engine.dispose()
        backup.replace(db_path)
        assert read() == [("tv/Show", "restored edit")]
    engine.dispose()


@pytest.mark.parametrize("wait_in_digest", [False, True])
def test_waiting_database_read_leaves_independent_calculations_available(tmp_path: Path, wait_in_digest: bool) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from sqlalchemy import func

    engine = create_engine(f"sqlite:///{tmp_path / 'concurrent.sqlite3'}")
    calculations = LibraryCalculations()
    reading, release = Event(), Event()

    def wait_for_database() -> int:
        reading.set()
        if not release.wait(10):
            raise TimeoutError
        return 1

    def blocked_read() -> int:
        with engine.connect() as connection, calculations.request(connection):
            connection.connection.driver_connection.create_function("wait_for_database", 0, wait_for_database)
            query = select(func.wait_for_database())
            return reuse_library_calculation(
                connection, "slow", (query,) if wait_in_digest else (), (), lambda: connection.scalar(query),
            )

    def independent_read() -> int:
        with engine.connect() as connection, calculations.request(connection):
            return reuse_library_calculation(connection, "available", (), (), lambda: 2)

    with ThreadPoolExecutor(max_workers=2) as workers:
        blocked = workers.submit(blocked_read)
        try:
            assert reading.wait(5)
            assert workers.submit(independent_read).result(timeout=2) == 2
        finally:
            release.set()
        assert blocked.result() == 1
    engine.dispose()
