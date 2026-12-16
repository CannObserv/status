"""The pass that watches for silence (spec § The sweep).

Ported from notifier's sweep tests; delivery now leaves through the fake
notifier, and the one rule co-status changes is tested end to end: a monitor
marked ``missing`` while notifier was unreachable is still owed its alert,
and gets it — once, under the same idempotency key — when notifier answers.
"""

import asyncio
import json
import secrets
from datetime import UTC, datetime, timedelta

import httpx2
import pytest
from sqlalchemy import delete, select

from src.core import sweep
from src.core.alerting import NOT_ACCEPTED, EndpointMismatch, missing_key
from src.core.models import MonitorEvent
from src.core.models.monitor import Monitor
from src.core.monitors import MISSING_TITLE, EventKind, MonitorState
from src.core.sweep import NOTICE_WINDOW, sweep_monitors
from tests.conftest import CHANNELS, UNUSABLE

NOW = datetime(2026, 9, 9, 12, 0, 0, tzinfo=UTC)


async def _save(db_session, tenant, **overrides) -> Monitor:
    fields = {
        "tenant_id": tenant.id,
        "name": f"m-{secrets.token_hex(4)}",
        "interval_seconds": 600,
        "grace_seconds": 1200,
        "channel_ids": CHANNELS,
        "title_template": "t",
        "body_template": "b",
        "state": MonitorState.OK,
        "created_at": NOW - timedelta(days=2),
        "last_checkin_at": NOW - timedelta(hours=1),
    }
    fields.update(overrides)
    monitor = Monitor(**fields)
    db_session.add(monitor)
    await db_session.flush()
    return monitor


DISP = "01J0000000000000000000DISP"


def _attempt(attempt: int, at: datetime, status: str = "failed") -> dict:
    """One channel attempt as notifier lists it."""
    return {
        "attempt": attempt,
        "channel_id": CHANNELS[0],
        "reason": "" if status == "succeeded" else "refused",
        "started_at": at.isoformat(),
        "finished_at": (at + timedelta(seconds=4)).isoformat(),
        "status": status,
    }


def _dispatch_record(
    status: str, key: str = "k", dispatch_id: str = DISP, attempts: list[dict] | None = None
) -> dict:
    """A dispatch notifier accepted, with delivery *status*."""
    return {
        "id": dispatch_id,
        "tenant_id": "01J0000000000000000000TENT",
        "template_id": None,
        "idempotency_key": key,
        "rendered_title": "t",
        "rendered_body": "b",
        "status": status,
        "metadata": {},
        "created_at": "2026-09-09T12:00:00Z",
        "attempts": attempts or [],
    }


async def _events(db_session, monitor) -> list[MonitorEvent]:
    result = await db_session.execute(
        select(MonitorEvent).where(MonitorEvent.monitor_id == monitor.id)
    )
    return list(result.scalars().all())


class TestSweepMonitors:
    async def test_an_overdue_monitor_is_alerted_and_marked_missing(
        self, db_session, tenant, alerter, notifier
    ):
        monitor = await _save(db_session, tenant)
        expected_key = missing_key(monitor, NOW)

        report = await sweep_monitors(db_session, alerter, NOW)

        assert report.alerted == [str(monitor.id)]
        (sent,) = notifier.dispatched()
        assert sent["title_template"] == MISSING_TITLE
        assert sent["variables"]["name"] == monitor.name
        assert sent["idempotency_key"] == expected_key
        assert sent["metadata"] == {"monitor_id": str(monitor.id), "reason": "missing"}
        assert monitor.state == MonitorState.MISSING
        assert monitor.last_alert_at == NOW
        (event,) = await _events(db_session, monitor)
        assert event.kind == "missing"
        assert event.dispatch_id is not None

    async def test_a_healthy_monitor_is_left_alone(self, db_session, tenant, alerter, notifier):
        monitor = await _save(db_session, tenant, last_checkin_at=NOW - timedelta(minutes=5))
        report = await sweep_monitors(db_session, alerter, NOW)
        assert report.checked == 1
        assert report.alerted == []
        assert monitor.state == MonitorState.OK
        assert not notifier.dispatch.called

    async def test_a_disabled_monitor_is_skipped_entirely(
        self, db_session, tenant, alerter, notifier
    ):
        await _save(db_session, tenant, enabled=False)
        report = await sweep_monitors(db_session, alerter, NOW)
        assert report.checked == 0
        assert not notifier.dispatch.called

    async def test_a_monitor_that_never_checked_in_is_alerted_past_its_creation_deadline(
        self, db_session, tenant, alerter, notifier
    ):
        """An enabled ``pending`` monitor is watched like any other (#37): a
        timer that never fires is the alert, measured from ``created_at``."""
        monitor = await _save(
            db_session,
            tenant,
            state=MonitorState.PENDING,
            last_checkin_at=None,
            created_at=NOW - timedelta(seconds=1801),
        )
        report = await sweep_monitors(db_session, alerter, NOW)
        assert report.alerted == [str(monitor.id)]
        (sent,) = notifier.dispatched()
        assert sent["variables"]["name"] == monitor.name
        assert monitor.state == MonitorState.MISSING

    async def test_a_monitor_that_never_checked_in_is_left_alone_until_then(
        self, db_session, tenant, alerter, notifier
    ):
        """Enabling a monitor before its first run pages nobody early (#37)."""
        monitor = await _save(
            db_session,
            tenant,
            state=MonitorState.PENDING,
            last_checkin_at=None,
            created_at=NOW - timedelta(seconds=1800),
        )
        report = await sweep_monitors(db_session, alerter, NOW)
        assert report.checked == 1
        assert report.alerted == []
        assert monitor.state == MonitorState.PENDING
        assert not notifier.dispatch.called

    async def test_an_already_missing_monitor_is_not_re_alerted(
        self, db_session, tenant, alerter, notifier
    ):
        await _save(
            db_session,
            tenant,
            state=MonitorState.MISSING,
            last_alert_at=NOW - timedelta(minutes=5),
        )
        report = await sweep_monitors(db_session, alerter, NOW)
        assert report.alerted == []
        assert not notifier.dispatch.called

    async def test_a_failed_delivery_is_still_an_accepted_alert(
        self, db_session, tenant, alerter, notifier
    ):
        """notifier took it; that Slack bounced is notifier's record to keep.
        The state describes the consumer, not our luck reaching Slack."""
        notifier.dispatch.respond(202, json=_dispatch_record("failed"))
        monitor = await _save(db_session, tenant)
        report = await sweep_monitors(db_session, alerter, NOW)
        assert report.alerted == [str(monitor.id)]
        assert monitor.last_alert_at == NOW

    async def test_a_monitor_with_no_channels_is_marked_but_not_dispatched(
        self, db_session, tenant, alerter, notifier
    ):
        monitor = await _save(db_session, tenant, channel_ids=[])
        report = await sweep_monitors(db_session, alerter, NOW)
        assert report.undeliverable == [str(monitor.id)]
        assert monitor.state == MonitorState.MISSING
        assert not notifier.dispatch.called

    async def test_defaults_to_the_wall_clock(self, db_session, tenant, alerter, notifier):
        await _save(db_session, tenant, last_checkin_at=datetime.now(UTC) - timedelta(days=1))
        report = await sweep_monitors(db_session, alerter)
        assert len(report.alerted) == 1


class TestTheOwedAlert:
    """The rule co-status changes: late instead of never."""

    async def test_an_unreachable_notifier_leaves_the_alert_owed(
        self, db_session, tenant, alerter, notifier
    ):
        notifier.dispatch.mock(side_effect=httpx2.ConnectError("refused"))
        monitor = await _save(db_session, tenant)

        report = await sweep_monitors(db_session, alerter, NOW)

        assert report.owed == [str(monitor.id)]
        assert monitor.state == MonitorState.MISSING  # the consumer *is* missing
        assert monitor.last_alert_at is None  # but nobody has been told
        (event,) = await _events(db_session, monitor)
        assert (event.kind, event.dispatch_id) == ("missing", None)

    async def test_an_unreadable_answer_leaves_the_alert_owed_under_the_same_key(
        self, db_session, tenant, alerter, notifier
    ):
        """It may have landed, so the resend is keyed (#165). On notifier-client
        0.4.0 this answer raised KeyError and crashed the pass."""
        notifier.dispatch.respond(202, json={})
        monitor = await _save(db_session, tenant)

        report = await sweep_monitors(db_session, alerter, NOW)
        assert report.owed == [str(monitor.id)]
        assert monitor.state == MonitorState.MISSING
        assert monitor.last_alert_at is None

        await sweep_monitors(db_session, alerter, NOW + timedelta(minutes=1))
        keys = [body["idempotency_key"] for body in notifier.dispatched()]
        assert keys == [missing_key(monitor, NOW)] * 2

    async def test_the_next_pass_delivers_it_once_under_the_same_key(
        self, db_session, tenant, alerter, notifier
    ):
        monitor = await _save(db_session, tenant)
        notifier.dispatch.mock(side_effect=httpx2.ConnectError("refused"))
        await sweep_monitors(db_session, alerter, NOW)
        first_key = missing_key(monitor, NOW)

        notifier.dispatch.mock(side_effect=None)
        notifier.dispatch.respond(202, json=_dispatch_record("succeeded", first_key))
        report = await sweep_monitors(db_session, alerter, NOW + timedelta(minutes=1))

        assert report.alerted == [str(monitor.id)]
        assert monitor.last_alert_at == NOW + timedelta(minutes=1)
        last = notifier.dispatched()[-1]
        assert last["idempotency_key"] == first_key
        # One state change, one event: the retry is not a second outage.
        assert [e.kind for e in await _events(db_session, monitor)] == ["missing"]

        again = await sweep_monitors(db_session, alerter, NOW + timedelta(minutes=2))
        assert again.alerted == []

    async def test_notifier_unreachable_at_health_still_marks_and_owes(
        self, db_session, tenant, alerter, notifier
    ):
        notifier.health.mock(side_effect=httpx2.ConnectError("refused"))
        monitor = await _save(db_session, tenant)
        report = await sweep_monitors(db_session, alerter, NOW)
        assert report.owed == [str(monitor.id)]
        assert not notifier.dispatch.called


class TestTheUndeliveredAlert:
    """Accepted is not delivered (#6): a missing monitor whose last alert
    notifier could not deliver stays in ``undelivered`` until that changes."""

    @pytest.mark.parametrize("status", ["failed", "partial"])
    async def test_an_undelivered_alert_is_reported(
        self, db_session, tenant, alerter, notifier, status
    ):
        notifier.dispatch.respond(202, json=_dispatch_record(status))
        monitor = await _save(db_session, tenant)

        report = await sweep_monitors(db_session, alerter, NOW)

        assert report.undelivered == {str(monitor.id): status}
        assert monitor.last_alert_status == status
        (event,) = await _events(db_session, monitor)
        assert (event.kind, event.dispatch_status) == ("missing", status)

    async def test_a_delivered_alert_is_not(self, db_session, tenant, alerter, notifier):
        monitor = await _save(db_session, tenant)
        report = await sweep_monitors(db_session, alerter, NOW)
        assert report.undelivered == {}
        assert monitor.last_alert_status == "succeeded"

    async def test_it_stays_reported_on_passes_that_send_nothing(
        self, db_session, tenant, alerter, notifier
    ):
        """One /fail followed by a success 60s later would read as resolved."""
        notifier.dispatch.respond(202, json=_dispatch_record("failed"))
        monitor = await _save(db_session, tenant)
        await sweep_monitors(db_session, alerter, NOW)

        report = await sweep_monitors(db_session, alerter, NOW + timedelta(seconds=30))

        assert report.alerted == []
        assert report.undelivered == {str(monitor.id): "failed"}

    async def test_a_delivered_renotify_clears_it(self, db_session, tenant, alerter, notifier):
        notifier.dispatch.respond(202, json=_dispatch_record("failed"))
        monitor = await _save(db_session, tenant, renotify_seconds=3600)
        await sweep_monitors(db_session, alerter, NOW)

        notifier.dispatch.respond(202, json=_dispatch_record("succeeded"))
        report = await sweep_monitors(db_session, alerter, NOW + timedelta(hours=1))

        assert report.alerted == [str(monitor.id)]
        assert report.undelivered == {}

    async def test_a_monitor_no_longer_missing_is_not_reported(
        self, db_session, tenant, alerter, notifier
    ):
        """Recovered: the outage the alert was about is over."""
        await _save(
            db_session,
            tenant,
            last_checkin_at=NOW - timedelta(minutes=5),
            last_alert_at=NOW - timedelta(hours=1),
            last_alert_status="failed",
        )
        report = await sweep_monitors(db_session, alerter, NOW)
        assert report.undelivered == {}

    async def test_a_new_outage_forgets_the_last_ones_status(
        self, db_session, tenant, alerter, notifier
    ):
        """Owed is not undelivered: nothing about this outage was sent yet."""
        notifier.dispatch.mock(side_effect=httpx2.ConnectError("refused"))
        monitor = await _save(
            db_session,
            tenant,
            last_alert_at=NOW - timedelta(days=1),
            last_alert_status="failed",
        )

        report = await sweep_monitors(db_session, alerter, NOW)

        assert report.owed == [str(monitor.id)]
        assert report.undelivered == {}
        assert monitor.last_alert_status is None


class TestTheRedelivery:
    """#10: an undelivered missing alert is redelivered through notifier, on
    a schedule spaced from notifier's own attempts, until it is delivered or
    notifier caps it."""

    async def _undelivered(self, db_session, tenant, alerter, notifier, **overrides) -> Monitor:
        """A monitor whose first missing alert, at NOW, came back failed."""
        notifier.dispatch.respond(202, json=_dispatch_record("failed", attempts=[_attempt(1, NOW)]))
        monitor = await _save(db_session, tenant, **overrides)
        await sweep_monitors(db_session, alerter, NOW)
        return monitor

    async def test_the_send_keeps_the_dispatch_and_when_to_retry_it(
        self, db_session, tenant, alerter, notifier
    ):
        monitor = await self._undelivered(db_session, tenant, alerter, notifier)
        assert monitor.last_alert_dispatch_id == DISP
        assert monitor.last_alert_redeliver_at == NOW + timedelta(minutes=1)
        assert notifier.redelivered() == []

    async def test_without_attempts_the_pass_is_the_first_attempt(
        self, db_session, tenant, alerter, notifier
    ):
        notifier.dispatch.respond(202, json=_dispatch_record("partial"))
        monitor = await _save(db_session, tenant)
        await sweep_monitors(db_session, alerter, NOW)
        assert monitor.last_alert_redeliver_at == NOW + timedelta(minutes=1)

    async def test_a_delivered_send_schedules_nothing(self, db_session, tenant, alerter, notifier):
        monitor = await _save(db_session, tenant)
        await sweep_monitors(db_session, alerter, NOW)
        assert monitor.last_alert_dispatch_id is not None
        assert monitor.last_alert_redeliver_at is None

    async def test_a_new_outage_forgets_the_last_ones_dispatch(
        self, db_session, tenant, alerter, notifier
    ):
        notifier.dispatch.mock(side_effect=httpx2.ConnectError("refused"))
        monitor = await _save(
            db_session,
            tenant,
            last_alert_at=NOW - timedelta(days=1),
            last_alert_status="failed",
            last_alert_dispatch_id=DISP,
            last_alert_redeliver_at=NOW - timedelta(days=1),
        )
        await sweep_monitors(db_session, alerter, NOW)
        assert monitor.last_alert_dispatch_id is None
        assert monitor.last_alert_redeliver_at is None

    async def test_not_before_it_is_due(self, db_session, tenant, alerter, notifier):
        await self._undelivered(db_session, tenant, alerter, notifier)
        report = await sweep_monitors(db_session, alerter, NOW + timedelta(seconds=59))
        assert notifier.redelivered() == []
        assert report.redelivered == {}

    async def test_a_delivered_redelivery_clears_it_in_the_same_pass(
        self, db_session, tenant, alerter, notifier
    ):
        """What turns ``notifier-reachable`` green without a new alert."""
        monitor = await self._undelivered(db_session, tenant, alerter, notifier)

        report = await sweep_monitors(db_session, alerter, NOW + timedelta(minutes=1))

        assert notifier.redelivered() == [DISP]
        assert report.redelivered == {str(monitor.id): "succeeded"}
        assert report.undelivered == {}
        assert report.alerted == []
        assert monitor.last_alert_status == "succeeded"
        assert monitor.last_alert_redeliver_at is None
        assert monitor.last_alert_at == NOW  # when the alert went out, not the retry

    async def test_still_failing_is_retried_on_the_schedule(
        self, db_session, tenant, alerter, notifier
    ):
        monitor = await self._undelivered(db_session, tenant, alerter, notifier)
        retried = NOW + timedelta(minutes=1)
        notifier.redeliver.respond(
            202,
            json=_dispatch_record(
                "failed", attempts=[_attempt(1, NOW), _attempt(2, retried + timedelta(seconds=2))]
            ),
        )

        report = await sweep_monitors(db_session, alerter, retried)

        assert report.redelivered == {str(monitor.id): "failed"}
        assert report.undelivered == {str(monitor.id): "failed"}
        assert monitor.last_alert_redeliver_at == retried + timedelta(minutes=5, seconds=2)

    async def test_a_partial_redelivery_is_still_undelivered(
        self, db_session, tenant, alerter, notifier
    ):
        monitor = await self._undelivered(db_session, tenant, alerter, notifier)
        notifier.redelivering("partial")
        report = await sweep_monitors(db_session, alerter, NOW + timedelta(minutes=1))
        assert report.undelivered == {str(monitor.id): "partial"}

    async def test_a_409_ends_the_redelivery_and_keeps_it_reported(
        self, db_session, tenant, alerter, notifier
    ):
        """notifier's cap is terminal for the dispatch; a person is paged (#6)."""
        monitor = await self._undelivered(db_session, tenant, alerter, notifier)
        notifier.redeliver.respond(409, json={"detail": {"channel_ids": [CHANNELS[0]]}})

        report = await sweep_monitors(db_session, alerter, NOW + timedelta(minutes=1))
        later = await sweep_monitors(db_session, alerter, NOW + timedelta(days=1))

        assert report.redelivered == {str(monitor.id): "capped"}
        assert monitor.last_alert_redeliver_at is None
        assert notifier.redeliver.call_count == 1
        assert later.undelivered == {str(monitor.id): "failed"}

    async def test_a_dispatch_notifier_no_longer_has_ends_it(
        self, db_session, tenant, alerter, notifier
    ):
        monitor = await self._undelivered(db_session, tenant, alerter, notifier)
        notifier.redeliver.respond(404, json={"detail": "not found"})
        report = await sweep_monitors(db_session, alerter, NOW + timedelta(minutes=1))
        assert monitor.last_alert_redeliver_at is None
        assert report.undelivered == {str(monitor.id): "failed"}

    @pytest.mark.parametrize(
        "failure",
        [
            httpx2.ConnectError("refused"),
            httpx2.ConnectTimeout("no answer"),
            httpx2.Response(503),
            httpx2.Response(401, json={"detail": "no"}),
        ],
    )
    async def test_any_other_failure_leaves_it_due(
        self, db_session, tenant, alerter, notifier, failure
    ):
        monitor = await self._undelivered(db_session, tenant, alerter, notifier)
        notifier.redeliver.mock(side_effect=[failure])
        report = await sweep_monitors(db_session, alerter, NOW + timedelta(minutes=1))
        assert monitor.last_alert_redeliver_at == NOW + timedelta(minutes=1)
        assert report.undelivered == {str(monitor.id): "failed"}
        assert report.redelivered == {}

    async def test_a_timed_out_redelivery_counts_as_an_attempt(
        self, db_session, tenant, alerter, notifier
    ):
        """notifier ran it anyway: asking every pass would spend the cap in
        minutes. The count is unknown, so the longest delay (#179)."""
        monitor = await self._undelivered(db_session, tenant, alerter, notifier)
        retried = NOW + timedelta(minutes=1)
        notifier.redeliver.mock(side_effect=httpx2.ReadTimeout("slow channel"))

        report = await sweep_monitors(db_session, alerter, retried)
        await sweep_monitors(db_session, alerter, retried + timedelta(minutes=59))

        assert notifier.redeliver.call_count == 1
        assert monitor.last_alert_redeliver_at == retried + timedelta(minutes=60)
        assert monitor.last_alert_status == "failed"
        assert report.redelivered == {}
        assert report.undelivered == {str(monitor.id): "failed"}

    async def test_after_a_timeout_the_next_answer_respaces_it(
        self, db_session, tenant, alerter, notifier
    ):
        """The next call reads notifier's real state, the timed-out attempt included."""
        monitor = await self._undelivered(db_session, tenant, alerter, notifier)
        timed_out = NOW + timedelta(minutes=1)
        notifier.redeliver.mock(side_effect=httpx2.ReadTimeout("slow channel"))
        await sweep_monitors(db_session, alerter, timed_out)
        notifier.redelivering("succeeded")

        report = await sweep_monitors(db_session, alerter, timed_out + timedelta(minutes=60))

        assert report.redelivered == {str(monitor.id): "succeeded"}
        assert report.undelivered == {}
        assert monitor.last_alert_redeliver_at is None

    async def test_nothing_is_redelivered_when_notifier_did_not_answer_health(
        self, db_session, tenant, alerter, notifier
    ):
        await self._undelivered(db_session, tenant, alerter, notifier)
        notifier.health.mock(side_effect=httpx2.ConnectError("refused"))
        await sweep_monitors(db_session, alerter, NOW + timedelta(minutes=1))
        assert notifier.redelivered() == []

    async def test_a_monitor_that_renotifies_is_redelivered_too(
        self, db_session, tenant, alerter, notifier
    ):
        await self._undelivered(db_session, tenant, alerter, notifier, renotify_seconds=86400)
        await sweep_monitors(db_session, alerter, NOW + timedelta(minutes=1))
        assert notifier.redelivered() == [DISP]

    async def test_a_renotify_starts_a_new_chain(self, db_session, tenant, alerter, notifier):
        """The renotify's dispatch replaces the old one, which is not retried after it."""
        monitor = await self._undelivered(
            db_session, tenant, alerter, notifier, renotify_seconds=3600
        )
        renotified = NOW + timedelta(hours=1)
        newer = "01J0000000000000000000DSP2"
        notifier.dispatch.respond(
            202,
            json=_dispatch_record("failed", dispatch_id=newer, attempts=[_attempt(1, renotified)]),
        )

        report = await sweep_monitors(db_session, alerter, renotified)

        assert report.alerted == [str(monitor.id)]
        assert notifier.redelivered() == []
        assert monitor.last_alert_dispatch_id == newer
        assert monitor.last_alert_redeliver_at == renotified + timedelta(minutes=1)

    async def test_an_alert_from_before_10_is_left_as_it_was(
        self, db_session, tenant, alerter, notifier
    ):
        """No dispatch id: it clears as before, on recovery or a renotify."""
        monitor = await _save(
            db_session,
            tenant,
            state=MonitorState.MISSING,
            last_alert_at=NOW - timedelta(hours=1),
            last_alert_status="failed",
        )
        report = await sweep_monitors(db_session, alerter, NOW)
        assert notifier.redelivered() == []
        assert report.undelivered == {str(monitor.id): "failed"}

    async def test_a_recovered_monitor_is_not_redelivered(
        self, db_session, tenant, alerter, notifier
    ):
        await _save(
            db_session,
            tenant,
            state=MonitorState.OK,
            last_checkin_at=NOW - timedelta(minutes=5),
            last_alert_status="failed",
            last_alert_dispatch_id=DISP,
            last_alert_redeliver_at=NOW - timedelta(minutes=1),
        )
        await sweep_monitors(db_session, alerter, NOW)
        assert notifier.redelivered() == []

    async def test_the_window_defers_the_rest_oldest_due_first(
        self, db_session, tenant, alerter, notifier, monkeypatch
    ):
        """A redelivery can take 10 s, the client's timeout, and the unit has 120 s."""
        ids = [f"01J000000000000000000DSP{n:02d}" for n in range(3)]
        for n, dispatch_id in enumerate(ids):
            await _save(
                db_session,
                tenant,
                state=MonitorState.MISSING,
                last_alert_at=NOW - timedelta(hours=1),
                last_alert_status="failed",
                last_alert_dispatch_id=dispatch_id,
                # Saved newest-due first, so the order is the sweep's own.
                last_alert_redeliver_at=NOW - timedelta(minutes=n),
            )
        clock = [0.0]
        monkeypatch.setattr(sweep, "monotonic", lambda: clock[0])

        def slow(request):
            clock[0] += sweep.REDELIVERY_WINDOW.total_seconds() / 2
            return httpx2.Response(202, json=_dispatch_record("failed"))

        notifier.redeliver.mock(side_effect=slow)

        report = await sweep_monitors(db_session, alerter, NOW)

        assert notifier.redelivered() == [ids[2], ids[1]]
        assert len(report.redelivered) == 2
        assert len(report.undelivered) == 3

    async def test_the_window_counts_from_the_start_of_the_pass(
        self, db_session, tenant, alerter, notifier, monkeypatch
    ):
        """Slow sends spend it too: the unit's bound covers the whole pass (CR 8)."""
        await _save(
            db_session,
            tenant,
            state=MonitorState.MISSING,
            last_alert_at=NOW - timedelta(hours=1),
            last_alert_status="failed",
            last_alert_dispatch_id=DISP,
            last_alert_redeliver_at=NOW - timedelta(minutes=1),
        )
        await _save(db_session, tenant)  # overdue: alerted this pass
        clock = [0.0]
        monkeypatch.setattr(sweep, "monotonic", lambda: clock[0])

        def slow_send(request):
            clock[0] += sweep.REDELIVERY_WINDOW.total_seconds()
            return httpx2.Response(202, json=_dispatch_record("failed"))

        notifier.dispatch.mock(side_effect=slow_send)

        report = await sweep_monitors(db_session, alerter, NOW)

        assert len(report.alerted) == 1
        assert notifier.redelivered() == []
        assert report.redelivered == {}


async def _notice(
    db_session,
    monitor,
    kind: EventKind,
    status: str | None,
    at: datetime = NOW - timedelta(hours=1),
) -> MonitorEvent:
    """A check-in notice as the route records it.

    ``status=None`` owed nothing (no channels) or predates #8;
    ``not_accepted`` was owed and notifier never took it (#19).
    """
    event = MonitorEvent(
        monitor_id=monitor.id,
        kind=kind,
        at=at,
        dispatch_id="01J0000000000000000000DISP" if status not in (None, NOT_ACCEPTED) else None,
        dispatch_status=status,
    )
    db_session.add(event)
    await db_session.flush()
    return event


#: Each check-in notice's event kind, and its name in the report.
NOTICES = [
    (EventKind.RECOVERED, "recovery"),
    (EventKind.ALERT, "report"),
    (EventKind.CLEARED, "cleared"),
]


class TestTheUndeliveredNotice:
    """The check-in path's notices (#8): recovery, report and cleared (#28). The latest of
    each kind, if notifier accepted it and did not deliver it, is reported on
    every pass until a later one of that kind is delivered, or the window ends."""

    @pytest.mark.parametrize("status", ["failed", "partial", NOT_ACCEPTED])
    @pytest.mark.parametrize(("kind", "label"), NOTICES)
    async def test_an_undelivered_notice_is_reported(
        self, db_session, tenant, alerter, notifier, kind, label, status
    ):
        monitor = await _save(db_session, tenant, last_checkin_at=NOW - timedelta(minutes=5))
        await _notice(db_session, monitor, kind, status)

        report = await sweep_monitors(db_session, alerter, NOW)

        assert report.undelivered_notices == {str(monitor.id): {label: status}}
        assert not notifier.dispatch.called

    @pytest.mark.parametrize(("kind", "label"), NOTICES)
    async def test_a_delivered_notice_is_not(
        self, db_session, tenant, alerter, notifier, kind, label
    ):
        monitor = await _save(db_session, tenant, last_checkin_at=NOW - timedelta(minutes=5))
        await _notice(db_session, monitor, kind, "succeeded")
        report = await sweep_monitors(db_session, alerter, NOW)
        assert report.undelivered_notices == {}

    @pytest.mark.parametrize("status", ["failed", NOT_ACCEPTED])
    @pytest.mark.parametrize(("kind", "label"), NOTICES)
    async def test_a_later_delivered_one_of_its_kind_clears_it(
        self, db_session, tenant, alerter, notifier, kind, label, status
    ):
        """A consumer alerting every tick: its newest report got through."""
        monitor = await _save(db_session, tenant, last_checkin_at=NOW - timedelta(minutes=5))
        await _notice(db_session, monitor, kind, status, at=NOW - timedelta(hours=2))
        await _notice(db_session, monitor, kind, "succeeded", at=NOW - timedelta(hours=1))
        report = await sweep_monitors(db_session, alerter, NOW)
        assert report.undelivered_notices == {}

    async def test_a_delivered_recovery_does_not_clear_a_report(
        self, db_session, tenant, alerter, notifier
    ):
        """'It is back' does not carry 'here is what it found'."""
        monitor = await _save(db_session, tenant, last_checkin_at=NOW - timedelta(minutes=5))
        await _notice(db_session, monitor, EventKind.ALERT, "failed", at=NOW - timedelta(hours=2))
        await _notice(db_session, monitor, EventKind.RECOVERED, "succeeded")
        report = await sweep_monitors(db_session, alerter, NOW)
        assert report.undelivered_notices == {str(monitor.id): {"report": "failed"}}

    async def test_a_later_notice_notifier_did_not_take_is_reported_in_its_place(
        self, db_session, tenant, alerter, notifier
    ):
        """Not accepted is not delivered either (#19): the kind stays
        reported, under the newer reason."""
        monitor = await _save(db_session, tenant, last_checkin_at=NOW - timedelta(minutes=5))
        await _notice(db_session, monitor, EventKind.ALERT, "failed", at=NOW - timedelta(hours=2))
        await _notice(db_session, monitor, EventKind.ALERT, NOT_ACCEPTED)
        report = await sweep_monitors(db_session, alerter, NOW)
        assert report.undelivered_notices == {str(monitor.id): {"report": NOT_ACCEPTED}}

    async def test_a_later_notice_that_owed_nothing_does_not_hide_it(
        self, db_session, tenant, alerter, notifier
    ):
        """No status: the monitor had no channels then, or the row predates #8."""
        monitor = await _save(db_session, tenant, last_checkin_at=NOW - timedelta(minutes=5))
        await _notice(db_session, monitor, EventKind.ALERT, "failed", at=NOW - timedelta(hours=2))
        await _notice(db_session, monitor, EventKind.ALERT, None)
        report = await sweep_monitors(db_session, alerter, NOW)
        assert report.undelivered_notices == {str(monitor.id): {"report": "failed"}}

    async def test_it_is_reported_until_the_window_ends(
        self, db_session, tenant, alerter, notifier
    ):
        """A one-off report has no next one to clear it, and nothing resends (#7)."""
        monitor = await _save(db_session, tenant, last_checkin_at=NOW - timedelta(minutes=5))
        await _notice(db_session, monitor, EventKind.ALERT, "failed", at=NOW - NOTICE_WINDOW)

        inside = await sweep_monitors(db_session, alerter, NOW - timedelta(seconds=1))
        after = await sweep_monitors(db_session, alerter, NOW + timedelta(seconds=1))

        assert inside.undelivered_notices == {str(monitor.id): {"report": "failed"}}
        assert after.undelivered_notices == {}

    async def test_a_delivered_report_does_not_clear_a_cleared_notice(
        self, db_session, tenant, alerter, notifier
    ):
        """'It is over' is not carried by the next fault's report (#28)."""
        monitor = await _save(db_session, tenant, last_checkin_at=NOW - timedelta(minutes=5))
        await _notice(db_session, monitor, EventKind.CLEARED, "failed", at=NOW - timedelta(hours=2))
        await _notice(db_session, monitor, EventKind.ALERT, "succeeded")
        report = await sweep_monitors(db_session, alerter, NOW)
        assert report.undelivered_notices == {str(monitor.id): {"cleared": "failed"}}

    async def test_a_monitor_can_carry_both(self, db_session, tenant, alerter, notifier):
        monitor = await _save(db_session, tenant, last_checkin_at=NOW - timedelta(minutes=5))
        await _notice(db_session, monitor, EventKind.RECOVERED, "partial")
        await _notice(db_session, monitor, EventKind.ALERT, "failed")
        report = await sweep_monitors(db_session, alerter, NOW)
        assert report.undelivered_notices == {
            str(monitor.id): {"recovery": "partial", "report": "failed"}
        }

    async def test_a_missing_events_status_is_not_a_notice(
        self, db_session, tenant, alerter, notifier
    ):
        """Missing alerts are #6's ``undelivered``, from ``last_alert_status``."""
        monitor = await _save(db_session, tenant, last_checkin_at=NOW - timedelta(minutes=5))
        await _notice(db_session, monitor, EventKind.MISSING, "failed")
        report = await sweep_monitors(db_session, alerter, NOW)
        assert report.undelivered_notices == {}

    async def test_a_disabled_monitor_is_not_reported(self, db_session, tenant, alerter, notifier):
        """As with #6: pausing hides it, resuming brings it back."""
        monitor = await _save(db_session, tenant, enabled=False)
        await _notice(db_session, monitor, EventKind.ALERT, "failed")
        report = await sweep_monitors(db_session, alerter, NOW)
        assert report.undelivered_notices == {}


#: A recovery or cleared notice as the check-in keeps it while unresolved (#169).
COPY = {
    "title_template": "[co-status] {{ name }} has recovered",
    "body_template": "**{{ name }}** is reporting again after {{ silence }} of silence.",
    "variables": {"name": "m", "silence": "2h", "cadence": "every 10m", "last_checkin": "x"},
}

#: The kinds the sweep resends, and their names in the report.
RESENT = [(EventKind.RECOVERED, "recovery"), (EventKind.CLEARED, "cleared")]


async def _owed(
    db_session,
    monitor,
    kind: EventKind = EventKind.RECOVERED,
    at: datetime = NOW - timedelta(hours=1),
    copy: dict | None = COPY,
) -> MonitorEvent:
    """A keyed notice notifier never took, as the check-in records it (#169)."""
    event = MonitorEvent(
        monitor_id=monitor.id,
        kind=kind,
        at=at,
        dispatch_status=NOT_ACCEPTED,
        idempotency_key=f"{monitor.id}:{kind}:{at.isoformat()}",
        notice=copy,
    )
    db_session.add(event)
    await db_session.flush()
    return event


async def _fresh(db_session, event: MonitorEvent) -> MonitorEvent:
    """*event* as the database now holds it: the sweep writes with Core UPDATEs."""
    await db_session.refresh(event)
    return event


async def _quiet(db_session, tenant, **overrides) -> Monitor:
    """A monitor that checked in five minutes ago: nothing else in the pass touches it."""
    return await _save(db_session, tenant, last_checkin_at=NOW - timedelta(minutes=5), **overrides)


def _remembering(notifier, status: str = "succeeded") -> dict[str, dict]:
    """notifier as it treats a key (notifier ``65273aa``): the first send makes
    a dispatch, and every later one under that key gets it back, whatever its
    body. Returns the dispatches made, by key."""
    made: dict[str, dict] = {}

    def respond(request: httpx2.Request) -> httpx2.Response:
        key = json.loads(request.content)["idempotency_key"]
        record = made.setdefault(
            key, _dispatch_record(status, key=key, dispatch_id=str(len(made) + 1).zfill(26))
        )
        return httpx2.Response(202, json=record)

    notifier.dispatch.mock(side_effect=respond)
    return made


class TestTheResentNotice:
    """A keyed recovery or cleared notice notifier never took is resent under
    its key until notifier answers, refuses, or the monitor moves on (#169)."""

    @pytest.mark.parametrize(("kind", "label"), RESENT)
    async def test_a_replay_records_the_dispatch_notifier_already_has(
        self, db_session, tenant, alerter, notifier, kind, label
    ):
        """2026-12-05: notifier took it and answered too late. The resend is a
        lookup by key; the event gets the real dispatch, and the check clears."""
        monitor = await _quiet(db_session, tenant)
        event = await _owed(db_session, monitor, kind)
        notifier.dispatch.respond(
            202, json=_dispatch_record("succeeded", key=event.idempotency_key)
        )

        report = await sweep_monitors(db_session, alerter, NOW)

        (sent,) = notifier.dispatched()
        assert sent["idempotency_key"] == event.idempotency_key
        assert {k: sent[k] for k in COPY} == COPY
        assert sent["channel_ids"] == CHANNELS
        assert sent["metadata"] == {"monitor_id": str(monitor.id), "reason": str(kind)}
        event = await _fresh(db_session, event)
        assert (event.dispatch_id, event.dispatch_status, event.notice) == (
            DISP,
            "succeeded",
            None,
        )
        assert event.idempotency_key.startswith(str(monitor.id))
        assert report.resent == {str(monitor.id): {label: "succeeded"}}
        assert report.undelivered_notices == {}

    async def test_a_notice_that_never_landed_goes_out_late(
        self, db_session, tenant, alerter, notifier
    ):
        monitor = await _quiet(db_session, tenant)
        event = await _owed(db_session, monitor)
        made = _remembering(notifier)

        report = await sweep_monitors(db_session, alerter, NOW)

        event = await _fresh(db_session, event)
        assert event.dispatch_id == made[event.idempotency_key]["id"]
        assert event.dispatch_status == "succeeded"
        assert report.undelivered_notices == {}

    @pytest.mark.parametrize("status", ["failed", "partial"])
    async def test_one_notifier_took_and_did_not_deliver_is_due_a_redelivery(
        self, db_session, tenant, alerter, notifier, status
    ):
        """Recorded and reported, never resent again, and seeded for #175's
        redelivery: a fresh send's attempt is notifier's, a minute ago at most."""
        monitor = await _quiet(db_session, tenant)
        event = await _owed(db_session, monitor)
        _remembering(notifier, status)

        report = await sweep_monitors(db_session, alerter, NOW)

        event = await _fresh(db_session, event)
        assert (event.dispatch_status, event.notice) == (status, None)
        assert event.redeliver_at == NOW + timedelta(minutes=1)
        assert report.resent == {str(monitor.id): {"recovery": status}}
        assert report.undelivered_notices == {str(monitor.id): {"recovery": status}}
        assert report.redelivered_notices == {}
        assert notifier.redelivered() == []

        notifier.redelivering("succeeded")
        again = await sweep_monitors(db_session, alerter, NOW + timedelta(minutes=1))

        assert again.resent == {}
        assert len(notifier.dispatched()) == 1
        assert notifier.redelivered() == [event.dispatch_id]
        assert again.undelivered_notices == {}

    async def test_a_replay_of_an_old_failure_is_redelivered_in_the_same_pass(
        self, db_session, tenant, alerter, notifier
    ):
        """A replay is a lookup, not an attempt (#175 R12): the dispatch it
        finds failed an hour ago, so its redelivery is long due."""
        monitor = await _quiet(db_session, tenant)
        event = await _owed(db_session, monitor)
        notifier.dispatch.respond(
            202,
            json=_dispatch_record(
                "failed",
                key=event.idempotency_key,
                attempts=[_attempt(1, NOW - timedelta(hours=1))],
            ),
        )
        notifier.redelivering("succeeded")

        report = await sweep_monitors(db_session, alerter, NOW)

        assert notifier.redelivered() == [DISP]
        assert report.resent == {str(monitor.id): {"recovery": "failed"}}
        assert report.redelivered_notices == {str(monitor.id): {"recovery": "succeeded"}}
        assert report.undelivered_notices == {}
        event = await _fresh(db_session, event)
        assert (event.dispatch_status, event.redeliver_at) == ("succeeded", None)

    @pytest.mark.parametrize("code", [401, 422])
    async def test_a_refusal_ends_it(self, db_session, tenant, alerter, notifier, code):
        """Final: it stays not_accepted, reported until the window ends, and
        is never sent again."""
        monitor = await _quiet(db_session, tenant)
        event = await _owed(db_session, monitor)
        notifier.refusing("recovered", code)

        report = await sweep_monitors(db_session, alerter, NOW)
        again = await sweep_monitors(db_session, alerter, NOW + timedelta(minutes=1))

        event = await _fresh(db_session, event)
        assert (event.dispatch_status, event.notice) == (NOT_ACCEPTED, None)
        assert event.idempotency_key is not None
        assert report.resent == {str(monitor.id): {"recovery": "refused"}}
        assert again.undelivered_notices == {str(monitor.id): {"recovery": NOT_ACCEPTED}}
        assert len(notifier.dispatched()) == 1

    async def test_a_monitor_with_no_channels_left_ends_it(
        self, db_session, tenant, alerter, notifier
    ):
        monitor = await _quiet(db_session, tenant, channel_ids=[])
        event = await _owed(db_session, monitor)

        report = await sweep_monitors(db_session, alerter, NOW)

        assert not notifier.dispatch.called
        assert (await _fresh(db_session, event)).notice is None
        assert report.resent == {str(monitor.id): {"recovery": "refused"}}

    async def test_every_channel_deleted_ends_it(self, db_session, tenant, alerter, notifier):
        monitor = await _quiet(db_session, tenant)
        event = await _owed(db_session, monitor)
        notifier.dispatch.respond(
            404, json={"detail": {"message": "gone", "channel_ids": CHANNELS}}
        )

        report = await sweep_monitors(db_session, alerter, NOW)

        assert (await _fresh(db_session, event)).notice is None
        assert report.resent == {str(monitor.id): {"recovery": "refused"}}

    @pytest.mark.parametrize("answer", ["unreachable", "503", "unreadable", "slow"])
    async def test_no_answer_leaves_it_for_the_next_pass(
        self, db_session, tenant, alerter, notifier, monkeypatch, answer
    ):
        """Late, never lost: nothing is written, and the next pass resends it."""
        monitor = await _quiet(db_session, tenant)
        event = await _owed(db_session, monitor)
        if answer == "unreachable":
            notifier.dispatch.mock(side_effect=httpx2.ConnectError("refused"))
        elif answer == "503":
            notifier.dispatch.respond(503)
        elif answer == "unreadable":
            notifier.dispatch.respond(202, json={})
        else:
            monkeypatch.setattr(sweep, "RESEND_BUDGET_SECONDS", 0.05)

            async def slow(request):
                await asyncio.sleep(1)
                return httpx2.Response(202, json=_dispatch_record("succeeded"))

            notifier.dispatch.mock(side_effect=slow)

        report = await sweep_monitors(db_session, alerter, NOW)

        event = await _fresh(db_session, event)
        assert (event.dispatch_id, event.dispatch_status, event.notice) == (
            None,
            NOT_ACCEPTED,
            COPY,
        )
        assert report.resent == {}
        assert report.undelivered_notices == {str(monitor.id): {"recovery": NOT_ACCEPTED}}

        made = _remembering(notifier)
        later = await sweep_monitors(db_session, alerter, NOW + timedelta(minutes=1))

        assert (await _fresh(db_session, event)).dispatch_id == made[event.idempotency_key]["id"]
        assert later.undelivered_notices == {}

    async def test_a_pass_that_dies_before_its_commit_replays_on_the_next(
        self, db_session, tenant, alerter, notifier
    ):
        """The send landed, the record of it did not: the same key gets the
        same dispatch back, and the notice goes out once."""
        monitor = await _quiet(db_session, tenant)
        event = await _owed(db_session, monitor)
        made = _remembering(notifier)

        dying = await db_session.begin_nested()
        await sweep_monitors(db_session, alerter, NOW)
        await dying.rollback()
        assert (await _fresh(db_session, event)).dispatch_status == NOT_ACCEPTED

        report = await sweep_monitors(db_session, alerter, NOW + timedelta(minutes=1))

        first, second = notifier.dispatched()
        assert first["idempotency_key"] == second["idempotency_key"] == event.idempotency_key
        assert len(made) == 1
        event = await _fresh(db_session, event)
        assert (event.dispatch_id, event.dispatch_status) == (
            made[event.idempotency_key]["id"],
            "succeeded",
        )
        assert report.undelivered_notices == {}

    async def test_a_recovery_ends_once_the_monitor_is_missing_again(
        self, db_session, tenant, alerter, notifier
    ):
        """'Recovered', delivered late, must not land while it is down again."""
        monitor = await _save(
            db_session,
            tenant,
            state=MonitorState.MISSING,
            last_checkin_at=NOW - timedelta(hours=2),
            last_alert_at=NOW - timedelta(minutes=10),
        )
        event = await _owed(db_session, monitor, at=NOW - timedelta(hours=3))

        report = await sweep_monitors(db_session, alerter, NOW)

        assert not notifier.dispatch.called
        event = await _fresh(db_session, event)
        assert (event.dispatch_status, event.notice) == (NOT_ACCEPTED, None)
        assert report.resent == {str(monitor.id): {"recovery": "ended"}}
        assert report.undelivered_notices == {str(monitor.id): {"recovery": NOT_ACCEPTED}}

    async def test_a_cleared_notice_ends_once_a_new_fault_is_open(
        self, db_session, tenant, alerter, notifier
    ):
        monitor = await _quiet(db_session, tenant, fault_since=NOW - timedelta(minutes=10))
        event = await _owed(db_session, monitor, EventKind.CLEARED)

        report = await sweep_monitors(db_session, alerter, NOW)

        assert not notifier.dispatch.called
        assert (await _fresh(db_session, event)).notice is None
        assert report.resent == {str(monitor.id): {"cleared": "ended"}}

    async def test_a_superseded_notice_is_not_resent(self, db_session, tenant, alerter, notifier):
        """A later one of its kind says more; it alone is reported (#8)."""
        monitor = await _quiet(db_session, tenant)
        await _owed(db_session, monitor, at=NOW - timedelta(hours=3))
        await _notice(db_session, monitor, EventKind.RECOVERED, "succeeded")

        report = await sweep_monitors(db_session, alerter, NOW)

        assert not notifier.dispatch.called
        assert report.resent == {}

    async def test_one_outside_the_window_is_not_resent(
        self, db_session, tenant, alerter, notifier
    ):
        monitor = await _quiet(db_session, tenant)
        await _owed(db_session, monitor, at=NOW - NOTICE_WINDOW)

        report = await sweep_monitors(db_session, alerter, NOW)

        assert not notifier.dispatch.called
        assert report.resent == {}

    async def test_a_disabled_monitors_is_not_resent(self, db_session, tenant, alerter, notifier):
        monitor = await _quiet(db_session, tenant, enabled=False)
        await _owed(db_session, monitor)

        report = await sweep_monitors(db_session, alerter, NOW)

        assert not notifier.dispatch.called
        assert report.resent == {}

    async def test_nothing_is_resent_while_notifier_is_unreachable(
        self, db_session, tenant, alerter, notifier
    ):
        monitor = await _quiet(db_session, tenant)
        event = await _owed(db_session, monitor)
        notifier.health.mock(side_effect=httpx2.ConnectError("refused"))

        report = await sweep_monitors(db_session, alerter, NOW)

        assert not notifier.dispatch.called
        assert (await _fresh(db_session, event)).notice == COPY
        assert report.resent == {}

    @pytest.mark.parametrize("kind", [EventKind.RECOVERED, EventKind.ALERT])
    async def test_one_without_a_copy_is_not_resent(
        self, db_session, tenant, alerter, notifier, kind
    ):
        """Written before #169, or a report, which never has one (D9)."""
        monitor = await _quiet(db_session, tenant)
        await _owed(db_session, monitor, kind, copy=None)

        report = await sweep_monitors(db_session, alerter, NOW)

        assert not notifier.dispatch.called
        assert report.resent == {}

    async def test_a_report_is_never_resent(self, db_session, tenant, alerter, notifier):
        """Unkeyed: a resend would be a second report, not a lookup."""
        monitor = await _quiet(db_session, tenant)
        await _owed(db_session, monitor, EventKind.ALERT)

        report = await sweep_monitors(db_session, alerter, NOW)

        assert not notifier.dispatch.called
        assert report.resent == {}

    async def test_a_copy_with_more_than_send_takes_is_still_resent(
        self, db_session, tenant, alerter, notifier
    ):
        """Written by a later release whose notice grew a field: a copy is read
        by name, so the field is left behind rather than failing every pass."""
        monitor = await _quiet(db_session, tenant)
        event = await _owed(db_session, monitor, copy={**COPY, "severity": "high"})

        report = await sweep_monitors(db_session, alerter, NOW)

        (sent,) = notifier.dispatched()
        assert "severity" not in sent
        assert {k: sent[k] for k in COPY} == COPY
        assert (await _fresh(db_session, event)).dispatch_status == "succeeded"
        assert report.resent == {str(monitor.id): {"recovery": "succeeded"}}

    async def test_a_copy_it_cannot_read_ends_it(self, db_session, tenant, alerter, notifier):
        """Nothing to send: ended, and reported until the window ends, not a
        failed pass every 60 s."""
        monitor = await _quiet(db_session, tenant)
        event = await _owed(db_session, monitor, copy={"title_template": "t"})

        report = await sweep_monitors(db_session, alerter, NOW)

        assert not notifier.dispatch.called
        assert (await _fresh(db_session, event)).notice is None
        assert report.resent == {str(monitor.id): {"recovery": "refused"}}
        assert report.undelivered_notices == {str(monitor.id): {"recovery": NOT_ACCEPTED}}

    async def test_the_oldest_goes_first_and_a_recovery_before_its_cleared(
        self, db_session, tenant, alerter, notifier
    ):
        """The order the check-ins sent them."""
        newer = await _quiet(db_session, tenant)
        older = await _quiet(db_session, tenant)
        await _owed(db_session, newer, at=NOW - timedelta(hours=1))
        at = NOW - timedelta(hours=2)
        await _owed(db_session, older, EventKind.CLEARED, at=at)
        await _owed(db_session, older, EventKind.RECOVERED, at=at)
        _remembering(notifier)

        await sweep_monitors(db_session, alerter, NOW)

        assert [
            (d["metadata"]["monitor_id"], d["metadata"]["reason"]) for d in notifier.dispatched()
        ] == [
            (str(older.id), "recovered"),
            (str(older.id), "cleared"),
            (str(newer.id), "recovered"),
        ]

    async def test_none_starts_once_the_window_is_spent(
        self, db_session, tenant, alerter, notifier, monkeypatch
    ):
        """They share the redeliveries' window: the unit's bound covers the pass."""
        first = await _quiet(db_session, tenant)
        second = await _quiet(db_session, tenant)
        await _owed(db_session, first, at=NOW - timedelta(hours=2))
        deferred = await _owed(db_session, second)
        clock = [0.0]
        monkeypatch.setattr(sweep, "monotonic", lambda: clock[0])

        def slow(request):
            clock[0] += sweep.REDELIVERY_WINDOW.total_seconds()
            key = json.loads(request.content)["idempotency_key"]
            return httpx2.Response(202, json=_dispatch_record("succeeded", key=key))

        notifier.dispatch.mock(side_effect=slow)

        report = await sweep_monitors(db_session, alerter, NOW)

        (sent,) = notifier.dispatched()
        assert sent["metadata"]["monitor_id"] == str(first.id)
        assert report.resent == {str(first.id): {"recovery": "succeeded"}}
        assert (await _fresh(db_session, deferred)).notice == COPY

    async def test_a_monitor_deleted_mid_pass_does_not_fail_it(
        self, db_session, tenant, alerter, notifier, monkeypatch
    ):
        """Its events go with it; the guarded UPDATE then matches nothing."""
        monitor = await _quiet(db_session, tenant)
        await _owed(db_session, monitor)
        read = sweep._latest_notices

        async def then_delete(session, monitor_ids, since):
            notices = await read(session, monitor_ids, since)
            await session.execute(delete(Monitor).where(Monitor.id == monitor.id))
            return notices

        monkeypatch.setattr(sweep, "_latest_notices", then_delete)

        report = await sweep_monitors(db_session, alerter, NOW)

        assert len(notifier.dispatched()) == 1
        assert report.resent == {str(monitor.id): {"recovery": "succeeded"}}
        assert await _events(db_session, monitor) == []


async def _undelivered_notice(
    db_session,
    monitor,
    kind: EventKind = EventKind.RECOVERED,
    status: str = "failed",
    at: datetime = NOW - timedelta(hours=1),
    redeliver_at: datetime | None = NOW,
    dispatch_id: str = DISP,
) -> MonitorEvent:
    """A recovery or cleared notice notifier accepted and did not deliver,
    due a redelivery at *redeliver_at*, as the check-in records it (#175)."""
    event = MonitorEvent(
        monitor_id=monitor.id,
        kind=kind,
        at=at,
        dispatch_id=dispatch_id,
        dispatch_status=status,
        # A report has no key: the route never writes one (#169).
        idempotency_key=f"{monitor.id}:{kind}:{at.isoformat()}"
        if kind != EventKind.ALERT
        else None,
        redeliver_at=redeliver_at,
    )
    db_session.add(event)
    await db_session.flush()
    return event


class TestTheRedeliveredNotice:
    """A recovery or cleared notice notifier accepted and did not deliver is
    redelivered, spaced as #10's missing alerts are, until it is delivered,
    capped, gone, or the monitor moves on (#175)."""

    @pytest.mark.parametrize(("kind", "label"), RESENT)
    @pytest.mark.parametrize("status", ["failed", "partial"])
    async def test_a_delivered_redelivery_clears_it_in_the_same_pass(
        self, db_session, tenant, alerter, notifier, kind, label, status
    ):
        """What turns ``notifier-reachable`` green: the status is rewritten in place."""
        monitor = await _quiet(db_session, tenant)
        event = await _undelivered_notice(db_session, monitor, kind, status)

        report = await sweep_monitors(db_session, alerter, NOW)

        assert notifier.redelivered() == [DISP]
        assert not notifier.dispatch.called
        assert report.redelivered_notices == {str(monitor.id): {label: "succeeded"}}
        assert report.undelivered_notices == {}
        assert report.redelivered == {}
        event = await _fresh(db_session, event)
        assert (event.dispatch_id, event.dispatch_status, event.redeliver_at) == (
            DISP,
            "succeeded",
            None,
        )
        assert event.at == NOW - timedelta(hours=1)

    async def test_still_undelivered_is_respaced_from_notifiers_attempts(
        self, db_session, tenant, alerter, notifier
    ):
        monitor = await _quiet(db_session, tenant)
        event = await _undelivered_notice(db_session, monitor)
        retried = NOW + timedelta(seconds=2)
        notifier.redeliver.respond(
            202,
            json=_dispatch_record(
                "partial", attempts=[_attempt(1, NOW - timedelta(hours=1)), _attempt(2, retried)]
            ),
        )

        report = await sweep_monitors(db_session, alerter, NOW)

        assert report.redelivered_notices == {str(monitor.id): {"recovery": "partial"}}
        assert report.undelivered_notices == {str(monitor.id): {"recovery": "partial"}}
        event = await _fresh(db_session, event)
        assert event.dispatch_status == "partial"
        assert event.redeliver_at == retried + timedelta(minutes=5)

    async def test_not_yet_due_waits(self, db_session, tenant, alerter, notifier):
        monitor = await _quiet(db_session, tenant)
        await _undelivered_notice(db_session, monitor, redeliver_at=NOW + timedelta(seconds=1))
        report = await sweep_monitors(db_session, alerter, NOW)
        assert notifier.redelivered() == []
        assert report.undelivered_notices == {str(monitor.id): {"recovery": "failed"}}

    async def test_a_409_ends_it_and_keeps_it_reported(self, db_session, tenant, alerter, notifier):
        """notifier's cap is terminal for the dispatch (#10); a person looks."""
        monitor = await _quiet(db_session, tenant)
        event = await _undelivered_notice(db_session, monitor)
        notifier.redeliver.respond(409, json={"detail": {"channel_ids": [CHANNELS[0]]}})

        report = await sweep_monitors(db_session, alerter, NOW)
        later = await sweep_monitors(db_session, alerter, NOW + timedelta(hours=1))

        assert report.redelivered_notices == {str(monitor.id): {"recovery": "capped"}}
        assert (await _fresh(db_session, event)).redeliver_at is None
        assert notifier.redeliver.call_count == 1
        assert later.undelivered_notices == {str(monitor.id): {"recovery": "failed"}}

    async def test_a_dispatch_notifier_no_longer_has_ends_it(
        self, db_session, tenant, alerter, notifier
    ):
        monitor = await _quiet(db_session, tenant)
        event = await _undelivered_notice(db_session, monitor)
        notifier.redeliver.respond(404, json={"detail": "not found"})

        report = await sweep_monitors(db_session, alerter, NOW)

        assert (await _fresh(db_session, event)).redeliver_at is None
        assert report.redelivered_notices == {}
        assert report.undelivered_notices == {str(monitor.id): {"recovery": "failed"}}

    @pytest.mark.parametrize(
        "failure",
        [
            httpx2.ConnectError("refused"),
            httpx2.ConnectTimeout("no answer"),
            httpx2.Response(503),
            httpx2.Response(401, json={"detail": "no"}),
        ],
    )
    async def test_any_other_failure_leaves_it_due(
        self, db_session, tenant, alerter, notifier, failure
    ):
        monitor = await _quiet(db_session, tenant)
        event = await _undelivered_notice(db_session, monitor)
        if isinstance(failure, Exception):
            notifier.redeliver.mock(side_effect=failure)
        else:
            notifier.redeliver.mock(return_value=failure)

        report = await sweep_monitors(db_session, alerter, NOW)

        assert notifier.redeliver.call_count == 1
        assert report.redelivered_notices == {}
        event = await _fresh(db_session, event)
        assert (event.dispatch_status, event.redeliver_at) == ("failed", NOW)

    async def test_a_timed_out_redelivery_counts_as_an_attempt(
        self, db_session, tenant, alerter, notifier
    ):
        """As a missing alert's (#179): the longest delay, from now."""
        monitor = await _quiet(db_session, tenant, interval_seconds=86400)
        event = await _undelivered_notice(db_session, monitor)
        notifier.redeliver.mock(side_effect=httpx2.ReadTimeout("slow channel"))

        report = await sweep_monitors(db_session, alerter, NOW)
        await sweep_monitors(db_session, alerter, NOW + timedelta(minutes=59))

        assert notifier.redeliver.call_count == 1
        assert report.redelivered_notices == {}
        assert report.undelivered_notices == {str(monitor.id): {"recovery": "failed"}}
        event = await _fresh(db_session, event)
        assert (event.dispatch_status, event.redeliver_at) == (
            "failed",
            NOW + timedelta(minutes=60),
        )

    async def test_a_recovery_ends_once_the_monitor_is_missing_again(
        self, db_session, tenant, alerter, notifier
    ):
        monitor = await _save(
            db_session,
            tenant,
            state=MonitorState.MISSING,
            last_checkin_at=NOW - timedelta(hours=2),
            last_alert_at=NOW - timedelta(minutes=10),
        )
        event = await _undelivered_notice(db_session, monitor, at=NOW - timedelta(hours=3))

        report = await sweep_monitors(db_session, alerter, NOW)

        assert notifier.redelivered() == []
        assert (await _fresh(db_session, event)).redeliver_at is None
        assert report.redelivered_notices == {str(monitor.id): {"recovery": "ended"}}
        assert report.undelivered_notices == {str(monitor.id): {"recovery": "failed"}}

    async def test_a_cleared_notice_ends_once_a_new_fault_is_open(
        self, db_session, tenant, alerter, notifier
    ):
        monitor = await _quiet(db_session, tenant, fault_since=NOW - timedelta(minutes=10))
        event = await _undelivered_notice(db_session, monitor, EventKind.CLEARED)

        report = await sweep_monitors(db_session, alerter, NOW)

        assert notifier.redelivered() == []
        assert (await _fresh(db_session, event)).redeliver_at is None
        assert report.redelivered_notices == {str(monitor.id): {"cleared": "ended"}}

    async def test_a_superseded_notice_is_not_redelivered(
        self, db_session, tenant, alerter, notifier
    ):
        monitor = await _quiet(db_session, tenant)
        await _undelivered_notice(db_session, monitor, at=NOW - timedelta(hours=3))
        await _notice(db_session, monitor, EventKind.RECOVERED, "succeeded")

        report = await sweep_monitors(db_session, alerter, NOW)

        assert notifier.redelivered() == []
        assert report.redelivered_notices == {}

    async def test_one_outside_the_window_is_not_redelivered(
        self, db_session, tenant, alerter, notifier
    ):
        monitor = await _quiet(db_session, tenant)
        await _undelivered_notice(db_session, monitor, at=NOW - NOTICE_WINDOW)
        await sweep_monitors(db_session, alerter, NOW)
        assert notifier.redelivered() == []

    async def test_a_disabled_monitors_is_not_redelivered(
        self, db_session, tenant, alerter, notifier
    ):
        monitor = await _quiet(db_session, tenant, enabled=False)
        event = await _undelivered_notice(db_session, monitor)
        await sweep_monitors(db_session, alerter, NOW)
        assert notifier.redelivered() == []
        assert (await _fresh(db_session, event)).redeliver_at == NOW

    async def test_nothing_is_redelivered_while_notifier_is_unreachable(
        self, db_session, tenant, alerter, notifier
    ):
        monitor = await _quiet(db_session, tenant)
        await _undelivered_notice(db_session, monitor)
        notifier.health.mock(side_effect=httpx2.ConnectError("refused"))
        report = await sweep_monitors(db_session, alerter, NOW)
        assert notifier.redelivered() == []
        assert report.undelivered_notices == {str(monitor.id): {"recovery": "failed"}}

    async def test_a_report_is_never_redelivered(self, db_session, tenant, alerter, notifier):
        """#28 resends a failed report; a partial one was heard (R14). Even a
        report's event carrying a schedule, which nothing writes, is passed over."""
        monitor = await _quiet(db_session, tenant)
        await _undelivered_notice(db_session, monitor, EventKind.ALERT)
        await sweep_monitors(db_session, alerter, NOW)
        assert notifier.redelivered() == []

    async def test_the_most_overdue_goes_first_and_a_recovery_before_its_cleared(
        self, db_session, tenant, alerter, notifier
    ):
        monitor = await _quiet(db_session, tenant)
        older = await _quiet(db_session, tenant)
        ids = {
            (monitor.id, EventKind.CLEARED): "01J000000000000000000DSP01",
            (monitor.id, EventKind.RECOVERED): "01J000000000000000000DSP02",
            (older.id, EventKind.RECOVERED): "01J000000000000000000DSP03",
        }
        for (monitor_id, kind), dispatch_id in ids.items():
            await _undelivered_notice(
                db_session,
                monitor if monitor_id == monitor.id else older,
                kind,
                redeliver_at=NOW - timedelta(minutes=5 if monitor_id == older.id else 1),
                dispatch_id=dispatch_id,
            )

        await sweep_monitors(db_session, alerter, NOW)

        assert notifier.redelivered() == [
            "01J000000000000000000DSP03",
            "01J000000000000000000DSP02",
            "01J000000000000000000DSP01",
        ]

    async def test_none_starts_once_the_window_is_spent(
        self, db_session, tenant, alerter, notifier, monkeypatch
    ):
        """They share the missing alerts' window: the unit's bound covers the pass."""
        first = await _quiet(db_session, tenant)
        second = await _quiet(db_session, tenant)
        await _undelivered_notice(db_session, first, redeliver_at=NOW - timedelta(minutes=2))
        deferred = await _undelivered_notice(
            db_session, second, dispatch_id="01J000000000000000000DSP02"
        )
        clock = [0.0]
        monkeypatch.setattr(sweep, "monotonic", lambda: clock[0])

        def slow(request):
            clock[0] += sweep.REDELIVERY_WINDOW.total_seconds()
            return httpx2.Response(
                202, json=_dispatch_record("succeeded", dispatch_id=request.url.path.split("/")[-2])
            )

        notifier.redeliver.mock(side_effect=slow)

        report = await sweep_monitors(db_session, alerter, NOW)

        assert notifier.redelivered() == [DISP]
        assert report.redelivered_notices == {str(first.id): {"recovery": "succeeded"}}
        assert (await _fresh(db_session, deferred)).redeliver_at == NOW

    async def test_a_monitor_deleted_mid_pass_does_not_fail_it(
        self, db_session, tenant, alerter, notifier, monkeypatch
    ):
        """Its events go with it; the guarded UPDATE then matches nothing."""
        monitor = await _quiet(db_session, tenant)
        await _undelivered_notice(db_session, monitor)
        read = sweep._latest_notices

        async def then_delete(session, monitor_ids, since):
            notices = await read(session, monitor_ids, since)
            await session.execute(delete(Monitor).where(Monitor.id == monitor.id))
            return notices

        monkeypatch.setattr(sweep, "_latest_notices", then_delete)

        report = await sweep_monitors(db_session, alerter, NOW)

        assert notifier.redelivered() == [DISP]
        assert report.redelivered_notices == {str(monitor.id): {"recovery": "succeeded"}}
        assert await _events(db_session, monitor) == []


class TestTheExpiredSchedule:
    """A redelivery schedule lives as long as the notice is reported, at most
    (#175 R13): every pass nulls those older than the window."""

    @pytest.mark.parametrize("enabled", [True, False], ids=["enabled", "disabled"])
    @pytest.mark.parametrize("reachable", [True, False], ids=["reachable", "unreachable"])
    async def test_one_past_the_window_is_dropped(
        self, db_session, tenant, alerter, notifier, enabled, reachable
    ):
        monitor = await _quiet(db_session, tenant, enabled=enabled)
        event = await _undelivered_notice(db_session, monitor, at=NOW - NOTICE_WINDOW)
        if not reachable:
            notifier.health.mock(side_effect=httpx2.ConnectError("refused"))

        await sweep_monitors(db_session, alerter, NOW)

        event = await _fresh(db_session, event)
        assert (event.dispatch_status, event.redeliver_at) == ("failed", None)
        assert notifier.redelivered() == []

    async def test_a_superseded_one_is_kept_until_the_window_ends(
        self, db_session, tenant, alerter, notifier
    ):
        monitor = await _quiet(db_session, tenant)
        at = NOW - timedelta(hours=3)
        event = await _undelivered_notice(db_session, monitor, at=at)
        await _notice(db_session, monitor, EventKind.RECOVERED, "succeeded")

        await sweep_monitors(db_session, alerter, NOW)
        assert (await _fresh(db_session, event)).redeliver_at == NOW

        await sweep_monitors(db_session, alerter, at + NOTICE_WINDOW)
        assert (await _fresh(db_session, event)).redeliver_at is None


class TestTheExpiredCopy:
    """A copy lives as long as the notice is reported, at most (#169 R10):
    every pass drops those older than the window, whatever became of them."""

    @pytest.mark.parametrize("enabled", [True, False], ids=["enabled", "disabled"])
    @pytest.mark.parametrize("reachable", [True, False], ids=["reachable", "unreachable"])
    async def test_one_past_the_window_is_dropped(
        self, db_session, tenant, alerter, notifier, enabled, reachable
    ):
        monitor = await _quiet(db_session, tenant, enabled=enabled)
        event = await _owed(db_session, monitor, at=NOW - NOTICE_WINDOW)
        if not reachable:
            notifier.health.mock(side_effect=httpx2.ConnectError("refused"))

        await sweep_monitors(db_session, alerter, NOW)

        event = await _fresh(db_session, event)
        assert (event.dispatch_status, event.notice) == (NOT_ACCEPTED, None)
        assert event.idempotency_key is not None
        assert not notifier.dispatch.called

    async def test_a_superseded_one_is_kept_until_the_window_ends(
        self, db_session, tenant, alerter, notifier
    ):
        monitor = await _quiet(db_session, tenant)
        at = NOW - timedelta(hours=3)
        event = await _owed(db_session, monitor, at=at)
        await _notice(db_session, monitor, EventKind.RECOVERED, "succeeded")

        await sweep_monitors(db_session, alerter, NOW)
        assert (await _fresh(db_session, event)).notice == COPY

        await sweep_monitors(db_session, alerter, at + NOTICE_WINDOW)
        assert (await _fresh(db_session, event)).notice is None


class TestEndpointCheck:
    async def test_a_notifier_in_the_other_environment_fails_the_pass(
        self, db_session, tenant, alerter, notifier
    ):
        """Loudly, as a failed unit, and before anything is written."""
        notifier.health.respond(json={"status": "ok", "environment": "production"})
        monitor = await _save(db_session, tenant)
        with pytest.raises(EndpointMismatch):
            await sweep_monitors(db_session, alerter, NOW)
        assert monitor.state == MonitorState.OK
        assert not notifier.dispatch.called

    async def test_the_report_says_notifier_answered(self, db_session, tenant, alerter, notifier):
        """What the ``notifier-reachable`` heartbeat is built on (#1)."""
        report = await sweep_monitors(db_session, alerter, NOW)
        assert report.notifier_ok is True

    async def test_the_report_says_notifier_did_not_answer(
        self, db_session, tenant, alerter, notifier
    ):
        notifier.health.mock(side_effect=httpx2.ConnectError("refused"))
        report = await sweep_monitors(db_session, alerter, NOW)
        assert report.notifier_ok is False

    @pytest.mark.parametrize("answer", UNUSABLE.values(), ids=UNUSABLE.keys())
    async def test_an_unusable_answer_owes_the_alerts_and_does_not_fail_the_pass(
        self, db_session, tenant, alerter, notifier, answer
    ):
        """A non-answer names no environment: unreachable, not mismatched (#165)."""
        notifier.health.respond(**answer)
        monitor = await _save(db_session, tenant)
        report = await sweep_monitors(db_session, alerter, NOW)
        assert report.notifier_ok is False
        assert report.owed == [str(monitor.id)]
        assert monitor.state == MonitorState.MISSING
        assert not notifier.dispatch.called
