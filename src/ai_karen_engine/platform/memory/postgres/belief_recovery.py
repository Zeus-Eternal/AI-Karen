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
from typing import Any

from sqlalchemy import select

from ai_karen_engine.core.memory.signals import MemorySignal
from ai_karen_engine.persistence.postgres.transactions import (
    async_transaction_scope,
)

from .belief_conflict import (
    STATUS_COMPLETED,
    STATUS_CONFLICT_RECORDED,
    PROFILE_PROJECTION_STORE,
)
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
    async with async_transaction_scope(tenant_id=str(tenant_id)) as session:
        event = (
            await session.execute(
                select(MemoryEvent).where(
                    MemoryEvent.event_id == event_uuid,
                    MemoryEvent.tenant_id == uuid.UUID(str(tenant_id)),
                    MemoryEvent.user_id == uuid.UUID(str(user_id)),
                ).limit(1)
            )
        ).scalar_one_or_none()
    if event is None:
        return {"event_id": str(event_id), "outcome": "event_not_found"}
    if str(event.consent_state or "granted") != "granted":
        return {"event_id": str(event_id), "outcome": "skipped_consent_not_granted"}

    signal = rebuild_signal_from_event(event)
    if signal is None:
        return {"event_id": str(event_id), "outcome": "skipped_not_profile_evidence"}

    assertion_id = (
        await _assertion_id_for_event(tenant_id, user_id, event_uuid)
    )
    if assertion_id is None:
        return {"event_id": str(event_id), "outcome": "skipped_missing_assertion"}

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
            confidence=max(0.0, min(1.0, float(event.confidence or 0.5))),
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
        fact_event_ids = select(ProfileFact.event_id).where(
            ProfileFact.tenant_id == tenant_uuid,
            ProfileFact.user_id == user_uuid,
        )
        # Terminal statuses live per (event, store); unresolved retries are
        # identified by status, not by absence alone. Permanently failing
        # replays (retry cap reached) are excluded from automatic retries.
        exhausted_status_event_ids = (
            select(ProjectionStatus.event_id)
            .where(
                ProjectionStatus.target_store == PROFILE_PROJECTION_STORE,
                ProjectionStatus.status == "failed",
                ProjectionStatus.retry_count >= REPLAY_RETRY_CAP,
            )
        )
        terminal_status_event_ids = (
            select(ProjectionStatus.event_id)
            .where(
                ProjectionStatus.target_store == PROFILE_PROJECTION_STORE,
                ProjectionStatus.status.in_(TERMINAL_PROFILE_STATUSES),
            )
        )
        pending_events = (
            await session.execute(
                select(MemoryEvent.event_id)
                .where(
                    MemoryEvent.tenant_id == tenant_uuid,
                    MemoryEvent.user_id == user_uuid,
                    MemoryEvent.event_type == "memory_persisted",
                    MemoryEvent.consent_state == "granted",
                    MemoryEvent.event_id.not_in(fact_event_ids),
                    MemoryEvent.event_id.not_in(terminal_status_event_ids),
                    MemoryEvent.event_id.not_in(exhausted_status_event_ids),
                )
                .order_by(MemoryEvent.created_at.asc())
                .limit(max(1, min(int(batch_limit), 200)))
            )
        ).scalars().all()
    event_ids = [str(value) for value in pending_events]
    outcomes: list[dict[str, Any]] = []
    for event_id in event_ids:
        outcomes.append(await replay_profile_projection_for_event(
            projector,
            tenant_id=tenant_id,
            user_id=user_id,
            event_id=event_id,
        ))
    replayed = sum(1 for item in outcomes if item.get("outcome") == "replayed")
    return {
        "status": "success",
        "tenant_id": tenant_id,
        "user_id": user_id,
        "pending_scanned": len(event_ids),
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
    user_uuid = uuid.UUID(str(user_id)) if user_id else None
    async with async_transaction_scope(tenant_id=str(tenant_id)) as session:
        fact_event_ids = select(ProfileFact.event_id).where(
            ProfileFact.tenant_id == tenant_uuid,
            *( [ProfileFact.user_id == user_uuid] if user_uuid else [] )
        )
        exhausted_status_event_ids = (
            select(ProjectionStatus.event_id)
            .where(
                ProjectionStatus.target_store == PROFILE_PROJECTION_STORE,
                ProjectionStatus.status == "failed",
                ProjectionStatus.retry_count >= REPLAY_RETRY_CAP,
            )
        )
        terminal_status_event_ids = (
            select(ProjectionStatus.event_id)
            .where(
                ProjectionStatus.target_store == PROFILE_PROJECTION_STORE,
                ProjectionStatus.status.in_(TERMINAL_PROFILE_STATUSES),
            )
        )
        stmt = (
            select(MemoryEvent.event_id)
            .where(
                MemoryEvent.tenant_id == tenant_uuid,
                MemoryEvent.event_type == "memory_persisted",
                MemoryEvent.consent_state == "granted",
                MemoryEvent.event_id.not_in(fact_event_ids),
                MemoryEvent.event_id.not_in(terminal_status_event_ids),
                MemoryEvent.event_id.not_in(exhausted_status_event_ids),
            )
            .order_by(MemoryEvent.created_at.asc())
            .limit(max(1, min(int(batch_limit), 500)))
        )
        if user_uuid is not None:
            stmt = stmt.where(MemoryEvent.user_id == user_uuid)
        candidate_events = (
            await session.execute(stmt)
        ).scalars().all()
        # Cheap in-transaction filter to profile-relevant payloads only.
        candidates: list[tuple[str, str]] = []
        for event_id in candidate_events:
            event = (
                await session.execute(
                    select(MemoryEvent).where(MemoryEvent.event_id == event_id).limit(1)
                )
            ).scalar_one_or_none()
            signal = rebuild_signal_from_event(event) if event is not None else None
            if signal is None:
                continue
            candidates.append((str(event_id), signal.signal_type))
    outcomes: list[dict[str, Any]] = []
    for event_id, _signal_type in candidates:
        outcomes.append(await replay_profile_projection_for_event(
            projector,
            tenant_id=tenant_id,
            user_id=user_id or str(user_uuid or ""),
            event_id=event_id,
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


async def _assertion_id_for_event(
    tenant_id: str, user_id: str, event_uuid: uuid.UUID,
) -> uuid.UUID | None:
    async with async_transaction_scope(tenant_id=str(tenant_id)) as session:
        return (
            await session.execute(
                select(MemoryAssertion.assertion_id).where(
                    MemoryAssertion.event_id == event_uuid,
                    MemoryAssertion.tenant_id == uuid.UUID(str(tenant_id)),
                    MemoryAssertion.user_id == uuid.UUID(str(user_id)),
                ).order_by(MemoryAssertion.created_at.desc()).limit(1)
            )
        ).scalar_one_or_none()


__all__ = [
    "PROFILE_SIGNAL_TYPES",
    "rebuild_signal_from_event",
    "replay_profile_projection_for_event",
    "replay_pending_profile_projections",
    "reconcile_historical_belief_projections",
]
