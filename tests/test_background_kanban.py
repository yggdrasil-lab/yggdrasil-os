#!/usr/bin/env python3
"""Unit tests for the Antigravity Vault-first background Kanban dispatcher."""

from __future__ import annotations

import fcntl
import io
import json
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Sequence
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from yggdrasil_os.kanban import (  # noqa: E402
    ConversationSnapshot,
    HubEndpoint,
    KanbanConfig,
    LocalAgyHubAdapter,
    LocalBrainTranscriptAdapter,
    parse_ticket,
    run_tick,
    update_ticket_frontmatter,
)
from yggdrasil_os.kanban.ports import _DISCORD_INLINE_SCRIPT  # noqa: E402


class FakeClock:
    """Mutable deterministic ClockPort for dispatcher tests."""

    def __init__(self, start_utc: datetime | None = None) -> None:
        self.current = start_utc or datetime(2026, 12, 2, 1, 0, 0, tzinfo=timezone.utc)

    def advance(self, seconds: int) -> None:
        self.current = self.current + timedelta(seconds=seconds)

    def now_utc(self) -> datetime:
        return self.current

    def today_auckland(self) -> str:
        return "2026-12-02"


class FakeDiscord:
    """In-memory DiscordThreadPort recording thread creations and updates."""

    def __init__(self) -> None:
        self.created_threads: list[tuple[str, str, str]] = []
        self.updates: list[tuple[str, str]] = []
        self._counter = 0

    def create_ticket_thread(self, title: str, body: str) -> str:
        self._counter += 1
        thread_id = f"thread-{self._counter}"
        self.created_threads.append((thread_id, title, body))
        return thread_id

    def post_thread_update(self, thread_id: str, body: str) -> None:
        self.updates.append((thread_id, body))


class FakeTranscript:
    """In-memory TranscriptPort returning configured error strings."""

    def __init__(self, errors: dict[str, str] | None = None) -> None:
        self.errors = errors or {}

    def read_last_error(self, conversation_id: str) -> str:
        return self.errors.get(conversation_id, "")


class FakeHub:
    """In-memory HubPort simulating CreateConversation and GetConversation."""

    def __init__(
        self,
        *,
        endpoint: HubEndpoint | None = None,
        project_id: str = "proj-synthetic-vault",
    ) -> None:
        self.endpoint = endpoint if endpoint is not None else HubEndpoint(pid=12345, http_port=4410, csrf_token="tok")
        self.has_hub = endpoint is not None or True
        self.project_id = project_id
        self.created_calls: list[dict[str, object]] = []
        self.snapshots: dict[str, ConversationSnapshot] = {}
        self.deleted_ids: list[str] = []

    def discover_hub(self) -> HubEndpoint | None:
        return self.endpoint if self.has_hub else None

    def resolve_project_id(self, configured_project_id: str, vault_root: Path) -> str:
        return configured_project_id or self.project_id

    def create_conversation(
        self,
        endpoint: HubEndpoint,
        *,
        project_id: str,
        title: str,
        model: str,
        tags: Sequence[str],
        prompt_text: str,
    ) -> ConversationSnapshot:
        cid = f"conv-{len(self.created_calls) + 1}"
        self.created_calls.append(
            {
                "endpoint": endpoint,
                "project_id": project_id,
                "title": title,
                "model": model,
                "tags": list(tags),
                "prompt_text": prompt_text,
            }
        )
        snap = ConversationSnapshot(
            conversation_id=cid,
            run_state="RUN_STATE_RUNNING",
            update_time="2026-12-02T01:00:00Z",
        )
        self.snapshots[cid] = snap
        return snap

    def get_conversation(
        self,
        endpoint: HubEndpoint,
        conversation_id: str,
    ) -> ConversationSnapshot:
        return self.snapshots[conversation_id]


def _write_ticket(
    path: Path,
    *,
    status: str = "open",
    background: str = "queued",
    priority: str = "medium",
    updated_date: str = "2026-12-02",
    spec: str = '"[[Spec - Demo]]"',
    blocked_by: str = "[]",
    model: str = "",
    conversation_id: str = "",
    pr: str = "",
    blocked_reason: str = "",
    title: str = "Demo Ticket",
    body: str = "## Delivers\n\nDemo body.\n",
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "---",
        "type: ticket",
        f"status: {status}",
        f"priority: {priority}",
        f"spec: {spec}",
        f"blocked_by: {blocked_by}",
        f'pr: "{pr}"',
        f"background: {background}",
        f'conversation_id: "{conversation_id}"',
        f'blocked_reason: "{blocked_reason}"',
    ]
    if model:
        lines.append(f"model: {model}")
    lines.extend([f"updated_date: {updated_date}", "---", f"# {title}", "", body.rstrip(), ""])
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


class TestBackgroundKanbanDispatcher(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="test-bg-kanban-"))
        self.vault_root = self.tmpdir / "vault"
        self.effort_dir = self.vault_root / "second-brain" / "Efforts" / "Demo Effort"
        self.tickets_dir = self.effort_dir / "Tickets"
        self.triggers_dir = self.tmpdir / "triggers"
        self.daemon_dir = self.tmpdir / "daemon"
        self.projects_dir = self.tmpdir / "projects"
        self.brain_dir = self.tmpdir / "brain"
        self.tickets_dir.mkdir(parents=True)
        (self.effort_dir / "Spec - Demo.md").write_text("# Spec - Demo\n", encoding="utf-8")
        self.config = KanbanConfig(
            vault_root=self.vault_root,
            triggers_dir=self.triggers_dir,
            daemon_dir=self.daemon_dir,
            projects_dir=self.projects_dir,
            brain_dir=self.brain_dir,
        )
        self.clock = FakeClock()
        self.discord = FakeDiscord()
        self.transcript = FakeTranscript()
        self.hub = FakeHub()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_serial_lock_returns_busy_without_dispatching(self) -> None:
        _write_ticket(self.tickets_dir / "T01 - First.md", background="queued")
        self.triggers_dir.mkdir(parents=True)
        lock_file = self.triggers_dir / ".dispatcher.lock"
        with lock_file.open("a+") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                res = run_tick(self.config, self.hub, self.discord, self.transcript, self.clock)
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        self.assertEqual(res.action, "busy")
        self.assertEqual(self.hub.created_calls, [])

    def test_wake_json_ordering_processed_and_failed_and_prompt_contract(self) -> None:
        t_high = _write_ticket(
            self.tickets_dir / "T01 - High.md",
            priority="high",
            title="T01 - High",
        )
        t_low = _write_ticket(
            self.tickets_dir / "T02 - Low.md",
            priority="low",
            model="flash_lite",
            title="T02 - Low",
        )
        self.triggers_dir.mkdir(parents=True)
        (self.triggers_dir / "01-wake.json").write_text(
            json.dumps({"ticket_path": str(t_low)}),
            encoding="utf-8",
        )
        (self.triggers_dir / "02-bad.json").write_text("{not-json", encoding="utf-8")

        res = run_tick(self.config, self.hub, self.discord, self.transcript, self.clock)
        self.assertEqual(res.action, "dispatched")
        self.assertEqual(res.ticket_path, t_low)
        self.assertTrue((self.triggers_dir / "processed" / "01-wake.json").is_file())
        self.assertTrue((self.triggers_dir / "failed" / "02-bad.json").is_file())

        call = self.hub.created_calls[0]
        self.assertEqual(call["model"], "flash_lite")
        self.assertEqual(call["tags"], ["background-kanban"])
        prompt = str(call["prompt_text"])
        self.assertIn("NEVER call ask_question", prompt)
        self.assertIn("--dangerously-skip-permissions", prompt)
        self.assertIn("forseti", prompt)
        self.assertIn("NEVER merge any PR", prompt)

        updated_low = parse_ticket(t_low)
        self.assertEqual(updated_low.background, "running")
        self.assertEqual(updated_low.status, "in_progress")
        self.assertEqual(updated_low.conversation_id, "conv-1")
        self.assertEqual(len(self.discord.created_threads), 1)
        self.assertEqual(parse_ticket(t_high).background, "queued")

    def test_default_model_is_pro_and_no_hub_keeps_queued(self) -> None:
        t1 = _write_ticket(self.tickets_dir / "T01 - Default.md")
        self.hub.has_hub = False
        res_no_hub = run_tick(self.config, self.hub, self.discord, self.transcript, self.clock)
        self.assertEqual(res_no_hub.action, "no_hub")
        self.assertEqual(parse_ticket(t1).background, "queued")

        self.hub.has_hub = True
        res = run_tick(self.config, self.hub, self.discord, self.transcript, self.clock)
        self.assertEqual(res.action, "dispatched")
        self.assertEqual(self.hub.created_calls[0]["model"], "pro")

    def test_blocked_by_and_missing_spec_mark_ticket_blocked(self) -> None:
        t_dep = _write_ticket(
            self.tickets_dir / "T01 - Dep.md",
            status="open",
            background="off",
        )
        t_blocked = _write_ticket(
            self.tickets_dir / "T02 - Child.md",
            blocked_by='\n  - "[[T01 - Dep]]"',
        )
        res = run_tick(self.config, self.hub, self.discord, self.transcript, self.clock)
        self.assertEqual(res.action, "blocked")
        parsed = parse_ticket(t_blocked)
        self.assertEqual(parsed.background, "blocked")
        self.assertIn("T01 - Dep.md", parsed.blocked_reason)
        self.assertIn("## Background Blockers", t_blocked.read_text(encoding="utf-8"))
        self.assertEqual(self.discord.updates[0][0], "")

        # Now test missing spec
        update_ticket_frontmatter(t_dep, {"status": "completed"})
        t_missing_spec = _write_ticket(
            self.tickets_dir / "T03 - NoSpec.md",
            spec='"[[Spec - Missing]]"',
        )
        res2 = run_tick(self.config, self.hub, self.discord, self.transcript, self.clock)
        self.assertEqual(res2.action, "blocked")
        self.assertIn("Spec - Missing", parse_ticket(t_missing_spec).blocked_reason)

    def test_watchdog_stall_over_10m_marks_blocked_and_alerts_thread(self) -> None:
        t1 = _write_ticket(self.tickets_dir / "T01 - Stall.md")
        self.transcript.errors["conv-1"] = "tool call denied by pre-tool hook: gh pr create"
        dispatched = run_tick(self.config, self.hub, self.discord, self.transcript, self.clock)
        self.assertEqual(dispatched.action, "dispatched")

        # Within 10m -> still busy, no second dispatch
        _write_ticket(self.tickets_dir / "T02 - Next.md")
        self.clock.advance(600)
        busy_res = run_tick(self.config, self.hub, self.discord, self.transcript, self.clock)
        self.assertEqual(busy_res.action, "busy")
        self.assertEqual(len(self.hub.created_calls), 1)

        # Past 600s -> stalled -> blocked + Discord alert + transcript error
        self.clock.advance(5)
        stalled_res = run_tick(self.config, self.hub, self.discord, self.transcript, self.clock)
        self.assertEqual(stalled_res.action, "blocked")
        parsed = parse_ticket(t1)
        self.assertEqual(parsed.background, "blocked")
        self.assertIn("Stalled >10m", parsed.blocked_reason)
        self.assertIn("tool call denied by pre-tool hook", parsed.blocked_reason)
        self.assertEqual(self.discord.updates[-1][0], "thread-1")
        self.assertIn("conv-1", self.discord.updates[-1][1])
        self.assertEqual(self.hub.deleted_ids, [])

    def test_watchdog_idle_incomplete_and_already_blocked_and_completed(self) -> None:
        t1 = _write_ticket(self.tickets_dir / "T01 - FailIdle.md")
        self.transcript.errors["conv-1"] = "hook blocked"
        run_tick(self.config, self.hub, self.discord, self.transcript, self.clock)

        self.hub.snapshots["conv-1"] = ConversationSnapshot(
            conversation_id="conv-1",
            run_state="RUN_STATE_IDLE",
            update_time="2026-12-02T01:02:00Z",
        )
        fail_res = run_tick(self.config, self.hub, self.discord, self.transcript, self.clock)
        self.assertEqual(fail_res.action, "blocked")
        self.assertIn("Exited idle without Forseti PASS PR", parse_ticket(t1).blocked_reason)
        self.assertIn("hook blocked", parse_ticket(t1).blocked_reason)

        # Second tick should not send duplicate Discord alert for already-alerted blocked ticket
        prev_updates = len(self.discord.updates)
        idle_res = run_tick(self.config, self.hub, self.discord, self.transcript, self.clock)
        self.assertEqual(idle_res.action, "idle")
        self.assertEqual(len(self.discord.updates), prev_updates)

        # Completion flow: status=review + pr non-empty -> done + PR summary
        t2 = _write_ticket(self.tickets_dir / "T02 - Complete.md")
        run_tick(self.config, self.hub, self.discord, self.transcript, self.clock)
        update_ticket_frontmatter(
            t2,
            {"status": "review", "pr": "https://github.com/yggdrasil-lab/yggdrasil-os/pull/999"},
        )
        self.hub.snapshots["conv-2"] = ConversationSnapshot(
            conversation_id="conv-2",
            run_state="RUN_STATE_IDLE",
            update_time="2026-12-02T01:05:00Z",
        )
        done_res = run_tick(self.config, self.hub, self.discord, self.transcript, self.clock)
        self.assertEqual(done_res.action, "completed")
        self.assertEqual(parse_ticket(t2).background, "done")
        self.assertIn("pull/999", self.discord.updates[-1][1])

    def test_watchdog_alerts_once_when_agent_self_blocks(self) -> None:
        t1 = _write_ticket(self.tickets_dir / "T01 - SelfBlock.md")
        run_tick(self.config, self.hub, self.discord, self.transcript, self.clock)
        update_ticket_frontmatter(
            t1,
            {"background": "blocked", "blocked_reason": "Spec gap on API schema"},
        )
        res = run_tick(self.config, self.hub, self.discord, self.transcript, self.clock)
        self.assertEqual(res.action, "blocked")
        self.assertEqual(len(self.discord.updates), 1)
        self.assertIn("Spec gap on API schema", self.discord.updates[0][1])

        res2 = run_tick(self.config, self.hub, self.discord, self.transcript, self.clock)
        self.assertEqual(res2.action, "idle")
        self.assertEqual(len(self.discord.updates), 1)

    def test_local_hub_adapter_pid_liveness_and_project_discovery(self) -> None:
        self.daemon_dir.mkdir(parents=True)
        self.projects_dir.mkdir(parents=True)
        (self.daemon_dir / "hub_4400.json").write_text(
            json.dumps({"pid": 111, "httpPort": 4400, "csrfToken": "dead-token"}),
            encoding="utf-8",
        )
        (self.daemon_dir / "hub_4410.json").write_text(
            json.dumps({"pid": 222, "httpPort": 4410, "csrfToken": "live-token"}),
            encoding="utf-8",
        )
        adapter = LocalAgyHubAdapter(
            self.daemon_dir,
            self.projects_dir,
            pid_alive_fn=lambda pid: pid == 222,
        )
        endpoint = adapter.discover_hub()
        assert endpoint is not None
        self.assertEqual(endpoint.http_port, 4410)
        self.assertNotIn("live-token", repr(endpoint))

        vault_uri = self.vault_root.resolve().as_uri()
        (self.projects_dir / "p1.json").write_text(
            json.dumps(
                {
                    "id": "proj-one-resource",
                    "projectResources": {
                        "resources": [
                            {"gitFolder": {"folderUri": vault_uri, "allowWrite": True}}
                        ]
                    },
                }
            ),
            encoding="utf-8",
        )
        (self.projects_dir / "p2.json").write_text(
            json.dumps(
                {
                    "id": "proj-two-resources",
                    "projectResources": {
                        "resources": [
                            {"gitFolder": {"folderUri": vault_uri, "allowWrite": True}},
                            {"gitFolder": {"folderUri": "file:///opt/odin/hermes", "allowWrite": True}},
                        ]
                    },
                }
            ),
            encoding="utf-8",
        )
        self.assertEqual(adapter.resolve_project_id("", self.vault_root), "proj-two-resources")

    def test_local_transcript_adapter_and_cli_wrapper(self) -> None:
        log_dir = self.brain_dir / "conv-99" / ".system_generated" / "logs"
        log_dir.mkdir(parents=True)
        (log_dir / "transcript.jsonl").write_text(
            "\n".join(
                [
                    json.dumps({"status": "OK", "content": "step 1"}),
                    json.dumps({"status": "ERROR", "error": "first error"}),
                    json.dumps({"status": "ERROR", "error": "tool call denied by pre-tool hook: x"}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        transcript = LocalBrainTranscriptAdapter(self.brain_dir)
        self.assertEqual(
            transcript.read_last_error("conv-99"),
            "tool call denied by pre-tool hook: x",
        )

        wrapper = REPO_ROOT / "hosts" / "scripts" / "agy-background-kanban.sh"
        self.assertEqual(stat.S_IMODE(wrapper.stat().st_mode) & 0o111, 0o111)
        bash_res = subprocess.run(["bash", "-n", str(wrapper)], capture_output=True, text=True, check=False)
        self.assertEqual(bash_res.returncode, 0, bash_res.stderr)

        status_res = subprocess.run(
            [
                str(wrapper),
                "status",
                "--vault-root",
                str(self.vault_root),
                "--triggers-dir",
                str(self.triggers_dir),
                "--daemon-dir",
                str(self.daemon_dir),
                "--projects-dir",
                str(self.projects_dir),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(status_res.returncode, 0, status_res.stderr)
        parsed = json.loads(status_res.stdout)
        self.assertFalse(parsed["hub_available"])
        self.assertEqual(parsed["queued"], [])

    def test_agy_hub_systemd_unit_sets_hub_env_and_always_restart(self) -> None:
        unit_path = REPO_ROOT / "hosts" / "systemd" / "agy-hub.service"
        unit_text = unit_path.read_text(encoding="utf-8")
        self.assertIn("Environment=AGY_ENABLE_HUB=1", unit_text)
        self.assertIn('Environment="SSH_CONNECTION=127.0.0.1 1 127.0.0.1 22"', unit_text)
        self.assertIn("StandardOutput=null", unit_text)
        self.assertIn("User=raymund", unit_text)
        self.assertIn("Restart=always", unit_text)

    def test_create_conversation_sends_prompt_as_repeated_list(self) -> None:
        recorded: list[tuple[HubEndpoint, str, dict[str, object]]] = []

        def fake_rpc(
            endpoint: HubEndpoint,
            method: str,
            payload: dict[str, object],
        ) -> dict[str, object]:
            recorded.append((endpoint, method, payload))
            return {
                "conversation": {
                    "id": "conv-abc",
                    "state": {"runState": "RUN_STATE_RUNNING", "updateTime": "2026-12-02T02:00:00Z"},
                }
            }

        adapter = LocalAgyHubAdapter(self.daemon_dir, self.projects_dir, rpc_fn=fake_rpc)
        endpoint = HubEndpoint(pid=222, http_port=4410, csrf_token="tok")
        snap = adapter.create_conversation(
            endpoint,
            project_id="proj-1",
            title="Test Conv",
            model="pro",
            tags=["background-kanban"],
            prompt_text="Execute ticket",
        )
        self.assertEqual(snap.conversation_id, "conv-abc")
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0][1], "CreateConversation")
        sent_payload = recorded[0][2]
        self.assertIsInstance(sent_payload["prompt"], list)
        self.assertEqual(sent_payload["prompt"], [{"text": "Execute ticket"}])

    def test_discord_inline_script_forum_and_http_400_fallback(self) -> None:
        self.assertIn("/threads", _DISCORD_INLINE_SCRIPT)
        self.assertIn('"message": {"content": content}', _DISCORD_INLINE_SCRIPT)
        self.assertIn("urllib.error.HTTPError", _DISCORD_INLINE_SCRIPT)

        forum_calls = _run_discord_script({"action": "create_thread", "title": "T03", "body": "Started"})
        self.assertEqual(forum_calls[0][0], "https://discord.com/api/v10/channels/info-1/threads")
        self.assertEqual(forum_calls[0][1]["message"], {"content": "Started"})
        self.assertEqual(forum_calls[0][2], "thread-forum-1")

        fallback_calls = _run_discord_script(
            {"action": "create_thread", "title": "T03", "body": "Started"},
            fail_forum_400=True,
        )
        self.assertEqual(fallback_calls[0][0], "https://discord.com/api/v10/channels/info-1/threads")
        self.assertEqual(fallback_calls[1][0], "https://discord.com/api/v10/channels/info-1/messages")
        self.assertEqual(
            fallback_calls[2][0],
            "https://discord.com/api/v10/channels/info-1/messages/msg-1/threads",
        )
        self.assertEqual(fallback_calls[2][2], "thread-text-1")

        update_calls = _run_discord_script(
            {"action": "post_update", "thread_id": "", "body": "Blocked"},
            fail_forum_400=True,
        )
        self.assertEqual(update_calls[0][0], "https://discord.com/api/v10/channels/info-1/threads")
        self.assertEqual(update_calls[0][1]["name"], "Background Kanban Update")
        self.assertEqual(update_calls[1][0], "https://discord.com/api/v10/channels/info-1/messages")


def _run_discord_script(
    payload: dict[str, object],
    *,
    fail_forum_400: bool = False,
) -> list[tuple[str, dict[str, object], str]]:
    calls: list[tuple[str, dict[str, object], str]] = []

    class _FakeResp:
        def __init__(self, body: dict[str, object]) -> None:
            self._body = json.dumps(body).encode("utf-8")

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def read(self) -> bytes:
            return self._body

    def fake_urlopen(req: object, timeout: float = 10) -> _FakeResp:
        url = getattr(req, "full_url")
        body = json.loads(getattr(req, "data").decode("utf-8"))
        if fail_forum_400 and url.endswith("/channels/info-1/threads"):
            calls.append((url, body, ""))
            raise urllib.error.HTTPError(url, 400, "Bad Request", None, None)
        if url.endswith("/channels/info-1/threads"):
            resp_body: dict[str, object] = {"id": "thread-forum-1"}
        elif url.endswith("/channels/info-1/messages"):
            resp_body = {"id": "msg-1"}
        else:
            resp_body = {"id": "thread-text-1"}
        calls.append((url, body, str(resp_body["id"])))
        return _FakeResp(resp_body)

    stdout_buf = io.StringIO()
    with (
        mock.patch.dict(
            "os.environ",
            {"DISCORD_BOT_TOKEN": "bot-tok", "DISCORD_CHANNEL_INFO_ID": "info-1"},
            clear=False,
        ),
        mock.patch("sys.stdin", io.StringIO(json.dumps(payload))),
        mock.patch("sys.stdout", stdout_buf),
        mock.patch("urllib.request.urlopen", side_effect=fake_urlopen),
    ):
        exec(compile(_DISCORD_INLINE_SCRIPT, "<discord_inline>", "exec"), {})
    if calls and stdout_buf.getvalue().strip():
        last_url, last_body, _ = calls[-1]
        calls[-1] = (last_url, last_body, stdout_buf.getvalue().strip())
    return calls


if __name__ == "__main__":
    unittest.main()
