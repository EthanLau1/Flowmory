"""Bounded text delivery. No dependency on publication, collection or host adapters."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_TOKEN_BUDGET = 4096
HEADER = '# Flowmory Context\nAuxiliary evidence; native instructions remain authoritative.\n'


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
