"""Explicit Codex Desktop recall/execution evidence, separate from host callbacks.

Only local native logs are reviewed. This is not remote attestation or task correctness.
"""
import hashlib
import json
import os
import re
from datetime import datetime, timedelta
from itertools import islice
from pathlib import Path
from uuid import UUID, uuid4

from flowmory import local_tools
from flowmory.memory_federation import RELEASE_PATH
from flowmory.runtime_lock import runtime_locked


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def valid_evidence(root: Path, record: dict) -> bool:
    try:
        proof = root / record["evidence_path"]
        local_tools._safe_file(root, proof)
        expected = {key: value for key, value in record.items()
                    if key not in {"evidence_path", "evidence_sha256"}}
        return (proof.is_file() and proof.stat().st_size <= 128 * 1024
                and digest(proof) == record["evidence_sha256"]
                and json.loads(proof.read_text()) == expected)
    except (OSError, ValueError, KeyError, TypeError):
        return False


_NATIVE_LOG_LIMIT = 32 * 1024 * 1024
_NATIVE_LINE_LIMIT = 1024 * 1024


def _native_session(session_id: str, *, bounded: bool = True) -> tuple[Path, Path]:
    """Locate one exact session below the service's home, never a caller log path."""
    if not isinstance(session_id, str) or str(UUID(session_id)) != session_id:
        raise ValueError("A canonical native session UUID is required")
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()
    matches = list((home / "sessions").glob(f"*/*/*/rollout-*-{session_id}.jsonl"))
    if len(matches) != 1:
        raise ValueError("One exact native session is required in the service CODEX_HOME")
    path = matches[0]
    local_tools._safe_file(home, path, writable=False)
    if bounded and path.stat().st_size > _NATIVE_LOG_LIMIT:
        raise ValueError("Native session exceeds bounded readback review")
    return home, path


def _native_rows(path: Path) -> list[tuple[dict, dict]]:
    rows = []
    total = 0
    with path.open("rb") as stream:
        while raw := stream.readline(_NATIVE_LINE_LIMIT + 1):
            total += len(raw)
            if len(raw) > _NATIVE_LINE_LIMIT or total > _NATIVE_LOG_LIMIT:
                raise ValueError("Native session exceeds bounded readback review")
            if not raw.endswith(b"\n"):
                break  # The host may still be appending its latest row.
            row = json.loads(raw)
            if not isinstance(row, dict):
                raise ValueError("Invalid native session record")
            rows.append((row, {"offset": total - len(raw), "bytes": len(raw),
                               "sha256": hashlib.sha256(raw).hexdigest()}))
    return rows


def _instant(value: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError("Native evidence requires a timestamp")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Native evidence requires timezone-aware timestamps")
    return parsed


def _json_objects(value, *, depth=0):
    """Unwrap bounded native tool result envelopes, including textual exec output."""
    if depth > 8:
        return
    if isinstance(value, dict):
        yield value
        for child in list(value.values())[:128]:
            yield from _json_objects(child, depth=depth + 1)
    elif isinstance(value, list):
        for child in value[:128]:
            yield from _json_objects(child, depth=depth + 1)
    elif isinstance(value, str):
        decoder = json.JSONDecoder()
        consumed = 0
        for match in islice(re.finditer(r"[\[{]", value), 256):
            if match.start() < consumed:
                continue
            try:
                child, consumed = decoder.raw_decode(value, match.start())
            except ValueError:
                continue
            yield from _json_objects(child, depth=depth + 1)


def _response_hash(value: dict) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


def _native_identity(rows, session_id, project, activation, binding):
    metas = [(row, location) for row, location in rows if row.get("type") == "session_meta"]
    if len(metas) != 1:
        raise ValueError("One native Desktop session identity is required")
    meta, location = metas[0]
    identity = meta.get("payload") or {}
    if (identity.get("originator") != "Codex Desktop" or identity.get("source") != "vscode"
            or identity.get("id") != session_id
            or any(identity.get(key) for key in ("forked_from_id", "forked_from", "parent_thread_id"))
            or Path(identity.get("cwd") or "").resolve() != project
            or _instant(meta["timestamp"]) <= max(_instant(activation["activated_at"]),
                                                  _instant(binding["bound_at"]))):
        raise ValueError("Readback requires a new Desktop session after this activation and binding")
    return meta, location


@runtime_locked
def recall_with_native_trace(root: Path, question: str, *, project_path: str | None,
                             limit: int, mode: str, restore_job_id: str, session_id: str) -> dict:
    """Issue local-host provenance from the normal recall authority, never stdout.

    The caller's active native tool call must already be in the host log. Local
    host files remain trusted; this is not attestation against that host itself.
    """
    root = root.resolve()
    activation_path, activation = local_tools._restore_binding_receipt(root, restore_job_id)
    binding = local_tools.validated_restored_binding(root, "codex", restore_job_id)
    project = Path(binding["target_path"]).resolve()
    from flowmory import memory_api

    recalled = memory_api.recall(root, question, project_path=project_path, limit=limit, mode=mode)
    if (recalled.get("project_path") != str(project) or recalled.get("scope") != "project"
            or recalled.get("project_id") != binding["source_project_id"]):
        raise ValueError("Native recall must use the approved restored project")
    release_path = root / RELEASE_PATH
    local_tools._safe_file(root, release_path)
    release = json.loads(release_path.read_text())
    content = root / release["path"]
    local_tools._safe_file(root, content)
    if not isinstance(release.get("release_id"), str) or not release["release_id"]:
        raise ValueError("Current published release is required")
    _, log = _native_session(session_id)
    rows = _native_rows(log)
    meta, _ = _native_identity(rows, session_id, project, activation, binding)
    pending = {}
    for row, location in rows:
        payload = row.get("payload") or {}
        if row.get("type") != "response_item" or not isinstance(payload, dict):
            continue
        call_id = payload.get("call_id")
        if payload.get("type") in {"custom_tool_call", "function_call"}:
            if not isinstance(call_id, str) or call_id in pending:
                raise ValueError("Ambiguous native tool call identity")
            pending[call_id] = (row, location)
        elif payload.get("type") in {"custom_tool_call_output", "function_call_output"}:
            pending.pop(call_id, None)
    if not pending:
        raise ValueError("Native recall requires an active native tool invocation")
    call_id, (call, location) = next(reversed(pending.items()))
    name = str(call["payload"].get("name") or "").rsplit(".", 1)[-1]
    created = datetime.now().astimezone()
    if (name not in {"exec_command", "exec", "js"}
            or not _instant(meta["timestamp"]) <= _instant(call["timestamp"]) <= created):
        raise ValueError("Native recall requires a current native execution call")
    from flowmory.user_scope import ensure_user_scope

    receipt = {"schema_version": 1, "invocation_id": uuid4().hex,
        "data_root": str(root), "restore_job_id": restore_job_id,
        "owner_id": ensure_user_scope(root, create=False), "source_project_id": binding["source_project_id"],
        "project_path": str(project), "session_id": session_id, "release_id": release["release_id"],
        "release_sha256": digest(content), "activation_receipt_sha256": digest(activation_path),
        "binding_plan_hash": binding["plan_hash"], "native_call_id": call_id,
        "native_call_sha256": location["sha256"], "created_at": created.isoformat(),
        "response_sha256": _response_hash(recalled)}
    path = local_tools._state_file(root, Path("state/native-recall") / f"{receipt['invocation_id']}.json")
    local_tools._write_json(path, receipt)
    return {"data_root": str(root), "restore_job_id": restore_job_id,
        "source_project_id": binding["source_project_id"], "release_id": release["release_id"],
        "recall": recalled, "invocation_id": receipt["invocation_id"], "invocation_sha256": digest(path)}


def _invocation_receipt(root, value):
    invocation_id = value.get("invocation_id")
    if not isinstance(invocation_id, str) or not re.fullmatch(r"[0-9a-f]{32}", invocation_id):
        raise ValueError("Authoritative normal-recall invocation is required")
    path = local_tools._state_file(root, Path("state/native-recall") / f"{invocation_id}.json")
    local_tools._safe_file(root, path)
    if not path.is_file() or path.stat().st_size > 64 * 1024 or digest(path) != value.get("invocation_sha256"):
        raise ValueError("Normal-recall invocation evidence is missing or changed")
    receipt = json.loads(path.read_text())
    if not isinstance(receipt, dict) or receipt.get("schema_version") != 1 or receipt.get("invocation_id") != invocation_id:
        raise ValueError("Normal-recall invocation identity does not match")
    return receipt


def _valid_invocation(root, value, *, session_id, call, location, output_time,
                      binding, activation_hash, release_hash):
    try:
        from flowmory.user_scope import ensure_user_scope

        receipt = _invocation_receipt(root, value)
        used = local_tools._state_file(root, Path("state/native-recall-used") / f"{receipt['invocation_id']}.json")
        # Native timestamps have millisecond precision; issuance retains microseconds.
        tolerance = timedelta(milliseconds=1)
        return (not used.exists() and not used.is_symlink()
            and receipt.get("data_root") == str(root)
            and receipt.get("owner_id") == ensure_user_scope(root, create=False)
            and all(receipt.get(key) == value.get(key) for key in
                    ("restore_job_id", "source_project_id", "release_id"))
            and receipt.get("session_id") == session_id
            and receipt.get("project_path") == binding["target_path"]
            and receipt.get("binding_plan_hash") == binding["plan_hash"]
            and receipt.get("activation_receipt_sha256") == activation_hash
            and receipt.get("release_sha256") == release_hash
            and receipt.get("native_call_id") == call["call_id"]
            and receipt.get("native_call_sha256") == location["sha256"]
            and _instant(call["_timestamp"]) - tolerance <= _instant(receipt["created_at"]) <= _instant(output_time) + tolerance
            and receipt.get("response_sha256") == _response_hash(value["recall"]))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def _valid_consumed_invocation(root, record):
    receipt = _invocation_receipt(root, {"invocation_id": record["recall_invocation_id"],
        "invocation_sha256": record["recall_invocation_sha256"]})
    used = local_tools._state_file(root, Path("state/native-recall-used") / f"{receipt['invocation_id']}.json")
    local_tools._safe_file(root, used)
    return (used.is_file() and used.stat().st_size <= 1024
        and json.loads(used.read_text()) == {"proof_id": record["proof_id"]}
        and all(receipt.get(key) == record.get(key) for key in
                ("data_root", "restore_job_id", "source_project_id", "release_id", "session_id",
                 "project_path", "binding_plan_hash", "activation_receipt_sha256", "release_sha256")))


def _marker_facts(recalled: dict, marker: str, source_project_id: str) -> set[str]:
    if (not isinstance(recalled, dict) or recalled.get("project_id") != source_project_id
            or recalled.get("scope") != "project"):
        return set()
    packet = recalled.get("packet") or {}
    if not isinstance(packet, dict):
        return set()
    evidence = packet.get("evidence") or []
    if not isinstance(evidence, list):
        return set()
    return {item["fact_id"] for item in evidence if isinstance(item, dict)
            and isinstance(item.get("fact_id"), str)
            and item.get("project_id") == source_project_id
            and marker in str(item.get("statement") or "")}


@runtime_locked
def verify_restored_host(root: Path, *, restore_job_id: str, tool_id: str,
                         session_id: str, marker: str) -> dict:
    """Verify explicit restored-context use; task correctness needs its own controller.

    Native logs are trusted only as this local host's execution records. This is
    neither a remote attestation nor proof that an arbitrary task was correct.
    """
    if tool_id != "codex" or not isinstance(marker, str) or not 1 <= len(marker) <= 256:
        raise ValueError("Codex and a bounded readback marker are required")
    root = root.resolve()
    # The gateway holds the activation guard; standalone callers must do so too.
    receipt_path, activation = local_tools._restore_binding_receipt(root, restore_job_id)
    binding = local_tools.validated_restored_binding(root, tool_id, restore_job_id)
    source = binding["source_project_id"]
    project = Path(binding["target_path"]).resolve()
    release_path = root / RELEASE_PATH
    local_tools._safe_file(root, release_path)
    release = json.loads(release_path.read_text())
    release_id = release["release_id"]
    release_content = root / release["path"]
    local_tools._safe_file(root, release_content)
    if not isinstance(release_id, str) or not release_id:
        raise ValueError("Current published release is required")
    from flowmory import memory_api
    recalled = memory_api.recall(root, marker, project_path=str(project))
    current_facts = _marker_facts(recalled, marker, source)
    if not current_facts:
        raise ValueError("Normal restored-project recall has no matching marker evidence")
    home, log = _native_session(session_id)
    rows = _native_rows(log)
    meta, meta_location = _native_identity(rows, session_id, project, activation, binding)
    identity = meta["payload"]
    calls = {}
    selected = [meta_location]
    recalled_at = None
    execution = None
    matched_facts = set()
    invocation_evidence = None
    for index, (row, location) in enumerate(rows):
        payload = row.get("payload") or {}
        if not isinstance(payload, dict):
            continue
        kind = payload.get("type")
        if kind == "user_message" or kind == "message" and payload.get("role") == "user":
            if marker in json.dumps(payload, ensure_ascii=False):
                raise ValueError("The native human prompt must not supply the readback marker")
            selected.append(location)
        if row.get("type") != "response_item":
            continue
        if kind in {"custom_tool_call", "function_call"}:
            call_id = payload.get("call_id")
            if not isinstance(call_id, str) or call_id in calls:
                raise ValueError("Ambiguous native tool call identity")
            calls[call_id] = ({**payload, "_timestamp": row["timestamp"]}, location, index)
        elif kind in {"custom_tool_call_output", "function_call_output"}:
            call = calls.get(payload.get("call_id"))
            if call is None:
                continue
            invocation, call_location, call_index = call
            name = str(invocation.get("name") or "").rsplit(".", 1)[-1]
            runner = name in {"exec_command", "exec", "js"}
            if not runner or not payload.get("output") or payload.get("is_error"):
                continue
            if _instant(row["timestamp"]) < _instant(meta["timestamp"]):
                raise ValueError("Native tool evidence predates its session")
            if recalled_at is not None and call_index > recalled_at:
                execution = {"call_id": payload["call_id"], "tool": name}
                selected.extend((call_location, location))
                break
            for value in _json_objects(payload["output"]):
                if (value.get("data_root") != str(root) or value.get("restore_job_id") != restore_job_id
                        or value.get("source_project_id") != source or value.get("release_id") != release_id):
                    continue
                native_recall = value.get("recall")
                if not isinstance(native_recall, dict) or native_recall.get("project_path") != str(project):
                    continue
                matched_facts = _marker_facts(native_recall, marker, source) & current_facts
                if matched_facts and _valid_invocation(root, value, session_id=session_id,
                        call=invocation, location=call_location, output_time=row["timestamp"],
                        binding=binding, activation_hash=digest(receipt_path), release_hash=digest(release_content)):
                    invocation_evidence = value
                    recalled_at = index
                    selected.extend((call_location, location))
                    break
    if recalled_at is None or execution is None:
        raise ValueError("Paired native normal-recall output and subsequent execution are required")
    record = {"schema_version": 1, "proof_id": uuid4().hex, "review_method": "native-restored-context-read",
              "verified_at": datetime.now().astimezone().isoformat(),
              "verified": True, "readback_verified": True, "native_callback_verified": False,
              "task_completed": False, "task_correctness_verified": False,
              "verification_scope": "explicit_native_readback_and_execution_observed",
              "data_root": str(root), "restore_job_id": restore_job_id,
              "backup_id": activation["backup_id"], "tool_id": tool_id,
              "source_project_id": source, "project_path": str(project), "session_id": session_id,
              "marker": marker, "release_id": release_id, "release_sha256": digest(release_content),
              "activation_receipt_sha256": digest(receipt_path), "binding_plan_hash": binding["plan_hash"],
              "native_originator": identity["originator"], "native_source": identity["source"],
              "native_started_at": meta["timestamp"],
              "native_log": str(log.relative_to(home)), "native_rows": selected,
              "recall_fact_ids": sorted(matched_facts), "execution": execution,
              "recall_invocation_id": invocation_evidence["invocation_id"],
              "recall_invocation_sha256": invocation_evidence["invocation_sha256"]}
    proof = local_tools._state_file(root, Path("state/native-review") / f"{restore_job_id}-{tool_id}-{session_id}-{record['proof_id']}.json")
    local_tools._write_json(proof, record)
    used = local_tools._state_file(root, Path("state/native-recall-used") / f"{record['recall_invocation_id']}.json")
    local_tools._write_json(used, {"proof_id": record["proof_id"]})
    return {**record, "evidence_path": str(proof.relative_to(root)), "evidence_sha256": digest(proof)}


@runtime_locked
def valid_restored_host_record(root: Path, record: dict, *, current: bool = True) -> bool:
    """Verify stored selected rows; later native log appends preserve historical proof."""
    try:
        root = root.resolve()
        if (record.get("data_root") != str(root) or record.get("review_method") != "native-restored-context-read"
                or not valid_evidence(root, record) or not _valid_consumed_invocation(root, record)):
            return False
        _, log = _native_session(record["session_id"], bounded=False)
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()
        if str(log.relative_to(home)) != record["native_log"]:
            return False
        with log.open("rb") as stream:
            for selected in record["native_rows"]:
                size, offset = selected["bytes"], selected["offset"]
                if (not isinstance(size, int) or not 0 < size <= _NATIVE_LINE_LIMIT
                        or not isinstance(offset, int) or offset < 0 or offset + size > _NATIVE_LOG_LIMIT):
                    return False
                stream.seek(offset)
                if hashlib.sha256(stream.read(size)).hexdigest() != selected["sha256"]:
                    return False
        receipt_path, _ = local_tools._restore_binding_receipt(root, record["restore_job_id"])
        if digest(receipt_path) != record["activation_receipt_sha256"]:
            return False
        if current:
            from flowmory import memory_api
            binding = local_tools.validated_restored_binding(root, record["tool_id"], record["restore_job_id"])
            release = json.loads((root / RELEASE_PATH).read_text())
            content = root / release["path"]
            local_tools._safe_file(root, content)
            return (binding["plan_hash"] == record["binding_plan_hash"]
                    and binding["source_project_id"] == record["source_project_id"]
                    and str(Path(binding["target_path"]).resolve()) == record["project_path"]
                    and release["release_id"] == record["release_id"]
                    and digest(content) == record["release_sha256"]
                    and bool(_marker_facts(memory_api.recall(root, record["marker"],
                        project_path=record["project_path"]), record["marker"], record["source_project_id"])
                        & set(record["recall_fact_ids"])))
        return True
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


@runtime_locked
def restore_trace_evidence(root: Path, restore_job_id: str) -> dict:
    """Recompute current validity; keep valid past publications visibly historical."""
    root = root.resolve()
    directory = local_tools._state_file(root, Path("state/native-review"))
    current = None
    history = []
    for path in sorted(directory.glob(f"{restore_job_id}-codex-*.json")):
        try:
            local_tools._safe_file(root, path)
            if not path.is_file() or path.stat().st_size > 128 * 1024:
                continue
            record = json.loads(path.read_text())
            record.update(evidence_path=str(path.relative_to(root)), evidence_sha256=digest(path))
            if record.get("restore_job_id") != restore_job_id or not valid_restored_host_record(root, record, current=False):
                continue
            if valid_restored_host_record(root, record):
                current = record
            else:
                history.append(record)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return {"verified": current is not None, "evidence": current, "history": history}
