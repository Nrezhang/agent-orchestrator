"""Skills CLI integration and concrete worker skill resolution."""

import os
import re
import subprocess
from pathlib import Path

BOOTSTRAP = ["npx", "--yes", "skills", "add", "https://github.com/vercel-labs/skills",
             "--skill", "find-skills", "--agent", "codex", "--yes"]
PRESETS = {
    "designer": ("https://github.com/anthropics/skills", "frontend-design"),
    "frontend": ("https://github.com/vercel-labs/agent-skills", "vercel-react-best-practices"),
    "qa": ("https://github.com/obra/superpowers", "verification-before-completion"),
}


def catalog(project: Path) -> dict[str, Path]:
    """Project skills take precedence over user skills; retain actual source paths."""
    codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    roots = [codex_home / "skills", Path.home() / ".agents/skills",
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
