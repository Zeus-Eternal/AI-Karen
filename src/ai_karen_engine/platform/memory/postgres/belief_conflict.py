"""Governed belief-conflict lifecycle helpers for PostgreSQL projections.

This module materializes the durable side of the existing pure belief policy
(`core/memory/belief_resolution.py`). It never decides whether evidence is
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

from .consent_filter import eligible_assertion_event_join, recallable_memory_event
from .ledger_models import ContradictionEvent, MemoryAssertion, MemoryEvent, ProfileFact, ProjectionStatus

PROFILE_PROJECTION_STORE = "profile_fact"

# Resolution-claim marker written into resolution_note while a governed
# belief-mutating resolution is in flight (see conflict_service). Readers
# must never present claim internals as a resolution decision.
CLAIM_NOTE_PREFIX = "__claim__:"

# A durable claim older than this is a candidate for interruption recovery.
# The age alone proves nothing about whether the mutation occurred: recovery
# (belief_recovery.recover_interrupted_resolution_claims) must inspect the
# durable canonical outcomes before finalizing or releasing. A generous
# threshold keeps recovery from racing a slow-but-live resolution.
CLAIM_STALENESS_THRESHOLD_SECONDS = 300.0

# Durable claim lifecycle phases, advanced transactionally by the conflict
# service. They are observability hints for recovery; the recovery decision
# always inspects canonical facts first (an expired claim is not proof the
# mutation never occurred, and a recorded phase is not proof that it did).
CLAIM_PHASE_CLAIMED = "claimed"
CLAIM_PHASE_EVIDENCE_PERSISTED = "evidence_persisted"
CLAIM_PHASE_PROJECTION_COMMITTED = "projection_committed"


class BeliefMutationRejected(Exception):
    """A guarded belief mutation was rejected BEFORE any mutation occurred.

    Raised by the canonical projector inside the locked projection lane when
    a conflict-resolution mutation guard fails its compare-and-set check
    (stale expected revision, lost claim, closed conflict, scope mismatch).
    The projection transaction rolls back untouched: no fact changes, no
    conflict closure, no receipt. This is the primary concurrency
    protection; post-mutation verification remains a secondary proof.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def encode_resolution_claim(payload: dict[str, Any]) -> str:
    """Encode one durable resolution-claim payload into the note field.

    The claim is the existing authority's in-band state: the same
    contradiction_event row, no parallel store, no schema extension. The
    payload is compact JSON with sorted keys for deterministic parsing.
    """
    serialized = json.dumps(dict(payload or {}), sort_keys=True, separators=(",", ":"))
    return CLAIM_NOTE_PREFIX + serialized


def parse_resolution_claim(note: str | None) -> dict[str, Any] | None:
    """Parse a durable resolution claim from a conflict row's note.

    Returns ``None`` when the note is not a claim. Legacy claims written as a
    bare token (``__claim__:<token>``) are still recognized so rows written
    before the structured encoding remain recoverable; they carry no
    payload, so recovery treats them as inspect-and-release claims.
    """
    text = str(note or "")
    if not text.startswith(CLAIM_NOTE_PREFIX):
        return None
    raw = text[len(CLAIM_NOTE_PREFIX):]
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        if raw.strip():
            return {"token": raw.strip(), "legacy": True}
        return None
    if not isinstance(payload, dict) or not payload.get("token"):
        return None
    return payload


def claim_age_seconds(claim: dict[str, Any] | None, *, now: datetime | None = None) -> float | None:
    """Age of a claim in seconds, or ``None`` when unknowable.

    An unparseable or missing ``claimed_at`` is not treated as fresh: callers
    combine this with CLAIM_STALENESS_THRESHOLD_SECONDS and let recovery's
    canonical-outcome inspection decide, never the timestamp alone.
    """
    if not isinstance(claim, dict):
        return None
    try:
        claimed_at = datetime.fromisoformat(str(claim["claimed_at"]))
    except (KeyError, TypeError, ValueError):
        return None
    reference = now or datetime.utcnow()
    return max(0.0, (reference - claimed_at).total_seconds())

STATUS_COMPLETED = "completed"
STATUS_CONFLICT_RECORDED = "conflict_recorded"
STATUS_QUARANTINED_UNCERTAIN = "quarantined_uncertain"
STATUS_PENDING = "pending"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"
# Terminal outcome of a claim-bound governed correction whose guarded
# projection was refused (stale revision, lost claim, revoked evidence) or
# whose resolution was rejected before mutation. The immutable evidence
# ledger row stays intact; only promotion eligibility is terminal. This
# keeps a rejected or stale correction from ever becoming generically
# promotable through the ordinary pending-replay path (BEL-07/08).
STATUS_RESOLUTION_REJECTED = "resolution_rejected"
