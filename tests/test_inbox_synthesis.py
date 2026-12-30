#!/usr/bin/env python3
"""Unit tests for hosts/scripts/inbox_synthesis.py and its systemd units."""

from __future__ import annotations

import contextlib
from datetime import date
import importlib.util
import io
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "hosts" / "scripts" / "inbox_synthesis.py"
SYSTEMD_DIR = REPO_ROOT / "hosts" / "systemd"


def _load_module():
    spec = importlib.util.spec_from_file_location("inbox_synthesis", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


MOD = _load_module()


def _init_vault_repo(vault: Path) -> None:
    (vault / "second-brain" / "00-inbox" / "raw").mkdir(parents=True)
    (vault / "second-brain" / "00-inbox" / "processed").mkdir(parents=True)
    (vault / "second-brain" / "04-references" / "concepts").mkdir(parents=True)
    (vault / "second-brain" / "02-efforts" / "backlog").mkdir(parents=True)
    (vault / "second-brain" / "log.md").write_text(
        "---\ntype: log\nupdated_date: 2026-12-01\n---\n\n# Vault Audit Log\n",
        encoding="utf-8",
    )
    (vault / "second-brain" / "index.md").write_text(
        "---\ntype: index\nupdated_date: 2026-12-01\n---\n\n# Second Brain Index\n",
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Alex Tan",
        "GIT_AUTHOR_EMAIL": "alex@example.invalid",
        "GIT_COMMITTER_NAME": "Alex Tan",
        "GIT_COMMITTER_EMAIL": "alex@example.invalid",
    }
    subprocess.run(["git", "-C", str(vault), "init", "-q"], check=True, env=env)
    subprocess.run(["git", "-C", str(vault), "config", "user.name", "Alex Tan"], check=True)
    subprocess.run(
        ["git", "-C", str(vault), "config", "user.email", "alex@example.invalid"],
        check=True,
    )
    subprocess.run(["git", "-C", str(vault), "add", "second-brain"], check=True, env=env)
    subprocess.run(
        ["git", "-C", str(vault), "commit", "-q", "-m", "init synthetic vault"],
        check=True,
        env=env,
    )


def _write_raw_note(vault: Path, name: str, status: str = "unprocessed") -> Path:
    path = vault / "second-brain" / "00-inbox" / "raw" / name
    path.write_text(
        f"---\ntype: capture\nstatus: {status}\n---\n\nSample raw capture note.\n",
        encoding="utf-8",
    )
    return path


class TestInboxSynthesis(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="test-inbox-synthesis-"))
        self.vault = self.tmpdir / "vault"
        _init_vault_repo(self.vault)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_script_is_executable_and_ascii_only(self) -> None:
        mode = stat.S_IMODE(SCRIPT_PATH.stat().st_mode)
        self.assertEqual(mode & 0o111, 0o111)
        source = SCRIPT_PATH.read_text(encoding="utf-8")
        self.assertTrue(source.isascii())
        self.assertNotIn("\u2014", source)
        self.assertNotIn("\u2013", source)

    def test_empty_inbox_fast_noop(self) -> None:
        _write_raw_note(self.vault, "already-done.md", status="processed")
        agy_calls: list[list[str]] = []
        git_calls: list[list[str]] = []

        def fake_agy(argv, timeout, cwd):
            agy_calls.append(list(argv))
            return MOD.CommandOutput(0, "", "")

        def fake_git(argv, vault):
            git_calls.append(list(argv))
            return MOD.CommandOutput(0, "", "")

        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            result = MOD.synthesize_inbox(
                MOD.SynthesisConfig(vault=self.vault),
                agy_runner=fake_agy,
                git_runner=fake_git,
                today=date(2026, 12, 30),
            )
        self.assertTrue(result.skipped_empty)
        self.assertFalse(result.committed)
        self.assertEqual(result.processed, ())
        self.assertEqual(agy_calls, [])
        self.assertEqual(git_calls, [])
        self.assertTrue(stdout.getvalue().isascii())
        self.assertIn("No unprocessed notes", stdout.getvalue())

    def test_missing_agy_binary_fails_loud_when_pending_note_exists(self) -> None:
        _write_raw_note(self.vault, "idea.md", status="unprocessed")
        with self.assertRaisesRegex(MOD.SynthesisError, "Missing required binary: agy"):
            MOD.synthesize_inbox(
                MOD.SynthesisConfig(vault=self.vault),
                which_fn=lambda _name: None,
            )

    def test_missing_oauth_token_fails_loud_when_pending_note_exists(self) -> None:
        _write_raw_note(self.vault, "idea.md", status="unprocessed")
        empty_cfg = self.tmpdir / "agy-cfg"
        empty_cfg.mkdir()
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONFIG_DIR": str(empty_cfg)}):
            with self.assertRaisesRegex(MOD.SynthesisError, "Missing required agy OAuth token"):
                MOD.synthesize_inbox(
                    MOD.SynthesisConfig(vault=self.vault),
                    which_fn=lambda _name: "/usr/local/bin/agy",
                )

    def test_default_agy_runner_passes_vault_cwd(self) -> None:
        fake_proc = mock.Mock(returncode=0, stdout="ok", stderr="")
        with mock.patch.object(MOD.subprocess, "run", return_value=fake_proc) as mock_run:
            out = MOD._default_agy_runner(["agy", "-p", "hi"], 60, self.vault)
        self.assertEqual(out.returncode, 0)
        self.assertEqual(mock_run.call_args.kwargs["cwd"], self.vault)
        self.assertEqual(mock_run.call_args.kwargs["timeout"], 90)

    def test_synthetic_capture_flow_creates_note_updates_vault_and_commits(self) -> None:
        raw_path = _write_raw_note(self.vault, "2026-12-30-sample.md", status="unprocessed")
        unrelated = self.vault / "second-brain" / "04-references" / "concepts" / "Unrelated.md"
        unrelated.write_text("wip edit\n", encoding="utf-8")
        agy_calls: list[tuple[list[str], Path]] = []
        target_rel = "second-brain/04-references/concepts/Sample Atomic Note.md"

        def fake_agy(argv, timeout, cwd):
            agy_calls.append((list(argv), cwd))
            target = self.vault / target_rel
            target.write_text(
                "---\n"
                "type: concept\n"
                "areas:\n"
                "  - 90-infrastructure\n"
                'description: "Synthetic note created during unit testing."\n'
                "updated_date: 2026-12-30\n"
                "publish: false\n"
                "---\n\n"
                "# Sample Atomic Note\n\n"
                "Linked to [[01-areas/90-infrastructure|90-Infrastructure]].\n",
                encoding="utf-8",
            )
            return MOD.CommandOutput(0, f"Done.\nSYNTHESIZED_PATH: {target_rel}\n", "")

        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            result = MOD.synthesize_inbox(
                MOD.SynthesisConfig(vault=self.vault, model="test-model", timeout=120),
                agy_runner=fake_agy,
                today=date(2026, 12, 30),
            )

        self.assertFalse(result.skipped_empty)
        self.assertTrue(result.committed)
        self.assertEqual(len(result.processed), 1)
        self.assertTrue(stdout.getvalue().isascii())

        self.assertEqual(len(agy_calls), 1)
        cmd, cwd = agy_calls[0]
        self.assertEqual(cwd, self.vault)
        self.assertIn("--no-server", cmd)
        self.assertIn("--mode", cmd)
        self.assertEqual(cmd[cmd.index("--mode") + 1], "auto")
        self.assertIn("--add-dir", cmd)
        self.assertEqual(cmd[cmd.index("--add-dir") + 1], str(self.vault))
        self.assertIn("--print-timeout", cmd)
        self.assertIn("120s", cmd)
        self.assertIn("--model", cmd)
        self.assertIn("test-model", cmd)
        self.assertIn("-p", cmd)

        self.assertFalse(raw_path.exists())
        processed_path = self.vault / "second-brain" / "00-inbox" / "processed" / raw_path.name
        self.assertTrue(processed_path.is_file())
        processed_text = processed_path.read_text(encoding="utf-8")
        self.assertIn("status: processed", processed_text)
        self.assertIn("processed_date: 2026-12-30", processed_text)
        self.assertIn("[[04-references/concepts/Sample Atomic Note]]", processed_text)

        log_text = (self.vault / "second-brain" / "log.md").read_text(encoding="utf-8")
        self.assertIn("updated_date: 2026-12-30", log_text)
        self.assertIn("## 2026-12-30 - Inbox Synthesis", log_text)
        self.assertIn("[[04-references/concepts/Sample Atomic Note]]", log_text)

        index_text = (self.vault / "second-brain" / "index.md").read_text(encoding="utf-8")
        self.assertIn("updated_date: 2026-12-30", index_text)

        git_log = subprocess.run(
            ["git", "-C", str(self.vault), "log", "-n", "1", "--format=%s"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(git_log.stdout.strip(), "chore(vault): synthesize 1 inbox note(s) (2026-12-30)")

        git_status = subprocess.run(
            ["git", "-C", str(self.vault), "status", "-s"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(
            git_status.stdout.strip(),
            "?? second-brain/04-references/concepts/Unrelated.md",
        )

    def test_tracked_raw_note_deletion_is_committed(self) -> None:
        raw_path = _write_raw_note(self.vault, "2026-12-30-tracked.md", status="unprocessed")
        subprocess.run(["git", "-C", str(self.vault), "add", str(raw_path)], check=True)
        subprocess.run(
            ["git", "-C", str(self.vault), "commit", "-q", "-m", "track raw capture"],
            check=True,
        )
        target_rel = "second-brain/04-references/concepts/Tracked Note.md"

        def fake_agy(_argv, _timeout, _cwd):
            (self.vault / target_rel).write_text(
                "---\ntype: concept\nareas: [90-infrastructure]\ndescription: tracked test\n---\n\nBody.\n",
                encoding="utf-8",
            )
            return MOD.CommandOutput(0, f"SYNTHESIZED_PATH: {target_rel}\n", "")

        with contextlib.redirect_stdout(io.StringIO()):
            result = MOD.synthesize_inbox(
                MOD.SynthesisConfig(vault=self.vault),
                agy_runner=fake_agy,
                today=date(2026, 12, 30),
            )
        self.assertTrue(result.committed)
        git_status = subprocess.run(
            ["git", "-C", str(self.vault), "status", "-s"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(git_status.stdout.strip(), "")

    def test_dry_run_skips_agy_writes_and_commits(self) -> None:
        raw_path = _write_raw_note(self.vault, "pending.md", status="unprocessed")
        agy_calls: list[list[str]] = []
        git_calls: list[list[str]] = []

        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            result = MOD.synthesize_inbox(
                MOD.SynthesisConfig(vault=self.vault, dry_run=True),
                agy_runner=lambda argv, _timeout, _cwd: agy_calls.append(list(argv)) or MOD.CommandOutput(0, "", ""),
                git_runner=lambda argv, _vault: git_calls.append(list(argv)) or MOD.CommandOutput(0, "", ""),
                today=date(2026, 12, 30),
            )
        self.assertTrue(result.dry_run)
        self.assertFalse(result.committed)
        self.assertEqual(agy_calls, [])
        self.assertEqual(git_calls, [])
        self.assertTrue(raw_path.is_file())
        self.assertIn("DRY RUN", stdout.getvalue())
        self.assertTrue(stdout.getvalue().isascii())

    def test_rejects_missing_target_or_forbidden_dash_or_missing_metadata(self) -> None:
        raw_path = _write_raw_note(self.vault, "bad.md", status="unprocessed")
        cases = [
            ("missing_marker", lambda: MOD.CommandOutput(0, "no marker here\n", ""), "did not contain"),
            (
                "outside_allowed",
                lambda: MOD.CommandOutput(0, "SYNTHESIZED_PATH: Forge/odin/README.md\n", ""),
                "outside allowed folders",
            ),
            (
                "missing_file",
                lambda: MOD.CommandOutput(
                    0, "SYNTHESIZED_PATH: second-brain/04-references/concepts/Missing.md\n", ""
                ),
                "missing on disk",
            ),
        ]
        for label, runner_out, err_match in cases:
            with self.subTest(case=label):
                with self.assertRaisesRegex(MOD.SynthesisError, err_match):
                    MOD.synthesize_inbox(
                        MOD.SynthesisConfig(vault=self.vault),
                        agy_runner=lambda _argv, _timeout, _cwd, fn=runner_out: fn(),
                        today=date(2026, 12, 30),
                    )
                self.assertTrue(raw_path.is_file())

        bad_target = self.vault / "second-brain" / "04-references" / "concepts" / "DashNote.md"
        bad_target.write_text(
            "---\ntype: concept\nareas: [90-infrastructure]\ndescription: bad\n---\n\nEm dash \u2014 here.\n",
            encoding="utf-8",
        )
        with self.assertRaisesRegex(MOD.SynthesisError, "forbidden dash"):
            MOD.synthesize_inbox(
                MOD.SynthesisConfig(vault=self.vault),
                agy_runner=lambda _argv, _timeout, _cwd: MOD.CommandOutput(
                    0,
                    "SYNTHESIZED_PATH: second-brain/04-references/concepts/DashNote.md\n",
                    "",
                ),
                today=date(2026, 12, 30),
            )
        self.assertTrue(raw_path.is_file())

        for label, areas_block in (
            ("empty_scalar", "areas:\n"),
            ("empty_brackets", "areas: []\n"),
            ("whitespace_brackets", "areas: [  ]\n"),
            ("empty_list", "areas:\nupdated_date: 2026-12-30\n"),
        ):
            with self.subTest(case=label):
                empty_area_note = self.vault / "second-brain" / "04-references" / "concepts" / "EmptyAreas.md"
                empty_area_note.write_text(
                    f"---\ntype: concept\n{areas_block}description: test\n---\n\nBody.\n",
                    encoding="utf-8",
                )
                with self.assertRaisesRegex(MOD.SynthesisError, "non-empty areas"):
                    MOD.synthesize_inbox(
                        MOD.SynthesisConfig(vault=self.vault),
                        agy_runner=lambda _argv, _timeout, _cwd: MOD.CommandOutput(
                            0,
                            "SYNTHESIZED_PATH: second-brain/04-references/concepts/EmptyAreas.md\n",
                            "",
                        ),
                        today=date(2026, 12, 30),
                    )
                self.assertTrue(raw_path.is_file())

    def test_prompt_restricts_to_native_tools_and_no_shell(self) -> None:
        prompt = MOD._build_agy_prompt("second-brain/00-inbox/raw/sample.md", "2026-12-30")
        self.assertIn("Use only read_file, write_file, and qmd MCP tools", prompt)
        self.assertIn("do not run shell commands or edit git state", prompt)

    def test_missing_marker_surfaces_truncated_ascii_stderr(self) -> None:
        raw_path = _write_raw_note(self.vault, "denied.md", status="unprocessed")
        long_stderr = "Permission denied for tool Bash \u2014 " + ("x" * 350)
        with self.assertRaises(MOD.SynthesisError) as ctx:
            MOD.synthesize_inbox(
                MOD.SynthesisConfig(vault=self.vault),
                agy_runner=lambda _argv, _timeout, _cwd: MOD.CommandOutput(0, "", long_stderr),
                today=date(2026, 12, 30),
            )
        msg = str(ctx.exception)
        self.assertIn("did not contain SYNTHESIZED_PATH:", msg)
        self.assertIn("stderr: Permission denied for tool Bash", msg)
        self.assertTrue(msg.isascii())
        self.assertTrue(msg.endswith("...)"))
        self.assertLessEqual(len(msg.split("stderr: ", 1)[1].removesuffix(")")), 300)
        self.assertTrue(raw_path.is_file())

    def test_inbox_synthesis_systemd_units_match_contract(self) -> None:
        service_text = (SYSTEMD_DIR / "odin-inbox-synthesis.service").read_text(encoding="utf-8")
        timer_text = (SYSTEMD_DIR / "odin-inbox-synthesis.timer").read_text(encoding="utf-8")
        for expected in (
            "Type=oneshot",
            "User=raymund",
            "Group=raymund",
            "WorkingDirectory=/opt/atlas/vault",
            "Environment=HOME=/home/raymund",
            "Environment=PATH=/home/raymund/.local/bin:/usr/local/bin:/usr/bin:/bin",
            "Environment=ANTIGRAVITY_CONFIG_DIR=/home/raymund/.gemini/antigravity-cli",
            "ExecStart=/usr/local/bin/odin-inbox-synthesis",
            "TimeoutStartSec=600",
        ):
            self.assertIn(expected, service_text)
        for expected in (
            "OnCalendar=*-*-* 22:30:00",
            "RandomizedDelaySec=5m",
            "Persistent=true",
            "WantedBy=timers.target",
        ):
            self.assertIn(expected, timer_text)


if __name__ == "__main__":
    unittest.main()
