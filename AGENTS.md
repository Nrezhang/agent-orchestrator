# Repository guidance

This is Agent Orchestrator. Its canonical command is `overseer`, its Python package is `agent_orchestrator`, and its repository/package name is `agent-orchestrator`.

- Python 3.9+. Textual is the terminal UI dependency; keep the engine standard-library-only. Preserve macOS and Linux terminal behavior.
- Read `README.md` and the architecture contract before changing execution or persistence.
- Keep provider calls behind `engine.py`; never run a live provider in tests.
- Task dispatch requires a real installed skill. Role labels are not skill assignments.
- Completion claims require check and independent review evidence for the current code before verification.
- Use temporary Git repos and fake Codex events in tests. Never modify real user state in tests.
- Run `python3 -m unittest discover -s tests -v` and `python3 -m compileall -q agent_orchestrator tests`.
- Changes to commands or lifecycle behavior include matching documentation and regression coverage.
- Never commit secrets, personal machine paths, SQLite state, generated worktrees or third-party skill bundles.
