"""Persist a complete plan before any of its workers can start."""
import json
import re
import time
from pathlib import Path

from . import skills
from .store import dumps, uid


ONE_FEATURE = "Keep this request in one feature PR. Preserve its scope and any referenced feature IDs."


def requested_split(request, titles):
    """Recognize an explicit instruction naming exactly the proposed features."""
    names = [re.escape(title) for title in titles]
    listing = r"(?:,\s*(?:and\s+)?|\s+and\s+)".join(names)
    unit = r"(?:features|PRs|pull requests)"
    instruction = rf"(?:{listing}\s+as\s+separate\s+{unit}|separate\s+{unit}\s+for\s+{listing})"
    return bool(re.fullmatch(rf"(?:please\s+)?(?:build|create|implement|deliver|open)\s+{instruction}[.!]?",
                             request.strip(), flags=re.IGNORECASE))


def prepare(store, lead, plan, run):
    from . import engine

    groups = plan.get("features")
    if isinstance(groups, list) and len(groups) > 1:
        if run["prompt"].endswith(ONE_FEATURE):
            raise ValueError("The revised plan still splits the feature. No workers started. Ask the Lead to revise it.")
        titles, details = [], []
        for group in groups:
            if not isinstance(group, dict):
                raise ValueError("Each proposed feature needs a title and criteria")
            title, criteria = group.get("title"), group.get("criteria")
            if group.get("id"):
                existing = store.one("SELECT title,prompt FROM features WHERE id=? AND project=?",
                                     (group["id"], lead["project"]))
                title = existing["title"]
                criteria = group.get("criteria") or existing["prompt"]
            if not all(isinstance(value, str) and value.strip() for value in (title, criteria)):
                raise ValueError("Each proposed feature needs a title and criteria")
            titles.append(title)
            details.append(f"- {title}: {criteria}")
        if not requested_split(run["prompt"], titles):
            record(store, lead, plan, run["prompt"][:200], run["kind"] == "autoplan", validate_only=True)
            question = "Use separate feature PRs?\n" + "\n".join(details) + "\n\nOriginal request: " + run["prompt"]
            options = [{"label": label, "value": label} for label in
                       ("Keep one feature PR", "Approve this split", "Cancel this request")]
            branch = engine.git(lead["cwd"], "branch", "--show-current")
            with store.db:
                number = store.db.execute("INSERT INTO inbox(chat,question,created,category,options) VALUES(?,?,?,'decision',?)",
                                          (lead["id"], question, time.time(), dumps(options))).lastrowid
                store.db.execute("INSERT INTO feature_split_decisions(inbox_id,run,plan,target_branch) VALUES(?,?,?,?)",
                                 (number, run["id"], dumps(plan), branch))
            store.message(lead["id"], "desk", f"{question}\nSelect decision #{number} to choose.")
            return 0
    return record(store, lead, plan, run["prompt"][:200], run["kind"] == "autoplan")


def answer_split(store, lead, proposal, answer):
    from . import engine, lead_chat

    number = proposal["inbox_id"]
    mode = proposal["kind"]
    choice = answer.strip().casefold()
    if choice in ("approve this split", "yes"):
        if engine.git(lead["cwd"], "branch", "--show-current") != proposal["target_branch"]:
            raise ValueError("Switch back to the proposed target branch before approving the split")
        plan = json.loads(proposal["plan"])
        if mode == "autoplan" or plan.get("review_skill"):
            skills.resolve(plan.get("review_skill") or "verification-before-completion")
        count = record(store, lead, plan, proposal["prompt"][:200], mode == "autoplan", decision=(number, answer))
        if mode == "autoplan":
            engine.pump(store)
        return f"Split approved. Added {count} tasks."
    if choice not in ("keep one feature pr", "cancel this request"):
        raise ValueError("Choose Keep one feature PR, Approve this split, or Cancel this request.")
    with store.db:
        close_split(store, number, answer)
        if choice == "keep one feature pr":
            prompt = proposal["prompt"] + "\n\nPreviously proposed plan:\n" + proposal["plan"] + "\n\n" + ONE_FEATURE
            store.db.execute("INSERT INTO lead_queue(chat,prompt,kind) VALUES(?,?,?)", (lead["id"], prompt, mode))
    if choice == "keep one feature pr":
        lead_chat.pump(store)
        return "The Lead will plan one feature PR."
    return "Feature request cancelled."


def close_split(store, number, answer):
    if not store.db.execute("UPDATE inbox SET answer=?,closed=? WHERE id=? AND closed IS NULL",
                            (answer, time.time(), number)).rowcount:
        raise ValueError("This split decision has already been answered")


def expected_files(task):
    paths = task.get('expected_files', [])
    if not isinstance(paths, list) or any(not isinstance(path, str) or not path.strip() or
            Path(path).is_absolute() or '..' in Path(path).parts or any(c in path for c in '*?[') for path in paths):
        raise ValueError('Expected files must be relative file paths or directory prefixes without globs')
    return list(dict.fromkeys(str(Path(path)) for path in paths))


def overlaps(left, right):
    return any(a == b or a.startswith(b.rstrip('/') + '/') or b.startswith(a.rstrip('/') + '/')
               or a == '.' or b == '.' for a in left for b in right)


def task_ready(store, task):
    paths = json.loads(task['expected_files'])
    if not paths or not task['feature']:
        return True
    earlier = store.rows("""SELECT expected_files FROM tasks WHERE feature=? AND rowid<
        (SELECT rowid FROM tasks WHERE id=?) AND status!='verified'""", (task['feature'], task['id']))
    return not any(overlaps(paths, json.loads(row['expected_files'])) for row in earlier)


def record(store, lead, plan, default_title, automatic=False, *, decision=None, validate_only=False):
    from . import engine, features

    groups = plan.get("features")
    if groups is None:
        tasks = plan.get("tasks")
        if not isinstance(tasks, list):
            raise ValueError("Plan must contain a tasks array or features array")
        groups = [{"title": default_title, "criteria": plan.get("summary") or default_title,
                   "tasks": tasks}] if tasks else []
    elif not isinstance(groups, list) or "tasks" in plan:
        raise ValueError("Specify features or tasks exactly once")
    root = Path(lead["cwd"])
    project = lead["project"]
    now = time.time()
    names, task_count = {}, 0
    review = plan.get("review_skill") or "verification-before-completion"
    if not isinstance(review, str) or not review.strip():
        raise ValueError("Plan review_skill must be a non-empty installed skill name")
    options = plan.get("options", [])
    if not isinstance(options, list) or any(not isinstance(o, dict) or
            any(not isinstance(o.get(k), str) or not o[k].strip() for k in ("label", "value")) for o in options):
        raise ValueError("Decision options need labels and values")
    if groups:
        target = engine.git(root, "branch", "--show-current")
        if not target:
            raise ValueError("Switch to a target branch before planning a feature")
        base = engine.git(root, "rev-parse", "HEAD")
        try:
            check = features.check_command(store, project)
        except ValueError:
            check = []
    store.db.execute("BEGIN IMMEDIATE")
    with store.db:
        if decision:
            close_split(store, *decision)
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("tasks"), list) or not group["tasks"]:
                raise ValueError("Each feature needs implementation tasks")
            if "id" in group and (not isinstance(group["id"], str) or not group["id"].strip()):
                raise ValueError("An existing feature needs a valid ID")
            if group.get("id"):
                feature = store.one("""SELECT f.*, pr.state AS pr_state FROM features f
                    LEFT JOIN pull_requests pr ON pr.url=pr_url(f.pr)
                    WHERE f.id=? AND f.project=?""", (group["id"], project))
                if feature["pr_state"] in ("CLOSED", "MERGED") or feature["status"] in ("closed", "merged"):
                    raise ValueError("This feature PR is closed or merged. Start a new feature for further work.")
                if feature["status"] not in ("pr_open", "building", "blocked", "waiting"):
                    raise ValueError("Feature integration is active. Retry the follow-up after it finishes.")
                fid, task_base = feature["id"], feature["base"]
                if feature["pr"] and feature["integration_task"]:
                    reviewed = store.rows("SELECT revision FROM reviews WHERE task=? AND verdict='pass' ORDER BY id DESC LIMIT 1",
                                          (feature['integration_task'],))
                    if reviewed:
                        task_base = reviewed[0]['revision']
                    else:
                        integration = store.task(feature['integration_task'])
                        cwd = store.chat(integration['chat'])['cwd']
                        if engine.git(cwd, 'status', '--porcelain'):
                            raise ValueError('Commit or resolve the current draft integration before adding a follow-up')
                        task_base = engine.git(cwd, 'rev-parse', 'HEAD')
                criteria = group.get("criteria", "")
                if not isinstance(criteria, str):
                    raise ValueError("Feature acceptance criteria must be text")
                store.db.execute("""UPDATE features SET status=CASE WHEN status='waiting' THEN status ELSE 'building' END,
                    prompt=?,error='',updated=? WHERE id=?""", ((feature["prompt"] + "\n" + criteria).strip(), now, fid))
                group_review = feature["review_skill"]
            else:
                title, criteria = group.get("title"), group.get("criteria")
                if any(not isinstance(s, str) or not s.strip() for s in (title, criteria)):
                    raise ValueError("A feature needs a title and acceptance criteria")
                if title in names:
                    raise ValueError("Give each feature a distinct title in the plan")
                dep = group.get("depends_on")
                if dep is not None:
                    if not isinstance(dep, str) or not dep.strip():
                        raise ValueError("A dependency needs a feature ID or an earlier title")
                    dep = names.get(dep, dep)
                    store.one("SELECT id FROM features WHERE id=? AND project=?", (dep, project))
                fid, task_base, group_review = uid("f-"), base, review
                names[title] = fid
                store.db.execute("""INSERT INTO features(id,project,title,prompt,base,target_branch,branch,
                    review_skill,check_command,status,depends_on,created,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (fid, project, title[:200], criteria, base, target, "orchestrator/" + fid, review, dumps(check),
                     "waiting" if dep else "building", dep, now, now))
            for task in group["tasks"]:
                if not isinstance(task, dict) or any(not isinstance(task.get(k), str) or not task[k].strip()
                                                    for k in ("title", "skill", "prompt")):
                    raise ValueError("Every task requires a title, prompt and installed skill")
                done = task.get("definition_of_done", "")
                if not isinstance(done, str):
                    raise ValueError("Definition of done must be text")
                files = expected_files(task)
                path = skills.resolve(task["skill"])
                tid = uid("t-")
                store.db.execute("""INSERT INTO tasks(id,project,title,prompt,skill,skill_path,definition_of_done,
                    feature,base,status,expected_files,created,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (tid, project, task["title"][:200], task["prompt"][:16000], task["skill"], str(path), done[:8000],
                     fid, task_base, "queued" if automatic else "planned", dumps(files), now, now))
                if automatic:
                    store.db.execute("INSERT INTO automatic_reviews(task,skill) VALUES(?,?)", (tid, group_review))
                task_count += 1
            paths = [path for task in group['tasks'] for path in expected_files(task)]
            for other in store.rows("""SELECT f.id,t.expected_files FROM features f JOIN tasks t ON t.feature=f.id
                    WHERE f.project=? AND f.id!=? AND f.status NOT IN ('closed','merged')""", (project, fid)):
                if overlaps(paths, json.loads(other['expected_files'])):
                    # Only new features acquire predecessors. Follow-ups retain their original dependency graph.
                    if not group.get('id'):
                        store.db.execute('INSERT OR IGNORE INTO feature_dependencies VALUES(?,?)', (fid, other['id']))
                        store.db.execute("UPDATE features SET status='waiting' WHERE id=?", (fid,))
        if isinstance(plan.get("question"), str) and plan["question"].strip():
            store.db.execute("INSERT INTO inbox(chat,question,created,category,options) VALUES(?,?,?,'decision',?)",
                             (lead["id"], plan["question"], now, dumps(options)))
        if validate_only:
            # Exercise the same skill, dependency and task checks without making any work dispatchable.
            store.db.rollback()
    return task_count


def commit_reported_files(store, chat, files):
    """Commit only the literal files the worker identified in its isolated tree."""
    import os
    import subprocess
    from . import engine

    task = store.one("SELECT * FROM tasks WHERE chat=?", (chat["id"],))
    if not task["feature"] and not store.rows("SELECT id FROM features WHERE integration_task=?", (task["id"],)):
        raise ValueError("Commit handoff requires a feature worktree")
    if engine.git(chat["cwd"], "branch", "--show-current") != task["branch"]:
        raise ValueError("Worker left the assigned branch")
    if not isinstance(files, list) or not files or any(not isinstance(f, str) or not f or "\0" in f for f in files):
        raise ValueError("Expected a list of changed file paths")
    def paths(*args):
        names = subprocess.check_output(["git", *args], cwd=chat["cwd"])
        return {os.fsdecode(name) for name in names.split(b"\0") if name}

    changed = paths("diff", "--no-renames", "--name-only", "-z", "HEAD")
    changed.update(paths("ls-files", "--others", "--exclude-standard", "-z"))
    staged = paths("diff", "--cached", "--no-renames", "--name-only", "-z", "HEAD")
    if (set(files) != changed or not staged.issubset(changed)
            or any((Path(chat["cwd"]) / f).is_dir() and not (Path(chat["cwd"]) / f).is_symlink() for f in changed)):
        raise ValueError("The worker's declared files differ from the changed files. Inspect the worktree before retrying.")
    engine.git(chat["cwd"], "--literal-pathspecs", "add", "--", *files)
    engine.git(chat["cwd"], "commit", "-m", task["title"])
