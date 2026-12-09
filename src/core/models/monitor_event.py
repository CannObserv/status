"""MonitorEvent model — what happened to a monitor, and when (spec D9).

State changes only: the first check-in, going missing, recovering, an
``alert`` check-in, the ``ok`` that clears a fault, being paused or resumed,
and the import that began the record. Not every check-in — that would be
~290 rows a day that nothing planned reads.

These rows are what future uptime figures and incident lists are built from,
and a history not recorded now cannot be rebuilt later. They never carry a
consumer's ``variables``: a public status page will be built on this table.
A recovery or cleared notice notifier never took keeps a copy of itself
(``notice``, #169), but that is co-status's own wording and facts, and only
for :data:`~src.core.sweep.NOTICE_WINDOW`.

Append-only, with two exceptions, both the sweep's, both so that the notice
reads as what it was, at the time it was owed:

- #169: it resends a notice notifier never took under its key, and records
  notifier's answer on the event in place;
- #175: it redelivers a recovery or cleared notice notifier accepted and did
  not deliver (``redeliver_at``), and records the status in place.
"""

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from src.core.models.base import Base, ULIDType, generate_ulid

#: Spelled here as well as in ``src.core.monitors.EventKind`` because a
#: migration must not import domain code; ``tests/core/test_monitor_models.py``
#: holds the two in step.
EVENT_KINDS = (
    "imported",
    "first_checkin",
    "missing",
    "recovered",
    "alert",
    "paused",
    "resumed",
    "cleared",
)

#: What ``notice`` holds, by name: the check-in writes these and the sweep
#: reads them (#169). Never ``**`` a copy: a field a later release adds must
#: not reach an older ``Alerter.send``.
COPY_FIELDS = ("title_template", "body_template", "variables")


class MonitorEvent(Base):
    """One state change of one monitor."""

    __tablename__ = "monitor_events"
    __table_args__ = (
        CheckConstraint(
            "kind IN (" + ", ".join(f"'{k}'" for k in EVENT_KINDS) + ")",
            name="ck_monitor_events_kind",
        ),
        # History is read per monitor, newest first.
        Index("ix_monitor_events_monitor_at", "monitor_id", "at"),
        # Each monitor's latest notice of a kind with a status, as the API
        # serves it (#20): one probe, however many rows of another kind.
        Index(
            "ix_monitor_events_notice",
            "monitor_id",
            "kind",
            "at",
            postgresql_where=text("dispatch_status IS NOT NULL"),
        ),
        # The copies the sweep expires once past the window (#169): nearly
        # always empty, so every pass's expiry costs one tiny scan.
        Index(
            "ix_monitor_events_notice_copy",
            "at",
            postgresql_where=text("notice IS NOT NULL"),
        ),
        # The schedules the sweep expires once past the window (#175): as
        # above, nearly always empty.
        Index(
            "ix_monitor_events_redeliver",
            "at",
            postgresql_where=text("redeliver_at IS NOT NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(ULIDType, primary_key=True, default=generate_ulid)
    monitor_id: Mapped[str] = mapped_column(
        ULIDType, ForeignKey("monitors.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String, nullable=False)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    #: notifier's dispatch id for the alert this event sent, when notifier
    #: accepted one. A pointer into another service's log, so not a key.
    dispatch_id: Mapped[str | None] = mapped_column(String, nullable=True)
    #: notifier's delivery ``status`` for that dispatch (``succeeded``,
    #: ``partial`` or ``failed``), or co-status's own ``not_accepted``: the
    #: check-in owed a notice and notifier never took it, so there is no
    #: dispatch id (#19). ``None`` means, by kind:
    #:
    #: - ``recovered``, ``alert``, ``cleared``: nothing was owed (no
    #:   channels, or an ``alert`` repeat inside a fault that was not due a
    #:   report, #28), or the row predates #19 (a lost notice was null then)
    #:   or #8 (no status at all);
    #: - ``missing``: notifier did not take the first alert. It is still
    #:   owed, and the monitor row, not this event, says so (#7);
    #: - every other kind: nothing is ever sent.
    #:
    #: A ``missing`` event keeps what the first send returned. A redelivery
    #: of a missing alert (#10) updates the monitor's ``last_alert_status``,
    #: never this row. A recovery or cleared notice is rewritten, by the
    #: sweep only: one left ``not_accepted`` gets the dispatch its resend
    #: found (#169), and one ``failed`` or ``partial`` gets the status its
    #: redelivery came back with (#175).
    #:
    #: The sweep surfaces a check-in notice whose status is not ``succeeded``,
    #: and the API serves each monitor's latest of each kind to its owner (#20).
    dispatch_status: Mapped[str | None] = mapped_column(String, nullable=True)
    #: The idempotency key a recovery or cleared notice was sent under, on
    #: every such event that owed one, and kept (#169). Never on a report,
    #: which has none.
    idempotency_key: Mapped[str | None] = mapped_column(String, nullable=True)
    #: The notice itself, ``{title_template, body_template, variables}``, while
    #: it is ``not_accepted`` and may still be resent (#169). Nulled once
    #: notifier answers a resend, refuses one, or the monitor has moved on,
    #: and in any case once the event is older than ``NOTICE_WINDOW``.
    #: co-status's built-in wording and facts, never a consumer's.
    notice: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    #: When the sweep next redelivers this notice's dispatch (#175): set on a
    #: recovery or cleared notice whenever ``failed`` or ``partial`` is
    #: written here, by the check-in, a resend or a redelivery, spaced by
    #: ``REDELIVERY_DELAYS`` from notifier's newest attempt. **Null means
    #: nothing is due**: delivered, never accepted, a report, or ended by a
    #: 409, a 404, the monitor moving on, or ``NOTICE_WINDOW`` passing.
    redeliver_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
