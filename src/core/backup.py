"""Ship co-status's database to a bucket, nightly (#220).

Ported from CannObserv/notifier's ``src/core/backup.py`` (notifier#245). Run by
``status-backup.timer``; the runbook is docs/RECOVERY.md. The rules:

- **It holds no database credential and no privilege.** ``pg_dump`` and
  ``psql`` connect as the unit's own dynamic user, ``status_backup``, by peer
  auth, to the role of the same name, which can read and do nothing else
  (``scripts/setup-backup-role.sql``). So nothing here meets ``db_safety``,
  and the unit needs no ``STATUS_ALLOW_PROD_DB``. Tests pass a DSN instead.
- **It verifies before it ships.** ``pg_restore --list`` must find a data
  section for every one of our tables, so a readable dump of the wrong
  database is refused. Then every data block is read through, since a
  truncated archive still lists.
- **It never queues behind a migration:** ``--lock-wait-timeout`` fails the
  dump instead, and the next night is the retry.
- **It creates, and never overwrites or deletes.** ``if_generation_match=0``
  here, no ``delete`` in the service account's roles, and retention is the
  bucket's lifecycle rule. The object is named by the dump's start time.
- **It logs no row content.** See :func:`tail`.
- **Failure is loud, and so is silence.** A failed run is a failed unit and an
  ``alert`` to this same co-status, a shipped one an ``ok``, and the monitor
  alarms when neither arrives. The dump decides the exit code, never the
  check-in: the API being down must not fail a good backup.

HTTPS to GCS goes through ``requests``, which trusts certifi's roots as
``src/core/tls.py`` does (``tests/ci/test_trust_store.py``).
"""

import argparse
import hashlib
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qs, urlsplit

from google.api_core.exceptions import NotFound, PreconditionFailed
from google.cloud import storage

from src.core.credentials import read_credential
from src.core.logging import configure_logging, get_logger
from src.core.self_checkin import (
    CREDENTIAL_NAME,
    DEFAULT_STATUS_URL,
    MONITOR_ID_PATTERN,
    STATUS_URL_ENV,
    post_checkin,
)

# Literal rather than __name__: the timer runs this module via ``python -m``.
logger = get_logger("src.core.backup")

BUCKET_ENV = "STATUS_BACKUP_BUCKET"
PREFIX_ENV = "STATUS_BACKUP_PREFIX"
#: co-status's ``co-status-backup`` monitor; set by the unit.
MONITOR_ID_ENV = "STATUS_BACKUP_MONITOR_ID"
#: Where the GCS SDK finds its key. The unit sets it to its credential copy.
KEY_PATH_ENV = "GOOGLE_APPLICATION_CREDENTIALS"
CREDENTIALS_DIRECTORY_ENV = "CREDENTIALS_DIRECTORY"
#: The ``LoadCredential=`` name ``status-backup.service`` gives the GCS key.
GCS_CREDENTIAL = "gcs"
DEFAULT_DATABASE = "status"
OBJECT_SUFFIX = ".dump"
# Basic-format ISO 8601, UTC. Sorts as it reads, and no ':' for a shell to trip on.
KEY_TIME_FORMAT = "%Y%m%dT%H%M%SZ"
CONTENT_TYPE = "application/octet-stream"

#: Every table the database holds. A dump lacking one is not a whole backup;
#: the test holds this to the models.
REQUIRED_TABLES = (
    "public.alembic_version",
    "public.api_keys",
    "public.monitor_events",
    "public.monitors",
    "public.tenants",
)

# Bounds on the slow calls. The database was 9 MB when this was written
# (2026-12-26): generous for that, and short enough that a wedged call is a
# failed unit rather than a hang.
PG_DUMP_TIMEOUT_SECONDS = 1800
QUERY_TIMEOUT_SECONDS = 60
UPLOAD_TIMEOUT_SECONDS = 600.0
LIST_TIMEOUT_SECONDS = 30.0
#: How long the dump waits for a table lock before it gives up.
LOCK_WAIT_TIMEOUT = "30s"
#: One wall-clock bound on the whole run, under the unit's TimeoutStartSec=3600.
#: The bounds above add up past it, and the GCS SDK retries inside them. Killed
#: by systemd, a run sends nothing; firing first leaves the alert 300 s.
RUN_DEADLINE_SECONDS = 3300

_HEADER_RE = re.compile(r"^;\s+(Dumped from database version|Dumped by pg_dump version): (.+)$")
_ENTRIES_RE = re.compile(r"^;\s+TOC Entries: (\d+)$")
_TABLE_DATA_RE = re.compile(r"^\d+; \d+ \d+ TABLE DATA (\S+) (\S+) ")
#: Where a command's error ends: at the fields that quote column values, or at
#: the statement, which ``psql`` quotes a line of and ``pg_restore`` repeats.
_AFTER_ERROR_RE = re.compile(r"^\s*(?:DETAIL|CONTEXT|LINE \d+|Command was):", re.MULTILINE)

Runner = Callable[..., subprocess.CompletedProcess]


class BackupError(Exception):
    """Anything that means the dump was not shipped."""


@dataclass(frozen=True)
class Toc:
    """What ``pg_restore --list`` says about an archive."""

    server_version: str | None = None
    pg_dump_version: str | None = None
    entries: int | None = None
    tables_with_data: frozenset[str] = field(default_factory=frozenset)


@dataclass(frozen=True)
class Dump:
    """A verified dump on local disk, and what it says about itself."""

    path: Path
    size_bytes: int
    sha256: str
    dumped_at: datetime
    alembic_head: str | None
    toc: Toc


# --- pure ---


def parse_toc(text: str) -> Toc:
    """The header fields and the tables with a data section."""
    versions: dict[str, str] = {}
    entries: int | None = None
    tables: set[str] = set()
    for line in text.splitlines():
        if match := _HEADER_RE.match(line):
            versions[match.group(1)] = match.group(2).strip()
        elif match := _ENTRIES_RE.match(line):
            entries = int(match.group(1))
        elif match := _TABLE_DATA_RE.match(line):
            tables.add(f"{match.group(1)}.{match.group(2)}")
    return Toc(
        server_version=versions.get("Dumped from database version"),
        pg_dump_version=versions.get("Dumped by pg_dump version"),
        entries=entries,
        tables_with_data=frozenset(tables),
    )


def object_key(prefix: str, dumped_at: datetime) -> str:
    """``<prefix>/<UTC basic ISO 8601>.dump``."""
    stamp = dumped_at.astimezone(UTC).strftime(KEY_TIME_FORMAT)
    return f"{prefix.strip('/')}/{stamp}{OBJECT_SUFFIX}"


def iso(at: datetime) -> str:
    """ISO 8601, UTC, second precision, ``Z``."""
    return at.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def misplaced_key(environ: Mapping[str, str]) -> str | None:
    """Why the GCS key path is not this run's credential copy; None when it is.

    Under the unit the path is ``%d/gcs``, the private copy systemd made. Any
    other value (a drop-in, an ``EnvironmentFile=`` someone adds) aims the job
    at the root-only original, and the SDK's "Permission denied" reads as a
    reason to loosen that file's mode. Outside a unit there is no copy to
    compare with.
    """
    directory = environ.get(CREDENTIALS_DIRECTORY_ENV, "").strip()
    if not directory:
        return None
    key = environ.get(KEY_PATH_ENV, "").strip()
    if key and Path(key).is_relative_to(directory):
        return None
    return (
        f"{KEY_PATH_ENV} is {key!r}, not this run's credential copy under {directory}: "
        f"only the unit's own Environment={KEY_PATH_ENV}=%d/{GCS_CREDENTIAL} may set it"
    )


def password_in(database: str) -> bool:
    """Whether a ``--database``/``--into`` value carries a password.

    Every spelling libpq takes: a URL's ``user:password@`` or ``?password=``,
    or a conninfo ``password=``. It would ride the argv of ``pg_dump``, ``psql``
    and ``pg_restore``, which every local user can read.
    """
    if "://" in database:
        try:
            parts = urlsplit(database)
            return bool(parts.password) or "password" in parse_qs(parts.query)
        except ValueError:
            return True  # unparseable: fail closed
    return re.search(r"(^|\s)password\s*=", database) is not None


def sha256_file(path: Path) -> str:
    """Hex sha256 of a file."""
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def tail(text: str | bytes | None) -> str:
    """A failed command's last three lines of stderr, on one line, without rows.

    PostgreSQL's ``DETAIL:`` and ``CONTEXT:`` fields quote column values, and
    this text reaches the journal and co-status. A value can span lines, so
    everything from the first such field on is dropped. So is everything from
    ``Command was:``, whose many lines would push the error out of the three.
    """
    if isinstance(text, bytes):
        text = text.decode(errors="replace")
    said = _AFTER_ERROR_RE.split(text or "", maxsplit=1)[0]
    return " | ".join(said.strip().splitlines()[-3:])


# --- effects on the database and the file ---


def read_alembic_head(database: str, *, runner: Runner) -> str | None:
    """The schema version, recorded so a restore can be checked against it."""
    argv = [
        "psql",
        "--no-password",
        "--no-psqlrc",
        "--quiet",
        "--tuples-only",
        "--no-align",
        f"--dbname={database}",
        "--command=SELECT version_num FROM public.alembic_version",
    ]
    result = runner(
        argv, capture_output=True, text=True, check=False, timeout=QUERY_TIMEOUT_SECONDS
    )
    if result.returncode != 0:
        raise BackupError(f"psql could not read alembic_version: {tail(result.stderr)}")
    return result.stdout.strip() or None


def run_pg_dump(database: str, out: Path, *, runner: Runner) -> None:
    """Custom format to ``out``, through an fd this process opened."""
    argv = [
        "pg_dump",
        "--format=custom",
        "--no-password",
        f"--lock-wait-timeout={LOCK_WAIT_TIMEOUT}",
        f"--dbname={database}",
    ]
    with out.open("wb") as handle:
        result = runner(
            argv,
            stdout=handle,
            stderr=subprocess.PIPE,
            check=False,
            timeout=PG_DUMP_TIMEOUT_SECONDS,
        )
    if result.returncode != 0:
        raise BackupError(f"pg_dump exited {result.returncode}: {tail(result.stderr)}")


def verify_dump(path: Path, *, runner: Runner, required: Collection[str] = REQUIRED_TABLES) -> Toc:
    """Refuse an archive ``pg_restore`` cannot read, or one without ``required``.

    Two reads. ``--list`` reads the header and the table of contents, which
    says whose database it is. Custom format writes that before the data, so a
    truncated archive lists cleanly: the second read, ``--file=/dev/null``,
    decompresses every data block to the end.
    """
    listed = runner(
        ["pg_restore", "--list", str(path)],
        capture_output=True,
        text=True,
        check=False,
        timeout=QUERY_TIMEOUT_SECONDS,
    )
    if listed.returncode != 0:
        raise BackupError(f"pg_restore --list rejected {path.name}: {tail(listed.stderr)}")
    toc = parse_toc(listed.stdout)
    missing = [table for table in required if table not in toc.tables_with_data]
    if missing:
        raise BackupError(f"the dump has no data for {', '.join(missing)}; refusing it")
    full = runner(
        ["pg_restore", "--file=/dev/null", str(path)],
        capture_output=True,
        text=True,
        check=False,
        timeout=PG_DUMP_TIMEOUT_SECONDS,
    )
    if full.returncode != 0:
        raise BackupError(f"pg_restore could not read {path.name} through: {tail(full.stderr)}")
    return toc


def take_dump(
    database: str,
    workdir: Path,
    *,
    runner: Runner,
    now: Callable[[], datetime],
) -> Dump:
    """Dump, verify, describe. The start time names it: ``pg_dump`` takes its
    snapshot as it begins."""
    dumped_at = now().astimezone(UTC).replace(microsecond=0)
    alembic_head = read_alembic_head(database, runner=runner)
    workdir.mkdir(parents=True, exist_ok=True)
    path = workdir / "status.dump"
    run_pg_dump(database, path, runner=runner)
    toc = verify_dump(path, runner=runner)
    return Dump(
        path=path,
        size_bytes=path.stat().st_size,
        sha256=sha256_file(path),
        dumped_at=dumped_at,
        alembic_head=alembic_head,
        toc=toc,
    )


# --- effects on the bucket ---


def preflight(client: storage.Client, bucket: str, prefix: str) -> None:
    """Prove the bucket is there and listable by this identity.

    A one-object listing, not ``exists()``: the SDK swallows a missing bucket's
    404 there and returns ``False``. The listing is lazy, so it is advanced.
    """
    listing = client.list_blobs(
        bucket, max_results=1, prefix=f"{prefix.strip('/')}/", timeout=LIST_TIMEOUT_SECONDS
    )
    try:
        next(iter(listing), None)
    except NotFound as e:
        raise BackupError(f"bucket {bucket!r} not found, or not listable: {e}") from e


def upload(client: storage.Client, bucket: str, key: str, dump: Dump, *, host: str) -> str:
    """Create the object; ``unchanged`` only if this very dump is already there."""
    blob = client.bucket(bucket).blob(key)
    blob.metadata = {
        "dumped_at": iso(dump.dumped_at),
        "sha256": dump.sha256,
        "size_bytes": str(dump.size_bytes),
        "alembic_head": dump.alembic_head or "",
        "server_version": dump.toc.server_version or "",
        "pg_dump_version": dump.toc.pg_dump_version or "",
        "toc_entries": "" if dump.toc.entries is None else str(dump.toc.entries),
        "source_host": host,
    }
    try:
        blob.upload_from_filename(
            str(dump.path),
            content_type=CONTENT_TYPE,
            if_generation_match=0,
            timeout=UPLOAD_TIMEOUT_SECONDS,
        )
    except PreconditionFailed:
        # The SDK can retry a create that landed, and meet its own object.
        existing = client.bucket(bucket).get_blob(key, timeout=LIST_TIMEOUT_SECONDS)
        if existing is None:
            raise BackupError(f"{key} already exists, and could not be read back") from None
        if (existing.metadata or {}).get("sha256") == dump.sha256:
            return "unchanged"
        raise BackupError(f"{key} already exists with different contents") from None
    return "uploaded"


# --- the check-in ---


def checkin(
    status: Literal["ok", "alert"],
    variables: Mapping[str, object],
    *,
    fault: str | None = None,
    environ: Mapping[str, str],
) -> bool:
    """One check-in to ``co-status-backup``; True when co-status took it.

    **Never raises.** Whatever goes wrong here is logged: a shipped dump stays
    a successful unit, a failed one stays failed, and a check-in that never
    lands is what the monitor exists to notice. No monitor id is a warning,
    not an error: a hand run without one still backs up.
    """
    monitor_id = environ.get(MONITOR_ID_ENV, "").strip()
    if not monitor_id:
        logger.warning(
            "No %s: no check-in sent, and a backup that stops will not be noticed",
            MONITOR_ID_ENV,
        )
        return False
    if not MONITOR_ID_PATTERN.fullmatch(monitor_id):
        logger.error("Check-in not sent: %s is not a ULID", MONITOR_ID_ENV)
        return False
    key = read_credential(CREDENTIAL_NAME, environ)
    if not key:
        logger.error("Check-in not sent: no %s credential", CREDENTIAL_NAME)
        return False
    try:
        post_checkin(
            environ.get(STATUS_URL_ENV) or DEFAULT_STATUS_URL,
            monitor_id,
            key,
            status,
            {name: "" if value is None else str(value) for name, value in variables.items()},
            metadata={"fault": fault} if fault else None,
        )
    except Exception as e:  # CheckinFailed, or anything else: see above
        logger.error("Check-in %s failed: %s", status, f"{type(e).__name__}: {e}")
        return False
    return True


# --- orchestration ---


def run_backup(
    *,
    database: str,
    bucket: str,
    prefix: str,
    client: storage.Client,
    workdir: Path,
    runner: Runner | None = None,
    host: str | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> dict:
    """One run: preflight, dump, verify, create. Returns the summary it logged.

    The bucket is checked first: a misspelled one should fail before it costs a
    ``pg_dump`` of production. ``runner`` defaults to ``subprocess.run`` looked
    up at call time, so a test that replaces it never reaches the real binaries.

    Raises ``BackupError`` for any failure, whatever its type: a revoked key
    surfaces from google.auth as a ``RefreshError``, not a ``GoogleAPICallError``.
    """
    host = host or socket.gethostname()
    runner = runner if runner is not None else subprocess.run
    try:
        preflight(client, bucket, prefix)
        dump = take_dump(database, workdir, runner=runner, now=now)
        key = object_key(prefix, dump.dumped_at)
        outcome = upload(client, bucket, key, dump, host=host)
    except Exception as e:
        error = str(e) if isinstance(e, BackupError) else f"{type(e).__name__}: {e}"
        logger.error("Backup failed: %s", error, extra={"bucket": bucket})
        raise BackupError(error) from e
    summary = {
        "outcome": outcome,
        "object": f"gs://{bucket}/{key}",
        "dumped_at": iso(dump.dumped_at),
        "size_bytes": dump.size_bytes,
        "sha256": dump.sha256,
        "alembic_head": dump.alembic_head,
        "source_host": host,
    }
    # The patching knob's object= pattern reads this line: keep its wording.
    logger.info("backup %s: %s", outcome, summary["object"], extra=summary)
    return summary


def main(argv: list[str] | None = None, *, environ: Mapping[str, str] = os.environ) -> int:
    """Timer entrypoint. Exit 0 only when the dump is in the bucket, 1 when it
    is not, 2 for invalid settings. The check-in never changes the code, except
    under ``--test-alert``, whose only purpose is the check-in."""
    parser = argparse.ArgumentParser(description="co-status database dump to GCS (#220)")
    parser.add_argument("--database", default=DEFAULT_DATABASE, help="name, or a DSN in tests")
    parser.add_argument(
        "--test-alert", action="store_true", help="send one test alert; dump nothing"
    )
    args = parser.parse_args(argv)

    configure_logging()
    host = socket.gethostname()

    if password_in(args.database):
        # A hand-run mistake, not a night's failure: no check-in, and never the value.
        logger.error("--database carries a password, which argv would expose; use peer auth")
        return 2

    if args.test_alert:
        variables = {
            "source_host": host,
            "outcome": "test",
            "error": "a test alert from co-status's backup, sent by hand; no dump was taken",
        }
        return 0 if checkin("alert", variables, fault="test", environ=environ) else 1

    def fail(code: int, error: str, fault: str) -> int:
        # Every alert carries all three: the monitor's templates render
        # strictly, so a missing one is a 422 that records nothing.
        variables = {"source_host": host, "outcome": "failed", "error": error}
        checkin("alert", variables, fault=fault, environ=environ)
        return code

    bucket = environ.get(BUCKET_ENV)
    if not bucket:
        # No default bucket: guessing one is how bytes land where nobody reads.
        logger.error("%s not set: nowhere to ship the dump", BUCKET_ENV)
        return fail(2, f"{BUCKET_ENV} not set", "misconfigured")
    # This host's name by default: a replacement host's own dumps never join
    # the timeline of the host it replaced.
    prefix = environ.get(PREFIX_ENV) or host
    if misplaced := misplaced_key(environ):
        logger.error("%s; not starting", misplaced)
        return fail(2, misplaced, "misconfigured")

    outcome = _attempt(database=args.database, bucket=bucket, prefix=prefix, host=host)
    # Outside the deadline: the check-in has the time it left.
    if isinstance(outcome, str):
        return fail(1, outcome, "failed")
    checkin("ok", outcome, environ=environ)
    return 0


def _attempt(*, database: str, bucket: str, prefix: str, host: str) -> dict | str:
    """One bounded attempt: the run's summary, or why there is none.

    The client is built first, so a missing or unreadable key fails before the
    dump. Nothing escapes: an error between the steps, such as no disk space
    for the working directory, must still become an alert.
    """
    try:
        with tempfile.TemporaryDirectory(prefix="status-backup-") as work, _deadline():
            return run_backup(
                database=database,
                bucket=bucket,
                prefix=prefix,
                client=storage.Client(),
                workdir=Path(work),
                host=host,
            )
    except BackupError as e:
        return str(e)  # run_backup logged it, or the deadline fired outside it
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        logger.error("Backup failed: %s", error, extra={"bucket": bucket})
        return error


@contextmanager
def _deadline() -> Iterator[None]:
    """Raise ``BackupError`` in the main thread once ``RUN_DEADLINE_SECONDS``
    pass. ``subprocess.run`` kills its child on the way out; the handler and
    the alarm are restored on exit, so the check-in after it is not bounded."""

    def expired(signum: int, frame: object) -> None:
        raise BackupError(f"the run passed its {RUN_DEADLINE_SECONDS} s deadline")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.alarm(RUN_DEADLINE_SECONDS)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


if __name__ == "__main__":
    sys.exit(main())
