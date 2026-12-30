#!/usr/bin/env python3
"""Unit and smoke tests for yggdrasil_os provisioning and zero-clone shims."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import pty
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from yggdrasil_os import (  # noqa: E402
    AssetFetchError,
    CommandResult,
    LocalOrRemoteAssetFetcher,
    ManifestError,
    ProvisionContext,
    ReleaseBinarySpec,
    WAIT_FOR_NETWORK_CONF,
    fetch_url_bytes,
    fix_docker_dns_boot,
    install_cleanup_timer,
    install_startup_service,
    load_manifest,
    provision_host,
)
from yggdrasil_os.cli import main as cli_main  # noqa: E402
from yggdrasil_os.manifest import HostManifest, SystemdSpec, load_manifest_file  # noqa: E402

SHIM_SCRIPTS = (
    REPO_ROOT / "hosts" / "setup_gaia.sh",
    REPO_ROOT / "hosts" / "setup_muspelheim.sh",
    REPO_ROOT / "maintenance" / "install_cleanup_timer.sh",
    REPO_ROOT / "swarm" / "install_startup_service.sh",
    REPO_ROOT / "network" / "fix_docker_dns_boot.sh",
)

EXPECTED_TURNKEY_SYMLINKS = {
    "morning-copilot": "Forge/odin/ops/scripts/morning_copilot_aggregator.py",
    "mimir-code": "Forge/odin/ops/scripts/mimir_code_graph.py",
    "forseti-visual-gatekeeper": ".agents/plugins/court-of-odin/skills/forge-pr-workflow/scripts/forseti_visual_gatekeeper.py",
    "publish-pwa-visual-review": ".agents/plugins/court-of-odin/skills/forge-pr-workflow/scripts/publish_pwa_visual_review.py",
    "create-forge-pr": ".agents/plugins/court-of-odin/skills/forge-pr-workflow/scripts/create_forge_pr.py",
    "verify-forge-pr": ".agents/plugins/court-of-odin/skills/forge-pr-workflow/scripts/verify_forge_pr.py",
    "forge-ship": ".agents/plugins/court-of-odin/skills/forge-pr-workflow/scripts/forge_ship.py",
    "forge-merge-verify": ".agents/plugins/court-of-odin/skills/forge-pr-workflow/scripts/forge_merge_verify.py",
    "kratos-workout": ".agents/plugins/court-of-odin/skills/workout/scripts/kratos_workout_cli.py",
    "romm-manage": ".agents/plugins/court-of-odin/skills/romm-ops/scripts/romm_manage.py",
    "safe-docker-run": ".agents/plugins/court-of-odin/skills/gaia-host-ops/scripts/safe_docker_run.py",
    "huginn-recon": ".agents/plugins/court-of-odin/skills/fleet/scripts/huginn_recon.py",
    "rollout-convergence-gate": ".agents/plugins/court-of-odin/skills/forge-pr-workflow/scripts/rollout_convergence_gate.py",
    "forseti-diff-bundle": ".agents/plugins/court-of-odin/skills/code-review/scripts/forseti_diff_bundle.py",
}


class FakeCommandRunner:
    """In-memory CommandRunner recording every invocation."""

    def __init__(
        self,
        *,
        available_commands: set[str] | None = None,
        docker_info_rc: int = 0,
        on_call=None,
    ) -> None:
        self.calls: list[tuple[tuple[str, ...], dict[str, str] | None, str | None]] = []
        self.available_commands = (
            {"systemctl", "git", "sudo", "docker", "bash"}
            if available_commands is None
            else available_commands
        )
        self.docker_info_rc = docker_info_rc
        self._on_call = on_call

    def run(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        check: bool = True,
        input_text: str | None = None,
    ) -> CommandResult:
        cmd = tuple(argv)
        env_copy = dict(env) if env is not None else None
        self.calls.append((cmd, env_copy, input_text))
        if self._on_call is not None:
            self._on_call(cmd)
        if cmd[:2] == ("docker", "info"):
            return CommandResult(self.docker_info_rc, "", "")
        if cmd[:2] == ("systemctl", "list-timers"):
            return CommandResult(
                0,
                "NEXT LEFT LAST PASSED UNIT ACTIVATES\n"
                "Mon 03:00 - - - gaia-cleanup.timer gaia-cleanup.service\n",
                "",
            )
        return CommandResult(0, "", "")

    def has_command(self, name: str) -> bool:
        return name in self.available_commands


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return


def _write_executable(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def _build_tar_gz(
    entries: Sequence[tuple[str, bytes | str, str]],
) -> bytes:
    """Build an in-memory tar.gz archive from (name, payload, kind) tuples."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, payload, kind in entries:
            info = tarfile.TarInfo(name=name)
            if kind == "file":
                data = payload if isinstance(payload, bytes) else payload.encode("utf-8")
                info.size = len(data)
                info.mode = 0o755
                tar.addfile(info, io.BytesIO(data))
            elif kind == "dir":
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                tar.addfile(info)
            elif kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = payload if isinstance(payload, str) else payload.decode("utf-8")
                tar.addfile(info)
            elif kind == "hardlink":
                info.type = tarfile.LNKTYPE
                info.linkname = payload if isinstance(payload, str) else payload.decode("utf-8")
                tar.addfile(info)
    return buf.getvalue()


def _make_fake_release_fetcher(
    archive_url: str,
    checksums_url: str,
    archive_bytes: bytes,
    checksums_text: str,
    requested_urls: list[str] | None = None,
):
    responses = {
        archive_url: archive_bytes,
        checksums_url: checksums_text.encode("utf-8"),
    }

    def _fetch(url: str) -> bytes:
        if requested_urls is not None:
            requested_urls.append(url)
        if url not in responses:
            raise AssetFetchError(f"Unexpected URL requested in test: {url}")
        return responses[url]

    return _fetch


EVALUATE_ARCHIVE_URL = (
    "https://github.com/itsmostafa/system-one-connector/releases/download/v0.4.15/evaluate-linux-amd64.tar.gz"
)
EVALUATE_CHECKSUMS_URL = (
    "https://github.com/itsmostafa/system-one-connector/releases/download/v0.4.15/SHA256SUMS.txt"
)


def _gaia_release_fetcher(requested_urls: list[str] | None = None):
    archive = _build_tar_gz([("evaluate", b"#!/bin/sh\necho v0.4.15\n", "file")])
    digest = hashlib.sha256(archive).hexdigest()
    checksums = f"{digest}  evaluate-linux-amd64.tar.gz\n"
    return _make_fake_release_fetcher(
        EVALUATE_ARCHIVE_URL,
        EVALUATE_CHECKSUMS_URL,
        archive,
        checksums,
        requested_urls=requested_urls,
    )


class TestHostProvisioning(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="test-yggdrasil-provision-"))
        self.root_dir = self.tmpdir / "root"
        self.root_dir.mkdir()
        self.fetcher = LocalOrRemoteAssetFetcher(
            repo_root=REPO_ROOT,
            raw_base="https://example.invalid/yggdrasil-os",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _gaia_ctx(self, *, sudo_user: str = "tester") -> ProvisionContext:
        return ProvisionContext(
            repo_root=REPO_ROOT,
            root_dir=self.root_dir,
            raw_base="https://example.invalid/yggdrasil-os",
            sudo_user=sudo_user,
            target_user=sudo_user or "tester",
            target_group="testgrp",
            user_local_bin=self.root_dir / "home" / "tester" / ".local" / "bin",
            central_bin_dir=self.root_dir / "usr" / "local" / "bin",
            vault_path=self.root_dir / "opt" / "atlas" / "vault",
            cleanup_bin_path=self.root_dir / "usr" / "local" / "bin" / "gaia-cleanup.sh",
            cleanup_systemd_dir=self.root_dir / "etc" / "systemd" / "system",
            euid=0,
        )

    def test_gaia_provisioning_enforces_all_invariants(self) -> None:
        ctx = self._gaia_ctx(sudo_user="tester")
        retired_files = [
            self.root_dir / "etc" / "systemd" / "system" / "agy-background-kanban.service",
            self.root_dir / "etc" / "systemd" / "system" / "agy-background-kanban.path",
            self.root_dir / "etc" / "systemd" / "system" / "agy-background-kanban.timer",
            ctx.effective_central_bin_dir / "agy-background-kanban",
            ctx.effective_user_local_bin / "agy-background-kanban",
            self.root_dir / "etc" / "systemd" / "system" / "mnemosyne-dreaming.service",
            self.root_dir / "etc" / "systemd" / "system" / "mnemosyne-dreaming.timer",
            ctx.effective_central_bin_dir / "mnemosyne",
            ctx.effective_central_bin_dir / "mnemosyne-dreaming-run",
            ctx.effective_user_local_bin / "mnemosyne",
            ctx.effective_user_local_bin / "mnemosyne-dreaming",
            ctx.effective_user_local_bin / "mnemosyne-dreaming-run",
            ctx.effective_user_local_bin / "mnemosyne-associative",
            ctx.effective_user_local_bin / "mnemosyne-hygiene-audit",
        ]
        disable_seen_while_present: list[str] = []

        def _record_disable(cmd: tuple[str, ...]) -> None:
            if cmd[:3] == ("systemctl", "disable", "--now"):
                if all(path.exists() for path in retired_files):
                    disable_seen_while_present.append(cmd[3])

        runner = FakeCommandRunner(on_call=_record_disable)

        for path in retired_files:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("retired", encoding="utf-8")

        # Pre-seed deprecated files, Hermes sockets, agy, vault .git, Forge artifacts, stale CLI
        deprecated = self.root_dir / "usr" / "local" / "bin" / "notify-discord.sh"
        deprecated.parent.mkdir(parents=True, exist_ok=True)
        deprecated.write_text("old", encoding="utf-8")
        stale_pruner = self.root_dir / "usr" / "local" / "bin" / "prune-network-endpoints"
        stale_pruner.write_text("old-pruner", encoding="utf-8")

        hermes_dir = self.root_dir / "opt" / "odin" / "hermes"
        hermes_dir.mkdir(parents=True)
        hermes_dir.chmod(0o775)
        sock = hermes_dir / "gateway.sock"
        lock = hermes_dir / "gateway.lock"
        sock.write_text("", encoding="utf-8")
        lock.write_text("", encoding="utf-8")
        sock.chmod(0o644)
        lock.chmod(0o644)

        agy = ctx.effective_user_local_bin / "agy"
        _write_executable(agy, "#!/usr/bin/env bash\n")
        _write_executable(ctx.effective_user_local_bin / "forge-ship", "#!/usr/bin/env bash\n")

        vault_git = ctx.effective_vault_path / ".git"
        vault_git.mkdir(parents=True)
        forge_dist = ctx.effective_vault_path / "Forge" / "plutus" / "web" / "dist"
        forge_dist.mkdir(parents=True)
        vite_stale = ctx.effective_vault_path / "Forge" / "kratos" / "web" / "node_modules" / ".vite_root_owned"
        vite_stale.mkdir(parents=True)
        (vite_stale / "marker").write_text("x", encoding="utf-8")

        with contextlib.redirect_stdout(io.StringIO()):
            provision_host("gaia", ctx, runner, self.fetcher, url_fetcher=_gaia_release_fetcher())

        self.assertFalse(deprecated.exists())
        self.assertFalse(stale_pruner.exists())
        for path in retired_files:
            self.assertFalse(path.exists(), f"Retired path still exists: {path}")
        self.assertEqual(
            disable_seen_while_present,
            [
                "agy-background-kanban.timer",
                "agy-background-kanban.path",
                "agy-background-kanban.service",
                "mnemosyne-dreaming.timer",
                "mnemosyne-dreaming.service",
            ],
        )
        gaia_manifest = load_manifest("gaia")
        self.assertIn("/usr/local/bin/prune-network-endpoints", gaia_manifest.remove_paths)
        self.assertNotIn("/usr/local/bin/prune-network-endpoints", [a.dest for a in gaia_manifest.assets])
        self.assertFalse(any("agy-background-kanban" in c.bin_name for c in gaia_manifest.central_clis))
        self.assertFalse(any("agy-background-kanban" in a.dest for a in gaia_manifest.assets))
        self.assertFalse(any("agy-background-kanban" in u for u in gaia_manifest.systemd.enable_now))
        self.assertFalse(any(c.bin_name == "mnemosyne" for c in gaia_manifest.central_clis))
        self.assertFalse(any(c.bin_name == "mnemosyne-dreaming-run" for c in gaia_manifest.central_clis))
        self.assertFalse(any("mnemosyne-dreaming" in a.dest for a in gaia_manifest.assets))
        self.assertFalse(any("mnemosyne-dreaming" in u for u in gaia_manifest.systemd.enable_now))
        self.assertIn("/etc/systemd/system/mnemosyne-dreaming.service", gaia_manifest.remove_paths)
        self.assertIn("/etc/systemd/system/mnemosyne-dreaming.timer", gaia_manifest.remove_paths)
        self.assertIn("/usr/local/bin/mnemosyne", gaia_manifest.remove_paths)
        self.assertIn("/usr/local/bin/mnemosyne-dreaming-run", gaia_manifest.remove_paths)
        self.assertIn("{user_local_bin}/mnemosyne", gaia_manifest.remove_paths)
        self.assertIn("{user_local_bin}/mnemosyne-dreaming", gaia_manifest.remove_paths)
        self.assertIn("{user_local_bin}/mnemosyne-dreaming-run", gaia_manifest.remove_paths)
        self.assertIn("{user_local_bin}/mnemosyne-associative", gaia_manifest.remove_paths)
        self.assertIn("{user_local_bin}/mnemosyne-hygiene-audit", gaia_manifest.remove_paths)
        self.assertEqual(gaia_manifest.path_modes, ())
        self.assertNotIn("/opt/odin/mnemosyne", [rc.path for rc in gaia_manifest.recursive_chmods])
        self.assertEqual(
            gaia_manifest.systemd.disable_now,
            (
                "agy-background-kanban.timer",
                "agy-background-kanban.path",
                "agy-background-kanban.service",
                "mnemosyne-dreaming.timer",
                "mnemosyne-dreaming.service",
            ),
        )
        self.assertFalse((REPO_ROOT / "hosts" / "scripts" / "mnemosyne.sh").exists())
        self.assertFalse((REPO_ROOT / "hosts" / "scripts" / "mnemosyne-dreaming-run.sh").exists())
        self.assertFalse((REPO_ROOT / "hosts" / "systemd" / "mnemosyne-dreaming.service").exists())
        self.assertFalse((REPO_ROOT / "hosts" / "systemd" / "mnemosyne-dreaming.timer").exists())
        self.assertFalse((REPO_ROOT / "tests" / "test_mnemosyne_wrapper.py").exists())
        agy_hub_text = (REPO_ROOT / "hosts" / "systemd" / "agy-hub.service").read_text(encoding="utf-8")
        self.assertNotIn("/opt/odin/hermes", agy_hub_text)
        self.assertIn("--add-dir=/opt/atlas/vault", agy_hub_text)
        inbox_svc_text = (REPO_ROOT / "hosts" / "systemd" / "odin-inbox-synthesis.service").read_text(encoding="utf-8")
        self.assertIn("WorkingDirectory=/opt/atlas/vault", inbox_svc_text)
        self.assertIn("Environment=PATH=/home/raymund/.local/bin:/usr/local/bin:/usr/bin:/bin", inbox_svc_text)
        self.assertFalse((REPO_ROOT / "hosts" / "scripts" / "prune-network-endpoints.sh").exists())
        self.assertFalse((REPO_ROOT / "network" / "prune_network_endpoints.py").exists())
        self.assertFalse((REPO_ROOT / "hosts" / "scripts" / "agy-background-kanban.sh").exists())
        self.assertFalse((REPO_ROOT / "yggdrasil_os" / "kanban").exists())
        self.assertTrue((self.root_dir / "opt" / "odin" / "hermes" / "triggers" / "antigravity").is_dir())
        self.assertTrue((self.root_dir / "opt" / "odin" / "ops" / "topic-watches").is_dir())
        self.assertTrue((self.root_dir / "opt" / "odin" / "qmd").is_dir())
        self.assertTrue((self.root_dir / "opt" / "odin" / "qmd" / "cache").is_dir())
        self.assertTrue((self.root_dir / "opt" / "odin" / "qmd" / "config").is_dir())
        self.assertTrue((self.root_dir / "opt" / "kratos" / "data").is_dir())
        self.assertTrue((self.root_dir / "opt" / "eir" / "data").is_dir())
        self.assertTrue((self.root_dir / "opt" / "iris" / "data").is_dir())
        self.assertTrue((self.root_dir / "opt" / "odysseus" / "data").is_dir())
        self.assertTrue((self.root_dir / "opt" / "odysseus" / "mappacks").is_dir())
        self.assertTrue((self.root_dir / "opt" / "apollo-core" / "jellystat-db").is_dir())
        self.assertTrue((self.root_dir / "opt" / "cerberus" / "postgres").is_dir())

        self.assertEqual(stat.S_IMODE(hermes_dir.stat().st_mode), 0o775)
        self.assertEqual(stat.S_IMODE(sock.stat().st_mode), 0o644)
        self.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o644)
        self.assertTrue(bool(stat.S_IMODE((ctx.effective_vault_path / "second-brain").stat().st_mode) & stat.S_IWOTH))

        chown_calls = [cmd for cmd, _, _ in runner.calls if cmd[0] == "chown"]
        self.assertIn(("chown", "1000:1000", str(self.root_dir / "opt" / "kratos")), chown_calls)
        self.assertIn(("chown", "-R", "1000:1000", str(self.root_dir / "opt" / "odin" / "qmd")), chown_calls)
        self.assertIn(("chown", "1000:1000", str(self.root_dir / "opt" / "eir")), chown_calls)
        self.assertIn(("chown", "1000:1000", str(self.root_dir / "opt" / "iris")), chown_calls)
        self.assertIn(("chown", "1000:1000", str(self.root_dir / "opt" / "odysseus")), chown_calls)
        self.assertIn(("chown", "1000:1000", str(self.root_dir / "opt" / "odysseus" / "mappacks")), chown_calls)
        self.assertIn(("chown", "1000:1000", str(self.root_dir / "mnt" / "storage" / "registry")), chown_calls)
        self.assertNotIn(("chown", "-R", "1000:1000", str(self.root_dir / "opt" / "kratos")), chown_calls)
        self.assertNotIn(("chown", "-R", "1000:1000", str(self.root_dir / "opt" / "odysseus")), chown_calls)
        self.assertNotIn(("chown", "-R", "1000:1000", str(self.root_dir / "opt" / "apollo-core" / "jellystat-db")), chown_calls)
        self.assertNotIn(("chown", "-R", "1000:1000", str(self.root_dir / "opt" / "cerberus" / "postgres")), chown_calls)
        self.assertIn(("chown", "-R", "tester:testgrp", str(vault_git)), chown_calls)
        self.assertIn(("chown", "-R", "tester:testgrp", str(forge_dist)), chown_calls)
        self.assertFalse(vite_stale.exists())

        for script_name in ("deploy.sh", "ensure_secret.sh", "prune_secrets.sh", "verify_convergence.sh"):
            installed = ctx.effective_central_bin_dir / script_name
            self.assertTrue(installed.is_file(), f"Missing {script_name}")
            self.assertEqual(stat.S_IMODE(installed.stat().st_mode), 0o755)

        for cli_name in ("charon-restore", "swarm-exec", "odin-ops-run", "odin-inbox-synthesis", "qmd"):
            central = ctx.effective_central_bin_dir / cli_name
            link = ctx.effective_user_local_bin / cli_name
            self.assertTrue(central.is_file())
            self.assertEqual(stat.S_IMODE(central.stat().st_mode), 0o755)
            self.assertTrue(link.is_symlink())
            self.assertEqual(Path(os.readlink(link)), central)

        eval_bin = ctx.effective_central_bin_dir / "evaluate"
        eval_link = ctx.effective_user_local_bin / "evaluate"
        eval_marker = ctx.effective_central_bin_dir / ".evaluate.version"
        self.assertTrue(eval_bin.is_file())
        self.assertEqual(stat.S_IMODE(eval_bin.stat().st_mode), 0o755)
        self.assertEqual(eval_marker.read_text(encoding="utf-8").strip(), "v0.4.15")
        self.assertTrue(eval_link.is_symlink())
        self.assertEqual(Path(os.readlink(eval_link)), eval_bin)
        self.assertIn(("chown", "-h", "tester:testgrp", str(eval_link)), chown_calls)

        for unit_name in (
            "agy-hub.service",
            "odin-executive-briefing.service",
            "odin-executive-briefing.timer",
            "odin-daily-briefing.service",
            "odin-daily-briefing.timer",
            "odin-topic-watch.service",
            "odin-topic-watch.timer",
            "odin-backlog-triage.service",
            "odin-backlog-triage.timer",
            "odin-inbox-synthesis.service",
            "odin-inbox-synthesis.timer",
            "qmd-update.service",
            "qmd-update.timer",
        ):
            unit_path = self.root_dir / "etc" / "systemd" / "system" / unit_name
            self.assertTrue(unit_path.is_file(), f"Missing {unit_name}")
            self.assertEqual(stat.S_IMODE(unit_path.stat().st_mode), 0o644)

        for link_name, rel_target in EXPECTED_TURNKEY_SYMLINKS.items():
            link = ctx.effective_user_local_bin / link_name
            self.assertTrue(link.is_symlink())
            self.assertEqual(Path(os.readlink(link)), ctx.effective_vault_path / rel_target)

        self.assertEqual(
            os.readlink(ctx.effective_user_local_bin / "kratos-workout"),
            str(ctx.effective_vault_path / ".agents/plugins/court-of-odin/skills/workout/scripts/kratos_workout_cli.py"),
        )
        agy_link = self.root_dir / "usr" / "local" / "bin" / "agy"
        self.assertTrue(agy_link.is_symlink())
        self.assertEqual(Path(os.readlink(agy_link)), agy)

        prereq_call = ("bash", str(REPO_ROOT / "hosts" / "install_prerequisites.sh"))
        self.assertIn(prereq_call, [cmd for cmd, _, _ in runner.calls])

        pin_calls = [
            (cmd, env)
            for cmd, env, _ in runner.calls
            if cmd == (str(self.root_dir / "usr" / "local" / "bin" / "pin-registry-host"),)
        ]
        self.assertEqual(pin_calls, [((str(self.root_dir / "usr" / "local" / "bin" / "pin-registry-host"),), {"NODE_ROLE": "manager"})])

        systemctl_calls = [cmd for cmd, _, _ in runner.calls if cmd[0] == "systemctl"]
        self.assertIn(("systemctl", "enable", "--now", "update-github-runner.timer"), systemctl_calls)
        self.assertIn(("systemctl", "enable", "--now", "agy-hub.service"), systemctl_calls)
        self.assertIn(("systemctl", "disable", "--now", "agy-background-kanban.timer"), systemctl_calls)
        self.assertIn(("systemctl", "disable", "--now", "agy-background-kanban.path"), systemctl_calls)
        self.assertIn(("systemctl", "disable", "--now", "agy-background-kanban.service"), systemctl_calls)
        self.assertIn(("systemctl", "disable", "--now", "mnemosyne-dreaming.timer"), systemctl_calls)
        self.assertIn(("systemctl", "disable", "--now", "mnemosyne-dreaming.service"), systemctl_calls)
        self.assertIn(("systemctl", "enable", "--now", "odin-executive-briefing.timer"), systemctl_calls)
        self.assertIn(("systemctl", "enable", "--now", "odin-daily-briefing.timer"), systemctl_calls)
        self.assertIn(("systemctl", "enable", "--now", "odin-topic-watch.timer"), systemctl_calls)
        self.assertIn(("systemctl", "enable", "--now", "odin-backlog-triage.timer"), systemctl_calls)
        self.assertIn(("systemctl", "enable", "--now", "odin-inbox-synthesis.timer"), systemctl_calls)
        self.assertIn(("systemctl", "enable", "--now", "qmd-update.timer"), systemctl_calls)
        self.assertIn(("systemctl", "daemon-reload"), systemctl_calls)
        self.assertLess(
            systemctl_calls.index(("systemctl", "disable", "--now", "agy-background-kanban.service")),
            systemctl_calls.index(("systemctl", "daemon-reload")),
        )
        self.assertLess(
            systemctl_calls.index(("systemctl", "disable", "--now", "mnemosyne-dreaming.service")),
            systemctl_calls.index(("systemctl", "daemon-reload")),
        )
        self.assertIn(("systemctl", "enable", "--now", "gaia-cleanup.timer"), systemctl_calls)
        self.assertIn(("systemctl", "enable", "--now", "gaia-container-prune.timer"), systemctl_calls)

        git_calls = [cmd for cmd, _, _ in runner.calls if cmd[0] in ("git", "sudo")]
        self.assertIn(("git", "config", "--global", "status.submoduleSummary", "false"), git_calls)
        self.assertIn(("sudo", "-u", "tester", "git", "config", "--global", "submodule.recurse", "false"), git_calls)

    def test_gaia_omits_agy_symlink_when_missing_and_ignores_missing_hermes_sockets(self) -> None:
        ctx = self._gaia_ctx(sudo_user="root")
        runner = FakeCommandRunner()
        with contextlib.redirect_stdout(io.StringIO()):
            provision_host("gaia", ctx, runner, self.fetcher, url_fetcher=_gaia_release_fetcher())

        self.assertFalse((self.root_dir / "usr" / "local" / "bin" / "agy").exists())
        self.assertFalse(any(cmd[0] == "sudo" for cmd, _, _ in runner.calls))

    def test_gaia_provisions_docker_daemon_dns_asset(self) -> None:
        ctx = self._gaia_ctx(sudo_user="root")
        runner = FakeCommandRunner()
        docker_dir = self.root_dir / "etc" / "docker"
        self.assertFalse(docker_dir.exists())

        with contextlib.redirect_stdout(io.StringIO()):
            provision_host("gaia", ctx, runner, self.fetcher, url_fetcher=_gaia_release_fetcher())

        daemon_json = docker_dir / "daemon.json"
        self.assertTrue(daemon_json.is_file())
        self.assertEqual(stat.S_IMODE(daemon_json.stat().st_mode), 0o644)
        self.assertEqual(
            json.loads(daemon_json.read_text(encoding="utf-8")),
            {"dns": ["192.168.86.1", "1.1.1.1"]},
        )

    def test_muspelheim_provisioning_enforces_all_invariants(self) -> None:
        ctx = ProvisionContext(
            repo_root=REPO_ROOT,
            root_dir=self.root_dir,
            raw_base="https://example.invalid/yggdrasil-os",
            euid=0,
        )
        runner = FakeCommandRunner()

        deprecated = self.root_dir / "usr" / "local" / "bin" / "notify-discord.sh"
        deprecated.parent.mkdir(parents=True)
        deprecated.write_text("old", encoding="utf-8")

        provision_host("muspelheim", ctx, runner, self.fetcher)

        self.assertFalse(deprecated.exists())
        self.assertTrue((self.root_dir / "opt" / "immich" / "postgres").is_dir())
        self.assertTrue((self.root_dir / "mnt" / "storage" / "backups").is_dir())
        self.assertTrue((self.root_dir / "mnt" / "storage" / "downloads" / "slskd" / ".incomplete").is_dir())

        romm_db = self.root_dir / "opt" / "romm" / "db"
        self.assertTrue(romm_db.is_dir())
        self.assertEqual(stat.S_IMODE(romm_db.stat().st_mode), 0o750)

        chown_calls = [cmd for cmd, _, _ in runner.calls if cmd[0] == "chown"]
        self.assertIn(("chown", "-R", "999:999", str(romm_db)), chown_calls)
        self.assertNotIn(("chown", "-R", "1000:1000", str(self.root_dir / "opt" / "romm")), chown_calls)
        self.assertNotIn(("chown", "-R", "1000:1000", str(self.root_dir / "opt" / "immich" / "postgres")), chown_calls)
        self.assertNotIn(("chown", "-R", "1000:1000", str(self.root_dir / "mnt" / "storage" / "backups")), chown_calls)

        for rel in (
            "usr/local/bin/apollo-supply-restore.sh",
            "usr/local/bin/muspelheim-restart-docker.sh",
            "usr/local/bin/charon-restore",
            "usr/local/bin/swarm-exec",
            "usr/local/bin/pin-registry-host",
            "usr/local/bin/update-github-runner.sh",
        ):
            target = self.root_dir / rel
            self.assertTrue(target.is_file(), f"Missing {rel}")
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o755)

        self.assertEqual(
            stat.S_IMODE((self.root_dir / "etc" / "systemd" / "system" / "apollo-supply.service").stat().st_mode),
            0o644,
        )

        pin_calls = [
            (cmd, env)
            for cmd, env, _ in runner.calls
            if cmd == (str(self.root_dir / "usr" / "local" / "bin" / "pin-registry-host"),)
        ]
        self.assertEqual(pin_calls, [((str(self.root_dir / "usr" / "local" / "bin" / "pin-registry-host"),), {"NODE_ROLE": "worker"})])

        systemctl_calls = [cmd for cmd, _, _ in runner.calls if cmd[0] == "systemctl"]
        self.assertIn(("systemctl", "enable", "apollo-supply.service"), systemctl_calls)
        self.assertNotIn(("systemctl", "enable", "--now", "apollo-supply.service"), systemctl_calls)
        self.assertIn(("systemctl", "enable", "--now", "update-github-runner.timer"), systemctl_calls)
        self.assertFalse(any(cmd[0] == "git" for cmd, _, _ in runner.calls))

    def test_standalone_installers_enforce_root_check_and_install_expected_files(self) -> None:
        non_root = ProvisionContext(repo_root=REPO_ROOT, root_dir=self.root_dir, euid=1000)
        runner = FakeCommandRunner()
        with self.assertRaises(PermissionError):
            install_cleanup_timer(non_root, runner, self.fetcher)
        with self.assertRaises(PermissionError):
            install_startup_service(non_root, runner, self.fetcher)
        with self.assertRaises(PermissionError):
            fix_docker_dns_boot(non_root, runner)
        self.assertEqual(runner.calls, [])

        root_ctx = ProvisionContext(
            repo_root=REPO_ROOT,
            root_dir=self.root_dir,
            cleanup_bin_path=self.tmpdir / "custom" / "cleanup.sh",
            cleanup_systemd_dir=self.tmpdir / "custom_systemd",
            euid=0,
        )
        with contextlib.redirect_stdout(io.StringIO()):
            install_cleanup_timer(root_ctx, runner, self.fetcher)
        self.assertEqual(stat.S_IMODE(root_ctx.effective_cleanup_bin_path.stat().st_mode), 0o755)
        for unit in (
            "gaia-cleanup.service",
            "gaia-cleanup.timer",
            "gaia-container-prune.service",
            "gaia-container-prune.timer",
        ):
            self.assertEqual(stat.S_IMODE((root_ctx.effective_cleanup_systemd_dir / unit).stat().st_mode), 0o644)

        runner.calls.clear()
        install_startup_service(root_ctx, runner, self.fetcher)
        dropin = self.root_dir / "etc" / "systemd" / "system" / "docker.service.d" / "wait-for-network.conf"
        self.assertEqual(dropin.read_text(encoding="utf-8"), WAIT_FOR_NETWORK_CONF)
        self.assertEqual(stat.S_IMODE(dropin.stat().st_mode), 0o644)
        self.assertEqual(
            stat.S_IMODE((self.root_dir / "usr" / "local" / "bin" / "gaia-swarm-startup.sh").stat().st_mode),
            0o755,
        )
        self.assertEqual(
            stat.S_IMODE((self.root_dir / "usr" / "local" / "bin" / "gaia-restart-docker.sh").stat().st_mode),
            0o755,
        )
        systemctl_calls = [cmd for cmd, _, _ in runner.calls if cmd[0] == "systemctl"]
        self.assertIn(("systemctl", "enable", "gaia-swarm-startup.service"), systemctl_calls)
        self.assertNotIn(("systemctl", "enable", "--now", "gaia-swarm-startup.service"), systemctl_calls)
        self.assertIn(("docker", "swarm", "update", "--task-history-limit", "1"), [c for c, _, _ in runner.calls])

        dropin.unlink()
        runner_no_swarm = FakeCommandRunner(docker_info_rc=1)
        install_startup_service(root_ctx, runner_no_swarm, self.fetcher)
        self.assertNotIn(("docker", "swarm", "update", "--task-history-limit", "1"), [c for c, _, _ in runner_no_swarm.calls])

        dropin.unlink()
        runner.calls.clear()
        fix_docker_dns_boot(root_ctx, runner)
        self.assertEqual(dropin.read_text(encoding="utf-8"), WAIT_FOR_NETWORK_CONF)
        self.assertEqual([cmd for cmd, _, _ in runner.calls], [("systemctl", "daemon-reload")])

    def test_asset_fetcher_local_first_remote_http_and_fail_loud(self) -> None:
        self.assertEqual(
            self.fetcher.fetch_bytes("maintenance/cleanup_storage.sh"),
            (REPO_ROOT / "maintenance" / "cleanup_storage.sh").read_bytes(),
        )

        serve_dir = self.tmpdir / "http_root"
        (serve_dir / "hosts").mkdir(parents=True)
        (serve_dir / "hosts" / "hello.txt").write_bytes(b"remote-ok\n")
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(_QuietHandler, directory=str(serve_dir)))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            remote_fetcher = LocalOrRemoteAssetFetcher(
                repo_root=None,
                raw_base=f"http://127.0.0.1:{server.server_address[1]}",
            )
            self.assertEqual(remote_fetcher.fetch_bytes("hosts/hello.txt"), b"remote-ok\n")
            with self.assertRaises(AssetFetchError):
                remote_fetcher.fetch_bytes("hosts/missing.txt")
            with self.assertRaises(AssetFetchError):
                remote_fetcher.fetch_bytes("../etc/passwd")
        finally:
            server.shutdown()
            server.server_close()

    def test_manifests_parse_cleanly(self) -> None:
        self.assertEqual(load_manifest("gaia").host, "gaia")
        self.assertEqual(load_manifest("muspelheim").host, "muspelheim")

    def test_disable_now_only_manifest_runs_disable_and_daemon_reload(self) -> None:
        from yggdrasil_os.manifest import HostManifest, SystemdSpec

        ctx = self._gaia_ctx(sudo_user="tester")
        runner = FakeCommandRunner()
        manifest = HostManifest(
            host="test-disable",
            remove_paths=(),
            pre_scripts=(),
            directories=(),
            recursive_chowns=(),
            non_recursive_chowns=(),
            recursive_chmods=(),
            path_modes=(),
            assets=(),
            central_clis=(),
            turnkey_symlinks=(),
            conditional_symlinks=(),
            git_global_config=(),
            post_commands=(),
            systemd=SystemdSpec(enable=(), enable_now=(), disable_now=("old.timer",)),
            install_cleanup_timer=False,
            vault_sweeps=False,
        )
        provision_host("test-disable", ctx, runner, self.fetcher, manifest=manifest)
        self.assertEqual(
            [cmd for cmd, _, _ in runner.calls],
            [
                ("systemctl", "disable", "--now", "old.timer"),
                ("systemctl", "daemon-reload"),
            ],
        )


class TestZeroCloneShims(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="test-yggdrasil-shims-"))
        self.mock_bin = self.tmpdir / "bin"
        self.mock_bin.mkdir()
        self.calls_log = self.tmpdir / "calls.log"
        self.archive_tmp_parent = self.tmpdir / "shim_tmp"
        self.archive_tmp_parent.mkdir()

        _write_executable(
            self.mock_bin / "id",
            "#!/usr/bin/env bash\n"
            "if [ \"${1:-}\" = \"-u\" ]; then\n"
            "  printf '%s\\n' \"${MOCK_UID:-0}\"\n"
            "  exit 0\n"
            "fi\n"
            "exec /usr/bin/id \"$@\"\n",
        )
        _write_executable(
            self.mock_bin / "systemctl",
            "#!/usr/bin/env bash\n"
            f"printf 'systemctl %s\\n' \"$*\" >> {self.calls_log}\n"
            "exit 0\n",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_all_shims_are_executable_and_valid_bash(self) -> None:
        for script in SHIM_SCRIPTS:
            with self.subTest(script=script.name):
                mode = stat.S_IMODE(script.stat().st_mode)
                self.assertEqual(mode & 0o111, 0o111)
                self.assertEqual(mode & 0o002, 0)
                res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True, check=False)
                self.assertEqual(res.returncode, 0, res.stderr)

    def test_shim_in_tree_and_root_override_and_tarball_cleanup(self) -> None:
        # 1. Non-root check in standalone shim fails loudly
        res_non_root = subprocess.run(
            ["bash", str(REPO_ROOT / "maintenance" / "install_cleanup_timer.sh")],
            env={"PATH": f"{self.mock_bin}:/usr/local/bin:/usr/bin:/bin", "MOCK_UID": "1000"},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(res_non_root.returncode, 0)
        self.assertIn("must be run as root", res_non_root.stderr)

        # 2. Real CLI fails loudly as non-root and exposes expected subcommands
        res_cli_help = subprocess.run(
            [sys.executable, "-m", "yggdrasil_os", "--help"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_cli_help.returncode, 0, res_cli_help.stderr)
        for subcmd in ("provision", "install-cleanup-timer", "install-startup-service", "fix-docker-dns-boot"):
            self.assertIn(subcmd, res_cli_help.stdout)

        res_cli_non_root = subprocess.run(
            [sys.executable, "-m", "yggdrasil_os", "fix-docker-dns-boot"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(res_cli_non_root.returncode, 0)
        self.assertIn("must be run as root", res_cli_non_root.stderr)

        # Install mock python3 in mock_bin to inspect shim resolution & TMP_DIR lifecycle
        py_log = self.tmpdir / "python_calls.jsonl"
        _write_executable(
            self.mock_bin / "python3",
            f"#!{sys.executable}\n"
            "import importlib, json, os, sys\n"
            f"log_path = {str(py_log)!r}\n"
            "mod = importlib.import_module('yggdrasil_os')\n"
            "entry = {'argv': sys.argv[1:], 'module_file': mod.__file__, 'pythonpath': os.environ.get('PYTHONPATH', '')}\n"
            "with open(log_path, 'a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps(entry) + '\\n')\n"
            "sys.exit(int(os.environ.get('MOCK_PY_EXIT', '0')))\n",
        )

        # 3. In-tree resolution across all 5 shims
        expected_cmds = (
            ("hosts/setup_gaia.sh", ["provision", "gaia"]),
            ("hosts/setup_muspelheim.sh", ["provision", "muspelheim"]),
            ("maintenance/install_cleanup_timer.sh", ["install-cleanup-timer"]),
            ("swarm/install_startup_service.sh", ["install-startup-service"]),
            ("network/fix_docker_dns_boot.sh", ["fix-docker-dns-boot"]),
        )
        for rel_script, expected_args in expected_cmds:
            py_log.unlink(missing_ok=True)
            res = subprocess.run(
                ["bash", str(REPO_ROOT / rel_script)],
                env={"PATH": f"{self.mock_bin}:/usr/local/bin:/usr/bin:/bin", "MOCK_UID": "0"},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            entry = json.loads(py_log.read_text(encoding="utf-8").splitlines()[-1])
            self.assertEqual(entry["argv"], ["-m", "yggdrasil_os", *expected_args])
            self.assertEqual(Path(entry["module_file"]).resolve(), (REPO_ROOT / "yggdrasil_os" / "__init__.py").resolve())

        # 4. Piped stdin with YGGDRASIL_OS_ROOT (invalid fails loud, valid succeeds)
        bad_root = self.tmpdir / "bad_root"
        bad_root.mkdir()
        res_bad = subprocess.run(
            ["bash"],
            input=(REPO_ROOT / "maintenance" / "install_cleanup_timer.sh").read_text(encoding="utf-8"),
            env={
                "PATH": f"{self.mock_bin}:/usr/local/bin:/usr/bin:/bin",
                "MOCK_UID": "0",
                "YGGDRASIL_OS_ROOT": str(bad_root),
            },
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(res_bad.returncode, 0)
        self.assertIn("does not contain yggdrasil_os/__init__.py", res_bad.stderr)

        py_log.unlink(missing_ok=True)
        res_root_override = subprocess.run(
            ["bash"],
            input=(REPO_ROOT / "maintenance" / "install_cleanup_timer.sh").read_text(encoding="utf-8"),
            env={
                "PATH": f"{self.mock_bin}:/usr/local/bin:/usr/bin:/bin",
                "MOCK_UID": "0",
                "YGGDRASIL_OS_ROOT": str(REPO_ROOT),
            },
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_root_override.returncode, 0, res_root_override.stderr + res_root_override.stdout)
        entry = json.loads(py_log.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(entry["argv"], ["-m", "yggdrasil_os", "install-cleanup-timer"])

        # 5. Piped stdin with archive tarball via file:// URL + TMP_DIR cleanup on success and failure
        archive_path = self.tmpdir / "yggdrasil-os-main.tar.gz"
        with tarfile.open(archive_path, "w:gz") as tar:
            tar.add(REPO_ROOT / "yggdrasil_os", arcname="yggdrasil-os-main/yggdrasil_os")

        for mock_exit in ("0", "42"):
            py_log.unlink(missing_ok=True)
            res_tar = subprocess.run(
                ["bash"],
                input=(REPO_ROOT / "hosts" / "setup_gaia.sh").read_text(encoding="utf-8"),
                env={
                    "PATH": f"{self.mock_bin}:/usr/local/bin:/usr/bin:/bin",
                    "TMPDIR": str(self.archive_tmp_parent),
                    "YGGDRASIL_OS_ARCHIVE_URL": archive_path.as_uri(),
                    "MOCK_PY_EXIT": mock_exit,
                },
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_tar.returncode, int(mock_exit), res_tar.stderr + res_tar.stdout)
            entry = json.loads(py_log.read_text(encoding="utf-8").splitlines()[-1])
            self.assertEqual(entry["argv"], ["-m", "yggdrasil_os", "provision", "gaia"])
            self.assertTrue(entry["pythonpath"].startswith(str(self.archive_tmp_parent)))
            self.assertEqual(list(self.archive_tmp_parent.iterdir()), [])


class TestReleaseBinaryProvisioning(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="test-yggdrasil-release-"))
        self.root_dir = self.tmpdir / "root"
        self.root_dir.mkdir()
        self.fetcher = LocalOrRemoteAssetFetcher(
            repo_root=REPO_ROOT,
            raw_base="https://example.invalid/yggdrasil-os",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _ctx(self, *, dry_run: bool = False) -> ProvisionContext:
        return ProvisionContext(
            repo_root=REPO_ROOT,
            root_dir=self.root_dir,
            raw_base="https://example.invalid/yggdrasil-os",
            sudo_user="raymund",
            target_user="raymund",
            target_group="raymund",
            user_local_bin=self.root_dir / "home" / "raymund" / ".local" / "bin",
            central_bin_dir=self.root_dir / "usr" / "local" / "bin",
            vault_path=self.root_dir / "opt" / "atlas" / "vault",
            euid=0,
            dry_run=dry_run,
        )

    def _manifest(self, *binaries: ReleaseBinarySpec) -> HostManifest:
        return HostManifest(
            host="test-release",
            remove_paths=(),
            pre_scripts=(),
            directories=(),
            recursive_chowns=(),
            non_recursive_chowns=(),
            recursive_chmods=(),
            path_modes=(),
            assets=(),
            central_clis=(),
            turnkey_symlinks=(),
            conditional_symlinks=(),
            git_global_config=(),
            post_commands=(),
            systemd=SystemdSpec(enable=(), enable_now=()),
            install_cleanup_timer=False,
            vault_sweeps=False,
            release_binaries=tuple(binaries),
        )

    def _evaluate_spec(self) -> ReleaseBinarySpec:
        return ReleaseBinarySpec(
            name="evaluate",
            version="v0.4.15",
            archive_url=EVALUATE_ARCHIVE_URL,
            checksums_url=EVALUATE_CHECKSUMS_URL,
            archive_member="evaluate",
            dest="/usr/local/bin/evaluate",
            link_name="evaluate",
            mode=0o755,
        )

    def _write_manifest(self, release_binaries: list[dict[str, object]]) -> Path:
        manifest_path = self.tmpdir / "manifest.json"
        manifest_path.write_text(
            json.dumps({"host": "test-release", "release_binaries": release_binaries}),
            encoding="utf-8",
        )
        return manifest_path

    def _base_entry(self) -> dict[str, object]:
        return {
            "name": "evaluate",
            "version": "v0.4.15",
            "archive_url": EVALUATE_ARCHIVE_URL,
            "checksums_url": EVALUATE_CHECKSUMS_URL,
            "archive_member": "evaluate",
            "dest": "/usr/local/bin/evaluate",
            "link_name": "evaluate",
            "mode": "0755",
        }

    def test_gaia_manifest_declares_pinned_evaluate_binary(self) -> None:
        manifest = load_manifest("gaia")
        self.assertEqual(len(manifest.release_binaries), 1)
        spec = manifest.release_binaries[0]
        self.assertEqual(spec.name, "evaluate")
        self.assertEqual(spec.version, "v0.4.15")
        self.assertEqual(spec.archive_url, EVALUATE_ARCHIVE_URL)
        self.assertEqual(spec.checksums_url, EVALUATE_CHECKSUMS_URL)
        self.assertEqual(spec.archive_member, "evaluate")
        self.assertEqual(spec.dest, "/usr/local/bin/evaluate")
        self.assertEqual(spec.link_name, "evaluate")
        self.assertEqual(spec.mode, 0o755)

    def test_manifest_validation_rejects_invalid_release_binaries(self) -> None:
        cases: list[tuple[str, list[dict[str, object]]]] = [
            ("missing_version", [{k: v for k, v in self._base_entry().items() if k != "version"}]),
            ("http_archive_url", [{**self._base_entry(), "archive_url": "http://example.invalid/a.tar.gz"}]),
            ("http_checksums_url", [{**self._base_entry(), "checksums_url": "http://example.invalid/SHA256SUMS.txt"}]),
            ("archive_url_no_filename", [{**self._base_entry(), "archive_url": "https://example.invalid/"}]),
            ("traversal_member", [{**self._base_entry(), "archive_member": "../evaluate"}]),
            ("absolute_member", [{**self._base_entry(), "archive_member": "/usr/bin/evaluate"}]),
            ("duplicate_name", [self._base_entry(), {**self._base_entry(), "link_name": "eval2"}]),
            ("duplicate_link", [self._base_entry(), {**self._base_entry(), "name": "eval2"}]),
        ]
        for label, payload in cases:
            with self.subTest(case=label):
                with self.assertRaises(ManifestError):
                    load_manifest_file(self._write_manifest(payload))

    def test_dry_run_skips_network_disk_and_commands(self) -> None:
        requested: list[str] = []
        runner = FakeCommandRunner()
        ctx = self._ctx(dry_run=True)
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            provision_host(
                "test-release",
                ctx,
                runner,
                self.fetcher,
                manifest=self._manifest(self._evaluate_spec()),
                url_fetcher=_gaia_release_fetcher(requested_urls=requested),
            )
        self.assertEqual(requested, [])
        self.assertEqual(runner.calls, [])
        self.assertEqual(list(self.root_dir.iterdir()), [])
        self.assertIn("[dry-run] Would download", stdout.getvalue())
        self.assertIn(EVALUATE_ARCHIVE_URL, stdout.getvalue())

    def test_cli_provision_dry_run_exits_zero_without_side_effects(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            rc = cli_main(["provision", "gaia", "--dry-run"])
        self.assertEqual(rc, 0)
        self.assertIn("[dry-run] Would provision host 'gaia'", stdout.getvalue())
        self.assertIn("evaluate", stdout.getvalue())

    def test_install_verifies_sha256_extracts_atomically_and_skips_idempotently(self) -> None:
        requested: list[str] = []
        runner = FakeCommandRunner()
        ctx = self._ctx()
        manifest = self._manifest(self._evaluate_spec())
        url_fetcher = _gaia_release_fetcher(requested_urls=requested)

        with contextlib.redirect_stdout(io.StringIO()):
            provision_host("test-release", ctx, runner, self.fetcher, manifest=manifest, url_fetcher=url_fetcher)

        dest = self.root_dir / "usr" / "local" / "bin" / "evaluate"
        marker = self.root_dir / "usr" / "local" / "bin" / ".evaluate.version"
        link = ctx.effective_user_local_bin / "evaluate"
        self.assertEqual(requested, [EVALUATE_CHECKSUMS_URL, EVALUATE_ARCHIVE_URL])
        self.assertEqual(dest.read_bytes(), b"#!/bin/sh\necho v0.4.15\n")
        self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o755)
        self.assertEqual(marker.read_text(encoding="utf-8").strip(), "v0.4.15")
        self.assertEqual(Path(os.readlink(link)), dest)
        self.assertIn(("chown", "-h", "raymund:raymund", str(link)), [c for c, _, _ in runner.calls])

        # Second run with missing symlink skips network completely and restores symlink
        requested.clear()
        link.unlink()
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            provision_host("test-release", ctx, runner, self.fetcher, manifest=manifest, url_fetcher=url_fetcher)
        self.assertEqual(requested, [])
        self.assertIn("Skipping release binary evaluate (v0.4.15)", stdout.getvalue())
        self.assertTrue(link.is_symlink())
        self.assertEqual(Path(os.readlink(link)), dest)

    def test_checksum_mismatch_missing_and_malformed_fail_loud(self) -> None:
        archive = _build_tar_gz([("evaluate", b"binary", "file")])
        good_digest = hashlib.sha256(archive).hexdigest()
        bad_digest = "0" * 64
        cases = [
            ("mismatch", f"{bad_digest}  evaluate-linux-amd64.tar.gz\n", "SHA-256 mismatch"),
            ("missing_entry", f"{good_digest}  other-file.tar.gz\n", "Missing SHA-256 checksum entry"),
            ("malformed_line", "not-a-valid-checksum-line\n", "Malformed SHA-256 checksum line"),
            ("invalid_digest", "zzzz  evaluate-linux-amd64.tar.gz\n", "Invalid SHA-256 digest"),
            (
                "conflicting_duplicate",
                f"{good_digest}  evaluate-linux-amd64.tar.gz\n{bad_digest}  evaluate-linux-amd64.tar.gz\n",
                "Conflicting SHA-256 entries",
            ),
        ]
        for label, checksums_text, expected_err in cases:
            with self.subTest(case=label):
                url_fetcher = _make_fake_release_fetcher(
                    EVALUATE_ARCHIVE_URL,
                    EVALUATE_CHECKSUMS_URL,
                    archive,
                    checksums_text,
                )
                with self.assertRaisesRegex(ValueError, expected_err):
                    provision_host(
                        "test-release",
                        self._ctx(),
                        FakeCommandRunner(),
                        self.fetcher,
                        manifest=self._manifest(self._evaluate_spec()),
                        url_fetcher=url_fetcher,
                    )
                self.assertFalse((self.root_dir / "usr" / "local" / "bin" / "evaluate").exists())

    def test_unsafe_tar_members_and_missing_target_fail_loud(self) -> None:
        bad_archives: list[tuple[str, Sequence[tuple[str, bytes | str, str]], str]] = [
            ("dotdot", [("../evil", b"x", "file"), ("evaluate", b"ok", "file")], "Unsafe tar member path"),
            ("absolute", [("/etc/evil", b"x", "file"), ("evaluate", b"ok", "file")], "Unsafe tar member path"),
            ("backslash", [("dir\\evil", b"x", "file"), ("evaluate", b"ok", "file")], "Unsafe tar member path"),
            ("symlink", [("evaluate", b"ok", "file"), ("link", "/etc/passwd", "symlink")], "Disallowed tar member type"),
            ("hardlink", [("evaluate", b"ok", "file"), ("link", "evaluate", "hardlink")], "Disallowed tar member type"),
            ("missing_member", [("LICENSE", b"MIT", "file")], "does not contain member"),
            ("dir_member", [("evaluate", b"", "dir")], "not a regular file"),
        ]
        for label, entries, expected_err in bad_archives:
            with self.subTest(case=label):
                archive = _build_tar_gz(entries)
                digest = hashlib.sha256(archive).hexdigest()
                checksums = f"{digest}  evaluate-linux-amd64.tar.gz\n"
                url_fetcher = _make_fake_release_fetcher(
                    EVALUATE_ARCHIVE_URL,
                    EVALUATE_CHECKSUMS_URL,
                    archive,
                    checksums,
                )
                with self.assertRaisesRegex(ValueError, expected_err):
                    provision_host(
                        "test-release",
                        self._ctx(),
                        FakeCommandRunner(),
                        self.fetcher,
                        manifest=self._manifest(self._evaluate_spec()),
                        url_fetcher=url_fetcher,
                    )
                self.assertFalse((self.root_dir / "usr" / "local" / "bin" / "evaluate").exists())

    def test_fetch_url_bytes_http_success_and_404(self) -> None:
        serve_dir = self.tmpdir / "http_release"
        serve_dir.mkdir()
        (serve_dir / "SHA256SUMS.txt").write_bytes(b"abc123\n")
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(_QuietHandler, directory=str(serve_dir)))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_address[1]}"
            self.assertEqual(fetch_url_bytes(f"{base}/SHA256SUMS.txt"), b"abc123\n")
            with self.assertRaises(AssetFetchError):
                fetch_url_bytes(f"{base}/missing.txt")
        finally:
            server.shutdown()
            server.server_close()


class TestQmdWrapper(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="test-qmd-wrapper-"))
        self.script = REPO_ROOT / "hosts" / "scripts" / "qmd.sh"
        self.service = REPO_ROOT / "hosts" / "systemd" / "qmd-update.service"
        self.timer = REPO_ROOT / "hosts" / "systemd" / "qmd-update.timer"
        self.fake_docker = self.tmpdir / "fake-docker"
        self.state_file = self.tmpdir / "state.json"
        self.log_file = self.tmpdir / "calls.jsonl"
        self._write_fake_docker()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_fake_docker(self) -> None:
        self.fake_docker.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "log_file = Path(os.environ['FAKE_DOCKER_LOG'])\n"
            "with log_file.open('a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            "cmd = sys.argv[1] if len(sys.argv) > 1 else ''\n"
            "if cmd == 'ps':\n"
            "    state = json.loads(Path(os.environ['FAKE_DOCKER_STATE']).read_text(encoding='utf-8'))\n"
            "    idx = state['ps_calls']\n"
            "    state['ps_calls'] = idx + 1\n"
            "    Path(os.environ['FAKE_DOCKER_STATE']).write_text(json.dumps(state), encoding='utf-8')\n"
            "    rows = state['ps_responses']\n"
            "    entry = rows[idx] if idx < len(rows) else rows[-1]\n"
            "    sys.stdout.write(entry.get('stdout', ''))\n"
            "    sys.exit(entry.get('rc', 0))\n"
            "if cmd == 'exec':\n"
            "    sys.stdout.write('fake-qmd-ok\\n')\n"
            "    sys.exit(0)\n"
            "sys.exit(2)\n",
            encoding="utf-8",
        )
        self.fake_docker.chmod(0o755)

    def _env(self, ps_responses: list[dict[str, object]], retries: str = "2") -> dict[str, str]:
        self.state_file.write_text(
            json.dumps({"ps_calls": 0, "ps_responses": ps_responses}),
            encoding="utf-8",
        )
        return {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": str(self.tmpdir),
            "DOCKER_BIN": str(self.fake_docker),
            "FAKE_DOCKER_STATE": str(self.state_file),
            "FAKE_DOCKER_LOG": str(self.log_file),
            "QMD_WAIT_RETRIES": retries,
            "QMD_WAIT_SLEEP": "0",
        }

    def _calls(self) -> list[list[str]]:
        if not self.log_file.exists():
            return []
        return [json.loads(line) for line in self.log_file.read_text(encoding="utf-8").splitlines() if line]

    def _run_with_pty(self, args: list[str], env: dict[str, str]) -> tuple[int, str, str]:
        master_fd, slave_fd = pty.openpty()
        try:
            proc = subprocess.Popen(
                [str(self.script), *args],
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=subprocess.PIPE,
                env=env,
                start_new_session=True,
                close_fds=True,
            )
            os.close(slave_fd)
            slave_fd = -1
            chunks = bytearray()
            while True:
                try:
                    data = os.read(master_fd, 4096)
                except OSError:
                    break
                if not data:
                    break
                chunks.extend(data)
            _, stderr = proc.communicate(timeout=10)
        finally:
            if slave_fd != -1:
                os.close(slave_fd)
            os.close(master_fd)
        return proc.returncode, chunks.decode("utf-8", errors="replace"), stderr.decode("utf-8", errors="replace")

    def test_script_executable_valid_bash_and_help_fast_path(self) -> None:
        self.assertEqual(stat.S_IMODE(self.script.stat().st_mode) & 0o111, 0o111)
        syntax = subprocess.run(["bash", "-n", str(self.script)], capture_output=True, text=True, check=False)
        self.assertEqual(syntax.returncode, 0, syntax.stderr)
        env = self._env([{"rc": 1, "stdout": ""}])
        for args in ([], ["--help"]):
            res = subprocess.run([str(self.script), *args], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("odin_qmd", res.stdout)
        self.assertEqual(self._calls(), [])

    def test_mcp_never_uses_tty_and_non_mcp_tty_uses_it(self) -> None:
        env = self._env([{"rc": 0, "stdout": "cid-qmd-mcp\n"}])
        rc, out, err = self._run_with_pty(["mcp"], env)
        self.assertEqual(rc, 0, err)
        self.assertIn("fake-qmd-ok", out)
        self.assertEqual(self._calls()[1], ["exec", "-i", "cid-qmd-mcp", "qmd", "mcp"])

        self.log_file.unlink(missing_ok=True)
        env = self._env([{"rc": 0, "stdout": "cid-qmd-tty\n"}])
        rc, out, err = self._run_with_pty(["query", "notes"], env)
        self.assertEqual(rc, 0, err)
        self.assertIn("fake-qmd-ok", out)
        self.assertEqual(self._calls()[1], ["exec", "-it", "cid-qmd-tty", "qmd", "query", "notes"])

    def test_non_tty_retries_and_missing_container_fails_loud(self) -> None:
        env = self._env([{"rc": 0, "stdout": ""}, {"rc": 0, "stdout": "cid-qmd-ok\n"}])
        res = subprocess.run([str(self.script), "update"], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(
            self._calls()[-1],
            ["exec", "-i", "cid-qmd-ok", "qmd", "update"],
        )

        self.log_file.unlink(missing_ok=True)
        env = self._env([{"rc": 0, "stdout": ""}], retries="1")
        fail = subprocess.run([str(self.script), "mcp"], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(fail.returncode, 1)
        self.assertIn("odin_qmd", fail.stderr)
        self.assertEqual(len(self._calls()), 2)

    def test_qmd_systemd_units_match_contract(self) -> None:
        service_text = self.service.read_text(encoding="utf-8")
        timer_text = self.timer.read_text(encoding="utf-8")
        for expected in (
            "Type=oneshot",
            "User=raymund",
            "ExecStart=/bin/sh -c '/usr/local/bin/qmd update && /usr/local/bin/qmd embed'",
            "After=docker.service",
            "Wants=docker.service",
        ):
            self.assertIn(expected, service_text)
        for expected in (
            "OnCalendar=*-*-* 03:30:00",
            "RandomizedDelaySec=5m",
            "Persistent=true",
            "WantedBy=timers.target",
        ):
            self.assertIn(expected, timer_text)


if __name__ == "__main__":
    unittest.main()
