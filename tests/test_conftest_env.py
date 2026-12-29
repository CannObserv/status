"""The test harness must pin DATABASE_URL at the test database, and the audit
channel away from the journal.

A pytest run in a shell that sourced /etc/status/.env would otherwise leave
DATABASE_URL pointing at production for any code that reads it directly
(issue notifier#22, finding 2; archiver hit this as CannObserv/archiver#157).
"""

import importlib
import os
import secrets
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from src.core import db_safety
from src.core.logging import AUDIT_SOCKET_ENV, get_audit_logger

REPO = Path(__file__).resolve().parents[1]

#: Runs pytest on its arguments, collecting only, then says where the audit
#: channel was opened and where the harness pointed it. Collecting mints
#: nothing, so a regression fails here without writing to the journal.
COLLECT_AND_REPORT = """
import logging.handlers, os, sys
import pytest
from src.core.logging import AUDIT_SOCKET_ENV, get_audit_logger

class Report:
    def pytest_collection_finish(self):
        opened = [
            h.address
            for h in get_audit_logger().handlers
            if isinstance(h, logging.handlers.SysLogHandler)
        ]
        print("\\nopened", opened)
        print("wanted", [os.environ[AUDIT_SOCKET_ENV]])

sys.exit(pytest.main(["--no-cov", "--collect-only", "-q", *sys.argv[1:]], plugins=[Report()]))
"""


def _pytest(*argv: str, cwd: Path = REPO, **env: str) -> subprocess.CompletedProcess:
    """Run pytest as a shell would: without the sink this suite already set,
    which the inner run would otherwise inherit, hiding the leak (#236)."""
    outer = {k: v for k, v in os.environ.items() if k != AUDIT_SOCKET_ENV}
    return subprocess.run(
        [sys.executable, "-c", COLLECT_AND_REPORT, *argv],
        cwd=cwd,
        env={**outer, "PYTHONPATH": str(REPO), **env},
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_conftest_pins_database_url_to_the_test_database():
    assert os.environ["DATABASE_URL"] == os.environ["TEST_DATABASE_URL"]


def test_pinned_database_url_passes_the_production_guard():
    db_safety.assert_safe_database_url(os.environ["DATABASE_URL"])


class TestTheSuiteNeverWritesToTheJournal:
    """notifier#84. `journalctl -t status-keys` is the answer to which production key
    was minted, revoked, or destroyed, and a test mint's text is
    indistinguishable from a real one's there: `environment: production`, an
    `csk_` prefix, a tenant_id that only a database lookup reveals as fake.
    Only journald's own `_COMM` tells them apart (docs/TESTING.md). 170 had
    landed before anyone noticed.

    The leak was `src.api.main`, which opens the audit channel at import — on
    `/dev/log`, for the life of the pytest process — so every in-process mint
    after the first test that imported the app reached the real journal.
    """

    def test_conftest_points_the_channel_at_the_suite_sink(self, suite_audit_sink):
        assert os.environ[AUDIT_SOCKET_ENV] == suite_audit_sink.path

    def test_an_in_process_record_after_the_app_import_reaches_the_sink(self, suite_audit_sink):
        """The exact path that leaked: import the app, then emit on the channel
        in-process, as `mint()` does."""
        importlib.import_module("src.api.main")
        marker = secrets.token_hex(8)

        get_audit_logger().info("api key minted", extra={"key_id": marker})

        assert suite_audit_sink.wait_for(marker)["key_id"] == marker

    def test_a_subprocess_inherits_the_sink(self, suite_audit_sink):
        """A script run with the suite's environment and no `audit_socket` of
        its own — the other path the issue names — lands in the sink too."""
        marker = secrets.token_hex(8)
        done = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys\n"
                "import src.api.main\n"
                "from src.core.logging import get_audit_logger\n"
                "get_audit_logger().info('api key minted', extra={'key_id': sys.argv[1]})\n",
                marker,
            ],
            cwd=REPO,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert done.returncode == 0, done.stderr

        assert suite_audit_sink.wait_for(marker)["key_id"] == marker

    def test_the_sink_never_blocks_a_sender(self, suite_audit_sink):
        """An unread datagram socket blocks its sender within a few dozen
        records, which here would be a suite hung inside `SysLogHandler`."""
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:
            sender.settimeout(5)
            sender.connect(suite_audit_sink.path)
            for n in range(1000):
                sender.send(f'<14>status-keys: {{"n": {n}}}'.encode())

    @pytest.mark.parametrize(
        ("argv", "cwd"),
        [
            (["tests/api/test_health.py"], REPO),
            (["tests/test_conftest_env.py", "tests/api/test_health.py"], REPO),
            ([], REPO / "tests" / "api"),
        ],
        ids=["a file", "a file after another", "no argument, from inside"],
    )
    def test_pointing_pytest_at_the_api_tests_opens_the_sink(self, argv, cwd):
        """#236. pytest imports the conftests on the way to a path argument
        before any `pytest_configure` runs, and `tests/api/conftest.py`
        imports the app, which opens the channel for good."""
        done = _pytest(*argv, cwd=cwd)
        assert done.returncode == 0, done.stdout + done.stderr

        report = dict(
            line.split(" ", 1)
            for line in done.stdout.splitlines()
            if line.startswith(("opened ", "wanted "))
        )
        assert report["opened"] == report["wanted"]

    def test_a_usage_error_leaves_no_sink_behind(self):
        """pytest imports the conftest, then exits without `pytest_configure`
        or `pytest_unconfigure`, so neither hook can be what closes the sink.

        Not `tmp_path`: under a deep `--basetemp` the sink's socket would pass
        the ~107 characters an `AF_UNIX` path may have, and fail to bind."""
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            done = _pytest("--no-such-option", "tests", TMPDIR=tmp)
            assert done.returncode == pytest.ExitCode.USAGE_ERROR, done.stdout + done.stderr
            # A conftest that fails to import exits the same way, with no sink to leave.
            assert "unrecognized arguments: --no-such-option" in done.stderr

            assert os.listdir(tmp) == []
