"""Tests for the local single-chat web draft."""
import json
import os
import sys
import tempfile
import time
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import agent_chat_web as web
import agent_orchestrator as runner
from internal import communicator_tools, task_setup


class BrowserLaunchTests(unittest.TestCase):
    def test_open_browser_and_fallback(self):
        url = 'http://127.0.0.1:12345/'
        with patch.object(web.webbrowser, 'open', return_value=True) as launch, patch('builtins.print') as output:
            web.open_browser(url)
            launch.assert_called_once_with(url)
            output.assert_not_called()
        with patch.object(web.webbrowser, 'open', return_value=False), patch('builtins.print') as output:
            web.open_browser(url)
            self.assertIn(url, output.call_args.args[0])


class ChatServiceTests(unittest.TestCase):
    def test_agent_activity_updates_messages_and_live_status(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service = web.ChatService(SimpleNamespace(), {'task_dir': str(root / 'tasks'),
                'orch_history_dir': str(root / 'history'), 'project_dir': str(root)})
            service._agent_activity('worker', 'call', 'started')
            service._agent_activity('worker', 'call', 'activity', mode='thinking')
            self.assertEqual(service.state()['active_agents'][0]['mode'], 'thinking')
            service._agent_activity('worker', 'call', 'message', text='Done', actions=[], message_id='call:1')
            revision = service.state()['message_revision']
            actions = [{'kind': 'file_change', 'label': 'Editing a.py', 'detail': 'a.py'}]
            service._agent_activity('worker', 'call', 'finished', actions=actions)
            state = service.state(after=1, revision=revision)
            self.assertEqual(state['active_agents'], [])
            self.assertEqual(state['message_updates'][0]['message']['actions'], actions)
            restored = web.ChatService(SimpleNamespace(), service.config)
            self.assertEqual(restored.state()['messages'][0]['actions'], actions)

    def test_project_file_search_caches_index_for_one_minute(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = {'task_dir': str(root / 'tasks'), 'orch_history_dir': str(root / 'history'),
                      'project_dir': str(root)}
            service = web.ChatService(SimpleNamespace(), config)
            (root / 'first.txt').write_text('first', encoding='utf-8')
            with patch.object(web.time, 'monotonic', return_value=100):
                self.assertEqual([item['path'] for item in service.search_project_files('first')['items']], ['first.txt'])
            (root / 'first.txt').unlink()
            (root / 'second.txt').write_text('second', encoding='utf-8')
            with patch.object(web.time, 'monotonic', return_value=159):
                self.assertEqual(service.search_project_files('second')['items'], [])
                self.assertEqual([item['path'] for item in service.search_project_files('first')['items']], ['first.txt'])
            with patch.object(web.time, 'monotonic', return_value=160):
                self.assertEqual([item['path'] for item in service.search_project_files('second')['items']], ['second.txt'])
                self.assertEqual(service.search_project_files('first')['items'], [])

    def test_role_pause_replacement_and_independent_reviewer_setting(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = {'task_dir': str(root / 'tasks'), 'orch_history_dir': str(root / 'history'),
                      'project_dir': str(root), 'independent_reviewer_enabled': False}
            service = web.ChatService(SimpleNamespace(), config)
            self.assertFalse(service.state()['independent_reviewer_enabled'])
            with self.assertRaises(ValueError):
                service.workflow_role('independent_reviewer')
            service.control.pause_after_role(service.workflow_role('coordinator'))
            service.control.pause_after_role(service.workflow_role('working_reviewer'))
            self.assertEqual(service.state()['pause_after_role'], 'working_reviewer')
            self.assertEqual(runner.ConsoleControl(service.control.path).data['pause_after_role'], 'working_reviewer')
            config['independent_reviewer_enabled'] = True
            self.assertEqual(service.workflow_role('independent_reviewer'), 'independent_reviewer')
            self.assertTrue(service.state()['independent_reviewer_enabled'])

    def test_persistence_and_queued_responses(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = {'task_dir': str(root / 'tasks'), 'orch_history_dir': str(root / 'history'), 'project_dir': str(root)}
            started, release = threading.Event(), threading.Event()
            def invoke(text):
                started.set()
                release.wait(5)
                return 'Answer: ' + text
            service = web.ChatService(SimpleNamespace(), config, invoke)
            service.submit('first\nsecond')
            self.assertTrue(started.wait(5))
            self.assertTrue(service.state()['busy'])
            service.submit('second request')
            self.assertTrue(service.state()['messages'][-1]['queued'])
            release.set()
            service.wait()
            self.assertEqual(service.state()['messages'], [
                {'role': 'user', 'text': 'first\nsecond'},
                {'role': 'user', 'text': 'second request'},
                {'role': 'communicator', 'text': 'Answer: first\nsecond'},
                {'role': 'communicator', 'text': 'Answer: second request'}])
            self.assertEqual(web.ChatService(SimpleNamespace(), config).state()['messages'], service.state()['messages'])
            self.assertTrue(service.history.is_relative_to(root / 'history'))

    def test_stop_chat_and_deliver_queued_followup(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake = root / 'fake_codex.py'
            fake.write_text("import json, pathlib, sys, time\n"
                            "prompt = sys.stdin.read()\n"
                            "print(json.dumps({'type':'thread.started','thread_id':'chat-session'}), flush=True)\n"
                            "if 'User: follow-up' in prompt:\n"
                            "    pathlib.Path(sys.argv[sys.argv.index('--output-last-message') + 1]).write_text('Follow-up answer', encoding='utf-8')\n"
                            "else:\n"
                            "    time.sleep(30)\n", encoding='utf-8')
            config = {'task_dir': str(root / 'tasks'), 'orch_history_dir': str(root / 'history'),
                      'project_dir': str(root), 'roles': {'coordinator': {'model': 'test', 'reasoning_effort': 'low'}}}
            service = web.ChatService(SimpleNamespace(codex='codex'), config)
            with patch.object(runner, 'executable_command', return_value=[sys.executable, str(fake)]):
                service.submit('first')
                deadline = time.monotonic() + 10
                while not service.communicator_session.exists() and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertTrue(service.communicator_session.exists())
                service.submit('follow-up')
                self.assertTrue(service.state()['messages'][-1]['queued'])
                service.stop_chat()
                service.worker.join(10)
                self.assertFalse(service.worker.is_alive())
                self.assertFalse(service.state()['busy'])
                self.assertIn('Chat response stopped.', [item['text'] for item in service.state()['messages']])
                self.assertEqual(service.state()['messages'][-1]['text'], 'Follow-up answer')
                attempts = sorted(service.call_history.glob('*-attempt.json'))
                self.assertEqual([json.loads(p.read_text())['status'] for p in attempts], ['interrupted', 'completed'])

    def test_stopped_chat_does_not_apply_staged_actions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = {'task_dir': str(root / 'tasks'), 'orch_history_dir': str(root / 'history'), 'project_dir': str(root)}
            entered, release = threading.Event(), threading.Event()
            def invoke(_):
                entered.set()
                release.wait(5)
                return 'Stale answer', {'handoff': {'role': 'worker', 'text': 'old', 'resume': True}}
            service = web.ChatService(SimpleNamespace(), config, invoke)
            with patch.object(service, '_forward_handoff') as handoff:
                service.submit('First')
                self.assertTrue(entered.wait(5))
                service.stop_chat()
                release.set()
                service.wait()
                handoff.assert_not_called()
                self.assertNotIn('Stale answer', [m['text'] for m in service.state()['messages']])
                self.assertIn('Chat response stopped.', [m['text'] for m in service.state()['messages']])

    def test_queued_chat_survives_restart_and_waits_for_old_process(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = {'task_dir': str(root / 'tasks'), 'orch_history_dir': str(root / 'history'), 'project_dir': str(root)}
            original = web.ChatService(SimpleNamespace(), config)
            runner.save(original.history, [{'role': 'user', 'text': 'first'},
                                           {'role': 'user', 'text': 'follow-up', 'queued': True}])
            attempt = original.call_history / '0001-attempt.json'
            runner.save(attempt, {'status': 'started', 'pid': os.getpid()})
            restored = web.ChatService(SimpleNamespace(), config, lambda text: 'Answer: ' + text)
            self.assertEqual(restored.state()['queued_messages'], 1)
            with self.assertRaisesRegex(RuntimeError, 'may still be running'):
                restored.resume_queued_chat()
            runner.save(attempt, {'status': 'interrupted'})
            restored.resume_queued_chat()
            restored.wait()
            self.assertEqual(restored.state()['queued_messages'], 0)
            self.assertEqual(restored.state()['messages'][-1]['text'], 'Answer: follow-up')

    def test_intermediate_messages_are_visible_then_persisted_without_duplicates(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = {'task_dir': str(root / 'tasks'), 'orch_history_dir': str(root / 'history'), 'project_dir': str(root)}
            emitted, release = threading.Event(), threading.Event()
            service = web.ChatService(SimpleNamespace(), config)
            def invoke(_):
                service._progress('Checking the project.')
                emitted.set()
                release.wait(5)
                service._progress('Final answer.')
                return 'Final answer.'
            service.invoke = invoke
            service.submit('Question')
            self.assertTrue(emitted.wait(5))
            state = service.state()
            self.assertTrue(state['busy'])
            self.assertEqual(state['messages'][-1]['text'], 'Checking the project.')
            release.set()
            service.wait()
            state = service.state()
            self.assertFalse(state['busy'])
            self.assertEqual([m['text'] for m in state['messages']], ['Question', 'Checking the project.', 'Final answer.'])
            self.assertEqual(web.ChatService(SimpleNamespace(), config).state()['messages'], state['messages'])

    def test_communicator_call_receives_progress_callback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = {'task_dir': str(root / 'tasks'), 'orch_history_dir': str(root / 'history'),
                      'project_dir': str(root), 'roles': {'coordinator': {'model': 'x', 'reasoning_effort': 'low'}}}
            service = web.ChatService(SimpleNamespace(codex='codex'), config)
            def call(*args, on_message):
                on_message('Intermediate update')
                return 'Complete'
            with patch.object(runner, 'executable_command', return_value=['codex']), patch.object(runner, 'call', side_effect=call):
                self.assertEqual(service._invoke('Hello'), ('Complete', None))
            self.assertEqual(service.state()['messages'][-1]['text'], 'Intermediate update')

    def test_web_resume_shows_role_updates_and_queues_guidance(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'tasks').mkdir()
            (root / 'tasks' / '001-work.md').write_text('# Task', encoding='utf-8')
            config = {'task_dir': str(root / 'tasks'), 'orch_history_dir': str(root / 'history'), 'project_dir': str(root)}
            args = SimpleNamespace(codex='codex', max_tasks=1)
            service = web.ChatService(args, config, lambda _: 'chat')
            started, release = threading.Event(), threading.Event()
            def execute(run_args):
                run_args._console_control.task = '001-work.md'
                run_args._console_control.role = 'worker'
                runner.emit_workflow_event('worker', 'Working on the task.')
                started.set()
                release.wait(5)
                runner.emit_workflow_event('working_reviewer', 'Review complete.')
            with patch.object(runner, 'execute', side_effect=execute), patch('builtins.print'):
                service.command('/resume')
                self.assertTrue(started.wait(5))
                self.assertTrue(service.state()['workflow_running'])
                service.submit('reviewer please check this\nand preserve both lines')
                service.worker.join(5)
                self.assertFalse(service.worker.is_alive())
                self.assertEqual(service.control.data['messages'], [])
                self.assertEqual(service.state()['messages'][-1], {'role': 'communicator', 'text': 'chat'})
                service.command('/message @reviewer Please check this')
                service.command('/pause')
                queued = service.control.data['messages']
                self.assertEqual(queued[-1]['role'], 'working_reviewer')
                self.assertEqual(queued[-1]['text'], 'Please check this')
                self.assertTrue(service.control.data['pause'])
                release.set()
                service.wait()
            state = service.state()
            self.assertFalse(state['workflow_running'])
            self.assertTrue(any(m['role'] == 'worker' and 'Working on' in m['text'] for m in state['messages']))
            self.assertTrue(any(m['role'] == 'working_reviewer' and 'Review complete' in m['text'] for m in state['messages']))
            self.assertTrue(any(m['role'] == 'system' and 'Queued' in m['text'] for m in state['messages']))
            restored = web.ChatService(args, config).state()['messages']
            self.assertEqual(restored, state['messages'])

    def test_plain_message_reaches_communicator_between_workflow_roles(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = {'task_dir': str(root / 'tasks'), 'orch_history_dir': str(root / 'history'), 'project_dir': str(root)}
            service = web.ChatService(SimpleNamespace(), config, lambda _: 'chat')
            release = threading.Event()
            service.control.running = threading.Thread(target=lambda: release.wait(5))
            service.control.running.start()
            try:
                service.submit('Hello')
                service.worker.join(5)
                self.assertEqual(service.state()['messages'][-1], {'role': 'communicator', 'text': 'chat'})
                self.assertEqual(service.control.data['messages'], [])
            finally:
                release.set()
                service.wait()

    def test_web_accepts_workflow_command_during_chat(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = {'task_dir': str(root / 'tasks'), 'orch_history_dir': str(root / 'history'), 'project_dir': str(root)}
            started, release = threading.Event(), threading.Event()
            def invoke(_):
                started.set()
                release.wait(5)
                return 'Done'
            service = web.ChatService(SimpleNamespace(), config, invoke)
            service.submit('Hello')
            self.assertTrue(started.wait(5))
            service.command('/message @worker Manual guidance')
            self.assertEqual(service.control.data['messages'][0]['text'], 'Manual guidance')
            release.set()
            service.wait()
            with self.assertRaises(ValueError):
                service.command('/quit')

    def test_catchup_captures_only_implemented_tasks_through_boundary(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            for number in ('001', '002', '003', '004'):
                (tasks / f'{number}-work.md').write_text('# Work', encoding='utf-8')
            config = {'task_dir': str(tasks), 'orch_history_dir': str(root / 'history'),
                      'project_dir': str(root), 'workflow_mode': 'tests_only'}
            service = web.ChatService(SimpleNamespace(max_tasks=None), config)
            for number in ('001', '002', '003'):
                runner.save(service.session.parent / f'{number}-work' / 'state.json',
                            {'phase': 'deferred', 'implementation_complete': True,
                             'review_complete': False, 'tests_complete': False})
            visited = []
            def execute(args):
                visited.append((args.resume_task, args.resolved_config['workflow_mode']))
                if len(visited) == 1:
                    config['workflow_mode'] = 'review_only'
            with patch.object(runner, 'execute', side_effect=execute), patch('builtins.print'):
                service.command('/catchup #002')
                service.wait()
            self.assertEqual(visited, [('001', 'tests_only'), ('002', 'tests_only')])
            self.assertTrue(any('Catchup finished checking 2' in item['text']
                                for item in service.state()['messages']))

    def test_resetlimit_uses_latest_agent_activity_and_keeps_reset_safeguards(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            for name in ('001-last-worked.md', '009-earlier-work.md', '999-unworked.md'):
                (tasks / name).write_text('# Work', encoding='utf-8')
            config = {'task_dir': str(tasks), 'orch_history_dir': str(root / 'history'), 'project_dir': str(root)}
            service = web.ChatService(SimpleNamespace(), config)
            base = service.session.parent
            state = {'phase': 'stopped', 'worker_loops': 1, 'reviewer_loops': 2,
                     'coordinator_interventions': 3, 'feedback': 'Keep these findings.'}
            latest = base / '001-last-worked' / 'state.json'
            earlier = base / '009-earlier-work' / 'state.json'
            for path, timestamp in ((latest, 200), (earlier, 100)):
                runner.save(path, state)
                attempt = path.with_name('0001-attempt.json')
                runner.save(attempt, {'role': 'worker'})
                os.utime(attempt, (timestamp, timestamp))
            with patch('builtins.print'):
                for alias in ('latest', 'recent'):
                    with self.subTest(alias=alias):
                        runner.save(latest, state)
                        service.command(f'/resetlimit {alias.upper()}')
                        expected = dict(state, worker_loops=0, reviewer_loops=0, coordinator_interventions=0)
                        self.assertEqual(json.loads(latest.read_bytes()), expected)
                        self.assertEqual(json.loads(earlier.read_bytes()), state)
                        self.assertIn('limits reset for task 001', service.state()['messages'][-1]['text'])
                runner.save(latest, dict(state, phase='done'))
                service.command('/resetlimit latest')
                self.assertEqual(json.loads(earlier.read_bytes()), state)
                self.assertIn('Task 001 is the most recently worked-on task and is finished',
                              service.state()['messages'][-1]['text'])

    def test_task_browser_findings_and_conflict_safe_editing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / 'tasks'
            folder.mkdir()
            task = folder / '008-test.md'
            task.write_bytes('# Original\r\n'.encode('utf-8-sig'))
            config = {'task_dir': str(folder), 'orch_history_dir': str(root / 'history'), 'project_dir': str(root)}
            service = web.ChatService(SimpleNamespace(), config)
            base = root / 'history' / runner.directory_hash(folder)
            runner.save(base / task.stem / 'state.json', {'phase': 'stopped', 'feedback': 'Needs review'})
            attempt = base / task.stem / '0001-attempt.json'
            runner.save(attempt, {'role': 'independent_reviewer', 'response': 'BLOCKED\nFinding'})
            os.utime(attempt, (600, 600))
            self.assertEqual(service.tasks()[0]['status'], 'stopped')
            self.assertEqual(service.tasks()[0]['last_activity'], 600)
            self.assertNotEqual(task.stat().st_mtime, 600)
            details = service.task('008')
            self.assertEqual(details['feedback'], 'Needs review')
            self.assertIn('Finding', details['reviews'][0]['text'])
            updated = service.save_findings('008', 'Revised notes', details['feedback_version'])
            self.assertEqual(updated['feedback'], 'Revised notes')
            self.assertEqual(service.save_findings('008', 'Revised notes', updated['feedback_version']), updated)
            self.assertEqual(details['version'], updated['version'])
            self.assertIn('Finding', updated['reviews'][0]['text'])
            with self.assertRaisesRegex(RuntimeError, 'changed on disk'):
                service.save_findings('008', 'Stale', details['feedback_version'])
            state = json.loads((base / task.stem / 'state.json').read_text())
            self.assertEqual(state['feedback_edits'][0]['previous'], 'Needs review')
            result = service.save_task('008', '# Updated', updated['version'])
            self.assertEqual(result['editable_content'].strip(), '# Updated')
            self.assertEqual(service.tasks()[0]['last_activity'], 600)
            self.assertTrue(task.read_bytes().startswith(bytes.fromhex('efbbbf') + b'# Updated\r\n'))
            self.assertEqual(service.save_task('008', '# Updated', result['version'])['version'], result['version'])
            with self.assertRaisesRegex(RuntimeError, 'changed on disk'):
                service.save_task('008', '# Stale', details['version'])
            self.assertEqual(task.read_bytes().decode('utf-8-sig'), result['content'])
            with self.assertRaises(ValueError):
                service.task('../secret')

    def test_uses_communicator_session_separate_from_coordinator(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = {'task_dir': str(root / 'tasks'), 'orch_history_dir': str(root / 'history'),
                      'project_dir': str(root), 'roles': {'coordinator': {'model': 'x', 'reasoning_effort': 'low'}}}
            service = web.ChatService(SimpleNamespace(codex='codex'), config)
            runner.save(service.session, {'roles': {'coordinator': {'id': 'existing', 'tasks': 0}}})
            runner.save(service.communicator_session, {'roles': {'communicator': {'id': 'chat', 'tasks': 0}}})
            with patch.object(runner, 'executable_command', return_value=['codex']), patch.object(runner, 'call', return_value='OK') as call:
                self.assertEqual(service._invoke('Hello'), ('OK', None))
            self.assertEqual(call.call_args.args[4]['roles']['communicator']['id'], 'chat')
            self.assertEqual(call.call_args.args[5], service.communicator_session)
            self.assertEqual(json.loads(service.session.read_bytes())['roles']['coordinator']['id'], 'existing')

    def test_missing_rollout_retries_in_new_session_with_recent_history(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = {'task_dir': str(root / 'tasks'), 'orch_history_dir': str(root / 'history'),
                      'project_dir': str(root), 'roles': {'coordinator': {'model': 'x', 'reasoning_effort': 'low'}}}
            service = web.ChatService(SimpleNamespace(codex='codex'), config)
            runner.save(service.communicator_session, {'roles': {'communicator': {'id': 'old', 'tasks': 0}}})
            service.messages = [{'role': 'user', 'text': 'Earlier question'},
                                {'role': 'communicator', 'text': 'Earlier answer'},
                                {'role': 'user', 'text': 'Current question'}]
            calls = []
            def fake_call(*args, **kwargs):
                calls.append((args[2], dict(args[4]['roles'])))
                if len(calls) == 1:
                    runner.save(service.call_history / '0001-attempt.json', {'status': 'failed'})
                    (service.call_history / '0001-stderr.txt').write_text(
                        'thread/resume failed: no rollout found for thread id old', encoding='utf-8')
                    raise runner.CallFailed('failed')
                return 'OK'
            with patch.object(runner, 'executable_command', return_value=['codex']), patch.object(runner, 'call', side_effect=fake_call):
                self.assertEqual(service._invoke('Current question'), ('OK', None))
            self.assertEqual(calls[1][1], {})
            self.assertIn('Earlier answer', calls[1][0])
            self.assertIn('Current question', calls[1][0])
            self.assertEqual(json.loads(service.communicator_session.read_text())['replacements'][0]['old_session_id'], 'old')

    def test_communicator_reset_restarts_session_and_loads_updated_prompts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            config = {'task_dir': str(tasks), 'orch_history_dir': str(root / 'history'),
                      'project_dir': str(root), 'orchestrator_root': str(root), 'agent_prompts_file': 'agent_prompts.json',
                      'roles': {'coordinator': {'model': 'test', 'reasoning_effort': 'low'}}}
            prompts = root / 'agent_prompts.json'
            runner.save(prompts, {'chat': {'communicator': 'Original guidance'}})
            service = web.ChatService(SimpleNamespace(codex='codex'), config)
            runner.save(service.session, {'roles': {'coordinator': {'id': 'workflow'}}})
            runner.save(service.communicator_session, {'roles': {'communicator': {'id': 'old-session'}}})
            shared = service.session.with_name('sessions.json')
            runner.save(shared, {'roles': {'worker': {'id': 'worker-session'}}})
            self.assertEqual(service.reset_role('communicator'), {'reset': 1})
            runner.save(prompts, {'chat': {'communicator': 'Updated guidance'}})
            with patch.object(runner, 'executable_command', return_value=['codex']), patch.object(runner, 'call') as call:
                service._invoke('New question')
            self.assertEqual(call.call_args.args[4]['roles'], {})
            self.assertIn('Updated guidance', call.call_args.args[2])
            self.assertIn('workflow_guide.forward_handoff', call.call_args.args[2])
            self.assertEqual(json.loads(service.session.read_bytes())['roles']['coordinator']['id'], 'workflow')
            self.assertEqual(json.loads(shared.read_text())['roles']['worker']['id'], 'worker-session')

    def test_force_reset_abandons_interrupted_attempt_and_preserves_delivery(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            task = tasks / '012-work.md'
            task.write_text('# Work', encoding='utf-8')
            config = runner.configuration(runner.ROOT / 'agent_orch_config.json')
            config.update(project_dir=str(root), task_dir=str(tasks), orch_history_dir=str(root / 'history'))
            service = web.ChatService(SimpleNamespace(codex='codex'), config)
            base = service.session.parent
            registry = base / 'sessions.json'
            runner.save(registry, {'roles': {'independent_reviewer': {'id': 'old', 'tasks': 0}}})
            history = base / task.stem
            state_path = history / 'state.json'
            state = {'phase': 'independent_review', 'in_progress': True, 'attempt_after': 1,
                     'feedback': 'Existing findings', 'worker_loops': 0, 'reviewer_loops': 0,
                     'delivery': {'ids': ['one'], 'messages': [{'id': 'one', 'text': 'Check this'}],
                                  'attempt_after': 1}, 'config': config}
            runner.save(state_path, state)
            runner.save(history / '0002-attempt.json', {'phase': 'independent_review',
                        'role': 'independent_reviewer', 'status': 'started', 'pid': 999999})
            with patch.object(runner, 'process_alive', return_value=True):
                with self.assertRaisesRegex(RuntimeError, 'running agent process'):
                    service.reset_roles(['independent_reviewer'], force=True)
            self.assertEqual(json.loads(state_path.read_bytes()), state)
            with patch.object(runner, 'process_alive', return_value=False):
                result = service.reset_roles(['independent_reviewer'], force=True)
            self.assertEqual(result['roles'], ['independent_reviewer'])
            updated = json.loads(state_path.read_bytes())
            self.assertFalse(updated['in_progress'])
            self.assertEqual(updated['feedback'], 'Existing findings')
            self.assertEqual(updated['delivery']['messages'][0]['text'], 'Check this')
            self.assertEqual(updated['delivery']['attempt_after'], 2)
            self.assertEqual(updated['abandoned_calls'][0]['last_attempt'], 2)
            self.assertEqual(json.loads(registry.read_bytes())['roles'], {})
            self.assertTrue((history / '0002-attempt.json').exists())
            args = SimpleNamespace(codex='codex', resume_task='012')
            with (patch.object(runner, 'executable_command', return_value=[]),
                  patch.object(runner, 'invoke', return_value=('PASS', 'Verified')) as invoke,
                  patch('builtins.print')):
                runner.execute_task(args, config, task, root / 'history')
            self.assertIn('Check this', invoke.call_args.args[2])
            self.assertEqual(json.loads(state_path.read_bytes())['phase'], 'done')

    def test_cannot_reset_session_needed_for_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            task = tasks / '008-work.md'
            task.write_text('# Task', encoding='utf-8')
            config = {'task_dir': str(tasks), 'orch_history_dir': str(root / 'history'), 'project_dir': str(root)}
            service = web.ChatService(SimpleNamespace(), config)
            saved = {'roles': {'coordinator': {'id': 'saved-session'}}}
            runner.save(service.session, saved)
            runner.save(service.session.parent / task.stem / 'state.json', {'phase': 'coordinator', 'in_progress': True})
            with self.assertRaisesRegex(RuntimeError, 'Recover task 008'):
                service.reset_role('coordinator')
            self.assertEqual(json.loads(service.session.read_text()), saved)

    def test_prompt_editor_saves_changes_and_rejects_stale_drafts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = {'project_dir': str(root), 'task_dir': str(root / 'tasks'),
                      'orch_history_dir': str(root / 'history')}
            service = web.ChatService(SimpleNamespace(), config)
            initial = service.agent_prompts()
            self.assertIsNone(initial['version'])
            self.assertEqual(initial['prompts'], runner.DEFAULT_AGENT_PROMPTS)
            updates = {'phases': {'worker_fix': 'Run focused regression tests.'},
                       'chat': {'coordinator': 'Keep replies concise.'}}
            saved = service.save_agent_prompts(updates, initial['version'])
            path = root / '.agent_orch' / 'agent_orch_prompts.json'
            self.assertEqual(json.loads(path.read_bytes()), updates)
            self.assertEqual(saved['prompts'], runner.load_agent_prompts(config))
            with self.assertRaisesRegex(RuntimeError, 'changed on disk'):
                service.save_agent_prompts(updates, initial['version'])
            with self.assertRaisesRegex(ValueError, 'nonempty'):
                service.save_agent_prompts({'phases': {'worker_fix': ' '}}, saved['version'])
            self.assertEqual(json.loads(path.read_bytes()), updates)

    def test_reset_roles_preflights_all_and_leaves_other_roles_in_place(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            task = tasks / '001-work.md'
            task.write_text('# Work', encoding='utf-8')
            config = {'project_dir': str(root), 'task_dir': str(tasks),
                      'orch_history_dir': str(root / 'history')}
            service = web.ChatService(SimpleNamespace(), config)
            coordinator = {'roles': {'coordinator': {'id': 'coordinate'}}}
            group = {'roles': {'worker': {'id': 'implement'}, 'working_reviewer': {'id': 'review'}}}
            group_path = service.session.with_name('sessions-group-example.json')
            runner.save(service.session, coordinator)
            runner.save(group_path, group)
            state_path = service.session.parent / task.stem / 'state.json'
            runner.save(state_path, {'phase': 'implement', 'in_progress': True})
            roles = ['coordinator', 'worker']
            with self.assertRaisesRegex(RuntimeError, 'Recover task 001'):
                service.reset_roles(roles)
            self.assertEqual(json.loads(service.session.read_bytes()), coordinator)
            self.assertEqual(json.loads(group_path.read_bytes()), group)
            state = {'phase': 'stopped', 'feedback': 'Review needed'}
            runner.save(state_path, state)
            self.assertEqual(service.reset_roles(roles), {'reset': 2, 'roles': roles})
            self.assertEqual(json.loads(group_path.read_bytes())['roles'], {'working_reviewer': {'id': 'review'}})
            self.assertEqual(json.loads(service.session.read_bytes())['roles'], {})
            self.assertEqual(json.loads(state_path.read_bytes()), state)

    def test_interrupted_message_and_failure_visible(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = {'task_dir': str(root / 'tasks'), 'orch_history_dir': str(root / 'history'), 'project_dir': str(root)}
            service = web.ChatService(SimpleNamespace(), config)
            runner.save(service.history, [{'role': 'user', 'text': 'Interrupted'}])
            service = web.ChatService(SimpleNamespace(), config, lambda _: (_ for _ in ()).throw(RuntimeError('failed')))
            self.assertEqual(service.state()['messages'][-1]['role'], 'error')
            service.submit('Try again')
            service.wait()
            self.assertIn('failed', service.state()['messages'][-1]['text'])


class ProjectSettingsTests(unittest.TestCase):
    def setUp(self):
        project = tempfile.TemporaryDirectory()
        self.addCleanup(project.cleanup)
        root = Path(project.name)
        tasks = root / 'tasks'
        tasks.mkdir()
        self.path = root / 'agent_orch_config.json'
        self.raw = runner.configuration(runner.ROOT / self.path.name)
        self.raw.update(portable_config=True, project_dir='.', task_dir='tasks')
        runner.save(self.path, self.raw)
        effective = dict(self.raw, project_dir=str(root), task_dir=str(tasks), orch_history_dir=str(root / 'history'))
        self.service = web.ChatService(SimpleNamespace(codex='codex', config_path=self.path), effective)

    def test_refresh_choices_uses_project_backend_and_keeps_catalog_on_failure(self):
        choices = [{'model': 'test-model', 'efforts': ['low', 'high'], 'default_effort': 'low'}]
        with (patch.object(runner, 'executable_command', return_value=['codex']),
              patch.object(web, 'list_codex_models', return_value=choices) as discover):
            with self.assertRaisesRegex(ValueError, 'supported backend'):
                self.service.refresh_agent_intelligence_choices('other')
            result = self.service.refresh_agent_intelligence_choices('codex')
            discover.assert_called_once_with(['codex'], self.service.config['project_dir'])
            self.assertEqual(result['choices'], choices)
        with (patch.object(runner, 'executable_command', return_value=['codex']),
              patch.object(web, 'list_codex_models', side_effect=ValueError('offline')),
              self.assertRaisesRegex(ValueError, 'offline')):
            self.service.refresh_agent_intelligence_choices('codex')
        self.assertEqual(self.service.agent_intelligence()['choices'], choices)

    def test_validates_unique_pairs_then_saves_roles_and_updates_live_config(self):
        version = self.service.agent_intelligence()['version']
        pair = {'model': 'test-model', 'reasoning_effort': 'high'}
        self.assertTrue(self.service.agent_intelligence()['communicator_inherits'])
        with (patch.object(runner, 'executable_command', return_value=['codex']),
              patch.object(runner, 'check_agent_intelligence') as probe):
            updated = self.service.save_agent_intelligence({'worker': pair, 'communicator': pair}, version)
        disk = json.loads(self.path.read_bytes())
        expected = {(runner.role_settings(disk, role)['model'], runner.role_settings(disk, role)['reasoning_effort'])
                    for role in runner.AGENT_ROLES}
        self.assertEqual({tuple(call.args[1:]) for call in probe.call_args_list}, expected)
        self.assertEqual(probe.call_count, len(expected))
        self.assertEqual(disk['task_dir'], 'tasks')
        self.assertEqual(disk['roles']['worker'], pair)
        self.assertEqual(runner.role_settings(self.service.config, 'communicator'), pair)
        self.assertFalse(updated['communicator_inherits'])
        self.assertEqual(runner.execution_config_signature(self.raw), runner.execution_config_signature(disk))

    def test_validations_are_reused_for_the_process_and_failures_are_retried(self):
        def check(command, model, effort):
            if model == 'unavailable':
                raise ValueError('Model unavailable')

        with (patch.object(runner, 'executable_command', return_value=['codex']),
              patch.object(runner, 'check_agent_intelligence', side_effect=check) as probe):
            version = self.service.agent_intelligence()['version']
            self.service.save_agent_intelligence({'worker': {'model': 'new-model', 'reasoning_effort': 'high'}}, version)
            first_count = probe.call_count
            self.assertGreater(first_count, 1)
            version = self.service.agent_intelligence()['version']
            self.service.save_agent_intelligence({'worker': {'model': 'new-model', 'reasoning_effort': 'high'}}, version)
            self.assertEqual(probe.call_count, first_count)
            bad = {'worker': {'model': 'unavailable', 'reasoning_effort': 'high'}}
            for _ in range(2):
                with self.assertRaises(web.AgentIntelligenceValidationError):
                    self.service.save_agent_intelligence(bad, version)
            self.assertEqual(probe.call_count, first_count + 2)
            self.service.save_agent_intelligence({'worker': {'model': 'newer-model', 'reasoning_effort': 'high'}}, version)
            self.assertEqual(probe.call_count, first_count + 3)
            restarted = web.ChatService(self.service.args, self.service.config)
            restarted.save_agent_intelligence({}, restarted.agent_intelligence()['version'])
            self.assertGreater(probe.call_count, first_count + 3)

    def test_speed_is_saved_validated_and_cached_per_role(self):
        settings = self.service.agent_intelligence()
        worker = dict(settings['roles']['worker'], speed='fast')
        self.assertEqual(settings['roles']['worker']['speed'], 'normal')
        with (patch.object(runner, 'executable_command', return_value=['codex']),
              patch.object(runner, 'check_agent_intelligence') as probe):
            saved = self.service.save_agent_intelligence({'worker': worker}, settings['version'])
            self.assertEqual(saved['roles']['worker']['speed'], 'fast')
            self.assertEqual(saved['roles']['coordinator']['speed'], 'normal')
            self.assertIn(unittest.mock.call(['codex'], worker['model'], worker['reasoning_effort'], speed='fast'),
                          probe.call_args_list)
            count = probe.call_count
            self.service.save_agent_intelligence({'worker': worker}, saved['version'])
            self.assertEqual(probe.call_count, count)
        with self.assertRaisesRegex(ValueError, 'speed must be normal or fast'):
            self.service.save_agent_intelligence({'worker': dict(worker, speed='turbo')}, saved['version'])
        self.assertIn('service_tier="fast"', runner.codex_speed_args('fast'))
        self.assertIn('service_tier="default"', runner.codex_speed_args('normal'))

    def test_failed_validation_leaves_all_roles_unchanged(self):
        original = self.path.read_bytes()
        changed = {'worker': {'model': 'missing', 'reasoning_effort': 'medium'},
                   'independent_reviewer': {'model': 'unsupported', 'reasoning_effort': 'high'},
                   'coordinator': {'model': 'valid', 'reasoning_effort': 'high'}}
        def check(command, model, effort):
            if model in ('missing', 'unsupported'):
                raise ValueError('Model unavailable')
        with (patch.object(runner, 'executable_command', return_value=['codex']),
              patch.object(runner, 'check_agent_intelligence', side_effect=check),
              self.assertRaises(web.AgentIntelligenceValidationError) as failed):
            self.service.save_agent_intelligence(changed, self.service.agent_intelligence()['version'])
        self.assertEqual(str(failed.exception), 'Validation failed. Settings were not saved.')
        self.assertEqual(failed.exception.findings, [
            'Worker (missing / medium): Model unavailable',
            'Independent Reviewer (unsupported / high): Model unavailable',
        ])
        self.assertEqual(self.path.read_bytes(), original)

    def test_workflow_mode_defaults_and_keeps_portable_config(self):
        settings = self.service.workflow_mode()
        self.assertEqual(settings['mode'], 'rigorous')
        self.assertTrue(settings['independent_reviewer_enabled'])
        saved = self.service.save_workflow_mode('review_only', settings['version'], False)
        self.assertEqual(saved['mode'], 'review_only')
        self.assertFalse(saved['independent_reviewer_enabled'])
        self.assertEqual(self.service.config['workflow_mode'], 'review_only')
        self.assertFalse(self.service.config['independent_reviewer_enabled'])
        config = json.loads(self.path.read_bytes())
        self.assertEqual(config['project_dir'], '.')
        self.assertIs(config['independent_reviewer_enabled'], False)
        reread = self.service.save_workflow_mode('tests_only', saved['version'])
        self.assertFalse(reread['independent_reviewer_enabled'])
        with self.assertRaisesRegex(RuntimeError, 'changed on disk'):
            self.service.save_workflow_mode('tests_only', settings['version'])

    def test_auto_decide_setting_is_persisted_and_live(self):
        settings = self.service.workflow_mode()
        self.assertFalse(settings['auto_decide'])
        saved = self.service.save_workflow_mode(settings['mode'], settings['version'], auto_decide=True)
        self.assertTrue(saved['auto_decide'])
        self.assertTrue(self.service.config['auto_decide'])
        self.assertTrue(json.loads(self.path.read_bytes())['auto_decide'])
        self.assertEqual(self.service.agent_intelligence()['roles']['decision_maker'],
                         self.service.agent_intelligence()['roles']['coordinator'])

    def test_ephemeral_validation_checks_cli_and_effective_reasoning(self):
        def run(argv, cwd, **kwargs):
            self.assertIn('--ephemeral', argv)
            self.assertIn('--model=test-model', argv)
            self.assertIn('model_reasoning_effort="high"', argv)
            self.assertNotEqual(cwd, self.service.config['project_dir'])
            output = Path(argv[argv.index('--output-last-message') + 1])
            output.write_text('ORCHESTRATOR_OK', encoding='utf-8')
            return SimpleNamespace(returncode=0, stdout='ORCHESTRATOR_OK',
                                   stderr='model: test-model\nreasoning effort: low')
        with (patch.object(runner.subprocess, 'run', side_effect=run),
              self.assertRaisesRegex(ValueError, 'used reasoning effort')):
            runner.check_agent_intelligence(['codex'], 'test-model', 'high')


class CommunicatorSetupTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.tasks = self.root / 'tasks'
        self.tasks.mkdir()
        self.history = self.root / 'history'
        self.config = {'task_dir': str(self.tasks), 'project_dir': str(self.root), 'orch_history_dir': str(self.history),
                       'roles': {'coordinator': {'model': 'test', 'reasoning_effort': 'low'}}}
        self.service = web.ChatService(SimpleNamespace(codex='codex'), self.config)
        self.plan = {'tasks': [
            {'key': 'handler', 'title': 'Add job handler', 'instructions': 'Accept job requests.',
             'depends_on': ['schema']},
            {'key': 'schema', 'title': 'Add job schema', 'instructions': 'Create the job table.'},
        ]}

    def test_communicator_reads_guide_and_creates_dependency_ordered_tasks(self):
        def call(*args, **kwargs):
            self.assertIn('README_AGENT.md', args[2])
            context = json.loads(Path(args[3]['communicator_context']).read_bytes())
            response = communicator_tools.handle(context, 'task_setup_guide', {})
            self.assertIn('depends_on', response['guide'])
            staged = communicator_tools.handle(context, 'create_tasks', self.plan)
            self.assertEqual(staged['status'], 'staged')
            self.assertEqual(list(self.tasks.iterdir()), [])
            return 'I submitted the plan.'

        with (patch.object(runner, 'executable_command', return_value=['codex']),
              patch.object(runner, 'call', side_effect=call),
              patch.object(runner, 'execute') as execute):
            self.service.submit('Create the tasks.')
            self.service.wait()
        execute.assert_not_called()
        entries = self.service.tasks()
        self.assertEqual([entry['file'] for entry in entries], ['001-add-job-schema.md', '002-add-job-handler.md'])
        self.assertEqual(entries[1]['depends'], ['001'])
        self.assertTrue(any('Task plan saved (2)' in item['text'] for item in self.service.state()['messages']))
        self.assertFalse((self.tasks / '_completed.md').exists())

    def test_task_plan_recovery_keeps_dependencies_and_retry_keeps_ids(self):
        with (patch.object(runner, 'save_inventory', side_effect=OSError('Interrupted')),
              self.assertRaisesRegex(OSError, 'Interrupted')):
            task_setup.create_task_plan(self.config, self.plan)
        self.assertEqual(len(list(self.tasks.glob('*.md'))), 2)
        self.assertEqual(task_setup.recover_task_plans(self.config), {'1', '2'})
        entries = task_setup.create_task_plan(self.config, self.plan)
        self.assertEqual(len(list(self.tasks.glob('*.md'))), 2)
        self.assertEqual(entries[1]['depends'], ['001'])
        self.assertEqual(self.service.tasks()[1]['depends'], ['001'])

    def test_invalid_dependency_plan_leaves_the_task_folder_empty(self):
        self.plan['tasks'][1]['depends_on'] = ['handler']
        with self.assertRaisesRegex(ValueError, 'dependency cycle'):
            task_setup.create_task_plan(self.config, self.plan)
        self.assertEqual(list(self.tasks.iterdir()), [])


class CommunicatorToolsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        tasks = self.root / 'tasks'
        tasks.mkdir()
        self.config = runner.configuration(runner.ROOT / 'agent_orch_config.json')
        self.config.update(project_dir=str(self.root), task_dir=str(tasks),
                           orch_history_dir=str(self.root / 'history'), completed_file=str(tasks / '_completed.md'),
                           schedule='fixed', auto_commit=False)
        self.args = SimpleNamespace(codex='codex', max_tasks=1, resume_task=None, requested_role=None)
        self.service = web.ChatService(self.args, self.config)
        self.base = self.service.session.parent
        for filename in ('005-latest.md', '008-old.md'):
            (tasks / filename).write_text('# Task description', encoding='utf-8')
        self.latest_state = self.base / '005-latest' / 'state.json'
        for path in (self.base / '008-old' / 'state.json', self.latest_state):
            runner.save(path, {'phase': 'stopped', 'stopped_phase': 'working_review',
                               'worker_loops': 0, 'reviewer_loops': 0, 'feedback': 'Current findings',
                               'config': self.config})
        os.utime(self.base / '008-old' / 'state.json', (1, 1))
        runner.save(self.latest_state.parent / '0001-attempt.json',
                    {'role': 'working_reviewer', 'response': 'Review result', 'prompt': 'Do not disclose this prompt'})
        runner.save(self.latest_state.parent / 'decision-1.json', {'action': 'STOP', 'reason': 'Waiting for input'})

    def test_tools_read_saved_work_without_revealing_internal_prompts(self):
        context = {'config': self.config, 'schedule': {}, 'activity': {},
                   'web_chat_root': str(self.service.history.parent)}
        status = communicator_tools.handle(context, 'task_status', {})
        self.assertEqual(status['latest_resumable']['id'], '005')
        task = communicator_tools.handle(context, 'task_status', {'task': '#T005'})
        self.assertEqual(task['description'], '# Task description')
        history = communicator_tools.handle(context, 'task_history', {'role': 'working_reviewer'})
        self.assertEqual(history['responses'][0]['text'], 'Review result')
        self.assertIn('005-latest/0001-attempt.json', history['responses'][0]['source'])
        self.assertEqual(history['feedback'], 'Current findings')
        self.assertEqual(history['decisions'][0]['action'], 'STOP')
        self.assertNotIn('Do not disclose this prompt', json.dumps(history))
        self.assertNotIn('decide', {tool['name'] for tool in communicator_tools.TOOLS})
        runner.save(self.service.history.parent / 'calls' / '0001-attempt.json',
                    {'role': 'coordinator', 'response': 'Prior coordinator chat'})
        direct = communicator_tools.handle(context, 'role_chat', {'role': 'coordinator'})
        self.assertEqual(direct['responses'][0]['text'], 'Prior coordinator chat')

    def test_failed_turn_discards_staged_action(self):
        def call(*args, **kwargs):
            context = json.loads(Path(args[3]['communicator_context']).read_bytes())
            communicator_tools.handle(context, 'forward_handoff',
                                      {'role': 'worker', 'text': 'Send this', 'resume': True})
            raise runner.CallFailed('Agent exited')
        with patch.object(runner, 'executable_command', return_value=['codex']), patch.object(runner, 'call', side_effect=call):
            self.service.submit('Forward the note and resume.')
            self.service.wait()
        self.assertEqual(self.service.control.data['messages'], [])
        self.assertEqual(self.service.state()['messages'][-1]['role'], 'error')

    def test_resume_refuses_to_switch_an_interrupted_role_before_queueing(self):
        state = json.loads(self.latest_state.read_bytes())
        state.update(phase='working_review', in_progress=True)
        runner.save(self.latest_state, state)
        with self.assertRaisesRegex(RuntimeError, 'Recover the interrupted working_reviewer'):
            self.service.control.forward_handoff('worker', 'My handoff', None, True)
        self.assertEqual(self.service.control.data['messages'], [])

    def test_stdio_handoff_starts_latest_task_and_reaches_worker(self):
        fake = self.root / 'fake_codex.py'
        fake.write_text("""
import json
from pathlib import Path
import subprocess
import sys

args = sys.argv[1:]
assert args[args.index('--sandbox') + 1] == 'workspace-write'
sys.stdin.read()
def setting(key):
    return json.loads(next(a.partition('=')[2] for a in args if a.startswith(key + '=')))

def rpc(id, name, arguments):
    return json.dumps({'jsonrpc': '2.0', 'id': id, 'method': 'tools/call',
                       'params': {'name': name, 'arguments': arguments}})

exe = setting('mcp_servers.workflow_guide.command')
helper = setting('mcp_servers.workflow_guide.args')
requests = [
    rpc(1, 'task_status', {}),
    rpc(2, 'forward_handoff', {'role': 'worker', 'text': 'Apply the agreed handoff.', 'resume': True}),
]
result = subprocess.run([exe, *helper], input='\\n'.join(requests) + '\\n',
                        text=True, capture_output=True, check=True, encoding='utf-8')
results = [json.loads(json.loads(line)['result']['content'][0]['text'])
           for line in result.stdout.splitlines()]
assert results[0]['latest_resumable']['id'] == '005'
assert results[1]['status'] == 'staged'
print(json.dumps({'type': 'thread.started', 'thread_id': 'communicator-test'}))
answer = 'I requested the handoff.'
print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': answer}}))
Path(args[args.index('--output-last-message') + 1]).write_text(answer, encoding='utf-8')
""", encoding='utf-8')
        # Keep the real workflow and delivery code. Stub only calls to task agents.
        prompts = []
        def invoke(command, role, prompt, *args, **kwargs):
            prompts.append((role, prompt))
            return 'PASS', 'Checked'

        def execute(args):
            self.assertEqual(args.resume_task, '005')
            self.assertEqual(args.requested_role, 'worker')
            self.assertEqual(args._console_control.pending_messages('worker', '8'), [])
            runner.execute_task(args, self.config, Path(self.config['task_dir']) / '005-latest.md',
                                Path(self.config['orch_history_dir']))

        with (patch.object(runner, 'executable_command', return_value=[sys.executable, str(fake)]),
              patch.object(runner, 'execute', side_effect=execute),
              patch.object(runner, 'invoke', side_effect=invoke), patch('builtins.print')):
            self.service.submit('Forward this handoff to the worker and resume the work with the latest task.')
            self.service.wait()

        queue = json.loads(self.service.control.path.read_bytes())['messages']
        self.assertEqual(len(queue), 1)
        self.assertEqual((queue[0]['task'], queue[0]['role'], queue[0]['status']), ('5', 'worker', 'delivered'))
        self.assertIn('Apply the agreed handoff.', prompts[0][1])
        self.assertTrue(any(m.get('channel') == 'workflow' and m['text'] == 'To worker: Apply the agreed handoff.' for m in self.service.state()['messages']))
        self.assertEqual(prompts[0][0], 'worker')
        self.assertTrue(any(m['role'] == 'system' and 'Starting worker for task 005' in m['text']
                            for m in self.service.state()['messages']))
        self.assertFalse(self.service.session.exists())
        self.assertTrue(self.service.communicator_session.exists())


class ChatHTTPTests(unittest.TestCase):
    def test_web_deletes_only_queued_guidance(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = {'task_dir': str(root / 'tasks'), 'orch_history_dir': str(root / 'history'), 'project_dir': str(root)}
            service = web.ChatService(SimpleNamespace(), config)
            message = service.control.queue_message('worker', 'Remove this guidance')
            service.command('/delete ' + message['id'])
            self.assertEqual(service.control.data['messages'][0]['status'], 'deleted')
            self.assertEqual(service.control.data['audit'][0]['action'], 'delete')

    def test_stop_chat_endpoint_checks_request_token(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = {'task_dir': str(root / 'tasks'), 'orch_history_dir': str(root / 'history'), 'project_dir': str(root)}
            entered, release = threading.Event(), threading.Event()
            def invoke(_):
                entered.set()
                release.wait(5)
                return 'response'
            service = web.ChatService(SimpleNamespace(), config, invoke)
            server = web.LocalServer(('127.0.0.1', 0), service)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            url = 'http://' + server.host
            try:
                service.submit('Hello')
                self.assertTrue(entered.wait(5))
                with self.assertRaises(HTTPError) as rejected:
                    urlopen(Request(url + '/api/stop-chat', data=b'{}', headers={'Origin': url}))
                self.assertEqual(rejected.exception.code, 403)
                rejected.exception.close()
                request = Request(url + '/api/stop-chat', data=b'{}', headers={'Origin': url, 'X-Chat-Token': server.token})
                with urlopen(request) as response:
                    self.assertEqual(response.status, 202)
                release.set()
                service.worker.join(5)
                self.assertIn('Chat response stopped.', [m['text'] for m in service.state()['messages']])
            finally:
                release.set()
                server.shutdown()
                server.server_close()
                thread.join()
                service.wait()

    def test_chat_http_roundtrip_and_request_protection(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service = web.ChatService(SimpleNamespace(), {'task_dir': str(root / 'tasks'), 'orch_history_dir': str(root / 'history'), 'project_dir': str(root)}, lambda text: 'Echo: ' + text)
            server = web.LocalServer(('127.0.0.1', 0), service)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            url = 'http://' + server.host
            try:
                with urlopen(url + '/') as response:
                    page = response.read()
                    self.assertIn(b'Agent orchestrator', page)
                    self.assertIn(b'Write a message to Communicator', page)
                    self.assertIn(b'value="chat.communicator"', page)
                    self.assertIn(b'value="communicator"', page)
                with urlopen(url + '/assets/markdown-it-15.0.3.min.js') as response:
                    self.assertEqual(response.status, 200)
                    self.assertIn('text/javascript', response.headers['Content-Type'])
                    self.assertTrue(response.read())
                body = json.dumps({'message': 'Hello\nworld'}).encode()
                with self.assertRaises(HTTPError) as rejected:
                    urlopen(Request(url + '/api/messages', data=body, headers={'Origin': 'https://evil.example', 'X-Chat-Token': server.token}))
                self.assertEqual(rejected.exception.code, 403)
                rejected.exception.close()
                request = Request(url + '/api/messages', data=body, headers={'Origin': url, 'X-Chat-Token': server.token, 'Content-Type': 'application/json'})
                with urlopen(request) as response:
                    self.assertEqual(response.status, 202)
                service.wait()
                with urlopen(url + '/api/state') as response:
                    state = json.load(response)
                self.assertEqual(state['messages'][-1]['text'], 'Echo: Hello\nworld')
                self.assertFalse(state['busy'])
                body = json.dumps({'command': '/status'}).encode()
                request = Request(url + '/api/command', data=body, headers={'Origin': url, 'X-Chat-Token': server.token, 'Content-Type': 'application/json'})
                with urlopen(request) as response:
                    self.assertEqual(response.status, 202)
                self.assertTrue(any(m['role'] == 'system' and 'Task:' in m['text'] for m in service.state()['messages']))
            finally:
                server.shutdown()
                server.server_close()
                thread.join()
                service.wait()
