"""Vault Markdown ticket parsing, atomic frontmatter updates, and prerequisite checks."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Mapping

from yggdrasil_os.kanban.models import TicketRecord, priority_rank

_BLOCKERS_HEADER = "## Background Blockers"
_SAFE_BARE_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_WIKILINK_RE = re.compile(r"\[\[([^\]]+)\]\]")


def scan_tickets(vault_root: Path) -> list[TicketRecord]:
    """Scan all Effort ticket markdown files under vault_root."""
    efforts_dir = vault_root / "second-brain" / "Efforts"
    if not efforts_dir.is_dir():
        return []
    records: list[TicketRecord] = []
    for ticket_path in sorted(efforts_dir.glob("*/Tickets/*.md")):
        parsed = try_parse_ticket(ticket_path)
        if parsed is not None and parsed.ticket_type == "ticket":
            records.append(parsed)
    return records


def try_parse_ticket(path: Path) -> TicketRecord | None:
    """Parse a ticket file, returning None if it lacks valid YAML frontmatter."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    split = _split_frontmatter(text)
    if split is None:
        return None
    fm_lines, body, _ = split
    fields = _parse_yaml_lines(fm_lines)
    return _build_ticket_record(path, fields, body)


def parse_ticket(path: Path) -> TicketRecord:
    """Parse a ticket file or raise ValueError if frontmatter is missing."""
    record = try_parse_ticket(path)
    if record is None:
        raise ValueError(f"Missing or malformed YAML frontmatter in {path}")
    return record


def update_ticket_frontmatter(
    path: Path,
    updates: Mapping[str, str],
    *,
    blocker_entry: tuple[str, str] | None = None,
) -> TicketRecord:
    """Atomically update scalar frontmatter keys and optionally append a blocker."""
    raw = path.read_text(encoding="utf-8")
    split = _split_frontmatter(raw)
    if split is None:
        raise ValueError(f"Cannot update ticket without YAML frontmatter: {path}")
    fm_lines, body, newline = split
    new_fm = _rewrite_frontmatter_lines(fm_lines, updates)
    new_body = body
    if blocker_entry is not None:
        timestamp, reason = blocker_entry
        new_body = append_background_blockers(new_body, reason, timestamp)
    rendered = f"---{newline}{newline.join(new_fm)}{newline}---{newline}{new_body}"
    _atomic_write_text(path, rendered)
    return parse_ticket(path)


def append_background_blockers(body: str, reason: str, timestamp: str) -> str:
    """Idempotently append a timestamped blocker line under ## Background Blockers."""
    clean_reason = " ".join(reason.splitlines()).strip()
    bullet = f"- {timestamp}: {clean_reason}"
    lines = body.splitlines()
    header_idx = _find_heading_index(lines, _BLOCKERS_HEADER)
    if header_idx is None:
        trimmed = body.rstrip()
        prefix = f"{trimmed}\n\n" if trimmed else ""
        return f"{prefix}{_BLOCKERS_HEADER}\n\n{bullet}\n"
    section_end = _find_section_end(lines, header_idx)
    section_lines = lines[header_idx + 1 : section_end]
    if any(clean_reason in line for line in section_lines):
        return body if body.endswith("\n") else f"{body}\n"
    insert_at = section_end
    while insert_at > header_idx + 1 and not lines[insert_at - 1].strip():
        insert_at -= 1
    updated = list(lines)
    if insert_at == header_idx + 1:
        updated.insert(insert_at, "")
        insert_at += 1
    updated.insert(insert_at, bullet)
    return "\n".join(updated).rstrip() + "\n"


def validate_ticket_prerequisites(
    ticket: TicketRecord,
    vault_root: Path,
) -> tuple[Path | None, str | None]:
    """Validate ticket status, spec wikilink, and completed blocked_by targets."""
    if ticket.ticket_type != "ticket":
        return None, f"Invalid frontmatter type: expected 'ticket', got {ticket.ticket_type!r}"
    if ticket.status != "open":
        return None, f"Ticket status must be 'open' before dispatch (got {ticket.status!r})"
    spec_path = resolve_spec_path(ticket, vault_root)
    if spec_path is None:
        return None, f"Missing or unresolved spec wikilink: {ticket.spec!r}"
    for blocker in ticket.blocked_by:
        blocker_error = _check_blocker_completed(ticket, blocker, vault_root)
        if blocker_error is not None:
            return spec_path, blocker_error
    return spec_path, None


def resolve_spec_path(ticket: TicketRecord, vault_root: Path) -> Path | None:
    """Resolve a ticket's spec wikilink to an existing Markdown file."""
    target = extract_wikilink_target(ticket.spec)
    if not target:
        return None
    effort_dir = ticket.path.parent.parent
    second_brain = vault_root / "second-brain"
    direct_roots = (ticket.path.parent, effort_dir, second_brain, vault_root)
    found = _find_markdown_target(target, direct_roots)
    if found is not None:
        return found
    if second_brain.is_dir():
        return _find_by_stem(second_brain, Path(target).name)
    return None


def sort_queued_tickets(
    tickets: list[TicketRecord],
    hinted_paths: set[Path],
) -> list[TicketRecord]:
    """Order queued tickets: wake hints first, then priority, updated_date, filename."""
    return sorted(
        tickets,
        key=lambda t: (
            0 if t.path.resolve() in hinted_paths else 1,
            priority_rank(t.priority),
            t.updated_date or "9999-99-99",
            t.path.name,
        ),
    )


def extract_wikilink_target(raw_value: str) -> str:
    """Extract target path/name from an Obsidian [[target|alias]] wikilink."""
    match = _WIKILINK_RE.search(raw_value.strip())
    if not match:
        return raw_value.strip().strip("\"'")
    return match.group(1).split("|", 1)[0].strip()


def _check_blocker_completed(
    ticket: TicketRecord,
    blocker_link: str,
    vault_root: Path,
) -> str | None:
    target = extract_wikilink_target(blocker_link)
    if not target:
        return f"Malformed blocked_by entry: {blocker_link!r}"
    blocker_path = _resolve_blocker_path(ticket, target, vault_root)
    if blocker_path is None:
        return f"Unresolved blocked_by ticket: {target}"
    blocker_ticket = try_parse_ticket(blocker_path)
    if blocker_ticket is None:
        return f"Invalid frontmatter in blocker ticket: {blocker_path.name}"
    if blocker_ticket.status != "completed":
        return f"Blocked by {blocker_path.name} (status={blocker_ticket.status})"
    return None


def _resolve_blocker_path(ticket: TicketRecord, target: str, vault_root: Path) -> Path | None:
    effort_dir = ticket.path.parent.parent
    second_brain = vault_root / "second-brain"
    found = _find_markdown_target(
        target,
        (ticket.path.parent, effort_dir, second_brain, vault_root),
    )
    if found is not None:
        return found
    efforts_dir = second_brain / "Efforts"
    if efforts_dir.is_dir():
        return _find_by_stem(efforts_dir, Path(target).name)
    return None


def _find_markdown_target(target: str, roots: tuple[Path, ...]) -> Path | None:
    candidates = (target,) if target.endswith(".md") else (f"{target}.md", target)
    for root in roots:
        for rel in candidates:
            candidate = root / rel
            if candidate.is_file():
                return candidate
    return None


def _find_by_stem(search_root: Path, name: str) -> Path | None:
    filename = name if name.endswith(".md") else f"{name}.md"
    for match in sorted(search_root.rglob(filename)):
        if match.is_file():
            return match
    return None


def _split_frontmatter(text: str) -> tuple[list[str], str, str] | None:
    newline = "\r\n" if text.startswith("---\r\n") else "\n"
    if not text.startswith(f"---{newline}"):
        return None
    lines = text.splitlines()
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            fm_lines = lines[1:idx]
            body = newline.join(lines[idx + 1 :])
            if text.endswith(("\n", "\r\n")) and body:
                body += newline
            return fm_lines, body, newline
    return None


def _parse_yaml_lines(lines: list[str]) -> dict[str, str | list[str]]:
    fields: dict[str, str | list[str]] = {}
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or line[0] in (" ", "\t", "-"):
            idx += 1
            continue
        if ":" not in line:
            idx += 1
            continue
        key, raw_val = line.split(":", 1)
        key = key.strip()
        val = raw_val.strip()
        if val == "":
            items, idx = _collect_multiline_list(lines, idx + 1)
            fields[key] = items if items else ""
            continue
        if val.startswith("[") and val.endswith("]"):
            fields[key] = _parse_inline_list(val)
        else:
            fields[key] = _unquote_scalar(val)
        idx += 1
    return fields


def _collect_multiline_list(lines: list[str], start_idx: int) -> tuple[list[str], int]:
    items: list[str] = []
    idx = start_idx
    while idx < len(lines):
        stripped = lines[idx].strip()
        if not stripped or stripped.startswith("#"):
            idx += 1
            continue
        if stripped.startswith("- "):
            items.append(_unquote_scalar(stripped[2:].strip()))
            idx += 1
            continue
        break
    return items, idx


def _parse_inline_list(raw: str) -> list[str]:
    inner = raw[1:-1].strip()
    if not inner:
        return []
    return [_unquote_scalar(part.strip()) for part in inner.split(",") if part.strip()]


def _unquote_scalar(raw: str) -> str:
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ('"', "'"):
        if raw[0] == '"':
            try:
                loaded = json.loads(raw)
                if isinstance(loaded, str):
                    return loaded
            except json.JSONDecodeError:
                pass
        return raw[1:-1]
    return raw


def _rewrite_frontmatter_lines(
    fm_lines: list[str],
    updates: Mapping[str, str],
) -> list[str]:
    remaining = dict(updates)
    rewritten: list[str] = []
    for line in fm_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or line[0] in (" ", "\t", "-") or ":" not in line:
            rewritten.append(line)
            continue
        key = line.split(":", 1)[0].strip()
        if key in remaining:
            rewritten.append(f"{key}: {_format_yaml_scalar(key, remaining.pop(key))}")
        else:
            rewritten.append(line)
    for key, value in remaining.items():
        rewritten.append(f"{key}: {_format_yaml_scalar(key, value)}")
    return rewritten


def _format_yaml_scalar(key: str, value: str) -> str:
    clean = " ".join(value.splitlines()).strip() if "\n" in value else value
    if clean == "":
        return '""'
    if key != "blocked_reason" and _SAFE_BARE_RE.match(clean):
        return clean
    return json.dumps(clean, ensure_ascii=False)


def _build_ticket_record(
    path: Path,
    fields: Mapping[str, str | list[str]],
    body: str,
) -> TicketRecord:
    blocked_raw = fields.get("blocked_by", [])
    blocked_by = tuple(blocked_raw) if isinstance(blocked_raw, list) else (
        (blocked_raw,) if blocked_raw else ()
    )
    background = _as_str(fields.get("background", "off")).lower() or "off"
    return TicketRecord(
        path=path,
        effort_name=path.parent.parent.name,
        title=_extract_title(body, path.stem),
        ticket_type=_as_str(fields.get("type", "")),
        status=_as_str(fields.get("status", "")),
        background=background,
        spec=_as_str(fields.get("spec", "")),
        blocked_by=blocked_by,
        pr=_as_str(fields.get("pr", "")),
        conversation_id=_as_str(fields.get("conversation_id", "")),
        blocked_reason=_as_str(fields.get("blocked_reason", "")),
        model=_as_str(fields.get("model", "")),
        priority=_as_str(fields.get("priority", "")),
        updated_date=_as_str(fields.get("updated_date", "")),
    )


def _as_str(val: str | list[str]) -> str:
    if isinstance(val, list):
        return ", ".join(val)
    return val.strip()


def _extract_title(body: str, fallback: str) -> str:
    for line in body.splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return fallback


def _find_heading_index(lines: list[str], heading: str) -> int | None:
    for idx, line in enumerate(lines):
        if line.strip() == heading:
            return idx
    return None


def _find_section_end(lines: list[str], header_idx: int) -> int:
    for idx in range(header_idx + 1, len(lines)):
        if lines[idx].startswith("## "):
            return idx
    return len(lines)


def _atomic_write_text(path: Path, content: str) -> None:
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.tmp"
    tmp_path.write_text(content, encoding="utf-8")
    os.replace(tmp_path, path)
