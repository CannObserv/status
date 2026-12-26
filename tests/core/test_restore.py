"""``src.core.restore``: bringing a shipped dump back (#220).

Ported from CannObserv/notifier's ``tests/core/test_restore.py`` (notifier#245).
What differs here: the load goes through ``psql``, in one transaction with the
``UPDATE`` that moves the deadlines (spec B1, B2), and there is no Fernet key.
"""

import hashlib
import logging
import os
import re
import shlex
import stat
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from google.api_core.exceptions import Forbidden

from src.core import restore
from src.core.backup import BUCKET_ENV, KEY_TIME_FORMAT, PREFIX_ENV, Toc
from src.core.restore import RestoreError
from tests.core.gcs_fakes import FakeBucket, FakeClient
from tests.core.test_backup import DUMP_BYTES, RENDERED, TOC, FakePg

BUCKET = "co-gcs-status-backup"
SRC = "status"

#: What ``TOC``'s header says wrote it.
HEADER_PG_DUMP = "16.15 (Ubuntu 16.15-0ubuntu0.24.04.1)"


def _toc(pg_dump_version: str | None) -> str:
    """``TOC`` with its header naming another ``pg_dump``; None drops the line."""
    line = f";     Dumped by pg_dump version: {HEADER_PG_DUMP}\n"
    assert line in TOC
    replacement = "" if pg_dump_version is None else line.replace(HEADER_PG_DUMP, pg_dump_version)
    return TOC.replace(line, replacement)


def _programs(calls: list[list[str]]) -> list[str]:
    """Each call as its program and first argument: ``setpriv`` peeled off."""
    out = []
    for argv in calls:
        command = argv[argv.index("--") + 1 :] if argv[0] == "setpriv" else argv
        out.append(" ".join(command[:2]))
    return out


def _ship(
    bucket: FakeBucket,
    key: str,
    data: bytes = DUMP_BYTES,
    *,
    created: datetime | None = None,
    **meta,
) -> None:
    """Put an object where the backup would, with the digest it records.

    Created a minute after the time its name claims, as an honest upload is —
    unless ``created`` says otherwise (a forged, future-dated name).
    """
    bucket.objects[key] = data
    bucket.metadata[key] = {"sha256": hashlib.sha256(data).hexdigest(), **meta}
    if created is None:
        match = re.search(r"(\d{8}T\d{6}Z)\.dump$", key)
        stamp = datetime.strptime(match.group(1), KEY_TIME_FORMAT) if match else datetime.now()
        created = stamp.replace(tzinfo=UTC) + timedelta(minutes=1)
    bucket.created[key] = created


class RefreshError(Exception):
    """Stands in for ``google.auth.exceptions.RefreshError`` (a revoked key): like
    it, neither a RestoreError nor a GoogleAPICallError."""


def _raiser(error: Exception):
    """A stand-in for any callable, raising ``error`` however it is called."""

    def raise_it(*_args, **_kwargs):
        raise error

    return raise_it


@pytest.fixture
def bucket() -> FakeBucket:
    return FakeBucket(BUCKET)


@pytest.fixture
def client(bucket) -> FakeClient:
    return FakeClient(bucket)


class TestFindingASnapshot:
    def test_list_reads_names_and_metadata_in_time_order(self, client, bucket) -> None:
        _ship(bucket, f"{SRC}/20261014T031702Z.dump", alembic_head="b")
        _ship(bucket, f"{SRC}/20261013T031702Z.dump", alembic_head="a")
        _ship(bucket, "other/20261012T000000Z.dump")
        listed = restore.list_snapshots(client, BUCKET, SRC)
        assert [snapshot.name for snapshot in listed] == [
            f"{SRC}/20261013T031702Z.dump",
            f"{SRC}/20261014T031702Z.dump",
        ]
        assert listed[1].metadata["alembic_head"] == "b"

    def test_latest_is_the_newest_name(self, client, bucket) -> None:
        _ship(bucket, f"{SRC}/20261013T031702Z.dump")
        _ship(bucket, f"{SRC}/20261014T031702Z.dump")
        assert restore.latest_key(client, BUCKET, SRC) == f"{SRC}/20261014T031702Z.dump"

    def test_no_snapshot_is_an_error(self, client) -> None:
        with pytest.raises(RestoreError, match="no dumps"):
            restore.latest_key(client, BUCKET, SRC)

    def test_latest_passes_over_a_name_later_than_its_upload(self, client, bucket, caplog) -> None:
        """A name is the writer's claim; the creation time is the bucket's. A
        compromised writer planting ``2099…`` would otherwise own ``--latest``
        for the 30 days the lifecycle rule takes to remove it."""
        _ship(bucket, f"{SRC}/20261013T031702Z.dump")
        _ship(
            bucket,
            f"{SRC}/20990101T000000Z.dump",
            created=datetime(2026, 10, 13, 12, 0, tzinfo=UTC),
        )
        with caplog.at_level(logging.WARNING, logger="src.core.restore"):
            assert restore.latest_key(client, BUCKET, SRC) == f"{SRC}/20261013T031702Z.dump"
        assert any("20990101T000000Z" in r.getMessage() for r in caplog.records)

    def test_a_name_within_clock_skew_of_its_upload_is_still_a_candidate(
        self, client, bucket
    ) -> None:
        _ship(
            bucket,
            f"{SRC}/20261013T031702Z.dump",
            created=datetime(2026, 10, 13, 3, 16, 30, tzinfo=UTC),
        )
        assert restore.latest_key(client, BUCKET, SRC) == f"{SRC}/20261013T031702Z.dump"

    def test_only_suspect_names_is_no_dump_at_all(self, client, bucket) -> None:
        _ship(
            bucket,
            f"{SRC}/20990101T000000Z.dump",
            created=datetime(2026, 10, 13, 12, 0, tzinfo=UTC),
        )
        with pytest.raises(RestoreError, match="no dumps"):
            restore.latest_key(client, BUCKET, SRC)


class TestFetch:
    def test_downloads_and_verifies(self, client, bucket, tmp_path) -> None:
        _ship(bucket, f"{SRC}/x.dump")
        fetched = restore.fetch(client, BUCKET, f"{SRC}/x.dump", tmp_path / "d", runner=FakePg())
        assert fetched.path.read_bytes() == DUMP_BYTES

    def test_returns_what_the_archives_own_header_says(self, client, bucket, tmp_path) -> None:
        """The versions come from ``pg_restore --list`` on the downloaded bytes,
        not from the object's metadata, which a re-upload could rewrite."""
        _ship(bucket, f"{SRC}/x.dump", pg_dump_version="99.0 (metadata)")
        fetched = restore.fetch(client, BUCKET, f"{SRC}/x.dump", tmp_path / "d", runner=FakePg())
        assert fetched.toc.pg_dump_version == HEADER_PG_DUMP
        assert fetched.toc.server_version == HEADER_PG_DUMP

    def test_a_download_that_does_not_match_its_recorded_digest_is_refused(
        self, client, bucket, tmp_path
    ) -> None:
        _ship(bucket, f"{SRC}/x.dump")
        bucket.objects[f"{SRC}/x.dump"] = DUMP_BYTES + b"tampered"
        with pytest.raises(RestoreError, match="sha256"):
            restore.fetch(client, BUCKET, f"{SRC}/x.dump", tmp_path / "d", runner=FakePg())
        assert list((tmp_path / "d").iterdir()) == []

    def test_a_dump_without_a_recorded_digest_is_refused(self, client, bucket, tmp_path) -> None:
        bucket.objects[f"{SRC}/x.dump"] = DUMP_BYTES
        with pytest.raises(RestoreError, match="sha256"):
            restore.fetch(client, BUCKET, f"{SRC}/x.dump", tmp_path / "d", runner=FakePg())

    def test_a_missing_object_is_an_error(self, client, tmp_path) -> None:
        with pytest.raises(RestoreError, match="not found"):
            restore.fetch(client, BUCKET, f"{SRC}/nope.dump", tmp_path / "d", runner=FakePg())

    def test_a_dump_older_than_a_table_still_restores(self, client, bucket, tmp_path) -> None:
        """The backup requires every table of its day. A restore that demanded
        today's would refuse each dump taken before the last migration."""
        _ship(bucket, f"{SRC}/x.dump")
        older = "\n".join(line for line in TOC.splitlines() if "monitor_events" not in line)
        fetched = restore.fetch(
            client, BUCKET, f"{SRC}/x.dump", tmp_path / "d", runner=FakePg(toc=older)
        )
        assert "public.monitor_events" not in fetched.toc.tables_with_data

    def test_a_dump_with_no_alembic_version_is_refused(self, client, bucket, tmp_path) -> None:
        _ship(bucket, f"{SRC}/x.dump")
        headless = "\n".join(line for line in TOC.splitlines() if "alembic" not in line)
        with pytest.raises(RestoreError, match="alembic_version"):
            restore.fetch(
                client, BUCKET, f"{SRC}/x.dump", tmp_path / "d", runner=FakePg(toc=headless)
            )

    def test_an_archive_pg_restore_cannot_read_is_refused(self, client, bucket, tmp_path) -> None:
        _ship(bucket, f"{SRC}/x.dump")
        with pytest.raises(RestoreError, match="pg_restore"):
            restore.fetch(
                client, BUCKET, f"{SRC}/x.dump", tmp_path / "d", runner=FakePg(fail="pg_restore")
            )


class TestFetchIsPrivate:
    """A fetched dump is the whole production database, key hashes and
    each consumer's last report included, fetched as root.

    sudo's umask is 0022, so a plain ``mkdir`` and the SDK's plain ``open``
    would leave a 0644 dump in a 0755 directory, and a directory someone else
    made first could hold a symlink for root to write through.
    """

    @pytest.fixture(autouse=True)
    def _sudo_umask(self):
        previous = os.umask(0o022)
        yield
        os.umask(previous)

    def test_the_directory_and_the_dump_are_private(self, client, bucket, tmp_path) -> None:
        _ship(bucket, f"{SRC}/x.dump")
        dest = tmp_path / "fetched"
        path = restore.fetch(client, BUCKET, f"{SRC}/x.dump", dest, runner=FakePg()).path
        assert stat.S_IMODE(dest.stat().st_mode) == 0o700
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    def test_a_directory_others_can_enter_is_refused(self, client, bucket, tmp_path) -> None:
        _ship(bucket, f"{SRC}/x.dump")
        dest = tmp_path / "shared"
        dest.mkdir(mode=0o755)
        with pytest.raises(RestoreError, match="private"):
            restore.fetch(client, BUCKET, f"{SRC}/x.dump", dest, runner=FakePg())
        assert list(dest.iterdir()) == []

    def test_a_directory_someone_else_owns_is_refused(
        self, client, bucket, tmp_path, monkeypatch
    ) -> None:
        _ship(bucket, f"{SRC}/x.dump")
        dest = tmp_path / "theirs"
        dest.mkdir(mode=0o700)
        someone_else = os.geteuid() + 1
        monkeypatch.setattr(restore.os, "geteuid", lambda: someone_else)
        with pytest.raises(RestoreError, match="owned"):
            restore.fetch(client, BUCKET, f"{SRC}/x.dump", dest, runner=FakePg())

    def test_a_planted_link_is_not_written_through(self, client, bucket, tmp_path) -> None:
        _ship(bucket, f"{SRC}/x.dump")
        dest = tmp_path / "fetched"
        dest.mkdir(mode=0o700)
        victim = tmp_path / "victim"
        victim.write_bytes(b"precious")
        (dest / "x.dump").symlink_to(victim)
        with pytest.raises(RestoreError, match="exists"):
            restore.fetch(client, BUCKET, f"{SRC}/x.dump", dest, runner=FakePg())
        assert victim.read_bytes() == b"precious"


class TestAsUser:
    def test_drops_privileges_with_setpriv(self) -> None:
        """``setpriv``: a plain exec with no PAM session, the same from a login
        shell, ``sudo`` or a sandbox."""
        assert restore.as_user(["pg_restore", "status"], "postgres") == [
            "setpriv",
            "--reuid=postgres",
            "--regid=postgres",
            "--init-groups",
            "--reset-env",
            "--",
            "pg_restore",
            "status",
        ]

    def test_the_dropped_to_user_inherits_none_of_the_callers_environment(self) -> None:
        argv = restore.as_user(["pg_restore"], "postgres")
        assert "--reset-env" in argv[: argv.index("--")]

    def test_without_a_user_is_the_command_itself(self) -> None:
        assert restore.as_user(["pg_restore", "x"], None) == ["pg_restore", "x"]


class TestTheTarget:
    """``--into`` is the one step that writes a database. The guard reuses
    ``db_safety``'s boundary, the name's ``_test``/``_dev`` suffix."""

    @pytest.mark.parametrize(
        "database",
        [
            "status_test",
            "status_restore_dev",
            "postgresql://u:p@localhost:5432/status_rh1_test",
            "postgresql+asyncpg://u:p@localhost/x_dev?sslmode=disable",
        ],
    )
    def test_a_disposable_database_is_allowed(self, database) -> None:
        assert restore.production_refusal(database, allow_production=False) is None

    @pytest.mark.parametrize(
        "database",
        ["status", "status_testing", "test_archiver", "postgresql://u:p@localhost/status"],
    )
    def test_a_production_name_is_refused(self, database) -> None:
        refusal = restore.production_refusal(database, allow_production=False)
        assert refusal and "--allow-production" in refusal

    def test_a_production_name_is_allowed_when_the_operator_says_so(self) -> None:
        assert restore.production_refusal("status", allow_production=True) is None

    @pytest.mark.parametrize(
        "database",
        [
            "host=localhost dbname=status_test",
            "",
            "postgresql:///",
            # libpq lets a URL's query override its path, so the name the guard
            # read would not be the database pg_restore opens.
            "postgresql:///status_restore_test?dbname=status",
            "postgresql:///status_restore_test?service=production",
            "postgresql:///status%5Ftest",
        ],
    )
    def test_a_target_whose_name_cannot_be_read_is_refused_even_so(self, database) -> None:
        """Fail closed: a name the guard cannot read is not one it can pass."""
        refusal = restore.production_refusal(database, allow_production=True)
        assert refusal and "name" in refusal

    def test_an_empty_database_passes(self) -> None:
        restore.assert_empty("status_restore_test", run_as=None, runner=FakePg(objects=0))

    def test_a_database_that_holds_anything_is_refused(self) -> None:
        """Never ``--clean``: a restore adds to nothing, so a target holding a
        schema or a table is refused before the dump is fetched."""
        with pytest.raises(RestoreError, match="not empty"):
            restore.assert_empty("status_test", run_as=None, runner=FakePg(objects=3))

    def test_a_database_that_cannot_be_reached_is_refused(self) -> None:
        with pytest.raises(RestoreError, match="psql"):
            restore.assert_empty("status_test", run_as=None, runner=FakePg(fail="psql"))

    def test_the_probe_runs_as_the_restoring_user(self) -> None:
        pg = FakePg()
        restore.assert_empty("status", run_as="postgres", runner=pg)
        (call,) = pg.calls
        assert call[:2] == ["setpriv", "--reuid=postgres"]
        assert "--dbname=status" in call


class TestPgMajor:
    @pytest.mark.parametrize(
        ("text", "major"),
        [
            (HEADER_PG_DUMP, 16),
            ("pg_restore (PostgreSQL) 18.1 (Ubuntu 18.1-1)", 18),
            ("pg_restore (PostgreSQL) 17beta2", 17),
            ("9.6.24", 9),
        ],
    )
    def test_the_first_number_of_any_tools_version(self, text, major) -> None:
        assert restore.pg_major(text) == major

    @pytest.mark.parametrize("text", [None, "", "unknown"])
    def test_no_number_is_no_major(self, text) -> None:
        assert restore.pg_major(text) is None


class TestTargetMajor:
    """The target's major, asked first and as the user that will load."""

    def test_asks_the_server_as_the_restoring_user(self) -> None:
        pg = FakePg(server_version_num="160015")
        assert restore.target_major("status_restore_test", run_as="postgres", runner=pg) == 16
        (call,) = pg.calls
        assert call[:2] == ["setpriv", "--reuid=postgres"]
        assert "--dbname=status_restore_test" in call
        assert "--command=SHOW server_version_num" in call

    def test_reads_a_newer_server(self) -> None:
        pg = FakePg(server_version_num="180001")
        assert restore.target_major("status_test", run_as=None, runner=pg) == 18

    def test_a_server_that_cannot_be_asked_is_an_error(self) -> None:
        with pytest.raises(RestoreError, match="server version.*psql: boom"):
            restore.target_major("status_test", run_as=None, runner=FakePg(fail="psql"))

    def test_an_answer_that_is_not_a_number_is_an_error(self) -> None:
        with pytest.raises(RestoreError, match="'16.15'"):
            restore.target_major(
                "status_test", run_as=None, runner=FakePg(server_version_num="16.15")
            )


class TestClientMajor:
    """The major of the ``pg_restore`` that writes the script ``psql`` loads."""

    def test_asks_the_pg_restore_this_process_runs(self) -> None:
        pg = FakePg(pg_restore_version="pg_restore (PostgreSQL) 18.1 (Ubuntu 18.1-1)")
        assert restore.client_major(runner=pg) == 18
        assert pg.calls == [["pg_restore", "--version"]]

    def test_a_pg_restore_that_will_not_run_is_an_error(self) -> None:
        with pytest.raises(RestoreError, match="pg_restore --version.*boom"):
            restore.client_major(runner=FakePg(fail="pg_restore"))

    def test_an_answer_that_names_no_version_is_an_error(self) -> None:
        with pytest.raises(RestoreError, match="no version"):
            restore.client_major(runner=FakePg(pg_restore_version="pg_restore"))


class TestCheckClient:
    """A newer ``pg_restore`` writes session ``SET``s an older server rejects,
    partway through the load (CannObserv/archiver#509)."""

    @pytest.mark.parametrize(("client", "target"), [(15, 16), (16, 16), (16, 18)])
    def test_an_older_or_equal_client_passes(self, client, target) -> None:
        restore.check_client(client, target)

    @pytest.mark.parametrize("client", [17, 18])
    def test_a_newer_client_is_refused_naming_both_and_the_fix(self, client) -> None:
        with pytest.raises(RestoreError) as caught:
            restore.check_client(client, 16)
        message = str(caught.value)
        assert f"pg_restore {client}" in message
        assert "PostgreSQL 16" in message
        assert "postgresql-client-16" in message


class TestCheckCompatible:
    """The archive's own ``pg_dump`` major against the target's."""

    @pytest.mark.parametrize("pg_dump_version", ["15.10 (Ubuntu 15.10-1)", HEADER_PG_DUMP, "16.0"])
    def test_an_older_or_equal_archive_passes(self, pg_dump_version) -> None:
        restore.check_compatible(Toc(pg_dump_version=pg_dump_version), 16)

    def test_a_newer_archive_is_refused_naming_both_and_the_fix(self) -> None:
        with pytest.raises(RestoreError) as caught:
            restore.check_compatible(Toc(pg_dump_version="18.1 (Ubuntu 18.1-1)"), 16)
        message = str(caught.value)
        assert "pg_dump 18" in message
        assert "PostgreSQL 16" in message
        assert "PostgreSQL 18 or newer" in message

    @pytest.mark.parametrize("pg_dump_version", [None, "", "unknown"])
    def test_an_archive_naming_no_readable_version_is_refused(self, pg_dump_version) -> None:
        """Every custom-format header carries it, so its absence says the file
        is not what it claims."""
        with pytest.raises(RestoreError, match="no pg_dump version"):
            restore.check_compatible(Toc(pg_dump_version=pg_dump_version), 16)


class TestRestoreInto:
    @pytest.fixture
    def dump(self, tmp_path) -> Path:
        path = tmp_path / "x.dump"
        path.write_bytes(DUMP_BYTES)
        return path

    def test_the_load_and_the_move_are_one_transaction_as_postgres(self, dump) -> None:
        """Spec B2: all or nothing, so a restored database with old deadlines
        never exists. Through stdin, so ``postgres`` never needs to read a file
        root wrote. Never ``--clean``."""
        pg = FakePg()
        restore.restore_into(dump, "status", run_as="postgres", runner=pg)
        rendered, loaded = pg.calls
        assert rendered[0] == "pg_restore", "rendered by this process, which can read the dump"
        assert loaded[:6] == [
            "setpriv",
            "--reuid=postgres",
            "--regid=postgres",
            "--init-groups",
            "--reset-env",
            "--",
        ]
        assert {"--single-transaction", "--set=ON_ERROR_STOP=1", "--dbname=status"} <= set(loaded)
        assert not [a for call in pg.calls for a in call if a.startswith(("--clean", "-c"))]
        assert pg.script.decode() == f"{RENDERED}\n{restore.MOVE_DEADLINES_SQL}"

    def test_returns_each_monitor_moved(self, dump) -> None:
        (moved,) = restore.restore_into(dump, "status", run_as=None, runner=FakePg())
        assert moved == restore.Moved(
            "co-x-backup", "ok", 86400, "2026-10-12T03:00:00Z", "2026-10-13T03:00:00Z"
        )

    def test_a_dump_that_cannot_be_rendered_never_reaches_the_database(self, dump) -> None:
        """``psql`` commits at the end of its input, so half a script must
        never be its input."""
        pg = FakePg(fail="pg_restore")
        with pytest.raises(RestoreError, match="pg_restore"):
            restore.restore_into(dump, "status", run_as=None, runner=pg)
        assert [call[0] for call in pg.calls] == ["pg_restore"]

    def test_a_failed_load_is_an_error(self, dump) -> None:
        with pytest.raises(RestoreError, match="psql"):
            restore.restore_into(dump, "status", run_as=None, runner=FakePg(fail="psql"))

    def test_the_script_is_private_and_does_not_outlive_the_load(self, dump) -> None:
        """It holds the whole database in plain text."""
        seen: list[int] = []
        pg = FakePg()

        def runner(argv, **kwargs):
            if argv[0] == "psql":
                seen.append(stat.S_IMODE(os.fstat(kwargs["stdin"].fileno()).st_mode))
            return pg(argv, **kwargs)

        previous = os.umask(0o022)
        try:
            restore.restore_into(dump, "status", run_as=None, runner=runner)
        finally:
            os.umask(previous)
        assert seen == [0o600]
        assert [p.name for p in dump.parent.iterdir()] == ["x.dump"]

    def test_a_failure_never_quotes_a_row(self, dump) -> None:
        pg = FakePg()

        def runner(argv, **kwargs):
            if argv[0] == "pg_restore":
                return pg(argv, **kwargs)
            stderr = (
                "psql:<stdin>:90: ERROR:  duplicate key value\n"
                "DETAIL:  Key (last_variables)=(tenant content) already exists.\n"
            )
            return subprocess.CompletedProcess(argv, 3, stdout="", stderr=stderr)

        with pytest.raises(RestoreError, match="duplicate key") as caught:
            restore.restore_into(dump, "status_restore_test", run_as=None, runner=runner)
        assert "tenant content" not in str(caught.value)


class TestMoveDeadlines:
    """``--move-deadlines``: the same ``UPDATE``, alone (spec B3)."""

    def test_runs_the_same_sql_in_one_transaction(self) -> None:
        pg = FakePg()
        moves = restore.move_deadlines("status", run_as="postgres", runner=pg)
        (call,) = pg.calls
        assert call[:2] == ["setpriv", "--reuid=postgres"]
        assert "--single-transaction" in call
        assert pg.script.decode() == restore.MOVE_DEADLINES_SQL
        assert [m.name for m in moves] == ["co-x-backup"]

    def test_the_report_gives_the_original_times(self) -> None:
        lines = restore.report_moves(
            [
                restore.Moved("a", "ok", 60, "2026-10-12T03:00:00Z", "2026-10-13T03:00:00Z"),
                restore.Moved("b", "ok", 60, "2026-10-13T03:00:00Z", "2026-10-13T03:00:00Z"),
                restore.Moved("c", "pending", 60, None, "2026-10-13T04:00:00Z"),
            ]
        )
        assert lines == [
            "deadlines: 3 enabled monitors, 2 moved",
            "  a: 2026-10-12T03:00:00Z -> 2026-10-13T03:00:00Z",
            "  b: 2026-10-13T03:00:00Z, not moved",
            "  c: never -> 2026-10-13T04:00:00Z",
        ]

    def test_names_a_missing_monitor_that_would_never_page_again(self) -> None:
        """``should_alert`` pages a monitor already ``missing`` only through
        ``renotify_seconds`` (spec B4)."""
        same = ("2026-10-12T03:00:00Z", "2026-10-13T03:00:00Z")
        lines = restore.report_moves(
            [
                restore.Moved("silent", "missing", None, *same),
                restore.Moved("renotifies", "missing", 86400, *same),
                restore.Moved("fine", "ok", None, *same),
            ]
        )
        (warning,) = [line for line in lines if line.startswith("warning:")]
        assert "silent" in warning
        assert "renotifies" not in warning and "fine" not in warning


class TestMain:
    @pytest.fixture
    def pg(self, monkeypatch, client) -> FakePg:
        pg = FakePg()
        monkeypatch.setattr(restore.storage, "Client", lambda: client)
        monkeypatch.setattr(restore.subprocess, "run", pg)
        monkeypatch.setenv(BUCKET_ENV, BUCKET)
        # A restoring host's own prefix: never the one it restores from.
        monkeypatch.setenv(PREFIX_ENV, "replacement")
        return pg

    def test_latest_needs_the_source_host_named(self, pg, bucket, tmp_path, capsys) -> None:
        """A restore runs on another host — an incident's replacement — so a
        default prefix is the restoring host's, the one prefix never wanted."""
        _ship(bucket, f"{SRC}/20261013T031702Z.dump")
        assert restore.main(["--latest", "--download-only", str(tmp_path / "d")]) == 2
        assert "--prefix" in capsys.readouterr().err

    def test_latest_takes_the_named_hosts_newest_not_this_hosts(self, pg, bucket, tmp_path) -> None:
        _ship(bucket, f"{SRC}/20261013T031702Z.dump")
        _ship(bucket, "replacement/20261014T031702Z.dump", DUMP_BYTES + b"the new host's own")
        dest = tmp_path / "d"
        assert restore.main(["--latest", "--prefix", SRC, "--download-only", str(dest)]) == 0
        assert [p.name for p in dest.iterdir()] == ["20261013T031702Z.dump"]

    def test_list_without_a_prefix_shows_every_host(self, pg, bucket, capsys) -> None:
        _ship(bucket, f"{SRC}/20261013T031702Z.dump")
        _ship(bucket, "replacement/20261014T031702Z.dump")
        assert restore.main(["--list"]) == 0
        out = capsys.readouterr().out
        assert f"{SRC}/20261013T031702Z.dump" in out
        assert "replacement/20261014T031702Z.dump" in out

    def test_list_flags_a_name_later_than_its_upload(self, pg, bucket, capsys) -> None:
        _ship(bucket, f"{SRC}/20261013T031702Z.dump")
        _ship(
            bucket,
            f"{SRC}/20990101T000000Z.dump",
            created=datetime(2026, 10, 13, 12, 0, tzinfo=UTC),
        )
        assert restore.main(["--list", "--prefix", SRC]) == 0
        lines = capsys.readouterr().out.splitlines()
        (forged,) = [line for line in lines if "20990101T000000Z" in line]
        (honest,) = [line for line in lines if "20261013T031702Z" in line]
        assert "SUSPECT" in forged
        assert "SUSPECT" not in honest

    def test_no_bucket_is_a_usage_error(self, pg, monkeypatch, capsys) -> None:
        monkeypatch.delenv(BUCKET_ENV)
        assert restore.main(["--list"]) == 2
        assert BUCKET_ENV in capsys.readouterr().err

    def test_a_dump_with_nowhere_to_go_is_a_usage_error(self, pg, bucket, capsys) -> None:
        _ship(bucket, f"{SRC}/20261013T031702Z.dump")
        assert restore.main(["--object", f"{SRC}/20261013T031702Z.dump"]) == 2
        assert "say where" in capsys.readouterr().err

    def test_object_fetches_exactly_that_dump(self, pg, bucket, tmp_path) -> None:
        _ship(bucket, f"{SRC}/20261012T031702Z.dump")
        _ship(bucket, f"{SRC}/20261013T031702Z.dump")
        dest = tmp_path / "d"
        key = f"{SRC}/20261012T031702Z.dump"
        assert restore.main(["--object", key, "--download-only", str(dest)]) == 0
        assert [p.name for p in dest.iterdir()] == ["20261012T031702Z.dump"]

    def test_a_restore_that_lands_names_the_next_step(self, pg, bucket, capsys) -> None:
        _ship(bucket, f"{SRC}/20261013T031702Z.dump")
        code = restore.main(["--latest", "--prefix", SRC, "--into", "status_restore_test"])
        assert code == 0
        out = capsys.readouterr().out
        assert "scripts/setup-backup-role.sql" in out
        assert "docs/RECOVERY.md § Restore" in out
        assert "co-x-backup: 2026-10-12T03:00:00Z -> 2026-10-13T03:00:00Z" in out

    def test_move_deadlines_fetches_nothing_and_needs_no_bucket(
        self, pg, monkeypatch, capsys
    ) -> None:
        monkeypatch.delenv(BUCKET_ENV)
        monkeypatch.setattr(restore.storage, "Client", _raiser(AssertionError("built")))
        assert restore.main(["--move-deadlines", "status_restore_test"]) == 0
        assert "co-x-backup" in capsys.readouterr().out

    def test_move_deadlines_in_production_needs_the_override(self, pg, capsys) -> None:
        assert restore.main(["--move-deadlines", "status"]) == 2
        assert "--allow-production" in capsys.readouterr().err
        assert pg.calls == []
        assert restore.main(["--move-deadlines", "status", "--allow-production"]) == 0

    def test_move_deadlines_refuses_a_password(self, pg, capsys) -> None:
        url = "postgresql://u:s3cret@localhost/status_restore_test"
        assert restore.main(["--move-deadlines", url]) == 2
        assert "s3cret" not in capsys.readouterr().err
        assert pg.calls == []

    def test_a_failed_move_is_one_line_and_exit_1(self, pg, monkeypatch, capsys) -> None:
        monkeypatch.setattr(restore.subprocess, "run", FakePg(fail="psql"))
        assert restore.main(["--move-deadlines", "status_restore_test"]) == 1
        assert capsys.readouterr().err.startswith("move failed:")

    def test_into_production_is_refused_before_anything_is_fetched(
        self, pg, bucket, client, monkeypatch, capsys
    ) -> None:
        _ship(bucket, f"{SRC}/20261013T031702Z.dump")
        built: list[int] = []
        monkeypatch.setattr(restore.storage, "Client", lambda: built.append(1) or client)
        assert restore.main(["--latest", "--prefix", SRC, "--into", "status"]) == 2
        assert "--allow-production" in capsys.readouterr().err
        assert built == []
        assert pg.calls == []

    def test_into_production_with_the_override_restores(self, pg, bucket) -> None:
        _ship(bucket, f"{SRC}/20261013T031702Z.dump")
        argv = ["--latest", "--prefix", SRC, "--into", "status", "--allow-production"]
        assert restore.main([*argv, "--run-as", "postgres"]) == 0
        restored = [c for c in pg.calls if "--single-transaction" in c]
        assert len(restored) == 1 and restored[0][0] == "setpriv"

    def test_a_password_on_the_command_line_is_refused(self, pg, capsys) -> None:
        """psql and pg_restore would carry it in a world-readable argv."""
        into = "postgresql://u:s3cret@localhost/status_restore_test"
        assert restore.main(["--latest", "--prefix", SRC, "--into", into]) == 2
        err = capsys.readouterr().err
        assert "password" in err and "s3cret" not in err
        assert pg.calls == []

    def test_the_override_is_only_for_into(self, pg, tmp_path, capsys) -> None:
        argv = ["--latest", "--prefix", SRC, "--download-only", str(tmp_path / "d")]
        assert restore.main([*argv, "--allow-production"]) == 2
        assert "--allow-production" in capsys.readouterr().err

    def test_the_checks_run_in_order_and_the_load_comes_last(self, pg, bucket) -> None:
        """Target and client before the fetch (seconds, not a download); the
        archive's header after ``verify_dump``; the load only then."""
        _ship(bucket, f"{SRC}/20261013T031702Z.dump")
        code = restore.main(["--latest", "--prefix", SRC, "--into", "status_restore_test"])
        assert code == 0
        assert _programs(pg.calls) == [
            "psql --no-password",
            "psql --no-password",
            "pg_restore --version",
            "pg_restore --list",
            "pg_restore --file=/dev/null",
            "pg_restore --file=" + pg.calls[5][1].removeprefix("--file="),
            "psql --no-password",
        ]
        assert "--command=SHOW server_version_num" in pg.calls[1]

    def test_the_probes_run_as_the_restoring_user(self, pg, bucket) -> None:
        _ship(bucket, f"{SRC}/20261013T031702Z.dump")
        argv = ["--latest", "--prefix", SRC, "--into", "status_restore_test"]
        assert restore.main([*argv, "--run-as", "postgres"]) == 0
        probes = [c for c in pg.calls if any(a.startswith("--command=") for a in c)]
        assert len(probes) == 2
        assert all(c[:2] == ["setpriv", "--reuid=postgres"] for c in probes)

    def test_a_newer_client_is_refused_before_anything_is_fetched(
        self, pg, bucket, client, monkeypatch, capsys
    ) -> None:
        _ship(bucket, f"{SRC}/20261013T031702Z.dump")
        monkeypatch.setattr(
            restore.subprocess,
            "run",
            newer := FakePg(pg_restore_version="pg_restore (PostgreSQL) 18.1 (Ubuntu 18.1-1)"),
        )
        monkeypatch.setattr(FakeBucket, "get_blob", _raiser(AssertionError("fetched")))
        code = restore.main(["--latest", "--prefix", SRC, "--into", "status_restore_test"])
        assert code == 1
        err = capsys.readouterr().err
        assert "pg_restore 18" in err and "PostgreSQL 16" in err
        assert "postgresql-client-16" in err
        assert "fetched" not in err, "the tripwire fired: the dump was fetched"
        assert _programs(newer.calls)[-1] == "pg_restore --version"

    def test_an_older_client_into_a_newer_server_restores(self, pg, bucket, monkeypatch) -> None:
        """The supported direction: older into newer proceeds as before."""
        _ship(bucket, f"{SRC}/20261013T031702Z.dump")
        monkeypatch.setattr(
            restore.subprocess, "run", newer_server := FakePg(server_version_num="180001")
        )
        code = restore.main(["--latest", "--prefix", SRC, "--into", "status_restore_test"])
        assert code == 0
        assert [c for c in newer_server.calls if "--single-transaction" in c]

    def test_a_newer_archive_is_refused_before_the_load(
        self, pg, bucket, monkeypatch, capsys
    ) -> None:
        _ship(bucket, f"{SRC}/20261013T031702Z.dump")
        monkeypatch.setattr(
            restore.subprocess, "run", newer := FakePg(toc=_toc("18.1 (Ubuntu 18.1-1)"))
        )
        code = restore.main(["--latest", "--prefix", SRC, "--into", "status_restore_test"])
        assert code == 1
        err = capsys.readouterr().err
        assert "pg_dump 18" in err and "PostgreSQL 16" in err
        assert not [c for c in newer.calls if "--single-transaction" in c]

    def test_an_archive_naming_no_pg_dump_is_refused_before_the_load(
        self, pg, bucket, monkeypatch, capsys
    ) -> None:
        _ship(bucket, f"{SRC}/20261013T031702Z.dump")
        monkeypatch.setattr(restore.subprocess, "run", absent := FakePg(toc=_toc(None)))
        code = restore.main(["--latest", "--prefix", SRC, "--into", "status_restore_test"])
        assert code == 1
        assert "no pg_dump version" in capsys.readouterr().err
        assert not [c for c in absent.calls if "--single-transaction" in c]

    @pytest.mark.parametrize(
        ("metadata", "header", "code"),
        [
            # A re-uploaded object claiming 16 over an 18 archive: still refused.
            (HEADER_PG_DUMP, "18.1 (Ubuntu 18.1-1)", 1),
            # Metadata claiming 18 over a 16 archive: the header says it loads.
            ("18.1 (Ubuntu 18.1-1)", HEADER_PG_DUMP, 0),
        ],
    )
    def test_the_archives_header_decides_never_the_objects_metadata(
        self, pg, bucket, monkeypatch, metadata, header, code
    ) -> None:
        _ship(bucket, f"{SRC}/20261013T031702Z.dump", pg_dump_version=metadata)
        monkeypatch.setattr(restore.subprocess, "run", FakePg(toc=_toc(header)))
        assert restore.main(["--latest", "--prefix", SRC, "--into", "status_restore_test"]) == code

    def test_download_only_names_the_archives_versions_and_asks_no_target(
        self, pg, bucket, tmp_path, capsys
    ) -> None:
        _ship(bucket, f"{SRC}/20261013T031702Z.dump")
        argv = ["--latest", "--prefix", SRC, "--download-only", str(tmp_path / "d")]
        assert restore.main(argv) == 0
        out = capsys.readouterr().out.splitlines()
        (archive,) = [line for line in out if line.startswith("archive:")]
        assert shlex.split(archive)[1:] == [
            f"pg_dump_version={HEADER_PG_DUMP}",
            f"server_version={HEADER_PG_DUMP}",
        ]
        assert "psql" not in [c[0] for c in pg.calls]

    def test_list_shows_both_versions_quoted(self, pg, bucket, capsys) -> None:
        """The values hold spaces: each is shell-quoted, so the line splits back
        into its fields."""
        _ship(
            bucket,
            f"{SRC}/20261013T031702Z.dump",
            pg_dump_version=HEADER_PG_DUMP,
            server_version="16.14 (Ubuntu 16.14-0ubuntu0.24.04.1)",
        )
        assert restore.main(["--list", "--prefix", SRC]) == 0
        (line,) = capsys.readouterr().out.splitlines()
        fields = dict(word.split("=", 1) for word in shlex.split(line)[1:])
        assert fields["pg_dump_version"] == HEADER_PG_DUMP
        assert fields["server_version"] == "16.14 (Ubuntu 16.14-0ubuntu0.24.04.1)"
        assert fields["alembic_head"] == ""

    def test_a_populated_target_is_refused_before_anything_is_fetched(
        self, pg, bucket, monkeypatch, capsys
    ) -> None:
        _ship(bucket, f"{SRC}/20261013T031702Z.dump")
        monkeypatch.setattr(restore.subprocess, "run", populated := FakePg(objects=17))
        assert restore.main(["--latest", "--prefix", SRC, "--into", "status_test"]) == 1
        assert "not empty" in capsys.readouterr().err
        assert [c[0] for c in populated.calls] == ["psql"]

    @pytest.mark.parametrize("where", ["client", "listing", "restore"])
    def test_any_failure_is_one_line_and_exit_1(
        self, pg, bucket, monkeypatch, capsys, where
    ) -> None:
        """At the worst moment the operator gets a sentence, not a stack trace."""
        _ship(bucket, f"{SRC}/20261013T031702Z.dump")
        if where == "client":
            monkeypatch.setattr(restore.storage, "Client", _raiser(RefreshError("revoked")))
        elif where == "listing":
            monkeypatch.setattr(FakeClient, "list_blobs", _raiser(Forbidden("no list")))
        else:

            def runner(argv, **kwargs):
                if "stdin" in kwargs:
                    raise subprocess.TimeoutExpired(argv, 1800)
                return pg(argv, **kwargs)

            monkeypatch.setattr(restore.subprocess, "run", runner)
        code = restore.main(["--latest", "--prefix", SRC, "--into", "status_restore_test"])
        assert code == 1
        err = capsys.readouterr().err
        assert err.startswith("restore failed:")
        assert "Traceback" not in err

    def test_an_empty_listing_says_so(self, pg, bucket, capsys) -> None:
        _ship(bucket, f"{SRC}/20261013T031702Z.dump")
        assert restore.main(["--list", "--prefix", "replacement"]) == 0
        assert f"no dumps under gs://{BUCKET}/replacement/" in capsys.readouterr().err
