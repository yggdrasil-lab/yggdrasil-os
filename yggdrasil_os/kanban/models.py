"""Domain models and constants for the Antigravity background Kanban dispatcher."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

BACKGROUND_STATES = ("off", "queued", "running", "blocked", "done")
DEFAULT_MODEL = "pro"
DEFAULT_STALL_TIMEOUT_SECONDS = 600

_PRIORITY_RANK = {
    "critical": 0,
    "high": 1,
    "medium": 2,
    "low": 3,
}


@dataclass(frozen=True)
class KanbanConfig:
    """Immutable configuration for a background Kanban dispatcher tick."""

    vault_root: Path = Path("/opt/atlas/vault")
    triggers_dir: Path = Path("/opt/odin/hermes/triggers/antigravity")
    daemon_dir: Path = Path("/home/raymund/.gemini/antigravity/daemon")
    projects_dir: Path = Path("/home/raymund/.gemini/config/projects")
    brain_dir: Path = Path("/home/raymund/.gemini/antigravity/brain")
    project_id: str = ""
    default_model: str = DEFAULT_MODEL
    stall_timeout_seconds: int = DEFAULT_STALL_TIMEOUT_SECONDS


@dataclass(frozen=True)
class TicketRecord:
    """Parsed Vault Effort Ticket metadata relevant to background dispatch."""

    path: Path
    effort_name: str
    title: str
    ticket_type: str
    status: str
    background: str
    spec: str
    blocked_by: tuple[str, ...]
    pr: str
    conversation_id: str
    blocked_reason: str
    model: str
    priority: str
    updated_date: str


@dataclass(frozen=True)
class HubEndpoint:
    """Live Antigravity hub endpoint discovered from daemon metadata."""

    pid: int
    http_port: int
    csrf_token: str = ""
    source_path: Path | None = None

    def __repr__(self) -> str:
        return (
            f"HubEndpoint(pid={self.pid}, http_port={self.http_port}, "
            f"source_path={self.source_path!r})"
        )


@dataclass(frozen=True)
class ConversationSnapshot:
    """Conversation state snapshot returned by ConversationService."""

    conversation_id: str
    run_state: str
    update_time: str


@dataclass(frozen=True)
class DispatchResult:
    """Outcome summary produced by a single dispatcher tick."""

    action: str
    ticket_path: Path | None = None
    conversation_id: str = ""
    thread_id: str = ""
    reason: str = ""


def priority_rank(priority: str) -> int:
    """Map ticket priority text to a deterministic ascending sort rank."""
    return _PRIORITY_RANK.get(priority.strip().lower(), 4)
