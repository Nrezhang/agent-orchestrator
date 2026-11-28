"""Combine task branches and publish one evidence-backed PR per feature."""

import json
import re
import sqlite3
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from . import engine, inbox
from .store import Store, dumps, locked, pr_url, uid

DRAFT_NOTE = 'Implementation is available for inspection. Checks and independent review are pending.'
VERIFIED_NOTE = 'Validation: configured feature check and independent review passed against the combined committed changes.'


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


def block(store, item, error):
    text = str(error)[:2000]
    store.write("""UPDATE features SET status=COALESCE(
                    (SELECT lower(state) FROM pull_requests WHERE url=pr_url(features.pr)
                     AND state IN ('MERGED','CLOSED')), 'blocked'),error=?,updated=? WHERE id=?""",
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
        tasks = store.rows("SELECT status FROM tasks WHERE feature=?", (feature_id,))
        if not tasks or any(task["status"] != "verified" for task in tasks):
            if time.time() - item['draft_attempted'] >= 120:
                try:
                    project = store.one('SELECT path FROM projects WHERE id=?', (item['project'],))
                    github_repo(project['path'])
                    revisions = draft_revisions(store, item)
                    retry_key = 'draft:' + feature_id + ':' + dumps(revisions)
                    if store.rows("SELECT key FROM workflow_retries WHERE key=? AND status='exhausted'", (retry_key,)):
                        return
                    if item['integration_task']:
                        integration = store.task(item['integration_task'])
                        cwd = store.chat(integration['chat'])['cwd']
                        if store.rows("SELECT id FROM chats WHERE cwd=? AND status='running'", (cwd,)) or store.rows(
                                'SELECT k.id FROM active_checks k JOIN chats c ON c.id=k.chat WHERE c.cwd=?', (cwd,)):
                            return
                except (OSError, ValueError, subprocess.SubprocessError):
                    return
                store.write('UPDATE features SET draft_attempted=? WHERE id=?', (time.time(), feature_id))
                store.write("UPDATE features SET status='drafting' WHERE id=?", (feature_id,))
                try:
                    integrate(store, item, draft=True)
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    store.write('UPDATE features SET error=? WHERE id=?', ('Draft publication pending: ' + str(exc)[:1600], feature_id))
                    from . import recovery
                    lead = store.one("SELECT id FROM chats WHERE project=? AND role='lead'", (item['project'],))
                    recovery.schedule(store, 'draft:' + feature_id + ':' + dumps(revisions), lead['id'],
                                      'draft:' + feature_id, '', str(exc))
                finally:
                    store.write("UPDATE features SET status='building' WHERE id=? AND status='drafting'", (feature_id,))
            return
        if active_runs(store, item):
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
            from . import recovery
            cwd = store.chat(task['chat'])['cwd']
            head, source = engine.fingerprint(cwd)
            recovery.schedule(store, f'publish:{feature_id}:{head}:{source}', task['chat'],
                              'publish:' + feature_id, '', str(exc))


def draft_revisions(store, item):
    revisions = {}
    for task in store.rows('SELECT * FROM tasks WHERE feature=? ORDER BY created', (item['id'],)):
        if not task['chat']:
            continue
        chat = store.chat(task['chat'])
        if chat['status'] == 'running' or engine.git(chat['cwd'], 'status', '--porcelain'):
            continue
        if engine.git(chat['cwd'], 'branch', '--show-current') != task['branch']:
            raise ValueError('Implementation branch changed')
        head = engine.git(chat['cwd'], 'rev-parse', 'HEAD')
        engine.git(chat['cwd'], 'merge-base', '--is-ancestor', task['base'], head)
        if head == task['base']:
            continue
        revisions[task['id']] = head
    if not revisions:
        raise ValueError('Waiting for implementation tasks')
    return revisions


def integrate(store, item, *, draft=False):
    if draft and item['integration_task']:
        integration = store.task(item['integration_task'])
        integration_cwd = store.chat(integration['chat'])['cwd']
        if store.rows("SELECT id FROM chats WHERE cwd=? AND status='running'", (integration_cwd,)) or store.rows(
                'SELECT k.id FROM active_checks k JOIN chats c ON c.id=k.chat WHERE c.cwd=?', (integration_cwd,)):
            raise ValueError('Waiting for the active integration worker, reviewer or check')
    revisions = draft_revisions(store, item) if draft else member_revisions(store, item)
    command = json.loads(item["check_command"])
    if not draft and (not isinstance(command, list) or not command or any(not isinstance(arg, str) or not arg or "\0" in arg for arg in command)):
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
        github_repo(project['path'])
        github = True
    except ValueError:
        github = False
    remote = None
    if github and not draft:
        target = item['target_branch']
        remote = 'refs/remotes/origin/' + target
        try:
            engine.git(cwd, 'check-ref-format', 'refs/heads/' + target)
            engine.git(cwd, 'fetch', 'origin', 'refs/heads/' + target + ':' + remote)
        except ValueError as exc:
            block(store, item, 'Target refresh failed: ' + str(exc))
            from . import recovery
            head, source = engine.fingerprint(cwd)
            recovery.schedule(store, f"integrate:{item['id']}:{head}:{source}",
                              store.task(task_id)['chat'], 'integrate:' + item['id'], '', str(exc))
            return
    try:
        if engine.git(cwd, "status", "--porcelain"):
            raise ValueError("Integration has uncommitted changes or conflicts. Resolve and commit intended changes.")
        for revision in revisions.values():
            # Keep conflicts intact for a scoped repair worker; never reset files.
            engine.git(cwd, "merge", "--no-edit", "--no-ff", revision)
        if remote:
            engine.git(cwd, 'merge', '--no-edit', '--no-ff', remote)
    except ValueError as exc:
        unmerged = engine.git(cwd, "diff", "--name-only", "--diff-filter=U")
        detail = f"Merge conflicts in:\n{unmerged}" if unmerged else str(exc)
        if draft:
            raise ValueError(detail) from exc
        after_check_failure(store, task_id, ["Repair combined-feature integration and commit the resolution: " + detail], integration_locked=True)
        return
    if draft:
        publish(store, feature(store, item['id']), draft=True)
        return
    if engine.verify(store, task_id, command):
        after_check_failure(store, task_id, ["Combined feature check failed. Inspect its recorded output and repair the combined feature."], integration_locked=True)
        return
    store.write("UPDATE features SET status='reviewing',updated=? WHERE id=?", (time.time(), item["id"]))
    engine.review(store, task_id, item["review_skill"])


def github_repo(cwd):
    def repository(remote):
        match = re.fullmatch(r"(?:https://github\.com/|git@github\.com:)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?", remote)
        return match[1].lower() if match else None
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


PR_REFRESH_SECONDS = 120


def refresh_pr(store, url):
    url = pr_url(url)
    if not url:
        return
    now = time.time()
    # Claim before calling gh so other consoles and lifecycle pumps share the throttle.
    with store.db:
        claimed = store.db.execute("""INSERT INTO pull_requests(url, attempted) VALUES(?,?)
            ON CONFLICT(url) DO UPDATE SET attempted=excluded.attempted
            WHERE attempted<=? AND (state IS NOT 'MERGED' OR merge_commit IS NULL)""",
            (url, now, now - PR_REFRESH_SECONDS)).rowcount
    if not claimed:
        return
    result = json.loads(gh(store.root, "pr", "view", url, "--json", "state,mergeCommit"))
    state = result.get("state") if isinstance(result, dict) else None
    if state not in ("OPEN", "MERGED", "CLOSED"):
        raise ValueError("GitHub did not report a pull request state")
    merge = result.get("mergeCommit")
    oid = merge.get("oid") if isinstance(merge, dict) else None
    if not isinstance(oid, str) or not re.fullmatch(r"[0-9a-f]{40,64}", oid):
        oid = None
    with store.db:
        if store.db.execute("UPDATE pull_requests SET state=?,merge_commit=? WHERE url=? AND attempted=?",
                            (state, oid, url, now)).rowcount:
            if state == "OPEN":
                store.db.execute("""UPDATE features SET status=CASE WHEN error='' THEN 'pr_open' ELSE 'blocked' END,
                    updated=? WHERE pr_url(pr)=? AND (status IN ('merged','closed')
                    OR (status='pr_open' AND error!=''))""", (now, url))
            else:
                store.db.execute("""UPDATE features SET status=?,updated=? WHERE pr_url(pr)=?
                    AND status IN ('pr_open','merged','closed','blocked') AND status!=?""",
                    (state.lower(), now, url, state.lower()))


def _recover_operation(store, feature_id):
    """Called under the feature lock, so any recorded synchronous operation has ended."""
    store.db.execute("""UPDATE features SET status=COALESCE(
            (SELECT lower(state) FROM pull_requests WHERE url=pr_url(features.pr)
             AND state IN ('CLOSED','MERGED')), 'blocked'),
        error=CASE WHEN error='' THEN 'Interrupted during feature ' || status ELSE error END,
        updated=? WHERE id=? AND status IN ('integrating','publishing','drafting')""", (time.time(), feature_id))


@contextmanager
def monitor_prs(root, *, revalidate_tasks=False):
    stop = threading.Event()

    def monitor():
        store = Store(root)
        try:
            while not stop.is_set():
                try:
                    store.clear_interrupted_checks()
                    for item in store.rows("SELECT id FROM features WHERE status IN ('integrating','publishing','drafting')"):
                        with locked(store, item["id"]) as acquired:
                            if acquired:
                                with store.db:
                                    _recover_operation(store, item["id"])
                    if revalidate_tasks:
                        store.revalidate_tasks()
                    for item in store.rows("""SELECT pr FROM features WHERE pr IS NOT NULL
                            UNION SELECT pr FROM tasks WHERE pr IS NOT NULL"""):
                        if stop.is_set():
                            break
                        try:
                            refresh_pr(store, item["pr"])
                        except (OSError, ValueError, subprocess.SubprocessError):
                            continue  # Retry after the throttle expires, retaining confirmed state.
                except sqlite3.OperationalError:
                    pass  # A busy ledger can be retried on the next pass.
                stop.wait(PR_REFRESH_SECONDS)
        finally:
            store.close()

    thread = threading.Thread(target=monitor, name="overseer-pr-refresh", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=0.2)


def publish(store, item, *, draft=False):
    item = feature(store, item["id"])
    if not draft and active_runs(store, item):
        raise ValueError("Wait for all feature workers and reviewers before publication")
    revisions = draft_revisions(store, item) if draft else member_revisions(store, item)
    if revisions != json.loads(item["input_revision"]):
        raise ValueError("Worker changes changed after integration. Retry to integrate and review the current code.")
    task = store.task(item["integration_task"])
    cwd = store.chat(task["chat"])["cwd"]
    if engine.git(cwd, "status", "--porcelain") or (not draft and not engine.certify(store, task["id"])):
        raise ValueError("Combined feature changed after verification; retry checks and review")
    repo = github_repo(cwd)
    revision = engine.git(cwd, "rev-parse", "HEAD")
    existing = json.loads(gh(cwd, "pr", "list", "--repo", repo, "--head", item["branch"],
                             "--state", "all", "--json", "url,state,headRefName,baseRefName,isCrossRepository,isDraft,body", "--limit", "100"))
    if not isinstance(existing, list) or len(existing) > 1 or any(not isinstance(pr, dict) for pr in existing):
        raise ValueError("Could not identify a unique feature pull request")
    if item["pr"] and (not existing or pr_url(existing[0].get("url")) != pr_url(item["pr"])):
        raise ValueError("Branch lookup did not return this feature's recorded PR")
    if existing and existing[0].get("state") != "OPEN":
        raise ValueError("This feature PR is already closed or merged; start a new feature for further work")
    if existing and (existing[0].get("headRefName") != item["branch"] or existing[0].get("baseRefName") != item["target_branch"]):
        raise ValueError("Existing PR does not match this feature's head and target branches")
    if existing and existing[0].get("isCrossRepository") is not False:
        raise ValueError("Existing PR head must belong to the origin repository, not a fork")
    pr_prefix = f"https://github.com/{repo.lower()}/pull/"
    if existing and not (pr_url(existing[0].get("url")) or "").startswith(pr_prefix):
        raise ValueError("Existing PR URL does not match the origin repository")
    current = draft_revisions(store, item) if draft else member_revisions(store, item)
    if current != revisions or (not draft and not engine.certify(store, task["id"])):
        raise ValueError("Feature evidence changed while preparing publication; retry")
    if draft and existing and existing[0].get('isDraft') is False:
        gh(cwd, 'pr', 'ready', existing[0]['url'], '--undo')
    # Never force-push: remote divergence must be inspected rather than overwritten.
    engine.git(cwd, "push", "origin", revision + ":refs/heads/" + item["branch"])
    if existing:
        url = existing[0]["url"]
    else:
        body = item['title'] + '\n\n' + (DRAFT_NOTE if draft else VERIFIED_NOTE) + '\n'
        with tempfile.TemporaryDirectory(prefix="feature-pr-", dir=store.root) as temporary:
            path = Path(temporary) / "body.txt"
            path.write_text(body)
            url = gh(cwd, "pr", "create", "--repo", repo, "--head", item["branch"],
                     "--base", item["target_branch"], "--title", item["title"][:200],
                     "--body-file", str(path), *(["--draft"] if draft else []))
    url = pr_url(url)
    if not url or not url.startswith(pr_prefix):
        raise ValueError("GitHub did not return a pull request URL")
    if not draft and existing and existing[0].get('isDraft'):
        body = existing[0].get('body', '')
        if DRAFT_NOTE in body:
            with tempfile.TemporaryDirectory(prefix='feature-pr-', dir=store.root) as temporary:
                path = Path(temporary) / 'body.txt'
                path.write_text(body.replace(DRAFT_NOTE, VERIFIED_NOTE))
                gh(cwd, 'pr', 'edit', url, '--body-file', str(path))
        gh(cwd, 'pr', 'ready', url)
    with store.db:
        store.db.execute("""UPDATE features SET status=CASE (SELECT state FROM pull_requests WHERE url=?)
            WHEN 'MERGED' THEN 'merged' WHEN 'CLOSED' THEN 'closed' ELSE 'pr_open' END,
            pr=?,error='',updated=? WHERE id=?""", (url, url, time.time(), item["id"]))
        store.db.execute("UPDATE tasks SET pr=? WHERE feature=? OR id=?", (url, item["id"], task["id"]))
    if draft:
        store.write("UPDATE features SET status='building' WHERE id=? AND status='pr_open'", (item['id'],))
    lead = store.one("SELECT id FROM chats WHERE project=? AND role='lead'", (item["project"],))
    store.message(lead["id"], "desk", f"{'Draft PR' if draft else 'Feature PR'}: {item['title']}\n{url}")


def retry(store, feature_id):
    with locked(store, feature_id) as acquired:
        if not acquired:
            raise ValueError("Feature integration or publication is already running")
        store.db.execute("BEGIN IMMEDIATE")
        with store.db:
            _recover_operation(store, feature_id)
            terminal = store.rows("""SELECT f.pr, lower(p.state) status FROM features f
                JOIN pull_requests p ON p.url=pr_url(f.pr) WHERE f.id=? AND p.state IN ('CLOSED','MERGED')""",
                                  (feature_id,))
            if terminal:
                store.db.execute("""UPDATE features SET status=?,updated=?,
                    error=CASE WHEN status='repairing' AND error='' THEN
                        'The PR closed or merged before Overseer could check and publish the repair.' ELSE error END
                    WHERE id=? AND (status='blocked' OR (status='repairing' AND NOT EXISTS (
                        SELECT 1 FROM tasks t JOIN runs r ON r.chat=t.chat
                        WHERE t.id=features.integration_task AND r.status='running')))""",
                    (terminal[0]["status"], time.time(), feature_id))
                return terminal[0]["pr"]
        result = _retry(store, feature_id)
    if feature(store, feature_id)["status"] == "building" and store.rows(
            "SELECT id FROM tasks WHERE feature=? AND status='queued'", (feature_id,)):
        engine.pump(store)
    return result


def _retry(store, feature_id):
    item = feature(store, feature_id)
    if item["status"] in ("pr_open", "merged", "closed"):
        return item["pr"]
    if active_runs(store, item):
        raise ValueError("Wait for the feature's workers and reviewers before retrying")
    if item["status"] == "waiting":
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
    dependencies = [row['prerequisite'] for row in store.rows(
        'SELECT prerequisite FROM feature_dependencies WHERE feature=?', (item['id'],))]
    if item.get('depends_on'):
        dependencies.append(item['depends_on'])
    if not dependencies:
        return True
    prerequisites = [feature(store, fid) for fid in dict.fromkeys(dependencies)]
    if any(row['project'] != item['project'] for row in prerequisites):
        raise ValueError('Feature dependency belongs to another project')
    if any(not row['pr'] for row in prerequisites):
        return False
    project = store.one("SELECT * FROM projects WHERE id=?", (item["project"],))
    try:
        commits = []
        for prerequisite in prerequisites:
            url = pr_url(prerequisite["pr"])
            refresh_pr(store, url)
            result = store.one("SELECT state,merge_commit FROM pull_requests WHERE url=?", (url,))
            if result["state"] != "MERGED":
                return False
            commit = result["merge_commit"]
            if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40,64}", commit):
                raise ValueError("Merged prerequisite PR did not report a merge commit")
            if not url.startswith("https://github.com/" + github_repo(project["path"]).lower() + "/pull/"):
                raise ValueError("Prerequisite PR does not match the origin repository")
            commits.append(commit)
        target = item["target_branch"]
        engine.git(project["path"], "check-ref-format", "refs/heads/" + target)
        remote = "refs/remotes/origin/" + target
        engine.git(project["path"], "fetch", "origin", "refs/heads/" + target + ":" + remote)
        for commit in commits:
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
