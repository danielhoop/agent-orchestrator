"""Regression checks for task selection, recovery and completion."""
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import agent_orchestrator as runner
from internal.orchestrator_tools import handle


class ReviewRegressionTests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'nt', 'Windows npm launcher layout')
    def test_windows_npm_launchers_resolve_local_and_global_packages(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for shim_dir, package_dir in (
                (root / 'node_modules' / '.bin', root / 'node_modules'),
                (root / 'global', root / 'global' / 'node_modules'),
            ):
                shim_dir.mkdir(parents=True, exist_ok=True)
                script = package_dir / '@openai' / 'codex' / 'bin' / 'codex.js'
                script.parent.mkdir(parents=True, exist_ok=True)
                script.write_text('// launcher', encoding='utf-8')
                shim = shim_dir / 'codex.cmd'
                shim.write_text('', encoding='utf-8')
                with self.subTest(shim=shim), patch.object(runner.shutil, 'which', side_effect=lambda command: str(shim) if command == 'codex' else 'node.exe'):
                    self.assertEqual(runner.executable_command('codex'), ['node.exe', str(script)])

    def test_queue_selection_honors_partial_and_dependencies(self):
        entries = [
            {'id': '1', 'status': 'partial'},
            {'id': '2', 'status': 'not_started', 'depends': ['1']},
            {'id': '3', 'status': 'not_started'},
        ]
        args = SimpleNamespace(skip_partial=True, allow_partial_dependencies=False)
        self.assertEqual([e['id'] for e in runner.eligible_tasks(entries, args, {'schedule': 'dependencies'})], ['3'])
        args.allow_partial_dependencies = True
        self.assertEqual([e['id'] for e in runner.eligible_tasks(entries, args, {'schedule': 'dependencies'})], ['2', '3'])

    def test_insert_feedback_title_and_recover_prepared_insertion(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            (tasks / '001-existing.md').write_text('Task', encoding='utf-8')
            config = {'task_dir': str(tasks), 'orch_history_dir': str(root / 'history'), 'task_group_sessions': [['001']]}
            context = {'config': config, 'history': str(root)}
            arguments = {'request_id': 'feedback', 'title': 'Feedback', 'instructions': 'Review', 'before_task': '001'}
            result = handle(context, 'insert_task', arguments)
            self.assertIn(result['task'], [entry['id'] for entry in runner.inventory(tasks, root / 'history')[1]])
            journal = next((root / 'history' / runner.directory_hash(tasks) / 'insertions').glob('*.json'))
            operation = json.loads(journal.read_text(encoding='utf-8'))
            operation['status'] = 'prepared'
            runner.save(journal, operation)
            args = SimpleNamespace(resolved_config=config, max_tasks=None, status=True)
            with patch('builtins.print'):
                runner.execute(args)
            self.assertEqual(json.loads(journal.read_text(encoding='utf-8'))['status'], 'completed')

    def test_insertion_recovers_after_file_publication_before_inventory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            (tasks / '001-existing.md').write_text('Task', encoding='utf-8')
            config = {'task_dir': str(tasks), 'orch_history_dir': str(root / 'history'), 'task_group_sessions': [['001']]}
            arguments = {'request_id': 'interrupted', 'title': 'Prerequisite', 'instructions': 'Work', 'before_task': '001'}
            context = {'config': config, 'history': str(root)}
            with patch('internal.orchestrator_tools.save_inventory', side_effect=OSError('interrupted')):
                with self.assertRaises(OSError):
                    handle(context, 'insert_task', arguments)
            self.assertTrue((tasks / '002-prerequisite.md').exists())
            args = SimpleNamespace(resolved_config=config, max_tasks=None, status=True)
            with patch('builtins.print'):
                runner.execute(args)
            entries = runner.inventory(tasks, root / 'history')[1]
            self.assertEqual([entry['id'] for entry in entries], ['002', '001'])
            journal = next((root / 'history' / runner.directory_hash(tasks) / 'insertions').glob('*.json'))
            self.assertEqual(json.loads(journal.read_text(encoding='utf-8'))['status'], 'completed')

    def test_shared_completion_record_serializes_updates(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folders = [root / str(i) for i in range(8)]
            for folder in folders:
                folder.mkdir()
            record = root / 'completed.json'
            threads = [threading.Thread(target=runner.record_completion, args=(record, folder, '001-task.md')) for folder in folders]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(len(runner.completion_data(record)['task_directories']), len(folders))

    def test_separate_processes_update_shared_completion(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folders = [root / str(i) for i in range(4)]
            for folder in folders:
                folder.mkdir()
            record = root / 'completed.json'
            code = ('import sys; from pathlib import Path; '
                    'from agent_orchestrator import record_completion; '
                    "record_completion(Path(sys.argv[1]), Path(sys.argv[2]), '001-task.md')")
            processes = [subprocess.Popen([sys.executable, '-B', '-c', code, str(record), str(folder)],
                                          cwd=runner.ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                         for folder in folders]
            for process in processes:
                stdout, stderr = process.communicate(timeout=30)
                self.assertEqual(process.returncode, 0, stdout + stderr)
            for folder in folders:
                self.assertEqual(runner.completed_names(record, folder), {'001-task.md'})

    def test_interrupted_delivery_requires_matching_session(self):
        with tempfile.TemporaryDirectory() as directory:
            history = Path(directory)
            runner.save(history / '0001-attempt.json', {'phase': 'implement', 'role': 'worker', 'status': 'started'})
            with self.assertRaisesRegex(RuntimeError, 'matching saved session'):
                runner.recover_attempt(history, 0, 'implement', 'worker', {'roles': {}})

    def test_attempt_recovery_uses_saved_result_and_retry_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            history = Path(directory)
            runner.save(history / '0001-attempt.json', {'phase': 'implement', 'role': 'worker', 'status': 'completed', 'response': 'bad'})
            runner.save(history / '0002-attempt.json', {'phase': 'implement', 'role': 'worker', 'status': 'completed', 'kind': 'format_retry', 'response': 'PASS\nDone'})
            _, response, retry_used = runner.recover_attempt(history, 0, 'implement', 'worker', {'roles': {}})
            self.assertEqual(response, 'PASS\nDone')
            self.assertTrue(retry_used)

    def test_saved_delivery_result_is_not_applied_twice(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            task = tasks / '001-work.md'
            task.write_text('Task', encoding='utf-8')
            config = {'auto_commit': False, 'tasks_per_session': 5, 'initial_rework_by': 'worker',
                      'max_worker_loops': 1, 'max_reviewer_loops': 1,
                      'roles': {role: {} for role in (*runner.ROLES, 'coordinator')}}
            history_root = root / 'history'
            base = history_root / runner.directory_hash(tasks)
            message = {'id': '123', 'role': 'worker', 'text': 'Keep this', 'status': 'delivering'}
            runner.save(base / 'console.json', {'messages': [message], 'audit': [], 'pause': False})
            runner.save(base / task.stem / 'state.json', {
                'phase': 'implement', 'in_progress': True, 'attempt_after': 0,
                'worker_loops': 0, 'reviewer_loops': 0, 'feedback': '', 'config': config,
                'delivery': {'ids': ['123'], 'messages': [message], 'attempt_after': 0, 'result': ['PASS', 'Applied']},
                'agent_result': ['PASS', 'Applied'],
            })
            control = runner.ConsoleControl(base / 'console.json')
            args = SimpleNamespace(codex='codex', resume_task='001', _console_control=control)
            roles = []
            def invoke(command, role, *args, **kwargs):
                roles.append(role)
                return 'PASS', 'Reviewed'
            with patch.object(runner, 'executable_command', return_value=[]), patch.object(runner, 'invoke', side_effect=invoke), patch('builtins.print'):
                runner.execute_task(args, config, task, history_root)
            self.assertEqual(roles, ['working_reviewer', 'independent_reviewer'])
            self.assertEqual(control.data['messages'][0]['status'], 'delivered')

    def test_switch_clears_the_source_role(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            for number in ('001', '002'):
                (tasks / f'{number}-work.md').write_text('Task', encoding='utf-8')
            config = {'task_dir': str(tasks), 'orch_history_dir': str(root / 'history')}
            args = SimpleNamespace(resolved_config=config, resume_task='001', requested_role='coordinator', max_tasks=1, status=False)
            roles = []
            def execute_task(args, config, task, history):
                roles.append((task.name, args.requested_role))
                state = history / runner.directory_hash(task.parent) / task.stem / 'state.json'
                if task.name.startswith('001'):
                    runner.save(state, {'phase': 'stopped', 'requested_resume': '002'})
                    raise runner.TaskSwitch('002')
                runner.save(state, {'phase': 'done'})
            with patch.object(runner, 'execute_task', side_effect=execute_task), patch('builtins.print'):
                runner.execute(args)
            self.assertEqual(roles, [('001-work.md', 'coordinator'), ('002-work.md', None)])

    def test_new_stop_clears_old_switch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            task = tasks / '001-work.md'
            task.write_text('Task', encoding='utf-8')
            config = {'auto_commit': False, 'tasks_per_session': 5, 'initial_rework_by': 'worker',
                      'max_worker_loops': 1, 'max_reviewer_loops': 1, 'roles': {role: {} for role in (*runner.ROLES, 'coordinator')}}
            state = root / 'history' / runner.directory_hash(tasks) / task.stem / 'state.json'
            runner.save(state, {'phase': 'stopped', 'stopped_phase': 'coordinator', 'requested_resume': '002',
                                'feedback': '', 'worker_loops': 0, 'reviewer_loops': 0, 'config': config})
            args = SimpleNamespace(codex='codex', resume_task='001')
            with patch.object(runner, 'executable_command', return_value=[]), patch.object(runner, 'invoke', return_value=('STOP', 'stop')), patch('builtins.print'):
                with self.assertRaisesRegex(RuntimeError, 'Workflow stopped'):
                    runner.execute_task(args, config, task, root / 'history')
            self.assertNotIn('requested_resume', json.loads(state.read_text(encoding='utf-8')))

    def test_console_task_limit_includes_selected_task(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            (tasks / '001-work.md').write_text('Task', encoding='utf-8')
            config = {'task_dir': str(tasks), 'orch_history_dir': str(root / 'history')}
            args = SimpleNamespace(max_tasks=1)
            calls = []
            with patch.object(runner.sys, 'stdin', io.StringIO('/start worker 001\n')), patch.object(runner, 'execute', side_effect=lambda a: calls.append(a.resume_task)), patch('builtins.print'):
                runner.interactive_console(args, config)
            self.assertEqual(calls, ['001'])

    def test_console_start_selects_next_eligible_task(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            for number in ('001', '002', '003'):
                (tasks / f'{number}-work.md').write_text('Task', encoding='utf-8')
            history = root / 'history'
            base, entries = runner.inventory(tasks, history)
            entries[0].update(status='partial', remaining='Finish this')
            entries[1]['depends'] = ['001']
            runner.save_inventory(base, tasks, entries)
            config = {'task_dir': str(tasks), 'orch_history_dir': str(history), 'schedule': 'dependencies'}
            args = SimpleNamespace(max_tasks=1, skip_partial=True)
            calls = []
            with patch.object(runner.sys, 'stdin', io.StringIO('/start worker\n')), patch.object(runner, 'execute', side_effect=lambda a: calls.append(a.resume_task)), patch('builtins.print'):
                runner.interactive_console(args, config)
            self.assertEqual(calls, ['003'])

    def test_console_limit_stops_after_selected_task_in_real_workflow(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            for number in ('001', '002'):
                (tasks / f'{number}-work.md').write_text('Task', encoding='utf-8')
            config = {'task_dir': str(tasks), 'orch_history_dir': str(root / 'history'),
                      'auto_commit': False, 'tasks_per_session': 5, 'initial_rework_by': 'worker',
                      'max_worker_loops': 1, 'max_reviewer_loops': 1,
                      'roles': {role: {} for role in (*runner.ROLES, 'coordinator')}}
            args = SimpleNamespace(resolved_config=config, max_tasks=1, codex='codex')
            calls = []
            def invoke(command, role, prompt, config, registry, registry_path, history, *args, **kwargs):
                calls.append((history.name, role))
                return 'PASS', 'Done'
            with patch.object(runner.sys, 'stdin', io.StringIO('/start worker 001\n')), patch.object(runner, 'executable_command', return_value=[]), patch.object(runner, 'invoke', side_effect=invoke), patch('builtins.print'):
                runner.interactive_console(args, config)
            self.assertEqual(calls, [('001-work', 'worker'), ('001-work', 'working_reviewer'), ('001-work', 'independent_reviewer')])
            self.assertEqual([entry['status'] for entry in runner.inventory(tasks, root / 'history')[1]], ['finished', 'not_started'])

    def test_upgrade_downgrade_worker_fix_does_not_consume_review_limits(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            task = tasks / '001-work.md'
            task.write_text('Task', encoding='utf-8')
            history_root = root / 'history'
            config = {'project_dir': str(root), 'task_dir': str(tasks), 'orch_history_dir': str(history_root),
                      'workflow_mode': 'implement_only', 'allow_temporary_elevation': True,
                      'auto_commit': False, 'tasks_per_session': 5, 'initial_rework_by': 'worker',
                      'max_worker_loops': 1, 'max_worker_handoffs': 1, 'max_reviewer_loops': 1,
                      'roles': {role: {'model': 'test', 'reasoning_effort': 'medium'}
                                for role in (*runner.ROLES, 'coordinator')}}
            base = history_root / runner.directory_hash(tasks, history_root)
            history = base / task.stem
            runner.save(history / 'state.json', {
                'phase': 'coordinator', 'checkpoint_status': 'UPGRADE', 'checkpoint_origin': 'worker_fix',
                'checkpoint_detail': 'Retry the smoke test', 'worker_loops': 1, 'worker_continuations': 1,
                'worker_handoffs': 1, 'reviewer_loops': 0, 'feedback': '', 'in_progress': False,
                'implementation_complete': True, 'config': config,
            })
            control = runner.ConsoleControl(base / 'console.json')
            control.auto_commit = False
            args = SimpleNamespace(codex='codex', resume_task='001', requested_role=None,
                                   _console_control=control, schedule=None, allow_partial_dependencies=False)
            responses = iter([('UPGRADE_APPROVED', 'The operation is suitably narrow.'),
                              ('DOWNGRADE', 'Smoke test rerun completed.'),
                              ('PASS', 'Implementation and smoke test are complete.')])
            calls = []

            def invoke(command, role, prompt, call_config, registry, registry_path, call_history, phase, *args, **kwargs):
                calls.append((role, phase, call_config.get('codex_yolo', False)))
                return next(responses)

            with patch.object(runner, 'executable_command', return_value=[]), \
                    patch.object(runner, 'invoke', side_effect=invoke), patch('builtins.print'):
                runner.execute_task(args, config, task, history_root)

            final_state = json.loads((history / 'state.json').read_text(encoding='utf-8'))
            self.assertEqual(calls, [('coordinator', 'coordinator', False),
                                     ('worker', 'worker_fix', True), ('worker', 'worker_fix', False)])
            self.assertEqual(final_state['phase'], 'deferred')
            self.assertEqual(final_state['worker_loops'], 1)
            self.assertEqual(final_state['worker_continuations'], 1)
            self.assertEqual(final_state['worker_handoffs'], 1)

    def test_disabled_elevation_auto_declines_and_pauses_at_requesting_phase(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            task = tasks / '001-work.md'
            task.write_text('Task', encoding='utf-8')
            history_root = root / 'history'
            config = {'project_dir': str(root), 'task_dir': str(tasks), 'orch_history_dir': str(history_root),
                      'workflow_mode': 'implement_only', 'allow_temporary_elevation': False,
                      'auto_commit': False, 'tasks_per_session': 5, 'initial_rework_by': 'worker',
                      'max_worker_loops': 1, 'max_worker_handoffs': 1, 'max_reviewer_loops': 1,
                      'roles': {role: {'model': 'test', 'reasoning_effort': 'medium'}
                                for role in (*runner.ROLES, 'coordinator')}}
            base = history_root / runner.directory_hash(tasks, history_root)
            history = base / task.stem
            runner.save(history / 'state.json', {
                'phase': 'worker_fix', 'worker_loops': 1, 'worker_continuations': 1, 'worker_handoffs': 1,
                'reviewer_loops': 0, 'feedback': '', 'in_progress': False,
                'implementation_complete': True, 'config': config,
            })
            control = runner.ConsoleControl(base / 'console.json')
            control.auto_commit = False
            args = SimpleNamespace(codex='codex', resume_task='001', requested_role=None,
                                   _console_control=control, schedule=None, allow_partial_dependencies=False)
            calls = []

            def invoke(command, role, prompt, call_config, registry, registry_path, call_history, phase, *args, **kwargs):
                calls.append((role, phase, call_config.get('codex_yolo', False)))
                return 'UPGRADE', 'Retry the blocked smoke test.'

            with patch.object(runner, 'executable_command', return_value=[]), \
                    patch.object(runner, 'invoke', side_effect=invoke), patch.object(runner, 'emit_workflow_event') as event, \
                    patch('builtins.print'):
                runner.execute_task(args, config, task, history_root)

            final_state = json.loads((history / 'state.json').read_text(encoding='utf-8'))
            self.assertEqual(calls, [('worker', 'worker_fix', False)])
            self.assertEqual(final_state['phase'], 'stopped')
            self.assertEqual(final_state['stopped_phase'], 'worker_fix')
            self.assertEqual(final_state['stop_reason'], 'elevation_disabled')
            self.assertEqual(final_state['worker_loops'], 1)
            self.assertEqual(final_state['worker_continuations'], 1)
            self.assertIn('Config → Execution', final_state['feedback'])
            self.assertIn('`/resume`', final_state['feedback'])
            event.assert_any_call('system', runner.ELEVATION_DISABLED_MESSAGE)

            control.queue_message('worker', 'Try the smoke test through the local adapter path.', '001')
            resume_calls = []

            def resume_invoke(command, role, prompt, call_config, registry, registry_path, call_history, phase, *args, **kwargs):
                resume_calls.append((role, phase, call_config.get('codex_yolo', False), prompt))
                return 'PASS', 'The alternate smoke-test path passed.'

            with patch.object(runner, 'executable_command', return_value=[]), \
                    patch.object(runner, 'invoke', side_effect=resume_invoke), patch('builtins.print'):
                runner.execute_task(args, config, task, history_root)

            resumed_state = json.loads((history / 'state.json').read_text(encoding='utf-8'))
            self.assertEqual(len(resume_calls), 1)
            self.assertEqual(resume_calls[0][:3], ('worker', 'worker_fix', False))
            self.assertIn('Try the smoke test through the local adapter path.', resume_calls[0][3])
            self.assertEqual(resumed_state['phase'], 'deferred')
            self.assertEqual(resumed_state['worker_loops'], 1)
            self.assertEqual(resumed_state['worker_continuations'], 1)

    def test_error_during_completion_releases_console_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            task = tasks / '001-work.md'
            task.write_text('Task', encoding='utf-8')
            config = {'auto_commit': False, 'tasks_per_session': 5, 'initial_rework_by': 'worker',
                      'max_worker_loops': 1, 'max_reviewer_loops': 1, 'roles': {role: {} for role in (*runner.ROLES, 'coordinator')}}
            control = runner.ConsoleControl(root / 'console.json')
            args = SimpleNamespace(codex='codex', resume_task=None, _console_control=control)
            with patch.object(runner, 'executable_command', return_value=[]), patch.object(runner, 'invoke', return_value=('PASS', 'ok')), patch.object(runner, 'record_completion', side_effect=OSError('disk full')), patch('builtins.print'):
                with self.assertRaises(OSError):
                    runner.execute_task(args, config, task, root / 'history')
            acquired = []
            def check():
                result = control.lock.acquire(timeout=1)
                acquired.append(result)
                if result:
                    control.lock.release()
            thread = threading.Thread(target=check)
            thread.start()
            thread.join()
            self.assertEqual(acquired, [True])


if __name__ == '__main__':
    unittest.main()
