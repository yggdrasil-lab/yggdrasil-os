"""Antigravity Vault-first background Kanban dispatcher and watchdog package."""

from yggdrasil_os.kanban.dispatcher import build_background_prompt, get_status, run_tick
from yggdrasil_os.kanban.models import (
    BACKGROUND_STATES,
    DEFAULT_MODEL,
    DEFAULT_STALL_TIMEOUT_SECONDS,
    ConversationSnapshot,
    DispatchResult,
    HubEndpoint,
    KanbanConfig,
    TicketRecord,
    priority_rank,
)
from yggdrasil_os.kanban.ports import (
    ClockPort,
    DiscordThreadPort,
    HubPort,
    IrisExecDiscordAdapter,
    LocalAgyHubAdapter,
    LocalBrainTranscriptAdapter,
    SystemClockAdapter,
    TranscriptPort,
)
from yggdrasil_os.kanban.vault import (
    append_background_blockers,
    parse_ticket,
    resolve_spec_path,
    scan_tickets,
    sort_queued_tickets,
    update_ticket_frontmatter,
    validate_ticket_prerequisites,
)

__all__ = [
    "BACKGROUND_STATES",
    "ClockPort",
    "ConversationSnapshot",
    "DEFAULT_MODEL",
    "DEFAULT_STALL_TIMEOUT_SECONDS",
    "DiscordThreadPort",
    "DispatchResult",
    "HubEndpoint",
    "HubPort",
    "IrisExecDiscordAdapter",
    "KanbanConfig",
    "LocalAgyHubAdapter",
    "LocalBrainTranscriptAdapter",
    "SystemClockAdapter",
    "TicketRecord",
    "TranscriptPort",
    "append_background_blockers",
    "build_background_prompt",
    "get_status",
    "parse_ticket",
    "priority_rank",
    "resolve_spec_path",
    "run_tick",
    "scan_tickets",
    "sort_queued_tickets",
    "update_ticket_frontmatter",
    "validate_ticket_prerequisites",
]
