"""Persist a complete plan before any of its workers can start."""
import time
from pathlib import Path

from . import skills
from .store import dumps, uid


def record(store, lead, plan, default_title, automatic=False):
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
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("tasks"), list) or not group["tasks"]:
                raise ValueError("Each feature needs implementation tasks")
            if "id" in group and (not isinstance(group["id"], str) or not group["id"].strip()):
                raise ValueError("An existing feature needs a valid ID")
            if group.get("id"):
                feature = store.one("SELECT * FROM features WHERE id=? AND project=?", (group["id"], project))
                if feature["status"] not in ("pr_open", "building", "blocked", "waiting"):
                    raise ValueError("Feature integration is active. Retry the follow-up after it finishes.")
                fid, task_base = feature["id"], feature["base"]
                if feature["pr"] and feature["integration_task"]:
                    task_base = store.one("SELECT revision FROM reviews WHERE task=? AND verdict='pass' ORDER BY id DESC LIMIT 1",
                                          (feature["integration_task"],))["revision"]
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
                path = skills.resolve(root, task["skill"])
                tid = uid("t-")
                store.db.execute("""INSERT INTO tasks(id,project,title,prompt,skill,skill_path,definition_of_done,
                    feature,base,status,created,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (tid, project, task["title"][:200], task["prompt"][:16000], task["skill"], str(path), done[:8000],
                     fid, task_base, "queued" if automatic else "planned", now, now))
                if automatic:
                    store.db.execute("INSERT INTO automatic_reviews(task,skill) VALUES(?,?)", (tid, group_review))
                task_count += 1
        if isinstance(plan.get("question"), str) and plan["question"].strip():
            store.db.execute("INSERT INTO inbox(chat,question,created,category,options) VALUES(?,?,?,'decision',?)",
                             (lead["id"], plan["question"], now, dumps(options)))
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
