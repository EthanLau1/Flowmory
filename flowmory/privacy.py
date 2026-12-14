"""Privacy filter for incoming work events.

Default-on rules:

* Path redaction: any ``project_path`` or ``files_touched`` entry that
  matches sensitive directory patterns is replaced with the path's
  basename + ``<REDACTED:path>``.
* Secret redaction: regex-based replacement for known secret patterns
  (``api_key=...``, ``sk-...``, AWS access key IDs, JWTs).
* Truncation: any standalone string field (``task``, ``decisions`` etc.)
  larger than :data:`flowmory.events.MAX_TEXT_BYTES` is truncated and
  flagged ``truncated=true``.

Design notes:

* The filter is purely deterministic. No external calls. No LLM.
* Rules live in :mod:`flowmory.privacy_rules` so users can edit them without
  touching this module. This module loads and applies them.
"""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
import json
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from flowmory.events import truncate_event_text


DEFAULT_PRIVACY_RULES_PATH = Path("privacy_rules.toml")


@dataclass(frozen=True)
class PrivacyIssue:
    field: str
    reason: str
    redacted: bool

    def render(self) -> str:
        return f"{self.field}: {self.reason} (redacted={self.redacted})"


@dataclass(frozen=True)
class PrivacyReport:
    event: dict[str, Any]
    issues: tuple[PrivacyIssue, ...]
    blocked: bool

    @property
    def ok(self) -> bool:
        return not self.issues


# --- Path redaction ---------------------------------------------------------

DEFAULT_PATH_BLOCK_PATTERNS: tuple[str, ...] = (
    r"(^|/)(\.env|\.env\.[^/]+)$",
    r"(^|/)credentials(/|$)",
    r"(^|/)secrets?(/|$)",
    r"(^|/)tokens?(/|$)",
    r"(^|/)\.ssh(/|$)",
    r"(^|/)(\.aws|\.gcp|\.kube)(/|$)",
)

DEFAULT_PATH_BLOCK_NAMES: tuple[str, ...] = (
    "credentials",
    "credentials.json",
    ".env",
    ".envrc",
    "secret",
    "secrets",
    "id_rsa",
    "id_ed25519",
)

# --- Secret redaction -------------------------------------------------------

# Match "name=value" or "name: value" patterns with a recognizable identifier.
_SECRET_KV_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])((?:[A-Za-z0-9_-]*?(?:"
    r"api[_-]?key|apikey|api[_-]?token|access[_-]?token|auth[_-]?token|token|bearer|"
    r"client[_-]?secret|secret|password|passwd|pwd|"
    r"private[_-]?key|cookie|session[_-]?id|refresh[_-]?token"
    r")[A-Za-z0-9_-]*"
    r"))['\"]?\s*[:=]\s*['\"]?([A-Za-z0-9_\-\.\+/=]{6,})['\"]?"
)

# Adapted from LLM-WorkMem; Copyright (c) 2026 Xuan Guo, MIT (see LICENSE).
# Credential alphabets are ASCII. Unicode word boundaries miss keys touching
# Chinese prose, a common shape in local conversations.
_OPENAI_SK_RE = re.compile(
    r"(?<![A-Za-z0-9_])sk-[A-Za-z0-9][A-Za-z0-9._-]{18,}[A-Za-z0-9_-](?![A-Za-z0-9_])"
)
_AWS_AKID_RE = re.compile(r"(?<![A-Za-z0-9_])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9_])")
_GITHUB_PAT_RE = re.compile(r"(?<![A-Za-z0-9_])ghp_[A-Za-z0-9]{30,}(?![A-Za-z0-9_])")
_SLACK_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])xox[abpr]-[A-Za-z0-9-]{10,}(?![A-Za-z0-9_])")
_JWT_RE = re.compile(
    r"(?<![A-Za-z0-9_])eyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+(?![A-Za-z0-9_])"
)
_GOOGLE_API_KEY_RE = re.compile(r"(?<![A-Za-z0-9_])AIza[A-Za-z0-9_-]{35,}(?![A-Za-z0-9_])")
_STRIPE_SECRET_RE = re.compile(
    r"(?<![A-Za-z0-9_])sk_(?:live|test)_[A-Za-z0-9]{16,}(?![A-Za-z0-9_])"
)
_STRIPE_RESTRICTED_RE = re.compile(
    r"(?<![A-Za-z0-9_])rk_(?:live|test)_[A-Za-z0-9]{16,}(?![A-Za-z0-9_])"
)
_HUGGINGFACE_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])hf_[A-Za-z0-9]{20,}(?![A-Za-z0-9_])")
_GITLAB_PAT_RE = re.compile(r"(?<![A-Za-z0-9_])glpat-[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_])")
_GITHUB_FINE_GRAINED_PAT_RE = re.compile(
    r"(?<![A-Za-z0-9_])github_pat_[A-Za-z0-9_]{22,}(?![A-Za-z0-9_])"
)
_SLACK_WEBHOOK_RE = re.compile(
    r"https://hooks\.slack(?:-gov)?\.com/services/"
    r"[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+"
)
_PRIVATE_KEY_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)

SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key_block", _PRIVATE_KEY_BLOCK_RE),
    ("openai_sk", _OPENAI_SK_RE),
    ("aws_access_key", _AWS_AKID_RE),
    ("github_pat", _GITHUB_PAT_RE),
    ("github_fine_grained_pat", _GITHUB_FINE_GRAINED_PAT_RE),
    ("slack_token", _SLACK_TOKEN_RE),
    ("slack_webhook", _SLACK_WEBHOOK_RE),
    ("google_api_key", _GOOGLE_API_KEY_RE),
    ("stripe_secret", _STRIPE_SECRET_RE),
    ("stripe_restricted", _STRIPE_RESTRICTED_RE),
    ("huggingface_token", _HUGGINGFACE_TOKEN_RE),
    ("gitlab_pat", _GITLAB_PAT_RE),
    ("jwt", _JWT_RE),
    ("secret_kv", _SECRET_KV_RE),
)

# Exact, case-sensitive prerequisites of these built-in regexes. Other
# patterns (including custom patterns with the same name) keep their full scan.
_SECRET_LITERAL_PREFIXES = {
    _OPENAI_SK_RE: ("sk-",),
    _AWS_AKID_RE: ("AKIA", "ASIA"),
    _GITHUB_PAT_RE: ("ghp_",),
    _GITHUB_FINE_GRAINED_PAT_RE: ("github_pat_",),
    _SLACK_TOKEN_RE: ("xox",),
    _GOOGLE_API_KEY_RE: ("AIza",),
    _STRIPE_SECRET_RE: ("sk_",),
    _STRIPE_RESTRICTED_RE: ("rk_",),
    _HUGGINGFACE_TOKEN_RE: ("hf_",),
    _GITLAB_PAT_RE: ("glpat-",),
    _JWT_RE: ("eyJ",),
}

REDACTED_TEXT = "<REDACTED>"


def _is_blocked_path(p: str, patterns: tuple[re.Pattern[str], ...]) -> bool:
    return any(pat.search(p) for pat in patterns)


def _compiled_path_patterns(rules: dict[str, Any]) -> tuple[re.Pattern[str], ...]:
    raw = list(DEFAULT_PATH_BLOCK_PATTERNS)
    extra = rules.get("path_block_patterns") or []
    if isinstance(extra, list):
        raw.extend(str(x) for x in extra)
    return tuple(re.compile(p) for p in raw)


def _path_block_names(rules: dict[str, Any]) -> frozenset[str]:
    extra = rules.get("path_block_names") or []
    names = set(DEFAULT_PATH_BLOCK_NAMES)
    if isinstance(extra, list):
        names.update(str(x) for x in extra)
    return frozenset(names)


def load_privacy_rules(rules_path: Path | None = None) -> dict[str, Any]:
    """Load actual TOML; malformed rules fail visibly instead of disabling them."""
    path = rules_path or DEFAULT_PRIVACY_RULES_PATH
    if not path.is_file():
        return {}
    try:
        with path.open("rb") as handle:
            return tomllib.load(handle)
    except OSError:
        return {}


def redact_text(text: str) -> tuple[str, tuple[str, ...]]:
    """Apply deterministic secret patterns to text.

    This is used for both event fields and bounded source snapshots. Keep the
    replacement stable so downstream hashes and audit records remain useful.
    """

    applied: list[str] = []
    redacted = text
    for name, pattern in SECRET_PATTERNS:
        prefixes = _SECRET_LITERAL_PREFIXES.get(pattern) if isinstance(pattern, re.Pattern) else None
        if prefixes and not any(str.__contains__(redacted, prefix) for prefix in prefixes):
            continue
        if pattern.search(redacted):
            new = pattern.sub(REDACTED_TEXT, redacted)
            if new != redacted:
                applied.append(name)
            redacted = new
    return redacted, tuple(applied)


def redact_value(value: Any) -> Any:
    """Redact structured credentials without losing their field-name context.

    A credential field protects its complete value, including containers and
    opaque/non-ASCII passwords. Ordinary containers and scalar types survive.
    ``session_ids`` denotes the published lineage list, not an auth session.
    """
    if isinstance(value, str):
        return redact_text(value)[0]
    if isinstance(value, tuple):
        return tuple(redact_value(item) for item in value)
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    if isinstance(value, Mapping):
        result = {}
        for key, item in value.items():
            key = str(key)
            safe_key = key if not redact_text(key)[1] else (
                "safe-key-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
            )
            # Probe the key with one fixed ASCII value, independently of the
            # real value's alphabet, length or shape. Protect the whole subtree
            # so nested leaves cannot escape their credential field context.
            credential_key = key != "session_ids" and _SECRET_KV_RE.fullmatch(
                key + "=SYNTHETIC123456789"
            ) is not None
            result[safe_key] = (
                REDACTED_TEXT if credential_key and item not in (None, "", [], {}, ())
                else redact_value(item)
            )
        return result
    return value


def _source_scan_text(source: dict[str, Any], session_id: Any) -> str:
    """Keep host conversation identity distinct from authentication secrets."""
    proof = source.get("host_proof")
    if not isinstance(proof, dict):
        return json.dumps(source, ensure_ascii=False, default=str)
    scan_proof = dict(proof)
    identity = proof.get("session_id")
    if (
        isinstance(identity, str)
        and identity == session_id
        and proof.get("integration")
        and proof.get("event")
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}", identity)
    ):
        # Scan the value for actual credential formats, but not the misleading
        # authentication-style key name. The original event remains untouched.
        scan_proof.pop("session_id")
        scan_proof["conversation_identity"] = identity
    scan_source = {**source, "host_proof": scan_proof}
    return json.dumps(scan_source, ensure_ascii=False, default=str)


def sanitize_event(
    payload: dict[str, Any],
    *,
    rules: dict[str, Any] | None = None,
    preserve_text: bool = False,
) -> tuple[dict[str, Any], tuple[PrivacyIssue, ...], bool]:
    """Return a sanitized copy of the event plus a list of issues.

    The original payload is not mutated. A blocked event still returns a
    dict (with redactions applied) so the caller can persist it under
    ``raw/events/rejected/`` with full context.
    """

    rules = rules if rules is not None else load_privacy_rules()
    compiled_paths = _compiled_path_patterns(rules)
    block_names = _path_block_names(rules)

    issues: list[PrivacyIssue] = []
    out = dict(payload)
    blocked = False

    project_path = str(out.get("project_path") or "")
    if project_path and (
        Path(project_path).name in block_names
        or _is_blocked_path(project_path, compiled_paths)
    ):
        out["project_path"] = "<REDACTED:path>"
        issues.append(
            PrivacyIssue("$.project_path", "blocked by path rule", redacted=True)
        )
        blocked = True

    files = out.get("files_touched")
    if isinstance(files, list):
        new_files: list[str] = []
        any_redacted = False
        for entry in files:
            if (
                isinstance(entry, str)
                and (
                    Path(entry).name in block_names
                    or _is_blocked_path(entry, compiled_paths)
                )
            ):
                new_files.append("<REDACTED:path>")
                any_redacted = True
            else:
                new_files.append(entry)
        if any_redacted:
            out["files_touched"] = new_files
            issues.append(
                PrivacyIssue(
                    "$.files_touched", "blocked path(s) redacted", redacted=True
                )
            )
            blocked = True

    scan_targets = [
        ("$.task", out.get("task")),
        ("$.tool_version", out.get("tool_version")),
    ]
    for key in (
        "decisions",
        "changes",
        "verification",
        "open_questions",
        "risks",
        "steps",
        "tags",
    ):
        scan_targets.append((f"$.{key}", out.get(key)))
    for json_key in ("$.source",):
        value = out.get("source")
        if isinstance(value, dict):
            scan_source = json.loads(_source_scan_text(value, out.get("session_id")))
            if redact_value(scan_source) != scan_source:
                out["source"] = {"redacted": REDACTED_TEXT}
                issues.append(PrivacyIssue(json_key, "redacted: source credentials", redacted=True))
                blocked = True

    for json_field, value in scan_targets:
        if isinstance(value, str):
            new_value, applied = redact_text(value)
            if applied:
                if json_field == "$.task":
                    out["task"] = new_value
                elif json_field == "$.tool_version":
                    out["tool_version"] = new_value
                issues.append(
                    PrivacyIssue(
                        json_field,
                        f"redacted: {','.join(applied)}",
                        redacted=True,
                    )
                )
                blocked = True
        elif isinstance(value, list):
            new_list: list[str] = []
            any_redacted = False
            applied_here: list[str] = []
            for entry in value:
                if not isinstance(entry, str):
                    new_list.append(entry)
                    continue
                new_entry, kinds = redact_text(entry)
                if kinds:
                    applied_here.extend(kinds)
                    new_list.append(new_entry)
                    any_redacted = True
                else:
                    new_list.append(entry)
            if any_redacted:
                json_list_key = json_field.lstrip("$.")
                if json_list_key in out:
                    out[json_list_key] = new_list
                issues.append(
                    PrivacyIssue(
                        json_field,
                        f"redacted: {','.join(set(applied_here))}",
                        redacted=True,
                    )
                )
                blocked = True

    for key in (
        "task",
        "decisions",
        "changes",
        "verification",
        "open_questions",
        "tags",
        "files_touched",
    ):
        if key not in out or preserve_text:
            continue
        value = out[key]
        if isinstance(value, str):
            new_value, truncated = truncate_event_text(value)
            if truncated:
                out[key] = new_value
                issues.append(
                    PrivacyIssue(
                        f"$.{key}",
                        "truncated (text exceeded limit)",
                        redacted=True,
                    )
                )
        elif isinstance(value, list):
            new_list = []
            any_truncated = False
            for entry in value:
                if isinstance(entry, str):
                    new_entry, truncated = truncate_event_text(entry)
                    if truncated:
                        any_truncated = True
                    new_list.append(new_entry)
                else:
                    new_list.append(entry)
            if any_truncated:
                out[key] = new_list
                issues.append(
                    PrivacyIssue(f"$.{key}", "truncated one or more strings", redacted=True)
                )

    if blocked:
        out["privacy"] = "redacted"
    elif out.get("privacy") == "raw":
        out["privacy"] = "sanitized"

    return out, tuple(issues), blocked


__all__ = [
    "DEFAULT_PATH_BLOCK_NAMES",
    "DEFAULT_PATH_BLOCK_PATTERNS",
    "DEFAULT_PRIVACY_RULES_PATH",
    "PrivacyIssue",
    "PrivacyReport",
    "REDACTED_TEXT",
    "SECRET_PATTERNS",
    "load_privacy_rules",
    "redact_text",
    "redact_value",
    "sanitize_event",
]
