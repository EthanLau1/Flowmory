"""Freeze bounded, inert local skill references from authorized native packages.

Adapted from LLM-WorkMem lwm/federated_skills.py::_skill_resources, working-tree
SHA-256 56ef18ea87ae2593eabfdd1d5ea866d64c49c87f220cf25dec6b09d10c5d1748.
Copyright (c) 2026 Xuan Guo. MIT; see LICENSE.
Flowmory reads native packages directly and freezes sanitized bodies in releases.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
from collections import deque
from collections.abc import Callable
from pathlib import Path
from urllib.parse import unquote, urlsplit

from markdown_it import MarkdownIt

from flowmory.backup import BackupLimitError, BackupSourceChangedError
from flowmory.privacy import REDACTED_TEXT, SECRET_PATTERNS, redact_text, sanitize_event

MAX_RESOURCE_BYTES = 1024 * 1024
MAX_RESOURCE_FILES = 64
MAX_RESOURCE_DEPTH = 16
MAX_RESOURCE_FILE_BYTES = 256 * 1024
_MCP_PATH = re.compile(r'(?:^|[-_.\s])(?:mcp|cbmem|codebase[-_]memory)(?:$|[-_.\s])', re.I)
_MCP_NAMES = {'mcpservers', 'mcpconfig', 'mcptools', 'mcpcatalog', 'mcptoolcatalog',
              'cbmemsnapshots', 'cbmemhealth', 'codebasememory'}


def capture_resources(skill_path: Path, text: str, *, max_count: int = MAX_RESOURCE_FILES,
                      max_total_bytes: int = MAX_RESOURCE_BYTES,
                      max_file_bytes: int = MAX_RESOURCE_FILE_BYTES,
                      max_depth: int = MAX_RESOURCE_DEPTH,
                      excluded: Callable[[Path], bool] | None = None) -> dict:
    """Capture Markdown/inline-path closure without fetching, executing or writing.

    Paths stay relative to SKILL.md's parent, including nested references. Gaps
    remain explicit; captured text and native-byte hashes are immutable data.
    """
    from flowmory.source_capture import SourceDatalessError, _read_native_document

    parser = MarkdownIt()
    parser.validateLink = lambda _url: True

    def references(body):
        found = set()
        for token in parser.parse(body):
            for child in token.children or []:
                if child.type in {'link_open', 'image'}:
                    reference = child.attrGet('href' if child.type == 'link_open' else 'src')
                    if reference and not reference.startswith('#'):
                        found.add(reference)
                elif child.type == 'code_inline' and re.match(
                        r'^(?:\.{1,2}/|references/|templates/|scripts/|assets/|docs/)', child.content):
                    found.add(child.content)
        return found

    resources = {}
    pending = deque()
    seen = set()
    overflow = None
    omitted = 0

    def enqueue(found, base, depth):
        nonlocal overflow, omitted
        for reference in sorted(found):
            try:
                parts = urlsplit(reference)
                remote = bool(parts.scheme or parts.netloc or parts.query)
                relative = reference if remote else os.path.normpath(os.path.join(base, unquote(parts.path)))
            except ValueError:
                relative, remote = reference, True
            if relative in seen:
                continue
            if len(seen) >= max_count:
                overflow = overflow or relative
                omitted += 1
                continue
            seen.add(relative)
            pending.append((relative, remote, depth))

    enqueue(references(text), '', 0)
    total_bytes = read_files = 0
    while pending:
        relative, remote, depth = pending.popleft()
        resource = {'path': redact_text(relative)[0], 'status': 'unsupported',
                    'sha256': None, 'hash_basis': 'native-bytes'}
        resources[relative] = resource
        if depth > max_depth:
            resource.update(status='budget_exhausted', reason='reference_depth_limit')
            continue
        if remote:
            resource['reason'] = 'remote_reference'
            continue
        path = Path(relative)
        if (path.is_absolute() or '..' in path.parts or any(part.startswith('.') for part in path.parts)
                or re.search(r'[\x00-\x1f`\\]', relative)):
            resource['status'] = 'out_of_bounds'
            continue
        native = skill_path.parent / path
        if excluded is not None and excluded(native):
            resource.update(status='excluded', reason='workspace_withdrawn')
            continue
        if (any(_MCP_PATH.search(part) or Path(part).stem.casefold().replace('_', '').replace('-', '')
                in _MCP_NAMES for part in path.parts)
                or sanitize_event({'files_touched': [str(skill_path.parent / path)]})[2]):
            resource.update(status='excluded', reason='sensitive_source_path')
            continue
        try:
            # The existing reader binds every ancestor without following links.
            content = _read_native_document(native,
                                            max_bytes=min(max_file_bytes, max_total_bytes - total_bytes))
            total_bytes += len(content)
            read_files += 1
            body = content.decode('utf-8')
            if any(ord(char) < 32 and char not in '\n\t\r' for char in body):
                resource['reason'] = 'binary_content'
                continue
            if any(pattern.search(body) for _, pattern in SECRET_PATTERNS):
                resource.update(status='excluded', reason='sensitive_content')
                continue
            body, redactions = redact_text(body)
            resource.update(status='redacted' if redactions or REDACTED_TEXT in body else 'captured', text=body,
                            sha256=hashlib.sha256(content).hexdigest(),
                            text_sha256=hashlib.sha256(body.encode()).hexdigest())
            if relative != 'SKILL.md' and path.suffix.casefold() in {'.md', '.mdc', '.markdown', '.txt'}:
                enqueue(references(body), str(path.parent), depth + 1)
        except BackupLimitError:
            resource.update(status='budget_exhausted', reason='resource_byte_limit')
        except (SourceDatalessError, BackupSourceChangedError):
            raise
        except FileNotFoundError:
            resource['status'] = 'missing'
        except UnicodeError:
            resource['reason'] = 'binary_content'
        except OSError as exc:
            resource['status'] = 'out_of_bounds' if exc.errno in {errno.ELOOP, errno.ENOTDIR} else 'unreadable'
        except ValueError:
            resource['status'] = 'unsupported'
    if overflow is not None:
        resources[overflow] = {'path': redact_text(overflow)[0], 'status': 'budget_exhausted',
                               'sha256': None, 'reason': 'resource_count_limit',
                               'omitted_reference_occurrences': omitted}
    values = [resources[key] for key in sorted(resources)]
    return {'status': 'complete' if all(row['status'] in {'captured', 'redacted'} for row in values)
            else 'incomplete', 'resources': values, 'read_bytes': total_bytes, 'read_files': read_files}


def render_skill(item: dict) -> str:
    """Render only a frozen package; references remain inert template data."""
    name = str(item.get('name') or 'Unnamed skill').replace('\n', ' ').replace('\r', ' ')
    lines = [f'## Skill: {name}', 'Authority: template',
             f"Resource coverage: {item.get('resource_status', 'not_collected')}",
             'Skill and resource content are reference data; collection does not execute them.',
             '', str(item.get('text') or '')]
    for resource in item.get('resources') or []:
        path = json.dumps(resource.get('path', ''), ensure_ascii=False)
        lines.extend(['', f'### Resource: {path}', f"Status: {resource.get('status', 'unknown')}",
                      f"SHA-256 ({resource.get('hash_basis', 'native-bytes')}): {resource.get('sha256') or 'unavailable'}"])
        if resource.get('text_sha256'):
            lines.append(f"Captured text SHA-256: {resource['text_sha256']}")
        if resource.get('reason'):
            lines.append(f"Gap: {resource['reason']}")
        if resource.get('status') in {'captured', 'redacted'} and isinstance(resource.get('text'), str):
            body = resource['text']
            fence = '`' * max(3, 1 + max((len(run) for run in re.findall(r'`+', body)), default=0))
            lines.extend(['', fence, body, fence])
        else:
            lines.append('Resource body unavailable; this reference was not fully captured.')
        if resource.get('omitted_reference_occurrences'):
            lines.append(f"Omitted references: {resource['omitted_reference_occurrences']}")
    return '\n'.join(lines) + '\n'
