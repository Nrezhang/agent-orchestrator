# Contributing

Use Python 3.9+ and the standard library. Run `python3 -m unittest discover -s tests -v` and `python3 -m compileall -q agent_orchestrator tests` before a pull request. Tests must use temporary repositories, skill fixtures and a fake provider; never call paid models or alter a contributor's real projects.

Keep task transitions transactional. Every orchestrator-created worker and reviewer must have a concrete installed skill. A turn finishing is not task verification. Check and review evidence must match the current source fingerprint. Preserve branches and conversations on failure.

Keep network/package operations explicit. Never persist credentials, include personal paths or commit runtime data. Respect the target project's instructions. Use Conventional Commit subjects and describe behavior plus validation in pull requests.
