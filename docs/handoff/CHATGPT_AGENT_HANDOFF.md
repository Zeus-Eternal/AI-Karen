# ChatGPT Agent Handoff — AI-Karen (2026-12-14)

Repo: https://github.com/agustealo/AI-Karen · base: `main@456e869de7d3` · **PRODUCTION_HOLD = true**

Rules for the agent are in `/AGENTS.md`. This file is the work queue and evidence ledger.

## Open PR queue (priority order)

| PR | Branch | Purpose | State at handoff |
|----|--------|---------|------------------|
| #1549 | `fix/klocal-02-main-quality-recovery` | Fixes inherited TS2454 in `useKarenPersistedDraft.ts` + first-run privacy test | 9/9 CI green, **0 reviews**. Merge FIRST once independently reviewed; unblocks every frontend PR. |
| #1555 | `ux/kux-03-composer-mobile-and-accessibility` | Mobile composer overlap, `Automatic` truncation, Activity overflow, nested `<main>`, Card Studio double 404 | Test fixes pushed (`ae8e3e103fba`); fresh CI pending. `frontend-fast` will keep failing on the inherited TS2454 until #1549 merges — rebase/merge main after #1549. |
| #1551 | `fix/klocal-03-tenant-settings-pg` | Tenant settings in PostgreSQL, fail-closed | CI mostly green; Codex review comments to triage |
| #1552 | `fix/klocal-03-d9-cold-recall` | Cold-pool warm-up + degraded recall disclosure | Codex review comments to triage |
| #1553 | `perf/klocal-03-adaptive-prompt-cache` | KV-cache-stable prompt ordering (TTFT 49.7s→3.2s locally) | Codex review comments to triage |
| #1554 | `feat/klocal-03-capability-qualification` | Fail-closed per-capability model qualification | `first-boot-acceptance`/`main-quality-gate` failed (inherited main failures — verify) |
| #1524 | `kknow/calibration-extraction-prompt-contract` | Document intelligence calibration | Mergeable; fails only inherited #1549 issues + `profile-memory-postgres` backup-restore (`relation "profile_fact" does not exist`) |
| #1550 | `ux/kux-composer-02a-compact-accessories` | **Draft, superseded by #1555** — close after #1555 merges | — |

## Suggested first tasks for the agent
1. For #1551–#1554: read each Codex review comment, apply valid fixes as new commits (no force-push), reply on the thread.
2. Diagnose #1554 `first-boot-acceptance` + `main-quality-gate` failures: confirm whether inherited from main or new.
3. #1524: root-cause `profile_fact` missing relation in the backup-restore job (migration ordering?).
4. After #1549 merges: merge `main` into #1555/#1550-successors and confirm `frontend-fast` is green.
5. Known pre-existing main test failures (do not mask): `test_proactive_continuity_authority.py:66` (phrase split across lines in `prompt_assembler.py`), `test_persona_prompt_authority.py` (3 string checks).

## Known facts / limits
- `main` is **not branch-protected** (API 404). Treat "CI green + independent review before merge" as policy; consider enabling protection.
- Vercel preview builds hit quota; ignore Vercel status, do not treat it as a code failure.
- Local-only, never to be committed: `docker-compose.yml`, `models/llm_registry.json`, `src/ai_karen_engine/config/settings.json`.
- `qwen2.5-coder:1.5b` is UNQUALIFIED for `semantic_assessment` (5/12 = 41.7%); Card Studio CRUD stays default-off.
- Live proof (Docker, PostgreSQL, Redis, Ollama, authenticated browser at the 5 viewports 320/390/768/1024/1440) remains with the local team; the cloud agent cannot do it.

## Local team will return
Browser certification of #1555 on an integrated build (`verify/klocal-03-integrated` = #1549 + #1551–#1555), screenshots and a receipt posted as PR comments.

## P0 recovery continuation — 2026-12-14 (audit at main `53205cc4`, PR #1579)

Implemented in working tree (uncommitted, local-only config untouched):
1. **Targeted NeuroRecall** (`core/memory/retrieval/neuro_recall.py`): exact
   personal predicates (one `requested_profile_query` attribute, no unsupported
   context) run only the profile-predicate source; others receipted `skipped`.
   No deadline change (still 300 ms default). Full composition unchanged otherwise.
2. **Profile SQL predicate filter** (`platform/memory/postgres/profile_retriever.py`):
   resolved attribute now filters in SQL before LIMIT (was ordering-only unless
   qualifiers). Broad summary queries stay unfiltered.
3. **Automation continuity** (`core/runtime/direct_capability_executor.py`):
   continuing an offered `action_proposal.automation.create` now stages the bound
   confirmation proposal (auto-recommended agent/timezone) instead of re-asking
   for purpose/agent ID. Persistence still requires the confirm turn.

Verified: 13 new tests pass; 178 recall/sufficiency + 217 planner/automation
regressions pass; `tests/core/memory` 754 passed / 18 failed, and the same 18
fail on unmodified baseline (pre-existing). Two collection-error files pre-existing.
Live in `ai-karen-api` (restarted, `postgres_pool_warmup_ready`): isolated-tenant
governed formation persisted+projected `favorite_color: black`; targeted recall
21.7 ms cold-in-process / 15.5 ms warm, `degraded=False`; unknown favorite food
truthfully empty at 12.7 ms; full summary 88.7 ms. Probe rows cleaned (verified
zero residue). Frontend: `tsc --noEmit` clean, 31 Personal Facts/context-rail
tests pass in `ai-karen-web`.

Root-cause note: pool warm-up already used the canonical engine and succeeded;
the 300 ms failures are consistent with full-composition contention (5 retrievers,
Hybrid = sequential STM/graph/entity work) plus sufficiency requiring Hybrid
success in degraded mode. Targeted mode removes both for exact predicates
without weakening completeness/consent/conflict checks.

Still outstanding (do not close incident): browser automation journey to
execution/delivery (live persistence probe blocked on provisioned-tenant FK —
needs a real account fixture); model-assisted extraction dispatch
(`review_model_memory_candidate_output` + prompt exist, no production caller;
blocked on a qualified `memory_extraction` model — `qwen2.5-coder:1.5b` remains
unqualified); Personal Facts durable contradiction workflow. PRODUCTION_HOLD=true.

## KPERSONAL-01H recovery selection correction (PR #1584)

Reconciled main `532d746cb8c4e91cce0fa2257da71c13b97fab0a` without discarding external branch changes.
Pending and historical scans share one scoped candidate query, applying
canonical current event consent/validity, valid scoped assertion existence,
profile payload filtering and terminal/retry exclusion before LIMIT. Replay
carries the selected event owner and rechecks scoped eligibility before
projector dispatch. Deterministic event/assertion ordering; no new store.
Live PostgreSQL selection test covers owner preservation, non-profile
starvation, revoked scope, expired event/assertion, missing/revoked assertion
and wrong-owner refusal; projector is a spy, not a live mutation proof.
**Still blocked:** concurrent revocation/expiry between dispatch and mutation,
actual governed projection/contradiction lifecycle proof, existing fixture
memory_id migrations, schema provisioning and live inference. The P1
mutation-time authorization finding is NOT closed. No actual user data or
production deployment touched. Fresh exact-head CI/review required.
