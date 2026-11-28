"""Infrastructure retries use persistent temporary ledgers and fake launches."""
import json
import shutil
import subprocess
import sys
import tempfile
import time
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_orchestrator import engine, recovery
from agent_orchestrator.store import Store


class Recovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        subprocess.run(['git', 'init', '-qb', 'main'], cwd=self.repo, check=True)
        subprocess.run(['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                        'commit', '-qm', 'base', '--allow-empty'], cwd=self.repo, check=True)
        self.store = Store(self.root / 'state')
        self.addCleanup(self.store.close)
        self.store.write("INSERT INTO projects VALUES('p',?,'Project')", (str(self.repo),))
        for id_, role, parent in [('lead', 'lead', None), ('worker', 'worker', 'lead'), ('qa', 'reviewer', 'worker')]:
            self.store.write('''INSERT INTO chats(id,project,parent,name,role,skill,skill_path,cwd,created,updated)
                VALUES(?,'p',?,?,?,'qa','skill',?,0,0)''', (id_, parent, id_, role, str(self.repo)))
        self.store.write('''INSERT INTO tasks(id,project,chat,title,prompt,skill,skill_path,status,created,updated)
            VALUES('t','p','worker','Task','Scope','qa','skill','needs_review',0,0)''')
        (self.store.root / 'checks.json').write_text(json.dumps({'p': [sys.executable, '-c', 'pass']}))

    def due(self):
        self.store.write('UPDATE workflow_retries SET next_at=0')

    def test_review_gets_matching_check_and_interpreter_only(self):
        engine.verify(self.store, 't', [sys.executable, '-c', 'pass'])
        evidence = engine.review_evidence(self.store, 't')
        self.assertIn(sys.executable, evidence)
        self.assertIn('"exit_code": 0', evidence)
        (self.repo / 'new.txt').write_text('changed')
        self.assertIn('"check": null', engine.review_evidence(self.store, 't'))

    def test_review_result_separates_notes_and_unavailable_verification(self):
        self.assertEqual(engine.review_result({'verdict': 'pass', 'findings': [
            {'severity': 'info', 'message': 'Unable to repeat tests'}], 'notes': ['Checks recorded']}), ('pass', []))
        self.assertEqual(engine.review_result({'verdict': 'blocked', 'findings': []}), ('blocked', []))
        self.assertEqual(engine.review_result({'verdict': 'pass', 'findings': ['Real bug']}), ('fail', ['Real bug']))
        with self.assertRaises(ValueError):
            engine.review_result({'verdict': 'pass', 'findings': [3]})

    def test_review_retry_survives_reopen_and_keeps_code_repair_budget(self):
        recovery.schedule_review(self.store, self.store.chat('qa'), 't', 'Invalid JSON')
        other = Store(self.store.root)
        self.addCleanup(other.close)
        self.due()
        with patch.object(engine, 'start', return_value='retry') as start:
            recovery.pump(other)
        self.assertEqual(start.call_args.args[:2], (other, 'qa'))
        self.assertEqual(start.call_args.args[3], 'review:t')
        self.assertIn('"exit_code": 0', start.call_args.args[2])
        self.assertEqual(other.task('t')['repair_attempts'], 0)
        self.assertEqual(other.one('SELECT attempts FROM workflow_retries')['attempts'], 1)

    def test_retries_are_bounded_and_claimed_once(self):
        for attempt in range(recovery.RETRY_LIMIT):
            recovery.schedule_review(self.store, self.store.chat('qa'), 't', 'Invalid JSON')
            self.due()
            with patch.object(engine, 'start', return_value='retry') as start:
                recovery.pump(self.store)
                recovery.pump(self.store)
                self.assertEqual(start.call_count, 1)
        recovery.schedule_review(self.store, self.store.chat('qa'), 't', 'Invalid JSON')
        self.due()
        with patch.object(engine, 'start') as start:
            recovery.pump(self.store)
        start.assert_not_called()
        self.assertEqual(self.store.one('SELECT status FROM workflow_retries')['status'], 'exhausted')

    def test_source_change_cancels_stale_review_retry(self):
        recovery.schedule_review(self.store, self.store.chat('qa'), 't', 'Invalid JSON')
        (self.repo / 'changed').write_text('new source')
        self.due()
        with patch.object(engine, 'start') as start:
            recovery.pump(self.store)
        start.assert_not_called()
        self.assertEqual(self.store.one('SELECT status FROM workflow_retries')['status'], 'done')

    def test_repeated_queued_failure_keeps_the_persisted_retry_budget(self):
        self.store.write("INSERT INTO lead_queue(id,chat,prompt,kind,failure,origin_chat) VALUES(7,'worker','Answer','chat','Network timeout','lead')")
        recovery.schedule(self.store, 'queue:7', 'lead', 'queue:7', '', 'Network timeout')
        self.due()
        with patch('agent_orchestrator.lead_chat.retry', return_value='Started retry'):
            recovery.pump(self.store)
        self.assertEqual(self.store.one('SELECT status FROM workflow_retries')['status'], 'running')
        recovery.schedule(self.store, 'queue:7', 'lead', 'queue:7', '', 'Network timeout again')
        self.assertEqual(self.store.one('SELECT status FROM workflow_retries')['status'], 'pending')
        self.assertEqual(self.store.one('SELECT attempts FROM workflow_retries')['attempts'], 1)

    def test_startup_recovers_stranded_claim_and_cancels_finished_claim(self):
        recovery.schedule(self.store, 'run:old', 'worker', 'chat', 'Continue', 'Timeout')
        self.store.write("UPDATE workflow_retries SET status='running',attempts=1")
        with patch.object(recovery, 'wake') as wake:
            engine.recover(self.store)
        self.assertEqual(self.store.one('SELECT status FROM workflow_retries')['status'], 'pending')
        wake.assert_called_once()
        self.store.write("UPDATE workflow_retries SET status='running'")
        self.store.write("INSERT INTO runs(id,chat,prompt,kind,status,started,retry_key) VALUES('done','worker','','chat','finished',0,'run:old')")
        recovery.recover(self.store)
        self.assertEqual(self.store.one('SELECT status FROM workflow_retries')['status'], 'done')

    def test_duplicate_schedule_preserves_the_original_due_time(self):
        recovery.schedule_review(self.store, self.store.chat('qa'), 't', 'Invalid JSON')
        due = self.store.one('SELECT next_at FROM workflow_retries')['next_at']
        with patch.object(recovery.time, 'time', return_value=due + 20):
            recovery.schedule_review(self.store, self.store.chat('qa'), 't', 'Invalid JSON')
        self.assertEqual(self.store.one('SELECT next_at FROM workflow_retries')['next_at'], due)

    def test_terminal_integration_cancels_its_pending_reviewer_retry(self):
        self.store.write("""INSERT INTO features(id,project,title,prompt,base,target_branch,branch,review_skill,
            integration_task,status,created,updated) VALUES('f','p','Feature','Scope','base','main','branch','qa','t','merged',0,0)""")
        recovery.schedule_review(self.store, self.store.chat('qa'), 't', 'Invalid JSON')
        self.due()
        with patch.object(engine, 'start') as start:
            recovery.pump(self.store)
        start.assert_not_called()
        self.assertEqual(self.store.one('SELECT status FROM workflow_retries')['status'], 'done')

    def test_draft_temporarily_busy_review_launch_remains_queued(self):
        self.store.write("INSERT INTO automatic_reviews(task,skill) VALUES('t','qa')")
        with patch.object(engine, 'review', side_effect=ValueError('Wait for feature integration or publication to finish')):
            engine.pump_reviews(self.store)
        self.assertEqual(self.store.one('SELECT attempted FROM automatic_reviews')['attempted'], 0)
        self.assertEqual(self.store.rows('SELECT * FROM inbox'), [])

    def test_terminal_member_cancels_a_pending_worker_retry(self):
        self.store.write("""INSERT INTO features(id,project,title,prompt,base,target_branch,branch,review_skill,
            status,created,updated) VALUES('f','p','Feature','Scope','base','main','branch','qa','merged',0,0)""")
        self.store.write("UPDATE tasks SET feature='f' WHERE id='t'")
        recovery.schedule(self.store, 'run:r', 'worker', 'chat', 'Continue', 'Network timeout')
        self.due()
        with patch.object(engine, 'start') as start:
            recovery.pump(self.store)
        start.assert_not_called()
        self.assertEqual(self.store.one('SELECT status FROM workflow_retries')['status'], 'done')

    def test_failed_member_receives_one_lead_triage_for_current_evidence(self):
        self.store.write("""INSERT INTO features(id,project,title,prompt,base,target_branch,branch,review_skill,
            status,created,updated) VALUES('f','p','Feature','Scope','base','main','branch','qa','building',0,0)""")
        self.store.write("UPDATE tasks SET feature='f',status='blocked' WHERE id='t'")
        recovery.sweep(self.store)
        recovery.sweep(self.store)
        retries = self.store.rows('SELECT * FROM workflow_retries')
        self.assertEqual(len(retries), 1)
        self.assertTrue(retries[0]['key'].startswith('triage:t:'))
        self.assertEqual(retries[0]['chat'], 'lead')
        self.assertEqual(self.store.one("SELECT status FROM features WHERE id='f'")['status'], 'blocked')

    def test_new_source_gets_a_new_triage_episode_after_an_old_failed_review(self):
        self.store.write("""INSERT INTO reviews(task,chat,verdict,revision,fingerprint,ts)
            VALUES('t','qa','fail','old-head','old-source',0)""")
        recovery.triage(self.store, self.store.task('t'), 'Old problem')
        self.store.write("UPDATE workflow_retries SET status='done'")
        (self.repo / 'fix.py').write_text('changed code')
        engine.verify(self.store, 't', [sys.executable, '-c', 'raise SystemExit(1)'])
        recovery.triage(self.store, self.store.task('t'), 'New check failure')
        self.assertEqual(len(self.store.rows('SELECT * FROM workflow_retries')), 2)
        self.assertEqual(len(self.store.rows("SELECT * FROM workflow_retries WHERE status='pending'")), 1)

    def test_queue_retry_tracks_its_worker_run_and_waiting_submission(self):
        recovery.schedule(self.store, 'queue:7', 'lead', 'queue:7', '', 'Network timeout')
        self.store.write("UPDATE workflow_retries SET status='running',attempts=1")
        self.store.write("""INSERT INTO runs(id,chat,prompt,kind,status,started,retry_key)
            VALUES('r','worker','Answer','chat','running',0,'queue:7')""")
        recovery.recover(self.store)
        self.assertEqual(self.store.one('SELECT status FROM workflow_retries')['status'], 'running')
        self.store.write("UPDATE runs SET status='failed'")
        self.store.write("INSERT INTO lead_queue(id,chat,prompt,kind,origin_chat) VALUES(7,'worker','Answer','chat','lead')")
        recovery.recover(self.store)
        self.assertEqual(self.store.one('SELECT status FROM workflow_retries')['status'], 'running')
        self.assertEqual(self.store.one('SELECT attempts FROM workflow_retries')['attempts'], 1)

    def test_invalid_worktree_does_not_stop_an_independent_retry(self):
        recovery.schedule_review(self.store, self.store.chat('qa'), 't', 'Invalid JSON')
        recovery.schedule(self.store, 'independent', 'lead', 'autoplan', 'Inspect independent work', 'Network timeout')
        self.store.write("UPDATE chats SET cwd=? WHERE id='lead'", (str(self.root),))
        shutil.rmtree(self.repo)
        self.due()
        with patch.object(engine, 'start', return_value='run') as start:
            recovery.pump(self.store)
        self.assertEqual(start.call_count, 1)
        self.assertEqual(start.call_args.args[1], 'lead')
        self.assertEqual(self.store.one("SELECT status FROM workflow_retries WHERE key LIKE 'review:%'")['status'], 'exhausted')
        self.assertEqual(len(self.store.rows('SELECT * FROM inbox')), 1)

    def test_manual_followup_supersedes_old_pending_worker_retry(self):
        self.store.write("INSERT INTO runs(id,chat,prompt,kind,status,started) VALUES('old','worker','Old','chat','failed',0)")
        recovery.schedule(self.store, 'run:old', 'worker', 'chat', 'Old', 'Network timeout')
        self.store.write("INSERT INTO runs(id,chat,prompt,kind,status,started) VALUES('manual','worker','New','chat','finished',1)")
        self.due()
        with patch.object(engine, 'start') as start:
            recovery.pump(self.store)
        start.assert_not_called()
        self.assertEqual(self.store.one('SELECT status FROM workflow_retries')['status'], 'done')

    def test_sibling_reviewer_does_not_spend_worker_retry_attempts(self):
        recovery.schedule(self.store, 'run:old', 'worker', 'chat', 'Continue', 'Network timeout')
        self.store.write("INSERT INTO runs(id,chat,prompt,kind,status,started) VALUES('qa-run','qa','Review','review:t','running',0)")
        self.due()
        with patch.object(engine, 'start') as start:
            recovery.pump(self.store)
        start.assert_not_called()
        row = self.store.one('SELECT * FROM workflow_retries')
        self.assertEqual((row['status'], row['attempts']), ('pending', 0))

    def test_transport_error_reported_only_on_stderr_is_retried(self):
        job = {'id': 'stderr-run', 'kind': 'chat', 'prompt': 'Continue', 'started': time.time(),
               'attachments': '[]', 'pending_submission': None}
        logs = self.store.root / 'logs'
        logs.mkdir()
        (logs / 'stderr-run.stderr').write_text('Network connection reset')
        recovery.schedule_run(self.store, self.store.chat('worker'), job, 'Codex exited')
        self.assertEqual(self.store.one('SELECT kind FROM workflow_retries')['kind'], 'chat')

    def test_verification_unavailable_is_readable_and_distinct_from_code_findings(self):
        from agent_orchestrator import tui
        text = tui.agent_text(json.dumps({'verdict': 'blocked', 'findings': [], 'notes': ['Missing check evidence']}))
        self.assertEqual(text, 'Verification unavailable\nMissing check evidence')
        status = tui.display_status(dict(role='reviewer', status='finished', verdict='blocked'), None)
        self.assertEqual(tui.readable_status(status), 'Verification unavailable')
        self.assertEqual(tui.status_color(status), 3)

    def test_concurrent_automatic_checks_share_one_passing_result(self):
        marker = self.root / 'check-runs'
        command = [sys.executable, '-c',
                   'from pathlib import Path; import time; '
                   + f'p=Path({str(marker)!r}); p.write_text(p.read_text()+"run\\n" if p.exists() else "run\\n"); time.sleep(.1)']
        barrier = threading.Barrier(2)
        errors = []
        def check():
            other = Store(self.store.root)
            try:
                barrier.wait(timeout=3)
                self.assertEqual(engine.verify(other, 't', command, reuse=True), 0)
            except BaseException as exc:
                errors.append(exc)
            finally:
                other.close()
        threads = [threading.Thread(target=check) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(marker.read_text().splitlines(), ['run'])
        self.assertEqual(len(self.store.rows('SELECT * FROM checks')), 1)
        engine.verify(self.store, 't', command)
        self.assertEqual(len(self.store.rows('SELECT * FROM checks')), 2)

    def test_exhausted_worker_retry_blocks_feature_and_stops_maintenance(self):
        self.store.write("""INSERT INTO features(id,project,title,prompt,base,target_branch,branch,review_skill,
            check_command,status,created,updated) VALUES('f','p','Feature','Scope','base','main','branch','qa','["check"]','building',0,0)""")
        self.store.write("UPDATE tasks SET feature='f',status='blocked' WHERE id='t'")
        recovery.schedule(self.store, 'run:r', 'worker', 'chat', 'Continue', 'Network timeout')
        self.store.write("UPDATE workflow_retries SET status='running',attempts=3")
        recovery.schedule(self.store, 'run:r', 'worker', 'chat', 'Continue', 'Network timeout')
        self.assertEqual(self.store.one('SELECT status FROM features')['status'], 'blocked')
        self.assertFalse(recovery.delivery_pending(self.store))

    def test_publication_retry_reserves_publishing_state(self):
        self.store.write("""INSERT INTO features(id,project,title,prompt,base,target_branch,branch,review_skill,
            integration_task,status,created,updated) VALUES('f','p','Feature','Scope','base','main','branch','qa','t','blocked',0,0)""")
        head, source = engine.fingerprint(self.repo)
        recovery.schedule(self.store, f'publish:f:{head}:{source}', 'worker', 'publish:f', '', 'Network timeout')
        self.due()

        def publish(store, item):
            self.assertEqual(store.one('SELECT status FROM features')['status'], 'publishing')
            store.write("UPDATE features SET status='pr_open'")

        with patch('agent_orchestrator.features.publish', side_effect=publish) as publication:
            recovery.pump(self.store)
        publication.assert_called_once()
        self.assertEqual(self.store.one('SELECT status FROM workflow_retries')['status'], 'done')

    def test_explicit_worker_resume_reopens_its_blocked_delivery(self):
        self.store.write("""INSERT INTO features(id,project,title,prompt,base,target_branch,branch,review_skill,
            status,created,updated) VALUES('f','p','Feature','Scope','base','main','branch','qa','blocked',0,0)""")
        self.store.write("UPDATE tasks SET feature='f',status='blocked' WHERE id='t'")
        self.store.write("INSERT INTO automatic_reviews(task,skill,attempted) VALUES('t','qa',1)")
        skill = self.root / 'SKILL.md'
        skill.write_text('Follow task instructions')
        with patch.object(engine.skills, 'resolve', return_value=skill), \
                patch.object(engine.subprocess, 'Popen') as process, patch.object(engine.threading, 'Thread'):
            process.return_value.pid = 12345
            engine.start(self.store, 'worker', 'Continue the task')
        self.assertEqual(self.store.one('SELECT status FROM features')['status'], 'building')
        self.assertEqual(self.store.one('SELECT attempted FROM automatic_reviews')['attempted'], 0)

    def test_triage_transport_retry_preserves_its_existing_task_scope(self):
        recovery.triage(self.store, self.store.task('t'), 'Check failed')
        original = self.store.one('SELECT * FROM workflow_retries')
        self.store.write("UPDATE workflow_retries SET status='running',attempts=1")
        job = dict(id='lead-failure', kind='autoplan', prompt=original['prompt'], started=time.time(),
                   attachments='[]', pending_submission=None, retry_key=original['key'], triage_task='t')
        self.store.message('lead', 'error', 'Network connection reset')
        recovery.schedule_run(self.store, self.store.chat('lead'), job, 'Interrupted')
        self.assertEqual(self.store.one('SELECT status FROM workflow_retries WHERE key=?', (original['key'],))['status'], 'done')
        self.due()
        with patch.object(engine, 'start', return_value='retry') as start:
            recovery.pump(self.store)
        self.assertEqual(start.call_count, 1)
        self.assertEqual(start.call_args.kwargs['triage_task'], 't')

    def test_exhausted_queued_worker_retry_blocks_its_owning_feature(self):
        self.store.write("""INSERT INTO features(id,project,title,prompt,base,target_branch,branch,review_skill,
            status,created,updated) VALUES('f','p','Feature','Scope','base','main','branch','qa','building',0,0)""")
        self.store.write("UPDATE tasks SET feature='f',status='blocked' WHERE id='t'")
        self.store.write("INSERT INTO lead_queue(id,chat,prompt,kind,failure,origin_chat) VALUES(7,'worker','Answer','chat','Network timeout','lead')")
        recovery.schedule(self.store, 'queue:7', 'lead', 'queue:7', '', 'Network timeout')
        self.store.write("UPDATE workflow_retries SET status='running',attempts=3")
        recovery.schedule(self.store, 'queue:7', 'lead', 'queue:7', '', 'Network timeout')
        self.assertEqual(self.store.one('SELECT status FROM features')['status'], 'blocked')

    def test_only_transient_run_failures_retry_and_images_survive(self):
        job = {'id': 'r', 'kind': 'chat', 'prompt': 'Inspect image', 'started': time.time(),
               'attachments': '[{"path":"attachments/image","name":"image.png"}]', 'pending_submission': None}
        recovery.schedule_run(self.store, self.store.chat('worker'), job, 'Permission denied')
        self.assertEqual(self.store.rows('SELECT * FROM workflow_retries'), [])
        self.store.message('worker', 'error', 'Stream disconnected due to network timeout')
        recovery.schedule_run(self.store, self.store.chat('worker'), job, 'Incomplete turn')
        self.due()
        with patch.object(engine, 'start', return_value='retry') as start:
            recovery.pump(self.store)
        self.assertEqual(start.call_args.kwargs['attachments'], json.loads(job['attachments']))
