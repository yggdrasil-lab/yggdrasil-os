"""CLI parsing and command runner for yggdrasil_os background-kanban."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from yggdrasil_os.kanban.dispatcher import get_status, run_tick
from yggdrasil_os.kanban.models import DEFAULT_STALL_TIMEOUT_SECONDS, KanbanConfig
from yggdrasil_os.kanban.ports import (
    IrisExecDiscordAdapter,
    LocalAgyHubAdapter,
    LocalBrainTranscriptAdapter,
    SystemClockAdapter,
)


def build_kanban_parser() -> argparse.ArgumentParser:
    """Build argument parser for the background-kanban subcommand."""
    common = _build_common_options_parser()
    parser = argparse.ArgumentParser(
        prog="yggdrasil_os background-kanban",
        description="Run or inspect the Gaia Antigravity background Kanban dispatcher.",
    )
    subparsers = parser.add_subparsers(dest="action", required=True)
    subparsers.add_parser(
        "tick",
        parents=[common],
        help="Run one serial watchdog + ticket dispatch tick.",
    )
    subparsers.add_parser(
        "status",
        parents=[common],
        help="Print current hub availability, queues, and active state as JSON.",
    )
    return parser


def parse_kanban_args(args: Sequence[str]) -> tuple[str, KanbanConfig] | None:
    """Parse background-kanban CLI args; return None after --help."""
    parser = build_kanban_parser()
    try:
        parsed = parser.parse_args(list(args))
    except SystemExit as exc:
        if exc.code == 0:
            return None
        raise
    config = KanbanConfig(
        vault_root=Path(parsed.vault_root),
        triggers_dir=Path(parsed.triggers_dir),
        daemon_dir=Path(parsed.daemon_dir),
        projects_dir=Path(parsed.projects_dir),
        brain_dir=Path(parsed.brain_dir),
        project_id=str(parsed.project_id),
        stall_timeout_seconds=int(parsed.stall_timeout),
    )
    return str(parsed.action), config


def run_kanban_cli(args: Sequence[str]) -> int:
    """Execute background-kanban tick or status and print JSON output."""
    parsed = parse_kanban_args(args)
    if parsed is None:
        return 0
    action, config = parsed
    hub = LocalAgyHubAdapter(config.daemon_dir, config.projects_dir)
    if action == "status":
        sys.stdout.write(json.dumps(get_status(config, hub), indent=2) + "\n")
        return 0
    result = run_tick(
        config=config,
        hub=hub,
        discord=IrisExecDiscordAdapter(),
        transcript=LocalBrainTranscriptAdapter(config.brain_dir),
        clock=SystemClockAdapter(),
    )
    payload = {
        "action": result.action,
        "ticket_path": str(result.ticket_path) if result.ticket_path else "",
        "conversation_id": result.conversation_id,
        "thread_id": result.thread_id,
        "reason": result.reason,
    }
    sys.stdout.write(json.dumps(payload) + "\n")
    return 0


def _build_common_options_parser() -> argparse.ArgumentParser:
    defaults = KanbanConfig()
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--vault-root", default=str(defaults.vault_root))
    common.add_argument("--triggers-dir", default=str(defaults.triggers_dir))
    common.add_argument("--daemon-dir", default=str(defaults.daemon_dir))
    common.add_argument("--projects-dir", default=str(defaults.projects_dir))
    common.add_argument("--brain-dir", default=str(defaults.brain_dir))
    common.add_argument("--project-id", default=defaults.project_id)
    common.add_argument(
        "--stall-timeout",
        type=int,
        default=DEFAULT_STALL_TIMEOUT_SECONDS,
    )
    return common
