"""Skills CLI integration and concrete worker skill resolution."""

import fcntl
import hashlib
import os
import re
import subprocess
from pathlib import Path

from .store import data_dir

BOOTSTRAP = ["npx", "--yes", "skills", "add", "https://github.com/vercel-labs/skills",
             "--skill", "find-skills", "--agent", "codex", "--yes"]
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


def catalog(project: Path) -> dict[str, Path]:
    """Later directories take precedence; retain actual source paths."""
    codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    legacy = managed_root(project)
    shared = shared_root()
    roots = [legacy / ".agents/skills", legacy / ".codex/skills",
             codex_home / "skills", Path.home() / ".agents/skills",
             shared / ".codex/skills", shared / ".agents/skills",
             project / ".codex/skills", project / ".agents/skills"]
    result = {}
    for root in roots:
        if root.is_dir():
            for path in sorted(root.glob("*/SKILL.md")):
                if path.is_file():
                    result[path.parent.name] = path.resolve()
    return result


def resolve(project: Path, name: str) -> Path:
    """A role name alone never counts as a skill assignment."""
    if not re.fullmatch(r"[a-zA-Z0-9_.-]+", name):
        raise ValueError("Use an installed skill name, for example frontend-design")
    path = catalog(project).get(name)
    if not path:
        raise ValueError(f"Skill '{name}' is not installed. Run /find {name}, then /install SOURCE NAME")
    if path.stat().st_size > 256 * 1024:
        raise ValueError("SKILL.md exceeds the 256 KiB limit")
    return path


def install(project: Path, source: str, skill: str) -> str:
    """Install only the explicitly selected skill through the requested CLI."""
    if source.startswith("-") or not re.fullmatch(r"[a-zA-Z0-9_.-]+", skill):
        raise ValueError("Expected a repository source and a skill name")
    argv = ["npx", "--yes", "skills", "add", source, "--skill", skill,
            "--agent", "codex", "--yes"]
    return run(argv, project)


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


def bootstrap(project: Path) -> str:
    if "find-skills" in catalog(project):
        return "find-skills is already installed"
    return run(BOOTSTRAP, project)


def managed_root(project: Path) -> Path:
    key = hashlib.sha256(str(project.resolve()).encode()).hexdigest()[:24]
    return data_dir() / "skills" / key


def install_managed(project: Path, source: str, skill: str) -> str:
    if not re.fullmatch(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", source):
        raise ValueError("Automatic skill sources must be HTTPS GitHub repositories")
    destination = shared_root()
    lock_dir = destination / ".agents"
    lock_dir.mkdir(parents=True, exist_ok=True)
    # Concurrent leads share the Skills CLI lockfile and installed bundles.
    with (lock_dir / "overseer-install.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if skill in catalog(project):
            resolve(project, skill)
            return f"{skill} is already installed"
        output = install(destination, source, skill)
        resolve(project, skill)
        return output
