"""Native output envelopes must not obscure the actual observed result."""
import json

from adapters.hooks import _common


def test_direct_exec_envelope_exposes_output_and_exit_without_completion_claim():
    result = {"chunk_id": "sample", "wall_time_seconds": 0.2,
              "exit_code": 0, "output": "modules=105; mismatches=0\nRan 2 tests\nOK"}
    wrapped = "Script completed\nWall time: 0.2 seconds\nOutput: " + json.dumps(result)
    observed = _common.host_results({"transcript": [
        {"type": "function_call_output", "output": wrapped},
    ]}, host="codex")
    text = observed["verifications"][0]
    assert "exit_code=0" in text
    assert "modules=105; mismatches=0" in text
    assert "chunk_id" not in text
    assert "status unknown" in text
    assert "verification_status" not in observed


def test_batched_exec_envelopes_preserve_each_exit_and_output():
    wrapped = "Script completed\nOutput:\n" + " ".join(json.dumps(row) for row in (
        {"exit_code": 0, "output": "startup source retained"},
        {"exit_code": 1, "output": "FAILED source order"},
    ))
    text = _common._native_tool_output(wrapped)
    assert "exit_code=0; output: startup source retained" in text
    assert "exit_code=1; output: FAILED source order" in text
    assert "passed" not in text


def test_partial_or_unrecognized_exec_envelopes_remain_unknown():
    for row in ({"exit_code": None, "session_id": 123, "output": "still running"},
                {"exit_code": True, "output": "invalid integer exit"},
                {"output": "no exit observation"}):
        raw = json.dumps(row)
        assert _common._native_tool_output(raw) == raw
