"""Port protocols and stdlib adapters for Antigravity hub, Discord, transcript, and clock."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from yggdrasil_os.kanban.models import ConversationSnapshot, HubEndpoint

_DISCORD_INLINE_SCRIPT = """
import json, os, sys, urllib.error, urllib.request

payload = json.load(sys.stdin)
token = os.environ["DISCORD_BOT_TOKEN"]
info_id = os.environ["DISCORD_CHANNEL_INFO_ID"]
headers = {
    "Authorization": f"Bot {token}",
    "Content-Type": "application/json",
    "User-Agent": "Yggdrasil-Kanban/1.0 (DiscordBot)",
}

def post_json(url, data):
    req = urllib.request.Request(
        url,
        data=json.dumps(data).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))

action = payload["action"]
content = str(payload["body"])[:2000]
if action == "create_thread":
    title = str(payload["title"])[:100]
    try:
        thread = post_json(
            f"https://discord.com/api/v10/channels/{info_id}/threads",
            {
                "name": title,
                "auto_archive_duration": 1440,
                "message": {"content": content},
            },
        )
    except urllib.error.HTTPError as exc:
        if exc.code != 400:
            raise
        msg = post_json(
            f"https://discord.com/api/v10/channels/{info_id}/messages",
            {"content": content},
        )
        msg_id = msg["id"]
        thread = post_json(
            f"https://discord.com/api/v10/channels/{info_id}/messages/{msg_id}/threads",
            {"name": title, "auto_archive_duration": 1440},
        )
    print(thread["id"])
elif action == "post_update":
    thread_id = str(payload.get("thread_id") or "").strip()
    if thread_id:
        post_json(
            f"https://discord.com/api/v10/channels/{thread_id}/messages",
            {"content": content},
        )
    else:
        try:
            post_json(
                f"https://discord.com/api/v10/channels/{info_id}/threads",
                {
                    "name": "Background Kanban Update",
                    "auto_archive_duration": 1440,
                    "message": {"content": content},
                },
            )
        except urllib.error.HTTPError as exc:
            if exc.code != 400:
                raise
            post_json(
                f"https://discord.com/api/v10/channels/{info_id}/messages",
                {"content": content},
            )
else:
    raise SystemExit(f"Unsupported Discord action: {action}")
"""


class HubPort(Protocol):
    """Port for discovering and invoking a local Antigravity hub."""

    def discover_hub(self) -> HubEndpoint | None:
        """Return a live hub endpoint or None when no hub is running."""

    def resolve_project_id(self, configured_project_id: str, vault_root: Path) -> str:
        """Return explicit project ID or discover matching writable Vault project."""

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
        """Create and launch a new conversation on the hub."""

    def get_conversation(
        self,
        endpoint: HubEndpoint,
        conversation_id: str,
    ) -> ConversationSnapshot:
        """Fetch current state for an existing conversation."""


class DiscordThreadPort(Protocol):
    """Port for creating and updating per-ticket Discord #info threads."""

    def create_ticket_thread(self, title: str, body: str) -> str:
        """Post initial #info message, open thread, and return thread ID."""

    def post_thread_update(self, thread_id: str, body: str) -> None:
        """Post update to thread_id, falling back to #info when empty."""


class TranscriptPort(Protocol):
    """Port for reading error diagnostics from Antigravity transcript logs."""

    def read_last_error(self, conversation_id: str) -> str:
        """Return the last ERROR message from conversation transcript or empty."""


class ClockPort(Protocol):
    """Port for UTC timestamps and Auckland calendar dates."""

    def now_utc(self) -> datetime:
        """Return current timezone-aware UTC datetime."""

    def today_auckland(self) -> str:
        """Return current YYYY-MM-DD date string in Pacific/Auckland."""


class SystemClockAdapter:
    """Production ClockPort using Python stdlib datetime and zoneinfo."""

    _tz = ZoneInfo("Pacific/Auckland")

    def now_utc(self) -> datetime:
        return datetime.now(timezone.utc)

    def today_auckland(self) -> str:
        return datetime.now(self._tz).strftime("%Y-%m-%d")


class LocalBrainTranscriptAdapter:
    """Read tail errors from Antigravity brain transcript.jsonl logs."""

    def __init__(self, brain_dir: Path, max_tail_bytes: int = 65536) -> None:
        self._brain_dir = brain_dir
        self._max_tail_bytes = max_tail_bytes

    def read_last_error(self, conversation_id: str) -> str:
        if not conversation_id.strip():
            return ""
        log_path = (
            self._brain_dir
            / conversation_id.strip()
            / ".system_generated"
            / "logs"
            / "transcript.jsonl"
        )
        if not log_path.is_file():
            return ""
        lines = _read_tail_lines(log_path, self._max_tail_bytes)
        for line in reversed(lines):
            parsed = _parse_json_line(line)
            if parsed is not None and parsed.get("status") == "ERROR":
                detail = parsed.get("error") or parsed.get("content") or ""
                if isinstance(detail, str) and detail.strip():
                    return detail.strip()
        return ""


class LocalAgyHubAdapter:
    """Discover local Antigravity hub daemons and invoke ConversationService RPCs."""

    def __init__(
        self,
        daemon_dir: Path,
        projects_dir: Path,
        *,
        timeout_seconds: float = 10.0,
        pid_alive_fn: Callable[[int], bool] | None = None,
        rpc_fn: Callable[[HubEndpoint, str, dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self._daemon_dir = daemon_dir
        self._projects_dir = projects_dir
        self._timeout_seconds = timeout_seconds
        self._pid_alive_fn = pid_alive_fn or _is_pid_alive
        self._rpc_fn = rpc_fn

    def discover_hub(self) -> HubEndpoint | None:
        if not self._daemon_dir.is_dir():
            return None
        for hub_file in sorted(self._daemon_dir.glob("hub_*.json")):
            endpoint = _parse_hub_file(hub_file)
            if endpoint is None:
                continue
            if self._pid_alive_fn(endpoint.pid):
                return endpoint
        return None

    def resolve_project_id(self, configured_project_id: str, vault_root: Path) -> str:
        explicit = configured_project_id.strip()
        if explicit:
            return explicit
        if not self._projects_dir.is_dir():
            raise RuntimeError(f"Projects directory not found: {self._projects_dir}")
        target_uri = vault_root.resolve().as_uri().rstrip("/")
        candidates: list[tuple[int, int, str]] = []
        for project_file in sorted(self._projects_dir.glob("*.json")):
            scored = _score_project_file(project_file, target_uri)
            if scored is not None:
                candidates.append(scored)
        if not candidates:
            raise RuntimeError(
                f"No writable Antigravity project found for {target_uri} in {self._projects_dir}"
            )
        candidates.sort()
        return candidates[0][2]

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
        payload = {
            "projectId": project_id,
            "title": title,
            "tags": list(tags),
            "model": model,
            "prompt": [{"text": prompt_text}],
        }
        response = self._call_rpc(endpoint, "CreateConversation", payload)
        return _parse_conversation_snapshot(response, require_id=True)

    def get_conversation(
        self,
        endpoint: HubEndpoint,
        conversation_id: str,
    ) -> ConversationSnapshot:
        response = self._call_rpc(
            endpoint,
            "GetConversation",
            {"conversationId": conversation_id},
        )
        return _parse_conversation_snapshot(
            response,
            fallback_id=conversation_id,
            require_id=False,
        )

    def _call_rpc(
        self,
        endpoint: HubEndpoint,
        method: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        if self._rpc_fn is not None:
            return self._rpc_fn(endpoint, method, payload)
        return _post_hub_rpc(endpoint, method, payload, self._timeout_seconds)


class IrisExecDiscordAdapter:
    """Relay Discord #info thread updates via the running iris_iris container."""

    def __init__(
        self,
        *,
        container_filter: str = "iris_iris",
        docker_bin: str = "docker",
        ps_timeout_seconds: float = 5.0,
        exec_timeout_seconds: float = 15.0,
    ) -> None:
        self._container_filter = container_filter
        self._docker_bin = docker_bin
        self._ps_timeout_seconds = ps_timeout_seconds
        self._exec_timeout_seconds = exec_timeout_seconds

    def create_ticket_thread(self, title: str, body: str) -> str:
        output = self._run_in_iris(
            {"action": "create_thread", "title": title, "body": body}
        )
        thread_id = output.strip().splitlines()[-1].strip() if output.strip() else ""
        if not thread_id:
            raise RuntimeError("Iris Discord adapter returned an empty thread_id")
        return thread_id

    def post_thread_update(self, thread_id: str, body: str) -> None:
        self._run_in_iris(
            {"action": "post_update", "thread_id": thread_id, "body": body}
        )

    def _find_container_id(self) -> str:
        completed = subprocess.run(
            [
                self._docker_bin,
                "ps",
                "-q",
                "-f",
                f"name={self._container_filter}",
                "-f",
                "status=running",
            ],
            capture_output=True,
            text=True,
            timeout=self._ps_timeout_seconds,
            check=False,
        )
        if completed.returncode != 0:
            detail = completed.stderr.strip() or f"exit {completed.returncode}"
            raise RuntimeError(f"Failed to query {self._container_filter} container: {detail}")
        lines = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
        if not lines:
            raise RuntimeError(
                f"No running {self._container_filter} container found for Discord relay"
            )
        return lines[0]

    def _run_in_iris(self, payload: Mapping[str, Any]) -> str:
        cid = self._find_container_id()
        completed = subprocess.run(
            [self._docker_bin, "exec", "-i", cid, "python3", "-c", _DISCORD_INLINE_SCRIPT],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=self._exec_timeout_seconds,
            check=False,
        )
        if completed.returncode != 0:
            detail = completed.stderr.strip() or completed.stdout.strip() or f"exit {completed.returncode}"
            raise RuntimeError(f"Discord relay via {self._container_filter} failed: {detail}")
        return completed.stdout


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _parse_hub_file(path: Path) -> HubEndpoint | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    pid = raw.get("pid")
    http_port = raw.get("httpPort")
    csrf_token = raw.get("csrfToken")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    if not isinstance(http_port, int) or isinstance(http_port, bool) or http_port <= 0:
        return None
    if not isinstance(csrf_token, str) or not csrf_token.strip():
        return None
    return HubEndpoint(
        pid=pid,
        http_port=http_port,
        csrf_token=csrf_token,
        source_path=path,
    )


def _score_project_file(path: Path, target_uri: str) -> tuple[int, int, str] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    project_id = raw.get("id")
    if not isinstance(project_id, str) or not project_id.strip():
        return None
    resources = (raw.get("projectResources") or {}).get("resources")
    if not isinstance(resources, list):
        return None
    matching_writable = 0
    total_writable = 0
    for item in resources:
        if not isinstance(item, dict):
            continue
        git_folder = item.get("gitFolder")
        if not isinstance(git_folder, dict) or not bool(git_folder.get("allowWrite")):
            continue
        total_writable += 1
        folder_uri = str(git_folder.get("folderUri", "")).rstrip("/")
        if folder_uri == target_uri:
            matching_writable += 1
    if matching_writable == 0:
        return None
    return (-matching_writable, -total_writable, project_id.strip())


def _post_hub_rpc(
    endpoint: HubEndpoint,
    method: str,
    payload: dict[str, Any],
    timeout_seconds: float,
) -> dict[str, Any]:
    url = f"http://127.0.0.1:{endpoint.http_port}/product.v1.ConversationService/{method}"
    req = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": endpoint.csrf_token,
        },
        method="POST",
    )
    try:
        with urlopen(req, timeout=timeout_seconds) as resp:
            body = resp.read().decode("utf-8")
    except HTTPError as exc:
        raise RuntimeError(f"Hub {method} failed with HTTP {exc.code}") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"Hub {method} connection error: {exc}") from exc
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Hub {method} returned invalid JSON") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError(f"Hub {method} returned non-object payload")
    return parsed


def _parse_conversation_snapshot(
    response: dict[str, Any],
    *,
    fallback_id: str = "",
    require_id: bool,
) -> ConversationSnapshot:
    conv = response.get("conversation", response)
    if not isinstance(conv, dict):
        raise RuntimeError("ConversationService response missing conversation object")
    cid = str(conv.get("id") or fallback_id).strip()
    if require_id and not cid:
        raise RuntimeError("ConversationService response missing conversation id")
    state = conv.get("state")
    state_dict = state if isinstance(state, dict) else {}
    return ConversationSnapshot(
        conversation_id=cid,
        run_state=str(state_dict.get("runState", "")).strip(),
        update_time=str(state_dict.get("updateTime", "")).strip(),
    )


def _read_tail_lines(path: Path, max_bytes: int) -> list[str]:
    size = path.stat().st_size
    with path.open("rb") as fh:
        if size > max_bytes:
            fh.seek(size - max_bytes)
            chunk = fh.read()
            lines = chunk.decode("utf-8", errors="replace").splitlines()
            return lines[1:] if len(lines) > 1 else lines
        return fh.read().decode("utf-8", errors="replace").splitlines()


def _parse_json_line(line: str) -> dict[str, Any] | None:
    stripped = line.strip()
    if not stripped:
        return None
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None
