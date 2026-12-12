from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ai_karen_engine.core.expression.errors import ExecutionDeadlineExceeded
from ai_karen_engine.core.expression.settings import (
    DEFAULT_EXECUTION_TIMEOUT_MS,
    ExpressionPolicyConfig,
    ExpressionSettings,
    MAX_EXECUTION_TIMEOUT_MS,
    MIN_EXECUTION_TIMEOUT_MS,
    resolve_default_execution_budget_ms,
    resolve_effective_execution_budget_ms,
    validate_execution_timeout_ms,
)
from ai_karen_engine.core.memory.runtime_gateway import MemoryRuntimeResolution
from ai_karen_engine.core.runtime.ag_ui_event_projection import AGUIEventProjection
from ai_karen_engine.core.runtime.chat_run_lifecycle import (
    ChatRunCoordinator,
    _validated_terminal_error_code,
)
from ai_karen_engine.core.runtime.chat_runtime import ChatRuntime
from ai_karen_engine.core.runtime.chat_runtime_contract import (
    ChatExecutionContext,
    ChatExecutionRequest,
    ChatStreamChunk,
    ChatStreamEventType,
)
from ai_karen_engine.core.runtime.chat_runtime_control_plane import (
    DependencyStatus,
    MemorySubsystemProbe,
)
from ai_karen_engine.core.runtime.contracts import (
    AuthorizedExecutionPlan,
    DegradationState,
    ExecutionBudget,
    ExecutionBudgetMeter,
)
from ai_karen_engine.core.runtime.execution_decision import (
    ExecutionDecision,
    ExecutionTopology,
    RiskLevel,
    RuntimeExecutionMode,
)
from ai_karen_engine.core.runtime.runtime_fallback import build_runtime_fallback
from ai_karen_engine.persistence.repositories.chat_run_repository import ChatRunLease

ROOT = Path(__file__).resolve().parents[3]


def test_kperf01a_validate_execution_timeout_bounds() -> None:
    assert validate_execution_timeout_ms(MIN_EXECUTION_TIMEOUT_MS) == MIN_EXECUTION_TIMEOUT_MS
    assert validate_execution_timeout_ms(MAX_EXECUTION_TIMEOUT_MS) == MAX_EXECUTION_TIMEOUT_MS
    assert validate_execution_timeout_ms(90000) == 90000
    assert validate_execution_timeout_ms(0) == DEFAULT_EXECUTION_TIMEOUT_MS
    assert validate_execution_timeout_ms(-10) == DEFAULT_EXECUTION_TIMEOUT_MS
    assert validate_execution_timeout_ms(MIN_EXECUTION_TIMEOUT_MS - 1) == DEFAULT_EXECUTION_TIMEOUT_MS
    assert validate_execution_timeout_ms(MAX_EXECUTION_TIMEOUT_MS + 1) == DEFAULT_EXECUTION_TIMEOUT_MS
    assert validate_execution_timeout_ms(True) == DEFAULT_EXECUTION_TIMEOUT_MS
    assert validate_execution_timeout_ms("invalid") == DEFAULT_EXECUTION_TIMEOUT_MS


def test_kperf01a_resolve_default_execution_budget_uses_expression_policy() -> None:
    settings = ExpressionSettings(
        policies=ExpressionPolicyConfig(default_timeout_ms=150000),
    )
    assert resolve_default_execution_budget_ms(settings) == 150000


def test_kperf01a_effective_budget_override_validates_and_enforces_ceiling() -> None:
    assert resolve_effective_execution_budget_ms(None, default_ms=120000) == 120000
    assert resolve_effective_execution_budget_ms(0, default_ms=120000) == 0
    assert resolve_effective_execution_budget_ms(1000, default_ms=120000) == 1000
    assert resolve_effective_execution_budget_ms(30000, default_ms=120000) == 30000
    assert (
        resolve_effective_execution_budget_ms(MAX_EXECUTION_TIMEOUT_MS + 60000, default_ms=120000)
        == MAX_EXECUTION_TIMEOUT_MS
    )
    assert resolve_effective_execution_budget_ms(-50, default_ms=120000) == 120000
    assert resolve_effective_execution_budget_ms(True, default_ms=120000) == 120000
    assert resolve_effective_execution_budget_ms("bogus", default_ms=120000) == 120000


def test_kperf01a_authorized_plan_enforces_ceiling_on_direct_decision() -> None:
    runtime = ChatRuntime(composition=MagicMock())
    ctx = ChatExecutionContext(
        request_id="req-1",
        correlation_id="corr-1",
        user_id="11111111-1111-4111-8111-111111111111",
        tenant_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        conversation_id="22222222-2222-4222-8222-222222222222",
        session_id="sess-1",
    )
    request = ChatExecutionRequest(
        context=ctx,
        messages=[{"role": "user", "content": "hello"}],
    )
    decision = ExecutionDecision(
        intent="chat",
        intent_confidence=1.0,
        risk_level=RiskLevel.LOW,
        execution_mode=RuntimeExecutionMode.DIRECT,
        topology=ExecutionTopology.DIRECT,
        time_budget_ms=MAX_EXECUTION_TIMEOUT_MS * 10,
    )
    plan = runtime._build_authorized_plan(request, decision)
    assert plan.budget.max_duration_ms == MAX_EXECUTION_TIMEOUT_MS


def test_kperf02_classify_stream_generation_failure_preserves_typed_codes() -> None:
    deadline_code, deadline_msg = ChatRuntime._classify_stream_generation_failure(
        ExecutionDeadlineExceeded("execution_budget_exhausted_duration")
    )
    assert deadline_code == "CHAT_EXECUTION_DEADLINE_EXCEEDED"
    assert "time limit" in deadline_msg

    timeout_code, _ = ChatRuntime._classify_stream_generation_failure(
        TimeoutError("provider_stream_deadline_exceeded")
    )
    assert timeout_code == "CHAT_PROVIDER_TIMEOUT"

    ctx_code, _ = ChatRuntime._classify_stream_generation_failure(
        RuntimeError("context_length exceeded")
    )
    assert ctx_code == "CHAT_CONTEXT_LIMIT_EXCEEDED"

    revoked_code, _ = ChatRuntime._classify_stream_generation_failure(
        RuntimeError("memory_source_revoked_or_unverifiable")
    )
    assert revoked_code == "CHAT_MEMORY_SOURCE_REVOKED"

    generic_code, _ = ChatRuntime._classify_stream_generation_failure(
        RuntimeError("unexpected failure")
    )
    assert generic_code == "CHAT_GENERATION_FAILED"


def test_kperf02_coordinator_validates_and_preserves_terminal_error_code() -> None:
    typed = ChatStreamChunk(
        type=ChatStreamEventType.ERROR,
        content="timeout",
        correlation_id="corr-1",
        metadata={"error_code": "CHAT_EXECUTION_DEADLINE_EXCEEDED"},
    )
    assert _validated_terminal_error_code(typed) == "CHAT_EXECUTION_DEADLINE_EXCEEDED"

    invalid = ChatStreamChunk(
        type=ChatStreamEventType.ERROR,
        content="bad",
        correlation_id="corr-1",
        metadata={"error_code": "not-valid"},
    )
    assert _validated_terminal_error_code(invalid) == "CHAT_RUNTIME_ERROR"

    missing = ChatStreamChunk(
        type=ChatStreamEventType.ERROR,
        content="missing",
        correlation_id="corr-1",
        metadata={},
    )
    assert _validated_terminal_error_code(missing) == "CHAT_RUNTIME_ERROR"


@pytest.mark.asyncio
async def test_kperf02_durable_ledger_and_ag_ui_error_codes_agree() -> None:
    repo = MagicMock()
    repo.renew = AsyncMock(return_value=True)
    repo.cancel_requested = AsyncMock(return_value=False)
    repo.finish = AsyncMock(return_value=True)
    coordinator = ChatRunCoordinator(repository=repo)
    lease = ChatRunLease(
        execution_id="exec-1",
        tenant_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        user_id="11111111-1111-4111-8111-111111111111",
        conversation_id="22222222-2222-4222-8222-222222222222",
        transport_run_id="run-1",
        request_id="req-1",
        correlation_id="corr-1",
        lease_token="token-1",
    )

    async def upstream():
        yield ChatStreamChunk(
            type=ChatStreamEventType.CONTENT,
            content="partial ",
            correlation_id="corr-1",
        )
        yield ChatStreamChunk(
            type=ChatStreamEventType.ERROR,
            content="Karen reached the authorized execution time limit before completing the response.",
            correlation_id="corr-1",
            metadata={"error_code": "CHAT_EXECUTION_DEADLINE_EXCEEDED"},
        )

    projection = AGUIEventProjection(thread_id=lease.conversation_id, run_id=lease.transport_run_id)
    projection.begin()
    events = []
    async for chunk in coordinator.stream(upstream(), lease=lease):
        events.extend(projection.project(chunk))

    repo.finish.assert_awaited_once_with(
        lease, status="failed", error_code="CHAT_EXECUTION_DEADLINE_EXCEEDED"
    )
    run_errors = [e for e in events if e.get("type") == "RUN_ERROR"]
    assert len(run_errors) == 1
    assert run_errors[0]["code"] == "CHAT_EXECUTION_DEADLINE_EXCEEDED"


@pytest.mark.asyncio
async def test_kperf02_deadline_exhaustion_blocks_fallback_and_preserves_classification() -> None:
    ctx = ChatExecutionContext(
        request_id="req-1",
        correlation_id="corr-1",
        user_id="11111111-1111-4111-8111-111111111111",
        tenant_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        conversation_id="22222222-2222-4222-8222-222222222222",
        session_id="sess-1",
    )
    request = ChatExecutionRequest(context=ctx, messages=[{"role": "user", "content": "hi"}])
    decision = ExecutionDecision(
        intent="chat",
        intent_confidence=1.0,
        risk_level=RiskLevel.LOW,
        execution_mode=RuntimeExecutionMode.DIRECT,
        topology=ExecutionTopology.DIRECT,
        policy_decision_id="pol-1",
        time_budget_ms=1000,
    )
    budget = ExecutionBudget(max_duration_ms=1000, max_model_calls=2)
    plan = AuthorizedExecutionPlan(
        policy_decision_id="pol-1",
        execution_id="exec-1",
        authorized_user_id=ctx.user_id,
        authorized_tenant_id=ctx.tenant_id,
        authorized_session_id=ctx.session_id,
        topology=ExecutionTopology.DIRECT,
        budget=budget,
        degradation_state=DegradationState(degraded=False),
        degraded_allowed=True,
    )
    meter = ExecutionBudgetMeter(budget=budget)
    runtime = MagicMock()
    runtime._run_simple = AsyncMock()

    result = await build_runtime_fallback(
        runtime=runtime,
        request=request,
        failure=ExecutionDeadlineExceeded("execution_budget_exhausted_duration"),
        correlation_id="corr-1",
        conversation_id=ctx.conversation_id,
        decision=decision,
        authorized_plan=plan,
        meter=meter,
    )
    assert result is None
    runtime._run_simple.assert_not_awaited()


@pytest.mark.asyncio
async def test_kperf02_fallback_memory_revocation_and_deadline_preserve_final_error_code() -> None:
    from tests.core.runtime.test_chat_runtime_stream_contract import (
        _make_decision,
        _make_plan,
        _make_request,
        _make_runtime,
    )

    for fallback_error, expected_code in [
        (RuntimeError("memory_source_revoked_or_unverifiable"), "CHAT_MEMORY_SOURCE_REVOKED"),
        (ExecutionDeadlineExceeded("execution_budget_exhausted_duration"), "CHAT_EXECUTION_DEADLINE_EXCEEDED"),
    ]:
        runtime, _ = _make_runtime()
        request = _make_request()
        decision = _make_decision()
        plan = _make_plan()

        async def primary_fails(*args, **kwargs):
            raise RuntimeError("transient_primary_failure")
            yield  # pragma: no cover

        with (
            patch.object(runtime, "_resolve_gate", new_callable=AsyncMock, return_value=None),
            patch.object(runtime, "_decide", new_callable=AsyncMock, return_value=decision),
            patch.object(runtime, "_build_authorized_plan", return_value=plan),
            patch.object(runtime, "_consume_resolved_memory", new_callable=AsyncMock, return_value={}),
            patch.object(runtime, "_run_simple_stream", side_effect=primary_fails),
            patch(
                "ai_karen_engine.core.runtime.chat_runtime.build_runtime_fallback",
                new_callable=AsyncMock,
                side_effect=fallback_error,
            ),
            patch.object(runtime, "_persist_memory", new_callable=AsyncMock, return_value={}),
            patch.object(runtime, "_record_trajectory_completion"),
            patch.object(runtime, "_record_execution_outcome"),
            patch.object(runtime._emitter, "emit"),
        ):
            chunks = [chunk async for chunk in runtime.execute_stream(request)]

        error_chunks = [c for c in chunks if c.type == ChatStreamEventType.ERROR]
        assert len(error_chunks) == 1
        assert error_chunks[0].metadata["error_code"] == expected_code


def test_kinfra01_no_stale_redis_imports_in_repaired_modules() -> None:
    repaired_files = [
        ROOT / "src/ai_karen_engine/core/runtime/chat_runtime_control_plane.py",
        ROOT / "src/ai_karen_engine/api_routes/monitoring/health.py",
        ROOT / "src/ai_karen_engine/core/cortex/rbac_validator.py",
        ROOT / "src/ai_karen_engine/core/runtime/maintenance/data_cleanup_service.py",
        ROOT / "src/ai_karen_engine/server/app.py",
    ]
    for path in repaired_files:
        text = path.read_text(encoding="utf-8")
        assert "ai_karen_engine.core.memory.redis_connection_manager" not in text
        assert "ai_karen_engine.platform.memory.redis.redis_connection_manager" in text


@pytest.mark.asyncio
async def test_kinfra01_memory_subsystem_probe_uses_canonical_readiness_contract() -> None:
    probe_source = (
        ROOT / "src/ai_karen_engine/core/runtime/chat_runtime_control_plane.py"
    ).read_text(encoding="utf-8")
    assert "_neuro_recall" not in probe_source
    assert "_formation_service" not in probe_source

    ready_service = SimpleNamespace(
        readiness_status=lambda: {
            "ready": True,
            "components": {
                "control_service": True,
                "recall_service": True,
                "formation_service": True,
            },
            "reason": None,
        }
    )
    with patch(
        "ai_karen_engine.core.memory.runtime_gateway.resolve_memory_runtime",
        new=AsyncMock(
            return_value=MemoryRuntimeResolution(
                available=True, service=ready_service, reason="ok"
            )
        ),
    ):
        health = await MemorySubsystemProbe().check()
        assert health.status == DependencyStatus.HEALTHY
        assert health.reason is None

    not_ready_service = SimpleNamespace(
        readiness_status=lambda: {
            "ready": False,
            "components": {
                "control_service": True,
                "recall_service": False,
                "formation_service": True,
            },
            "reason": "missing_memory_components:recall_service",
        }
    )
    with patch(
        "ai_karen_engine.core.memory.runtime_gateway.resolve_memory_runtime",
        new=AsyncMock(
            return_value=MemoryRuntimeResolution(
                available=True, service=not_ready_service, reason="ok"
            )
        ),
    ):
        unhealthy = await MemorySubsystemProbe().check()
        assert unhealthy.status == DependencyStatus.UNHEALTHY
        assert unhealthy.reason == "missing_memory_components:recall_service"
