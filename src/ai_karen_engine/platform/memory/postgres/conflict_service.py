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

from ai_karen_engine.core.memory.semantic_contract import profile_projection_slot
from ai_karen_engine.core.memory.types import (
    MemoryEntry,
    MemoryMetadata,
    MemoryNamespace,
    MemoryType,
)
from ai_karen_engine.persistence.postgres.transactions import async_transaction_scope

from .belief_conflict import (
    CLAIM_NOTE_PREFIX,
    _conflict_consumer_payload,
    _normalize_slot_qualifiers,
    active_fact_ids_for_conflicts,
    close_conflicts_for_slot,
    eligible_competing_items,
    permitted_resolution_options,
)
from .ledger_models import ContradictionEvent, ProfileFact

# "keep_selected_members" is intentionally absent: no verified path proves
# excluded set members left the belief, so the decision is unavailable
# (fail-closed) rather than simulated. See permitted_resolution_options.
RESOLUTION_DECISIONS = frozenset({
    "confirm_incoming", "retain_existing", "reject_incoming",
    "correct_to", "defer",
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
                # BEL-06: snapshot values are re-filtered against current
                # consent/validity; BEL-04: expose the active fact revision
                # consumers must bind when resolving.
                eligible = await eligible_competing_items(session, rows)
                fact_ids = await active_fact_ids_for_conflicts(session, rows)
                grouped = {}
                for row in rows:
                    items = eligible.get(str(row.contradiction_id)) or []
                    if not items:
                        continue
                    grouped.setdefault(row.attribute, []).append(
                        _conflict_consumer_payload(
                            row,
                            competing_items=items,
                            active_fact_id=fact_ids.get(str(row.contradiction_id)),
                        )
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

        Belief-mutating decisions first durably *claim* the conflict row
        under its lock (identity, ownership, slot-bound expected revision),
        then mutate, prove the postcondition against the projected fact,
        and finalize — all keyed by the claim token. A concurrent or
        replayed resolution observes the claim (or the resolved row) and
        fails closed; a failed mutation releases the claim so the conflict
        returns to its prior open/deferred state without a false receipt.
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
            if self._claim_token(row) is not None:
                raise BeliefConflictResolutionError("resolution_in_progress")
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
        if decision in ("confirm_incoming", "correct_to"):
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
            if self._claim_token(row) is not None:
                raise BeliefConflictResolutionError("resolution_in_progress")
            if decision == "defer":
                row.resolution_status = "deferred"
                row.resolution_decision = "defer"
                row.resolved_by = actor
                row.resolution_note = self._note(resolution_note)
                return self._receipt(row, outcome="deferred")
            if decision in ("retain_existing", "reject_incoming"):
                active_fact = await self._verify_expected_revision(
                    session, row=row,
                    expected_active_fact_id=expected_active_fact_id,
                )
                row.resolution_status = "resolved"
                row.resolution_decision = decision
                row.resolved_at = datetime.utcnow()
                row.resolved_by = actor
                row.resolution_note = self._note(resolution_note)
                return self._receipt(
                    row, outcome="resolved", belief_changed=False,
                    active_fact_id=str(active_fact.fact_id),
                )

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
        """Claim, mutate, verify, finalize — with claim release on failure.

        The durable claim (conflict row lock + claim token) makes the
        validate→mutate→close sequence atomic against every other resolver:
        a second resolution observes the claim and fails closed. If the
        mutation or its postcondition proof fails, the claim is released
        and the conflict returns to its prior open/deferred state; no
        receipt is ever issued for a belief change that was not proven.
        """
        # selected_assertion_ids is accepted for API compatibility; the
        # keep_selected_members decision is unavailable (see
        # RESOLUTION_DECISIONS), so it is never consumed here.
        _ = selected_assertion_ids
        claim_token = uuid.uuid4().hex
        snapshot = await self._claim_resolution(
            tenant_id=tenant_id,
            tenant_uuid=tenant_uuid,
            user_uuid=user_uuid,
            contradiction_uuid=contradiction_uuid,
            decision=decision,
            actor=actor,
            expected_active_fact_id=expected_active_fact_id,
            claim_token=claim_token,
        )
        try:
            return await self._apply_belief_mutation(
                tenant_id=tenant_id,
                user_id=user_id,
                tenant_uuid=tenant_uuid,
                user_uuid=user_uuid,
                contradiction_uuid=contradiction_uuid,
                decision=decision,
                actor=actor,
                snapshot=snapshot,
                claim_token=claim_token,
                corrected_value=corrected_value,
                expected_active_fact_id=expected_active_fact_id,
                resolution_note=resolution_note,
                source_conversation_id=source_conversation_id,
                session_id=session_id,
                request_id=request_id,
            )
        except Exception:
            try:
                await self._release_claim(
                    tenant_id=tenant_id,
                    contradiction_uuid=contradiction_uuid,
                    claim_token=claim_token,
                )
            except Exception:  # noqa: BLE001 - original failure is the outcome
                pass
            raise

    async def _apply_belief_mutation(
        self,
        *,
        tenant_id: str,
        user_id: str,
        tenant_uuid: uuid.UUID,
        user_uuid: uuid.UUID,
        contradiction_uuid: uuid.UUID,
        decision: str,
        actor: str,
        snapshot: dict[str, Any],
        claim_token: str,
        corrected_value: str | None,
        expected_active_fact_id: str | None,
        resolution_note: str | None,
        source_conversation_id: str | None,
        session_id: str | None,
        request_id: str | None,
    ) -> dict[str, Any]:
        from .belief_recovery import replay_profile_projection_for_event

        attribute = str(snapshot["attribute"])
        category = str(snapshot["category"])
        slot_qualifiers = dict(snapshot["slot_qualifiers"])
        cardinality = snapshot["cardinality"]
        incoming = snapshot["incoming"]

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
            # "replayed" only proves the projector ran; it may have
            # quarantined again. Prove the belief actually changed to this
            # event's projection of exactly this slot, superseding the
            # revision bound at claim time.
            async with async_transaction_scope(tenant_id=tenant_id) as session:
                promoted = await self._verify_promoted_fact(
                    session,
                    tenant_uuid=tenant_uuid,
                    user_uuid=user_uuid,
                    category=category,
                    attribute=attribute,
                    event_uuid=uuid.UUID(str(incoming["event_id"])),
                    expected_value=str(incoming.get("value") or ""),
                    slot_qualifiers=slot_qualifiers,
                    cardinality=cardinality,
                    expected_supersedes=str(expected_active_fact_id),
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
                claim_token=claim_token,
                active_fact_id=str(promoted.fact_id),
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
            # ingress shape, bound to this conflict's category, cardinality
            # and slot qualifiers — never a hardcoded preference singleton.
            vault = await self._vault_for_tenant(tenant_id)
            entry = self._correction_entry(
                tenant_id=tenant_id,
                user_id=user_id,
                attribute=attribute,
                category=category,
                cardinality=cardinality,
                slot_qualifiers=slot_qualifiers,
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
            # Same postcondition discipline as confirm_incoming: the
            # correction event must now be the current projection of this
            # exact slot, superseding the revision bound at claim time.
            async with async_transaction_scope(tenant_id=tenant_id) as session:
                corrected_fact = await self._verify_promoted_fact(
                    session,
                    tenant_uuid=tenant_uuid,
                    user_uuid=user_uuid,
                    category=category,
                    attribute=attribute,
                    event_uuid=uuid.UUID(event_id),
                    expected_value=value,
                    slot_qualifiers=slot_qualifiers,
                    cardinality=cardinality,
                    expected_supersedes=str(expected_active_fact_id),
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
                claim_token=claim_token,
                active_fact_id=str(corrected_fact.fact_id),
                extra={
                    "correction_event_id": event_id,
                    "corrected_value": value,
                    "projection": {
                        k: bool(v) for k, v in (result.get("projection_results") or {}).items()
                    },
                },
            )

        raise BeliefConflictResolutionError("unsupported_resolution_decision")

    async def _claim_resolution(
        self,
        *,
        tenant_id: str,
        tenant_uuid: uuid.UUID,
        user_uuid: uuid.UUID,
        contradiction_uuid: uuid.UUID,
        decision: str,
        actor: str,
        expected_active_fact_id: str | None,
        claim_token: str,
    ) -> dict[str, Any]:
        """Atomically validate and claim the conflict for one resolution.

        Runs entirely under the conflict row lock: identity, ownership,
        unclaimed state, cardinality permission and the slot-bound expected
        revision are all re-validated here, then the claim token is written
        in the same transaction. Concurrent resolvers block on the row lock
        and then observe either the claim or the resolved row.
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
            if actor != str(user_uuid):
                raise BeliefConflictResolutionError("resolution_not_owner")
            if row.resolution_status == "resolved":
                raise BeliefConflictResolutionError("conflict_already_resolved")
            if self._claim_token(row) is not None:
                raise BeliefConflictResolutionError("resolution_in_progress")
            if decision not in permitted_resolution_options(row.cardinality):
                raise BeliefConflictResolutionError(
                    "resolution_decision_not_permitted_for_cardinality"
                )
            active_fact = await self._verify_expected_revision(
                session, row=row,
                expected_active_fact_id=expected_active_fact_id,
            )
            row.resolution_decision = decision
            row.resolved_by = actor
            row.resolution_note = f"{CLAIM_NOTE_PREFIX}{claim_token}"
            return {
                "attribute": str(row.attribute),
                "category": str(row.category or "preference"),
                "slot_qualifiers": dict(row.slot_qualifiers or {}),
                "cardinality": row.cardinality,
                "incoming": next(
                    (
                        item for item in (row.competing_assertions or [])
                        if isinstance(item, dict) and item.get("role") == "incoming"
                    ),
                    None,
                ),
                "active_fact_id": str(active_fact.fact_id),
            }

    async def _release_claim(
        self,
        *,
        tenant_id: str,
        contradiction_uuid: uuid.UUID,
        claim_token: str,
    ) -> None:
        """Compensating release: clear our claim fields back to unclaimed.

        Only clears the row when it still carries our token; a row the
        projector hook already resolved (superseded_by_correction with our
        event) is left untouched — that closure is truthful provenance.
        """
        async with async_transaction_scope(tenant_id=tenant_id) as session:
            row = (
                await session.execute(
                    select(ContradictionEvent)
                    .where(ContradictionEvent.contradiction_id == contradiction_uuid)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if row is None:
                return
            if self._claim_token(row) == claim_token:
                row.resolution_decision = None
                row.resolved_by = None
                row.resolution_note = None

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
        claim_token: str,
        active_fact_id: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Final phase: re-validate and close the conflict under its lock.

        The claim token must still be ours (or the projector's own SUPERSEDE
        hook must have closed the row with our resolution event — that
        closure carries this same event identity and no other actor). The
        phase then records the owner's specific decision; a closure by any
        other event remains a rejected replay.
        """
        extra = extra or {}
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
                    and row.resolved_by in (None, actor)
                )
                if not own_side_effect:
                    raise BeliefConflictResolutionError("conflict_already_resolved")
                row.resolution_decision = decision
                row.resolved_by = actor
                if self._note(resolution_note):
                    row.resolution_note = self._note(resolution_note)
                return {
                    **self._receipt(
                        row, outcome="resolved", belief_changed=belief_changed,
                        active_fact_id=active_fact_id,
                    ),
                    "slot_conflicts_closed": 0,
                    **extra,
                }
            if self._claim_token(row) != claim_token:
                raise BeliefConflictResolutionError("resolution_in_progress")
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
            # close_conflicts_for_slot already wrote decision/by/note on this
            # row; make the finalize fields explicit so the receipt reflects
            # this resolution transaction, not a sibling slot closure.
            row.resolution_decision = decision
            row.resolved_by = actor
            row.resolved_at = datetime.utcnow()
            row.resolution_source_event_id = resolution_event_uuid
            row.resolution_note = self._note(resolution_note) or default_note
            receipt = self._receipt(
                row, outcome="resolved", belief_changed=belief_changed,
                active_fact_id=active_fact_id,
            )
        return {**receipt, "slot_conflicts_closed": closed, **extra}

    # ---- helpers ----

    async def _verify_expected_revision(
        self, session: Any, *, row: ContradictionEvent,
        expected_active_fact_id: str | None,
    ) -> ProfileFact:
        """Bind the expected revision to this conflict's exact belief slot.

        The lookup is scoped by tenant, user, category and attribute, then
        narrowed by the canonical profile slot identity (cardinality +
        qualifiers, event provenance for event/series slots). An
        attribute-only "latest fact" match is never sufficient: a fact from
        a sibling qualifier slot cannot satisfy this conflict's revision.
        Returns the verified active fact; fails closed when absent,
        ambiguous, or not the expected revision.
        """
        if expected_active_fact_id is None:
            raise BeliefConflictResolutionError("expected_active_revision_required")
        stmt = select(ProfileFact).where(
            ProfileFact.tenant_id == row.tenant_id,
            ProfileFact.user_id == row.user_id,
            ProfileFact.attribute == str(row.attribute),
            ProfileFact.valid_to.is_(None),
        )
        if row.category:
            stmt = stmt.where(ProfileFact.category == str(row.category))
        candidates = (await session.execute(stmt)).scalars().all()
        matches = [fact for fact in candidates if self._slot_matches(row, fact)]
        if not matches:
            raise BeliefConflictResolutionError("stale_active_revision")
        if len(matches) > 1:
            raise BeliefConflictResolutionError("ambiguous_active_revision")
        active_fact = matches[0]
        if str(active_fact.fact_id) != str(expected_active_fact_id):
            raise BeliefConflictResolutionError("stale_active_revision")
        return active_fact

    async def _verify_promoted_fact(
        self,
        session: Any,
        *,
        tenant_uuid: uuid.UUID,
        user_uuid: uuid.UUID,
        category: str,
        attribute: str,
        event_uuid: uuid.UUID,
        expected_value: str,
        slot_qualifiers: dict[str, str],
        cardinality: str | None,
        expected_supersedes: str,
    ) -> ProfileFact:
        """Prove a replay actually promoted this event into the belief.

        Fail-closed postcondition for belief-mutating resolutions: the
        current fact projected from exactly ``event_uuid`` must exist
        (checked before any dereference), match category/attribute, carry
        the expected value in the expected canonical slot, and supersede
        the revision bound at claim time. A replay that quarantined,
        reinforced a sibling slot, or superseded a newer fact is rejected
        here instead of being reported as a durable resolution.
        """
        facts = (
            await session.execute(
                select(ProfileFact)
                .where(
                    ProfileFact.tenant_id == tenant_uuid,
                    ProfileFact.user_id == user_uuid,
                    ProfileFact.event_id == event_uuid,
                    ProfileFact.valid_to.is_(None),
                )
            )
        ).scalars().all()
        if len(facts) != 1:
            raise BeliefConflictResolutionError("belief_promotion_not_confirmed")
        promoted = facts[0]
        if str(promoted.category) != category or str(promoted.attribute) != attribute:
            raise BeliefConflictResolutionError("belief_promotion_not_confirmed")
        promoted_value = str((promoted.value or {}).get("value") or "")
        if promoted_value.strip().casefold() != str(expected_value).strip().casefold():
            raise BeliefConflictResolutionError("belief_promotion_not_confirmed")
        if str(promoted.supersedes or "") != str(expected_supersedes):
            raise BeliefConflictResolutionError("belief_promotion_not_confirmed")
        expected_slot_value = {
            "value": str(expected_value),
            "cardinality": cardinality or "singleton",
            **_normalize_slot_qualifiers(slot_qualifiers),
        }
        try:
            expected_slot = profile_projection_slot(
                expected_slot_value, source_event_id=str(event_uuid),
            )
            promoted_slot = profile_projection_slot(
                promoted.value if isinstance(promoted.value, dict) else {},
                source_event_id=str(promoted.event_id),
            )
        except ValueError:
            raise BeliefConflictResolutionError(
                "belief_promotion_not_confirmed"
            ) from None
        if expected_slot is None or promoted_slot != expected_slot:
            raise BeliefConflictResolutionError("belief_promotion_not_confirmed")
        return promoted

    @staticmethod
    def _claim_token(row: ContradictionEvent) -> str | None:
        note = str(row.resolution_note or "")
        if note.startswith(CLAIM_NOTE_PREFIX):
            return note[len(CLAIM_NOTE_PREFIX):] or None
        return None

    @staticmethod
    def _slot_matches(row: ContradictionEvent, fact: ProfileFact) -> bool:
        """True when ``fact`` occupies this conflict's canonical slot."""
        active_item = next(
            (
                item for item in (row.competing_assertions or [])
                if isinstance(item, dict) and item.get("role") == "active_belief"
            ),
            None,
        )
        expected_value = {
            "value": str(active_item.get("value") or "") if active_item else "",
            "cardinality": row.cardinality or "singleton",
            **_normalize_slot_qualifiers(dict(row.slot_qualifiers or {})),
        }
        try:
            expected_slot = profile_projection_slot(
                expected_value,
                source_event_id=str(row.active_event_id) if row.active_event_id else None,
            )
            fact_slot = profile_projection_slot(
                fact.value if isinstance(fact.value, dict) else {},
                source_event_id=str(fact.event_id) if fact.event_id else None,
            )
        except ValueError:
            return False
        return (
            expected_slot is not None
            and fact_slot is not None
            and expected_slot == fact_slot
        )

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
        category: str,
        cardinality: str | None,
        slot_qualifiers: dict[str, str],
        value: str,
        source_conversation_id: str | None,
        session_id: str | None,
        request_id: str | None,
    ) -> MemoryEntry:
        """Authenticated profile-correction ingress for a user-owned decision.

        The correction is bound to the conflict's actual slot: its category,
        cardinality and qualifiers are carried into both the flattened
        custom metadata and the preserved ``signal_semantics`` so the
        canonical projector lands it in the same slot the conflict
        describes — never a hardcoded preference/singleton. A semantic
        ``scope`` qualifier rides in ``signal_semantics`` only, so the
        access-scope ``scope: user`` at top level is not clobbered.
        """
        resolved_category = str(category or "preference").strip().casefold() or "preference"
        resolved_cardinality = (
            str(cardinality or "singleton").strip().casefold() or "singleton"
        )
        qualifiers = _normalize_slot_qualifiers(slot_qualifiers)
        signal_type = (
            "identity_fact" if resolved_category == "identity" else "preference"
        )
        semantics = {
            "attribute": attribute,
            "normalized_value": value,
            "explicit_user_statement": True,
            "explicit_correction": True,
            "assertion_modality": "asserted",
            "source": "explicit_semantic_rule",
            "category": resolved_category,
            "cardinality": resolved_cardinality,
            **qualifiers,
        }
        flattened_qualifiers = {
            key: qualifier_value
            for key, qualifier_value in qualifiers.items()
            if key != "scope"
        }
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
                    "signal_type": signal_type,
                    "request_id": str(request_id or uuid.uuid4()),
                    "attribute": attribute,
                    "normalized_value": value,
                    "category": resolved_category,
                    "cardinality": resolved_cardinality,
                    **flattened_qualifiers,
                    "signal_semantics": semantics,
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
        active_fact_id: str | None = None,
    ) -> dict[str, Any]:
        return {
            "status": outcome,
            "contradiction_id": str(row.contradiction_id),
            "attribute": row.attribute,
            "resolution_status": row.resolution_status,
            "resolution_decision": row.resolution_decision,
            "resolved_at": row.resolved_at.isoformat() if row.resolved_at else None,
            "belief_changed": belief_changed,
            "active_fact_id": active_fact_id,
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
