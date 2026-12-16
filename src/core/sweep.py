"""The pass that watches for silence: alert on every monitor gone quiet.

Run by a systemd timer (``deploy/status-sweep.timer``) rather than a task in
the API process, for the reason notifier#56 gives: an alerter that rides the
thing it watches stops reporting exactly when it is needed.

Ported from notifier's ``sweep_monitors``. What changed is delivery, which
goes through :mod:`src.core.alerting` to notifier, and with it the rule the
spec names (§ The sweep): ``last_alert_at`` moves only when notifier accepted
the alert, so a monitor that went missing while notifier was unreachable
stays owed an alert, and :func:`~src.core.monitors.should_alert` keeps
retrying it — under the same idempotency key — until notifier answers.

Accepted is not delivered (#6): notifier's delivery ``status`` is kept in
``last_alert_status``, and every pass reports each ``missing`` monitor whose
last alert did not succeed, until it recovers or a later alert gets through.

Nor is it given up on (#10): the pass redelivers that dispatch through
notifier, which retries only the channels that failed, under the same
dispatch. Spaced by :data:`~src.core.monitors.REDELIVERY_DELAYS` from
notifier's own attempts, until it is delivered — which takes the monitor out
of ``undelivered`` in that pass — or notifier caps it with a 409. Only here,
after every alert of the pass is sent, never on the check-in path: notifier
sends to a dispatch's failed channels one after another, each for up to 60 s.
One that notifier took and did not answer in time counts as an attempt, and
waits the longest delay (#179).

The check-in path's notices, recovery, report and cleared (#28), have no
pass of their own (#8). The route keeps each one's status on its
``monitor_events`` row, ``not_accepted`` when notifier never took it (#19),
and every pass here reports the latest of each kind that did not succeed,
until a later one of that kind does or :data:`NOTICE_WINDOW` ends. A report
nobody heard is resent by the fault's next ``alert`` check-in (#28).

A recovery or cleared notice notifier never took is resent from here (#169),
under the key the check-in sent it with, from the copy its event keeps. When
the first send landed, notifier looks the key up and hands back that
dispatch; when it did not, the notice goes out late. Either way the answer is
recorded on the event itself, the one row ``monitor_events`` rewrites, and
the notice leaves ``undelivered_notices`` in that pass. A refusal ends it, as
does the monitor moving on (missing again, or a new fault open), and so does
the window: every pass drops the copies older than it. Like redeliveries,
only after the pass's alerts and within :data:`REDELIVERY_WINDOW`.

One notifier took and did not deliver, ``failed`` or ``partial``, is
redelivered from here as a missing alert is (#175): the same call, the same
spacing, the same ends (409, 404), and the same window, after the resends.
Its schedule is the event's ``redeliver_at``, written wherever that status
is, so null always means nothing is due; the answer goes on the event, the
second row ``monitor_events`` rewrites. It ends, too, when the monitor moves
on, and every pass drops the schedules older than :data:`NOTICE_WINDOW`.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from time import monotonic

from sqlalchemy import null, select, update
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.alerting import (
    DELIVERED,
    NOT_ACCEPTED,
    REQUEST_BUDGET_SECONDS,
    Alerter,
    AlertNotAccepted,
    AlertRejected,
    Delivery,
    NoDeliverableChannel,
    NotifierUnavailable,
    RedeliveryCapped,
    RedeliveryTimedOut,
    missing_key,
    within_budget,
)
from src.core.logging import get_logger
from src.core.models import MonitorEvent
from src.core.models.monitor import Monitor
from src.core.models.monitor_event import COPY_FIELDS
from src.core.monitors import (
    EventKind,
    MonitorState,
    _as_utc,
    missing_notification,
    redelivery_after_timeout,
    should_alert,
    should_redeliver,
)

logger = get_logger(__name__)

#: How long an undelivered recovery, report or cleared notice stays reported when no later one
#: of its kind is delivered first. A one-off report has no later one, and
#: nothing resends it (#7): without an end it would hold ``notifier-reachable``
#: down for good. A working day, so somebody sees it (#8).
NOTICE_WINDOW = timedelta(hours=24)

#: No redelivery starts later than this into the pass — counted from its
#: start, so slow sends spend it too; the rest stay due for the next pass.
#: notifier can take 60 s per failed channel, but co-status waits only the
#: SDK's 10 s timeout, and the unit has ``TimeoutStartSec=120`` for the pass
#: and the heartbeat after it (#10, ``tests/deploy/test_sweep_units.py``).
#: One already sent is never cancelled: it could land at notifier and spend
#: an attempt unrecorded. One that times out is counted as spent (#179).
REDELIVERY_WINDOW = timedelta(seconds=45)

#: :attr:`SweepReport.redelivered`'s value for a dispatch notifier capped.
CAPPED = "capped"

#: How long one resend of a check-in notice may wait for notifier (#169).
#: The SDK retries a keyed dispatch three times at 10 s each; this cuts it off
#: first. Safe because it is keyed: one that landed is replayed next pass.
RESEND_BUDGET_SECONDS = REQUEST_BUDGET_SECONDS

#: :attr:`SweepReport.resent`'s values when nothing was recorded from
#: notifier: it refused the resend, or the monitor has moved on (#169).
REFUSED = "refused"
ENDED = "ended"

#: The check-in's notices that carry a key, and so can be resent (#169), and
#: redelivered (#175). A report has none, and its variables are the
#: consumer's (D9); one nobody heard is resent by the fault's next ``alert``
#: (#28), so redelivering it as well could notify twice.
RESENDABLE = (EventKind.RECOVERED, EventKind.CLEARED)

#: The check-in path's notices: the event kind each is recorded as, and its
#: name in :attr:`SweepReport.undelivered_notices`.
CHECKIN_NOTICES = {
    EventKind.RECOVERED: "recovery",
    EventKind.ALERT: "report",
    EventKind.CLEARED: "cleared",
}


@dataclass
class SweepReport:
    """What one pass did — the payload of the timer's journald line."""

    checked: int = 0
    #: notifier accepted an alert for these.
    alerted: list[str] = field(default_factory=list)
    #: Overdue, and notifier took no alert: retried on the next pass.
    owed: list[str] = field(default_factory=list)
    #: Overdue with no channel configured at all: nowhere to send.
    undeliverable: list[str] = field(default_factory=list)
    #: Redelivered this pass (#10): monitor id → the status notifier returned,
    #: or ``capped`` when it refused because every failed channel is out of attempts.
    redelivered: dict[str, str] = field(default_factory=dict)
    #: Missing, and notifier accepted its last alert but did not deliver it:
    #: monitor id → ``failed`` or ``partial``. Every pass, not just the one that sent.
    undelivered: dict[str, str] = field(default_factory=dict)
    #: The latest recovery, report or cleared notice (#28) notifier did not
    #: deliver, or never took (``not_accepted``, #19), within
    #: :data:`NOTICE_WINDOW`: monitor id →
    #: ``{"recovery" | "report" | "cleared": status}`` (#8).
    undelivered_notices: dict[str, dict[str, str]] = field(default_factory=dict)
    #: A recovery or cleared notice notifier never took, resent this pass under
    #: its key (#169): monitor id → ``{"recovery" | "cleared": status}``, the
    #: status notifier returned, or ``refused``, or ``ended`` (moved on).
    resent: dict[str, dict[str, str]] = field(default_factory=dict)
    #: A recovery or cleared notice notifier took and did not deliver,
    #: redelivered this pass (#175): monitor id → ``{"recovery" | "cleared":
    #: status}``, the status notifier returned, or ``capped``, or ``ended``
    #: (moved on). Kept apart from :attr:`redelivered`, the missing alerts.
    redelivered_notices: dict[str, dict[str, str]] = field(default_factory=dict)
    #: notifier's ``/health`` answered, in this environment, at the start of the pass.
    notifier_ok: bool = True


async def sweep_monitors(
    session: AsyncSession, alerter: Alerter, now: datetime | None = None
) -> SweepReport:
    """Alert on every enabled monitor that has missed its deadline.

    Does not commit — the caller owns the transaction, so
    ``scripts/sweep_monitors.py`` commits once for the whole pass.

    Checks notifier's environment first and raises
    :class:`~src.core.alerting.EndpointMismatch` before writing anything: a
    sweep pointed at the wrong notifier fails loudly, as a failed unit. An
    unreachable notifier is not that, nor is a ``/health`` answer that names
    no environment, such as a redirect (#165): the pass still marks what is
    missing, and owes the alerts.

    A monitor is marked ``missing`` whether or not the alert went out. The
    state describes the consumer, not our luck reaching notifier.

    Then it redelivers each missing alert notifier did not deliver, once due
    (#10), resends each recovery or cleared notice notifier never took,
    under its key (``resent``, #169), and redelivers each one it took and
    did not deliver, once due (``redelivered_notices``, #175). It also
    reports what did not reach anyone:
    each missing monitor's last alert, if notifier accepted it and did not
    deliver it (``undelivered``, #6), and each monitor's latest recovery,
    report and cleared notice within :data:`NOTICE_WINDOW`, undelivered or
    never accepted, read from ``monitor_events`` (``undelivered_notices``,
    #8, #19).
    """
    now = now or datetime.now(UTC)
    started = monotonic()
    report = SweepReport()

    try:
        await alerter.check_endpoint()
    except NotifierUnavailable as exc:
        logger.error(f"notifier unreachable at sweep start; alerts will be owed: {exc}")
        report.notifier_ok = False

    result = await session.execute(select(Monitor).where(Monitor.enabled.is_(True)))
    monitors = result.scalars().all()
    for monitor in monitors:
        report.checked += 1
        if should_alert(monitor, now):
            await _alert(session, alerter, monitor, now, report)
    if report.notifier_ok:
        await _redeliver_due(alerter, monitors, now, report, started)
    for monitor in monitors:
        status = monitor.last_alert_status
        if monitor.state == MonitorState.MISSING and status and status != DELIVERED:
            report.undelivered[str(monitor.id)] = status
    since = now - NOTICE_WINDOW
    notices = await _latest_notices(session, [m.id for m in monitors], since)
    if report.notifier_ok:
        await _resend_notices(session, alerter, monitors, notices, report, started, now)
        await _redeliver_notices(session, alerter, monitors, notices, report, started, now)
    report.undelivered_notices = _undelivered_notices(notices)
    await _expire_copies(session, since)

    await session.flush()
    return report


def _record_delivery(monitor: Monitor, delivery: Delivery, now: datetime) -> None:
    """Keep the dispatch and its status, and when to redeliver it, if ever."""
    monitor.last_alert_status = delivery.status
    monitor.last_alert_dispatch_id = delivery.dispatch_id
    monitor.last_alert_redeliver_at = delivery.redeliver_at(now)


async def _redeliver_due(
    alerter: Alerter,
    monitors: Sequence[Monitor],
    now: datetime,
    report: SweepReport,
    started: float,
) -> None:
    """Redeliver every due missing alert, oldest due first, until the window
    closes; *started* is the pass's own ``monotonic()`` start."""
    due = sorted(
        (m for m in monitors if should_redeliver(m, now)),
        key=lambda m: _as_utc(m.last_alert_redeliver_at),
    )
    for n, monitor in enumerate(due):
        if monotonic() - started >= REDELIVERY_WINDOW.total_seconds():
            logger.warning(f"{len(due) - n} redelivery(ies) deferred to the next pass")
            return
        await _redeliver(alerter, monitor, now, report)


async def _redeliver(
    alerter: Alerter, monitor: Monitor, now: datetime, report: SweepReport
) -> None:
    """Redeliver one monitor's last missing alert, and record what came of it."""
    monitor_id = str(monitor.id)
    dispatch_id = monitor.last_alert_dispatch_id
    extra = {"monitor_id": monitor_id, "dispatch_id": dispatch_id}
    try:
        delivery = await alerter.redeliver(dispatch_id)
    except RedeliveryCapped as exc:
        # Terminal for this dispatch; it stays undelivered, so a person is paged (#6).
        monitor.last_alert_redeliver_at = None
        report.redelivered[monitor_id] = CAPPED
        logger.error(
            f"missing alert for {monitor.name} capped by notifier; no more redeliveries "
            f"(channels {', '.join(exc.channel_ids) or 'unnamed'})",
            extra=extra,
        )
    except RedeliveryTimedOut as exc:
        monitor.last_alert_redeliver_at = _timed_out(
            f"missing alert for {monitor.name}", exc, now, extra
        )
    except AlertNotAccepted as exc:
        if isinstance(exc, AlertRejected) and exc.status_code == 404:
            # notifier no longer has it: asking again cannot bring it back.
            monitor.last_alert_redeliver_at = None
        logger.error(f"redelivery of missing alert for {monitor.name} failed: {exc}", extra=extra)
    else:
        _record_delivery(monitor, delivery, now)
        report.redelivered[monitor_id] = delivery.status


@dataclass
class _CheckinNotice:
    """One monitor's latest check-in notice of one kind, as the pass read it."""

    id: str
    monitor_id: str
    kind: str
    at: datetime
    status: str
    #: The key it was sent under, and its copy while unresolved (#169).
    key: str | None
    copy: dict | None
    #: notifier's dispatch, and when to redeliver it, if ever (#175).
    dispatch_id: str | None
    redeliver_at: datetime | None


async def _latest_notices(
    session: AsyncSession, monitor_ids: list[str], since: datetime
) -> list[_CheckinNotice]:
    """Each monitor's latest owed notice of each kind after *since*.

    *monitor_ids* are the pass's enabled monitors: disabled ones are left
    out, as the missing alerts are. Naming them is also what lets Postgres
    read only the window from ``(monitor_id, at)``, not every event ever
    written (CR 1). Latest *with a status*: one notifier never took is
    ``not_accepted`` and reported in an earlier failure's place (#19); a null
    owed nothing, or predates #19, so it does not hide one.
    """
    if not monitor_ids:
        return []
    latest = (
        select(
            MonitorEvent.id,
            MonitorEvent.monitor_id,
            MonitorEvent.kind,
            MonitorEvent.at,
            MonitorEvent.dispatch_status,
            MonitorEvent.idempotency_key,
            MonitorEvent.notice,
            MonitorEvent.dispatch_id,
            MonitorEvent.redeliver_at,
        )
        .where(
            MonitorEvent.monitor_id.in_(monitor_ids),
            MonitorEvent.kind.in_(list(CHECKIN_NOTICES)),
            MonitorEvent.dispatch_status.is_not(None),
            MonitorEvent.at > since,
        )
        .ext(distinct_on(MonitorEvent.monitor_id, MonitorEvent.kind))
        .order_by(MonitorEvent.monitor_id, MonitorEvent.kind, MonitorEvent.at.desc())
    )
    return [_CheckinNotice(*row) for row in (await session.execute(latest)).all()]


def _moved_on(monitor: Monitor, notice: _CheckinNotice) -> bool:
    """Whether *notice*, sent now, would contradict the monitor (#169 R2):
    a recovery while it is missing again, a cleared while a fault is open."""
    if notice.kind == EventKind.RECOVERED:
        return monitor.state == MonitorState.MISSING
    return monitor.fault_since is not None


async def _resend_notices(
    session: AsyncSession,
    alerter: Alerter,
    monitors: Sequence[Monitor],
    notices: Sequence[_CheckinNotice],
    report: SweepReport,
    started: float,
    now: datetime,
) -> None:
    """Resend each keyed notice notifier never took, oldest first (#169).

    In the redeliveries' window, which *started* counts from: none starts
    after it. A recovery goes before the cleared notice the same check-in
    left, the order it sent them.
    """
    by_id = {m.id: m for m in monitors}
    due = sorted(
        (
            n
            for n in notices
            if n.kind in RESENDABLE and n.status == NOT_ACCEPTED and n.copy is not None
        ),
        key=lambda n: (n.at, n.kind != EventKind.RECOVERED),
    )
    for k, notice in enumerate(due):
        monitor = by_id[notice.monitor_id]
        if _moved_on(monitor, notice):
            logger.info(
                f"{notice.kind} notice for {monitor.name} no longer true; not resent",
                extra={"monitor_id": str(monitor.id), "event_id": str(notice.id)},
            )
            await _end(session, notice, report, ENDED)
            continue
        if monotonic() - started >= REDELIVERY_WINDOW.total_seconds():
            logger.warning(f"{len(due) - k} notice resend(s) deferred to the next pass")
            return
        await _resend(session, alerter, monitor, notice, report, now)


async def _resend(
    session: AsyncSession,
    alerter: Alerter,
    monitor: Monitor,
    notice: _CheckinNotice,
    report: SweepReport,
    now: datetime,
) -> None:
    """Resend one notice under its key, and record what notifier answered.

    A replay when the first send landed: notifier looks the key up before
    anything else, and returns the dispatch it has. Undelivered, it is due a
    redelivery (#175), spaced from notifier's newest attempt: a replay's can
    be long past, and then it is due in this pass.
    """
    extra = {"monitor_id": str(monitor.id), "event_id": str(notice.id), "kind": notice.kind}
    try:
        # By name, never ``**copy``: a field a later release adds to a notice
        # must not fail every pass for a day.
        title, body, variables = (notice.copy[k] for k in COPY_FIELDS)
    except KeyError as exc:
        logger.error(f"{notice.kind} notice for {monitor.name} has no {exc} to resend", extra=extra)
        await _end(session, notice, report, REFUSED)
        return
    try:
        delivery = await within_budget(
            alerter.send(
                title_template=title,
                body_template=body,
                variables=variables,
                channel_ids=list(monitor.channel_ids),
                idempotency_key=notice.key,
                metadata={"monitor_id": str(monitor.id), "reason": str(notice.kind)},
            ),
            budget=RESEND_BUDGET_SECONDS,
        )
    except (AlertRejected, NoDeliverableChannel) as exc:
        logger.error(
            f"{notice.kind} notice for {monitor.name} refused on resend; not resent again: {exc}",
            extra=extra,
        )
        await _end(session, notice, report, REFUSED)
    except AlertNotAccepted as exc:
        logger.warning(
            f"{notice.kind} notice for {monitor.name} not answered; resent next pass: {exc}",
            extra=extra,
        )
    else:
        redeliver_at = delivery.redeliver_at(now)
        await session.execute(
            update(MonitorEvent)
            .where(MonitorEvent.id == notice.id, MonitorEvent.dispatch_status == NOT_ACCEPTED)
            .values(
                dispatch_id=delivery.dispatch_id,
                dispatch_status=delivery.status,
                notice=null(),
                redeliver_at=redeliver_at,
            )
            .execution_options(synchronize_session=False)
        )
        notice.status, notice.copy = delivery.status, None
        notice.dispatch_id, notice.redeliver_at = delivery.dispatch_id, redeliver_at
        _note_resent(report, notice, delivery.status)


async def _end(
    session: AsyncSession, notice: _CheckinNotice, report: SweepReport, outcome: str
) -> None:
    """Resend *notice* no more: drop its copy. It stays ``not_accepted``, and
    reported until :data:`NOTICE_WINDOW` ends."""
    await session.execute(
        update(MonitorEvent)
        .where(MonitorEvent.id == notice.id)
        .values(notice=null())
        .execution_options(synchronize_session=False)
    )
    notice.copy = None
    _note_resent(report, notice, outcome)


async def _redeliver_notices(
    session: AsyncSession,
    alerter: Alerter,
    monitors: Sequence[Monitor],
    notices: Sequence[_CheckinNotice],
    report: SweepReport,
    started: float,
    now: datetime,
) -> None:
    """Redeliver each due recovery or cleared notice notifier took and did
    not deliver (#175), most overdue first, a recovery before the cleared
    notice the same check-in left. In the redeliveries' window, which
    *started* counts from: none starts after it."""
    by_id = {m.id: m for m in monitors}
    due = sorted(
        (
            n
            for n in notices
            if n.kind in RESENDABLE
            and n.dispatch_id
            and n.redeliver_at is not None
            and now >= _as_utc(n.redeliver_at)
        ),
        key=lambda n: (_as_utc(n.redeliver_at), n.kind != EventKind.RECOVERED),
    )
    for k, notice in enumerate(due):
        monitor = by_id[notice.monitor_id]
        if _moved_on(monitor, notice):
            logger.info(
                f"{notice.kind} notice for {monitor.name} no longer true; not redelivered",
                extra={"monitor_id": str(monitor.id), "event_id": str(notice.id)},
            )
            await _stop_redelivering(session, notice)
            _note_redelivered(report, notice, ENDED)
            continue
        if monotonic() - started >= REDELIVERY_WINDOW.total_seconds():
            logger.warning(f"{len(due) - k} notice redelivery(ies) deferred to the next pass")
            return
        await _redeliver_notice(session, alerter, monitor, notice, report, now)


async def _redeliver_notice(
    session: AsyncSession,
    alerter: Alerter,
    monitor: Monitor,
    notice: _CheckinNotice,
    report: SweepReport,
    now: datetime,
) -> None:
    """Redeliver one notice's dispatch, and record what came of it on its event."""
    extra = {
        "monitor_id": str(monitor.id),
        "event_id": str(notice.id),
        "kind": notice.kind,
        "dispatch_id": notice.dispatch_id,
    }
    try:
        delivery = await alerter.redeliver(notice.dispatch_id)
    except RedeliveryCapped as exc:
        # Terminal for this dispatch; it stays reported until the window ends.
        await _stop_redelivering(session, notice)
        _note_redelivered(report, notice, CAPPED)
        logger.error(
            f"{notice.kind} notice for {monitor.name} capped by notifier; no more redeliveries "
            f"(channels {', '.join(exc.channel_ids) or 'unnamed'})",
            extra=extra,
        )
    except RedeliveryTimedOut as exc:
        at = _timed_out(f"{notice.kind} notice for {monitor.name}", exc, now, extra)
        await _schedule_redelivery(session, notice, at)
    except AlertNotAccepted as exc:
        if isinstance(exc, AlertRejected) and exc.status_code == 404:
            # notifier no longer has it: asking again cannot bring it back.
            await _stop_redelivering(session, notice)
        logger.error(
            f"redelivery of {notice.kind} notice for {monitor.name} failed: {exc}", extra=extra
        )
    else:
        redeliver_at = delivery.redeliver_at(now)
        await session.execute(
            update(MonitorEvent)
            .where(MonitorEvent.id == notice.id, MonitorEvent.dispatch_id == notice.dispatch_id)
            .values(dispatch_status=delivery.status, redeliver_at=redeliver_at)
            .execution_options(synchronize_session=False)
        )
        notice.status, notice.redeliver_at = delivery.status, redeliver_at
        _note_redelivered(report, notice, delivery.status)


def _timed_out(what: str, exc: RedeliveryTimedOut, now: datetime, extra: dict) -> datetime:
    """When to redeliver *what* after notifier took the call and did not
    answer in time; the one rule for missing alerts and notices alike (#179).

    notifier ran it anyway, so it counts as an attempt: left due, the next
    pass would ask again and spend notifier's cap in minutes. The next call
    reads notifier's real state, a delivery that landed meanwhile included.
    """
    at = redelivery_after_timeout(now)
    logger.error(
        f"redelivery of {what} timed out; counted as an attempt, next at {at.isoformat()}: {exc}",
        extra=extra,
    )
    return at


async def _stop_redelivering(session: AsyncSession, notice: _CheckinNotice) -> None:
    """Redeliver *notice* no more. It keeps its status, and is reported until
    :data:`NOTICE_WINDOW` ends or a later one of its kind is delivered."""
    await _schedule_redelivery(session, notice, None)


async def _schedule_redelivery(
    session: AsyncSession, notice: _CheckinNotice, at: datetime | None
) -> None:
    """Redeliver *notice* at *at*, or never when ``None``; its status stays."""
    await session.execute(
        update(MonitorEvent)
        .where(MonitorEvent.id == notice.id)
        .values(redeliver_at=null() if at is None else at)
        .execution_options(synchronize_session=False)
    )
    notice.redeliver_at = at


async def _expire_copies(session: AsyncSession, since: datetime) -> None:
    """Drop every notice's copy (#169 R10) and redelivery schedule (#175 R13)
    from *since* back, enabled monitor or not: those never resolved,
    superseded, or a disabled monitor's. Neither lives longer than its notice
    is reported."""
    await session.execute(
        update(MonitorEvent)
        .where(MonitorEvent.notice.is_not(None), MonitorEvent.at <= since)
        .values(notice=null())
        .execution_options(synchronize_session=False)
    )
    await session.execute(
        update(MonitorEvent)
        .where(MonitorEvent.redeliver_at.is_not(None), MonitorEvent.at <= since)
        .values(redeliver_at=null())
        .execution_options(synchronize_session=False)
    )


def _note_resent(report: SweepReport, notice: _CheckinNotice, outcome: str) -> None:
    report.resent.setdefault(str(notice.monitor_id), {})[CHECKIN_NOTICES[notice.kind]] = outcome


def _note_redelivered(report: SweepReport, notice: _CheckinNotice, outcome: str) -> None:
    by_notice = report.redelivered_notices.setdefault(str(notice.monitor_id), {})
    by_notice[CHECKIN_NOTICES[notice.kind]] = outcome


def _undelivered_notices(notices: Sequence[_CheckinNotice]) -> dict[str, dict[str, str]]:
    """Those of *notices* notifier did not deliver, by monitor and notice name."""
    found: dict[str, dict[str, str]] = {}
    for n in notices:
        if n.status != DELIVERED:
            found.setdefault(str(n.monitor_id), {})[CHECKIN_NOTICES[n.kind]] = n.status
    return found


async def _alert(
    session: AsyncSession, alerter: Alerter, monitor: Monitor, now: datetime, report: SweepReport
) -> None:
    """Send, or owe, one overdue monitor's alert; mark it missing on first crossing."""
    first_crossing = monitor.state != MonitorState.MISSING
    if first_crossing:
        # A new outage: the last one's delivery says nothing about this one.
        monitor.last_alert_status = None
        monitor.last_alert_dispatch_id = None
        monitor.last_alert_redeliver_at = None
    dispatch_id = dispatch_status = None
    if not monitor.channel_ids:
        report.undeliverable.append(str(monitor.id))
        logger.warning(
            "monitor is overdue but has no channel to alert",
            extra={"monitor_id": str(monitor.id), "monitor_name": monitor.name},
        )
    elif not report.notifier_ok:
        report.owed.append(str(monitor.id))
    else:
        notice = missing_notification(monitor, now)
        try:
            delivery = await alerter.send(
                title_template=notice.title_template,
                body_template=notice.body_template,
                variables=notice.variables,
                channel_ids=list(monitor.channel_ids),
                idempotency_key=missing_key(monitor, now),
                metadata={"monitor_id": str(monitor.id), "reason": "missing"},
            )
        except AlertNotAccepted as exc:
            report.owed.append(str(monitor.id))
            logger.error(
                f"missing alert for {monitor.name} not accepted; owed: {exc}",
                extra={"monitor_id": str(monitor.id)},
            )
        else:
            dispatch_id, dispatch_status = delivery.dispatch_id, delivery.status
            monitor.last_alert_at = now
            _record_delivery(monitor, delivery, now)
            report.alerted.append(str(monitor.id))

    if first_crossing:
        monitor.state = MonitorState.MISSING
        session.add(
            MonitorEvent(
                monitor_id=monitor.id,
                kind=EventKind.MISSING,
                at=now,
                dispatch_id=dispatch_id,
                dispatch_status=dispatch_status,
            )
        )
