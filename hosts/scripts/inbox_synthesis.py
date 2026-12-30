#!/usr/bin/env python3
"""Nightly headless agy inbox synthesis runner for the Obsidian Second Brain."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
from typing import Callable, Sequence

RAW_REL_DIR = Path("second-brain/00-inbox/raw")
PROCESSED_REL_DIR = Path("second-brain/00-inbox/processed")
LOG_REL_PATH = Path("second-brain/log.md")
INDEX_REL_PATH = Path("second-brain/index.md")
ALLOWED_TARGET_ROOTS = (
    PurePosixPath("second-brain/04-references"),
    PurePosixPath("second-brain/02-efforts"),
)
SYNTH_MARKER = "SYNTHESIZED_PATH:"
DEFAULT_VAULT_PATH = Path("/opt/atlas/vault")
DEFAULT_AGY_CONFIG_DIR = Path("/home/raymund/.gemini/antigravity-cli")
OAUTH_TOKEN_FILENAME = "antigravity-oauth-token"
FORBIDDEN_DASHES = ("\u2014", "\u2013")


class SynthesisError(RuntimeError):
    """Raised when inbox synthesis preconditions or verification fail."""


@dataclass(frozen=True)
class CommandOutput:
    returncode: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class SynthesisConfig:
    vault: Path
    dry_run: bool = False
    model: str | None = None
    timeout: int = 180


@dataclass(frozen=True)
class SynthesizedEntry:
    raw_name: str
    target_rel: str
    wiki_link: str


@dataclass(frozen=True)
class SynthesisResult:
    processed: tuple[SynthesizedEntry, ...]
    skipped_empty: bool
    dry_run: bool
    committed: bool


AgyRunner = Callable[[Sequence[str], int, Path], CommandOutput]
GitRunner = Callable[[Sequence[str], Path], CommandOutput]
WhichFn = Callable[[str], str | None]


def _ascii_safe(value: str) -> str:
    return value.encode("ascii", errors="replace").decode("ascii")


def _split_frontmatter(text: str) -> tuple[list[str] | None, str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None, text
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            body = "\n".join(lines[idx + 1 :])
            if text.endswith("\n"):
                body += "\n"
            return lines[1:idx], body
    return None, text


def _frontmatter_value(fm_lines: Sequence[str], key: str) -> str | None:
    prefix = f"{key}:"
    for line in fm_lines:
        stripped = line.lstrip()
        if stripped != line or not stripped.startswith(prefix):
            continue
        return stripped[len(prefix) :].strip().strip("'\"")
    return None


def _has_nonempty_areas(fm_lines: Sequence[str]) -> bool:
    for idx, line in enumerate(fm_lines):
        if line != line.lstrip() or not line.startswith("areas:"):
            continue
        raw_val = line[len("areas:") :].strip()
        if raw_val.startswith("[") and raw_val.endswith("]"):
            inner = raw_val[1:-1].strip().strip("'\"")
            return bool(inner)
        if raw_val and raw_val.lower() not in ("null", "~", '""', "''"):
            return True
        return _has_yaml_list_item(fm_lines[idx + 1 :])
    return False


def _has_yaml_list_item(lines: Sequence[str]) -> bool:
    for line in lines:
        if not line.strip():
            continue
        if line == line.lstrip():
            return False
        stripped = line.strip()
        if stripped.startswith("-"):
            item = stripped[1:].strip().strip("'\"")
            if item:
                return True
    return False


def _set_frontmatter_key(fm_lines: Sequence[str], key: str, value: str) -> list[str]:
    prefix = f"{key}:"
    updated: list[str] = []
    replaced = False
    for line in fm_lines:
        if line == line.lstrip() and line.startswith(prefix):
            updated.append(f"{key}: {value}")
            replaced = True
        else:
            updated.append(line)
    if not replaced:
        updated.append(f"{key}: {value}")
    return updated


def _render_note(fm_lines: Sequence[str], body: str) -> str:
    header = "---\n" + "\n".join(fm_lines) + "\n---\n"
    if not body:
        return header
    return header + body


def _is_unprocessed(text: str) -> bool:
    fm_lines, _ = _split_frontmatter(text)
    if fm_lines is None:
        return False
    status = _frontmatter_value(fm_lines, "status")
    return status is not None and status.lower() == "unprocessed"


def _find_unprocessed_notes(raw_dir: Path) -> list[Path]:
    if not raw_dir.is_dir():
        raise SynthesisError(f"Missing inbox raw directory: {raw_dir}")
    pending: list[Path] = []
    for path in sorted(raw_dir.glob("*.md")):
        if path.is_file() and _is_unprocessed(path.read_text(encoding="utf-8")):
            pending.append(path)
    return pending


def _validate_agy_environment(which_fn: WhichFn) -> str:
    agy_bin = which_fn("agy")
    if not agy_bin:
        raise SynthesisError("Missing required binary: agy")
    config_raw = os.environ.get("ANTIGRAVITY_CONFIG_DIR", "").strip()
    config_dir = Path(config_raw) if config_raw else DEFAULT_AGY_CONFIG_DIR
    token_path = config_dir / OAUTH_TOKEN_FILENAME
    if not token_path.is_file():
        raise SynthesisError(f"Missing required agy OAuth token: {token_path}")
    return agy_bin


def _build_agy_prompt(raw_rel: str, today_iso: str) -> str:
    return (
        f"Synthesize the inbox note at {raw_rel} into one linked atomic Markdown note. "
        "Use only read_file, write_file, and qmd MCP tools; do not run shell commands or edit git state (the caller validates hygiene and commits). "
        "Place evergreen knowledge under second-brain/04-references/concepts/<Title>.md "
        "or actionable projects under second-brain/02-efforts/backlog/<Effort>/<Effort>.md. "
        "Include YAML frontmatter with type, areas: [...], a 1-line description:, "
        f"updated_date: {today_iso}, and publish: false. "
        "Link related vault notes using Obsidian wikilinks where helpful. "
        "Use ASCII punctuation only with zero em dashes and zero en dashes. "
        "Do not edit or move the raw inbox file, log.md, index.md, or Forge/ submodules. "
        f"End your response with one line: {SYNTH_MARKER} <vault-relative-path.md>"
    )


def _build_agy_command(agy_bin: str, prompt: str, config: SynthesisConfig) -> list[str]:
    cmd = [
        agy_bin,
        "--no-server",
        "--mode",
        "auto",
        "--add-dir",
        str(config.vault),
        "--print-timeout",
        f"{config.timeout}s",
    ]
    if config.model:
        cmd.extend(["--model", config.model])
    cmd.extend(["-p", prompt])
    return cmd


def _format_stderr_snippet(stderr: str, limit: int = 300) -> str:
    normalized = _ascii_safe(" ".join(stderr.split()))
    if len(normalized) <= limit:
        return normalized
    return normalized[: limit - 3] + "..."


def _extract_synthesized_path(stdout: str, stderr: str = "") -> str:
    matched: str | None = None
    for line in stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith(SYNTH_MARKER):
            candidate = stripped[len(SYNTH_MARKER) :].strip().strip("`")
            if candidate:
                matched = candidate
    if not matched:
        err_snippet = _format_stderr_snippet(stderr)
        if err_snippet:
            raise SynthesisError(
                f"agy output did not contain {SYNTH_MARKER} <path> (stderr: {err_snippet})"
            )
        raise SynthesisError(f"agy output did not contain {SYNTH_MARKER} <path>")
    return matched


def _is_allowed_target_rel(rel_posix: PurePosixPath) -> bool:
    for root in ALLOWED_TARGET_ROOTS:
        try:
            rel_posix.relative_to(root)
            return rel_posix != root
        except ValueError:
            continue
    return False


def _validate_target_note(vault: Path, raw_rel_target: str) -> tuple[Path, str]:
    normalized = raw_rel_target.replace("\\", "/").lstrip("./")
    if not normalized or normalized.startswith("/") or "\\" in raw_rel_target:
        raise SynthesisError(f"Invalid synthesized path: {raw_rel_target}")
    rel_posix = PurePosixPath(normalized)
    if ".." in rel_posix.parts or rel_posix.suffix != ".md":
        raise SynthesisError(f"Unsafe or non-markdown synthesized path: {raw_rel_target}")
    if not _is_allowed_target_rel(rel_posix):
        raise SynthesisError(
            f"Synthesized path outside allowed folders: {rel_posix.as_posix()}"
        )
    vault_root = vault.resolve()
    target_path = (vault / Path(*rel_posix.parts)).resolve()
    if vault_root not in target_path.parents or not target_path.is_file():
        raise SynthesisError(f"Synthesized note missing on disk: {rel_posix.as_posix()}")
    content = target_path.read_text(encoding="utf-8")
    if not content.strip():
        raise SynthesisError(f"Synthesized note is empty: {rel_posix.as_posix()}")
    if any(dash in content for dash in FORBIDDEN_DASHES):
        raise SynthesisError(f"Synthesized note contains forbidden dash: {rel_posix.as_posix()}")
    fm_lines, _ = _split_frontmatter(content)
    if fm_lines is None:
        raise SynthesisError(f"Synthesized note missing YAML frontmatter: {rel_posix.as_posix()}")
    if not _has_nonempty_areas(fm_lines):
        raise SynthesisError(
            f"Synthesized note missing non-empty areas frontmatter: {rel_posix.as_posix()}"
        )
    description = _frontmatter_value(fm_lines, "description")
    if not description:
        raise SynthesisError(
            f"Synthesized note missing description frontmatter: {rel_posix.as_posix()}"
        )
    return target_path, rel_posix.as_posix()


def _wiki_link_for(rel_target: str) -> str:
    stem = rel_target
    if stem.startswith("second-brain/"):
        stem = stem[len("second-brain/") :]
    if stem.endswith(".md"):
        stem = stem[:-3]
    return f"[[{stem}]]"


def _move_raw_to_processed(raw_path: Path, processed_dir: Path, today_iso: str, wiki_link: str) -> None:
    text = raw_path.read_text(encoding="utf-8")
    fm_lines, body = _split_frontmatter(text)
    if fm_lines is None:
        raise SynthesisError(f"Raw note lost frontmatter: {raw_path}")
    updated_fm = _set_frontmatter_key(fm_lines, "status", "processed")
    updated_fm = _set_frontmatter_key(updated_fm, "processed_date", today_iso)
    updated_fm = _set_frontmatter_key(updated_fm, "synthesized_note", f'"{wiki_link}"')
    processed_dir.mkdir(parents=True, exist_ok=True)
    dest_path = processed_dir / raw_path.name
    if dest_path.exists():
        raise SynthesisError(f"Processed destination already exists: {dest_path}")
    dest_path.write_text(_render_note(updated_fm, body), encoding="utf-8")
    raw_path.unlink()


def _update_index_date(index_path: Path, today_iso: str) -> None:
    if not index_path.is_file():
        raise SynthesisError(f"Missing vault index file: {index_path}")
    text = index_path.read_text(encoding="utf-8")
    fm_lines, body = _split_frontmatter(text)
    if fm_lines is None:
        raise SynthesisError(f"Vault index missing YAML frontmatter: {index_path}")
    updated_fm = _set_frontmatter_key(fm_lines, "updated_date", today_iso)
    index_path.write_text(_render_note(updated_fm, body), encoding="utf-8")


def _append_log_entry(log_path: Path, today_iso: str, entries: Sequence[SynthesizedEntry]) -> None:
    if not log_path.is_file():
        raise SynthesisError(f"Missing vault log file: {log_path}")
    text = log_path.read_text(encoding="utf-8")
    fm_lines, body = _split_frontmatter(text)
    if fm_lines is None:
        raise SynthesisError(f"Vault log missing YAML frontmatter: {log_path}")
    updated_fm = _set_frontmatter_key(fm_lines, "updated_date", today_iso)
    bullets = [
        f"- Processed `{entry.raw_name}` -> {entry.wiki_link} (`{entry.target_rel}`)."
        for entry in entries
    ]
    block = f"\n## {today_iso} - Inbox Synthesis\n\n" + "\n".join(bullets) + "\n"
    new_body = body.rstrip() + "\n" + block if body.strip() else block.lstrip("\n")
    log_path.write_text(_render_note(updated_fm, new_body), encoding="utf-8")


def _default_agy_runner(argv: Sequence[str], timeout: int, cwd: Path) -> CommandOutput:
    try:
        proc = subprocess.run(
            list(argv),
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout + 30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SynthesisError(f"agy execution failed: {exc}") from exc
    return CommandOutput(proc.returncode, proc.stdout, proc.stderr)


def _default_git_runner(argv: Sequence[str], vault: Path) -> CommandOutput:
    try:
        proc = subprocess.run(
            ["git", "-C", str(vault), *argv],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise SynthesisError(f"git execution failed: {exc}") from exc
    return CommandOutput(proc.returncode, proc.stdout, proc.stderr)


def _collect_touched_git_paths(entries: Sequence[SynthesizedEntry]) -> list[str]:
    paths: list[str] = []
    for entry in entries:
        candidates = (
            (RAW_REL_DIR / entry.raw_name).as_posix(),
            (PROCESSED_REL_DIR / entry.raw_name).as_posix(),
            entry.target_rel,
        )
        for rel in candidates:
            if rel not in paths:
                paths.append(rel)
    for rel in (LOG_REL_PATH.as_posix(), INDEX_REL_PATH.as_posix()):
        if rel not in paths:
            paths.append(rel)
    return paths


def _filter_stageable_paths(
    vault: Path,
    candidates: Sequence[str],
    git_runner: GitRunner,
) -> list[str]:
    tracked_res = git_runner(["ls-files", "--", *candidates], vault)
    if tracked_res.returncode != 0:
        detail = _ascii_safe(tracked_res.stderr.strip() or tracked_res.stdout.strip())
        raise SynthesisError(f"git ls-files failed: {detail}")
    tracked = {line.strip() for line in tracked_res.stdout.splitlines() if line.strip()}
    return [rel for rel in candidates if (vault / rel).exists() or rel in tracked]


def _commit_scoped_changes(
    vault: Path,
    today_iso: str,
    entries: Sequence[SynthesizedEntry],
    git_runner: GitRunner,
) -> None:
    touched = _collect_touched_git_paths(entries)
    stageable = _filter_stageable_paths(vault, touched, git_runner)
    if not stageable:
        raise SynthesisError("No scoped vault paths exist to commit")
    add_res = git_runner(["add", "-A", "--", *stageable], vault)
    if add_res.returncode != 0:
        detail = _ascii_safe(add_res.stderr.strip() or add_res.stdout.strip())
        raise SynthesisError(f"git add failed: {detail}")
    diff_res = git_runner(["diff", "--cached", "--name-only", "--", *stageable], vault)
    if diff_res.returncode != 0:
        detail = _ascii_safe(diff_res.stderr.strip() or diff_res.stdout.strip())
        raise SynthesisError(f"git diff --cached failed: {detail}")
    staged = [line.strip() for line in diff_res.stdout.splitlines() if line.strip()]
    if not staged:
        raise SynthesisError("No scoped vault changes staged to commit")
    message = f"chore(vault): synthesize {len(entries)} inbox note(s) ({today_iso})"
    commit_res = git_runner(["commit", "-m", message, "--", *staged], vault)
    if commit_res.returncode != 0:
        detail = _ascii_safe(commit_res.stderr.strip() or commit_res.stdout.strip())
        raise SynthesisError(f"git commit failed: {detail}")


def _process_single_note(
    raw_path: Path,
    config: SynthesisConfig,
    agy_bin: str,
    today_iso: str,
    agy_runner: AgyRunner,
) -> SynthesizedEntry:
    raw_rel = raw_path.relative_to(config.vault).as_posix()
    prompt = _build_agy_prompt(raw_rel, today_iso)
    cmd = _build_agy_command(agy_bin, prompt, config)
    output = agy_runner(cmd, config.timeout, config.vault)
    if output.returncode != 0:
        detail = _ascii_safe(output.stderr.strip() or output.stdout.strip())
        raise SynthesisError(f"agy failed for {raw_path.name}: {detail}")
    reported_rel = _extract_synthesized_path(output.stdout, output.stderr)
    _, verified_rel = _validate_target_note(config.vault, reported_rel)
    wiki_link = _wiki_link_for(verified_rel)
    _move_raw_to_processed(
        raw_path,
        config.vault / PROCESSED_REL_DIR,
        today_iso,
        wiki_link,
    )
    return SynthesizedEntry(
        raw_name=raw_path.name,
        target_rel=verified_rel,
        wiki_link=wiki_link,
    )


def synthesize_inbox(
    config: SynthesisConfig,
    *,
    agy_runner: AgyRunner | None = None,
    git_runner: GitRunner | None = None,
    today: date | None = None,
    which_fn: WhichFn | None = None,
) -> SynthesisResult:
    if config.timeout <= 0:
        raise SynthesisError(f"Timeout must be positive, got {config.timeout}")
    pending = _find_unprocessed_notes(config.vault / RAW_REL_DIR)
    if not pending:
        print("[inbox-synthesis] No unprocessed notes found. Exiting.")
        return SynthesisResult(processed=(), skipped_empty=True, dry_run=config.dry_run, committed=False)

    resolver = which_fn or shutil.which
    agy_bin = _validate_agy_environment(resolver) if agy_runner is None else "agy"
    if config.dry_run:
        names = ", ".join(_ascii_safe(path.name) for path in pending)
        print(f"[inbox-synthesis] DRY RUN: {len(pending)} unprocessed note(s): {names}")
        return SynthesisResult(processed=(), skipped_empty=False, dry_run=True, committed=False)

    run_agy = agy_runner or _default_agy_runner
    run_git = git_runner or _default_git_runner
    today_iso = (today or date.today()).isoformat()
    entries = [
        _process_single_note(raw_path, config, agy_bin, today_iso, run_agy)
        for raw_path in pending
    ]
    _append_log_entry(config.vault / LOG_REL_PATH, today_iso, entries)
    _update_index_date(config.vault / INDEX_REL_PATH, today_iso)
    _commit_scoped_changes(config.vault, today_iso, entries, run_git)
    print(f"[inbox-synthesis] Synthesized and committed {len(entries)} note(s).")
    return SynthesisResult(
        processed=tuple(entries),
        skipped_empty=False,
        dry_run=False,
        committed=True,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Synthesize unprocessed Second Brain inbox notes using headless agy."
    )
    parser.add_argument(
        "--vault",
        type=Path,
        default=DEFAULT_VAULT_PATH,
        help="Path to the Obsidian vault root (default: /opt/atlas/vault)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report unprocessed notes without calling agy, editing files, or committing",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Optional model override passed to agy --model",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=180,
        help="Per-note agy print timeout in seconds (default: 180)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config = SynthesisConfig(
        vault=args.vault,
        dry_run=args.dry_run,
        model=args.model,
        timeout=args.timeout,
    )
    try:
        synthesize_inbox(config)
    except SynthesisError as exc:
        print(f"[inbox-synthesis] ERROR: {_ascii_safe(str(exc))}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
