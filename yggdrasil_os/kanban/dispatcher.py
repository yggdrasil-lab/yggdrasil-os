"""Serial background Kanban dispatcher and stalled-conversation watchdog."""

from __future__ import annotations

import fcntl
import json
import os
import shutil
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from yggdrasil_os.kanban.models import DispatchResult, HubEndpoint, KanbanConfig, TicketRecord
from yggdrasil_os.kanban.ports import (
    ClockPort,
    DiscordThreadPort,
    HubPort,
    TranscriptPort,
)
from yggdrasil_os.kanban.vault import (
    scan_tickets,
    sort_queued_tickets,
    try_parse_ticket,
    update_ticket_frontmatter,
    validate_ticket_prerequisites,
)


def run_tick(
    config: KanbanConfig,
    hub: HubPort,
    discord: DiscordThreadPort,
    transcript: TranscriptPort,
    clock: ClockPort,
) -> DispatchResult:
    """Execute one serial watchdog + dispatch tick under an exclusive file lock."""
    config.triggers_dir.mkdir(parents=True, exist_ok=True)
    with _acquire_dispatcher_lock(config.triggers_dir / ".dispatcher.lock") as acquired:
        if not acquired:
            return DispatchResult(
                action="busy",
                reason="Dispatcher lock held by another process",
            )
        hinted_paths = _consume_wake_files(config.triggers_dir, config.vault_root)
        state = _load_state(config.triggers_dir / "state.json")
        state_path = config.triggers_dir / "state.json"

        tickets = scan_tickets(config.vault_root)
        watchdog_result = _run_watchdog(
            tickets=tickets,
            state=state,
            state_path=state_path,
            config=config,
            hub=hub,
            discord=discord,
            transcript=transcript,
            clock=clock,
        )
        if watchdog_result is not None:
            return watchdog_result

        return _dispatch_next_ticket(
            tickets=tickets,
            hinted_paths=hinted_paths,
            state=state,
            state_path=state_path,
            config=config,
            hub=hub,
            discord=discord,
            clock=clock,
        )


def get_status(config: KanbanConfig, hub: HubPort) -> dict[str, object]:
    """Inspect current hub availability, ticket queues, and active state."""
    tickets = scan_tickets(config.vault_root)
    state_path = config.triggers_dir / "state.json"
    state = _load_state(state_path) if state_path.is_file() else {"active": {}}
    return {
        "hub_available": hub.discover_hub() is not None,
        "running": [
            {"path": str(t.path), "conversation_id": t.conversation_id}
            for t in tickets
            if t.background == "running"
        ],
        "queued": [
            {"path": str(t.path), "priority": t.priority}
            for t in tickets
            if t.background == "queued"
        ],
        "blocked": [
            {"path": str(t.path), "blocked_reason": t.blocked_reason}
            for t in tickets
            if t.background == "blocked"
        ],
        "active_state_count": len(state.get("active", {})),
    }


def build_background_prompt(ticket: TicketRecord, spec_path: Path) -> str:
    """Build the strict Court of Odin background execution prompt."""
    return (
        "Execute this background Kanban ticket autonomously under the Court of Odin workflow.\n"
        f"Spec path: {spec_path}\n"
        f"Ticket path: {ticket.path}\n\n"
        "Mandatory Background Rules:\n"
        "1. NEVER call ask_question and NEVER guess or invent unstated requirements.\n"
        "2. NEVER pass --dangerously-skip-permissions, weaken hooks, or bypass blocked commands. "
        "Leave any blocked command strictly blocked.\n"
        "3. If you hit any Spec/Ticket gap, missing dependency, or blocked command/hook, "
        "immediately write a `## Background Blockers` section in the Ticket, set frontmatter "
        "`background: blocked` and `blocked_reason` to a concise explanation, and STOP.\n"
        "4. Otherwise, execute the full Court of Odin pipeline (`sindri` -> tests -> "
        "`forge-ship` -> `forseti` Two-Axis Code Review + visual gate if UI) until `forseti` "
        "returns `PASS`. Then update the Ticket frontmatter to `status: review`, set `pr` to the "
        "PR URL, set `background: done`, and STOP.\n"
        "5. NEVER merge any PR or run production deployment commands."
    )


@contextmanager
def _acquire_dispatcher_lock(lock_path: Path) -> Iterator[bool]:
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    locked = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        if locked:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _consume_wake_files(triggers_dir: Path, vault_root: Path) -> set[Path]:
    hinted: set[Path] = set()
    for wake_file in sorted(triggers_dir.glob("*.json")):
        if wake_file.name == "state.json" or wake_file.name.startswith("."):
            continue
        parsed = _read_wake_json(wake_file)
        if parsed is None:
            _move_wake_file(wake_file, triggers_dir / "failed")
            continue
        raw_ticket = parsed.get("ticket_path")
        if isinstance(raw_ticket, str) and raw_ticket.strip():
            hint_path = Path(raw_ticket.strip())
            resolved = hint_path if hint_path.is_absolute() else (vault_root / hint_path)
            hinted.add(resolved.resolve())
        _move_wake_file(wake_file, triggers_dir / "processed")
    return hinted


def _read_wake_json(path: Path) -> dict[str, Any] | None:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return loaded if isinstance(loaded, dict) else None


def _move_wake_file(src: Path, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / src.name
    if dest.exists():
        dest = dest_dir / f"{src.stem}-{os.getpid()}{src.suffix}"
    shutil.move(str(src), str(dest))


def _load_state(state_path: Path) -> dict[str, Any]:
    if not state_path.is_file():
        return {"active": {}}
    raw = json.loads(state_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("active"), dict):
        raise ValueError(f"Malformed dispatcher state file: {state_path}")
    return raw


def _save_state(state_path: Path, state: dict[str, Any]) -> None:
    tmp_path = state_path.parent / f".{state_path.name}.{os.getpid()}.tmp"
    tmp_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, state_path)


def _run_watchdog(
    *,
    tickets: list[TicketRecord],
    state: dict[str, Any],
    state_path: Path,
    config: KanbanConfig,
    hub: HubPort,
    discord: DiscordThreadPort,
    transcript: TranscriptPort,
    clock: ClockPort,
) -> DispatchResult | None:
    running = [t for t in tickets if t.background == "running"]
    if running:
        return _inspect_running_ticket(
            ticket=running[0],
            state=state,
            state_path=state_path,
            config=config,
            hub=hub,
            discord=discord,
            transcript=transcript,
            clock=clock,
        )
    return _reconcile_tracked_state(
        state=state,
        state_path=state_path,
        hub=hub,
        discord=discord,
        transcript=transcript,
        clock=clock,
    )


def _inspect_running_ticket(
    *,
    ticket: TicketRecord,
    state: dict[str, Any],
    state_path: Path,
    config: KanbanConfig,
    hub: HubPort,
    discord: DiscordThreadPort,
    transcript: TranscriptPort,
    clock: ClockPort,
) -> DispatchResult:
    cid = ticket.conversation_id.strip()
    if not cid:
        reason = "Ticket marked running without conversation_id"
        return _mark_blocked_and_notify(
            ticket=ticket,
            cid="",
            thread_id="",
            reason=reason,
            discord=discord,
            clock=clock,
            state=state,
            state_path=state_path,
        )
    endpoint = hub.discover_hub()
    if endpoint is None:
        return DispatchResult(
            action="no_hub",
            ticket_path=ticket.path,
            conversation_id=cid,
            reason="No live Antigravity hub found for running ticket",
        )
    entry = _ensure_active_entry(state, cid, ticket.path, clock)
    conv = hub.get_conversation(endpoint, cid)
    if conv.run_state == "RUN_STATE_IDLE":
        return _handle_idle_conversation(
            ticket=ticket,
            cid=cid,
            entry=entry,
            state=state,
            state_path=state_path,
            discord=discord,
            transcript=transcript,
            clock=clock,
        )
    return _handle_running_conversation(
        ticket=ticket,
        cid=cid,
        conv_update_time=conv.update_time,
        entry=entry,
        state=state,
        state_path=state_path,
        config=config,
        discord=discord,
        transcript=transcript,
        clock=clock,
    )


def _reconcile_tracked_state(
    *,
    state: dict[str, Any],
    state_path: Path,
    hub: HubPort,
    discord: DiscordThreadPort,
    transcript: TranscriptPort,
    clock: ClockPort,
) -> DispatchResult | None:
    active: dict[str, dict[str, Any]] = state["active"]
    for cid, entry in list(active.items()):
        ticket_path = Path(str(entry.get("ticket_path", "")))
        ticket = try_parse_ticket(ticket_path) if ticket_path.is_file() else None
        if ticket is None or ticket.background == "done":
            active.pop(cid, None)
            _save_state(state_path, state)
            continue
        if ticket.background == "blocked":
            if entry.get("alerted_blocked"):
                continue
            thread_id = str(entry.get("thread_id", ""))
            reason = ticket.blocked_reason or "Marked blocked during background run"
            discord.post_thread_update(
                thread_id,
                _format_blocked_alert(ticket, cid, reason),
            )
            entry["alerted_blocked"] = True
            _save_state(state_path, state)
            return DispatchResult(
                action="blocked",
                ticket_path=ticket.path,
                conversation_id=cid,
                thread_id=thread_id,
                reason=reason,
            )
    return None


def _handle_idle_conversation(
    *,
    ticket: TicketRecord,
    cid: str,
    entry: dict[str, Any],
    state: dict[str, Any],
    state_path: Path,
    discord: DiscordThreadPort,
    transcript: TranscriptPort,
    clock: ClockPort,
) -> DispatchResult:
    thread_id = str(entry.get("thread_id", ""))
    if ticket.status == "review" and ticket.pr.strip():
        update_ticket_frontmatter(
            ticket.path,
            {
                "background": "done",
                "blocked_reason": "",
                "updated_date": clock.today_auckland(),
            },
        )
        discord.post_thread_update(
            thread_id,
            f"[Done] {ticket.title}\nPR: {ticket.pr}\nConversation: `{cid}`",
        )
        state["active"].pop(cid, None)
        _save_state(state_path, state)
        return DispatchResult(
            action="completed",
            ticket_path=ticket.path,
            conversation_id=cid,
            thread_id=thread_id,
        )
    if ticket.background == "blocked":
        if not entry.get("alerted_blocked"):
            reason = ticket.blocked_reason or "Marked blocked during background run"
            discord.post_thread_update(thread_id, _format_blocked_alert(ticket, cid, reason))
            entry["alerted_blocked"] = True
            _save_state(state_path, state)
        return DispatchResult(
            action="blocked",
            ticket_path=ticket.path,
            conversation_id=cid,
            thread_id=thread_id,
            reason=ticket.blocked_reason,
        )
    err = transcript.read_last_error(cid)
    reason = "Exited idle without Forseti PASS PR"
    if err:
        reason = f"{reason}: {err[:240]}"
    return _mark_blocked_and_notify(
        ticket=ticket,
        cid=cid,
        thread_id=thread_id,
        reason=reason,
        discord=discord,
        clock=clock,
        state=state,
        state_path=state_path,
    )


def _handle_running_conversation(
    *,
    ticket: TicketRecord,
    cid: str,
    conv_update_time: str,
    entry: dict[str, Any],
    state: dict[str, Any],
    state_path: Path,
    config: KanbanConfig,
    discord: DiscordThreadPort,
    transcript: TranscriptPort,
    clock: ClockPort,
) -> DispatchResult:
    now_utc = _ensure_utc(clock.now_utc())
    thread_id = str(entry.get("thread_id", ""))
    if conv_update_time and conv_update_time != entry.get("last_update_time"):
        entry["last_update_time"] = conv_update_time
        entry["last_progress_utc"] = now_utc.isoformat()
        _save_state(state_path, state)
        return DispatchResult(
            action="busy",
            ticket_path=ticket.path,
            conversation_id=cid,
            thread_id=thread_id,
            reason="Conversation actively progressing",
        )
    last_progress = _parse_iso_utc(str(entry.get("last_progress_utc", ""))) or now_utc
    elapsed = (now_utc - last_progress).total_seconds()
    if elapsed > config.stall_timeout_seconds:
        err = transcript.read_last_error(cid)
        reason = (
            "Stalled >10m waiting on blocked command or approval; "
            "inspect conversation in Antigravity IDE"
        )
        if err:
            reason = f"{reason}: {err[:240]}"
        return _mark_blocked_and_notify(
            ticket=ticket,
            cid=cid,
            thread_id=thread_id,
            reason=reason,
            discord=discord,
            clock=clock,
            state=state,
            state_path=state_path,
        )
    _save_state(state_path, state)
    return DispatchResult(
        action="busy",
        ticket_path=ticket.path,
        conversation_id=cid,
        thread_id=thread_id,
        reason="Conversation running",
    )


def _dispatch_next_ticket(
    *,
    tickets: list[TicketRecord],
    hinted_paths: set[Path],
    state: dict[str, Any],
    state_path: Path,
    config: KanbanConfig,
    hub: HubPort,
    discord: DiscordThreadPort,
    clock: ClockPort,
) -> DispatchResult:
    queued = [t for t in tickets if t.background == "queued"]
    if not queued:
        return DispatchResult(action="idle", reason="No queued tickets")
    ticket = sort_queued_tickets(queued, hinted_paths)[0]
    spec_path, err = validate_ticket_prerequisites(ticket, config.vault_root)
    if err is not None or spec_path is None:
        reason = err or "Ticket prerequisite validation failed"
        return _mark_blocked_and_notify(
            ticket=ticket,
            cid="",
            thread_id="",
            reason=reason,
            discord=discord,
            clock=clock,
            state=state,
            state_path=state_path,
        )
    endpoint = hub.discover_hub()
    if endpoint is None:
        return DispatchResult(
            action="no_hub",
            ticket_path=ticket.path,
            reason="No live Antigravity hub available",
        )
    project_id = hub.resolve_project_id(config.project_id, config.vault_root)
    title = f"[BG] {ticket.effort_name} - {ticket.title}"
    model = ticket.model or config.default_model
    snapshot = hub.create_conversation(
        endpoint,
        project_id=project_id,
        title=title,
        model=model,
        tags=("background-kanban",),
        prompt_text=build_background_prompt(ticket, spec_path),
    )
    return _finalize_dispatched_ticket(
        ticket=ticket,
        snapshot_cid=snapshot.conversation_id,
        snapshot_update_time=snapshot.update_time,
        title=title,
        model=model,
        state=state,
        state_path=state_path,
        discord=discord,
        clock=clock,
    )


def _finalize_dispatched_ticket(
    *,
    ticket: TicketRecord,
    snapshot_cid: str,
    snapshot_update_time: str,
    title: str,
    model: str,
    state: dict[str, Any],
    state_path: Path,
    discord: DiscordThreadPort,
    clock: ClockPort,
) -> DispatchResult:
    update_ticket_frontmatter(
        ticket.path,
        {
            "background": "running",
            "status": "in_progress",
            "conversation_id": snapshot_cid,
            "blocked_reason": "",
            "updated_date": clock.today_auckland(),
        },
    )
    entry = _ensure_active_entry(state, snapshot_cid, ticket.path, clock)
    entry["last_update_time"] = snapshot_update_time
    _save_state(state_path, state)
    thread_id = discord.create_ticket_thread(
        title,
        f"[Started] {ticket.title}\nEffort: {ticket.effort_name}\n"
        f"Model: `{model}`\nConversation: `{snapshot_cid}`",
    )
    entry["thread_id"] = thread_id
    _save_state(state_path, state)
    return DispatchResult(
        action="dispatched",
        ticket_path=ticket.path,
        conversation_id=snapshot_cid,
        thread_id=thread_id,
    )


def _mark_blocked_and_notify(
    *,
    ticket: TicketRecord,
    cid: str,
    thread_id: str,
    reason: str,
    discord: DiscordThreadPort,
    clock: ClockPort,
    state: dict[str, Any],
    state_path: Path,
) -> DispatchResult:
    update_ticket_frontmatter(
        ticket.path,
        {
            "background": "blocked",
            "blocked_reason": reason,
            "updated_date": clock.today_auckland(),
        },
        blocker_entry=(clock.today_auckland(), reason),
    )
    discord.post_thread_update(thread_id, _format_blocked_alert(ticket, cid, reason))
    if cid:
        entry = _ensure_active_entry(state, cid, ticket.path, clock)
        entry["alerted_blocked"] = True
        _save_state(state_path, state)
    return DispatchResult(
        action="blocked",
        ticket_path=ticket.path,
        conversation_id=cid,
        thread_id=thread_id,
        reason=reason,
    )


def _ensure_active_entry(
    state: dict[str, Any],
    cid: str,
    ticket_path: Path,
    clock: ClockPort,
) -> dict[str, Any]:
    active: dict[str, dict[str, Any]] = state["active"]
    entry = active.get(cid)
    if entry is None:
        entry = {
            "thread_id": "",
            "ticket_path": str(ticket_path),
            "last_update_time": "",
            "last_progress_utc": _ensure_utc(clock.now_utc()).isoformat(),
            "alerted_blocked": False,
        }
        active[cid] = entry
    return entry


def _format_blocked_alert(ticket: TicketRecord, cid: str, reason: str) -> str:
    cid_line = f"\nConversation: `{cid}`" if cid else ""
    return f"[Blocked] {ticket.title}\nReason: {reason}{cid_line}"


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_iso_utc(raw: str) -> datetime | None:
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return _ensure_utc(parsed)
