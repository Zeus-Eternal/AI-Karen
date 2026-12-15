"""Canonical governed belief-conflict resolution service.

One resolution operation for Personal Facts and ChatRuntime consumers. Reuses
the existing belief policy (via the derived projector), NeuroVault mutation
authority for new corrections, and the durable conflict lifecycle records. No
parallel belief authority is introduced here.

Security contract:

- The operation binds to actual contradiction identity, authenticated owner,
  and the expected active belief revision. Stale, replayed, forged or
  unauthorized resolutions are rejected fail-closed.
- A local dismissal is never presented as a durable resolution: every
  accepted decision updates the durable conflict row and, when the belief
  changes, the projection and its status receipts.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import select

from ai_karen_engine.core.memory.types import (
    MemoryEntry,
    MemoryMetadata,
    MemoryNamespace,
    MemoryType,
)
from ai_karen_engine.persistence.postgres.transactions import async_transaction_scope

from .belief_conflict import (
    close_conflicts_for_slot,
    permitted_resolution_options,
)
from .ledger_models import ContradictionEvent, ProfileFact

RESOLUTION_DECISIONS = frozenset({
    "confirm_incoming", "retain_existing", "reject_incoming",
    "correct_to", "defer", "keep_selected_members",
})


class BeliefConflictResolutionError(PermissionError):
    """Consumer-facing rejection of an invalid or unauthorized resolution."""


class PostgresBeliefConflictService:
    """Narrow consumer service over the durable belief-conflict lifecycle."""

    def __init__(self, projector: Any) -> None:
        self._projector = projector

    async def list_user_conflicts(
        self,
        *,
        tenant_id: str,
        user_id: str,
        attribute: str | None = None,
    ) -> dict[str, Any]:
        """Return the authenticated user's unresolved conflicts with real values."""
        from .belief_conflict import open_conflict_values_for_attribute

        tenant_uuid = self._uuid(tenant_id, "tenant_id")
        user_uuid = self._uuid(user_id, "user_id")
        async with async_transaction_scope(tenant_id=tenant_id) as session:
            if attribute:
                grouped = await open_conflict_values_for_attribute(
                    session,
                    tenant_uuid=tenant_uuid,
                    user_uuid=user_uuid,
                    attributes=[str(attribute)],
                )
            else:
                rows = (
                    await session.execute(
                        select(ContradictionEvent).where(
                            ContradictionEvent.tenant_id == tenant_uuid,
                            ContradictionEvent.user_id == user_uuid,
                            ContradictionEvent.resolution_status.in_(("open", "deferred")),
                        ).order_by(ContradictionEvent.created_at.desc())
                    )
                ).scalars().all()
                grouped: dict[str, list[dict[str, Any]]] = {}
                from .belief_conflict import _conflict_consumer_payload

                for row in rows:
                    grouped.setdefault(row.attribute, []).append(
                        _conflict_consumer_payload(row)
                    )
        conflicts = [
            conflict
            for items in grouped.values()
            for conflict in items
        ]
        return {
            "status": "success",
            "tenant_id": tenant_id,
            "user_id": user_id,
            "count": len(conflicts),
            "conflicts": conflicts,
        }

    async def resolve_conflict(
        self,
        *,
        tenant_id: str,
        user_id: str,
        contradiction_id: str,
        decision: str,
        actor_id: str,
        expected_active_fact_id: str | None = None,
        corrected_value: str | None = None,
        selected_assertion_ids: list[str] | None = None,
        resolution_note: str | None = None,
        source_conversation_id: str | None = None,
        session_id: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Apply one governed resolution decision to one actual conflict row.

        Phase discipline prevents self-deadlock: the validation transaction
        releases its row lock before any nested replay or close transaction
        re-acquires it. Every mutating phase re-validates the conflict state
        under its own row lock, so concurrent or replayed resolutions fail
        closed instead of racing.
        """
        if decision not in RESOLUTION_DECISIONS:
            raise BeliefConflictResolutionError("unsupported_resolution_decision")
        tenant_uuid = self._uuid(tenant_id, "tenant_id")
        user_uuid = self._uuid(user_id, "user_id")
        contradiction_uuid = self._uuid(contradiction_id, "contradiction_id")
        actor = str(actor_id or "").strip()
        if not actor:
            raise BeliefConflictResolutionError("resolution_actor_required")

        # Phase 1: validate identity, ownership and cardinality permission.
        incoming: dict[str, Any] | None = None
        async with async_transaction_scope(tenant_id=tenant_id) as session:
            row = (
                await session.execute(
                    select(ContradictionEvent)
                    .where(ContradictionEvent.contradiction_id == contradiction_uuid)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if row is None:
                raise BeliefConflictResolutionError("conflict_not_found")
            # Authenticated scope binding: the row must belong to the
            # requesting tenant and the actor must be the owning user.
            if row.tenant_id != tenant_uuid or row.user_id != user_uuid:
                raise BeliefConflictResolutionError("conflict_not_found")
            if actor != str(user_uuid):
                raise BeliefConflictResolutionError("resolution_not_owner")
            if row.resolution_status == "resolved":
                raise BeliefConflictResolutionError("conflict_already_resolved")
            if decision not in permitted_resolution_options(row.cardinality):
                raise BeliefConflictResolutionError(
                    "resolution_decision_not_permitted_for_cardinality"
                )
            incoming = next(
                (
                    item for item in (row.competing_assertions or [])
                    if isinstance(item, dict) and item.get("role") == "incoming"
                ),
                None,
            )

        # Phase 2: belief-mutating decisions replay through the canonical
        # projection path in their own transactions (no outer lock held).
        if decision in ("confirm_incoming", "correct_to", "keep_selected_members"):
            return await self._resolve_belief_mutation(
                tenant_id=tenant_id, user_id=user_id,
                tenant_uuid=tenant_uuid, user_uuid=user_uuid,
                contradiction_uuid=contradiction_uuid,
                decision=decision, actor=actor,
                incoming=incoming,
                corrected_value=corrected_value,
                selected_assertion_ids=selected_assertion_ids,
                expected_active_fact_id=expected_active_fact_id,
                resolution_note=resolution_note,
                source_conversation_id=source_conversation_id,
                session_id=session_id, request_id=request_id,
            )

        # Phase 3: non-mutating decisions update the lifecycle row in one
        # transaction, re-validating under the row lock.
        async with async_transaction_scope(tenant_id=tenant_id) as session:
            row = (
                await session.execute(
                    select(ContradictionEvent)
                    .where(ContradictionEvent.contradiction_id == contradiction_uuid)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if row is None or row.tenant_id != tenant_uuid or row.user_id != user_uuid:
                raise BeliefConflictResolutionError("conflict_not_found")
            if row.resolution_status == "resolved":
                raise BeliefConflictResolutionError("conflict_already_resolved")
            if decision == "defer":
                row.resolution_status = "deferred"
                row.resolution_decision = "defer"
                row.resolved_by = actor
                row.resolution_note = self._note(resolution_note)
                return self._receipt(row, outcome="deferred")
            if decision in ("retain_existing", "reject_incoming"):
                await self._verify_expected_revision(
                    session, row=row,
                    expected_active_fact_id=expected_active_fact_id,
                )
                row.resolution_status = "resolved"
                row.resolution_decision = decision
                row.resolved_at = datetime.utcnow()
                row.resolved_by = actor
                row.resolution_note = self._note(resolution_note)
                return self._receipt(row, outcome="resolved", belief_changed=False)

        raise BeliefConflictResolutionError("unsupported_resolution_decision")

    # ---- decision implementations ----

    async def _resolve_belief_mutation(
        self,
        *,
        tenant_id: str,
        user_id: str,
        tenant_uuid: uuid.UUID,
        user_uuid: uuid.UUID,
        contradiction_uuid: uuid.UUID,
        decision: str,
        actor: str,
        incoming: dict[str, Any] | None,
        corrected_value: str | None,
        selected_assertion_ids: list[str] | None,
        expected_active_fact_id: str | None,
        resolution_note: str | None,
        source_conversation_id: str | None,
        session_id: str | None,
        request_id: str | None,
    ) -> dict[str, Any]:
        """Belief-mutating decisions run outside the validation transaction.

        Every phase runs its own short transaction; the conflict row is
        re-validated under its row lock in the final close phase, so replayed
        or concurrent resolutions fail closed.
        """
        from .belief_recovery import replay_profile_projection_for_event

        # Load the conflict snapshot for the mutation phase and bind the
        # expected active revision before any belief mutation.
        async with async_transaction_scope(tenant_id=tenant_id) as session:
            row = (
                await session.execute(
                    select(ContradictionEvent)
                    .where(ContradictionEvent.contradiction_id == contradiction_uuid)
                )
            ).scalar_one_or_none()
            if row is None or row.tenant_id != tenant_uuid or row.user_id != user_uuid:
                raise BeliefConflictResolutionError("conflict_not_found")
            if row.resolution_status == "resolved":
                raise BeliefConflictResolutionError("conflict_already_resolved")
            await self._verify_expected_revision(
                session, row=row,
                expected_active_fact_id=expected_active_fact_id,
            )
            attribute = str(row.attribute)
            category = str(row.category or "preference")
            slot_qualifiers = dict(row.slot_qualifiers or {})
            cardinality = row.cardinality
            competing_assertions = list(row.competing_assertions or [])

        if decision == "confirm_incoming":
            if not incoming or not incoming.get("event_id"):
                raise BeliefConflictResolutionError(
                    "conflict_missing_incoming_provenance"
                )
            # Promote the already-committed competing evidence through the
            # one projection path. No new evidence is manufactured; the
            # original event and assertion identity remain the provenance.
            # The owner's authenticated confirmation carries the dedicated
            # profile-correction ingress identity, and the canonical trust
            # gate still decides.
            result = await replay_profile_projection_for_event(
                self._projector,
                tenant_id=tenant_id,
                user_id=user_id,
                event_id=str(incoming["event_id"]),
                source_type_override="profile_correction",
            )
            if result.get("outcome") != "replayed":
                raise BeliefConflictResolutionError(
                    f"belief_projection_failed:{result.get('outcome')}"
                )
            incoming_value = str(incoming.get("value") or "").strip().casefold()
            async with async_transaction_scope(tenant_id=tenant_id) as session:
                promoted = (
                    await session.execute(
                        select(ProfileFact)
                        .where(
                            ProfileFact.tenant_id == tenant_uuid,
                            ProfileFact.user_id == user_uuid,
                            ProfileFact.attribute == attribute,
                            ProfileFact.valid_to.is_(None),
                        )
                        .order_by(ProfileFact.updated_at.desc())
                        .limit(1)
                    )
                ).scalar_one_or_none()
                promoted_value = str(
                    (promoted.value or {}).get("value") or ""
                ).strip().casefold()
                # Fail closed: a replay that did not actually change the
                # active belief must never be reported as durable resolution.
                if promoted is None or promoted_value != incoming_value:
                    raise BeliefConflictResolutionError(
                        "belief_promotion_not_confirmed"
                    )
            return await self._close_with_receipt(
                tenant_id=tenant_id, tenant_uuid=tenant_uuid,
                user_uuid=user_uuid, contradiction_uuid=contradiction_uuid,
                decision=decision, actor=actor,
                category=category, attribute=attribute,
                slot_qualifiers=slot_qualifiers, cardinality=cardinality,
                resolution_event_uuid=uuid.UUID(str(incoming["event_id"])),
                resolution_note=resolution_note,
                default_note="incoming value confirmed by owner",
                belief_changed=True,
                extra={
                    "confirmed_event_id": str(incoming["event_id"]),
                    "projection": {
                        k: bool(v) for k, v in (result.get("projection_results") or {}).items()
                    },
                },
            )

        if decision == "correct_to":
            value = str(corrected_value or "").strip()
            if not value or len(value) > 120 or "\n" in value:
                raise BeliefConflictResolutionError("invalid_corrected_value")
            # Persist the owner's correction through NeuroVault mutation
            # authority using the dedicated authenticated profile-correction
            # ingress shape.
            vault = await self._vault_for_tenant(tenant_id)
            entry = self._correction_entry(
                tenant_id=tenant_id,
                user_id=user_id,
                attribute=attribute,
                value=value,
                source_conversation_id=source_conversation_id,
                session_id=session_id,
                request_id=request_id,
            )
            from ai_karen_engine.core.memory.protocols import VaultContext

            context = VaultContext(
                tenant_id=tenant_id,
                user_id=user_id,
                request_id=str(request_id or uuid.uuid4()),
                correlation_id=str(request_id or uuid.uuid4()),
                actor_id=actor,
                session_id=session_id,
                conversation_id=source_conversation_id,
                policy_context={"allowed_capabilities": ["memory.write", "memory.read"]},
            )
            receipt = await vault.persist(entry, context=context)
            event_id = str(receipt.metadata.get("event_id") or "")
            if not event_id:
                raise BeliefConflictResolutionError(
                    "correction_persist_missing_event"
                )
            result = await replay_profile_projection_for_event(
                self._projector,
                tenant_id=tenant_id,
                user_id=user_id,
                event_id=event_id,
            )
            if result.get("outcome") != "replayed":
                raise BeliefConflictResolutionError(
                    f"belief_projection_failed:{result.get('outcome')}"
                )
            return await self._close_with_receipt(
                tenant_id=tenant_id, tenant_uuid=tenant_uuid,
                user_uuid=user_uuid, contradiction_uuid=contradiction_uuid,
                decision=decision, actor=actor,
                category=category, attribute=attribute,
                slot_qualifiers=slot_qualifiers, cardinality=cardinality,
                resolution_event_uuid=uuid.UUID(event_id),
                resolution_note=resolution_note,
                default_note=f"belief corrected to {value} by owner",
                belief_changed=True,
                extra={
                    "correction_event_id": event_id,
                    "corrected_value": value,
                    "projection": {
                        k: bool(v) for k, v in (result.get("projection_results") or {}).items()
                    },
                },
            )

        # decision == "keep_selected_members"
        if str(cardinality or "").casefold() != "set":
            raise BeliefConflictResolutionError(
                "multi_value_requires_set_cardinality"
            )
        selected = {
            str(item) for item in (selected_assertion_ids or []) if str(item).strip()
        }
        if not selected:
            raise BeliefConflictResolutionError("no_members_selected")
        available = {
            str(item.get("assertion_id")): item
            for item in competing_assertions
            if isinstance(item, dict) and item.get("assertion_id")
        }
        if selected - set(available):
            raise BeliefConflictResolutionError(
                "selected_members_not_in_conflict"
            )
        replayed_events: list[str] = []
        for assertion_id, item in available.items():
            if assertion_id not in selected:
                continue
            event_id = str(item.get("event_id") or "")
            if not event_id:
                raise BeliefConflictResolutionError(
                    "selected_member_missing_provenance"
                )
            result = await replay_profile_projection_for_event(
                self._projector,
                tenant_id=tenant_id,
                user_id=user_id,
                event_id=event_id,
            )
            if result.get("outcome") != "replayed":
                raise BeliefConflictResolutionError(
                    f"belief_projection_failed:{result.get('outcome')}"
                )
            replayed_events.append(event_id)
        return await self._close_with_receipt(
            tenant_id=tenant_id, tenant_uuid=tenant_uuid,
            user_uuid=user_uuid, contradiction_uuid=contradiction_uuid,
            decision=decision, actor=actor,
            category=category, attribute=attribute,
            slot_qualifiers=slot_qualifiers, cardinality=cardinality,
            resolution_event_uuid=(
                uuid.UUID(replayed_events[0]) if replayed_events else None
            ),
            resolution_note=resolution_note,
            default_note=f"kept selected set members: {sorted(selected)!r}",
            belief_changed=True,
            extra={"kept_member_events": replayed_events},
        )

    async def _close_with_receipt(
        self,
        *,
        tenant_id: str,
        tenant_uuid: uuid.UUID,
        user_uuid: uuid.UUID,
        contradiction_uuid: uuid.UUID,
        decision: str,
        actor: str,
        category: str,
        attribute: str,
        slot_qualifiers: dict[str, str],
        cardinality: str | None,
        resolution_event_uuid: uuid.UUID | None,
        resolution_note: str | None,
        default_note: str,
        belief_changed: bool,
        extra: dict[str, Any],
    ) -> dict[str, Any]:
        """Final phase: re-validate and close the conflict under its lock.

        The replay's own SUPERSEDE hook may have already resolved the slot
        conflict as superseded_by_correction. When that closure carries this
        same resolution event identity, the phase records the owner's specific
        decision on top of it instead of failing; a closure by any other
        event remains a rejected replay.
        """
        async with async_transaction_scope(tenant_id=tenant_id) as session:
            row = (
                await session.execute(
                    select(ContradictionEvent)
                    .where(ContradictionEvent.contradiction_id == contradiction_uuid)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if row is None or row.tenant_id != tenant_uuid or row.user_id != user_uuid:
                raise BeliefConflictResolutionError("conflict_not_found")
            if row.resolution_status == "resolved":
                own_side_effect = (
                    row.resolution_source_event_id is not None
                    and resolution_event_uuid is not None
                    and row.resolution_source_event_id == resolution_event_uuid
                )
                if not own_side_effect:
                    raise BeliefConflictResolutionError("conflict_already_resolved")
                row.resolution_decision = decision
                row.resolved_by = actor
                if self._note(resolution_note):
                    row.resolution_note = self._note(resolution_note)
                return {
                    **self._receipt(row, outcome="resolved", belief_changed=belief_changed),
                    "slot_conflicts_closed": 0,
                    **extra,
                }
            closed = await close_conflicts_for_slot(
                session,
                tenant_uuid=tenant_uuid,
                user_uuid=user_uuid,
                category=category,
                attribute=attribute,
                slot_qualifiers=slot_qualifiers,
                cardinality=cardinality,
                resolution_decision=decision,
                resolution_event_uuid=resolution_event_uuid,
                resolved_by=actor,
                resolution_note=self._note(resolution_note) or default_note,
            )
            receipt = self._receipt(row, outcome="resolved", belief_changed=belief_changed)
        return {**receipt, "slot_conflicts_closed": closed, **extra}

    # ---- helpers ----

    async def _verify_expected_revision(
        self, session: Any, *, row: ContradictionEvent,
        expected_active_fact_id: str | None,
    ) -> None:
        attribute = str(row.attribute)
        active_fact = (
            await session.execute(
                select(ProfileFact)
                .where(
                    ProfileFact.tenant_id == row.tenant_id,
                    ProfileFact.user_id == row.user_id,
                    ProfileFact.attribute == attribute,
                    ProfileFact.valid_to.is_(None),
                )
                .order_by(ProfileFact.updated_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if expected_active_fact_id is None:
            raise BeliefConflictResolutionError("expected_active_revision_required")
        if active_fact is None or str(active_fact.fact_id) != str(expected_active_fact_id):
            raise BeliefConflictResolutionError("stale_active_revision")

    async def _vault_for_tenant(self, tenant_id: str) -> Any:
        from ai_karen_engine.platform.memory.postgres.vault import PostgresNeuroVault

        return PostgresNeuroVault(
            session_factory=lambda: async_transaction_scope(tenant_id=tenant_id)
        )

    @staticmethod
    def _correction_entry(
        *,
        tenant_id: str,
        user_id: str,
        attribute: str,
        value: str,
        source_conversation_id: str | None,
        session_id: str | None,
        request_id: str | None,
    ) -> MemoryEntry:
        """Authenticated profile-correction ingress for a user-owned decision."""
        return MemoryEntry(
            id=str(uuid.uuid4()),
            content=f"{attribute}: {value}",
            memory_type=MemoryType.SEMANTIC,
            namespace=MemoryNamespace.LONG_TERM,
            confidence=1.0,
            importance=9.0,
            metadata=MemoryMetadata(
                tenant_id=tenant_id,
                user_id=user_id,
                conversation_id=source_conversation_id,
                session_id=session_id,
                source="profile_correction",
                custom={
                    "source_type": "profile_correction",
                    "consent_scope": "memory.write",
                    "scope": "user",
                    "signal_type": "preference",
                    "request_id": str(request_id or uuid.uuid4()),
                    "signal_semantics": {
                        "attribute": attribute,
                        "normalized_value": value,
                        "explicit_user_statement": True,
                        "explicit_correction": True,
                        "assertion_modality": "asserted",
                        "source": "explicit_semantic_rule",
                        "category": "preference",
                        "cardinality": "singleton",
                    },
                },
            ),
        )

    @staticmethod
    def _note(value: str | None) -> str | None:
        text = str(value or "").strip()
        return text or None

    @staticmethod
    def _receipt(
        row: ContradictionEvent, *, outcome: str, belief_changed: bool = False,
    ) -> dict[str, Any]:
        return {
            "status": outcome,
            "contradiction_id": str(row.contradiction_id),
            "attribute": row.attribute,
            "resolution_status": row.resolution_status,
            "resolution_decision": row.resolution_decision,
            "resolved_at": row.resolved_at.isoformat() if row.resolved_at else None,
            "belief_changed": belief_changed,
        }

    @staticmethod
    def _uuid(value: str, field_name: str) -> uuid.UUID:
        try:
            return uuid.UUID(str(value))
        except (TypeError, ValueError, AttributeError):
            raise BeliefConflictResolutionError(
                f"invalid_{field_name}"
            ) from None


__all__ = [
    "PostgresBeliefConflictService",
    "BeliefConflictResolutionError",
    "RESOLUTION_DECISIONS",
]
