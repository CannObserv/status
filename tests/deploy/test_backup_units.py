"""The nightly backup's units (#220): identity, sandbox, credentials, schedule.

What makes the unit safe to hand the production database: a user of its own
with no capabilities, no secret in its environment, and a run that ends in time
to say it failed.
"""

import re
import subprocess
from pathlib import Path

import pytest

from src.core.backup import (
    BUCKET_ENV,
    DEFAULT_DATABASE,
    GCS_CREDENTIAL,
    KEY_PATH_ENV,
    MONITOR_ID_ENV,
    RUN_DEADLINE_SECONDS,
)
from src.core.self_checkin import CREDENTIAL_NAME, MONITOR_ID_PATTERN, TIMEOUT_SECONDS

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVICE = REPO_ROOT / "deploy" / "status-backup.service"
TIMER = REPO_ROOT / "deploy" / "status-backup.timer"
ROLE_SQL = REPO_ROOT / "scripts" / "setup-backup-role.sql"
DEPLOY_SH = REPO_ROOT / "scripts" / "deploy.sh"

USER = "status_backup"
BUCKET = "co-gcs-status-backup"


def directives(unit: Path) -> list[str]:
    """The lines systemd acts on, with comments and blanks dropped."""
    return [
        line.strip()
        for line in unit.read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def values(unit: Path, key: str, section: str | None = None) -> list[str]:
    """Every value ``key`` is set to, in file order, under ``[section]`` if given."""
    found, current = [], None
    for line in directives(unit):
        if header := re.fullmatch(r"\[(.+)\]", line):
            current = header.group(1)
            continue
        name, _, value = line.partition("=")
        if name.strip() == key and section in (None, current):
            found.append(value.strip())
    return found


def seconds(unit: Path, key: str, section: str) -> int:
    (raw,) = values(unit, key, section)
    return int(raw)


def environment() -> dict[str, str]:
    """The unit's ``Environment=`` lines, by name."""
    return dict(value.split("=", 1) for value in values(SERVICE, "Environment", "Service"))


class TestIdentity:
    def test_runs_as_a_user_of_its_own_that_exists_only_for_the_run(self) -> None:
        """Never ``exedev``, which reads the env files, nor ``postgres``."""
        assert values(SERVICE, "DynamicUser", "Service") == ["yes"]
        assert values(SERVICE, "User", "Service") == [USER]

    def test_the_database_role_is_the_units_user(self) -> None:
        """Peer auth maps the OS user to the role of the same name."""
        assert f"\n\\set backup_role {USER}\n" in ROLE_SQL.read_text()

    def test_holds_no_capabilities(self) -> None:
        assert values(SERVICE, "CapabilityBoundingSet", "Service") == [""]
        assert values(SERVICE, "AmbientCapabilities") == []


class TestSecrets:
    def test_reads_no_env_file(self) -> None:
        """``/etc/status/.env`` holds the database password and the Fernet
        key, and the dump must never travel with the key that opens it."""
        assert values(SERVICE, "EnvironmentFile") == []

    def test_both_keys_arrive_as_credentials(self) -> None:
        assert set(values(SERVICE, "LoadCredential", "Service")) == {
            f"{GCS_CREDENTIAL}:/etc/status/co-status-backup.json",
            f"{CREDENTIAL_NAME}:/etc/cannobserv/disk-gc/checkin.key",
        }
        assert environment()[KEY_PATH_ENV] == f"%d/{GCS_CREDENTIAL}"

    def test_only_the_check_in_key_has_a_fallback(self) -> None:
        """No GCS key is a failed start: there is nowhere to ship to. No
        check-in key costs the check-in, never the backup."""
        assert values(SERVICE, "SetCredential", "Service") == [f"{CREDENTIAL_NAME}:\\n"]

    def test_the_environment_is_exactly_what_the_job_needs(self) -> None:
        """No ``STATUS_ALLOW_PROD_DB``: ``pg_dump`` by name never meets
        ``db_safety``, and the opt-in stays with the units that need it."""
        assert environment().keys() == {
            BUCKET_ENV,
            MONITOR_ID_ENV,
            KEY_PATH_ENV,
            "PYTHONDONTWRITEBYTECODE",
        }

    def test_names_the_bucket(self) -> None:
        assert environment()[BUCKET_ENV] == BUCKET

    def test_names_the_monitor(self) -> None:
        """``co-status-backup`` on co-status. Without its id the backup runs,
        and nothing notices when it stops."""
        assert MONITOR_ID_PATTERN.fullmatch(environment()[MONITOR_ID_ENV]), (
            f"{MONITOR_ID_ENV} is not a monitor id: create co-status-backup on co-status "
            "(docs/RECOVERY.md) and put its id in deploy/status-backup.service"
        )


class TestRun:
    def test_dumps_production_from_the_release(self) -> None:
        assert values(SERVICE, "Type", "Service") == ["oneshot"]
        assert values(SERVICE, "WorkingDirectory", "Service") == ["/srv/status/live"]
        (exec_start,) = values(SERVICE, "ExecStart", "Service")
        assert exec_start.endswith(f"python -m src.core.backup --database {DEFAULT_DATABASE}")

    @pytest.mark.parametrize(
        "line",
        [
            "ProtectSystem=strict",
            "ProtectHome=yes",
            "PrivateTmp=yes",
            "NoNewPrivileges=yes",
            "LockPersonality=yes",
            "RestrictNamespaces=yes",
            "ProtectKernelTunables=yes",
            "ProtectKernelModules=yes",
        ],
    )
    def test_is_confined(self, line) -> None:
        assert line in directives(SERVICE)

    def test_reaches_only_the_socket_and_the_network(self) -> None:
        (families,) = values(SERVICE, "RestrictAddressFamilies", "Service")
        assert set(families.split()) == {"AF_UNIX", "AF_INET", "AF_INET6"}

    def test_waits_for_postgres_and_the_tailnet(self) -> None:
        """A catch-up run at boot must not race the server, and the check-in
        reaches co-status by its tailnet name."""
        (after,) = values(SERVICE, "After", "Unit")
        assert {"postgresql.service", "tailscaled.service"} <= set(after.split())

    def test_its_own_deadline_leaves_time_for_the_alert(self) -> None:
        """Killed by systemd, a run sends nothing."""
        limit = seconds(SERVICE, "TimeoutStartSec", "Service")
        assert RUN_DEADLINE_SECONDS + TIMEOUT_SECONDS + 60 <= limit <= 3600

    def test_never_retries(self) -> None:
        """The next night is the retry; a failure is an alert."""
        assert values(SERVICE, "Restart") == []

    def test_is_capped_so_it_cannot_take_the_api_down(self) -> None:
        """No swap: a oneshot that grows must be what dies. The rule
        against a cap covers the always-on service, not this."""
        assert values(SERVICE, "MemoryMax", "Service") == ["256M"]


class TestTimer:
    def test_nightly_and_catches_up_after_downtime(self) -> None:
        """07:17 clears the disk GC (05:15 and its jitter) and the Wednesday
        patch window (``.skills/patching-hosts``)."""
        assert values(TIMER, "OnCalendar", "Timer") == ["*-*-* 07:17:00 UTC"]
        assert values(TIMER, "RandomizedDelaySec", "Timer") == ["10min"]
        assert values(TIMER, "Persistent", "Timer") == ["true"]
        assert values(TIMER, "Unit", "Timer") == [SERVICE.name]
        assert values(TIMER, "WantedBy", "Install") == ["timers.target"]

    def test_a_deploy_never_enables_it(self) -> None:
        """The first run is by hand, once the bucket, the keys, the role and the
        monitor exist (docs/RECOVERY.md). Enabled by a deploy, it would page."""
        assert not re.search(r"^\s*sudo systemctl enable", DEPLOY_SH.read_text(), flags=re.M)

    def test_systemd_reads_the_schedule_as_written(self) -> None:
        (calendar,) = values(TIMER, "OnCalendar", "Timer")
        try:
            parsed = subprocess.run(
                ["systemd-analyze", "calendar", calendar], capture_output=True, text=True
            )
        except FileNotFoundError:
            pytest.skip("systemd-analyze not available")
        assert parsed.returncode == 0, parsed.stderr
