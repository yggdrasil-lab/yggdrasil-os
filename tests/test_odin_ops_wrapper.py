#!/usr/bin/env python3
"""Unit tests for hosts/scripts/odin-ops-run.sh and odin-ops systemd units."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
WRAPPER_SCRIPT = REPO_ROOT / "hosts" / "scripts" / "odin-ops-run.sh"
SYSTEMD_DIR = REPO_ROOT / "hosts" / "systemd"


class TestOdinOpsWrapper(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="test-odin-ops-wrapper-"))
        self.fake_docker = self.tmpdir / "fake-docker"
        self.state_file = self.tmpdir / "state.json"
        self.log_file = self.tmpdir / "calls.jsonl"
        self.stdin_file = self.tmpdir / "exec_stdin.txt"
        self.vault_dir = self.tmpdir / "vault"
        self.odin_dir = self.tmpdir / "odin"
        self.odin_dir.mkdir(parents=True)
        self._write_fake_docker()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_fake_docker(self) -> None:
        self.fake_docker.write_text(
            "#!/usr/bin/env python3\n"
            "import json\n"
            "import os\n"
            "import sys\n"
            "from pathlib import Path\n"
            "\n"
            "state_file = Path(os.environ['FAKE_DOCKER_STATE'])\n"
            "log_file = Path(os.environ['FAKE_DOCKER_LOG'])\n"
            "stdin_file = Path(os.environ['FAKE_DOCKER_STDIN'])\n"
            "args = sys.argv[1:]\n"
            "with log_file.open('a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps(args) + '\\n')\n"
            "state = json.loads(state_file.read_text(encoding='utf-8'))\n"
            "if args[:1] == ['ps']:\n"
            "    responses = state.get('ps_responses', [])\n"
            "    idx = state.get('ps_calls', 0)\n"
            "    state['ps_calls'] = idx + 1\n"
            "    state_file.write_text(json.dumps(state), encoding='utf-8')\n"
            "    entry = responses[idx] if idx < len(responses) else {'rc': 0, 'stdout': ''}\n"
            "    sys.stdout.write(entry.get('stdout', ''))\n"
            "    sys.stderr.write(entry.get('stderr', ''))\n"
            "    sys.exit(entry.get('rc', 0))\n"
            "if args[:2] == ['service', 'ls']:\n"
            "    entry = state.get('service_ls', {'rc': 0, 'stdout': ''})\n"
            "    sys.stdout.write(entry.get('stdout', ''))\n"
            "    sys.stderr.write(entry.get('stderr', ''))\n"
            "    sys.exit(entry.get('rc', 0))\n"
            "if args[:2] == ['network', 'inspect']:\n"
            "    entry = state.get('network_inspect', {'rc': 0, 'stdout': '[]'})\n"
            "    sys.stdout.write(entry.get('stdout', ''))\n"
            "    sys.stderr.write(entry.get('stderr', ''))\n"
            "    sys.exit(entry.get('rc', 0))\n"
            "if args[:1] == ['exec']:\n"
            "    if '-i' in args:\n"
            "        stdin_file.write_text(sys.stdin.read(), encoding='utf-8')\n"
            "    sys.stdout.write('fake-odin-ops-ok\\n')\n"
            "    sys.exit(0)\n"
            "sys.exit(2)\n",
            encoding="utf-8",
        )
        self.fake_docker.chmod(0o755)

    def _set_state(self, payload: dict[str, object]) -> None:
        base: dict[str, object] = {
            "ps_calls": 0,
            "ps_responses": [{"rc": 0, "stdout": "cid-ops-001\n"}],
            "service_ls": {
                "rc": 0,
                "stdout": json.dumps({"Name": "odin_ops", "Replicas": "1/1"}) + "\n",
            },
            "network_inspect": {
                "rc": 0,
                "stdout": json.dumps([{"Name": "aether-net", "Containers": {}}]),
            },
        }
        base.update(payload)
        self.state_file.write_text(json.dumps(base), encoding="utf-8")

    def _read_calls(self) -> list[list[str]]:
        if not self.log_file.exists():
            return []
        return [json.loads(line) for line in self.log_file.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "DOCKER_BIN": str(self.fake_docker),
            "FAKE_DOCKER_STATE": str(self.state_file),
            "FAKE_DOCKER_LOG": str(self.log_file),
            "FAKE_DOCKER_STDIN": str(self.stdin_file),
            "VAULT_PATH": str(self.vault_dir),
            "ODIN_ROOT": str(self.odin_dir),
            "ODIN_OPS_WAIT_RETRIES": "2",
            "ODIN_OPS_WAIT_SLEEP": "0",
        }
        if extra:
            env.update(extra)
        return env

    def _init_git_repo_with_commits(self, repo_name: str) -> None:
        repo = self.vault_dir / "Forge" / repo_name
        repo.mkdir(parents=True)
        base_env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Alex Tan",
            "GIT_AUTHOR_EMAIL": "alex@example.invalid",
            "GIT_COMMITTER_NAME": "Alex Tan",
            "GIT_COMMITTER_EMAIL": "alex@example.invalid",
        }
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, env=base_env)
        (repo / "old.txt").write_text("old\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "old.txt"], check=True, env=base_env)
        old_env = {
            **base_env,
            "GIT_AUTHOR_DATE": "2020-01-01T00:00:00+00:00",
            "GIT_COMMITTER_DATE": "2020-01-01T00:00:00+00:00",
        }
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "old commit"], check=True, env=old_env)
        (repo / "recent.txt").write_text("new\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "recent.txt"], check=True, env=base_env)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "recent synthetic commit"], check=True, env=base_env)

    def test_wrapper_is_executable_and_valid_bash(self) -> None:
        mode = stat.S_IMODE(WRAPPER_SCRIPT.stat().st_mode)
        self.assertEqual(mode & 0o111, 0o111)
        res = subprocess.run(["bash", "-n", str(WRAPPER_SCRIPT)], capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_invalid_or_missing_job_exits_two_without_docker(self) -> None:
        self._set_state({})
        for args in ([], ["unknown-job"], ["morning-copilot"]):
            with self.subTest(args=args):
                res = subprocess.run(
                    [str(WRAPPER_SCRIPT), *args],
                    env=self._env(),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(res.returncode, 2)
                self.assertIn("Usage: odin-ops-run", res.stderr)
                self.assertEqual(self._read_calls(), [])

    def test_executive_briefing_sends_telemetry_json_without_commits(self) -> None:
        self._init_git_repo_with_commits("sample-repo")
        self._set_state({})
        res = subprocess.run(
            [str(WRAPPER_SCRIPT), "executive-briefing", "--dry-run"],
            env=self._env(),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        calls = self._read_calls()
        self.assertEqual(calls[0], ["ps", "-q", "-f", "name=odin_ops", "-f", "status=running"])
        self.assertEqual(calls[1], ["service", "ls", "--format", "{{json .}}"])
        self.assertEqual(calls[2], ["network", "inspect", "-v", "aether-net"])
        self.assertEqual(
            calls[3],
            [
                "exec",
                "-i",
                "cid-ops-001",
                "python3",
                "/app/ops/run_job.py",
                "executive-briefing",
                "--host-telemetry-stdin",
                "--dry-run",
            ],
        )
        payload = json.loads(self.stdin_file.read_text(encoding="utf-8"))
        self.assertIn("collected_at", payload)
        self.assertEqual(payload["docker_services"], [{"Name": "odin_ops", "Replicas": "1/1"}])
        self.assertEqual(payload["aether_net_inspect"], [{"Name": "aether-net", "Containers": {}}])
        self.assertEqual(payload["forge_commits_24h"], [])
        mounts = {entry["mount"]: entry for entry in payload["disk_usage"]}
        self.assertIn("/", mounts)
        self.assertIn(str(self.odin_dir), mounts)
        for key in ("total_bytes", "used_bytes", "free_bytes", "percent_used"):
            self.assertIn(key, mounts["/"])

    def test_daily_briefing_includes_recent_forge_commits_only(self) -> None:
        self._init_git_repo_with_commits("sample-repo")
        self._set_state({})
        res = subprocess.run(
            [str(WRAPPER_SCRIPT), "daily-briefing"],
            env=self._env(),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        payload = json.loads(self.stdin_file.read_text(encoding="utf-8"))
        commits = payload["forge_commits_24h"]
        self.assertEqual(len(commits), 1)
        self.assertEqual(commits[0]["repo"], "sample-repo")
        self.assertEqual(commits[0]["subject"], "recent synthetic commit")
        self.assertTrue(len(commits[0]["sha"]) == 40)
        self.assertIn("T", commits[0]["author_date"])

    def test_topic_watch_and_backlog_triage_skip_telemetry(self) -> None:
        for job in ("topic-watch", "backlog-triage"):
            with self.subTest(job=job):
                self.log_file.unlink(missing_ok=True)
                self._set_state({})
                res = subprocess.run(
                    [str(WRAPPER_SCRIPT), job, "--dry-run"],
                    env=self._env(),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(
                    self._read_calls(),
                    [
                        ["ps", "-q", "-f", "name=odin_ops", "-f", "status=running"],
                        ["exec", "cid-ops-001", "python3", "/app/ops/run_job.py", job, "--dry-run"],
                    ],
                )

    def test_missing_container_retries_and_fails_loudly(self) -> None:
        self._set_state({"ps_responses": [{"rc": 0, "stdout": ""}]})
        res = subprocess.run(
            [str(WRAPPER_SCRIPT), "topic-watch"],
            env=self._env({"ODIN_OPS_WAIT_RETRIES": "1"}),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 1)
        self.assertIn("odin_ops", res.stderr)
        self.assertIn("timeout 5 docker service ps odin_ops", res.stderr)
        self.assertEqual(len(self._read_calls()), 2)

    def test_telemetry_failure_aborts_before_docker_exec(self) -> None:
        self._set_state({"network_inspect": {"rc": 1, "stderr": "network missing"}})
        res = subprocess.run(
            [str(WRAPPER_SCRIPT), "daily-briefing"],
            env=self._env(),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 1)
        self.assertIn("network missing", res.stderr)
        self.assertFalse(any(call[0] == "exec" for call in self._read_calls()))

    def test_systemd_units_match_contract(self) -> None:
        specs = (
            ("odin-executive-briefing", "executive-briefing", "*-*-* 06:15:00"),
            ("odin-daily-briefing", "daily-briefing", "*-*-* 10:00:00"),
            ("odin-topic-watch", "topic-watch", "Mon *-*-* 09:00:00"),
            ("odin-backlog-triage", "backlog-triage", "*-*-01 09:00:00"),
        )
        for unit_base, job, schedule in specs:
            with self.subTest(unit=unit_base):
                service_text = (SYSTEMD_DIR / f"{unit_base}.service").read_text(encoding="utf-8")
                timer_text = (SYSTEMD_DIR / f"{unit_base}.timer").read_text(encoding="utf-8")
                for expected in (
                    "Type=oneshot",
                    "After=docker.service",
                    "Wants=docker.service",
                    f"ExecStart=/usr/local/bin/odin-ops-run {job}",
                    "TimeoutStartSec=600",
                ):
                    self.assertIn(expected, service_text)
                for expected in (
                    f"OnCalendar={schedule}",
                    "Persistent=true",
                    "WantedBy=timers.target",
                ):
                    self.assertIn(expected, timer_text)


if __name__ == "__main__":
    unittest.main()
