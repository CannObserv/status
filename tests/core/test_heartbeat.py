"""Tests for src/core/heartbeat.py — the pings that watch the sweep (#1) and the API (#13).

healthchecks.io and the API's ``/ready`` are reached through respx, never the
network. What matters: the right check gets the right signal, the ping key
never reaches a log line, and nothing a ping does can fail the sweep that
sent it.
"""

import asyncio
import json
import logging
import time

import httpx2
import pytest
import respx

from src.core import heartbeat
from src.core.heartbeat import (
    API_BODY_LIMIT,
    API_CHECK,
    API_READY_URL,
    CREDENTIAL_NAME,
    NOTIFIER_CHECK,
    PING_BASE_URL,
    SWEEP_CHECK,
    Heartbeat,
    Signal,
    heartbeat_from_environment,
    ping,
)
from src.core.sweep import SweepReport

KEY = "pk_test_0123456789abcdef"
PROD_DB = "postgresql+asyncpg://status@localhost/status"
DEV_DB = "postgresql+asyncpg://status@localhost/status_dev"


@pytest.fixture(autouse=True)
def _restore_httpx_filters():
    """Each Heartbeat adds a filter to the process-wide httpx2 logger; take them back."""
    httpx_logger = logging.getLogger("httpx2")
    saved = list(httpx_logger.filters)
    yield
    httpx_logger.filters[:] = saved


@pytest.fixture
def pings():
    """healthchecks.io: every ping answered ``OK``, until a test says not."""
    with respx.mock(base_url=PING_BASE_URL, assert_all_called=False) as mock:
        mock.post(url__regex=r".*").respond(200, text="OK")
        yield mock


#: ``/ready`` from the production API, as it answers today.
READY = {
    "status": "ready",
    "db": True,
    "database": "status",
    "environment": "production",
    "schema_state": "current",
}


#: Tries the probe gets before the ``api_clock`` closes its window.
TRIES = 3

#: Longer than any test may take: a try that stalls this long was never cut off.
STALL_SECONDS = 60


class ApiClock:
    """``heartbeat``'s ``asyncio`` under test: the API's window closes on a counted try (#91).

    ``timeout`` is asyncio's own, kept so the test can close it. ``sleep`` counts
    retries and closes the window in the ``tries``-th, the way a window closes
    while the probe waits to retry. Nothing depends on how fast the host is, so the
    production window and retry (20 s, 2 s) stay as they are and are recorded.
    """

    def __init__(self, tries: int):
        self.tries = tries
        self.timeouts: list[float] = []
        self.sleeps: list[float] = []
        self._latest: asyncio.Timeout | None = None

    def timeout(self, delay: float) -> asyncio.Timeout:
        self.timeouts.append(delay)
        self._latest = asyncio.timeout(delay)
        return self._latest

    async def sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        if len(self.sleeps) >= self.tries:
            self.close()
            # Cancelled here, at once: the wait itself is never served.
            await asyncio.sleep(delay)
        await asyncio.sleep(0)

    def close(self) -> None:
        """Close the window now: the probe's timeout, the latest one entered."""
        self._latest.reschedule(asyncio.get_running_loop().time())


@pytest.fixture
def api_clock(monkeypatch) -> ApiClock:
    """The probe's window and retry, run by tries rather than wall time."""
    clock = ApiClock(TRIES)
    monkeypatch.setattr(heartbeat, "asyncio", clock)
    return clock


@pytest.fixture
def api(api_clock):
    """The production API's ``/ready``: ready, until a test says not."""
    with respx.mock(assert_all_called=False) as mock:
        mock.get(API_READY_URL, name="ready").respond(200, json=READY)
        yield mock


def _paths(mock) -> list[str]:
    return [call.request.url.path for call in mock.calls]


def _report(**fields) -> SweepReport:
    return SweepReport(checked=3, **fields)


class TestSweepCompleted:
    async def test_pings_both_checks_success(self, pings):
        await Heartbeat(KEY).sweep_completed(_report())
        assert _paths(pings) == [f"/{KEY}/{SWEEP_CHECK}", f"/{KEY}/{NOTIFIER_CHECK}"]

    async def test_the_sweep_ping_carries_the_counts_only(self, pings):
        await Heartbeat(KEY).sweep_completed(
            _report(
                alerted=["01J1"],
                owed=[],
                redelivered={"01J2": "capped"},
                resent={"01J3": {"recovery": "succeeded", "cleared": "refused"}},
                redelivered_notices={
                    "01J4": {"recovery": "succeeded", "cleared": "capped"},
                    "01J5": {"cleared": "ended"},
                },
            )
        )
        body = json.loads(pings.calls[0].request.content)
        assert body == {
            "checked": 3,
            "alerted": 1,
            "owed": 0,
            "undeliverable": 0,
            "redelivered": 1,
            "resent": 2,
            "redelivered_notices": 3,
            "undelivered": 0,
            "undelivered_notices": 0,
        }

    async def test_notifier_unreachable_fails_the_notifier_check(self, pings):
        await Heartbeat(KEY).sweep_completed(_report(notifier_ok=False))
        assert _paths(pings) == [f"/{KEY}/{SWEEP_CHECK}", f"/{KEY}/{NOTIFIER_CHECK}/fail"]

    async def test_an_owed_alert_fails_the_notifier_check(self, pings):
        """notifier answered /health but did not take the alert: not reachable enough."""
        await Heartbeat(KEY).sweep_completed(_report(owed=["01J1"]))
        assert _paths(pings)[1] == f"/{KEY}/{NOTIFIER_CHECK}/fail"
        assert b"1 alert(s) owed" in pings.calls[1].request.content

    async def test_an_undelivered_alert_fails_the_notifier_check(self, pings):
        """notifier took the alert and could not deliver it (#6)."""
        await Heartbeat(KEY).sweep_completed(
            _report(undelivered={"01J1": "failed", "01J2": "partial", "01J3": "failed"})
        )
        assert _paths(pings)[1] == f"/{KEY}/{NOTIFIER_CHECK}/fail"
        assert pings.calls[1].request.content == b"3 alert(s) undelivered (2 failed, 1 partial)"

    async def test_unreachable_does_not_hide_earlier_undelivered_alerts(self, pings):
        """Fixing the outage will not deliver them; the body must still say so."""
        await Heartbeat(KEY).sweep_completed(
            _report(notifier_ok=False, undelivered={"01J1": "failed"})
        )
        assert pings.calls[1].request.content == (
            b"notifier unreachable at sweep start; 1 alert(s) undelivered (1 failed)"
        )

    async def test_owed_and_undelivered_are_both_named(self, pings):
        await Heartbeat(KEY).sweep_completed(_report(owed=["01J1"], undelivered={"01J2": "failed"}))
        assert pings.calls[1].request.content == (
            b"1 alert(s) owed; 1 alert(s) undelivered (1 failed)"
        )

    async def test_an_undelivered_notice_fails_the_notifier_check(self, pings):
        """A recovery or report notifier took and could not deliver (#8)."""
        await Heartbeat(KEY).sweep_completed(
            _report(
                undelivered_notices={
                    "01J1": {"recovery": "partial", "report": "failed"},
                    "01J2": {"report": "failed"},
                }
            )
        )
        assert _paths(pings)[1] == f"/{KEY}/{NOTIFIER_CHECK}/fail"
        assert pings.calls[1].request.content == (
            b"3 check-in notice(s) undelivered (1 recovery partial, 2 report failed)"
        )

    async def test_a_cleared_notice_is_named_as_one(self, pings):
        """#28's third kind, in the same body."""
        await Heartbeat(KEY).sweep_completed(
            _report(undelivered_notices={"01J1": {"cleared": "failed"}})
        )
        assert (
            pings.calls[1].request.content == b"1 check-in notice(s) undelivered (1 cleared failed)"
        )

    async def test_notices_notifier_never_took_are_counted_beside_them(self, pings):
        """Counted beside notifier's statuses, by name: the body tells a lost
        notice from a failed one."""
        await Heartbeat(KEY).sweep_completed(
            _report(
                undelivered_notices={
                    "01J1": {"recovery": "not_accepted", "report": "failed"},
                    "01J2": {"report": "not_accepted"},
                }
            )
        )
        assert _paths(pings)[1] == f"/{KEY}/{NOTIFIER_CHECK}/fail"
        assert pings.calls[1].request.content == (
            b"3 check-in notice(s) undelivered "
            b"(1 recovery not_accepted, 1 report failed, 1 report not_accepted)"
        )

    async def test_notices_are_counted_in_the_sweep_ping(self, pings):
        await Heartbeat(KEY).sweep_completed(
            _report(undelivered_notices={"01J1": {"recovery": "failed", "report": "failed"}})
        )
        assert json.loads(pings.calls[0].request.content)["undelivered_notices"] == 2

    async def test_undelivered_alerts_and_notices_are_both_named(self, pings):
        await Heartbeat(KEY).sweep_completed(
            _report(
                undelivered={"01J1": "failed"}, undelivered_notices={"01J2": {"report": "failed"}}
            )
        )
        assert pings.calls[1].request.content == (
            b"1 alert(s) undelivered (1 failed); 1 check-in notice(s) undelivered (1 report failed)"
        )


class TestSweepFailed:
    async def test_fails_the_sweep_check_only(self, pings):
        await Heartbeat(KEY).sweep_failed(RuntimeError("boom"))
        assert _paths(pings) == [f"/{KEY}/{SWEEP_CHECK}/fail"]

    async def test_sends_the_exception_type_not_its_message(self, pings):
        """An exception message can carry SQL, monitor names or a URL; the type cannot."""
        await Heartbeat(KEY).sweep_failed(RuntimeError("password=hunter2"))
        assert pings.calls[0].request.content == b"RuntimeError"


class TestApiChecked:
    """#13: the production API, by the name consumers use, answers ``/ready``."""

    async def test_a_ready_api_pings_success_with_its_answer(self, pings, api):
        await Heartbeat(KEY).api_checked()
        assert _paths(pings) == [f"/{KEY}/{API_CHECK}"]
        assert pings.calls[0].request.content == b"200 " + api.calls[0].response.content

    async def test_not_ready_fails_the_api_check_with_its_answer(self, pings, api):
        """503: the database, or a schema behind the code. The body says which."""
        api.routes["ready"].respond(503, json={"status": "not_ready", "db": False})
        await Heartbeat(KEY).api_checked()
        assert _paths(pings) == [f"/{KEY}/{API_CHECK}/fail"]
        assert pings.calls[0].request.content.startswith(b"503 ")
        assert b"not_ready" in pings.calls[0].request.content

    async def test_another_environment_is_not_ready(self, pings, api):
        """:9000 recording check-ins where the production sweep never reads them."""
        api.routes["ready"].respond(
            200, json={**READY, "database": "status_dev", "environment": "development"}
        )
        await Heartbeat(KEY).api_checked()
        assert _paths(pings) == [f"/{KEY}/{API_CHECK}/fail"]
        assert b"development" in pings.calls[0].request.content

    @pytest.mark.parametrize("body", ["<html>bad gateway</html>", "[]"])
    async def test_an_answer_that_is_not_readys_is_not_ready(self, pings, api, body):
        api.routes["ready"].respond(200, text=body)
        await Heartbeat(KEY).api_checked()
        assert _paths(pings) == [f"/{KEY}/{API_CHECK}/fail"]

    async def test_a_long_answer_is_cut_short(self, pings, api):
        api.routes["ready"].respond(500, text="x" * 10_000)
        await Heartbeat(KEY).api_checked()
        assert pings.calls[0].request.content == b"500 " + b"x" * API_BODY_LIMIT

    @pytest.mark.parametrize(
        ("error", "body"),
        [
            # What httpx says here with nothing listening, and with no MagicDNS.
            (
                httpx2.ConnectError("All connection attempts failed"),
                b"ConnectError: All connection attempts failed",
            ),
            (
                httpx2.ConnectError("[Errno -2] Name or service not known"),
                b"ConnectError: [Errno -2] Name or service not known",
            ),
            # No message to add: the type alone.
            (httpx2.ConnectTimeout(""), b"ConnectTimeout"),
        ],
        ids=["refused", "unresolved", "silent"],
    )
    async def test_unreachable_throughout_sends_the_error(self, pings, api, error, body):
        """Retried until the window closes, then down. The URL carries no key, so the
        message goes too: it is what tells nothing listening from no name."""
        api.routes["ready"].mock(side_effect=error)
        await Heartbeat(KEY).api_checked()
        assert _paths(pings) == [f"/{KEY}/{API_CHECK}/fail"]
        assert pings.calls[0].request.content == body
        assert api.routes["ready"].call_count == TRIES

    async def test_a_slow_host_changes_nothing(self, pings, api):
        """#91: a starved runner, one try holding the CPU past any short wall-clock
        window. The tries and the body are the same as on an idle one."""

        def slow_refusal(request):
            if api.routes["ready"].call_count == 1:
                time.sleep(0.3)
            raise httpx2.ConnectError("refused")

        api.routes["ready"].mock(side_effect=slow_refusal)
        await Heartbeat(KEY).api_checked()
        assert pings.calls[0].request.content == b"ConnectError: refused"
        assert api.routes["ready"].call_count == TRIES

    async def test_a_restart_inside_the_window_is_not_an_outage(self, pings, api):
        """2026-10-01 14:54:10: deploy.sh's forced pass ended 0.2 s before uvicorn listened."""
        api.routes["ready"].side_effect = [
            httpx2.ConnectError("refused"),
            httpx2.ConnectError("refused"),
            httpx2.Response(200, json=READY),
        ]
        await Heartbeat(KEY).api_checked()
        assert _paths(pings) == [f"/{KEY}/{API_CHECK}"]
        assert api.routes["ready"].call_count == 3

    async def test_a_stalled_api_is_cut_off_at_the_window(self, pings, api, api_clock):
        """The window bounds the whole probe, however many tries are still in flight."""
        answered = []

        async def stall(request):
            api_clock.close()
            await asyncio.sleep(STALL_SECONDS)
            answered.append(request)
            return httpx2.Response(200, json=READY)

        api.routes["ready"].mock(side_effect=stall)
        await Heartbeat(KEY).api_checked()
        assert answered == []
        assert _paths(pings) == [f"/{KEY}/{API_CHECK}/fail"]
        assert pings.calls[0].request.content == b"TimeoutError"

    async def test_a_try_cut_off_by_the_window_reports_the_hang(self, pings, api, api_clock):
        """Not the try before it: the body describes how the window ended."""

        stalled = []

        async def stall(request):
            # respx records a call when it returns; this one never does.
            stalled.append(request)
            api_clock.close()
            await asyncio.sleep(STALL_SECONDS)
            return httpx2.Response(200, json=READY)

        api.routes["ready"].side_effect = [httpx2.Response(503, json={"db": False}), stall]
        await Heartbeat(KEY).api_checked()
        assert len(stalled) == 1
        assert pings.calls[0].request.content == b"TimeoutError"

    async def test_the_probe_asks_for_productions_window_and_retry(self, pings, api, api_clock):
        """#91: the tests close the window by count, so nothing shrinks the window or
        the retry to fit one. The probe's one bound is the window, entered first."""
        api.routes["ready"].mock(side_effect=httpx2.ConnectError("refused"))
        await Heartbeat(KEY).api_checked()
        assert api_clock.timeouts[0] == heartbeat.API_WINDOW_SECONDS
        assert api_clock.sleeps == [heartbeat.API_RETRY_SECONDS] * TRIES

    async def test_not_ready_is_a_journal_warning_too(self, pings, api, caplog):
        api.routes["ready"].respond(503, json={"status": "not_ready", "db": False})
        with caplog.at_level("WARNING"):
            await Heartbeat(KEY).api_checked()
        assert any("not_ready" in r.getMessage() for r in caplog.records)

    async def test_a_failed_ping_never_raises(self, pings, api):
        pings.routes.clear()
        pings.post(url__regex=r".*").mock(side_effect=httpx2.ConnectError("refused"))
        await Heartbeat(KEY).api_checked()


class TestAPingNeverFailsTheSweep:
    @pytest.mark.parametrize(
        "error", [httpx2.ConnectError("refused"), httpx2.ReadTimeout("slow")], ids=repr
    )
    async def test_a_network_error_is_logged_and_swallowed(self, pings, caplog, error):
        pings.routes.clear()
        pings.post(url__regex=r".*").mock(side_effect=error)
        with caplog.at_level("WARNING"):
            await Heartbeat(KEY).sweep_completed(_report())
        assert any("ping" in r.message for r in caplog.records)

    async def test_a_stalled_endpoint_is_cut_off_at_the_timeout(self, pings, caplog, monkeypatch):
        """The bound is on the whole ping; httpx's own timeout is per phase."""
        monkeypatch.setattr(heartbeat, "PING_TIMEOUT_SECONDS", 0.05)

        async def stall(request):
            await asyncio.sleep(5)
            return httpx2.Response(200)

        pings.routes.clear()
        pings.post(url__regex=r".*").mock(side_effect=stall)
        started = time.monotonic()
        with caplog.at_level("WARNING"):
            await Heartbeat(KEY).sweep_failed(RuntimeError())
        assert time.monotonic() - started < 1
        assert any("TimeoutError" in r.message for r in caplog.records)

    async def test_a_non_2xx_answer_is_logged(self, pings, caplog):
        """404 is healthchecks' answer for a slug with no check behind it."""
        pings.routes.clear()
        pings.post(url__regex=r".*").respond(404, text="not found")
        with caplog.at_level("WARNING"):
            await Heartbeat(KEY).sweep_failed(RuntimeError())
        assert any("404" in r.message for r in caplog.records)

    async def test_the_key_never_reaches_the_request_log(self, pings, caplog):
        """httpx2 logs every request's URL at INFO, and the URL holds the key."""
        with caplog.at_level("DEBUG"):
            await Heartbeat(KEY).sweep_completed(_report())
        assert any(r.name == "httpx2" for r in caplog.records)
        assert all(KEY not in r.getMessage() for r in caplog.records)

    async def test_the_key_never_reaches_an_error_log_line(self, pings, caplog):
        pings.routes.clear()
        pings.post(url__regex=r".*").mock(
            side_effect=httpx2.ConnectError(f"refused {PING_BASE_URL}/{KEY}/x")
        )
        with caplog.at_level("DEBUG"):
            await Heartbeat(KEY).sweep_completed(_report())
        assert caplog.records
        assert all(KEY not in r.getMessage() for r in caplog.records)


class TestPing:
    """One ping to any check, for callers other than the sweep (#12)."""

    @pytest.mark.parametrize(
        ("signal", "suffix"),
        [(Signal.UP, ""), (Signal.FAIL, "/fail"), (Signal.LOG, "/log")],
        ids=lambda v: getattr(v, "name", v),
    )
    async def test_each_signal_has_its_endpoint(self, pings, signal, suffix):
        await ping(KEY, "some-check", signal, "body")
        assert _paths(pings) == [f"/{KEY}/some-check{suffix}"]
        assert pings.calls[0].request.content == b"body"

    async def test_the_key_never_reaches_the_request_log(self, pings, caplog):
        with caplog.at_level("DEBUG"):
            await ping(KEY, "some-check", Signal.UP, "body")
        assert any(r.name == "httpx2" for r in caplog.records)
        assert all(KEY not in r.getMessage() for r in caplog.records)

    async def test_never_raises(self, pings, caplog):
        pings.routes.clear()
        pings.post(url__regex=r".*").mock(side_effect=httpx2.ConnectError("refused"))
        with caplog.at_level("WARNING"):
            await ping(KEY, "some-check", Signal.FAIL, "body")
        assert any("some-check" in r.message for r in caplog.records)


class TestHeartbeatFromEnvironment:
    def test_production_with_a_key(self, tmp_path):
        (tmp_path / CREDENTIAL_NAME).write_text(f"{KEY}\n")
        env = {"DATABASE_URL": PROD_DB, "CREDENTIALS_DIRECTORY": str(tmp_path)}
        assert isinstance(heartbeat_from_environment(env), Heartbeat)

    def test_production_without_a_key_warns(self, tmp_path, caplog):
        """The unit's newline fallback: the sweep runs, and says it is unwatched."""
        (tmp_path / CREDENTIAL_NAME).write_text("\n")
        env = {"DATABASE_URL": PROD_DB, "CREDENTIALS_DIRECTORY": str(tmp_path)}
        with caplog.at_level("WARNING"):
            assert heartbeat_from_environment(env) is None
        assert any(CREDENTIAL_NAME in r.message for r in caplog.records)

    def test_development_never_pings_even_with_a_key(self, tmp_path):
        (tmp_path / CREDENTIAL_NAME).write_text(KEY)
        env = {"DATABASE_URL": DEV_DB, "CREDENTIALS_DIRECTORY": str(tmp_path)}
        assert heartbeat_from_environment(env) is None

    def test_an_unparseable_database_url_never_pings(self, tmp_path):
        (tmp_path / CREDENTIAL_NAME).write_text(KEY)
        env = {"DATABASE_URL": "nonsense", "CREDENTIALS_DIRECTORY": str(tmp_path)}
        assert heartbeat_from_environment(env) is None


def test_the_redaction_is_installed_once_per_key():
    Heartbeat(KEY)
    Heartbeat(KEY)
    httpx_filters = logging.getLogger("httpx2").filters
    assert sum(getattr(f, "key", None) == KEY for f in httpx_filters) == 1
