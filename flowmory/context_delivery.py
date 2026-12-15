"""Bounded, acknowledged delivery of the single committed product authority.

UTF-8 bytes conservatively budget byte-level tokenizer output. This is not an
exact provider token count or a billing claim. Only ``markdown`` enters prompts;
the structured manifest is host bookkeeping, not additional model context.
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from flowmory import project_id
from flowmory.runtime_lock import runtime_read_locked

DEFAULT_TOKEN_BUDGET = 4096
HEADER = '# Flowmory Context\nAuxiliary evidence; native instructions remain authoritative.\n'


@dataclass(frozen=True)
class ContextReport:
    tool: str
    project_path: str | None
    project_id: str | None
    markdown: str
    data: dict[str, Any]

    @property
    def ok(self) -> bool:
        return self.data.get('delivery', {}).get('status') != 'blocked' and bool(self.markdown.strip())


def _resolve_id_for_context(root: Path, project_path: str) -> str:
    """Resolve the project id for context rendering.

    A human-approved restore mapping is authoritative. Otherwise prefer the
    cached id set during ingest; unseen paths use the git/local/adhoc resolver.
    """

    return project_id.resolve_bound_project(root, project_path).project_id


def _discover_project_path(root: Path) -> str | None:
    """Use cwd only when the hub already knows that path as a project."""

    current = Path.cwd().resolve()
    cache = project_id.load_project_map(root)
    if project_id.approved_project_for_path(root, current) or str(current) in cache:
        return str(current)
    if (any(str(parent) in cache for parent in current.parents)
            and str(project_id.resolve_project_root(current)) in cache):
        return str(current)
    return None


def budget_for(root: Path, override: int | None = None) -> int:
    value = override
    if value is None:
        policy = root / 'state/context-policy.json'
        value = DEFAULT_TOKEN_BUDGET
        if policy.exists():
            try:
                if policy.is_symlink():
                    raise ValueError('policy must be a regular local file')
                with policy.open('rb') as handle:
                    raw = handle.read(4097)
                if len(raw) > 4096:
                    raise ValueError('policy too large')
                value = json.loads(raw)['token_budget']
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise ValueError('Invalid context token budget policy') from exc
    if type(value) is not int or not 256 <= value <= 32768:
        raise ValueError('token_budget must be an integer between 256 and 32768')
    return value


def token_cost(text: str) -> int:
    return len(text.encode('utf-8'))


def _hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class Block:
    id: str
    text: str
    protected: bool = False

    @property
    def digest(self) -> str:
        return _hash(self.text)


def _render(blocks: list[Block], removed: list[str] | None = None) -> str:
    if not blocks and not removed:
        return ''
    text = HEADER
    if removed:
        text += 'Remove from retained context (including budget evictions): ' + ', '.join(removed) + '\n'
    return text + ''.join(f'\n## {b.id}\n{b.text}\n' for b in blocks)


def plan_delivery(blocks: list[Block], *, scope: str, budget: int = DEFAULT_TOKEN_BUDGET,
                  acknowledged: dict | None = None, delivery_overhead: int = 0) -> dict[str, Any]:
    if type(budget) is not int or not 256 <= budget <= 32768:
        raise ValueError('token_budget must be an integer between 256 and 32768')
    if len({b.id for b in blocks}) != len(blocks):
        raise ValueError('duplicate context block identity')
    if type(delivery_overhead) is not int or not 0 <= delivery_overhead <= 4096:
        raise ValueError('delivery_overhead must be an integer between 0 and 4096')
    # Never suppress content on a send-only server receipt. The caller must
    # explicitly acknowledge retained state in this exact context boundary.
    previous = {}
    if isinstance(acknowledged, dict) and acknowledged.get('scope') == scope:
        candidate = acknowledged.get('blocks')
        if isinstance(candidate, dict) and len(candidate) <= 1024:
            previous = {k: v for k, v in candidate.items()
                        if isinstance(k, str) and len(k) <= 160 and isinstance(v, str) and len(v) == 64}
    selected = [b for b in blocks if b.protected]
    required = token_cost(_render(selected)) + delivery_overhead
    base = {'estimator': 'utf8_bytes_upper_bound', 'token_budget': budget,
            'required_tokens': required, 'snapshot_tokens': 0}
    if required > budget:
        return {**base, 'status': 'blocked', 'reason': 'important_rules_exceed_token_budget',
                'markdown': '', 'state': None, 'removed': [], 'omitted': [], 'updates': []}
    omitted = []
    for block in blocks:
        if block.protected:
            continue
        if token_cost(_render([*selected, block])) + delivery_overhead <= budget:
            selected.append(block)
        else:
            omitted.append(block.id)
    hashes = {b.id: b.digest for b in selected}
    removed = sorted(set(previous) - set(hashes))
    updates = [b for b in selected if previous.get(b.id) != b.digest]
    markdown = _render(updates, removed)
    mode = 'delta' if previous else 'replace'
    if token_cost(markdown) + delivery_overhead > budget:
        # A huge removal list must not defeat the budget. Replace the bounded
        # snapshot atomically rather than silently omit withdrawal notices.
        markdown = _render(selected)
        mode, updates = 'replace', selected
    return {**base, 'status': 'ok', 'mode': mode, 'markdown': markdown,
            'header': HEADER,
            'snapshot_tokens': token_cost(_render(selected)) + delivery_overhead,
            'sent_tokens': token_cost(markdown) + (delivery_overhead if markdown else 0),
            'state': {'scope': scope, 'blocks': hashes, 'memory_version': _hash(hashes)},
            'removed': removed, 'omitted': omitted,
            'evicted': sorted(set(removed).intersection(omitted)),
            'updates': [{'id': b.id, 'text': b.text, 'sha256': b.digest, 'protected': b.protected} for b in updates]}



def relocation_brief(project_id: str, path: str) -> bytes:
    """The exact placeholder produced by an approved restoration mapping."""
    return (
        f"---\nproject_id: {project_id}\ncwd: {path}\n"
        f"release_id: initial\nstatus: active\nbudget_bytes: 4096\n---\n"
        f"# Flowmory Brief — {project_id}\n"
        "> 恢复重定位已就绪；后台采集发布后将自动更新同版简报。\n"
    ).encode('utf-8')


def startup_brief(root: Path, project_path: str, task_id: str | None = None, *,
                  task_prompt: str | None = None, raise_on_unavailable: bool = False) -> str:
    """Build the host packet under its caller's bounded runtime read lock."""
    from flowmory import collection, memory_federation as federation
    from flowmory.backup import _read_snapshot_file
    from flowmory.dual_docs import product_release_time, task_brief_terms
    from flowmory.unified_products import PublicationUnavailable, scoped_publication

    def unavailable(reason: str) -> str:
        if raise_on_unavailable:
            raise PublicationUnavailable('unavailable', reason)
        return ''

    cwd = Path(project_path)
    if not cwd.is_absolute() or not cwd.is_dir():
        return unavailable('workspace_unavailable')
    if task_id is not None and (not isinstance(task_id, str) or not collection.IDENTIFIER.fullmatch(task_id)):
        return unavailable('invalid_input')
    cwd = cwd.resolve(strict=True)
    approved = project_id.active_workspace_bindings(root)
    bindings = project_id.load_project_map(root)
    for directory in (cwd, *cwd.parents):
        key = str(directory)
        if key in approved or key in bindings:
            pid = approved.get(key)
            if not pid or bindings.get(key) != pid or not collection.IDENTIFIER.fullmatch(pid):
                return unavailable('workspace_unavailable')
            break
        if os.path.lexists(directory / '.git'):
            return unavailable('workspace_unavailable')
    else:
        return unavailable('workspace_unavailable')

    try:
        snapshot = scoped_publication(root, project_id=pid, project_path=key, task_id=task_id)
    except PublicationUnavailable:
        if raise_on_unavailable:
            raise
        return ''
    payload = snapshot.payload
    release = snapshot.release_id
    alias = federation.READ_BRIEFS_DIR / f'{pid}.md'
    digest = payload.get('view_hashes', {}).get(alias.as_posix())
    if not release or not digest or not payload.get('owner_id'):
        return unavailable('brief_invalid')
    raw = _read_snapshot_file(root / alias, max_bytes=federation.BRIEF_MAX_BYTES)
    if hashlib.sha256(raw).hexdigest() != digest:
        return unavailable('brief_invalid')
    # A committed blocked or legacy alias cannot authorize delivery. Bind the
    # renderer's front matter to the same approved directory and release.
    committed_paths = [directory for directory, identity in approved.items()
                       if identity == pid and bindings.get(directory) == pid]
    identities = (f'---\nproject_id: {pid}\ncwd: {directory}\nrelease_id: {release}\nstatus: active\n'
                  for directory in committed_paths)
    if not any(raw.startswith(identity.encode()) for identity in identities):
        if raw.startswith(f'---\nproject_id: {pid}\nrelease_id: {release}\nstatus: blocked\n'.encode()):
            raise ValueError('important_rules_exceed_token_budget')
        return unavailable('brief_invalid')
    # The cached alias can predate a live withdrawal. Reuse its renderer with
    # the current admission check, all from this one locked release.
    claims = snapshot.claims
    tasks = [item for item in snapshot.items if item['scope'] == 'task'
             and item['category'] in {'workflow', 'memory'}]
    task_terms = None
    if task_prompt is not None:
        task_terms = payload.get('task_terms')
        if task_terms is None:  # Retained releases created before the task projection.
            task_terms = task_brief_terms(claims, tasks)
        if not isinstance(task_terms, dict):
            return unavailable('brief_invalid')
    active, text = federation._project_brief(
        pid, key, [{**c, 'scope': 'project'} if c.get('scope') == 'task'
                   and task_id and c.get('task_id') == task_id else c for c in claims],
        release, task_items=tasks, task_prompt=task_prompt, task_terms=task_terms,
        central_text=snapshot.central_text,
        budget=min(federation.BRIEF_MAX_BYTES, budget_for(root)),
        product_time=product_release_time(payload),
    )
    if not active:
        raise ValueError('important_rules_exceed_token_budget')
    from flowmory.decision_store import assert_current
    assert_current(root, payload)
    return text


@runtime_read_locked
def build(root: Path, *, tool: str, project_path: str | None, session_id: str | None = None,
          context_epoch: str = 'initial', layer: str = 'project', question: str | None = None,
          token_budget: int | None = None, acknowledged: dict | None = None,
          limit: int = 6, delivery_overhead: int = 0, task_id: str | None = None) -> ContextReport:
    """Compatibility adapter over the single committed product authority.

    Legacy layers no longer compose wiki, handoff, raw evidence or native rules.
    Explicit source inspection belongs to its separate diagnostic APIs.
    """
    from flowmory import unified_products

    if layer not in {'rules', 'project', 'evidence'}:
        raise ValueError('layer must be rules, project or evidence')
    if layer == 'evidence' and (not isinstance(question, str) or not question.strip()):
        raise ValueError('evidence layer requires a question')
    from flowmory.harvest import canonical_data_root
    root = canonical_data_root(root)
    project_path = project_path or _discover_project_path(root)
    resolved = _resolve_id_for_context(root, project_path) if project_path else None
    workspace = None
    if project_path:
        target = Path(project_path).expanduser().resolve()
        bindings = unified_products._workspace_bindings(root)
        if project_id.approved_project_for_path(root, target) == resolved and target.is_dir():
            workspace = next((str(p) for p in (target, *target.parents) if bindings.get(str(p)) == resolved), None)
    # A cached ID cannot stand in for a *different* approved worktree.
    # Explicitly configured, unbound project sources remain readable.
    if (task_id and not workspace) or (project_path and not workspace and resolved in bindings.values()):
        result = {'status': 'blocked', 'reason': 'workspace_unavailable', 'markdown': '', 'state': None}
    else:
        result = unified_products.read(
            root, project_id=resolved, project_path=workspace, task_id=task_id,
            token_budget=token_budget, include_epochs=True,
            tool=tool, session_id=session_id, context_epoch=context_epoch,
            acknowledged=acknowledged, delivery_overhead=delivery_overhead,
        )
    warnings = [result['reason']] if result.get('status') == 'blocked' else []
    data = {'delivery': result, 'warnings': warnings, 'layer': layer,
            'rules_status': 'published' if result.get('release_id') else 'unavailable',
            'unified_memory': {'release_id': result.get('release_id')},
            'tool': tool, 'project_path': project_path, 'project_id': resolved,
            'scope': 'project' if resolved else 'global-only'}
    return ContextReport(tool, project_path, resolved, result['markdown'], data)
