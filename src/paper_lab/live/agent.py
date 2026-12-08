"""Unattended side of the forward loop: git commit/push of its own outputs and the launchd
LaunchAgent definition (installed only by ``scripts/agent.sh install``, run by the user).

The loop commits ONLY its own paths (``COMMIT_PATHS``) with a pathspec commit, so whatever
else is staged or modified in the working tree is left alone. Files above 20 MB are never
committed (repository rule).
"""

from __future__ import annotations

import plistlib
import subprocess
from datetime import time
from pathlib import Path

LABEL = "com.paperlab.forward"
# raw bars are third-party data and stay local (.gitignore); only their manifest is committed
COMMIT_PATHS = ["data_archive/MANIFEST.csv", "journal", "reports/weekly_*.md"]
MAX_FILE_BYTES = 20 * 1024 * 1024


class CommitError(RuntimeError):
    pass


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=check, timeout=300
    )


def commit_outputs(repo: Path, message: str, paths: list[str] = COMMIT_PATHS) -> str | None:
    """Stage and commit ``paths`` only. Returns the new commit (short) or None if nothing
    changed."""
    # expand globs here: `git add` fails on a pattern that matches nothing yet
    paths = sorted({str(p.relative_to(repo)) for pat in paths for p in repo.glob(pat)})
    if not paths:
        return None
    _git(repo, "add", "-A", "--", *paths)
    staged = _git(repo, "diff", "--cached", "--name-only", "--", *paths).stdout.split()
    if not staged:
        return None
    big = [f for f in staged if (repo / f).is_file() and (repo / f).stat().st_size > MAX_FILE_BYTES]
    if big:
        _git(repo, "reset", "-q", "--", *paths)
        raise CommitError(f"refusing to commit files above 20 MB: {big}")
    _git(repo, "commit", "-q", "-m", message, "--", *paths)
    return _git(repo, "rev-parse", "--short=12", "HEAD").stdout.strip()


def push(repo: Path) -> tuple[bool, str]:
    r = _git(repo, "push", "-q", check=False)
    return r.returncode == 0, (r.stderr or r.stdout).strip()


def agent_label(config: Path) -> str:
    """One LaunchAgent per config file: the default config keeps the original label, every
    other config (e.g. configs/london.yaml) gets its own (com.paperlab.forward.london)."""
    return LABEL if config.name == "config.yaml" else f"{LABEL}.{config.stem}"


def commit_paths(journal: Path, reports: Path) -> list[str]:
    """What the forward loop of one config may commit: its journal and weekly reports."""
    return ["data_archive/MANIFEST.csv", journal.as_posix(), f"{reports.as_posix()}/weekly_*.md"]


def launch_agent_plist(
    repo: Path, uv: Path, schedule: list[time], config: Path = Path("config.yaml")
) -> bytes:
    """LaunchAgent: run the forward loop at the scheduled local times; a time missed while
    the Mac sleeps runs on wake (launchd coalesces it), and RunAtLoad catches up at login."""
    repo = repo.resolve()
    cfg_arg = "" if config.name == "config.yaml" else f" --config '{config.as_posix()}'"
    cmd = f"cd '{repo}' && exec '{uv}' run --frozen paper-lab{cfg_arg} forward --commit --push"
    label = agent_label(config)
    logs = repo / "logs"
    suffix = "" if label == LABEL else f".{config.stem}"
    plist = {
        "Label": label,
        "ProgramArguments": ["/bin/zsh", "-lc", cmd],
        "WorkingDirectory": str(repo),
        "StartCalendarInterval": [{"Hour": t.hour, "Minute": t.minute} for t in schedule],
        "RunAtLoad": True,
        "StandardOutPath": str(logs / f"launchd{suffix}.out.log"),
        "StandardErrorPath": str(logs / f"launchd{suffix}.err.log"),
        "ProcessType": "Background",
    }
    return plistlib.dumps(plist)
