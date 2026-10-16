"""Synthetic native observations retain failures, source identity, and limits."""
import json

import pytest

from adapters.hooks import _common


def _codex(output, *, report=False):
    rows = [
        {"type": "function_call", "name": "exec_command", "call_id": "call-synthetic"},
        {"type": "function_call_output", "call_id": "call-synthetic", "output": output},
    ]
    if report:
        rows.append({"role": "assistant", "content": json.dumps({
            "task_id": "synthetic-task", "objective": "Run local checks",
            "current_state": "Checks observed", "next_action": "Inspect failures"})})
    return _common.host_results({"transcript": rows}, host="codex")


@pytest.mark.parametrize("report", [False, True])
def test_long_tool_failure_is_retained_even_with_structured_assistant_report(report):
    output = "BEGIN TOOL OUTPUT\n" + "progress note\n" * 140 + "FAIL: checksum differs; DO NOT DELETE DATA"
    summary = _codex(output, report=report)
    captured = "\n".join(summary["verifications"])
    assert output in captured
    assert "call-synthetic" in captured
    assert "status unknown" in captured
    assert "verification_status" not in summary


def test_mcp_wrapper_retains_full_output_and_machine_exit_status():
    output = "FIRST CHECK: backup exists\n" + "progress note\n" * 140 + "FAIL: restore checksum differs"
    wrapper = "Script completed\nOutput:\n" + json.dumps({"content": [{
        "type": "text", "text": json.dumps({"exit_code": 7, "output": output, "command": ["verify"]})}]})
    captured = "\n".join(_codex(wrapper)["verifications"])
    assert output in captured
    assert "exit_code=7" in captured
    assert "call-synthetic" in captured


def test_capture_redacts_secrets_without_copying_user_prompt():
    output = "BEGIN\napi_key=syntheticPrivate12345\n" + "progress\n" * 150 + "FAIL: checksum differs"
    summary = _common.host_results({"transcript": [
        {"role": "user", "content": "PRIVATE USER PROMPT DO NOT COPY"},
        {"type": "function_call_output", "output": output}]}, host="codex")
    serialized = json.dumps(summary)
    assert "syntheticPrivate12345" not in serialized
    assert "PRIVATE USER PROMPT" not in serialized
    assert "FAIL: checksum differs" in serialized
    assert "REDACTED" in serialized


def test_oversize_utf8_output_preserves_both_ends_and_labels_omission():
    output = "BEGIN TOOL OUTPUT\n" + "进度记录" * 15000 + "\nFAIL: final checksum differs"
    captured = "\n".join(_codex(output)["verifications"])
    assert len(captured.encode("utf-8")) < 16384
    assert "BEGIN TOOL OUTPUT" in captured
    assert "FAIL: final checksum differs" in captured
    assert "omitted" in captured.lower()
    assert "incomplete" in captured.lower()


def test_transcript_read_window_limit_is_explicit_and_source_file_unchanged(tmp_path):
    source = tmp_path / "synthetic.jsonl"
    rows = [{"role": "user", "content": "PRIVATE USER PROMPT " * 10000},
            {"type": "function_call", "name": "exec_command", "call_id": "window-call"},
            {"type": "function_call_output", "call_id": "window-call", "output": "FAIL: verification failed"}]
    original = "\n".join(json.dumps(row) for row in rows).encode()
    source.write_bytes(original)
    summary = _common.host_results({"transcript_path": str(source)}, host="codex")
    assert "FAIL: verification failed" in "\n".join(summary["verifications"])
    assert any("window" in note.lower() and "131072" in note for note in summary["open_questions"])
    assert source.read_bytes() == original
    assert "PRIVATE USER PROMPT" not in json.dumps(summary)


def test_dropped_observations_are_not_silently_presented_as_complete():
    rows = [{"type": "function_call_output", "output": f"Observation {i}"} for i in range(10)]
    summary = _common.host_results({"transcript": rows}, host="codex")
    assert len(summary["verifications"]) == 8
    assert any("omitted" in note.lower() and "2" in note for note in summary["open_questions"])


def test_claude_error_and_antigravity_step_sources_remain_observations():
    tail = "FAIL: data verification differs"
    output = "First check\n" + "progress\n" * 150 + tail
    claude = _common.host_results({"transcript": [
        {"role": "assistant", "content": [{"type": "tool_use", "id": "tool-synthetic", "name": "Bash"}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tool-synthetic",
                                         "content": output, "is_error": True}]}]}, host="claude-code")
    assert output in claude["verifications"][0]
    assert "FAIL" in claude["verifications"][0]
    assert "tool-synthetic" in claude["verifications"][0]
    agy = _common.host_results({"transcript": [
        {"type": "GENERIC", "status": "DONE", "step_index": 17, "content": output}]}, host="antigravity")
    assert output in agy["verifications"][0]
    assert "17" in agy["verifications"][0]
    assert "status unknown" in agy["verifications"][0]


def test_structured_assistant_fact_keeps_tail_and_all_items_for_event_storage():
    detail = "Synthetic source detail " * 50 + " DO NOT DELETE DATA"
    report = {"task_id": "source-report", "objective": "Preserve report",
              "current_state": "Still unverified", "next_action": "Inspect evidence",
              "decisions": [detail] + [f"Independent observation {i}" for i in range(10)]}
    summary = _common.host_results({"last_assistant_message": json.dumps(report)}, host="codex")
    assert any(detail in item for item in summary["decisions"])
    assert any("Independent observation 9" in item for item in summary["decisions"])
