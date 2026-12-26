"""A throwaway PostgreSQL cluster for the backup's rehearsal (#220).

Its own, not ``TEST_DATABASE_URL``'s, for three reasons:

- The rehearsal creates databases and roles, and this host's test role may do
  neither.
- ``pg_restore`` must not be newer than the server it loads into, and CI's
  runner ships a newer client than its ``postgres:16`` service. Here the
  server and the client come from one directory, whatever the major.
- It runs the real role SQL as a superuser, against nothing that matters.

It listens on a unix socket in a private temporary directory, never TCP, and
needs only the server package's binaries.
"""

import getpass
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

#: Where Debian and Ubuntu put each major's binaries.
DEBIAN_ROOT = Path("/usr/lib/postgresql")
PORT = 5432
TOOLS = ("initdb", "pg_ctl", "psql", "pg_dump", "pg_restore")


def bindir() -> Path | None:
    """The newest installed major's binaries, or None when a tool is missing."""
    installed = sorted(
        (p for p in DEBIAN_ROOT.glob("*/bin") if re.fullmatch(r"\d+", p.parent.name)),
        key=lambda p: int(p.parent.name),
    )
    on_path = shutil.which("initdb")
    candidates = [Path(on_path).parent] if on_path else []
    for directory in [*reversed(installed), *candidates]:
        if all((directory / tool).exists() for tool in TOOLS):
            return directory
    return None


class Cluster:
    """A running cluster whose superuser is the user running the tests."""

    def __init__(self, bin_directory: Path) -> None:
        self.bin = bin_directory
        # Not tmp_path: a socket's path may be 107 bytes at most.
        self.root = Path(tempfile.mkdtemp(prefix="sbk-"))
        self.superuser = getpass.getuser()
        data = self.root / "data"
        try:
            self._run(
                "initdb",
                "--auth=trust",
                "--no-sync",
                "--encoding=UTF8",
                "--locale=C",
                f"--username={self.superuser}",
                f"--pgdata={data}",
            )
            options = (
                f"-c listen_addresses='' -c unix_socket_directories={self.root} -c port={PORT} "
                "-c fsync=off -c shared_buffers=16MB -c max_connections=20"
            )
            self._run(
                "pg_ctl",
                "start",
                "--wait",
                f"--pgdata={data}",
                f"--log={self.root / 'log'}",
                f"--options={options}",
            )
        except BaseException:
            shutil.rmtree(self.root, ignore_errors=True)
            raise

    def _run(self, tool: str, *args: str, **kwargs) -> subprocess.CompletedProcess:
        result = subprocess.run(
            [str(self.bin / tool), *args],
            stdin=kwargs.pop("stdin", subprocess.DEVNULL),
            stdout=subprocess.PIPE if tool != "pg_ctl" else subprocess.DEVNULL,
            stderr=subprocess.PIPE if tool != "pg_ctl" else subprocess.DEVNULL,
            text=True,
            timeout=120,
            check=False,
        )
        assert result.returncode == 0, f"{tool} exited {result.returncode}: {result.stderr}"
        return result

    @property
    def major(self) -> int:
        """The server's major, as the server says it."""
        return int(self.psql("postgres", "SHOW server_version_num")) // 10000

    def url(self, database: str, *, user: str | None = None, driver: str = "postgresql") -> str:
        """A URL to ``database`` over the socket: libpq's, or SQLAlchemy's."""
        return f"{driver}://{user or self.superuser}@/{database}?host={self.root}&port={PORT}"

    def psql(
        self,
        database: str,
        sql: str | None = None,
        *,
        script: Path | None = None,
        user: str | None = None,
    ) -> str:
        """Run one statement, or a script on stdin as the runbook does."""
        args = ["--no-psqlrc", "--quiet", "--tuples-only", "--no-align", "-v", "ON_ERROR_STOP=1"]
        args.append(f"--dbname={self.url(database, user=user)}")
        if script is not None:
            with script.open("rb") as handle:
                return self._run("psql", *args, stdin=handle).stdout.strip()
        return self._run("psql", *args, f"--command={sql}").stdout.strip()

    def close(self) -> None:
        """Stop the server and remove everything it wrote."""
        subprocess.run(
            [
                str(self.bin / "pg_ctl"),
                "stop",
                "--mode=immediate",
                f"--pgdata={self.root / 'data'}",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=60,
        )
        shutil.rmtree(self.root, ignore_errors=True)


def on_ci() -> bool:
    """GitHub Actions sets ``CI=true``; there a missing binary is a failure."""
    return bool(os.environ.get("CI"))
