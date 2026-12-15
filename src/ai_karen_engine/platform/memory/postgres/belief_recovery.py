"""Durable belief-projection recovery and governed historical reconciliation.

KPERSONAL-01H Correction C: MemoryFormation persists canonical evidence before
invoking derived projection, and those operations are not one transaction.
Committed evidence awaiting belief resolution must never be mistaken for a
completely reconciled belief, so this module provides the durable recovery
lifecycle over existing canonical rows:

- A profile-relevant committed event with no ProfileFact row and no terminal
  relational projection status is pending by definition. The scan below is
  idempotent and derives recovery evidence from the ledger itself, so a crash
  between persist and projection still leaves an observable gap.
- Explicit projection failures are also recorded durably (projection_status)
  and retried by the same replay path.

Correction D: historical reconciliation reuses the same governed replay for
previously committed eligible assertions that lack both a belief projection
and a conflict record. Stored classifier semantics are replayed verbatim —
historical text is never reclassified — and deleted, expired, revoked or
unauthorized evidence is never revived.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import and_, func, or_, select

from ai_karen_engine.core.memory.signals import MemorySignal
from ai_karen_engine.persistence.postgres.transactions import (
    async_transaction_scope,
)

from .belief_conflict import (
    STATUS_COMPLETED,
    STATUS_CONFLICT_RECORDED,
    PROFILE_PROJECTION_STORE,
)
from .consent_filter import recallable_memory_event
from .derived_projector import PostgresDerivedMemoryProjector
from .ledger_models import (
    MemoryAssertion,
    MemoryEvent,
    ProfileFact,
    ProjectionStatus,
)

PROFILE_SIGNAL_TYPES = frozenset({"identity_fact", "profile_fact", "preference"})

TERMINAL_PROFILE_STATUSES = frozenset({
    STATUS_COMPLETED,
    STATUS_CONFLICT_RECORDED,
    "quarantined_uncertain",
})

# Failed relational replays stop being retried automatically after this many
# recorded attempts; the durable failure row remains visible for inspection.
REPLAY_RETRY_CAP = 5


def rebuild_signal_from_event(event: MemoryEvent) -> MemorySignal | None:
    """Rebuild the canonical MemorySignal from a committed ledger payload.

    Only classifier-owned signal semantics stored at formation time are used.
    No text is reclassified and no authorization is invented here.
    """
    payload = event.payload if isinstance(event.payload, dict) else {}
    custom = (
        payload.get("metadata", {}).get("custom")
        if isinstance(payload.get("metadata"), dict)
        else None
    )
    if not isinstance(custom, dict):
        return None
    semantics = custom.get("signal_semantics")
    if not isinstance(semantics, dict):
        return None
    signal_type = str(custom.get("signal_type") or semantics.get("signal_type") or "")
    text = str(payload.get("content") or "")
    if signal_type not in PROFILE_SIGNAL_TYPES or not text.strip():
        return None
    try:
        confidence = float(event.confidence)
    except (TypeError, ValueError):
        confidence = 0.5
    entities = custom.get("entities")
    keywords = custom.get("keywords")
    scope = str(custom.get("scope") or "user")
    return MemorySignal(
        text=text,
        signal_type=signal_type,
        confidence=max(0.0, min(1.0, confidence)),
        entities=entities if isinstance(entities, list) else [],
        keywords=keywords if isinstance(keywords, list) else [],
        scope=scope,
        metadata=dict(semantics),
    )


def _eligible_assertion(now: datetime):
    """Match currently valid, consented assertions to their scoped event."""
    return and_(
        MemoryAssertion.event_id == MemoryEvent.event_id,
        MemoryAssertion.tenant_id == MemoryEvent.tenant_id,
        MemoryAssertion.user_id == MemoryEvent.user_id,
        MemoryAssertion.consent_state == "granted",
        or_(MemoryAssertion.valid_from.is_(None), MemoryAssertion.valid_from <= now),
        or_(MemoryAssertion.valid_to.is_(None), MemoryAssertion.valid_to > now),
    )


def _profile_payload():
    """Select stamped profile evidence before applying the recovery limit."""
    custom = MemoryEvent.payload["metadata"]["custom"]
    semantics = custom["signal_semantics"]
    signal_type = func.coalesce(
        func.nullif(custom["signal_type"].astext, ""),
        semantics["signal_type"].astext,
        "",
    )
    return and_(
        func.jsonb_typeof(custom) == "object",
        func.jsonb_typeof(semantics) == "object",
        signal_type.in_(sorted(PROFILE_SIGNAL_TYPES)),
        func.jsonb_typeof(MemoryEvent.payload["content"]) == "string",
        MemoryEvent.payload["content"].astext.op("~")("[^[:space:]]"),
    )


def _pending_events_statement(
    *, tenant_id: uuid.UUID, user_id: uuid.UUID | None,
    now: datetime, limit: int,
):
    owner = user_id if user_id is not None else MemoryEvent.user_id
    fact_exists = (
        select(ProfileFact.fact_id).where(
            ProfileFact.event_id == MemoryEvent.event_id,
            ProfileFact.tenant_id == MemoryEvent.tenant_id,
            ProfileFact.user_id == MemoryEvent.user_id,
        ).correlate(MemoryEvent).exists()
    )
    assertion_exists = (
        select(MemoryAssertion.assertion_id)
        .where(_eligible_assertion(now))
        .correlate(MemoryEvent).exists()
    )
    terminal_or_exhausted = (
        select(ProjectionStatus.event_id).where(
            ProjectionStatus.event_id == MemoryEvent.event_id,
            ProjectionStatus.target_store == PROFILE_PROJECTION_STORE,
            or_(
                ProjectionStatus.status.in_(TERMINAL_PROFILE_STATUSES),
                and_(
                    ProjectionStatus.status == "failed",
                    ProjectionStatus.retry_count >= REPLAY_RETRY_CAP,
                ),
            ),
        ).correlate(MemoryEvent).exists()
    )
    return (
        select(MemoryEvent.event_id, MemoryEvent.user_id)
        .where(
            recallable_memory_event(tenant_id=tenant_id, user_id=owner, now=now),
            MemoryEvent.event_type == "memory_persisted",
            _profile_payload(),
            assertion_exists,
            ~fact_exists,
            ~terminal_or_exhausted,
        )
        .order_by(MemoryEvent.created_at.asc(), MemoryEvent.event_id.asc())
        .limit(limit)
    )


async def replay_profile_projection_for_event(
    projector: PostgresDerivedMemoryProjector,
    *,
    tenant_id: str,
    user_id: str,
    event_id: str,
    source_type_override: str | None = None,
) -> dict[str, Any]:
    """Replay the relational profile projection for one committed event.

    Idempotent: the projector deduplicates by event identity and the conflict
    writer deduplicates by conflict relationship identity. ``source_type_override``
    is reserved for the governed conflict-resolution service: when an
    authenticated owner confirms competing evidence, the replay carries the
    dedicated profile-correction ingress identity so the canonical trust gate
    — not this module — decides whether the promotion is a trusted correction.
    """
    event_uuid = uuid.UUID(str(event_id))
    tenant_uuid = uuid.UUID(str(tenant_id))
    user_uuid = uuid.UUID(str(user_id))
    now = datetime.utcnow()
    async with async_transaction_scope(tenant_id=str(tenant_id)) as session:
        row = (
            await session.execute(
                select(MemoryEvent, MemoryAssertion.assertion_id)
                .join(MemoryAssertion, _eligible_assertion(now))
                .where(
                    MemoryEvent.event_id == event_uuid,
                    MemoryEvent.event_type == "memory_persisted",
                    recallable_memory_event(
                        tenant_id=tenant_uuid, user_id=user_uuid, now=now,
                    ),
                    _profile_payload(),
                )
                .order_by(
                    MemoryAssertion.created_at.desc(),
                    MemoryAssertion.assertion_id.desc(),
                )
                .limit(1)
            )
        ).first()
    if row is None:
        # Do not disclose out-of-scope or currently ineligible evidence.
        return {"event_id": str(event_id), "outcome": "event_not_found"}
    event, assertion_id = row
    signal = rebuild_signal_from_event(event)
    if signal is None:
        return {"event_id": str(event_id), "outcome": "skipped_not_profile_evidence"}

    payload = event.payload if isinstance(event.payload, dict) else {}
    custom = (
        payload.get("metadata", {}).get("custom")
        if isinstance(payload.get("metadata"), dict) else {}
    )
    custom = custom if isinstance(custom, dict) else {}
    runtime_metadata = {
        key: value for key, value in custom.items()
        if key not in ("signal_semantics", "runtime_context")
    }

    try:
        results = await projector.project(
            tenant_id=tenant_id,
            user_id=user_id,
            event_id=str(event_uuid),
            memory_id=str(assertion_id),
            signal=signal,
            confidence=signal.confidence,
            # Persisted provenance stays the canonical committed event's
            # source type; the override feeds only the correction trust gate.
            source_type=str(event.source_type),
            source_ref=event.source_ref,
            metadata=runtime_metadata,
            trust_source_type=(
                str(source_type_override) if source_type_override else None
            ),
        )
    except Exception as exc:  # noqa: BLE001 - recovery records the failure class
        return {
            "event_id": str(event_id),
            "outcome": "failed",
            "error_type": type(exc).__name__,
        }
    return {
        "event_id": str(event_id),
        "outcome": "replayed",
        "projection_results": {k: bool(v) for k, v in (results or {}).items()},
    }


async def replay_pending_profile_projections(
    projector: PostgresDerivedMemoryProjector,
    *,
    tenant_id: str,
    user_id: str,
    batch_limit: int = 50,
) -> dict[str, Any]:
    """Find and replay committed profile evidence missing belief state.

    Pending definition: a committed, consented, profile-relevant event whose
    assertion exists but has neither an active/historical ProfileFact row nor
    a terminal relational projection status. This closes the crash window
    between evidence persistence and projection.
    """
    tenant_uuid = uuid.UUID(str(tenant_id))
    user_uuid = uuid.UUID(str(user_id))
    async with async_transaction_scope(tenant_id=str(tenant_id)) as session:
        candidates = (
            await session.execute(_pending_events_statement(
                tenant_id=tenant_uuid, user_id=user_uuid,
                now=datetime.utcnow(), limit=max(1, min(int(batch_limit), 200)),
            ))
        ).all()
    outcomes: list[dict[str, Any]] = []
    for event_id, event_owner in candidates:
        outcomes.append(await replay_profile_projection_for_event(
            projector,
            tenant_id=tenant_id,
            user_id=str(event_owner),
            event_id=str(event_id),
        ))
    replayed = sum(1 for item in outcomes if item.get("outcome") == "replayed")
    return {
        "status": "success",
        "tenant_id": tenant_id,
        "user_id": user_id,
        "pending_scanned": len(candidates),
        "replayed": replayed,
        "outcomes": outcomes,
    }


async def reconcile_historical_belief_projections(
    projector: PostgresDerivedMemoryProjector,
    *,
    tenant_id: str,
    user_id: str | None = None,
    batch_limit: int = 100,
) -> dict[str, Any]:
    """Governed, idempotent reconciliation of historical belief state.

    Reuses the pending replay for eligible committed assertions that predate
    the conflict lifecycle. Provenance and consent are preserved: original
    events keep their identity, stored semantics are replayed verbatim, and
    deleted/expired/revoked evidence is never revived. Outcomes are recorded
    through the same durable projection statuses as live formation.
    """
    tenant_uuid = uuid.UUID(str(tenant_id))
    user_uuid = uuid.UUID(str(user_id)) if user_id is not None else None
    async with async_transaction_scope(tenant_id=str(tenant_id)) as session:
        candidates = (
            await session.execute(_pending_events_statement(
                tenant_id=tenant_uuid, user_id=user_uuid,
                now=datetime.utcnow(), limit=max(1, min(int(batch_limit), 500)),
            ))
        ).all()
    outcomes: list[dict[str, Any]] = []
    for event_id, event_owner in candidates:
        outcomes.append(await replay_profile_projection_for_event(
            projector,
            tenant_id=tenant_id,
            user_id=str(event_owner),
            event_id=str(event_id),
        ))
    replayed = sum(1 for item in outcomes if item.get("outcome") == "replayed")
    skipped = sum(
        1 for item in outcomes
        if str(item.get("outcome", "")).startswith("skipped")
    )
    return {
        "status": "success",
        "tenant_id": tenant_id,
        "user_id": user_id,
        "candidates_scanned": len(candidates),
        "replayed": replayed,
        "skipped": skipped,
        "outcomes": outcomes,
    }


__all__ = [
    "PROFILE_SIGNAL_TYPES",
    "rebuild_signal_from_event",
    "replay_profile_projection_for_event",
    "replay_pending_profile_projections",
    "reconcile_historical_belief_projections",
]
