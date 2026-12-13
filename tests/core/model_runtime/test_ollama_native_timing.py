"""Pure native timing evidence and existing diagnostic compatibility tests."""
from __future__ import annotations

import pytest

from ai_karen_engine.core.model_runtime.ollama_native_timing import (
    NativeTimingEvidenceError,
    parse_ollama_native_timing,
)


def _terminal(**overrides):
    return {
        "model": "fixture:latest", "done": True, "done_reason": "stop",
        "message": {"role": "assistant", "content": "synthetic answer"},
        "total_duration": 10_000_000_000,
        "load_duration": 2_000_000_000,
        "prompt_eval_duration": 3_000_000_000,
        "eval_duration": 4_000_000_000,
        "prompt_eval_count": 300, "eval_count": 40,
        **overrides,
    }


def _parse(payload, **kwargs):
    return parse_ollama_native_timing(
        payload, model="fixture:latest", max_output_tokens=128, **kwargs,
    )


def test_native_timing_projection_preserves_wire_units_and_no_content():
    observed = _parse(_terminal())
    assert observed.total_ns == 10_000_000_000
    assert observed.to_diagnostics() == {
        "total_duration_ms": 10000.0, "load_duration_ms": 2000.0,
        "prompt_eval_duration_ms": 3000.0, "eval_duration_ms": 4000.0,
        "prompt_tokens": 300, "generated_tokens": 40, "finish_reason": "stop",
        "prompt_tokens_per_second": 100.0, "generation_tokens_per_second": 10.0,
    }
    assert "synthetic answer" not in repr(observed)


@pytest.mark.parametrize("overrides", [
    {"model": "other:latest"}, {"done": False}, {"done": 1},
    {"done_reason": "cancelled"}, {"error": "private provider error"},
    {"message": {"role": "user", "content": "wrong role"}},
    {"message": {"role": "assistant", "content": ""}},
    {"message": {"role": "assistant", "content": []}},
])
def test_native_timing_rejects_unverified_terminal(overrides):
    with pytest.raises(NativeTimingEvidenceError, match="native_latency_terminal_unverified"):
        _parse(_terminal(**overrides))


@pytest.mark.parametrize("overrides", [
    {"load_duration": -1}, {"prompt_eval_duration": True},
    {"eval_duration": float("nan")}, {"total_duration": 10**100},
    {"eval_count": 0}, {"eval_count": 129}, {"eval_count": True},
    {"prompt_eval_count": "300"}, {"load_duration": 10_000_000_001},
    {"eval_duration": None}, {"total_duration": 1},
])
def test_native_timing_rejects_invalid_measurements(overrides):
    with pytest.raises(NativeTimingEvidenceError, match="native_latency_metrics_unverified"):
        _parse(_terminal(**overrides))


def test_stream_terminal_requires_prior_content_and_zero_duration_has_no_rate():
    payload = _terminal(
        message={"role": "assistant", "content": ""},
        prompt_eval_duration=0, eval_duration=0, done_reason="length",
    )
    with pytest.raises(NativeTimingEvidenceError, match="native_latency_terminal_unverified"):
        _parse(payload)
    observed = _parse(payload, content_observed=True)
    assert observed.finish_reason == "length"
    assert observed.to_diagnostics()["prompt_tokens_per_second"] is None
    assert observed.to_diagnostics()["generation_tokens_per_second"] is None


def test_existing_native_diagnostic_uses_canonical_projection():
    from scripts.ci.ollama_live_cancellation_probe import (
        LiveInferenceProofError, _latency_metrics,
    )

    assert _latency_metrics(_terminal(), "fixture:latest") == _parse(_terminal()).to_diagnostics()
    with pytest.raises(LiveInferenceProofError, match="native_latency_metrics_unverified"):
        _latency_metrics(_terminal(eval_duration=-1), "fixture:latest")
    with pytest.raises(LiveInferenceProofError, match="native_latency_terminal_unverified"):
        _latency_metrics(_terminal(model="other"), "fixture:latest")
