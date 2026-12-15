"""Governed belief-conflict lifecycle helpers for PostgreSQL projections.

This module materializes the durable side of the existing pure belief policy
(``core/memory/belief_resolution.py``). It never decides whether evidence is
eligible — NeuroVault and the formation evaluator retain that authority — and
it never invents provenance: every conflict row is bound to actual committed
assertion rows read inside the projector's transaction.

Identity contract (KPERSONAL-01H Correction B):

- The conflict identity covers canonical scope, predicate slot and the exact
  competing VALUE SET. Distinct competing evidence therefore produces distinct
  rows, and no competing assertion is ever suppressed by slot uniqueness.
- Replaying the same committed evidence is idempotent: the writer appends a
  competing assertion only when its assertion identity is not already listed,
  and never reopens a resolved conflict.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime
from typing import Any, Iterable

from sqlalchemy import select

from .ledger_models import ContradictionEvent, MemoryAssertion, MemoryEvent, ProfileFact, ProjectionStatus

PROFILE_PROJECTION_STORE = "profile_fact"

STATUS_COMPLETED = "completed"
STATUS_CONFLICT_RECORDED = "conflict_recorded"
STATUS_QUARANTINED_UNCERTAIN = "quarantined_uncertain"
STATUS_PENDING = "pending"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"


def _normalize_slot_qualifiers(slot_qualifiers: dict[str, Any] | None) -> dict[str, str]:
    """Casefold and strip access-scope noise from conflict slot identity.

    "user" and "global" are access-scope annotations, not semantic scope;
    they must never partition conflict identity or slot-close matching.
    """
    return {
        str(key).strip().casefold(): str(value).strip().casefold()
        for key, value in sorted(dict(slot_qualifiers or {}).items())
        if str(value).strip()
        and str(value).strip().casefold() not in {"user", "global"}
    }


def belief_conflict_identity(
    *,
    tenant_id: str,
    user_id: str,
    category: str,
    attribute: str,
    slot_qualifiers: dict[str, str],
    cardinality: str,
    competing_values: Iterable[str],
) -> str:
    """Hashed idempotent identity of one competing-evidence relationship.

    Values are casefolded and sorted so the identity covers the relationship,
    not one arrival order. Distinct relationships (new competing values) are
    distinct identities; a repeated identical assertion maps to the same
    identity and is deduplicated without discarding its attribution.
    """
    identity = {
        "tenant_id": str(tenant_id),
        "user_id": str(user_id),
        "category": str(category).strip().casefold(),
        "attribute": str(attribute).strip().casefold(),
        "slot_qualifiers": _normalize_slot_qualifiers(slot_qualifiers),
        "cardinality": str(cardinality).strip().casefold(),
        "competing_values": sorted(
            str(value).strip().casefold() for value in competing_values if str(value).strip()
        ),
    }
    serialized = json.dumps(identity, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


async def record_belief_conflict(
    session: Any,
    *,
    tenant_uuid: uuid.UUID,
    user_uuid: uuid.UUID,
    event_uuid: uuid.UUID,
    incoming_assertion_id: uuid.UUID,
    incoming_value: str,
    incoming_text: str,
    incoming_confidence: float,
    category: str,
    attribute: str,
    slot_qualifiers: dict[str, str],
    cardinality: str,
    conflict_reason: str,
    active_fact: ProfileFact | None,
) -> bool:
    """Record one attributable unresolved belief conflict, idempotently.

    Must run inside the projector's locked profile-lane transaction. The
    immutable provenance snapshot is read from committed ledger rows in this
    same transaction; caller metadata can never manufacture conflict authority.
    """
    active_event_uuid = (
        uuid.UUID(str(active_fact.event_id)) if active_fact is not None else None
    )
    incoming_row = (
        await session.execute(
            select(MemoryAssertion)
            .where(MemoryAssertion.assertion_id == incoming_assertion_id)
            .limit(1)
        )
    ).scalar_one_or_none()
    # Fail closed: without the committed incoming assertion row there is no
    # attributable provenance. The pending projection status records the gap.
    if incoming_row is None:
        await record_profile_projection_status(
            session,
            event_uuid=event_uuid,
            status=STATUS_FAILED,
            last_error="conflict_missing_incoming_assertion",
        )
        return False

    source_event_row = (
        await session.execute(
            select(MemoryEvent).where(MemoryEvent.event_id == event_uuid).limit(1)
        )
    ).scalar_one_or_none()

    competing: list[dict[str, Any]] = [
        {
            "role": "incoming",
            "assertion_id": str(incoming_row.assertion_id),
            "event_id": str(event_uuid),
            "value": incoming_value,
            "text": incoming_row.content,
            "source_type": (
                source_event_row.source_type if source_event_row is not None else None
            ),
            "source_ref": (
                source_event_row.source_ref if source_event_row is not None else None
            ),
            "confidence": float(incoming_row.confidence or 0.0),
        }
    ]
    values = [incoming_value]

    if active_fact is not None:
        active_assertion_row = (
            await session.execute(
                select(MemoryAssertion)
                .where(MemoryAssertion.event_id == active_event_uuid)
                .order_by(MemoryAssertion.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if active_assertion_row is None:
            # Legacy projection row without canonical assertion provenance:
            # cannot manufacture attribution. Recorded as a pending failure.
            await record_profile_projection_status(
                session,
                event_uuid=event_uuid,
                status=STATUS_FAILED,
                last_error="conflict_missing_active_assertion",
            )
            return False
        active_event_row = (
            await session.execute(
                select(MemoryEvent)
                .where(MemoryEvent.event_id == active_event_uuid)
                .limit(1)
            )
        ).scalar_one_or_none()
        competing.append({
            "role": "active_belief",
            "assertion_id": str(active_assertion_row.assertion_id),
            "event_id": str(active_event_uuid),
            "value": str((active_fact.value or {}).get("value")),
            "text": active_assertion_row.content,
            "source_type": (
                active_event_row.source_type if active_event_row is not None else None
            ),
            "source_ref": (
                active_event_row.source_ref if active_event_row is not None else None
            ),
            "confidence": float(active_assertion_row.confidence or 0.0),
        })
        values.append(str((active_fact.value or {}).get("value")))

    conflict_key = belief_conflict_identity(
        tenant_id=str(tenant_uuid),
        user_id=str(user_uuid),
        category=category,
        attribute=attribute,
        slot_qualifiers=slot_qualifiers,
        cardinality=cardinality,
        competing_values=values,
    )

    existing = (
        await session.execute(
            select(ContradictionEvent)
            .where(ContradictionEvent.conflict_key == conflict_key)
            .limit(1)
        )
    ).scalar_one_or_none()
    if existing is not None:
        # Idempotent identity. A resolved relationship is never reopened by a
        # replay; an open relationship appends newly observed assertions
        # (attributed) without discarding the original provenance.
        if existing.resolution_status == "open":
            listed_ids = {
                str(item.get("assertion_id"))
                for item in (existing.competing_assertions or [])
                if isinstance(item, dict) and item.get("assertion_id")
            }
            if str(incoming_row.assertion_id) not in listed_ids:
                existing.competing_assertions = [
                    *(existing.competing_assertions or []),
                    competing[0],
                ]
            existing.active_assertion_id = (
                uuid.UUID(str(competing[-1]["assertion_id"]))
                if competing[-1].get("role") == "active_belief"
                else existing.active_assertion_id
            )
            existing.active_event_id = active_event_uuid or existing.active_event_id
            await record_profile_projection_status(
                session, event_uuid=event_uuid, status=STATUS_CONFLICT_RECORDED,
            )
            return True
        await record_profile_projection_status(
            session, event_uuid=event_uuid, status=STATUS_CONFLICT_RECORDED,
            last_error="conflict_relationship_already_resolved",
        )
        return True

    session.add(ContradictionEvent(
        event_id=event_uuid,
        source_assertion_id=incoming_row.assertion_id,
        target_assertion_id=(
            uuid.UUID(str(competing[-1]["assertion_id"]))
            if competing[-1].get("role") == "active_belief"
            else incoming_row.assertion_id
        ),
        resolution_status="open",
        tenant_id=tenant_uuid,
        user_id=user_uuid,
        category=category,
        attribute=attribute,
        conflict_key=conflict_key,
        conflict_reason=conflict_reason,
        cardinality=cardinality,
        slot_qualifiers=_normalize_slot_qualifiers(slot_qualifiers),
        competing_assertions=competing,
        active_assertion_id=(
            uuid.UUID(str(competing[-1]["assertion_id"]))
            if competing[-1].get("role") == "active_belief"
            else None
        ),
        active_event_id=active_event_uuid,
    ))
    await record_profile_projection_status(
        session, event_uuid=event_uuid, status=STATUS_CONFLICT_RECORDED,
    )
    return True


async def close_conflicts_for_slot(
    session: Any,
    *,
    tenant_uuid: uuid.UUID,
    user_uuid: uuid.UUID,
    category: str,
    attribute: str,
    slot_qualifiers: dict[str, str],
    cardinality: str | None,
    resolution_decision: str,
    resolution_event_uuid: uuid.UUID | None,
    resolved_by: str | None = None,
    resolution_note: str | None = None,
) -> int:
    """Resolve open conflicts for one belief slot after an authoritative update.

    A trusted correction or a governed resolution supersedes the disagreement
    the open rows described. Evidence rows remain immutable in the ledger;
    only the lifecycle state of the conflict records advances.
    """
    stmt = select(ContradictionEvent).where(
        ContradictionEvent.tenant_id == tenant_uuid,
        ContradictionEvent.user_id == user_uuid,
        ContradictionEvent.category == category,
        ContradictionEvent.attribute == attribute,
        ContradictionEvent.resolution_status.in_(("open", "deferred")),
    ).with_for_update()
    rows = (await session.execute(stmt)).scalars().all()

    normalized_slot = _normalize_slot_qualifiers(slot_qualifiers)
    closed = 0
    now = datetime.utcnow()
    for row in rows:
        row_slot = _normalize_slot_qualifiers(row.slot_qualifiers)
        if row_slot != normalized_slot:
            continue
        if cardinality is not None and row.cardinality not in (None, cardinality):
            continue
        row.resolution_status = "resolved"
        row.resolution_decision = resolution_decision
        row.resolved_at = now
        row.resolution_source_event_id = resolution_event_uuid
        row.resolved_by = resolved_by
        if resolution_note:
            row.resolution_note = resolution_note
        closed += 1
    return closed


async def record_profile_projection_status(
    session: Any,
    *,
    event_uuid: uuid.UUID,
    status: str,
    last_error: str | None = None,
) -> None:
    """Persist the durable relational-lane projection state for one event.

    Distinguishes evidence persisted but not yet projected (pending), belief
    active (completed), unresolved conflict recorded, uncertain quarantine,
    and failed lanes. Retries upsert the same (event, store) identity.
    """
    row = (
        await session.execute(
            select(ProjectionStatus)
            .where(
                ProjectionStatus.event_id == event_uuid,
                ProjectionStatus.target_store == PROFILE_PROJECTION_STORE,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    now = datetime.utcnow()
    if row is None:
        session.add(ProjectionStatus(
            event_id=event_uuid,
            target_store=PROFILE_PROJECTION_STORE,
            status=status,
            retry_count=0,
            last_error=last_error,
        ))
        return
    row.status = status
    row.last_error = last_error
    row.updated_at = now
    if status == STATUS_FAILED:
        row.retry_count = int(row.retry_count or 0) + 1


async def open_conflict_values_for_attribute(
    session: Any,
    *,
    tenant_uuid: uuid.UUID,
    user_uuid: uuid.UUID,
    attributes: list[str],
) -> dict[str, list[dict[str, Any]]]:
    """Return open/deferred conflicts grouped by attribute, with real values.

    Consumer-facing shape: each entry carries the durable conflict identity,
    attributable competing values (never opaque identifiers alone), and the
    permitted resolution options for its cardinality.
    """
    if not attributes:
        return {}
    stmt = select(ContradictionEvent).where(
        ContradictionEvent.tenant_id == tenant_uuid,
        ContradictionEvent.user_id == user_uuid,
        ContradictionEvent.attribute.in_(attributes),
        ContradictionEvent.resolution_status.in_(("open", "deferred")),
    ).order_by(ContradictionEvent.created_at.desc())
    rows = (await session.execute(stmt)).scalars().all()
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(row.attribute, []).append(_conflict_consumer_payload(row))
    return grouped


def permitted_resolution_options(cardinality: str | None) -> list[str]:
    """Resolution options allowed for one conflict's semantic cardinality."""
    options = [
        "confirm_incoming", "retain_existing", "reject_incoming",
        "correct_to", "defer",
    ]
    if str(cardinality or "").casefold() == "set":
        options.append("keep_selected_members")
    return options


def _conflict_consumer_payload(row: ContradictionEvent) -> dict[str, Any]:
    values: list[dict[str, Any]] = []
    for item in row.competing_assertions or []:
        if not isinstance(item, dict):
            continue
        values.append({
            "role": item.get("role"),
            "assertion_id": item.get("assertion_id"),
            "event_id": item.get("event_id"),
            "value": item.get("value"),
            "text": item.get("text"),
            "source_type": item.get("source_type"),
        })
    return {
        "contradiction_id": str(row.contradiction_id),
        "attribute": row.attribute,
        "category": row.category,
        "cardinality": row.cardinality,
        "conflict_reason": row.conflict_reason,
        "resolution_status": row.resolution_status,
        "resolution_decision": row.resolution_decision,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "resolved_at": row.resolved_at.isoformat() if row.resolved_at else None,
        "resolved_by": row.resolved_by,
        "competing_values": values,
        "permitted_resolutions": permitted_resolution_options(row.cardinality),
    }


__all__ = [
    "PROFILE_PROJECTION_STORE",
    "STATUS_COMPLETED",
    "STATUS_CONFLICT_RECORDED",
    "STATUS_QUARANTINED_UNCERTAIN",
    "STATUS_PENDING",
    "STATUS_FAILED",
    "STATUS_SKIPPED",
    "belief_conflict_identity",
    "record_belief_conflict",
    "close_conflicts_for_slot",
    "record_profile_projection_status",
    "open_conflict_values_for_attribute",
    "permitted_resolution_options",
    "_conflict_consumer_payload",
]
