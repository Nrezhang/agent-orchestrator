"""Combine task branches and publish one evidence-backed PR per feature."""

import json
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from . import engine, inbox
from .store import dumps, uid


def check_command(store, project_id):
    """Checks come from operator configuration, never model-generated shell text."""
    return read_project_check(store.root, project_id)


def valid_check(command):
    return isinstance(command, list) and bool(command) and all(
        isinstance(arg, str) and arg and "\0" not in arg for arg in command)


class ProjectCheckConfigurationError(ValueError):
    """The project has no usable configured check command."""


class CheckSettingsFileError(ProjectCheckConfigurationError):
    """The settings file must be repaired before project entries can be edited."""


def read_check_settings(root):
    path = root / "checks.json"
    try:
        settings = json.loads(path.read_text())
        if not isinstance(settings, dict):
            raise ValueError("expected a JSON object mapping project IDs to commands")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise CheckSettingsFileError(
            f"Cannot load {path}: {exc}. Repair or restore the settings file, preserving other projects' commands, then reopen Inbox."
        ) from exc
    return settings


def read_project_check(root, project_id):
    settings = read_check_settings(root)
    if project_id not in settings:
        raise ProjectCheckConfigurationError("Configure this project's check in Lead with /feature-check COMMAND [ARGS]")
    command = settings[project_id]
    if not valid_check(command):
        raise ProjectCheckConfigurationError("Project check must be a nonempty argument list in checks.json")
    return command


def feature(store, feature_id):
    return store.one("SELECT * FROM features WHERE id=?", (feature_id,))


@contextmanager
def locked(store, feature_id, wait=False):
    import fcntl
    directory = store.root / "locks"
    directory.mkdir(exist_ok=True)
    # IDs come from the ledger; hash them before using them as filenames.
    import hashlib
    path = directory / (hashlib.sha256(feature_id.encode()).hexdigest() + ".lock")
    with path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def block(store, item, error):
    text = str(error)[:2000]
    store.write("UPDATE features SET status='blocked',error=?,updated=? WHERE id=?",
                (text, time.time(), item["id"]))
    lead = store.one("SELECT id FROM chats WHERE project=? AND role='lead'", (item["project"],))
    store.message(lead["id"], "desk", f"Feature {item['title']} needs attention: {text}")


def active_runs(store, item):
    return store.rows("""SELECT r.id FROM runs r JOIN chats c ON c.id=r.chat
        JOIN tasks t ON c.id=t.chat OR c.parent=t.chat
        WHERE r.status='running' AND (t.feature=? OR t.id=?)""",
        (item["id"], item["integration_task"]))


def member_revisions(store, item):
    tasks = store.rows("SELECT * FROM tasks WHERE feature=? ORDER BY created,id", (item["id"],))
    if not tasks:
        raise ValueError("Feature has no implementation tasks")
    revisions = {}
    for task in tasks:
        if task["status"] != "verified" or not engine.certify(store, task["id"]):
            raise ValueError("Waiting for current check and independent review: " + task["title"])
        chat = store.chat(task["chat"])
        if engine.git(chat["cwd"], "status", "--porcelain"):
            raise ValueError("Commit intended changes before integration, then recheck and review: " + task["title"])
        if engine.git(chat["cwd"], "branch", "--show-current") != task["branch"]:
            raise ValueError("Worker changed branches: " + task["title"])
        revision = engine.git(chat["cwd"], "rev-parse", "HEAD")
        engine.git(chat["cwd"], "merge-base", "--is-ancestor", item["base"], task["base"])
        engine.git(chat["cwd"], "merge-base", "--is-ancestor", task["base"], revision)
        revisions[task["id"]] = revision
    return revisions


def advance(store, feature_id):
    """Called by lifecycle pumps, never by read-only status requests."""
    with locked(store, feature_id) as acquired:
        if acquired:
            _advance(store, feature_id)


def _advance(store, feature_id):
    item = feature(store, feature_id)
    if item["status"] == "waiting":
        if not _release_dependencies(store, item):
            return
        item = feature(store, feature_id)
    if item["status"] == "building":
        if active_runs(store, item):
            return
        tasks = store.rows("SELECT status FROM tasks WHERE feature=?", (feature_id,))
        if not tasks or any(task["status"] != "verified" for task in tasks):
            return
        with store.db:
            claimed = store.db.execute("""UPDATE features SET status='integrating',updated=? WHERE id=? AND status='building'
                AND NOT EXISTS (SELECT 1 FROM tasks WHERE feature=? AND status!='verified')""",
                                       (time.time(), feature_id, feature_id)).rowcount
        if not claimed:
            return
        try:
            integrate(store, item)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            block(store, item, exc)
    elif item["status"] == "reviewing" and item["integration_task"]:
        task = store.task(item["integration_task"])
        reviews = store.rows("SELECT verdict FROM reviews WHERE task=? ORDER BY id DESC LIMIT 1", (task["id"],))
        if active_runs(store, item):
            return
        if not engine.certify(store, task["id"]):
            if reviews and reviews[0]["verdict"] == "fail":
                block(store, item, "Combined feature review found issues. Repair the integration worktree, then retry the feature.")
            return
        with store.db:
            claimed = store.db.execute("UPDATE features SET status='publishing',updated=? WHERE id=? AND status='reviewing'",
                                       (time.time(), feature_id)).rowcount
        if not claimed:
            return
        try:
            publish(store, item)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            block(store, item, exc)


def integrate(store, item):
    revisions = member_revisions(store, item)
    command = json.loads(item["check_command"])
    if not isinstance(command, list) or not command or any(not isinstance(arg, str) or not arg or "\0" in arg for arg in command):
        raise ValueError("Feature has no valid configured check; configure a check and retry")
    project = store.one("SELECT * FROM projects WHERE id=?", (item["project"],))
    cwd = store.root / "worktrees" / item["id"]
    if not cwd.exists():
        cwd.parent.mkdir(exist_ok=True)
        branches = engine.git(project["path"], "for-each-ref", "--format=%(refname)", "refs/heads/" + item["branch"]).splitlines()
        if "refs/heads/" + item["branch"] in branches:
            engine.git(project["path"], "merge-base", "--is-ancestor", item["base"], "refs/heads/" + item["branch"])
            engine.git(project["path"], "worktree", "add", str(cwd), item["branch"])
        else:
            engine.git(project["path"], "worktree", "add", "-b", item["branch"], str(cwd), item["base"])
    if engine.git(cwd, "branch", "--show-current") != item["branch"]:
        raise ValueError("Integration worktree is on an unexpected branch")
    if item["integration_task"]:
        task_id = item["integration_task"]
        store.write("UPDATE tasks SET status='needs_review',prompt=?,title=?,updated=? WHERE id=?",
                    (item["prompt"], "Integration: " + item["title"], time.time(), task_id))
    else:
        lead = store.one("SELECT id FROM chats WHERE project=? AND role='lead'", (item["project"],))
        task_id, chat_id, now = uid("t-"), uid("c-"), time.time()
        implementation = store.task(next(iter(revisions)))
        skill = implementation["skill"]
        skill_path = engine.skills.resolve(skill)
        with store.db:
            store.db.execute("""INSERT INTO chats
                (id,project,parent,name,role,skill,skill_path,cwd,branch,status,created,updated)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""", (chat_id, item["project"], lead["id"],
                    "Integration: " + item["title"], "worker", skill, str(skill_path),
                    str(cwd), item["branch"], "finished", now, now))
            store.db.execute("""INSERT INTO tasks
                (id,project,chat,title,prompt,skill,skill_path,definition_of_done,status,branch,base,created,updated)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""", (task_id, item["project"], chat_id,
                    "Integration: " + item["title"], item["prompt"], skill, str(skill_path),
                    "All feature acceptance criteria work together; configured integration checks pass.",
                    "needs_review", item["branch"], item["base"], now, now))
            store.db.execute("UPDATE features SET integration_task=? WHERE id=?", (task_id, item["id"]))
    store.write("UPDATE features SET input_revision=?,error='',updated=? WHERE id=?",
                (dumps(revisions), time.time(), item["id"]))
    from .lead_actions import after_check_failure
    try:
        if engine.git(cwd, "status", "--porcelain"):
            raise ValueError("Integration has uncommitted changes or conflicts. Resolve and commit intended changes.")
        for revision in revisions.values():
            # Keep conflicts intact for a scoped repair worker; never reset files.
            engine.git(cwd, "merge", "--no-edit", "--no-ff", revision)
    except ValueError as exc:
        after_check_failure(store, task_id, ["Repair combined-feature integration and commit the resolution: " + str(exc)], integration_locked=True)
        return
    if engine.verify(store, task_id, command):
        after_check_failure(store, task_id, ["Combined feature check failed. Inspect its recorded output and repair the combined feature."], integration_locked=True)
        return
    store.write("UPDATE features SET status='reviewing',updated=? WHERE id=?", (time.time(), item["id"]))
    engine.review(store, task_id, item["review_skill"])


def github_repo(cwd):
    import re
    def repository(remote):
        match = re.fullmatch(r"(?:https://github\.com/|git@github\.com:)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?", remote)
        return match[1] if match else None
    remote = repository(engine.git(cwd, "remote", "get-url", "origin"))
    pushes = engine.git(cwd, "remote", "get-url", "--push", "--all", "origin").splitlines()
    if not remote or len(pushes) != 1 or repository(pushes[0]) != remote:
        raise ValueError("Feature PRs require an origin remote on github.com")
    return remote


def gh(cwd, *args):
    process = subprocess.run(["gh", *args], cwd=cwd, text=True, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, timeout=60)
    if process.returncode:
        raise ValueError(process.stderr.strip()[:2000] or "GitHub command failed")
    return process.stdout.strip()


def publish(store, item):
    import re
    item = feature(store, item["id"])
    if active_runs(store, item):
        raise ValueError("Wait for all feature workers and reviewers before publication")
    if member_revisions(store, item) != json.loads(item["input_revision"]):
        raise ValueError("Worker changes changed after integration. Retry to integrate and review the current code.")
    task = store.task(item["integration_task"])
    cwd = store.chat(task["chat"])["cwd"]
    if engine.git(cwd, "status", "--porcelain") or not engine.certify(store, task["id"]):
        raise ValueError("Combined feature changed after verification; retry checks and review")
    repo = github_repo(cwd)
    revision = engine.git(cwd, "rev-parse", "HEAD")
    existing = json.loads(gh(cwd, "pr", "list", "--repo", repo, "--head", item["branch"],
                             "--state", "all", "--json", "url,state,headRefName,baseRefName,isCrossRepository", "--limit", "100"))
    if not isinstance(existing, list) or len(existing) > 1 or any(not isinstance(pr, dict) for pr in existing):
        raise ValueError("Could not identify a unique feature pull request")
    if existing and existing[0].get("state") != "OPEN":
        raise ValueError("This feature PR is already closed or merged; start a new feature for further work")
    if existing and (existing[0].get("headRefName") != item["branch"] or existing[0].get("baseRefName") != item["target_branch"]):
        raise ValueError("Existing PR does not match this feature's head and target branches")
    if existing and existing[0].get("isCrossRepository") is not False:
        raise ValueError("Existing PR head must belong to the origin repository, not a fork")
    url_pattern = r"https://github\.com/" + re.escape(repo) + r"/pull/[0-9]+"
    if existing and not re.fullmatch(url_pattern, str(existing[0].get("url", ""))):
        raise ValueError("Existing PR URL does not match the origin repository")
    if member_revisions(store, item) != json.loads(item["input_revision"]) or not engine.certify(store, task["id"]):
        raise ValueError("Feature evidence changed while preparing publication; retry")
    # Never force-push: remote divergence must be inspected rather than overwritten.
    engine.git(cwd, "push", "origin", revision + ":refs/heads/" + item["branch"])
    if existing:
        url = existing[0]["url"]
    else:
        body = (item["title"] + "\n\nValidation: configured feature check passed; independent review "
                "passed against the combined committed changes.\n")
        with tempfile.TemporaryDirectory(prefix="feature-pr-", dir=store.root) as temporary:
            path = Path(temporary) / "body.txt"
            path.write_text(body)
            url = gh(cwd, "pr", "create", "--repo", repo, "--head", item["branch"],
                     "--base", item["target_branch"], "--title", item["title"][:200],
                     "--body-file", str(path))
    if not re.fullmatch(url_pattern, url):
        raise ValueError("GitHub did not return a pull request URL")
    with store.db:
        store.db.execute("UPDATE features SET status='pr_open',pr=?,error='',updated=? WHERE id=?",
                         (url, time.time(), item["id"]))
        store.db.execute("UPDATE tasks SET pr=? WHERE feature=? OR id=?", (url, item["id"], task["id"]))
    lead = store.one("SELECT id FROM chats WHERE project=? AND role='lead'", (item["project"],))
    store.message(lead["id"], "desk", f"Feature ready: {item['title']}\n{url}")


def retry(store, feature_id):
    with locked(store, feature_id) as acquired:
        if not acquired:
            raise ValueError("Feature integration or publication is already running")
        result = _retry(store, feature_id)
    if feature(store, feature_id)["status"] == "building" and store.rows(
            "SELECT id FROM tasks WHERE feature=? AND status='queued'", (feature_id,)):
        engine.pump(store)
    return result


def _retry(store, feature_id):
    item = feature(store, feature_id)
    if item["status"] == "pr_open":
        return item["pr"]
    if active_runs(store, item):
        raise ValueError("Wait for the feature's workers and reviewers before retrying")
    if item.get("depends_on") and item["status"] == "waiting":
        if not _release_dependencies(store, item):
            return "Feature is waiting for its prerequisite PR to merge into the target branch"
    command = check_command(store, item["project"])
    store.write("UPDATE features SET status='building',check_command=?,error='',updated=? WHERE id=?",
                (dumps(command), time.time(), feature_id))
    from .lead_actions import after_worker
    for task in store.rows("SELECT * FROM tasks WHERE feature=? AND status IN ('needs_review','verified') ORDER BY created", (feature_id,)):
        if not task["chat"] or store.chat(task["chat"])["status"] != "finished":
            continue
        if engine.certify(store, task["id"]):
            continue
        after_worker(store, task["id"])
        current = store.task(task["id"])
        if current["status"] != "needs_review":
            continue
        with store.db:
            store.db.execute("UPDATE automatic_reviews SET attempted=1 WHERE task=?", (task["id"],))
        engine.review(store, task["id"], item["review_skill"])
    _advance(store, feature_id)
    return "Feature retry: " + feature(store, feature_id)["status"]


def release_dependencies(store, feature_id):
    with locked(store, feature_id) as acquired:
        return _release_dependencies(store, feature(store, feature_id)) if acquired else False


def _release_dependencies(store, item):
    if item["status"] != "waiting":
        return True
    if not item.get("depends_on"):
        return item["status"] != "waiting"
    prerequisite = feature(store, item["depends_on"])
    if prerequisite["project"] != item["project"]:
        raise ValueError("Feature dependency belongs to another project")
    if not prerequisite["pr"]:
        return False
    project = store.one("SELECT * FROM projects WHERE id=?", (item["project"],))
    try:
        repo = github_repo(project["path"])
        result = json.loads(gh(project["path"], "pr", "view", prerequisite["pr"],
                               "--repo", repo, "--json", "state,mergeCommit"))
        if result.get("state") != "MERGED":
            return False
        merge = result.get("mergeCommit")
        commit = merge.get("oid") if isinstance(merge, dict) else None
        import re
        if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40,64}", commit):
            raise ValueError("Merged prerequisite PR did not report a merge commit")
        target = item["target_branch"]
        engine.git(project["path"], "check-ref-format", "refs/heads/" + target)
        remote = "refs/remotes/origin/" + target
        engine.git(project["path"], "fetch", "origin", "refs/heads/" + target + ":" + remote)
        engine.git(project["path"], "merge-base", "--is-ancestor", commit, remote)
        base = engine.git(project["path"], "rev-parse", remote)
        if store.rows("SELECT id FROM tasks WHERE feature=? AND chat IS NOT NULL", (item["id"],)):
            raise ValueError("Cannot change a feature base after its workers have started")
        with store.db:
            store.db.execute("UPDATE features SET base=?,status='building',error='',updated=? WHERE id=? AND status='waiting'",
                             (base, time.time(), item["id"]))
            store.db.execute("UPDATE tasks SET base=? WHERE feature=? AND chat IS NULL AND status IN ('planned','queued')",
                             (base, item["id"]))
        return True
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        store.write("UPDATE features SET error=?,updated=? WHERE id=?", (str(exc)[:2000], time.time(), item["id"]))
        return False


@contextmanager
def locked_check_settings(store, project_id, configuration_ids):
    import fcntl
    with (store.root / "checks.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        settings = read_check_settings(store.root)
        with store.db:
            if configuration_ids is not None:
                store.db.execute('BEGIN IMMEDIATE')
                inbox.require_configuration_group(store, project_id, configuration_ids)
            yield settings


def configure_check(store, project_id, argv, *, configuration_ids=None):
    """Update per-project operator configuration without losing concurrent changes."""
    import os
    if not argv or any(not isinstance(arg, str) or not arg or "\0" in arg for arg in argv):
        raise ValueError("Supply a check command and its arguments")
    with locked_check_settings(store, project_id, configuration_ids) as settings:
        if configuration_ids is not None and valid_check(settings.get(project_id)):
            raise ValueError('A project check is already configured. Return to Inbox for current actions.')
        settings[project_id] = argv
        store.db.execute("UPDATE features SET check_command=? WHERE project=? AND status IN ('building','waiting')",
                         (dumps(argv), project_id))
        with tempfile.NamedTemporaryFile(mode="w", dir=store.root, delete=False) as file:
            file.write(dumps(settings))
        os.replace(file.name, store.root / "checks.json")
