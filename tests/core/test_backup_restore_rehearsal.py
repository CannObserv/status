"""A real dump, shipped and restored, on every run of the suite (#220).

An untested backup is a second thing to discover during an incident. Real
``pg_dump``, ``psql`` and ``pg_restore`` against a throwaway cluster
(``pg_cluster.py``) set up as production is, by name: the ``status`` role owns
``status``, ``status_dev`` and ``status_test``, the schema is Alembic's own, and
the dump runs as the role ``scripts/setup-backup-role.sql`` makes. Only the
bucket and notifier are fakes.

:class:`TestTheFirstSweep` is the point of the restore's deadline move (spec
B1): the real sweep on a restored, day-old dump sends nothing.
"""

import json
import os
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from src.core import backup, restore
from src.core.db_safety import ALLOW_PROD_ENV_VAR
from src.core.sweep import sweep_monitors
from tests.conftest import CHANNELS
from tests.core.gcs_fakes import FakeBucket, FakeClient
from tests.core.pg_cluster import Cluster, bindir, on_ci

REPO = Path(__file__).resolve().parents[2]
ROLE_SQL = REPO / "scripts" / "setup-backup-role.sql"
RUNBOOK = REPO / "docs" / "RECOVERY.md"
BACKUP_ROLE = "status_backup"
BUCKET = "rehearsal-bucket"
SOURCE, TARGET = "status", "status_restore_test"
OTHERS = ("status_dev", "status_test")
#: What a consumer last sent: the row content no error may repeat.
REPORT = "consumer content"
TENANT = "01J00000000000000000000TN1"

TABLES = [name.removeprefix("public.") for name in backup.REQUIRED_TABLES]

#: One row in every table, with the types that could be mangled: JSONB, an
#: array, a timestamp with microseconds, text beyond ASCII.
SEED = f"""
INSERT INTO tenants (id, name, created_at, updated_at)
  VALUES ('{TENANT}', 'rehearsal', now(), now());
INSERT INTO api_keys (id, tenant_id, label, key_prefix, key_hash, created_at)
  VALUES ('K1', '{TENANT}', 'k', 'csk_abcd', 'hash', '2026-12-24 06:17:00.123456+00');
INSERT INTO monitors (id, tenant_id, name, interval_seconds, grace_seconds, channel_ids,
                      title_template, state, last_checkin_at, last_variables)
  VALUES ('M1', '{TENANT}', 'día', 86400, 7200, ARRAY['a', 'b'], E'línea 1\\nline 2', 'ok',
          now() - interval '3 hours', '{{"said": "{REPORT}", "n": 1}}');
INSERT INTO monitor_events (id, monitor_id, kind, at)
  VALUES ('E1', 'M1', 'first_checkin', '2026-12-24 06:17:00.123456+00');
"""


def _unavailable(reason: str) -> None:
    """Skip on a machine without the server package; fail on CI, whose runner
    has it, where a skip would quietly end the suite's one real round trip."""
    if on_ci():
        pytest.fail(f"the rehearsal cannot run on CI: {reason}")
    pytest.skip(reason)


@pytest.fixture(scope="module")
def cluster():
    directory = bindir()
    if directory is None:
        _unavailable("no PostgreSQL server binaries installed")
    running = Cluster(directory)
    try:
        running.psql("postgres", "CREATE ROLE status LOGIN")
        yield running
    finally:
        running.close()


@pytest.fixture
def databases(cluster, monkeypatch):
    """The source as production holds it, and an empty target."""
    # The cluster's own tools first: Debian's wrapper would pick a client by
    # its own rules.
    monkeypatch.setenv("PATH", f"{cluster.bin}{os.pathsep}{os.environ['PATH']}")
    for name in (SOURCE, TARGET, *OTHERS):
        cluster.psql("postgres", f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
    # As createdb leaves them: PUBLIC may connect to each.
    for name in (SOURCE, *OTHERS):
        cluster.psql("postgres", f"CREATE DATABASE {name} OWNER status")
    cluster.psql("postgres", f"CREATE DATABASE {TARGET}")
    subprocess.run(
        [sys.executable, "-I", "-m", "alembic", "upgrade", "head"],
        cwd=REPO,
        env={
            **{k: os.environ[k] for k in ("PATH", "HOME") if k in os.environ},
            "DATABASE_URL": cluster.url(SOURCE, user="status", driver="postgresql+asyncpg"),
            ALLOW_PROD_ENV_VAR: "1",  # a throwaway cluster's `status`, over its own socket
        },
        check=True,
        capture_output=True,
        timeout=120,
    )
    cluster.psql(SOURCE, SEED, user="status")
    cluster.psql(SOURCE, script=ROLE_SQL)
    return cluster


def _ship(cluster: Cluster, workdir: Path) -> tuple[FakeClient, dict]:
    """Back the source up as the unit's role."""
    client = FakeClient(FakeBucket(BUCKET))
    summary = backup.run_backup(
        database=cluster.url(SOURCE, user=BACKUP_ROLE),
        bucket=BUCKET,
        prefix="rehearsal",
        client=client,
        workdir=workdir,
        host="rehearsal",
    )
    return client, summary


def _contents(cluster: Cluster, database: str) -> dict[str, list]:
    """Every row of every table, as PostgreSQL itself renders it."""
    return {
        table: json.loads(
            cluster.psql(
                database, f"SELECT coalesce(json_agg(t ORDER BY t::text), '[]') FROM {table} t"
            )
        )
        for table in TABLES
    }


def _owners(cluster: Cluster, database: str) -> str:
    return cluster.psql(
        database,
        "SELECT string_agg(tablename || '=' || tableowner, ',' ORDER BY tablename) "
        "FROM pg_tables WHERE schemaname = 'public'",
    )


def test_on_ci_missing_binaries_fail_rather_than_skip(monkeypatch) -> None:
    monkeypatch.setenv("CI", "true")
    with pytest.raises(pytest.fail.Exception, match="cannot run on CI"):
        _unavailable("no binaries")
    monkeypatch.delenv("CI")
    with pytest.raises(pytest.skip.Exception):
        _unavailable("no binaries")


def test_a_dump_survives_the_round_trip_whole(databases, tmp_path, monkeypatch) -> None:
    """Through ``restore.main``, as the runbook runs it."""
    client, summary = _ship(databases, tmp_path / "backup")
    assert summary["outcome"] == "uploaded"
    monkeypatch.setattr(restore.storage, "Client", lambda: client)
    monkeypatch.setenv(backup.BUCKET_ENV, BUCKET)
    target = databases.url(TARGET)

    assert restore.main(["--latest", "--prefix", "rehearsal", "--into", target]) == 0

    before = _contents(databases, SOURCE)
    assert all(before.values()), "a table was never seeded, so its round trip proves nothing"
    assert _contents(databases, TARGET) == before
    assert before["alembic_version"] == [{"version_num": summary["alembic_head"]}]
    assert _owners(databases, TARGET) == _owners(databases, SOURCE)
    assert "monitors=status" in _owners(databases, TARGET)

    # The runbook's own comparison, as an operator would paste it.
    query = re.search(r'^Q="(.+?)"$', RUNBOOK.read_text(), flags=re.M | re.S).group(1)
    compared = databases.psql(TARGET, query)
    assert compared == databases.psql(SOURCE, query)
    assert "monitors owner=status|1" in compared.splitlines()
    assert f"head|{summary['alembic_head']}" in compared.splitlines()

    # The restored database is no longer a target.
    assert restore.main(["--latest", "--prefix", "rehearsal", "--into", target]) == 1


def test_the_schema_restores_as_alembic_built_it(databases, tmp_path) -> None:
    """Columns, defaults, indexes and constraints. From the catalogs, not a
    schema dump: PostgreSQL spells a ``CHECK`` differently once it has been
    dumped and reloaded, so that one is held by name."""
    client, _ = _ship(databases, tmp_path / "backup")
    fetched = restore.fetch(
        client,
        BUCKET,
        restore.latest_key(client, BUCKET, "rehearsal"),
        tmp_path / "fetched",
        runner=subprocess.run,
    )
    restore.restore_into(fetched.path, databases.url(TARGET), run_as=None, runner=subprocess.run)

    def schema(database: str) -> list[str]:
        return [
            databases.psql(database, sql)
            for sql in (
                "SELECT table_name, column_name, data_type, is_nullable, column_default "
                "FROM information_schema.columns WHERE table_schema = 'public' ORDER BY 1, 2",
                "SELECT indexdef FROM pg_indexes WHERE schemaname = 'public' ORDER BY 1",
                "SELECT conrelid::regclass, conname, contype, "
                "CASE WHEN contype <> 'c' THEN pg_get_constraintdef(oid) END "
                "FROM pg_constraint WHERE connamespace = 'public'::regnamespace ORDER BY 2",
            )
        ]

    assert all(schema(SOURCE))
    assert schema(TARGET) == schema(SOURCE)


def test_the_backup_role_reads_one_database_and_writes_nothing(databases) -> None:
    """``createdb`` lets PUBLIC connect to every database, and the role reads
    whatever it can connect to: the script closes the others (spec B13)."""
    assert databases.psql(SOURCE, "SELECT count(*) FROM tenants", user=BACKUP_ROLE) == "1"
    for database, sql, refusal in (
        (SOURCE, "DELETE FROM tenants", "permission denied for table tenants"),
        (SOURCE, "CREATE TABLE public.x (id int)", "permission denied for schema public"),
        ("status_dev", "SELECT 1", "permission denied for database"),
        ("status_test", "SELECT 1", "permission denied for database"),
    ):
        with pytest.raises(AssertionError, match=refusal):
            databases.psql(database, sql, user=BACKUP_ROLE)


def test_the_owner_still_reaches_all_three(databases) -> None:
    """The API, the sweeps and the suite connect as ``status``."""
    for database in (SOURCE, *OTHERS):
        assert databases.psql(database, "SELECT 1", user="status") == "1"


def test_the_role_sql_runs_where_dev_and_test_do_not_exist(databases) -> None:
    """A replacement host, before its first deploy."""
    for name in OTHERS:
        databases.psql("postgres", f"DROP DATABASE {name} WITH (FORCE)")
    databases.psql(SOURCE, script=ROLE_SQL)


def test_the_role_sql_repairs_a_role_changed_by_hand(databases) -> None:
    databases.psql("postgres", f"ALTER ROLE {BACKUP_ROLE} CREATEDB BYPASSRLS PASSWORD 'x'")
    databases.psql("postgres", f"GRANT pg_read_all_data TO {BACKUP_ROLE} WITH INHERIT FALSE")
    databases.psql(SOURCE, script=ROLE_SQL)
    assert (
        databases.psql(
            "postgres",
            "SELECT rolcreatedb, rolbypassrls, rolpassword IS NULL, "
            "pg_has_role(rolname, 'pg_read_all_data', 'USAGE') "
            f"FROM pg_authid WHERE rolname = '{BACKUP_ROLE}'",
        )
        == "f|f|t|t"
    )


def test_a_truncated_dump_is_refused_though_it_still_lists(databases, tmp_path) -> None:
    """The reason for the second read, on a real archive: the table of contents
    precedes the data, so ``pg_restore --list`` passes a dump cut short."""
    databases.psql(
        SOURCE,
        "INSERT INTO tenants (id, name, created_at, updated_at) "
        "SELECT 'X' || g, md5(g::text), now(), now() FROM generate_series(1, 20000) g",
    )
    dump = backup.take_dump(
        databases.url(SOURCE, user=BACKUP_ROLE),
        tmp_path / "backup",
        runner=subprocess.run,
        now=lambda: datetime.now(UTC),
    )
    cut = tmp_path / "cut.dump"
    cut.write_bytes(dump.path.read_bytes()[: dump.size_bytes * 9 // 10])
    listed = subprocess.run(["pg_restore", "--list", str(cut)], capture_output=True, check=False)
    assert listed.returncode == 0, "premise: a truncated archive still lists"
    with pytest.raises(backup.BackupError, match="end of file"):
        backup.verify_dump(cut, runner=subprocess.run)


def test_a_restore_that_fails_partway_changes_nothing(databases, tmp_path) -> None:
    """One transaction. The target already holds ``tenants``, the last table
    the dump creates, so the restore makes the others first and then fails:
    without ``--single-transaction`` they would outlive it."""
    client, _ = _ship(databases, tmp_path / "backup")
    fetched = restore.fetch(
        client,
        BUCKET,
        restore.latest_key(client, BUCKET, "rehearsal"),
        tmp_path / "fetched",
        runner=subprocess.run,
    )
    databases.psql(TARGET, "CREATE TABLE tenants (id int)")
    with pytest.raises(restore.RestoreError, match="tenants"):
        restore.restore_into(
            fetched.path, databases.url(TARGET), run_as=None, runner=subprocess.run
        )
    tables = "SELECT string_agg(tablename, ',') FROM pg_tables WHERE schemaname = 'public'"
    assert databases.psql(TARGET, tables) == "tenants"


def test_a_failed_move_leaves_the_target_empty(databases, tmp_path, monkeypatch) -> None:
    """Spec B2: a restored database with old deadlines never exists."""
    client, _ = _ship(databases, tmp_path / "backup")
    fetched = restore.fetch(
        client,
        BUCKET,
        restore.latest_key(client, BUCKET, "rehearsal"),
        tmp_path / "fetched",
        runner=subprocess.run,
    )
    monkeypatch.setattr(restore, "MOVE_DEADLINES_SQL", "UPDATE public.nope SET x = 1;\n")
    with pytest.raises(restore.RestoreError, match="nope"):
        restore.restore_into(
            fetched.path, databases.url(TARGET), run_as=None, runner=subprocess.run
        )
    restore.assert_empty(databases.url(TARGET), run_as=None, runner=subprocess.run)


def test_a_real_restore_error_never_quotes_a_row(databases, tmp_path) -> None:
    """A real ``COPY`` failure, whose ``CONTEXT:`` quotes the row it stopped at."""
    client, _ = _ship(databases, tmp_path / "backup")
    fetched = restore.fetch(
        client,
        BUCKET,
        restore.latest_key(client, BUCKET, "rehearsal"),
        tmp_path / "fetched",
        runner=subprocess.run,
    )
    seen: list[str] = []

    def refusing(argv, **kwargs):
        if argv[0] == "pg_restore":
            result = subprocess.run(argv, **kwargs)
            script = Path(argv[1].removeprefix("--file="))
            script.write_text(
                script.read_text().replace(
                    "COPY public.monitors ",
                    "ALTER TABLE public.monitors ADD CHECK (name = '');\nCOPY public.monitors ",
                )
            )
            return result
        result = subprocess.run(argv, **kwargs)
        seen.append(result.stderr)
        return result

    with pytest.raises(restore.RestoreError, match="violates check constraint") as caught:
        restore.restore_into(fetched.path, databases.url(TARGET), run_as=None, runner=refusing)
    assert REPORT in seen[0], "premise: PostgreSQL quoted the row"
    assert REPORT not in str(caught.value)


# --- the deadlines (spec B1) ---

#: name → interval, grace, how long before the restore it last checked in,
#: enabled. Every enabled one but ``daily-today`` is overdue as it stands.
CADENCES = {
    "probe": ("120", "480", "20 hours 30 seconds", "true"),
    "hourly": ("3600", "5400", "20 hours 10 minutes", "true"),
    "daily": ("86400", "7200", "30 hours", "true"),
    "daily-today": ("86400", "7200", "5 hours", "true"),
    "weekly": ("604800", "86400", "9 days", "true"),
    "never": ("3600", "60", None, "true"),
    "disabled": ("3600", "60", "40 days", "false"),
}
#: The sweep reads ids as ULIDs, and reports by them.
IDS = {name: f"01J00000000000000000000M{n:02d}" for n, name in enumerate(CADENCES)}
OVERDUE = {"probe", "hourly", "daily", "weekly", "never"}


@pytest.fixture
def overdue(databases, tmp_path) -> tuple[Cluster, FakeClient]:
    """A shipped dump whose monitors last checked in :data:`CADENCES` ago."""
    databases.psql(SOURCE, "DELETE FROM monitors")
    for name, (interval, grace, ago, enabled) in CADENCES.items():
        last = f"now() - interval '{ago}'" if ago else "NULL"
        databases.psql(
            SOURCE,
            "INSERT INTO monitors (id, tenant_id, name, enabled, interval_seconds, "
            "grace_seconds, renotify_seconds, channel_ids, state, last_checkin_at, created_at) "
            f"VALUES ('{IDS[name]}', '{TENANT}', '{name}', {enabled}, {interval}, {grace}, 86400, "
            f"ARRAY['{CHANNELS[0]}'], '{'ok' if ago else 'pending'}', {last}, "
            "now() - interval '60 days')",
        )
    client, _ = _ship(databases, tmp_path / "backup")
    return databases, client


def _restore(cluster: Cluster, client: FakeClient, workdir: Path) -> list[restore.Moved]:
    fetched = restore.fetch(
        client,
        BUCKET,
        restore.latest_key(client, BUCKET, "rehearsal"),
        workdir,
        runner=subprocess.run,
    )
    return restore.restore_into(
        fetched.path, cluster.url(TARGET), run_as=None, runner=subprocess.run
    )


def _seconds_ago(cluster: Cluster) -> dict[str, int | None]:
    rows = cluster.psql(
        TARGET,
        "SELECT json_object_agg(name, round(extract(epoch FROM now() - last_checkin_at))) "
        "FROM monitors",
    )
    return json.loads(rows)


class TestTheDeadlineMove:
    def test_each_keeps_its_place_in_its_schedule(self, overdue, tmp_path) -> None:
        cluster, client = overdue
        moves = {m.name: m for m in _restore(cluster, client, tmp_path / "fetched")}
        ago = _seconds_ago(cluster)
        minute, hour, day = 60, 3600, 86400
        for name, expected in {
            "probe": 30,
            "hourly": 10 * minute,
            "daily": 6 * hour,
            "daily-today": 5 * hour,
            "weekly": 2 * day,
            "never": 0,
            "disabled": 40 * day,
        }.items():
            assert ago[name] == pytest.approx(expected, abs=20), name
        assert moves.keys() == CADENCES.keys() - {"disabled"}
        assert moves["never"].before is None
        assert moves["daily-today"].before == moves["daily-today"].after
        assert moves["daily"].before < moves["daily"].after

    def test_twice_is_the_same_as_once(self, overdue, tmp_path) -> None:
        cluster, client = overdue
        _restore(cluster, client, tmp_path / "fetched")
        before = cluster.psql(TARGET, "SELECT json_agg(m ORDER BY id) FROM monitors m")
        moves = restore.move_deadlines(cluster.url(TARGET), run_as=None, runner=subprocess.run)
        assert len(moves) == len(CADENCES) - 1
        assert cluster.psql(TARGET, "SELECT json_agg(m ORDER BY id) FROM monitors m") == before


class TestTheFirstSweep:
    """The real sweep over the restored database, notifier faked."""

    @staticmethod
    async def _sweep(cluster: Cluster, alerter):
        engine = create_async_engine(cluster.url(TARGET, driver="postgresql+asyncpg"))
        try:
            async with AsyncSession(engine) as session:
                report = await sweep_monitors(session, alerter)
                await session.commit()
                return report
        finally:
            await engine.dispose()

    async def test_pages_for_nobody(self, overdue, tmp_path, alerter, notifier) -> None:
        cluster, client = overdue
        _restore(cluster, client, tmp_path / "fetched")
        report = await self._sweep(cluster, alerter)
        assert report.checked == len(CADENCES) - 1
        assert report.alerted == report.owed == []
        assert notifier.dispatched() == []

    async def test_without_the_move_it_would_page(
        self, overdue, tmp_path, alerter, notifier, monkeypatch
    ) -> None:
        """The same dump, so the test above can fail."""
        cluster, client = overdue
        monkeypatch.setattr(restore, "MOVE_DEADLINES_SQL", "")
        _restore(cluster, client, tmp_path / "fetched")
        report = await self._sweep(cluster, alerter)
        assert set(report.alerted) == {IDS[name] for name in OVERDUE}

    async def test_one_still_silent_after_its_next_turn_does_page(
        self, overdue, tmp_path, alerter, notifier
    ) -> None:
        """Moved, not muted: ``daily`` is due again 18 h on, plus its grace."""
        cluster, client = overdue
        _restore(cluster, client, tmp_path / "fetched")
        engine = create_async_engine(cluster.url(TARGET, driver="postgresql+asyncpg"))
        try:
            async with AsyncSession(engine) as session:
                later = datetime.now(UTC) + timedelta(hours=20, minutes=5)
                report = await sweep_monitors(session, alerter, now=later)
        finally:
            await engine.dispose()
        assert IDS["daily"] in report.alerted
        assert IDS["daily-today"] not in report.alerted
        assert IDS["weekly"] not in report.alerted
