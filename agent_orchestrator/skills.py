"""Skills CLI integration and concrete worker skill resolution."""

from __future__ import annotations

import fcntl
import os
import re
import subprocess
from pathlib import Path

from .store import data_dir

PRESETS = {
    "designer": ("https://github.com/anthropics/skills", "frontend-design"),
    "frontend": ("https://github.com/vercel-labs/agent-skills", "vercel-react-best-practices"),
    "qa": ("https://github.com/obra/superpowers", "verification-before-completion"),
}


def shared_root() -> Path:
    override = os.environ.get("AGENT_ORCHESTRATOR_SKILLS_ROOT")
    if override:
        return Path(override).expanduser().resolve()
    checkout = Path(__file__).resolve().parent.parent
    if (checkout / "scripts/overseer").is_file():
        return checkout
    return data_dir() / "skills" / "shared"


def catalog() -> dict[str, Path]:
    """Later directories take precedence; retain actual source paths."""
    codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    shared = shared_root()
    roots = [codex_home / "skills", Path.home() / ".agents/skills",
             shared / ".codex/skills", shared / ".agents/skills"]
    result = {}
    for root in roots:
        if root.is_dir():
            for path in sorted(root.glob("*/SKILL.md")):
                if path.is_file():
                    result[path.parent.name] = path.resolve()
    return result


def resolve(name: str) -> Path:
    """A role name alone never counts as a skill assignment."""
    if not re.fullmatch(r"[a-zA-Z0-9_.-]+", name):
        raise ValueError("Use an installed skill name, for example frontend-design")
    path = catalog().get(name)
    if not path:
        raise ValueError(f"Skill '{name}' is not installed. Run /find {name}, then /install SOURCE NAME")
    if path.stat().st_size > 256 * 1024:
        raise ValueError("SKILL.md exceeds the 256 KiB limit")
    return path


def install(source: str, skill: str, *, source_dir: Path | None = None, if_missing: bool = False) -> str:
    """Install in the shared collection, resolving local sources from the caller."""
    if source.startswith("-") or not re.fullmatch(r"[a-zA-Z0-9_.-]+", skill):
        raise ValueError("Expected a repository source and a skill name")
    if source in (".", "..") or source.startswith(("./", "../")):
        source = str(((source_dir or Path.cwd()) / source).resolve())
    destination = shared_root()
    lock_dir = destination / ".agents"
    lock_dir.mkdir(parents=True, exist_ok=True)
    # All installs share the Skills CLI lockfile and installed bundles.
    with (lock_dir / "overseer-install.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if if_missing and skill in catalog():
            resolve(skill)
            return f"{skill} is already installed"
        output = run(["npx", "--yes", "skills", "add", source, "--skill", skill,
                      "--agent", "codex", "--yes"], destination)
        resolve(skill)
        return output


def run(argv: list[str], project: Path) -> str:
    """Bound package discovery so an offline registry cannot hang the console."""
    try:
        proc = subprocess.run(argv, cwd=project, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, timeout=120)
    except FileNotFoundError as exc:
        raise ValueError("Node.js/npx is required for skill discovery and installation") from exc
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Skills CLI timed out. Check network access and retry") from exc
    if proc.returncode:
        raise ValueError(proc.stdout[-4000:] or "Skills CLI failed")
    return proc.stdout[-12000:]


def bootstrap() -> str:
    return install("https://github.com/vercel-labs/skills", "find-skills", if_missing=True)


def install_managed(source: str, skill: str) -> str:
    if not re.fullmatch(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", source):
        raise ValueError("Automatic skill sources must be HTTPS GitHub repositories")
    return install(source, skill, if_missing=True)
