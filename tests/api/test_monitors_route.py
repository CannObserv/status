"""Route-level tests for /api/v1/monitors and its check-in (spec § The check-in).

Ported from notifier's tests where the behaviour is notifier's; new where
co-status differs: alerts leave through a fake notifier (``notifier``
fixture) and every dispatch it received is asserted on, and each state change
leaves a ``monitor_events`` row.
"""

import asyncio
import json
import secrets
from datetime import UTC, datetime, timedelta

import httpx2
import pytest
from sqlalchemy import func, insert, select, text, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql.asyncpg import AsyncAdapt_asyncpg_dbapi
from sqlalchemy.exc import IntegrityError
from ulid import ULID

from src.api.deps import get_alerter
from src.api.main import app
from src.api.routes.monitors import _fault_report_query, _name_taken, _with_notices
from src.api.schemas import types
from src.api.schemas.types import MAX_DEPTH
from src.core import alerting
from src.core.alerting import cleared_key, recovery_key
from src.core.api_keys import mint
from src.core.models import MonitorEvent, Tenant
from src.core.models.monitor import Monitor
from src.core.monitors import CLEARED_BODY, CLEARED_TITLE, RECOVERY_BODY, RECOVERY_TITLE
from tests.conftest import CHANNELS, UNUSABLE

HEADER = "X-API-Key"


@pytest.fixture
def headers(api_key) -> dict[str, str]:
    raw_key, _ = api_key
    return {HEADER: raw_key}


async def _create(api, headers, **overrides) -> dict:
    payload = {
        "name": f"m-{secrets.token_hex(4)}",
        "interval_seconds": 600,
        "grace_seconds": 1200,
        "channel_ids": CHANNELS,
        "title_template": "T {{ source }}",
        "body_template": "B",
    }
    payload.update(overrides)
    response = await api.post("/api/v1/monitors", headers=headers, json=payload)
    assert response.status_code == 201, response.text
    return response.json()


@pytest.fixture
async def monitor(api, headers) -> dict:
    return await _create(api, headers)


async def _row(db_session, monitor_id: str) -> Monitor:
    result = await db_session.execute(select(Monitor).where(Monitor.id == monitor_id))
    row = result.scalar_one()
    await db_session.refresh(row)
    return row


async def _events(db_session, monitor_id: str) -> list[MonitorEvent]:
    result = await db_session.execute(
        select(MonitorEvent).where(MonitorEvent.monitor_id == monitor_id).order_by(MonitorEvent.at)
    )
    return list(result.scalars().all())


async def _make_missing(db_session, monitor_id: str) -> None:
    row = await _row(db_session, monitor_id)
    row.state = "missing"
    row.last_alert_at = datetime.now(UTC) - timedelta(hours=2)
    row.last_checkin_at = datetime.now(UTC) - timedelta(hours=3)
    await db_session.flush()


def _checkin(api, headers, monitor, **body):
    return api.post(f"/api/v1/monitors/{monitor['id']}/checkin", headers=headers, json=body)


class TestCreate:
    async def test_creates_a_monitor_in_the_pending_state(self, api, headers):
        created = await _create(api, headers)
        assert created["state"] == "pending"
        assert created["channel_ids"] == CHANNELS
        assert "template_id" not in created

    async def test_reports_the_deadline_it_will_be_judged_against(self, api, headers):
        created = await _create(api, headers)
        deadline = datetime.fromisoformat(created["next_deadline_at"])
        born = datetime.fromisoformat(created["created_at"])
        assert deadline - born == timedelta(seconds=1800)

    async def test_rejects_a_channel_notifier_does_not_have(self, api, headers):
        """co-status cannot hold a foreign key to notifier's channels, so it
        asks notifier on every write (spec § Data model)."""
        stranger = str(ULID())
        response = await api.post(
            "/api/v1/monitors",
            headers=headers,
            json={
                "name": "m",
                "interval_seconds": 600,
                "channel_ids": [CHANNELS[0], stranger],
                "title_template": "T",
                "body_template": "B",
            },
        )
        assert response.status_code == 422
        assert stranger in response.text

    async def test_cannot_check_channels_while_notifier_is_down(self, api, headers, notifier):
        notifier.channels.mock(side_effect=httpx2.ConnectError("refused"))
        response = await api.post(
            "/api/v1/monitors",
            headers=headers,
            json={
                "name": "m",
                "interval_seconds": 600,
                "channel_ids": CHANNELS,
                "title_template": "T",
                "body_template": "B",
            },
        )
        assert response.status_code == 503

    @pytest.mark.parametrize("answer", UNUSABLE.values(), ids=UNUSABLE.keys())
    async def test_cannot_check_channels_against_an_unusable_answer(
        self, api, headers, notifier, answer
    ):
        """Unverified, not unknown and not a 500 (#165)."""
        notifier.channels.respond(**answer)
        response = await api.post(
            "/api/v1/monitors",
            headers=headers,
            json={
                "name": "m",
                "interval_seconds": 600,
                "channel_ids": CHANNELS,
                "title_template": "T",
                "body_template": "B",
            },
        )
        assert response.status_code == 503

    async def test_cannot_check_channels_without_a_notifier_key(self, client, headers):
        app.dependency_overrides[get_alerter] = lambda: None
        try:
            response = await client.post(
                "/api/v1/monitors",
                headers=headers,
                json={
                    "name": "m",
                    "interval_seconds": 600,
                    "channel_ids": CHANNELS,
                    "title_template": "T",
                    "body_template": "B",
                },
            )
        finally:
            app.dependency_overrides.pop(get_alerter, None)
        assert response.status_code == 503

    async def test_refuses_a_template_id(self, api, headers):
        """co-status stores no templates (spec D5)."""
        response = await api.post(
            "/api/v1/monitors",
            headers=headers,
            json={
                "name": "m",
                "interval_seconds": 600,
                "template_id": str(ULID()),
                "title_template": "T",
                "body_template": "B",
            },
        )
        assert response.status_code == 422
        assert "template_id" in response.text

    @pytest.mark.parametrize("missing", ["title_template", "body_template"])
    async def test_rejects_a_monitor_with_no_way_to_render_a_report(self, api, headers, missing):
        payload = {
            "name": "m",
            "interval_seconds": 600,
            "title_template": "T",
            "body_template": "B",
        }
        payload.pop(missing)
        response = await api.post("/api/v1/monitors", headers=headers, json=payload)
        assert response.status_code == 422

    async def test_rejects_a_non_positive_interval(self, api, headers):
        response = await api.post(
            "/api/v1/monitors",
            headers=headers,
            json={"name": "m", "interval_seconds": 0, "title_template": "T", "body_template": "B"},
        )
        assert response.status_code == 422

    async def test_rejects_a_duplicate_name_within_the_tenant(self, api, headers):
        await _create(api, headers, name="twice")
        response = await api.post(
            "/api/v1/monitors",
            headers=headers,
            json={
                "name": "twice",
                "interval_seconds": 60,
                "title_template": "T",
                "body_template": "B",
            },
        )
        assert response.status_code == 409


class TestReadUpdateDelete:
    async def test_lists_only_the_calling_tenants_monitors(self, api, headers, monitor):
        listed = (await api.get("/api/v1/monitors", headers=headers)).json()
        assert [m["id"] for m in listed] == [monitor["id"]]

    async def test_fetches_one(self, api, headers, monitor):
        response = await api.get(f"/api/v1/monitors/{monitor['id']}", headers=headers)
        assert response.json()["name"] == monitor["name"]

    async def test_says_whether_its_last_alert_was_delivered(
        self, api, headers, monitor, db_session
    ):
        """Accepted is not delivered (#6): the owner can see it without the journal."""
        row = await _row(db_session, monitor["id"])
        row.last_alert_status = "partial"
        await db_session.flush()
        response = await api.get(f"/api/v1/monitors/{monitor['id']}", headers=headers)
        assert response.json()["last_alert_status"] == "partial"

    async def test_unknown_id_is_404(self, api, headers):
        assert (await api.get(f"/api/v1/monitors/{ULID()}", headers=headers)).status_code == 404

    async def test_malformed_id_is_422(self, api, headers):
        assert (await api.get("/api/v1/monitors/not-a-ulid", headers=headers)).status_code == 422

    async def test_pausing_and_resuming_are_recorded(self, api, headers, monitor, db_session):
        """Planned downtime must not read as an outage in future uptime
        figures, and cannot be reconstructed later (spec § Data model)."""
        url = f"/api/v1/monitors/{monitor['id']}"
        assert (await api.patch(url, headers=headers, json={"enabled": False})).json()[
            "enabled"
        ] is False
        await api.patch(url, headers=headers, json={"enabled": False})  # no change, no event
        await api.patch(url, headers=headers, json={"enabled": True})
        kinds = [e.kind for e in await _events(db_session, monitor["id"])]
        assert kinds == ["paused", "resumed"]

    async def test_enabling_a_pending_monitor_keeps_its_creation_deadline(
        self, api, headers, db_session
    ):
        """A monitor enabled before its first check-in is judged from
        ``created_at``, not from the PATCH (#37)."""
        created = await _create(api, headers, enabled=False)
        url = f"/api/v1/monitors/{created['id']}"
        enabled = (await api.patch(url, headers=headers, json={"enabled": True})).json()
        assert (enabled["enabled"], enabled["state"]) == (True, "pending")
        assert enabled["created_at"] == created["created_at"]
        assert enabled["next_deadline_at"] == created["next_deadline_at"]
        assert [e.kind for e in await _events(db_session, created["id"])] == ["resumed"]

    async def test_update_rejects_a_channel_notifier_does_not_have(self, api, headers, monitor):
        response = await api.patch(
            f"/api/v1/monitors/{monitor['id']}",
            headers=headers,
            json={"channel_ids": [str(ULID())]},
        )
        assert response.status_code == 422

    async def test_update_refuses_a_template_id(self, api, headers, monitor):
        response = await api.patch(
            f"/api/v1/monitors/{monitor['id']}", headers=headers, json={"template_id": str(ULID())}
        )
        assert response.status_code == 422

    async def test_renaming_onto_a_taken_name_is_409(self, api, headers, monitor):
        other = await _create(api, headers)
        response = await api.patch(
            f"/api/v1/monitors/{other['id']}", headers=headers, json={"name": monitor["name"]}
        )
        assert response.status_code == 409

    async def test_deletes(self, api, headers, monitor):
        url = f"/api/v1/monitors/{monitor['id']}"
        assert (await api.delete(url, headers=headers)).status_code == 204
        assert (await api.get(url, headers=headers)).status_code == 404


class TestCheckin:
    """Every tick, findings or not — the arrival is the signal."""

    async def test_a_clean_report_resets_the_timer_and_sends_nothing(
        self, api, headers, monitor, notifier
    ):
        response = await _checkin(api, headers, monitor, status="ok", variables={"n": 0})
        assert response.status_code == 202, response.text
        assert response.json()["state"] == "ok"
        assert response.json()["dispatches"] == []
        assert not notifier.dispatch.called
        assert not notifier.preview.called  # an ok heartbeat is never checked

    async def test_status_defaults_to_ok(self, api, headers, monitor):
        response = await _checkin(api, headers, monitor)
        assert response.status_code == 202
        assert response.json()["state"] == "ok"

    async def test_the_checkin_advances_the_deadline(self, api, headers, monitor):
        body = (await _checkin(api, headers, monitor)).json()
        checked_in = datetime.fromisoformat(body["last_checkin_at"])
        deadline = datetime.fromisoformat(body["next_deadline_at"])
        assert deadline - checked_in == timedelta(seconds=1800)

    async def test_the_first_checkin_is_recorded_once(self, api, headers, monitor, db_session):
        await _checkin(api, headers, monitor)
        await _checkin(api, headers, monitor)
        assert [e.kind for e in await _events(db_session, monitor["id"])] == ["first_checkin"]

    async def test_an_alert_report_goes_to_notifier_inline(
        self, api, headers, monitor, notifier, db_session
    ):
        """co-status never renders Jinja: the consumer's templates and its
        variables go to /dispatch as they are (spec D5)."""
        response = await _checkin(
            api,
            headers,
            monitor,
            status="alert",
            variables={"source": "co-broker"},
            metadata={"run": "7"},
        )
        assert response.status_code == 202, response.text
        (sent,) = notifier.dispatched()
        assert sent["title_template"] == "T {{ source }}"
        assert sent["variables"] == {"source": "co-broker"}
        assert sent["channel_ids"] == CHANNELS
        assert "idempotency_key" not in sent  # a report is never replayed
        assert sent["metadata"] == {"run": "7", "monitor_id": monitor["id"], "reason": "report"}
        (dispatch,) = response.json()["dispatches"]
        assert dispatch["rendered_title"] == "T {{ source }}"
        events = await _events(db_session, monitor["id"])
        assert [e.kind for e in events] == ["first_checkin", "alert"]
        assert events[-1].dispatch_id == dispatch["id"]

    async def test_an_alert_still_counts_as_a_checkin(self, api, headers, monitor):
        body = (
            await _checkin(api, headers, monitor, status="alert", variables={"source": "x"})
        ).json()
        assert body["state"] == "ok"
        assert body["last_checkin_at"] is not None

    async def test_the_whole_report_is_kept_verbatim(self, api, headers, monitor):
        report = {
            "source": "co-broker",
            "finding_count": 1,
            "findings": [{"check": "dlq", "subject": "content.fetch.dlq", "message": "depth 12"}],
        }
        await _checkin(api, headers, monitor, status="alert", variables=report)
        fetched = await api.get(f"/api/v1/monitors/{monitor['id']}", headers=headers)
        assert fetched.json()["last_variables"] == report

    async def test_a_report_notifier_cannot_render_is_422_and_changes_nothing(
        self, api, headers, monitor, notifier, db_session
    ):
        """Today's behaviour, moved: the render check is notifier's preview."""
        notifier.preview.respond(json={"error": "'source' is undefined", "error_section": "title"})
        response = await _checkin(api, headers, monitor, status="alert", variables={})
        assert response.status_code == 422
        assert "title" in response.text
        row = await _row(db_session, monitor["id"])
        assert row.state == "pending"
        assert row.last_checkin_at is None
        assert (row.fault_since, row.fault_key) == (None, None)
        assert not notifier.dispatch.called

    async def test_checkin_on_an_unknown_monitor_is_404(self, api, headers):
        response = await api.post(f"/api/v1/monitors/{ULID()}/checkin", headers=headers, json={})
        assert response.status_code == 404

    async def test_rejects_an_unknown_status(self, api, headers, monitor):
        response = await _checkin(api, headers, monitor, status="degraded")
        assert response.status_code == 422

    async def test_a_disabled_monitor_still_records_and_reports(
        self, api, headers, monitor, notifier, db_session
    ):
        """``enabled`` gates the sweep only. The cutover imports a monitor
        disabled and switches the consumer onto it, so its check-ins and
        reports must land (spec § Cutover)."""
        await api.patch(
            f"/api/v1/monitors/{monitor['id']}", headers=headers, json={"enabled": False}
        )
        response = await _checkin(api, headers, monitor, status="alert", variables={"source": "x"})
        assert response.status_code == 202
        assert len(notifier.dispatched()) == 1
        assert (await _row(db_session, monitor["id"])).last_checkin_at is not None


class TestWhenNotifierFails:
    """The check-in is always recorded and always answered (spec § alerting.py)."""

    async def test_an_unreachable_notifier_still_records_the_checkin(
        self, api, headers, monitor, notifier, db_session
    ):
        notifier.dispatch.mock(side_effect=httpx2.ConnectError("refused"))
        response = await _checkin(api, headers, monitor, status="alert", variables={"source": "x"})
        assert response.status_code == 202
        assert response.json()["dispatches"] == []
        row = await _row(db_session, monitor["id"])
        assert row.last_checkin_at is not None
        alert = (await _events(db_session, monitor["id"]))[-1]
        assert (alert.kind, alert.dispatch_id, alert.dispatch_status) == (
            "alert",
            None,
            "not_accepted",
        )

    async def test_a_preview_that_cannot_reach_notifier_sends_no_report(
        self, api, headers, monitor, notifier, db_session
    ):
        """Unchecked is not rejected: the check-in lands, the report does not,
        and its event says so (#19)."""
        notifier.preview.mock(side_effect=httpx2.ConnectError("refused"))
        response = await _checkin(api, headers, monitor, status="alert", variables={"source": "x"})
        assert response.status_code == 202
        assert not notifier.dispatch.called
        alert = (await _events(db_session, monitor["id"]))[-1]
        assert (alert.kind, alert.dispatch_id, alert.dispatch_status) == (
            "alert",
            None,
            "not_accepted",
        )

    @pytest.mark.parametrize("probe", ["health", "preview"])
    @pytest.mark.parametrize("answer", UNUSABLE.values(), ids=UNUSABLE.keys())
    async def test_an_unusable_probe_answer_still_records_the_checkin(
        self, api, headers, monitor, notifier, db_session, probe, answer
    ):
        """A 500 with nothing recorded wherever the SDK raised past the probe
        (#165): on notifier-client 0.5.0 every one of these; on 0.4.0 a preview
        answer, and a redirect with a page."""
        getattr(notifier, probe).respond(**answer)
        response = await _checkin(api, headers, monitor, status="alert", variables={"source": "x"})
        assert response.status_code == 202
        assert not notifier.dispatch.called
        assert (await _row(db_session, monitor["id"])).last_checkin_at is not None
        alert = (await _events(db_session, monitor["id"]))[-1]
        assert (alert.kind, alert.dispatch_id, alert.dispatch_status) == (
            "alert",
            None,
            "not_accepted",
        )

    async def test_an_unusable_dispatch_answer_still_records_the_checkin(
        self, api, headers, monitor, notifier, db_session
    ):
        """Was a 500 with nothing recorded on notifier-client 0.4.0 (#165)."""
        notifier.dispatch.respond(202, json={})
        response = await _checkin(api, headers, monitor, status="alert", variables={"source": "x"})
        assert response.status_code == 202
        assert response.json()["dispatches"] == []
        alert = (await _events(db_session, monitor["id"]))[-1]
        assert (alert.kind, alert.dispatch_id, alert.dispatch_status) == (
            "alert",
            None,
            "not_accepted",
        )

    async def test_a_notifier_in_the_wrong_environment_is_sent_nothing(
        self, api, headers, monitor, notifier, db_session
    ):
        notifier.health.respond(json={"status": "ok", "environment": "production"})
        response = await _checkin(api, headers, monitor, status="alert", variables={"source": "x"})
        assert response.status_code == 202
        assert not notifier.dispatch.called
        assert (await _row(db_session, monitor["id"])).last_checkin_at is not None

    async def test_a_slow_notifier_is_cut_off_and_the_checkin_still_lands(
        self, api, headers, monitor, notifier, db_session, monkeypatch
    ):
        monkeypatch.setattr(alerting, "REQUEST_BUDGET_SECONDS", 0.05)

        async def slow(request):
            await asyncio.sleep(1)
            return httpx2.Response(202)

        notifier.dispatch.mock(side_effect=slow)
        response = await _checkin(api, headers, monitor, status="alert", variables={"source": "x"})
        assert response.status_code == 202
        assert response.json()["dispatches"] == []
        assert (await _row(db_session, monitor["id"])).last_checkin_at is not None
        alert = (await _events(db_session, monitor["id"]))[-1]
        assert (alert.dispatch_id, alert.dispatch_status) == (None, "not_accepted")

    async def test_without_a_notifier_key_the_checkin_still_lands(
        self, client, headers, alerter, db_session
    ):
        """A unit missing its credential cannot start (D13); a hand-run
        process can, and must still record what arrives. The report it could
        not send is lost too (#19)."""
        app.dependency_overrides[get_alerter] = lambda: alerter
        created = await _create(client, headers)
        app.dependency_overrides[get_alerter] = lambda: None
        try:
            response = await _checkin(client, headers, created, status="alert", variables={"a": 1})
        finally:
            app.dependency_overrides.pop(get_alerter, None)
        assert response.status_code == 202
        assert (await _row(db_session, created["id"])).last_checkin_at is not None
        alert = (await _events(db_session, created["id"]))[-1]
        assert (alert.kind, alert.dispatch_status) == ("alert", "not_accepted")


class TestRecovery:
    async def test_a_missing_monitor_that_reports_again_announces_it(
        self, api, headers, monitor, notifier, db_session
    ):
        await _make_missing(db_session, monitor["id"])
        expected_key = recovery_key(await _row(db_session, monitor["id"]))

        body = (await _checkin(api, headers, monitor)).json()

        assert body["previous_state"] == "missing"
        assert body["state"] == "ok"
        (sent,) = notifier.dispatched()
        assert sent["title_template"] == RECOVERY_TITLE
        assert sent["variables"]["name"] == monitor["name"]
        assert sent["idempotency_key"] == expected_key
        assert sent["metadata"] == {"monitor_id": monitor["id"], "reason": "recovered"}
        recovered = (await _events(db_session, monitor["id"]))[-1]
        assert recovered.kind == "recovered"
        assert recovered.dispatch_id == body["dispatches"][0]["id"]

    async def test_recovery_and_findings_are_two_separate_notifications(
        self, api, headers, monitor, notifier, db_session
    ):
        """'It is back' and 'here is what it found' are different facts."""
        await _make_missing(db_session, monitor["id"])
        response = await _checkin(api, headers, monitor, status="alert", variables={"source": "x"})
        reasons = [d["metadata"]["reason"] for d in notifier.dispatched()]
        assert reasons == ["recovered", "report"]
        assert len(response.json()["dispatches"]) == 2

    async def test_a_due_redelivery_is_left_to_the_sweep(
        self, api, headers, monitor, notifier, db_session
    ):
        """One redelivery can take ~8 s per failed channel: past a check-in's budget (#10)."""
        await _make_missing(db_session, monitor["id"])
        row = await _row(db_session, monitor["id"])
        row.last_alert_status = "failed"
        row.last_alert_dispatch_id = "01J0000000000000000000DISP"
        row.last_alert_redeliver_at = datetime.now(UTC) - timedelta(minutes=1)
        await db_session.flush()

        await _checkin(api, headers, monitor)

        assert notifier.redelivered() == []


class TestDeliveryStatus:
    """Accepted is not delivered (#8): each notice's event keeps notifier's
    delivery status beside its dispatch id, for the next sweep to surface."""

    @pytest.mark.parametrize("status", ["succeeded", "failed", "partial"])
    async def test_a_report_keeps_its_delivery_status(
        self, api, headers, monitor, notifier, db_session, status
    ):
        notifier.delivering(status)
        response = await _checkin(api, headers, monitor, status="alert", variables={"source": "x"})
        assert response.status_code == 202
        (sent,) = response.json()["dispatches"]
        assert sent["status"] == status
        alert = (await _events(db_session, monitor["id"]))[-1]
        assert (alert.kind, alert.dispatch_id, alert.dispatch_status) == (
            "alert",
            sent["id"],
            status,
        )

    @pytest.mark.parametrize("status", ["succeeded", "failed", "partial"])
    async def test_a_recovery_keeps_its_delivery_status(
        self, api, headers, monitor, notifier, db_session, status
    ):
        await _make_missing(db_session, monitor["id"])
        notifier.delivering(status)
        response = await _checkin(api, headers, monitor)
        (sent,) = response.json()["dispatches"]
        recovered = (await _events(db_session, monitor["id"]))[-1]
        assert (recovered.kind, recovered.dispatch_id, recovered.dispatch_status) == (
            "recovered",
            sent["id"],
            status,
        )

    async def test_recovery_and_report_each_keep_their_own(
        self, api, headers, monitor, notifier, db_session
    ):
        """The one request that writes two events with dispatches (CR 3)."""
        await _make_missing(db_session, monitor["id"])
        notifier.delivering(recovered="succeeded", report="failed")
        response = await _checkin(api, headers, monitor, status="alert", variables={"source": "x"})
        recovery, report = response.json()["dispatches"]
        events = {e.kind: e for e in await _events(db_session, monitor["id"])}
        assert (events["recovered"].dispatch_id, events["recovered"].dispatch_status) == (
            recovery["id"],
            "succeeded",
        )
        assert (events["alert"].dispatch_id, events["alert"].dispatch_status) == (
            report["id"],
            "failed",
        )


async def _open_fault(
    db_session, monitor_id: str, *, report: tuple[timedelta, str] | None, key=None
) -> None:
    """A fault open since a day ago, its latest report *report* = (age, status) ago."""
    now = datetime.now(UTC)
    row = await _row(db_session, monitor_id)
    row.state = "ok"
    row.last_status = "alert"
    row.last_checkin_at = now - timedelta(minutes=5)
    row.fault_since = now - timedelta(days=1)
    row.fault_key = key
    if report is not None:
        age, status = report
        db_session.add(
            MonitorEvent(monitor_id=monitor_id, kind="alert", at=now - age, dispatch_status=status)
        )
    await db_session.flush()


def _calls(notifier) -> int:
    """Every request notifier received, of any kind."""
    return len(notifier.mock.calls)


class TestFaults:
    """One report per fault, a reminder per renotify, a notice when it clears
    (#28). A suppressed ``alert`` is still recorded, and costs notifier nothing."""

    async def test_a_repeat_inside_a_fault_is_recorded_and_suppressed(
        self, api, headers, monitor, notifier, db_session
    ):
        await _checkin(api, headers, monitor, status="alert", variables={"source": "x"})
        before = _calls(notifier)

        response = await _checkin(api, headers, monitor, status="alert", variables={"source": "y"})

        assert response.status_code == 202
        assert response.json()["dispatches"] == []
        assert _calls(notifier) == before  # no health, preview or dispatch
        events = await _events(db_session, monitor["id"])
        assert [(e.kind, e.dispatch_status) for e in events] == [
            ("first_checkin", None),
            ("alert", "succeeded"),
            ("alert", None),
        ]
        row = await _row(db_session, monitor["id"])
        assert row.last_variables == {"source": "y"}  # recorded all the same

    async def test_the_fault_opens_with_its_first_alert(self, api, headers, monitor, db_session):
        body = (
            await _checkin(
                api, headers, monitor, status="alert", metadata={"fault": {"kind": "lag"}}
            )
        ).json()
        row = await _row(db_session, monitor["id"])
        assert row.fault_since == datetime.fromisoformat(body["last_checkin_at"])
        assert row.fault_key == {"kind": "lag"}

    async def test_another_fault_key_reports_at_once(
        self, api, headers, monitor, notifier, db_session
    ):
        """The consumer's opt-in (F2): processor's ``lag`` → ``off_main``."""
        await _checkin(api, headers, monitor, status="alert", metadata={"fault": "lag"})
        first = (await _row(db_session, monitor["id"])).fault_since
        response = await _checkin(
            api, headers, monitor, status="alert", metadata={"fault": "off_main"}
        )
        assert len(response.json()["dispatches"]) == 1
        assert [d["metadata"]["fault"] for d in notifier.dispatched()] == ["lag", "off_main"]
        row = await _row(db_session, monitor["id"])
        assert row.fault_key == "off_main"
        assert row.fault_since > first

    async def test_the_same_fault_key_is_the_same_fault(self, api, headers, monitor, notifier):
        for _ in range(3):
            await _checkin(api, headers, monitor, status="alert", metadata={"fault": "lag"})
        assert len(notifier.dispatched()) == 1

    @pytest.mark.parametrize(("ago", "sent"), [(58, True), (57, False)], ids=["due", "early"])
    async def test_a_reminder_goes_on_the_checkin_nearest_renotify(
        self, api, headers, notifier, db_session, ago, sent
    ):
        """co-observo-live: 300 s ticks, hourly renotify. Due from 3450 s."""
        created = await _create(api, headers, interval_seconds=300, renotify_seconds=3600)
        await _open_fault(db_session, created["id"], report=(timedelta(minutes=ago), "succeeded"))
        response = await _checkin(api, headers, created, status="alert")
        assert len(response.json()["dispatches"]) == int(sent)
        assert len(notifier.dispatched()) == int(sent)

    @pytest.mark.parametrize("status", ["not_accepted", "failed"])
    async def test_a_report_nobody_heard_is_resent(
        self, api, headers, monitor, notifier, db_session, status
    ):
        """Late, never lost (F4), with the variables of the check-in that sends it."""
        await _open_fault(db_session, monitor["id"], report=(timedelta(minutes=10), status))
        response = await _checkin(
            api, headers, monitor, status="alert", variables={"source": "now"}
        )
        (sent,) = notifier.dispatched()
        assert sent["variables"] == {"source": "now"}
        assert len(response.json()["dispatches"]) == 1

    async def test_a_partial_report_was_heard(self, api, headers, monitor, notifier, db_session):
        await _open_fault(db_session, monitor["id"], report=(timedelta(minutes=10), "partial"))
        await _checkin(api, headers, monitor, status="alert")
        assert not notifier.dispatch.called

    async def test_a_preview_failure_at_the_crossing_is_resent_next_tick(
        self, api, headers, monitor, notifier, db_session
    ):
        notifier.preview.mock(side_effect=httpx2.ConnectError("refused"))
        await _checkin(api, headers, monitor, status="alert", variables={"source": "x"})
        notifier.preview.mock(side_effect=None)
        notifier.preview.respond(json={"title": "t", "body": "b"})

        response = await _checkin(api, headers, monitor, status="alert", variables={"source": "x"})

        assert len(response.json()["dispatches"]) == 1
        events = await _events(db_session, monitor["id"])
        assert [e.dispatch_status for e in events if e.kind == "alert"] == [
            "not_accepted",
            "succeeded",
        ]

    async def test_an_ok_clears_the_fault_and_says_so(
        self, api, headers, monitor, notifier, db_session
    ):
        await _checkin(api, headers, monitor, status="alert", variables={"source": "x"})
        expected_key = cleared_key(await _row(db_session, monitor["id"]))

        response = await _checkin(api, headers, monitor, status="ok")

        (dispatch,) = response.json()["dispatches"]
        sent = notifier.dispatched()[-1]
        assert sent["title_template"] == CLEARED_TITLE
        assert sent["variables"]["name"] == monitor["name"]
        assert sent["idempotency_key"] == expected_key
        assert sent["metadata"] == {"monitor_id": monitor["id"], "reason": "cleared"}
        cleared = (await _events(db_session, monitor["id"]))[-1]
        assert (cleared.kind, cleared.dispatch_id, cleared.dispatch_status) == (
            "cleared",
            dispatch["id"],
            "succeeded",
        )
        row = await _row(db_session, monitor["id"])
        assert (row.fault_since, row.fault_key) == (None, None)

    async def test_the_next_alert_after_a_clear_is_a_new_fault(
        self, api, headers, monitor, notifier
    ):
        for status in ("alert", "ok", "alert"):
            await _checkin(api, headers, monitor, status=status)
        reasons = [d["metadata"]["reason"] for d in notifier.dispatched()]
        assert reasons == ["report", "cleared", "report"]

    async def test_a_cleared_notice_notifier_refuses_is_not_accepted(
        self, api, headers, monitor, notifier, db_session
    ):
        await _checkin(api, headers, monitor, status="alert")
        notifier.refusing("cleared")
        response = await _checkin(api, headers, monitor, status="ok")
        assert response.json()["dispatches"] == []
        cleared = (await _events(db_session, monitor["id"]))[-1]
        assert (cleared.kind, cleared.dispatch_status) == ("cleared", "not_accepted")
        assert (await _row(db_session, monitor["id"])).fault_since is None

    async def test_an_ok_with_no_fault_open_sends_nothing(self, api, headers, monitor, notifier):
        await _checkin(api, headers, monitor, status="ok")
        await _checkin(api, headers, monitor, status="ok")
        assert _calls(notifier) == 1  # creation's channel check only

    async def test_a_monitor_with_no_channels_tracks_the_fault_and_owes_nothing(
        self, api, headers, notifier, db_session
    ):
        created = await _create(api, headers, channel_ids=[])
        await _checkin(api, headers, created, status="alert")
        assert (await _row(db_session, created["id"])).fault_since is not None
        await _checkin(api, headers, created, status="ok")
        assert _calls(notifier) == 0
        events = await _events(db_session, created["id"])
        assert [(e.kind, e.dispatch_status) for e in events] == [
            ("first_checkin", None),
            ("alert", None),
            ("cleared", None),
        ]

    async def test_a_disabled_monitor_is_suppressed_alike(self, api, headers, monitor, notifier):
        await api.patch(
            f"/api/v1/monitors/{monitor['id']}", headers=headers, json={"enabled": False}
        )
        for _ in range(2):
            await _checkin(api, headers, monitor, status="alert")
        assert len(notifier.dispatched()) == 1


class TestFaultsAndOutages:
    """Silence never ends a fault (F7): every fault reported gets its end."""

    async def _alert_then_silence(self, api, headers, monitor, db_session) -> None:
        await _checkin(api, headers, monitor, status="alert", metadata={"fault": "lag"})
        await _make_missing(db_session, monitor["id"])

    async def test_back_with_ok_is_recovered_and_cleared(
        self, api, headers, monitor, notifier, db_session
    ):
        await self._alert_then_silence(api, headers, monitor, db_session)
        response = await _checkin(api, headers, monitor, status="ok")
        reasons = [d["metadata"]["reason"] for d in notifier.dispatched()]
        assert reasons == ["report", "recovered", "cleared"]
        assert len(response.json()["dispatches"]) == 2

    async def test_back_in_the_same_fault_is_recovered_only(
        self, api, headers, monitor, notifier, db_session
    ):
        await self._alert_then_silence(api, headers, monitor, db_session)
        response = await _checkin(api, headers, monitor, status="alert", metadata={"fault": "lag"})
        reasons = [d["metadata"]["reason"] for d in notifier.dispatched()]
        assert reasons == ["report", "recovered"]
        assert len(response.json()["dispatches"]) == 1
        assert (await _row(db_session, monitor["id"])).fault_since is not None

    async def test_back_with_another_fault_is_recovered_and_reported(
        self, api, headers, monitor, notifier, db_session
    ):
        await self._alert_then_silence(api, headers, monitor, db_session)
        response = await _checkin(
            api, headers, monitor, status="alert", metadata={"fault": "off_main"}
        )
        reasons = [d["metadata"]["reason"] for d in notifier.dispatched()]
        assert reasons == ["report", "recovered", "report"]
        assert len(response.json()["dispatches"]) == 2


def _post_raw(api, headers, url: str, body: str | bytes, method: str = "POST"):
    """Send *body* as written: httpx's own encoder refuses ``NaN`` and a lone
    surrogate, a client's may not."""
    return api.request(
        method, url, headers={**headers, "Content-Type": "application/json"}, content=body
    )


async def _assert_untouched(db_session, monitor, notifier) -> None:
    """Nothing written and nothing sent: not the row, an event, preview or dispatch."""
    row = await _row(db_session, monitor["id"])
    assert (row.state, row.last_checkin_at, row.last_status) == ("pending", None, None)
    assert row.last_variables == {}
    assert (row.fault_since, row.fault_key) == (None, None)
    assert await _events(db_session, monitor["id"]) == []
    assert not notifier.preview.called
    assert not notifier.dispatch.called


class TestNonFiniteNumbers:
    """``NaN``, ``Infinity`` and ``-Infinity`` are not JSON (RFC 8259 § 6), but
    Python's parser takes them. Each is a 422 naming the field, before anything
    is written or sent (#31): Postgres ``jsonb`` and httpx's encoder both refuse
    them, which was a 500 and a check-in never recorded."""

    async def test_a_nan_fault_key_is_422_and_records_nothing(
        self, api, headers, monitor, notifier, db_session
    ):
        """The issue's first body: was httpx's ValueError on the way to preview."""
        response = await _post_raw(
            api,
            headers,
            f"/api/v1/monitors/{monitor['id']}/checkin",
            '{"status":"alert","metadata":{"fault":NaN}}',
        )
        assert response.status_code == 422, response.text
        (error,) = response.json()["detail"]
        assert error["loc"] == ["body", "metadata"]
        assert "metadata.fault" in error["msg"]
        await _assert_untouched(db_session, monitor, notifier)

    async def test_a_nan_variable_is_422_and_records_nothing(
        self, api, headers, monitor, notifier, db_session
    ):
        """The issue's second body: was Postgres refusing ``last_variables``."""
        response = await _post_raw(
            api,
            headers,
            f"/api/v1/monitors/{monitor['id']}/checkin",
            '{"status":"ok","variables":{"x":NaN}}',
        )
        assert response.status_code == 422, response.text
        (error,) = response.json()["detail"]
        assert error["loc"] == ["body", "variables"]
        assert "variables.x" in error["msg"]
        await _assert_untouched(db_session, monitor, notifier)

    @pytest.mark.parametrize(
        ("body", "field", "path"),
        [
            # An alert on a new monitor reaches every sink: preview and dispatch
            # (variables, metadata), the row (last_variables, fault_key) and the
            # first_checkin and alert events.
            ('{"status":"alert","variables":{"source":NaN}}', "variables", "variables.source"),
            (
                '{"status":"alert","variables":{"findings":[{"depth":Infinity}]}}',
                "variables",
                "variables.findings[0].depth",
            ),
            ('{"status":"alert","metadata":{"run":-Infinity}}', "metadata", "metadata.run"),
            ('{"status":"alert","metadata":{"fault":[1,NaN]}}', "metadata", "metadata.fault[1]"),
            # Valid JSON, but past a double's range: Python reads it as inf.
            ('{"status":"alert","variables":{"big":1e400}}', "variables", "variables.big"),
        ],
    )
    async def test_reaches_no_sink(
        self, api, headers, monitor, notifier, db_session, body, field, path
    ):
        response = await _post_raw(api, headers, f"/api/v1/monitors/{monitor['id']}/checkin", body)
        assert response.status_code == 422, response.text
        (error,) = response.json()["detail"]
        assert error["loc"] == ["body", field]
        assert path in error["msg"]
        await _assert_untouched(db_session, monitor, notifier)

    async def test_a_monitor_keeps_its_last_good_report(
        self, api, headers, monitor, notifier, db_session
    ):
        await _checkin(api, headers, monitor, status="alert", variables={"n": 1})
        before = _calls(notifier)
        response = await _post_raw(
            api,
            headers,
            f"/api/v1/monitors/{monitor['id']}/checkin",
            '{"status":"ok","variables":{"n":NaN}}',
        )
        assert response.status_code == 422
        assert _calls(notifier) == before
        row = await _row(db_session, monitor["id"])
        assert (row.last_status, row.last_variables) == ("alert", {"n": 1})
        assert row.fault_since is not None  # the 422 cleared nothing

    async def test_a_finite_float_is_recorded(self, api, headers, monitor, db_session):
        response = await _post_raw(
            api,
            headers,
            f"/api/v1/monitors/{monitor['id']}/checkin",
            '{"variables":{"a":1.5,"b":-0.0,"c":1e308}}',
        )
        assert response.status_code == 202, response.text
        row = await _row(db_session, monitor["id"])
        # jsonb keeps numbers as numeric: 1e308 comes back an int of equal value.
        assert {k: float(v) for k, v in row.last_variables.items()} == {
            "a": 1.5,
            "b": -0.0,
            "c": 1e308,
        }

    @pytest.mark.parametrize(
        "body",
        [
            '{"status":NaN}',
            "NaN",
            '{"variables":Infinity}',
        ],
    )
    async def test_a_non_finite_input_still_gets_its_422(
        self, api, headers, monitor, notifier, db_session, body
    ):
        """FastAPI's 422 echoes the input, and its JSON response refuses ``NaN``:
        rejected anywhere else in the body, it was a 500 too."""
        response = await _post_raw(api, headers, f"/api/v1/monitors/{monitor['id']}/checkin", body)
        assert response.status_code == 422, response.text
        await _assert_untouched(db_session, monitor, notifier)

    async def test_the_422_echoes_one_as_a_string(self, api, headers, monitor):
        response = await _post_raw(
            api, headers, f"/api/v1/monitors/{monitor['id']}/checkin", '{"status":-Infinity}'
        )
        (error,) = response.json()["detail"]
        assert (error["loc"], error["input"]) == (["body", "status"], "-Infinity")

    @pytest.mark.parametrize(
        "variables",
        [
            '{"x":' + "[" * 990 + "NaN" + "]" * 990 + "}",
            "[" * 990 + '"not an object"' + "]" * 990,
        ],
        ids=["nan", "wrong-type"],
    )
    async def test_a_422_too_deep_to_echo_is_still_a_422(
        self, api, headers, monitor, notifier, db_session, variables
    ):
        """Nested deeper than FastAPI's encoder can recurse from a handler, the
        422 leaves the input out rather than become a 500.

        990 sits in a window: under the C recursion limit ``json.loads`` parses
        within (about 10,000 on CPython 3.12), over the Python one
        ``jsonable_encoder`` recurses within (1,000). Should a Python upgrade
        move either, ``tests/api/test_validation.py`` still holds the fallback.
        """
        response = await _post_raw(
            api,
            headers,
            f"/api/v1/monitors/{monitor['id']}/checkin",
            '{"variables":' + variables + "}",
        )
        assert response.status_code == 422, response.text
        (error,) = response.json()["detail"]
        assert error["loc"] == ["body", "variables"]
        assert "input" not in error
        await _assert_untouched(db_session, monitor, notifier)

    @pytest.mark.parametrize(
        "body",
        [
            '{"name":"m","interval_seconds":NaN,"title_template":"T","body_template":"B"}',
            '{"name":"m","interval_seconds":60,"title_template":"T","body_template":"B",'
            '"extra":Infinity}',
        ],
    )
    async def test_create_refuses_one(self, api, headers, body):
        """No create field takes free-form JSON; a ``NaN`` is a 422 all the same."""
        response = await _post_raw(api, headers, "/api/v1/monitors", body)
        assert response.status_code == 422, response.text

    @pytest.mark.parametrize("body", ['{"grace_seconds":-Infinity}', '{"enabled":NaN}'])
    async def test_update_refuses_one(self, api, headers, monitor, body):
        response = await _post_raw(
            api, headers, f"/api/v1/monitors/{monitor['id']}", body, method="PATCH"
        )
        assert response.status_code == 422, response.text


def _nested(depth: int, leaf: str = "1") -> str:
    """*leaf* inside *depth* JSON arrays, as text."""
    return "[" * depth + leaf + "]" * depth


def _sent(route) -> dict:
    """The JSON body of the last request a fake notifier route received."""
    return json.loads(route.calls.last.request.content)


class TestUnstorableValues:
    """Valid JSON that a sink refuses (#33): Postgres cannot store ``\\u0000``
    in text or ``jsonb``, a lone surrogate is not Unicode text (Postgres and
    httpx's UTF-8 encoding refuse it), and nesting past MAX_DEPTH cannot be
    served back. Each was a 500, or a check-in recorded and every read of the
    monitor a 500. Now a 422 naming where, before anything is written or sent."""

    async def test_a_nul_variable_is_422_and_records_nothing(
        self, api, headers, monitor, notifier, db_session
    ):
        """The issue's first body: was Postgres refusing ``last_variables``."""
        response = await _post_raw(
            api,
            headers,
            f"/api/v1/monitors/{monitor['id']}/checkin",
            r'{"variables":{"x":"a\u0000b"}}',
        )
        assert response.status_code == 422, response.text
        (error,) = response.json()["detail"]
        assert error["loc"] == ["body", "variables"]
        assert error["msg"] == (
            r"Value error, variables.x contains \u0000: valid JSON, but Postgres cannot store it"
        )
        assert error["input"] == {"x": "a\x00b"}
        await _assert_untouched(db_session, monitor, notifier)

    async def test_a_nul_fault_key_is_422_and_records_nothing(
        self, api, headers, monitor, notifier, db_session
    ):
        """The issue's second body: was Postgres refusing ``fault_key``."""
        response = await _post_raw(
            api,
            headers,
            f"/api/v1/monitors/{monitor['id']}/checkin",
            r'{"status":"alert","metadata":{"fault":"\u0000"}}',
        )
        assert response.status_code == 422, response.text
        (error,) = response.json()["detail"]
        assert error["loc"] == ["body", "metadata"]
        assert error["msg"].startswith(r"Value error, metadata.fault contains \u0000")
        await _assert_untouched(db_session, monitor, notifier)

    async def test_a_lone_surrogate_variable_is_422_and_records_nothing(
        self, api, headers, monitor, notifier, db_session
    ):
        """The issue's third body: was Postgres refusing ``last_variables``.
        The 422 echoes the surrogate as its escape: UTF-8 cannot encode it."""
        response = await _post_raw(
            api,
            headers,
            f"/api/v1/monitors/{monitor['id']}/checkin",
            r'{"variables":{"x":"\ud800"}}',
        )
        assert response.status_code == 422, response.text
        (error,) = response.json()["detail"]
        assert error["loc"] == ["body", "variables"]
        assert error["msg"].startswith(
            r"Value error, variables.x contains \ud800, a lone surrogate"
        )
        assert error["input"] == {"x": r"\ud800"}
        await _assert_untouched(db_session, monitor, notifier)

    async def test_a_lone_surrogate_in_an_alert_is_422_and_sends_nothing(
        self, api, headers, monitor, notifier, db_session
    ):
        """The issue's fourth body: was httpx's UnicodeEncodeError on the way to preview."""
        response = await _post_raw(
            api,
            headers,
            f"/api/v1/monitors/{monitor['id']}/checkin",
            r'{"status":"alert","variables":{"x":"\ud800"}}',
        )
        assert response.status_code == 422, response.text
        (error,) = response.json()["detail"]
        assert error["loc"] == ["body", "variables"]
        assert r"variables.x contains \ud800" in error["msg"]
        await _assert_untouched(db_session, monitor, notifier)

    @pytest.mark.parametrize(
        ("body", "field", "path"),
        [
            # An alert on a new monitor reaches every sink: preview and dispatch
            # (variables, metadata), the row (last_variables, fault_key) and the
            # first_checkin and alert events.
            (r'{"status":"alert","variables":{"a\u0000":1}}', "variables", r'variables["a\u0000"]'),
            (r'{"status":"alert","variables":{"\udc00":1}}', "variables", r'variables["\udc00"]'),
            (r'{"status":"alert","variables":{"x":"\udfff"}}', "variables", "variables.x"),
            (
                r'{"status":"alert","variables":{"findings":[{"name":"\ude00\ud83d"}]}}',
                "variables",
                "variables.findings[0].name",
            ),
            # Never stored here, but sent to notifier, whose jsonb refuses it too.
            (r'{"status":"alert","metadata":{"run":"\u0000"}}', "metadata", "metadata.run"),
            (r'{"status":"alert","metadata":{"run":"\ud800"}}', "metadata", "metadata.run"),
            (
                r'{"status":"alert","metadata":{"fault":{"\u0000":1}}}',
                "metadata",
                r'metadata.fault["\u0000"]',
            ),
            # Not valid UTF-8, so not JSON, but Python's parser reads it as \ud800.
            (b'{"status":"alert","variables":{"x":"\xed\xa0\x80"}}', "variables", "variables.x"),
        ],
    )
    async def test_reaches_no_sink(
        self, api, headers, monitor, notifier, db_session, body, field, path
    ):
        response = await _post_raw(api, headers, f"/api/v1/monitors/{monitor['id']}/checkin", body)
        assert response.status_code == 422, response.text
        (error,) = response.json()["detail"]
        assert error["loc"] == ["body", field]
        assert error["msg"].startswith(f"Value error, {path} ")
        await _assert_untouched(db_session, monitor, notifier)

    async def test_a_monitor_keeps_its_last_good_report(
        self, api, headers, monitor, notifier, db_session
    ):
        await _checkin(api, headers, monitor, status="alert", variables={"n": 1})
        before = _calls(notifier)
        response = await _post_raw(
            api,
            headers,
            f"/api/v1/monitors/{monitor['id']}/checkin",
            r'{"status":"ok","variables":{"n":"\u0000"}}',
        )
        assert response.status_code == 422
        assert _calls(notifier) == before
        row = await _row(db_session, monitor["id"])
        assert (row.last_status, row.last_variables) == ("alert", {"n": 1})
        assert row.fault_since is not None  # the 422 cleared nothing

    async def test_text_postgres_takes_is_recorded_sent_and_served_verbatim(
        self, api, headers, monitor, notifier, db_session
    ):
        """A pair, noncharacters, the last code point and control characters are
        all Unicode text: refused, they would be a tightening for nothing."""
        body = (
            r'{"status":"alert","variables":{"pair":"\ud83d\ude00","nonchar":"\uffff\ufffe",'
            r'"last":"\udbff\udfff","ctrl":"\u0001\u001f\u007f\u2028","":"empty key"},'
            r'"metadata":{"fault":"\ufdd0"}}'
        )
        expected = {
            "pair": "\U0001f600",
            "nonchar": "\uffff\ufffe",
            "last": "\U0010ffff",
            "ctrl": "\x01\x1f\x7f\u2028",
            "": "empty key",
        }
        response = await _post_raw(api, headers, f"/api/v1/monitors/{monitor['id']}/checkin", body)
        assert response.status_code == 202, response.text
        assert _sent(notifier.preview)["variables"] == expected
        assert _sent(notifier.dispatch)["variables"] == expected
        assert _sent(notifier.dispatch)["metadata"]["fault"] == "\ufdd0"
        row = await _row(db_session, monitor["id"])
        assert (row.last_variables, row.fault_key) == (expected, "\ufdd0")
        served = (await api.get(f"/api/v1/monitors/{monitor['id']}", headers=headers)).json()
        assert (served["last_variables"], served["fault_key"]) == (expected, "\ufdd0")

    async def test_nesting_to_the_limit_reaches_every_sink_and_serves_back(
        self, api, headers, monitor, notifier, db_session
    ):
        """The value itself is level 1. Past about 255 levels pydantic cannot
        serialize it, and a monitor holding one was a 500 to every read of
        it, the tenant's list included."""
        deep = _nested(MAX_DEPTH - 1)
        body = (
            f'{{"status":"alert","variables":{{"x":{deep}}},'
            f'"metadata":{{"fault":{_nested(MAX_DEPTH - 1)}}}}}'
        )
        response = await _post_raw(api, headers, f"/api/v1/monitors/{monitor['id']}/checkin", body)
        assert response.status_code == 202, response.text
        expected = json.loads(deep)
        assert _sent(notifier.preview)["variables"] == {"x": expected}
        assert _sent(notifier.dispatch)["variables"] == {"x": expected}
        row = await _row(db_session, monitor["id"])
        assert row.last_variables == {"x": expected}
        one = await api.get(f"/api/v1/monitors/{monitor['id']}", headers=headers)
        assert one.status_code == 200, one.text
        assert one.json()["last_variables"] == {"x": expected}
        listed = await api.get("/api/v1/monitors", headers=headers)
        assert listed.status_code == 200, listed.text

    @pytest.mark.parametrize(
        ("body", "field", "path"),
        [
            (
                f'{{"variables":{{"x":{_nested(MAX_DEPTH)}}}}}',
                "variables",
                "variables.x" + "[0]" * (MAX_DEPTH - 1),
            ),
            (
                f'{{"status":"alert","metadata":{{"fault":{_nested(MAX_DEPTH)}}}}}',
                "metadata",
                "metadata.fault" + "[0]" * (MAX_DEPTH - 1),
            ),
            # Deeper than a 422 can echo: still a 422, without its input.
            (f'{{"variables":{{"x":{_nested(3000)}}}}}', "variables", "variables.x"),
        ],
        ids=["variables", "fault", "too-deep-to-echo"],
    )
    async def test_nesting_past_the_limit_reaches_no_sink(
        self, api, headers, monitor, notifier, db_session, body, field, path
    ):
        response = await _post_raw(api, headers, f"/api/v1/monitors/{monitor['id']}/checkin", body)
        assert response.status_code == 422, response.text
        (error,) = response.json()["detail"]
        assert error["loc"] == ["body", field]
        assert error["msg"].startswith(f"Value error, {path}")
        assert f"nested more than {MAX_DEPTH} levels deep" in error["msg"]
        await _assert_untouched(db_session, monitor, notifier)

    async def test_a_value_past_the_size_limit_reaches_no_sink(
        self, api, headers, monitor, notifier, db_session, monkeypatch
    ):
        """Lowered: 1 MiB is the real limit, sent by tests/api/test_json_types.py."""
        monkeypatch.setattr(types, "MAX_JSON_BYTES", 17)
        response = await _post_raw(
            api,
            headers,
            f"/api/v1/monitors/{monitor['id']}/checkin",
            '{"status":"alert","variables":{"x":"0123456789"}}',
        )
        assert response.status_code == 422, response.text
        (error,) = response.json()["detail"]
        assert error["loc"] == ["body", "variables"]
        assert error["msg"] == (
            "Value error, variables is 18 bytes as JSON, more than the 17 co-status accepts"
        )
        assert "input" not in error  # a body too large to keep is too large to echo
        await _assert_untouched(db_session, monitor, notifier)

    async def test_no_error_echoes_a_value_too_large(self, api, headers, monkeypatch):
        """A missing field's error carries the whole body as its input: with a
        value refused for its size beside it, no error echoes anything."""
        monkeypatch.setattr(types, "MAX_JSON_BYTES", 17)
        body = {"interval_seconds": 60, "title_template": "T" * 32, "body_template": "B"}
        response = await api.post("/api/v1/monitors", headers=headers, json=body)
        assert response.status_code == 422, response.text
        errors = response.json()["detail"]
        assert {e["type"] for e in errors} == {"missing", "value_error"}
        assert all("input" not in e for e in errors)

    @pytest.mark.parametrize(
        ("body", "loc", "echoed"),
        [
            (r'{"status":"\ud800"}', ["body", "status"], r"\ud800"),
            (r'{"status":"\u0000"}', ["body", "status"], "\x00"),
        ],
    )
    async def test_any_422_echoes_a_lone_surrogate_as_its_escape(
        self, api, headers, monitor, notifier, db_session, body, loc, echoed
    ):
        """Starlette encodes the 422 as UTF-8: a surrogate echoed as it came was a 500."""
        response = await _post_raw(api, headers, f"/api/v1/monitors/{monitor['id']}/checkin", body)
        assert response.status_code == 422, response.text
        (error,) = response.json()["detail"]
        assert (error["loc"], error["input"]) == (loc, echoed)
        await _assert_untouched(db_session, monitor, notifier)

    async def test_a_surrogate_encoded_in_a_path_never_reaches_a_handler(self, api, headers):
        """A guard, not a regression: Starlette decodes ``%ED%A0%80``, not UTF-8,
        to U+FFFD, so no lone surrogate reaches a path parameter. Should that
        change, the 422 must still render."""
        response = await api.get("/api/v1/monitors/%ED%A0%80", headers=headers)
        assert response.status_code == 422, response.text

    @pytest.mark.parametrize(
        ("field", "value", "message"),
        [
            ("name", r"a\u0000", r"Value error, name contains \u0000"),
            ("title_template", r"T\u0000", r"Value error, title_template contains \u0000"),
            # pydantic's own str refuses a lone surrogate; rendering its 422 was the 500.
            ("name", r"a\ud800", "Input should be a valid string, unable to parse raw data"),
            ("body_template", r"B\udc00", "Input should be a valid string, unable to parse"),
        ],
    )
    async def test_create_refuses_text_postgres_refuses(
        self, api, headers, db_session, field, value, message
    ):
        """name and the templates are ``text``: ``\\u0000`` and lone surrogates were a 500."""
        fields = {"name": "m", "title_template": "T", "body_template": "B"}
        body = json.dumps(fields | {"interval_seconds": 60}).replace(
            json.dumps(fields[field]), f'"{value}"', 1
        )
        response = await _post_raw(api, headers, "/api/v1/monitors", body)
        assert response.status_code == 422, response.text
        (error,) = response.json()["detail"]
        assert error["loc"] == ["body", field]
        assert error["msg"].startswith(message)
        assert (await db_session.scalar(select(func.count()).select_from(Monitor))) == 0

    @pytest.mark.parametrize(
        ("body", "field"),
        [
            (r'{"name":"\u0000"}', "name"),
            (r'{"title_template":"\ud800"}', "title_template"),
            (r'{"body_template":"\u0000"}', "body_template"),
        ],
    )
    async def test_update_refuses_text_postgres_refuses(
        self, api, headers, monitor, db_session, body, field
    ):
        response = await _post_raw(
            api, headers, f"/api/v1/monitors/{monitor['id']}", body, method="PATCH"
        )
        assert response.status_code == 422, response.text
        (error,) = response.json()["detail"]
        assert error["loc"] == ["body", field]
        row = await _row(db_session, monitor["id"])
        assert getattr(row, field) == monitor[field]

    @pytest.mark.parametrize(
        ("value", "kind"),
        [
            ("", "string_too_short"),
            ("x" * 201, "string_too_long"),
            ("\x00" * 201, "string_too_long"),
        ],
        ids=["empty", "long", "long-and-nul"],
    )
    @pytest.mark.parametrize("method", ["POST", "PATCH"])
    async def test_name_length_is_checked_first_and_alike(
        self, api, headers, monitor, value, kind, method
    ):
        """Create and update word a length error as pydantic's ``str`` does, and
        check it before what Postgres cannot store."""
        if method == "POST":
            fields = {"interval_seconds": 60, "title_template": "T", "body_template": "B"}
            response = await api.post(
                "/api/v1/monitors", headers=headers, json=fields | {"name": value}
            )
        else:
            response = await api.patch(
                f"/api/v1/monitors/{monitor['id']}", headers=headers, json={"name": value}
            )
        assert response.status_code == 422, response.text
        (error,) = response.json()["detail"]
        assert (error["loc"], error["type"]) == (["body", "name"], kind)

    @pytest.mark.parametrize("field", ["title_template", "body_template"])
    async def test_an_empty_template_is_too_short_on_update(self, api, headers, monitor, field):
        response = await api.patch(
            f"/api/v1/monitors/{monitor['id']}", headers=headers, json={field: ""}
        )
        assert response.status_code == 422, response.text
        assert response.json()["detail"][0]["type"] == "string_too_short"

    @pytest.mark.parametrize("field", ["interval_seconds", "grace_seconds", "renotify_seconds"])
    async def test_seconds_past_int4_are_a_422(self, api, headers, monitor, db_session, field):
        """The columns are ``integer``: 2^31 was asyncpg's DataError, a 500."""
        fields = {"name": "m", "interval_seconds": 60, "title_template": "T", "body_template": "B"}
        response = await api.post("/api/v1/monitors", headers=headers, json=fields | {field: 2**31})
        assert response.status_code == 422, response.text
        assert response.json()["detail"][0]["loc"] == ["body", field]
        patched = await api.patch(
            f"/api/v1/monitors/{monitor['id']}", headers=headers, json={field: 2**31}
        )
        assert patched.status_code == 422, patched.text
        row = await _row(db_session, monitor["id"])
        assert getattr(row, field) == monitor[field]

    @pytest.mark.parametrize("field", ["interval_seconds", "grace_seconds", "renotify_seconds"])
    async def test_seconds_at_int4_max_are_kept(self, api, headers, field):
        created = await _create(api, headers, **{field: 2**31 - 1})
        assert created[field] == 2**31 - 1

    @pytest.mark.parametrize(
        "body",
        [
            r'{"name":"m","interval_seconds":60,"title_template":"T","body_template":"B",'
            r'"\ud800":1}',
            r'{"name":"m","interval_seconds":60,"title_template":"T","body_template":"B",'
            r'"channel_ids":["\udc00"]}',
        ],
        ids=["unknown-field", "channel-id"],
    )
    async def test_create_echoes_one_it_refuses_for_another_reason(self, api, headers, body):
        response = await _post_raw(api, headers, "/api/v1/monitors", body)
        assert response.status_code == 422, response.text


#: The keys of one error in a 422's ``detail``. pydantic adds ``ctx`` to a
#: ``value_error`` and a ``literal_error``. Our handler drops ``input`` when a
#: value was refused for its size or is nested too deep to echo (#33).
_ECHOED = {"type", "loc", "msg", "input", "ctx"}
_NOT_ECHOED = _ECHOED - {"input"}
_NO_CTX = _ECHOED - {"ctx"}

_TOO_LARGE = '{"variables":{"x":"' + "a" * types.MAX_JSON_BYTES + '"}}'


class TestTheCheckinsRefusals:
    """The D6 guard for the check-in's 422s (#90).

    ``tests/api/test_contract.py`` pins the check-in's 202 against notifier's
    snapshot, but the snapshot holds no 422. This table pins one 422 per input
    a consumer can send: its status, its ``detail`` shape (each error's keys),
    its ``loc`` and its ``type``. The comparison is with co-status's own 422s
    as measured on 2026-11-09 (fastapi 0.162), not with notifier's: notifier
    at 2c02dbf has no #31 or #33 refusals. A fastapi or pydantic bump that
    changes any of them fails here. The tests above pin the messages and that
    nothing is written or sent.
    """

    @pytest.mark.parametrize(
        ("body", "loc", "kind", "keys"),
        [
            # #31: not JSON, but Python's parser takes them.
            ('{"variables":{"x":NaN}}', ["body", "variables"], "value_error", _ECHOED),
            ('{"variables":{"x":Infinity}}', ["body", "variables"], "value_error", _ECHOED),
            ('{"metadata":{"x":-Infinity}}', ["body", "metadata"], "value_error", _ECHOED),
            # #33: valid JSON that a sink cannot take.
            (r'{"variables":{"x":"a\u0000b"}}', ["body", "variables"], "value_error", _ECHOED),
            (r'{"variables":{"x":"\ud800"}}', ["body", "variables"], "value_error", _ECHOED),
            (r'{"variables":{"\udc00":1}}', ["body", "variables"], "value_error", _ECHOED),
            (
                f'{{"variables":{{"x":{_nested(MAX_DEPTH)}}}}}',
                ["body", "variables"],
                "value_error",
                _ECHOED,
            ),
            (
                f'{{"variables":{{"x":{_nested(3000)}}}}}',
                ["body", "variables"],
                "value_error",
                _NOT_ECHOED,
            ),
            (_TOO_LARGE, ["body", "variables"], "value_error", _NOT_ECHOED),
            # The model's own refusals.
            ('{"status":"nope"}', ["body", "status"], "literal_error", _ECHOED),
            # The one accepted difference from notifier (#66, accepted 2026-10-28):
            # notifier at 2c02dbf says "missing"; fastapi 0.151.0 (#16536) made
            # ours "model_attributes_type". Same status and loc, nothing valid
            # changes, and notifier-client always sends an object. Not a D6 break.
            ("null", ["body"], "model_attributes_type", _NO_CTX),
        ],
        ids=[
            "nan",
            "infinity",
            "-infinity",
            "nul",
            "surrogate-in-value",
            "surrogate-in-key",
            "deeper-than-128",
            "too-deep-to-echo",
            "over-1-mib",
            "bad-status",
            "null-body",
        ],
    )
    async def test_each_refusal_keeps_its_422(self, api, headers, monitor, body, loc, kind, keys):
        response = await _post_raw(api, headers, f"/api/v1/monitors/{monitor['id']}/checkin", body)
        assert response.status_code == 422, response.text
        assert set(response.json()) == {"detail"}
        (error,) = response.json()["detail"]
        assert (set(error), error["loc"], error["type"]) == (keys, loc, kind)

    async def test_an_extra_key_is_no_refusal(self, api, headers, monitor):
        """Not a 422: notifier's ``CheckinRequest`` allows extra keys, and so does
        ours. ``extra="forbid"`` here would break D6 for a consumer sending one."""
        response = await _post_raw(
            api, headers, f"/api/v1/monitors/{monitor['id']}/checkin", '{"status":"ok","extra":1}'
        )
        assert response.status_code == 202, response.text


def _unreachable(notifier) -> None:
    notifier.dispatch.mock(side_effect=httpx2.ConnectError("refused"))


def _health_unreachable(notifier) -> None:
    notifier.health.mock(side_effect=httpx2.ConnectError("refused"))


def _wrong_environment(notifier) -> None:
    notifier.health.respond(json={"status": "ok", "environment": "production"})


def _key_revoked(notifier) -> None:
    notifier.dispatch.respond(401, json={"detail": "invalid key"})


def _refused(notifier) -> None:
    notifier.dispatch.respond(422, json={"detail": "no"})


def _channels_deleted(notifier) -> None:
    notifier.dispatch.respond(404, json={"detail": {"message": "gone", "channel_ids": CHANNELS}})


#: Every way a check-in's notice can go without a dispatch record (#19).
NOT_TAKEN = [
    _unreachable,
    _health_unreachable,
    _wrong_environment,
    _key_revoked,
    _refused,
    _channels_deleted,
]


class TestNotAccepted:
    """A notice notifier never took is ``not_accepted`` on its event (#19):
    should have sent, did not, so the sweep surfaces it beside #8's."""

    @pytest.mark.parametrize("fail", NOT_TAKEN)
    async def test_a_report_notifier_never_took(
        self, api, headers, monitor, notifier, db_session, fail
    ):
        fail(notifier)
        response = await _checkin(api, headers, monitor, status="alert", variables={"source": "x"})
        assert response.status_code == 202
        assert response.json()["dispatches"] == []
        alert = (await _events(db_session, monitor["id"]))[-1]
        assert (alert.kind, alert.dispatch_id, alert.dispatch_status) == (
            "alert",
            None,
            "not_accepted",
        )

    @pytest.mark.parametrize("fail", NOT_TAKEN)
    async def test_a_recovery_notifier_never_took(
        self, api, headers, monitor, notifier, db_session, fail
    ):
        await _make_missing(db_session, monitor["id"])
        fail(notifier)
        response = await _checkin(api, headers, monitor)
        assert response.status_code == 202
        assert response.json()["state"] == "ok"
        recovered = (await _events(db_session, monitor["id"]))[-1]
        assert (recovered.kind, recovered.dispatch_id, recovered.dispatch_status) == (
            "recovered",
            None,
            "not_accepted",
        )

    async def test_a_lost_recovery_does_not_mark_the_delivered_report(
        self, api, headers, monitor, notifier, db_session
    ):
        await _make_missing(db_session, monitor["id"])
        notifier.refusing("recovered")
        await _checkin(api, headers, monitor, status="alert", variables={"source": "x"})
        events = {e.kind: e for e in await _events(db_session, monitor["id"])}
        assert events["recovered"].dispatch_status == "not_accepted"
        assert events["alert"].dispatch_status == "succeeded"

    async def test_a_monitor_with_no_channels_had_nothing_to_send(
        self, api, headers, notifier, db_session
    ):
        """Nothing owed, so nothing lost: as the sweep's ``undeliverable``."""
        created = await _create(api, headers, channel_ids=[])
        await _make_missing(db_session, created["id"])
        await _checkin(api, headers, created, status="alert", variables={"source": "x"})
        events = {e.kind: e for e in await _events(db_session, created["id"])}
        assert (events["recovered"].dispatch_id, events["recovered"].dispatch_status) == (
            None,
            None,
        )
        assert (events["alert"].dispatch_id, events["alert"].dispatch_status) == (None, None)

    async def test_a_plain_checkin_records_no_status(
        self, api, headers, monitor, notifier, db_session
    ):
        """Nothing warranted, so nothing to mark, even with notifier down."""
        _health_unreachable(notifier)
        await _checkin(api, headers, monitor)
        (first,) = await _events(db_session, monitor["id"])
        assert (first.kind, first.dispatch_status) == ("first_checkin", None)


def _last_sent(notifier) -> dict:
    """The last ``/dispatch`` body notifier received, answered or not."""
    return json.loads(notifier.dispatch.calls.last.request.content)


def _copy_of(sent: dict) -> dict:
    """The notice as #169 keeps it: what ``/dispatch`` was given, less routing."""
    return {k: sent[k] for k in ("title_template", "body_template", "variables")}


class TestTheNoticeKeptForResending:
    """A recovery or cleared notice keeps its key, and, while notifier never
    took it, a copy of itself: what the sweep resends it with (#169)."""

    @pytest.mark.parametrize("fail", NOT_TAKEN)
    async def test_a_recovery_notifier_never_took_keeps_its_key_and_copy(
        self, api, headers, monitor, notifier, db_session, fail
    ):
        await _make_missing(db_session, monitor["id"])
        expected_key = recovery_key(await _row(db_session, monitor["id"]))
        fail(notifier)

        await _checkin(api, headers, monitor)

        recovered = (await _events(db_session, monitor["id"]))[-1]
        assert (recovered.kind, recovered.dispatch_status) == ("recovered", "not_accepted")
        assert recovered.idempotency_key == expected_key
        assert recovered.notice["title_template"] == RECOVERY_TITLE
        assert recovered.notice["body_template"] == RECOVERY_BODY
        assert recovered.notice["variables"]["name"] == monitor["name"]
        assert set(recovered.notice["variables"]) == {"name", "silence", "cadence", "last_checkin"}

    async def test_a_refused_cleared_notice_keeps_what_was_sent(
        self, api, headers, monitor, notifier, db_session
    ):
        await _checkin(api, headers, monitor, status="alert")
        notifier.refusing("cleared")

        await _checkin(api, headers, monitor, status="ok")

        sent = _last_sent(notifier)
        cleared = (await _events(db_session, monitor["id"]))[-1]
        assert (cleared.kind, cleared.dispatch_status) == ("cleared", "not_accepted")
        assert cleared.idempotency_key == sent["idempotency_key"]
        assert cleared.notice == _copy_of(sent)
        assert cleared.notice["title_template"] == CLEARED_TITLE
        assert cleared.notice["body_template"] == CLEARED_BODY

    async def test_a_cleared_notice_cut_off_by_the_budget_keeps_its_copy(
        self, api, headers, monitor, notifier, db_session, monkeypatch
    ):
        """2026-12-05's incident: notifier took it, and answered too late."""
        await _checkin(api, headers, monitor, status="alert")
        monkeypatch.setattr(alerting, "REQUEST_BUDGET_SECONDS", 0.05)

        async def slow(request):
            await asyncio.sleep(1)
            return httpx2.Response(202)

        notifier.dispatch.mock(side_effect=slow)
        await _checkin(api, headers, monitor, status="ok")

        sent = _last_sent(notifier)
        cleared = (await _events(db_session, monitor["id"]))[-1]
        assert (cleared.kind, cleared.dispatch_status) == ("cleared", "not_accepted")
        assert cleared.idempotency_key == sent["idempotency_key"]
        assert cleared.notice == _copy_of(sent)

    async def test_a_delivered_notice_keeps_its_key_and_no_copy(
        self, api, headers, monitor, notifier, db_session
    ):
        await _make_missing(db_session, monitor["id"])
        await _checkin(api, headers, monitor, status="alert")
        await _checkin(api, headers, monitor, status="ok")

        events = {e.kind: e for e in await _events(db_session, monitor["id"])}
        sent = {d["metadata"]["reason"]: d for d in notifier.dispatched()}
        for kind, reason in (("recovered", "recovered"), ("cleared", "cleared")):
            assert events[kind].dispatch_status == "succeeded"
            assert events[kind].idempotency_key == sent[reason]["idempotency_key"]
            assert events[kind].notice is None

    @pytest.mark.parametrize("fail", [None, _refused])
    async def test_a_report_keeps_neither(self, api, headers, monitor, notifier, db_session, fail):
        """No key, and its variables are the consumer's (D9)."""
        if fail:
            fail(notifier)
        await _checkin(api, headers, monitor, status="alert", variables={"source": "x"})
        alert = (await _events(db_session, monitor["id"]))[-1]
        assert alert.kind == "alert"
        assert (alert.idempotency_key, alert.notice) == (None, None)

    async def test_a_monitor_with_no_channels_keeps_neither(
        self, api, headers, notifier, db_session
    ):
        """Nothing was owed, so there is nothing to resend."""
        created = await _create(api, headers, channel_ids=[])
        await _make_missing(db_session, created["id"])
        await _checkin(api, headers, created)
        recovered = (await _events(db_session, created["id"]))[-1]
        assert (recovered.kind, recovered.dispatch_status) == ("recovered", None)
        assert (recovered.idempotency_key, recovered.notice) == (None, None)

    async def test_without_a_notifier_key_the_notice_is_kept_for_the_sweep(
        self, client, headers, alerter, db_session
    ):
        app.dependency_overrides[get_alerter] = lambda: alerter
        created = await _create(client, headers)
        await _make_missing(db_session, created["id"])
        expected_key = recovery_key(await _row(db_session, created["id"]))
        app.dependency_overrides[get_alerter] = lambda: None
        try:
            await _checkin(client, headers, created)
        finally:
            app.dependency_overrides.pop(get_alerter, None)
        recovered = (await _events(db_session, created["id"]))[-1]
        assert (recovered.kind, recovered.dispatch_status) == ("recovered", "not_accepted")
        assert recovered.idempotency_key == expected_key
        assert recovered.notice["title_template"] == RECOVERY_TITLE


async def _notice(db_session, monitor_id: str, kind: str, status: str | None, ago: timedelta):
    """A check-in notice's event, *ago* in the past, as the route writes it."""
    at = datetime.now(UTC) - ago
    db_session.add(MonitorEvent(monitor_id=monitor_id, kind=kind, at=at, dispatch_status=status))
    await db_session.flush()
    return at


#: Events per seeded history: enough that walking them costs more than one
#: probe of ``ix_monitor_events_notice``, so the plan tests are not a tie (#38).
HISTORY = 2000


async def _a_week_long_fault(db_session, tenant: Tenant) -> Monitor:
    """A monitor a week into a fault on a 5-minute probe: the fault's one
    report, then every ``alert`` since a suppressed repeat with a null
    status (#28). ``ANALYZE`` then tells the planner so: on an empty or
    never-analyzed ``monitor_events`` both indexes cost the same and either
    may win (#38). Its row count outlives the test's rollback (``ANALYZE``
    writes ``pg_class`` in place), so a later test in the session plans for
    rows that are gone: a plan test seeds and analyzes for itself.
    """
    now = datetime.now(UTC)
    at = [now - timedelta(minutes=5 * i) for i in reversed(range(HISTORY))]
    monitor = Monitor(
        tenant_id=tenant.id, name="a week in fault", interval_seconds=300, fault_since=at[0]
    )
    db_session.add(monitor)
    await db_session.flush()
    report = {"monitor_id": monitor.id, "kind": "alert", "dispatch_status": alerting.DELIVERED}
    repeats = [{"monitor_id": monitor.id, "kind": "alert", "dispatch_status": None}] * (HISTORY - 1)
    rows = [{**row, "at": when} for row, when in zip([report, *repeats], at, strict=True)]
    await db_session.execute(insert(MonitorEvent), rows)
    await db_session.execute(text("ANALYZE monitor_events"))
    return monitor


async def _plan(db_session, stmt) -> str:
    """*stmt*'s plan, after checking each notice predicate is an index's
    condition, not a filter over rows it walked: that holds whichever index
    the planner picks (#38)."""
    sql = stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    await db_session.execute(text("SET LOCAL enable_seqscan = off"))
    plan = "\n".join(row[0] for row in await db_session.execute(text(f"EXPLAIN {sql}")))
    filters = [line for line in plan.splitlines() if "Filter:" in line]
    assert not [f for f in filters if "kind" in f or "dispatch_status" in f], plan
    return plan


def _served(body: dict, notice: str) -> tuple[datetime | None, str | None]:
    at = body[f"last_{notice}_at"]
    return (datetime.fromisoformat(at) if at else None, body[f"last_{notice}_status"])


class TestTheNoticeKeptForRedelivering:
    """A recovery or cleared notice notifier accepted and did not deliver
    says when the sweep should redeliver it (#175 R12): seeded here, at the
    write, as #10 seeds a missing alert's at the send."""

    @pytest.mark.parametrize("status", ["failed", "partial"])
    async def test_an_undelivered_recovery_is_due_a_minute_on(
        self, api, headers, monitor, notifier, db_session, status
    ):
        await _make_missing(db_session, monitor["id"])
        notifier.delivering(recovered=status)
        before = datetime.now(UTC)
        await _checkin(api, headers, monitor)
        after = datetime.now(UTC)

        recovered = (await _events(db_session, monitor["id"]))[-1]
        assert (recovered.kind, recovered.dispatch_status) == ("recovered", status)
        minute = timedelta(minutes=1)
        assert before + minute <= recovered.redeliver_at <= after + minute

    async def test_spaced_from_notifiers_newest_attempt(
        self, api, headers, monitor, notifier, db_session
    ):
        await _checkin(api, headers, monitor, status="alert")
        started = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=3)
        notifier.attempting("failed", started - timedelta(minutes=1), started)

        await _checkin(api, headers, monitor, status="ok")

        cleared = (await _events(db_session, monitor["id"]))[-1]
        assert (cleared.kind, cleared.dispatch_status) == ("cleared", "failed")
        # Attempt 2's delay is the second, 5 minutes.
        assert cleared.redeliver_at == started + timedelta(minutes=5)

    async def test_the_response_is_unchanged(self, api, headers, monitor, notifier, db_session):
        """D6: the check-in's answer carries notifier's record, nothing of ours."""
        await _make_missing(db_session, monitor["id"])
        notifier.delivering("failed")
        response = await _checkin(api, headers, monitor)
        (sent,) = response.json()["dispatches"]
        assert "redeliver_at" not in sent
        assert sent["status"] == "failed"

    @pytest.mark.parametrize("fail", [None, *NOT_TAKEN])
    async def test_a_delivered_or_never_taken_notice_is_not_due(
        self, api, headers, monitor, notifier, db_session, fail
    ):
        await _make_missing(db_session, monitor["id"])
        if fail:
            fail(notifier)
        await _checkin(api, headers, monitor)
        recovered = (await _events(db_session, monitor["id"]))[-1]
        assert recovered.kind == "recovered"
        assert recovered.redeliver_at is None

    @pytest.mark.parametrize("status", ["failed", "partial"])
    async def test_a_report_is_never_due(self, api, headers, monitor, notifier, db_session, status):
        """#28 resends a failed report; a partial one was heard (R14)."""
        notifier.delivering(status)
        await _checkin(api, headers, monitor, status="alert", variables={"source": "x"})
        alert = (await _events(db_session, monitor["id"]))[-1]
        assert (alert.kind, alert.dispatch_status) == ("alert", status)
        assert alert.redeliver_at is None


class TestNoticeStatus:
    """The owner sees what became of its last recovery and report (#20),
    as it sees ``last_alert_status`` for the missing alert (#6)."""

    async def test_a_new_monitor_has_sent_none(self, api, headers, monitor):
        for notice in ("report", "recovery", "cleared"):
            assert _served(monitor, notice) == (None, None)
        assert (monitor["fault_since"], monitor["fault_key"]) == (None, None)

    async def test_an_open_fault_is_served_on_every_route(self, api, headers, monitor, db_session):
        """#28: the owner can see a fault is open, and under which key."""
        body = (
            await _checkin(api, headers, monitor, status="alert", metadata={"fault": ["lag", 1]})
        ).json()
        url = f"/api/v1/monitors/{monitor['id']}"
        served = [
            (await api.get(url, headers=headers)).json(),
            (await api.get("/api/v1/monitors", headers=headers)).json()[0],
            (await api.patch(url, headers=headers, json={"grace_seconds": 60})).json(),
        ]
        for one in served:
            assert datetime.fromisoformat(one["fault_since"]) == datetime.fromisoformat(
                body["last_checkin_at"]
            )
            assert one["fault_key"] == ["lag", 1]

    async def test_a_cleared_notice_and_its_fate(self, api, headers, monitor, notifier, db_session):
        await _checkin(api, headers, monitor, status="alert")
        notifier.delivering(cleared="partial")
        await _checkin(api, headers, monitor, status="ok")
        body = (await api.get(f"/api/v1/monitors/{monitor['id']}", headers=headers)).json()
        cleared = (await _events(db_session, monitor["id"]))[-1]
        assert _served(body, "cleared") == (cleared.at, "partial")
        assert (body["fault_since"], body["fault_key"]) == (None, None)
        assert _served(body, "report")[1] == "succeeded"  # each kind its own

    async def test_a_report_that_failed(self, api, headers, monitor, notifier, db_session):
        notifier.delivering("failed")
        await _checkin(api, headers, monitor, status="alert", variables={"source": "x"})
        body = (await api.get(f"/api/v1/monitors/{monitor['id']}", headers=headers)).json()
        (alert,) = [e for e in await _events(db_session, monitor["id"]) if e.kind == "alert"]
        assert _served(body, "report") == (alert.at, "failed")
        assert _served(body, "recovery") == (None, None)

    @pytest.mark.parametrize("fail", NOT_TAKEN)
    async def test_a_report_notifier_never_took(self, api, headers, monitor, notifier, fail):
        """#19's own value, served as is."""
        fail(notifier)
        await _checkin(api, headers, monitor, status="alert", variables={"source": "x"})
        body = (await api.get(f"/api/v1/monitors/{monitor['id']}", headers=headers)).json()
        assert _served(body, "report")[1] == "not_accepted"

    async def test_a_recovery_and_a_report_each_their_own(
        self, api, headers, monitor, notifier, db_session
    ):
        await _make_missing(db_session, monitor["id"])
        notifier.delivering(recovered="partial", report="succeeded")
        await _checkin(api, headers, monitor, status="alert", variables={"source": "x"})
        body = (await api.get(f"/api/v1/monitors/{monitor['id']}", headers=headers)).json()
        assert _served(body, "recovery")[1] == "partial"
        assert _served(body, "report")[1] == "succeeded"

    async def test_the_latest_of_each_kind(self, api, headers, monitor, db_session):
        mid = monitor["id"]
        await _notice(db_session, mid, "alert", "failed", timedelta(hours=2))
        report_at = await _notice(db_session, mid, "alert", "succeeded", timedelta(hours=1))
        recovery_at = await _notice(db_session, mid, "recovered", "failed", timedelta(hours=3))
        await _notice(db_session, mid, "recovered", "succeeded", timedelta(hours=4))
        body = (await api.get(f"/api/v1/monitors/{mid}", headers=headers)).json()
        assert _served(body, "report") == (report_at, "succeeded")
        assert _served(body, "recovery") == (recovery_at, "failed")

    async def test_a_later_notice_with_no_status_does_not_hide_one(
        self, api, headers, monitor, db_session
    ):
        """Null owed nothing (no channels) or predates #8: the sweep's rule."""
        mid = monitor["id"]
        failed_at = await _notice(db_session, mid, "alert", "failed", timedelta(hours=2))
        await _notice(db_session, mid, "alert", None, timedelta(hours=1))
        body = (await api.get(f"/api/v1/monitors/{mid}", headers=headers)).json()
        assert _served(body, "report") == (failed_at, "failed")

    async def test_whatever_its_age(self, api, headers, monitor, db_session):
        """No 24-hour window: that bounds the operator's check, not the owner's view."""
        at = await _notice(db_session, monitor["id"], "alert", "failed", timedelta(days=30))
        body = (await api.get(f"/api/v1/monitors/{monitor['id']}", headers=headers)).json()
        assert _served(body, "report") == (at, "failed")

    async def test_a_missing_alert_is_not_a_notice(self, api, headers, monitor, db_session):
        """The sweep's ``missing`` events carry a status too; that is ``last_alert_status``."""
        await _notice(db_session, monitor["id"], "missing", "failed", timedelta(hours=1))
        body = (await api.get(f"/api/v1/monitors/{monitor['id']}", headers=headers)).json()
        assert _served(body, "report") == (None, None)
        assert _served(body, "recovery") == (None, None)
        assert _served(body, "cleared") == (None, None)

    async def test_listed_each_with_its_own(self, api, headers, monitor, db_session):
        other = await _create(api, headers)
        at = await _notice(db_session, monitor["id"], "alert", "partial", timedelta(hours=1))
        listed = {m["id"]: m for m in (await api.get("/api/v1/monitors", headers=headers)).json()}
        assert _served(listed[monitor["id"]], "report") == (at, "partial")
        assert _served(listed[other["id"]], "report") == (None, None)

    async def test_the_owner_is_told_which_last_is_which(self):
        """The owner reads OpenAPI, not our comments: ``last_report_*`` is not
        the latest check-in, and the statuses are named there (CR 7)."""
        described = app.openapi()["components"]["schemas"]["MonitorOut"]["description"]
        for name in ("last_status", "last_alert_status", "last_report_", "not_accepted"):
            assert name in described

    async def test_each_notice_is_one_probe_of_its_index(self, db_session, tenant):
        """The query must match ``ix_monitor_events_notice``'s predicate, or
        Postgres falls back to walking each monitor's history and every
        other test here still passes (CR 4)."""
        await _a_week_long_fault(db_session, tenant)
        plan = await _plan(db_session, _with_notices().where(Monitor.tenant_id == tenant.id))
        assert plan.count("Index Scan Backward using ix_monitor_events_notice") == 3, plan

    async def test_the_faults_last_report_is_one_probe_of_the_index(self, db_session, tenant):
        """Read on every ``alert`` inside a fault (#28): a 5-minute probe in a
        week-long fault must not walk 2,000 events per check-in."""
        monitor = await _a_week_long_fault(db_session, tenant)
        stmt = _fault_report_query(monitor.id, monitor.fault_since)
        plan = await _plan(db_session, stmt)
        assert "Index Scan Backward using ix_monitor_events_notice" in plan, plan

    async def test_an_update_answers_from_one_moment(self, api, headers, monitor, db_session):
        """The monitor's columns are re-read with its notices, not left as the
        session last saw them: a check-in landing meanwhile shows in both (CR 1)."""
        await _row(db_session, monitor["id"])  # the session now holds the monitor
        await db_session.execute(
            update(Monitor).where(Monitor.id == monitor["id"]).values(last_status="alert"),
            execution_options={"synchronize_session": False},
        )
        response = await api.patch(
            f"/api/v1/monitors/{monitor['id']}", headers=headers, json={"name": "renamed"}
        )
        assert response.json()["last_status"] == "alert"

    async def test_an_update_answers_with_them(self, api, headers, monitor, db_session):
        at = await _notice(db_session, monitor["id"], "recovered", "failed", timedelta(hours=1))
        response = await api.patch(
            f"/api/v1/monitors/{monitor['id']}", headers=headers, json={"name": "renamed"}
        )
        assert _served(response.json(), "recovery") == (at, "failed")


#: Every field a PATCH may not null (#34): a ``NOT NULL`` column, or a
#: template, which ``MonitorCreate`` requires.
NOT_NULL = (
    "name",
    "interval_seconds",
    "grace_seconds",
    "channel_ids",
    "title_template",
    "body_template",
    "enabled",
)
SECONDS = ("interval_seconds", "grace_seconds", "renotify_seconds")


class TestNullsAndBooleans:
    """``MonitorUpdate`` typed every field ``X | None`` so it could be left
    out, which let an explicit ``null`` through too (#34). A ``NOT NULL``
    column then broke, and the route took every ``IntegrityError`` for a
    taken name: a 409 naming the wrong problem. Pydantic's lax ``int`` took
    ``true`` as 1."""

    async def _patch(self, api, headers, monitor, body):
        return await api.patch(f"/api/v1/monitors/{monitor['id']}", headers=headers, json=body)

    async def _assert_unchanged(self, api, headers, monitor):
        served = (await api.get(f"/api/v1/monitors/{monitor['id']}", headers=headers)).json()
        assert {k: served[k] for k in NOT_NULL} == {k: monitor[k] for k in NOT_NULL}

    async def test_a_null_name_is_422_naming_it(self, api, headers, monitor):
        """The issue's first body: was a 409, ``That monitor name is already taken.``"""
        response = await self._patch(api, headers, monitor, {"name": None})
        assert response.status_code == 422, response.text
        (error,) = response.json()["detail"]
        assert error["loc"] == ["body", "name"]
        assert error["msg"] == "Value error, name cannot be null; leave it out to keep it"
        await self._assert_unchanged(api, headers, monitor)

    async def test_a_null_interval_is_422_naming_it(self, api, headers, monitor):
        """The issue's second body: was the same false 409."""
        response = await self._patch(api, headers, monitor, {"interval_seconds": None})
        assert response.status_code == 422, response.text
        (error,) = response.json()["detail"]
        assert error["loc"] == ["body", "interval_seconds"]
        assert error["msg"] == (
            "Value error, interval_seconds cannot be null; leave it out to keep it"
        )
        await self._assert_unchanged(api, headers, monitor)

    async def test_a_null_template_is_422_and_keeps_it(self, api, headers, monitor):
        """The issue's third body: was a 200 that cleared the template, leaving
        a monitor whose next report renders nothing. Imported monitors arrive
        without one; a PATCH can give them one, never take it away."""
        response = await self._patch(api, headers, monitor, {"title_template": None})
        assert response.status_code == 422, response.text
        (error,) = response.json()["detail"]
        assert error["loc"] == ["body", "title_template"]
        await self._assert_unchanged(api, headers, monitor)

    async def test_a_boolean_interval_is_422(self, api, headers, monitor):
        """The issue's fourth body: was a 200, stored as 1 second."""
        response = await self._patch(api, headers, monitor, {"interval_seconds": True})
        assert response.status_code == 422, response.text
        (error,) = response.json()["detail"]
        assert error["loc"] == ["body", "interval_seconds"]
        assert error["msg"] == (
            "Value error, interval_seconds is a number of seconds, not a boolean"
        )
        await self._assert_unchanged(api, headers, monitor)

    @pytest.mark.parametrize("field", NOT_NULL)
    async def test_no_field_that_cannot_be_null_takes_one(self, api, headers, monitor, field):
        response = await self._patch(api, headers, monitor, {field: None})
        assert response.status_code == 422, response.text
        (error,) = response.json()["detail"]
        assert error["loc"] == ["body", field]
        assert error["msg"] == f"Value error, {field} cannot be null; leave it out to keep it"
        await self._assert_unchanged(api, headers, monitor)

    async def test_a_null_renotify_still_clears_it(self, api, headers):
        """``renotify_seconds: null`` means alert once, report once: a setting."""
        monitor = await _create(api, headers, renotify_seconds=3600)
        response = await self._patch(api, headers, monitor, {"renotify_seconds": None})
        assert response.status_code == 200, response.text
        assert response.json()["renotify_seconds"] is None

    async def test_leaving_a_field_out_keeps_it(self, api, headers, monitor):
        response = await self._patch(api, headers, monitor, {})
        assert response.status_code == 200, response.text
        await self._assert_unchanged(api, headers, monitor)

    @pytest.mark.parametrize("value", [True, False])
    @pytest.mark.parametrize("field", SECONDS)
    async def test_an_update_takes_no_boolean_for_seconds(
        self, api, headers, monitor, field, value
    ):
        response = await self._patch(api, headers, monitor, {field: value})
        assert response.status_code == 422, response.text
        (error,) = response.json()["detail"]
        assert error["loc"] == ["body", field]
        assert error["msg"] == f"Value error, {field} is a number of seconds, not a boolean"

    @pytest.mark.parametrize("value", [True, False])
    @pytest.mark.parametrize("field", SECONDS)
    async def test_a_create_takes_no_boolean_for_seconds(self, api, headers, field, value):
        response = await api.post(
            "/api/v1/monitors",
            headers=headers,
            json={
                "name": "m",
                "interval_seconds": 600,
                "title_template": "T",
                "body_template": "B",
                field: value,
            },
        )
        assert response.status_code == 422, response.text
        (error,) = response.json()["detail"]
        assert error["loc"] == ["body", field]
        assert error["msg"] == f"Value error, {field} is a number of seconds, not a boolean"

    async def test_an_integral_float_is_still_seconds(self, api, headers, monitor):
        """Only booleans are refused: JSON Schema's ``integer`` takes ``600.0``."""
        response = await self._patch(api, headers, monitor, {"interval_seconds": 900.0})
        assert response.status_code == 200, response.text
        assert response.json()["interval_seconds"] == 900

    async def test_only_a_taken_name_is_409_on_update(self, api, headers, monitor, db_session):
        """Any other constraint is not a name conflict: it surfaces, a 500."""
        await db_session.execute(
            text("ALTER TABLE monitors ADD CONSTRAINT ck_test_34 CHECK (name <> 'refused')")
        )
        with pytest.raises(IntegrityError, match="ck_test_34"):
            await self._patch(api, headers, monitor, {"name": "refused"})

    async def test_only_a_taken_name_is_409_on_create(self, api, headers, db_session):
        await db_session.execute(
            text("ALTER TABLE monitors ADD CONSTRAINT ck_test_34 CHECK (name <> 'refused')")
        )
        with pytest.raises(IntegrityError, match="ck_test_34"):
            await _create(api, headers, name="refused")

    def test_an_adapter_error_without_a_driver_error_is_no_name_conflict(self):
        """SQLAlchemy's adapter error may carry no asyncpg exception. Then
        nothing names the constraint, and the IntegrityError must propagate,
        not be hidden: ``driver_exception`` raises ValueError there (CR 1)."""
        adapted = AsyncAdapt_asyncpg_dbapi.IntegrityError("duplicate key")
        assert not _name_taken(IntegrityError("INSERT", None, adapted))

    async def test_a_taken_name_still_says_so(self, api, headers, monitor):
        other = await _create(api, headers)
        response = await self._patch(api, headers, other, {"name": monitor["name"]})
        assert response.status_code == 409
        assert response.json()["detail"] == "That monitor name is already taken."

    def test_the_update_schema_admits_null_only_for_renotify(self):
        """The OpenAPI document says what the route takes: a generated client
        offers ``None`` for ``renotify_seconds`` alone."""
        properties = app.openapi()["components"]["schemas"]["MonitorUpdate"]["properties"]
        nullable = {
            name
            for name, schema in properties.items()
            if {"type": "null"} in schema.get("anyOf", []) or "default" in schema
        }
        assert nullable == {"renotify_seconds"}

    @pytest.mark.parametrize("model", ["MonitorCreate", "MonitorUpdate"])
    def test_the_seconds_bounds_stay_json_schema(self, model):
        """With the boolean check inside the Optional, pydantic published
        renotify's bounds as its own ``gt`` and ``le``, which no client reads."""
        properties = app.openapi()["components"]["schemas"][model]["properties"]
        for field in SECONDS:
            text_ = json.dumps(properties[field])
            assert '"gt"' not in text_ and '"le"' not in text_, text_
            assert "exclusiveMinimum" in text_ or '"minimum"' in text_, text_


#: The issue's table (#35): every one was taken as a boolean.
NOT_BOOLEANS = (0, 1, "yes", "on", "true", "1", "no", "off", "false", "0", 0.0, 1.0)


def _what(value) -> str:
    return "a string" if isinstance(value, str) else "a number"


class TestJsonTypes:
    """Pydantic's lax ``bool`` took ``0``, ``1``, ``"yes"`` and ``"off"`` for
    ``enabled``, so ``{"enabled": 0}`` paused a monitor (#35); its lax ``int``
    took ``"600"`` for seconds. Each field takes its own JSON type only."""

    async def _patch(self, api, headers, monitor, body):
        return await api.patch(f"/api/v1/monitors/{monitor['id']}", headers=headers, json=body)

    async def test_enabled_0_is_422_and_pauses_nothing(self, api, headers, monitor, db_session):
        """The issue's first row: was a 200 and a ``paused`` event."""
        response = await self._patch(api, headers, monitor, {"enabled": 0})
        assert response.status_code == 422, response.text
        (error,) = response.json()["detail"]
        assert error["loc"] == ["body", "enabled"]
        assert error["msg"] == "Value error, enabled is true or false, not a number"
        served = (await api.get(f"/api/v1/monitors/{monitor['id']}", headers=headers)).json()
        assert served["enabled"] is True
        assert await _events(db_session, monitor["id"]) == []

    @pytest.mark.parametrize("value", NOT_BOOLEANS, ids=repr)
    async def test_an_update_takes_only_a_boolean_for_enabled(self, api, headers, monitor, value):
        response = await self._patch(api, headers, monitor, {"enabled": value})
        assert response.status_code == 422, response.text
        (error,) = response.json()["detail"]
        assert error["loc"] == ["body", "enabled"]
        assert error["msg"] == f"Value error, enabled is true or false, not {_what(value)}"

    @pytest.mark.parametrize("value", NOT_BOOLEANS, ids=repr)
    async def test_a_create_takes_only_a_boolean_for_enabled(self, api, headers, value):
        response = await api.post(
            "/api/v1/monitors",
            headers=headers,
            json={
                "name": "m",
                "interval_seconds": 600,
                "title_template": "T",
                "body_template": "B",
                "enabled": value,
            },
        )
        assert response.status_code == 422, response.text
        (error,) = response.json()["detail"]
        assert error["loc"] == ["body", "enabled"]
        assert error["msg"] == f"Value error, enabled is true or false, not {_what(value)}"

    @pytest.mark.parametrize("value", [False, True])
    async def test_a_boolean_still_pauses_and_resumes(self, api, headers, value):
        monitor = await _create(api, headers, enabled=not value)
        response = await self._patch(api, headers, monitor, {"enabled": value})
        assert response.status_code == 200, response.text
        assert response.json()["enabled"] is value

    @pytest.mark.parametrize("value", ["600", " 600 ", "600.0", "1e3"])
    @pytest.mark.parametrize("field", SECONDS)
    async def test_an_update_takes_no_string_for_seconds(self, api, headers, monitor, field, value):
        """Was stored as 600: lax ``int`` parses a string of digits."""
        response = await self._patch(api, headers, monitor, {field: value})
        assert response.status_code == 422, response.text
        (error,) = response.json()["detail"]
        assert error["loc"] == ["body", field]
        assert error["msg"] == f"Value error, {field} is a number of seconds, not a string"

    @pytest.mark.parametrize("field", SECONDS)
    async def test_a_create_takes_no_string_for_seconds(self, api, headers, field):
        response = await api.post(
            "/api/v1/monitors",
            headers=headers,
            json={
                "name": "m",
                "interval_seconds": 600,
                "title_template": "T",
                "body_template": "B",
                field: "600",
            },
        )
        assert response.status_code == 422, response.text
        (error,) = response.json()["detail"]
        assert error["loc"] == ["body", field]
        assert error["msg"] == f"Value error, {field} is a number of seconds, not a string"


class TestTenantIsolation:
    async def test_another_tenant_cannot_see_or_check_in(self, api, monitor, db_session):
        """The check-in URL is guessable from a ULID; ownership is the guard."""
        other = Tenant(name=f"other-{secrets.token_hex(4)}")
        db_session.add(other)
        await db_session.flush()
        _, raw = await mint(db_session, other.id, "other", "production")
        intruder = {HEADER: raw}

        assert (await api.get("/api/v1/monitors", headers=intruder)).json() == []
        assert (
            await api.get(f"/api/v1/monitors/{monitor['id']}", headers=intruder)
        ).status_code == 404
        assert (await _checkin(api, intruder, monitor)).status_code == 404
