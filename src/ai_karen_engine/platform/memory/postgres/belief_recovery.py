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
    CLAIM_STALENESS_THRESHOLD_SECONDS,
    STATUS_COMPLETED,
    STATUS_CONFLICT_RECORDED,
    PROFILE_PROJECTION_STORE,
    BeliefMutationRejected,
    claim_age_seconds,
    close_conflicts_for_slot,
    parse_resolution_claim,
)
from .consent_filter import eligible_assertion_event_join, recallable_memory_event
from .derived_projector import PostgresDerivedMemoryProjector
from .ledger_models import (
    ContradictionEvent,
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
    """Match currently valid, consented assertions to their scoped event.

    Delegates to the canonical consent-filter predicate so recovery,
    conflict readers and recall share one eligibility definition.
    """
    return eligible_assertion_event_join(now)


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
    mutation_guard: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Replay the relational profile projection for one committed event.

    Idempotent: the projector deduplicates by event identity and the conflict
    writer deduplicates by conflict relationship identity. ``source_type_override``
    is reserved for the governed conflict-resolution service: when an
    authenticated owner confirms competing evidence, the replay carries the
    dedicated profile-correction ingress identity so the canonical trust gate
    — not this module — decides whether the promotion is a trusted correction.

    ``mutation_guard`` (BEL-07) is enforced by the projector inside the locked
    projection lane: a stale claim-bound revision or a lost claim rejects the
    mutation before any belief change. The read below only selects WHICH
    committed evidence replays; the projector's mutation-boundary eligibility
    gate (BEL-09) is the authoritative revalidation.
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
            mutation_guard=mutation_guard,
        )
    except BeliefMutationRejected as rejected:
        # BEL-07: the guarded mutation was refused before any change. No
        # belief changed, no conflict closed, no receipt exists.
        return {
            "event_id": str(event_id),
            "outcome": "mutation_rejected",
            "reason": rejected.reason,
        }
    except Exception as exc:  # noqa: BLE001 - recovery records the failure class
        return {
            "event_id": str(event_id),
            "outcome": "failed",
            "error_type": type(exc).__name__,
        }

    # "replayed" alone is not a belief proof (the projector may have
    # quarantined or refused the evidence). Inspect the durable relational
    # outcome so callers receive the true mutation state (BEL-09 fail-closed
    # refusal surfaces as its own outcome, not a silent no-op).
    async with async_transaction_scope(tenant_id=str(tenant_id)) as session:
        status_row = (
            await session.execute(
                select(ProjectionStatus)
                .where(
                    ProjectionStatus.event_id == event_uuid,
                    ProjectionStatus.target_store == PROFILE_PROJECTION_STORE,
                )
                .limit(1)
            )
        ).scalar_one_or_none()
    if status_row is not None and str(status_row.status) == "failed":
        if str(status_row.last_error or "") == "evidence_not_authorized_at_projection":
            return {
                "event_id": str(event_id),
                "outcome": "evidence_not_authorized",
            }
        return {
            "event_id": str(event_id),
            "outcome": "projection_failed",
            "last_error": status_row.last_error,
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


async def recover_interrupted_resolution_claims(
    *,
    tenant_id: str,
    user_id: str | None = None,
    contradiction_id: str | None = None,
    min_claim_age_seconds: float | None = None,
) -> dict[str, Any]:
    """Recover interrupted governed belief-conflict resolutions (BEL-08).

    A durable claim left behind by cancellation, process termination,
    database disconnection or application restart must never strand a
    conflict in resolution_in_progress forever. Claim age alone proves
    nothing: recovery inspects the durable canonical outcomes — the
    conflict row and the ProfileFact rows for the claim's resolution
    event — before deciding.

    Decision procedure per claimed row, under its row lock:

    - A fact projected from the claim's resolution event exists -> the
      mutation durably occurred -> finalize idempotently (close the slot's
      conflicts with the claimed decision, actor and event provenance).
    - No fact from the resolution event -> the mutation never durably
      occurred -> release the claim so the conflict returns to its prior
      open/deferred state and can be resolved again with a fresh revision.
      A correct_to correction committed before the crash remains eligible
      canonical evidence: the pending-replay authority may still project
      it as a trusted correction, which closes the slot's conflicts
      through the canonical SUPERSEDE hook — intent converges truthfully
      without recovery re-executing a mutation.

    Idempotent: recovering an already-finalized row is a no-op, and release
    only clears the claim fields. Pass ``min_claim_age_seconds=0`` to force
    inspection (explicit operator recovery and tests); the default
    threshold keeps recovery from racing a slow-but-live resolution.
    """
    threshold = (
        CLAIM_STALENESS_THRESHOLD_SECONDS
        if min_claim_age_seconds is None
        else float(min_claim_age_seconds)
    )
    tenant_uuid = uuid.UUID(str(tenant_id))
    async with async_transaction_scope(tenant_id=str(tenant_id)) as session:
        stmt = select(ContradictionEvent.contradiction_id).where(
            ContradictionEvent.tenant_id == tenant_uuid,
            ContradictionEvent.resolution_status.in_(("open", "deferred")),
            # Only rows carrying an in-band durable claim marker are
            # recovery candidates; ordinary open conflicts are untouched.
            ContradictionEvent.resolution_note.like("__claim__:%"),
        )
        if user_id is not None:
            stmt = stmt.where(ContradictionEvent.user_id == uuid.UUID(str(user_id)))
        if contradiction_id is not None:
            stmt = stmt.where(
                ContradictionEvent.contradiction_id == uuid.UUID(str(contradiction_id))
            )
        rows = (await session.execute(stmt.order_by(
            ContradictionEvent.created_at.asc()
        ))).scalars().all()
        candidates = [str(value) for value in rows]

    outcomes: list[dict[str, Any]] = []
    for candidate_id in candidates:
        outcomes.append(await _recover_one_resolution_claim(
            tenant_id=tenant_id,
            contradiction_id=candidate_id,
            min_claim_age_seconds=threshold,
        ))

    actions = [str(item.get("action")) for item in outcomes]
    return {
        "status": "success",
        "tenant_id": tenant_id,
        "claimed_scanned": len(candidates),
        "finalized": actions.count("finalized"),
        "released": actions.count("released"),
        "skipped_fresh": actions.count("skipped_fresh"),
        "no_op": actions.count("no_op"),
        "outcomes": outcomes,
    }


async def _recover_one_resolution_claim(
    *,
    tenant_id: str,
    contradiction_id: str,
    min_claim_age_seconds: float,
) -> dict[str, Any]:
    """Inspect one claimed conflict row and finalize or release it."""
    async with async_transaction_scope(tenant_id=str(tenant_id)) as session:
        row = (
            await session.execute(
                select(ContradictionEvent)
                .where(ContradictionEvent.contradiction_id == uuid.UUID(str(contradiction_id)))
                .with_for_update()
            )
        ).scalar_one_or_none()
        if row is None or str(row.resolution_status) == "resolved":
            return {"contradiction_id": contradiction_id, "action": "no_op"}
        claim = parse_resolution_claim(row.resolution_note)
        if claim is None:
            return {"contradiction_id": contradiction_id, "action": "no_op"}
        age = claim_age_seconds(claim)
        if (
            age is not None
            and age < max(0.0, min_claim_age_seconds)
            and not claim.get("legacy")
        ):
            # A fresh claim may still be owned by a live resolution; never
            # race it. Only unageable (legacy/incomplete) claims proceed.
            return {
                "contradiction_id": contradiction_id,
                "action": "skipped_fresh",
                "claim_age_seconds": age,
            }

        # Durable canonical outcome inspection — never the phase hint alone.
        # An expired claim is not proof the mutation never occurred.
        target_event_id = claim.get("correction_event_id") or claim.get("incoming_event_id")
        mutation_fact = None
        target_uuid: uuid.UUID | None = None
        if target_event_id:
            try:
                target_uuid = uuid.UUID(str(target_event_id))
                facts = (
                    await session.execute(
                        select(ProfileFact)
                        .where(
                            ProfileFact.tenant_id == row.tenant_id,
                            ProfileFact.user_id == row.user_id,
                            ProfileFact.event_id == target_uuid,
                        )
                        .limit(2)
                    )
                ).scalars().all()
                mutation_fact = next(
                    (
                        fact for fact in facts
                        if str(fact.attribute) == str(row.attribute)
                        and (
                            row.category is None
                            or str(fact.category) == str(row.category)
                        )
                    ),
                    None,
                )
            except (TypeError, ValueError):
                mutation_fact = None

        if mutation_fact is not None and target_uuid is not None:
            decision = str(claim.get("decision") or "reconciled")
            actor = str(claim.get("actor") or "") or None
            note = str(claim.get("note") or "") or (
                "finalized by interrupted-resolution recovery"
            )
            closed = await close_conflicts_for_slot(
                session,
                tenant_uuid=row.tenant_id,
                user_uuid=row.user_id,
                category=str(row.category or "preference"),
                attribute=str(row.attribute),
                slot_qualifiers=dict(row.slot_qualifiers or {}),
                cardinality=row.cardinality,
                resolution_decision=decision,
                resolution_event_uuid=target_uuid,
                resolved_by=actor,
                resolution_note=note,
            )
            row.resolution_decision = decision
            row.resolved_by = actor
            row.resolved_at = datetime.utcnow()
            row.resolution_source_event_id = target_uuid
            row.resolution_note = note
            return {
                "contradiction_id": contradiction_id,
                "action": "finalized",
                "slot_conflicts_closed": closed,
                "resolution_event_id": str(target_uuid),
                "active_fact_id": str(mutation_fact.fact_id),
            }

        # No durable mutation outcome: release so the conflict is resolvable
        # again. Ledger evidence stays immutable; a committed correction
        # event remains eligible for the pending-replay authority.
        prior_status = str(claim.get("prior_status") or "open")
        row.resolution_status = (
            prior_status if prior_status in ("open", "deferred") else "open"
        )
        row.resolution_decision = None
        row.resolved_by = None
        row.resolution_note = None
        return {
            "contradiction_id": contradiction_id,
            "action": "released",
            "claim_phase": claim.get("phase"),
        }


__all__ = [
    "PROFILE_SIGNAL_TYPES",
    "rebuild_signal_from_event",
    "replay_profile_projection_for_event",
    "replay_pending_profile_projections",
    "reconcile_historical_belief_projections",
    "recover_interrupted_resolution_claims",
]
