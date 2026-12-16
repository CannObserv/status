"""The one module that talks to notifier (spec § ``alerting.py``, D5).

co-status originates alerts and delivers none itself: every one goes to
notifier's ``POST /api/v1/dispatch`` as an ordinary tenant, through the
``notifier-client`` SDK. Nothing above this module knows about HTTP.

What callers need from it is one fact — **did notifier accept the alert?** —
because the sweep's owed-alert rule turns on it (``last_alert_at`` is set only
on acceptance). So every way of not getting a dispatch record raises one
family, :class:`AlertNotAccepted`, and a record comes back as a
:class:`Delivery` whatever its delivery ``status``: a 202 says notifier took
the alert, not that it reached anyone (notifier#70). One it took and did not
deliver can be redelivered (:meth:`Alerter.redeliver`, #10) until notifier
caps it.
"""

import asyncio
import os
from collections.abc import Awaitable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx2
from notifier_client import (
    MalformedResponse,
    NotifierClient,
    NotifierError,
    RateLimited,
    ServerError,
)
from notifier_client.types import DispatchOut

from src.core.credentials import read_credential
from src.core.db_safety import database_name, environment_label
from src.core.logging import get_logger
from src.core.models.monitor import Monitor
from src.core.monitors import _as_utc, deadline_for, redelivery_due
from src.core.utils import format_utc_iso

logger = get_logger(__name__)

#: Where each co-status environment sends its alerts. Derived from co-status's
#: own environment, never configured: a destination that cannot be named
#: cannot be typo'd — broker#3's reasoning for its check-in URL. A co-status
#: pointed at the wrong notifier inverts the way a consumer does, and
#: :meth:`Alerter.check_endpoint` is the second line against it.
NOTIFIER_URLS = {
    "production": "http://notifier:9000",
    "development": "http://notifier:9001",
}

#: notifier's delivery ``status`` for a dispatch that reached every channel;
#: ``partial`` and ``failed`` are the others.
DELIVERED = "succeeded"

#: co-status's own ``dispatch_status``, beside notifier's three: a check-in's
#: notice was owed and notifier never took it, so there is no dispatch (#19).
NOT_ACCEPTED = "not_accepted"

#: The ``LoadCredential=`` name both units use (spec D13).
CREDENTIAL_NAME = "notifier-key"

#: Every notifier call made while answering a check-in shares this budget.
#: broker and watcher give a check-in 10 seconds; answering later makes them
#: retry, and a report goes out twice.
REQUEST_BUDGET_SECONDS = 8.0


class AlertNotAccepted(Exception):
    """notifier did not return a dispatch record for this alert."""


class NotifierUnavailable(AlertNotAccepted):
    """notifier gave no answer co-status can use.

    A network failure, a 5xx/429 after the SDK's retries, or a 2xx the SDK
    could not read (#165). After a 5xx or an unreadable 2xx the alert may
    have landed anyway; a keyed resend dedups. From a probe (``/health``,
    preview, channels), any answer it cannot use, a redirect included.
    """


class RedeliveryTimedOut(NotifierUnavailable):
    """``redeliver()`` sent its request and notifier did not answer in time.

    notifier still runs it to commit: a client giving up cancels nothing
    there. So an attempt was most likely spent against its per-channel cap,
    and the sweep counts it as one (#179). A read timeout only: a connect,
    pool or write timeout reached nothing.
    """


class AlertRejected(AlertNotAccepted):
    """notifier refused the request: a 4xx other than unknown channels, or a
    3xx, which is not a dispatch and no sign that one landed (#165)."""

    def __init__(self, message: str, status_code: int | None) -> None:
        super().__init__(message)
        self.status_code = status_code


class RedeliveryCapped(AlertRejected):
    """notifier's 409: every failed channel of the dispatch used its attempts.

    Terminal for that dispatch (#10). Fixing a channel afterwards does not
    reopen it; only a new alert, under a new key, reaches it again.
    """

    def __init__(self, message: str, channel_ids: tuple[str, ...]) -> None:
        super().__init__(message, 409)
        self.channel_ids = channel_ids


class NoDeliverableChannel(AlertNotAccepted):
    """No channel id left that notifier recognises — or none configured."""


class BudgetExceeded(AlertNotAccepted):
    """The request-path budget ran out before notifier answered."""


class EndpointMismatch(RuntimeError):
    """The notifier on the other end serves a different environment."""


class TemplateRejected(Exception):
    """notifier's preview could not render a consumer's templates."""

    def __init__(self, section: str | None, message: str) -> None:
        super().__init__(f"{section}: {message}")
        self.section = section
        self.message = message


@dataclass(frozen=True)
class Delivery:
    """A dispatch notifier accepted, and any channel ids it no longer has."""

    dispatch: DispatchOut
    dropped_channel_ids: tuple[str, ...] = ()

    @property
    def dispatch_id(self) -> str:
        return str(self.dispatch.id)

    @property
    def status(self) -> str:
        return str(self.dispatch.status)

    @property
    def latest_attempt(self) -> tuple[int, datetime] | None:
        """The highest attempt number, and when the newest attempt started.

        What the sweep spaces the next redelivery from (#10). ``None`` when
        notifier listed no attempts.
        """
        attempts = self.dispatch.attempts
        if not attempts:
            return None
        return max(a.attempt for a in attempts), max(a.started_at for a in attempts)

    def redeliver_at(self, now: datetime) -> datetime | None:
        """When the sweep should redeliver this dispatch, or ``None`` once delivered.

        Spaced by ``REDELIVERY_DELAYS`` from notifier's newest attempt, or
        from *now* as attempt 1 when it listed none. One rule for a missing
        alert (#10) and a check-in notice (#175).
        """
        if self.status == DELIVERED:
            return None
        attempt, started_at = self.latest_attempt or (1, now)
        return redelivery_due(attempt, started_at)


def read_notifier_key(environ: Mapping[str, str] = os.environ) -> str:
    """The notifier API key from the systemd credential, or ``""``.

    Never from an environment variable (D13). Outside the unit there is no
    ``$CREDENTIALS_DIRECTORY``, and that is an alerter that cannot alert —
    the caller logs it — not a crash.
    """
    return read_credential(CREDENTIAL_NAME, environ)


def missing_key(monitor: Monitor, now: datetime) -> str:
    """The idempotency key for a missing alert, or its renotify.

    Deterministic, so a sweep that dies after sending and before committing
    sends the same key next pass and notifier hands back the record it
    already has. ``n`` counts whole ``renotify_seconds`` periods since the
    deadline: 0 for the first alert, and one new key per renotify period.
    """
    deadline = deadline_for(monitor)
    n = 0
    if monitor.renotify_seconds:
        elapsed = max((now - deadline).total_seconds(), 0)
        n = int(elapsed // monitor.renotify_seconds)
    return f"{monitor.id}:missing:{format_utc_iso(deadline)}:{n}"


def recovery_key(monitor: Monitor) -> str:
    """The idempotency key for a recovery notice: one per outage ended.

    Keyed on the check-in *before* the one that ended the outage, so it must
    be taken before ``last_checkin_at`` moves.
    """
    anchor = _as_utc(monitor.last_checkin_at or monitor.created_at)
    return f"{monitor.id}:recovered:{format_utc_iso(anchor)}"


def cleared_key(monitor: Monitor) -> str:
    """The idempotency key for a cleared notice: one per fault ended (#28).

    Keyed on ``fault_since``, so it must be taken before the check-in closes
    the fault.
    """
    return f"{monitor.id}:cleared:{format_utc_iso(_as_utc(monitor.fault_since))}"


async def within_budget[T](awaitable: Awaitable[T], *, budget: float = REQUEST_BUDGET_SECONDS) -> T:
    """Await *awaitable*, or raise :class:`BudgetExceeded` once *budget* runs out."""
    try:
        async with asyncio.timeout(budget):
            return await awaitable
    except TimeoutError as exc:
        raise BudgetExceeded(f"notifier did not answer within {budget}s") from exc


class Budget:
    """A deadline shared by every notifier call one check-in makes.

    ``within_budget`` bounds one call; a check-in can make up to four
    (endpoint check, preview, recovery, report), and it is their *sum* that
    has to land inside the consumer's timeout.
    """

    def __init__(self, seconds: float = REQUEST_BUDGET_SECONDS) -> None:
        self._deadline = asyncio.get_running_loop().time() + seconds

    def remaining(self) -> float:
        return max(self._deadline - asyncio.get_running_loop().time(), 0.0)

    async def run[T](self, awaitable: Awaitable[T]) -> T:
        """Await *awaitable* within what is left of the budget."""
        return await within_budget(awaitable, budget=self.remaining())


def _detail_channel_ids(error: NotifierError) -> list[str]:
    """The ``detail.channel_ids`` an error body names, or ``[]``."""
    if error.response is None:
        return []
    try:
        body = error.response.json()
    except ValueError:
        return []
    detail = body.get("detail") if isinstance(body, dict) else None
    ids = detail.get("channel_ids") if isinstance(detail, dict) else None
    return [str(i) for i in ids] if isinstance(ids, list) else []


def _unknown_channel_ids(error: NotifierError) -> list[str]:
    """The ids a 404 from ``/dispatch`` names, or ``[]`` for any other 404."""
    if error.status_code != 404:
        return []
    return _detail_channel_ids(error)


class Alerter:
    """co-status's handle on notifier, for one environment."""

    def __init__(self, client: NotifierClient, *, environment: str) -> None:
        self._client = client
        self.environment = environment

    async def check_endpoint(self) -> None:
        """Raise unless notifier's ``/health`` names co-status's environment.

        :class:`EndpointMismatch` only when it names another;
        :class:`NotifierUnavailable` for any answer it cannot use, a redirect
        or an empty body included, since that names none (#165).
        """
        try:
            health = await self._client.health()
        except (httpx2.TransportError, ServerError, RateLimited) as exc:
            raise NotifierUnavailable(f"notifier /health unreachable: {exc!r}") from exc
        except NotifierError as exc:
            raise NotifierUnavailable(f"notifier /health answered unusably: {exc!r}") from exc
        theirs = health.get("environment")
        if theirs != self.environment:
            raise EndpointMismatch(
                f"notifier reports environment {theirs!r}; this co-status serves "
                f"{self.environment!r}. Refusing to send alerts across environments."
            )

    async def check_template(
        self, title_template: str, body_template: str, variables: dict[str, Any]
    ) -> None:
        """Raise :class:`TemplateRejected` unless notifier can render these.

        :class:`NotifierUnavailable` when notifier gives no usable answer,
        a refusal included (#165): unchecked, not rejected.
        """
        try:
            preview = await self._client.preview(
                title_template=title_template, body_template=body_template, variables=variables
            )
        except (httpx2.TransportError, ServerError, RateLimited) as exc:
            raise NotifierUnavailable(f"notifier preview unreachable: {exc!r}") from exc
        except NotifierError as exc:
            raise NotifierUnavailable(f"notifier preview answered unusably: {exc!r}") from exc
        error = preview.error if isinstance(preview.error, str) else None
        if error:
            section = preview.error_section if isinstance(preview.error_section, str) else None
            raise TemplateRejected(section, error)

    async def known_channel_ids(self) -> set[str]:
        """The channel ids co-status's own notifier tenant owns.

        :class:`NotifierUnavailable` when notifier gives no usable answer,
        a refusal included (#165): unverified, never an empty set.
        """
        try:
            channels = await self._client.channels.list()
        except (httpx2.TransportError, ServerError, RateLimited) as exc:
            raise NotifierUnavailable(f"notifier channels unreachable: {exc!r}") from exc
        except NotifierError as exc:
            raise NotifierUnavailable(f"notifier channels answered unusably: {exc!r}") from exc
        return {str(c.id) for c in channels}

    async def send(
        self,
        *,
        title_template: str,
        body_template: str,
        variables: dict[str, Any],
        channel_ids: list[str],
        idempotency_key: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> Delivery:
        """Dispatch through notifier; return the record it accepted.

        Retries once without any channel notifier reports as unknown, because
        one deleted channel must not silence a monitor.
        """
        if not channel_ids:
            raise NoDeliverableChannel("no channels configured")
        try:
            dispatch = await self._dispatch(
                title_template, body_template, variables, channel_ids, idempotency_key, metadata
            )
            dropped: tuple[str, ...] = ()
        except _UnknownChannels as unknown:
            remaining = [c for c in channel_ids if c not in unknown.ids]
            dropped = tuple(c for c in channel_ids if c in unknown.ids)
            logger.error(
                f"notifier no longer has channel(s) {', '.join(dropped)}; retrying without",
                extra={"dropped_channel_ids": list(dropped)},
            )
            if not remaining:
                raise NoDeliverableChannel(
                    f"notifier recognises none of {channel_ids}"
                ) from unknown
            try:
                dispatch = await self._dispatch(
                    title_template, body_template, variables, remaining, idempotency_key, metadata
                )
            except _UnknownChannels as again:
                raise NoDeliverableChannel(f"notifier rejected channels {again.ids}") from again
        delivery = Delivery(dispatch=dispatch, dropped_channel_ids=dropped)
        if delivery.status != DELIVERED:
            logger.warning(
                f"notifier accepted dispatch {delivery.dispatch_id} with status {delivery.status}",
                # Only what co-status set: a report's metadata is the consumer's.
                extra={
                    "dispatch_id": delivery.dispatch_id,
                    "status": delivery.status,
                    "monitor_id": (metadata or {}).get("monitor_id"),
                    "reason": (metadata or {}).get("reason"),
                },
            )
        return delivery

    async def redeliver(self, dispatch_id: str) -> Delivery:
        """Retry the failed channels of an accepted dispatch (#10, notifier#96).

        Returns the updated record, whatever its ``status``; one with nothing
        failed comes back unchanged. Raises :class:`RedeliveryCapped` on a
        409, :class:`AlertRejected` on any other 4xx (a 404 is a dispatch
        notifier no longer has), and :class:`NotifierUnavailable` as ``send``
        does, on an answer it could not read too (#165). Never retried here
        or in the SDK: each call can spend an attempt against notifier's
        per-channel cap. :class:`RedeliveryTimedOut` when notifier took the
        request and did not answer within the client's timeout (#179).
        Sweep only: notifier sends to failed channels one after another, each
        for up to 60 s, far past a check-in's budget.
        """
        try:
            dispatch = await self._client.redeliver(dispatch_id)
        except httpx2.ReadTimeout as exc:
            raise RedeliveryTimedOut(f"notifier redeliver timed out: {exc!r}") from exc
        except (httpx2.TransportError, ServerError, RateLimited) as exc:
            raise NotifierUnavailable(f"notifier redeliver unreachable: {exc!r}") from exc
        except MalformedResponse as exc:
            raise NotifierUnavailable(f"notifier redeliver answered unreadably: {exc!r}") from exc
        except NotifierError as exc:
            if exc.status_code == 409:
                raise RedeliveryCapped(str(exc), tuple(_detail_channel_ids(exc))) from exc
            raise AlertRejected(str(exc), exc.status_code) from exc
        return Delivery(dispatch=dispatch)

    async def _dispatch(
        self,
        title_template: str,
        body_template: str,
        variables: dict[str, Any],
        channel_ids: list[str],
        idempotency_key: str | None,
        metadata: dict[str, Any] | None,
    ) -> DispatchOut:
        try:
            return await self._client.dispatch(
                title_template=title_template,
                body_template=body_template,
                variables=variables,
                channel_ids=channel_ids,
                idempotency_key=idempotency_key,
                metadata=metadata,
            )
        except (httpx2.TransportError, ServerError, RateLimited) as exc:
            raise NotifierUnavailable(f"notifier dispatch unreachable: {exc!r}") from exc
        except MalformedResponse as exc:
            raise NotifierUnavailable(f"notifier dispatch answered unreadably: {exc!r}") from exc
        except NotifierError as exc:
            unknown = _unknown_channel_ids(exc)
            if unknown:
                raise _UnknownChannels(unknown) from exc
            raise AlertRejected(str(exc), exc.status_code) from exc


class _UnknownChannels(Exception):
    """Internal: a 404 naming channel ids, caught by :meth:`Alerter.send`."""

    def __init__(self, ids: list[str]) -> None:
        super().__init__(ids)
        self.ids = ids


def alerter_from_environment(environ: Mapping[str, str] = os.environ) -> Alerter | None:
    """The alerter this process should use, or ``None`` if it cannot alert.

    The environment is read from ``DATABASE_URL`` the way ``/health`` reads
    it, so co-status's notion of which notifier to call cannot disagree with
    what it reports about itself. Without a key there is nothing to send
    with: logged as an error, and every check-in is still recorded.
    """
    try:
        environment = environment_label(database_name(environ.get("DATABASE_URL", "")))
    except ValueError:
        environment = "production"
    key = read_notifier_key(environ)
    if not key:
        logger.error(
            "no notifier key under $CREDENTIALS_DIRECTORY; this process will record "
            "check-ins but send no alerts",
            extra={"environment": environment},
        )
        return None
    return Alerter(
        NotifierClient(base_url=NOTIFIER_URLS[environment], api_key=key),
        environment=environment,
    )
