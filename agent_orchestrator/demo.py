"""Synthetic fixture, always created in a disposable directory."""

import time

from .store import Store


def seed(store: Store) -> str:
    now = time.time()
    store.write("INSERT INTO projects VALUES(?,?,?)", ("p-demo", "/example/launchpad", "launchpad"))
    entries = [
        ("lead", None, "Lead", "lead", "find-skills", "idle"),
        ("design", "lead", "Design the workspace", "worker", "frontend-design", "finished"),
        ("frontend", "lead", "Build project navigation", "worker", "vercel-react-best-practices", "running"),
        ("qa", "design", "Review keyboard access", "reviewer", "verification-before-completion", "idle"),
    ]
    for n, (id_, parent, name, role, skill, status) in enumerate(entries):
        store.write("""INSERT INTO chats
            (id,project,parent,name,role,skill,skill_path,cwd,branch,status,created,updated)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""", (id_, "p-demo", parent, name, role, skill,
                "(demo)", "/example/launchpad", None if role == "lead" else "orchestrator/t-" + id_, status, now + n, now))
    store.message("lead", "you", "Build a project workspace with a calm UI, keyboard navigation and clear progress.")
    store.message("lead", "agent", "I assigned the design and navigation to two agents. The design is ready for review, and navigation is in progress.")
    store.message("lead", "desk", "Design the workspace finished. Completion is awaiting checks and independent QA review.")
    store.message("lead", "agent", "One decision needs you: should archived projects be visible by default?\n\nReply here with your preference. You can open any agent on the right to follow its progress.")
    store.message("design", "you", "Create the workspace design, with keyboard focus and narrow terminal support.")
    store.message("design", "tool", "$ python3 -m unittest discover -s tests\nRan 12 tests. OK")
    store.message("design", "agent", "Workspace design implemented. The agent workspace keeps task context visible. Below 110 columns, Tab switches between the workspace and main chat. Changes are in orchestrator/t-design; ready for independent review.")
    store.message("frontend", "you", "Implement project navigation and active conversation selection.")
    store.message("frontend", "tool", "$ git status --short\n M src/navigation.tsx\n M src/project-list.tsx")
    store.message("frontend", "agent", "Navigation is implemented. I am checking keyboard focus and selection persistence.")
    store.message("qa", "agent", "Reviewing the design against acceptance criteria. Completion prose does not count as a verification result.")
    for id_, title, skill, status, worker in (
        ("t-design", "Design the workspace", "frontend-design", "needs_review", "design"),
        ("t-nav", "Build project navigation", "vercel-react-best-practices", "running", "frontend"),
    ):
        store.write("""INSERT INTO tasks
            (id,project,chat,title,prompt,skill,skill_path,status,branch,created,updated)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)""", (id_, "p-demo", worker, title, title, skill, "(demo)", status, "orchestrator/" + id_, now, now))
    store.write("UPDATE tasks SET definition_of_done=? WHERE id='t-design'", ("Clear focus states; readable at 80 and 120 columns; independent review passes.",))
    store.write("UPDATE tasks SET definition_of_done=? WHERE id='t-nav'", ("Arrow keys select agents; Lead drafts survive navigation; selection persists after resize; navigation tests pass.",))
    decision = store.question("lead", "Should archived projects be visible by default?")
    store.write("""INSERT INTO lead_questions(id,worker,lead,question,status,inbox_id,created)
        VALUES(?,?,?,?,?,?,?)""", ('q-demo', 'frontend', 'lead', 'Should archived projects be visible by default?',
                                 'awaiting_user', decision, now))
    store.question("design", "Review required: run checks and independent QA before accepting this task.")
    store.write("""INSERT INTO runs
        (id,chat,prompt,kind,status,started,ended,input_tokens,cached_tokens,output_tokens)
        VALUES(?,?,?,?,?,?,?,?,?,?)""", ("r-demo", "design", "(demo)", "chat", "finished", now - 150, now - 30, 12400, 4000, 1850))
    store.write("""INSERT INTO runs(id,chat,prompt,kind,status,started)
        VALUES(?,?,?,?,?,?)""", ("r-demo-active", "frontend", "(demo)", "chat", "running", now - 35))
    return "lead"
