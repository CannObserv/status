"""One check-in to a co-status monitor, for this host's own jobs (#220).

co-status watches its own nightly backup, as it does its own disk (#68): a
monitor in the ``co-status`` tenant. If co-status itself is down,
healthchecks.io says so (docs/WATCHING.md).

The contract is every consumer's: ``POST /api/v1/monitors/{id}/checkin`` with
``status``, ``variables`` for the monitor's templates and, on an alert,
``metadata.fault``, under an ``X-API-Key``; answered 202. Over HTTP, never the
database: the job that calls this can write to none.

**One attempt, never a loop:** the next run is the retry. A failure raises
:class:`CheckinFailed`, which names co-status's answer and never the key.
"""

import re
from collections.abc import Mapping
from typing import Literal

import httpx2

from src.core.tls import trusted

#: The ``LoadCredential=`` name ``status-backup.service`` gives the
#: ``co-status`` tenant's key.
CREDENTIAL_NAME = "status-checkin-key"
STATUS_URL_ENV = "STATUS_BACKUP_CHECKIN_URL"
DEFAULT_STATUS_URL = "http://status:9000"
#: A ULID: the id lands in a URL path, so nothing else may.
MONITOR_ID_PATTERN = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")
TIMEOUT_SECONDS = 10.0
#: One token of printable ASCII, as co-status mints. Anything else is a bad
#: paste, refused before a header error can quote it.
_KEY = re.compile(r"[\x21-\x7e]+")


class CheckinFailed(Exception):
    """co-status did not take the check-in: its answer, or why there was none."""


def post_checkin(
    base_url: str,
    monitor_id: str,
    key: str,
    status: Literal["ok", "alert"],
    variables: Mapping[str, str],
    *,
    metadata: Mapping[str, str] | None = None,
) -> int:
    """Check in once; return co-status's code (202), or raise :class:`CheckinFailed`."""
    if not _KEY.fullmatch(key):
        raise CheckinFailed(
            f"the {CREDENTIAL_NAME} credential is not one token of printable ASCII; reinstall it"
        )
    body: dict[str, object] = {"status": status, "variables": dict(variables)}
    if metadata:
        body["metadata"] = dict(metadata)
    try:
        response = httpx2.post(
            f"{base_url.rstrip('/')}/api/v1/monitors/{monitor_id}/checkin",
            json=body,
            headers={"X-API-Key": key},
            timeout=TIMEOUT_SECONDS,
            follow_redirects=False,
            verify=trusted(),
        )
    except (httpx2.HTTPError, httpx2.InvalidURL) as exc:
        raise CheckinFailed(f"{type(exc).__name__}: {exc}") from None
    if response.status_code != 202:
        raise CheckinFailed(f"{response.status_code} {_detail(response)}".strip())
    return response.status_code


def _detail(response: httpx2.Response) -> str:
    """co-status's own reason, or nothing for an answer of another shape."""
    try:
        detail = response.json().get("detail", "")
    except (ValueError, AttributeError):
        return ""
    return detail if isinstance(detail, str) else str(detail)
