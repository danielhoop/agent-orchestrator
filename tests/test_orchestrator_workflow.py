"""Focused recovery and completion checks, without model calls."""
from io import StringIO
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch, MagicMock

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'internal'))
import agent_orchestrator as runner


class WorkflowTests(unittest.TestCase):
    def test_missing_rollout_replaces_workflow_role_session(self):
        for role, phase in [('worker', 'implement'), ('working_reviewer', 'working_review'),
                            ('independent_reviewer', 'independent_review'), ('decision_maker', 'make_decision')]:
            with self.subTest(role=role), tempfile.TemporaryDirectory() as directory:
                history = Path(directory)
                config = runner.configuration(runner.ROOT / 'agent_orch_config.json')
                registry = {'roles': {role: {'id': 'old', 'tasks': 0}}}
                calls = []
                def call(*args, **kwargs):
                    calls.append((args[2], dict(args[4]['roles'])))
                    if len(calls) == 1:
                        runner.save(history / '0001-attempt.json', {'status': 'failed', 'role': role,
                                    'phase': phase, 'session_id': 'old'})
                        (history / '0001-stderr.txt').write_text('thread/resume: no rollout found for thread id old', encoding='utf-8')
                        raise runner.CallFailed('missing rollout')
                    return 'PASS\nCompleted.'
                with patch.object(runner, 'call', side_effect=call), patch.object(runner, 'emit_workflow_event') as event:
                    self.assertEqual(runner.invoke([], role, 'Task instructions', config, registry,
                                                  history / 'sessions.json', history, phase), ('PASS', 'Completed.'))
                event.assert_called_once()
                self.assertEqual(event.call_args.args[0], 'system')
                self.assertIn('new session', event.call_args.args[1])
                self.assertEqual(calls[1][1], {})
                self.assertIn(str(history), calls[1][0])
                self.assertEqual(registry['replacements'][0]['old_session_id'], 'old')

    def test_interrupted_attempt_with_mismatched_session_recovers_without_reusing_session(self):
        with tempfile.TemporaryDirectory() as directory:
            history = Path(directory)
            attempt = {'phase': 'implement', 'role': 'worker', 'status': 'started', 'session_id': 'original'}
            runner.save(history / '0001-attempt.json', attempt)
            registry = {'roles': {'worker': {'id': 'different', 'tasks': 0}}}
            path = history / 'sessions.json'
            with patch.object(runner, 'emit_workflow_event') as event:
                result, previous, _ = runner.recover_attempt(history, 0, 'implement', 'worker', registry, path)
            event.assert_called_once()
            self.assertEqual(event.call_args.args[0], 'system')
            self.assertEqual(result, attempt)
            self.assertIsNone(previous)
            self.assertNotIn('worker', registry['roles'])
            self.assertEqual(json.loads(path.read_text())['replacements'][0]['attempt_session_id'], 'original')

    def test_independent_reviewer_sandbox_global_and_project_precedence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            global_config = root / 'agent_orchestrator_global_config.json'
            project_config = root / 'project.json'
            template = runner.configuration(Path(__file__).resolve().parent.parent / 'agent_orch_config.json')
            template.pop('independent_reviewer_sandbox', None)
            project_config.write_text(json.dumps(template), encoding='utf-8')
            with patch.object(runner, 'ROOT', root):
                self.assertEqual(runner.reviewer_sandbox(runner.configuration(project_config)), 'workspace-write')
                global_config.write_text(json.dumps({'independent_reviewer_sandbox': 'read-only'}), encoding='utf-8')
                self.assertEqual(runner.reviewer_sandbox(runner.configuration(project_config)), 'read-only')
                template['independent_reviewer_sandbox'] = 'workspace-write'
                project_config.write_text(json.dumps(template), encoding='utf-8')
                self.assertEqual(runner.reviewer_sandbox(runner.configuration(project_config)), 'workspace-write')
                template['independent_reviewer_sandbox'] = 'invalid'
                project_config.write_text(json.dumps(template), encoding='utf-8')
                with self.assertRaisesRegex(ValueError, 'independent_reviewer_sandbox'):
                    runner.configuration(project_config)

    def test_independent_reviewer_sandbox_applies_to_new_and_resumed_calls(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            process = MagicMock()
            process.stdout = StringIO()
            process.wait.return_value = process.poll.return_value = 1
            process.pid = 123
            for mode in ('read-only', 'workspace-write'):
                for resumed in (False, True):
                    with self.subTest(mode=mode, resumed=resumed):
                        process.stdout = StringIO()
                        settings = {'model': 'test', 'reasoning_effort': 'medium',
                                    'project_dir': str(root), 'independent_reviewer_sandbox': mode}
                        registry = {'roles': {'independent_reviewer': {'id': 'session'}} if resumed else {}}
                        with patch.object(runner.subprocess, 'Popen', return_value=process) as launch:
                            with self.assertRaises(runner.CallFailed):
                                runner.call(['codex'], 'independent_reviewer', 'Review', settings,
                                            registry, root / 'registry.json', root / (mode + str(resumed)), 'independent_review')
                        argv = launch.call_args.args[0]
                        if resumed:
                            self.assertIn('sandbox_mode=' + json.dumps(mode), argv)
                        else:
                            self.assertEqual(argv[argv.index('--sandbox') + 1], mode)

    def test_coordinator_sandbox_writable_for_new_and_resumed_sessions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            process = MagicMock()
            process.wait.return_value = process.poll.return_value = 1
            process.pid = 123
            for resumed in (False, True):
                with self.subTest(resumed=resumed):
                    process.stdout = StringIO()
                    settings = {'model': 'test', 'reasoning_effort': 'medium',
                                'project_dir': str(root), 'task_dir': str(root / 'tasks'),
                                'orch_history_dir': str(root / 'history')}
                    registry = {'roles': {'coordinator': {'id': 'session'}} if resumed else {}}
                    with patch.object(runner.subprocess, 'Popen', return_value=process) as launch:
                        with self.assertRaises(runner.CallFailed):
                            runner.call(['codex'], 'coordinator', 'test', settings, registry,
                                        root / 'registry.json', root / ('call' + str(resumed)), 'coordinator')
                    argv = launch.call_args.args[0]
                    if resumed:
                        self.assertIn('sandbox_mode="workspace-write"', argv)
                    else:
                        self.assertEqual(argv[argv.index('--sandbox') + 1], 'workspace-write')
                    expected_roots = [str((root / 'tasks').resolve()), str((root / 'history').resolve())]
                    self.assertIn('sandbox_workspace_write.writable_roots=' + json.dumps(expected_roots), argv)

    def test_chat_call_displays_role_heading(self):
        import io
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            process = MagicMock()
            process.stdout = StringIO()
            process.wait.return_value = process.poll.return_value = 1
            process.pid = 123
            output = io.StringIO()
            settings = {'model': 'test', 'reasoning_effort': 'medium', 'project_dir': str(root)}
            with (patch.object(runner.subprocess, 'Popen', return_value=process),
                  patch.object(runner.sys, 'stdout', output), self.assertRaises(runner.CallFailed)):
                runner.call(['codex'], 'coordinator', 'hello', settings, {'roles': {}},
                            root / 'registry.json', root / 'history', 'chat', 'chat')
            self.assertIn('Coordinator\n-----------', output.getvalue())
            self.assertNotIn('Starting agent call', output.getvalue())

    def test_agent_message_events_are_forwarded_as_they_arrive(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            process = MagicMock()
            process.stdout = StringIO(''.join([json.dumps({'type': 'thread.started', 'thread_id': 'session'}) + '\n',
                                   json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'First'}}) + '\n',
                                   json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'Second'}}) + '\n']))
            process.wait.return_value = process.poll.return_value = 0
            process.pid = 123
            seen = []
            settings = {'model': 'test', 'reasoning_effort': 'medium', 'project_dir': str(root)}
            with patch.object(runner.subprocess, 'Popen', return_value=process), patch('builtins.print'):
                runner.call(['codex'], 'worker', 'hello', settings, {'roles': {}}, root / 'registry.json',
                            root / 'history', 'implement', on_message=seen.append)
            self.assertEqual(seen, ['First', 'Second'])

    def test_directory_hash_normalizes_path_separators(self):
        self.assertEqual(runner.directory_hash(r'C:\projects\tasks'),
                         runner.directory_hash('C:/projects/tasks'))

    def test_portable_platform_commands_and_config_are_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'tasks').mkdir()
            path = root / 'agent_orchestrator_config.json'
            template = runner.configuration(Path(__file__).resolve().parent.parent / 'agent_orch_config.json')
            template.update(portable_config=True, project_dir=str(root), task_dir='tasks',
                            orch_history_dir='history', tool_commands={'git': ['git']},
                            tool_commands_by_platform={'windows': {'python': ['./.venv/Scripts/python.exe', '-B']},
                                                       'wsl': {'python': ['./.venv-linux/bin/python', '-B']}})
            runner.save(path, template)
            original = path.read_bytes()
            for platform, expected in (('windows', './.venv/Scripts/python.exe'), ('wsl', './.venv-linux/bin/python')):
                args = SimpleNamespace(config=str(path), project_dir=str(root), orchestrator_root=str(root), task_dir=None, orch_history_dir=None,
                                       completed_file=None, max_tasks=None, status=True, resume_task=None)
                with self.subTest(platform=platform), patch.object(runner, 'host_platform', return_value=platform):
                    config = runner.resolve_config(args)
                    self.assertEqual(config['tool_commands']['python'][0], expected)
                    self.assertEqual(config['tool_commands']['git'], ['git'])
                    args.resolved_config = config
                    with patch('builtins.print'):
                        runner.execute(args)
                    self.assertEqual(path.read_bytes(), original)

    def test_rejects_invalid_platform_commands(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'config.json'
            config = runner.configuration(Path(__file__).resolve().parent.parent / 'agent_orch_config.json')
            config['tool_commands_by_platform'] = {'windows': {'python': []}}
            runner.save(path, config)
            with self.assertRaisesRegex(ValueError, 'tool_commands_by_platform'):
                runner.configuration(path)

    def test_default_completion_path_is_saved_and_reused(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / '.agent_orch' / 'agent_orch_tasks'
            tasks.mkdir(parents=True)
            path = root / 'agent_orchestrator_config.json'
            template = runner.configuration(Path(__file__).resolve().parent.parent / 'agent_orch_config.json')
            runner.save(path, template)
            args = SimpleNamespace(config=str(path), project_dir=str(root), task_dir=None,
                                   orch_history_dir=None, completed_file=None, max_tasks=None,
                                   status=True, resume_task=None)
            args.resolved_config = runner.resolve_config(args)
            with patch('builtins.print'):
                runner.execute(args)
            saved = json.loads(path.read_text(encoding='utf-8'))
            expected = str(tasks / '_completed.md')
            self.assertEqual(saved['completed_file'], 'agent_orch_tasks/_completed.md')
            args.project_dir = str(root)
            self.assertEqual(runner.resolve_config(args)['completed_file'], expected)

    def test_completion_record_imports_legacy_and_preserves_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first, second = root / 'first', root / 'second'
            first.mkdir()
            second.mkdir()
            (first / '_completed.md').write_text('001-task.md\n', encoding='utf-8')
            target = root / 'custom.json'
            runner.record_completion(target, first, '002-task.md')
            runner.record_completion(target, second, '003-task.md')
            self.assertEqual(runner.completed_names(target, first), {'001-task.md', '002-task.md'})
            self.assertEqual(runner.completed_names(target, second), {'003-task.md'})

    def test_moved_project_recovers_interrupted_result_with_relative_history_key(self):
        import shutil
        with tempfile.TemporaryDirectory() as directory:
            original = Path(directory) / 'original'
            original.mkdir()
            args = SimpleNamespace(action='web', status=False, config=None, project_dir=str(original),
                                   task_dir=None, orch_history_dir=None, completed_file=None, codex='codex')
            config = runner.resolve_config(args)
            tasks = Path(config['task_dir'])
            task = tasks / '001-work.md'
            task.write_text('# Work', encoding='utf-8')
            config.update(workflow_mode='review_only', independent_reviewer_enabled=False)
            snapshot = runner.portable_config(config)
            snapshot['_relative_paths'] = True
            base = Path(config['orch_history_dir']) / runner.directory_hash(tasks, config['orch_history_dir'])
            state = {'phase': 'working_review', 'in_progress': True, 'active_workflow_mode': 'review_only',
                     'active_final_review_phase': 'working_review', 'config': snapshot,
                     'agent_result': ['PASS', 'Saved review result'], 'feedback': 'Earlier work',
                     'worker_loops': 0, 'reviewer_loops': 0, 'implementation_complete': True}
            runner.save(base / task.stem / 'state.json', state)
            relocated = Path(directory) / 'moved'
            shutil.copytree(original, relocated)
            args.project_dir = str(relocated)
            moved = runner.resolve_config(args)
            moved.update(workflow_mode='review_only', independent_reviewer_enabled=False)
            moved_tasks = Path(moved['task_dir'])
            self.assertEqual(runner.directory_hash(tasks, config['orch_history_dir']),
                             runner.directory_hash(moved_tasks, moved['orch_history_dir']))
            args.resume_task = '001'
            with (patch.object(runner, 'executable_command', return_value=[]),
                  patch.object(runner, 'invoke') as invoke, patch('builtins.print')):
                runner.execute_task(args, moved, moved_tasks / task.name, Path(moved['orch_history_dir']))
            invoke.assert_not_called()
            entry = runner.inventory(moved_tasks, Path(moved['orch_history_dir']))[1][0]
            self.assertEqual(entry['status'], 'tests_pending')
            self.assertFalse(entry['review_pending'])

    def test_directory_defaults_and_history_lookup(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            (project / '.agent_orch' / 'agent_orch_tasks').mkdir(parents=True)
            args = SimpleNamespace(config='unused', project_dir=str(project), task_dir=None, orch_history_dir=None)
            with patch.object(runner, 'configuration', return_value={}):
                config = runner.resolve_config(args)
            self.assertEqual(config['task_dir'], str(project / '.agent_orch' / 'agent_orch_tasks'))
            self.assertEqual(config['orch_history_dir'], str(project / '.agent_orch' / '.agent_orch_history'))
            self.assertEqual(config['completed_file'], str(project / '.agent_orch' / 'agent_orch_tasks' / '_completed.md'))
            self.assertEqual(args.config_path, (project / '.agent_orch' / 'unused').resolve())
            self.assertEqual(config['project_dir'], str(project))

    def test_agent_launch_uses_project_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            process = MagicMock()
            process.stdout = StringIO()
            process.wait.return_value = 0
            process.poll.return_value = 0
            process.pid = 123
            settings = {'model': 'test', 'reasoning_effort': 'medium', 'project_dir': str(project)}
            with patch.object(runner.subprocess, 'Popen', return_value=process) as launch:
                runner.call(['codex'], 'worker', 'prompt', settings, {'roles': {'worker': {'id': 'session'}}}, project / 'sessions.json', project / 'history', 'implement')
            self.assertEqual(launch.call_args.kwargs['cwd'], str(project))

    def test_all_roles_receive_configured_tool_commands_on_agent_calls(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            process = MagicMock()
            process.wait.return_value = process.poll.return_value = 0
            process.pid = 123
            commands = {'python': ['./.venv-linux/bin/python', '-B'], 'java': ['/opt/jdk/bin/java']}
            settings = {'model': 'test', 'reasoning_effort': 'medium', 'project_dir': str(project),
                        'tool_commands': commands}
            for role in (*runner.ROLES, 'coordinator'):
                with self.subTest(role=role), patch.object(runner.subprocess, 'Popen', return_value=process):
                    process.stdout = StringIO()
                    history = project / role
                    runner.call(['codex'], role, 'Run checks', settings, {'roles': {role: {'id': 'session'}}},
                                project / 'sessions.json', history, 'phase', 'format_retry')
                    prompt = (history / '0001-request.md').read_text(encoding='utf-8')
                    self.assertIn(json.dumps(commands, indent=2), prompt)

    def test_reviewers_receive_the_configured_virtualenv_interpreter(self):
        project = Path.cwd()
        interpreter = project / '.venv-linux' / 'bin' / 'python'
        roles = ('worker', 'working_reviewer', 'independent_reviewer')
        config = {'project_dir': str(project), 'review_python': '.venv-linux/bin/python',
                  'roles': {role: {} for role in roles}}
        for role in roles:
            with self.subTest(role=role), patch.object(runner, 'call', return_value='PASS\nVerified') as call:
                runner.invoke([], role, 'Review task', config, {}, None, project, 'phase')
                prompt = call.call_args.args[2]
                if role == 'worker':
                    self.assertNotIn(str(interpreter), prompt)
                else:
                    self.assertIn(f'`{interpreter}`', prompt)

    def test_task_switch_runs_target_and_preserves_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            for number in ('001', '002'):
                (tasks / f'{number}-task.md').write_text('# Task', encoding='utf-8')
            config = {'task_dir': str(tasks), 'orch_history_dir': str(root / 'history'), 'task_group_sessions': []}
            args = SimpleNamespace(config='unused', max_tasks=1, status=False, resume_task=None)
            visited = []
            def execute_task(args, config, task, history_root):
                visited.append(task.name)
                base, _ = runner.inventory(tasks, history_root)
                if task.name.startswith('001'):
                    runner.save(base / task.stem / 'state.json', {'phase': 'stopped', 'requested_resume': '002'})
                    raise runner.TaskSwitch('002')
                runner.save(base / task.stem / 'state.json', {'phase': 'done'})
            with patch.object(runner, 'ROOT', root), patch.object(runner, 'configuration', return_value=config), patch.object(runner, 'execute_task', side_effect=execute_task):
                runner.execute(args)
                base, entries = runner.inventory(tasks, root / 'history')
            self.assertEqual(visited, ['001-task.md', '002-task.md'])
            self.assertEqual([entry['status'] for entry in entries], ['stopped', 'finished'])
            self.assertEqual(json.loads((base / '001-task/state.json').read_text())['switch_completed'], '002')

    def test_live_process_detection(self):
        import os
        self.assertTrue(runner.process_alive(os.getpid()))

    def test_coordinator_replacement_is_recorded(self):
        with tempfile.TemporaryDirectory() as directory:
            history = Path(directory)
            config = {'roles': {'coordinator': {'model': 'test', 'reasoning_effort': 'medium'}}}
            registry = {'roles': {'coordinator': {'id': 'old', 'tasks': 0}}}
            runner.save(history / 'state.json', {'attempt_after': 0})
            def call(*args):
                if registry['roles'].get('coordinator'):
                    raise runner.CallFailed('simulated missing session')
                registry['roles']['coordinator'] = {'id': 'replacement', 'tasks': 0}
                runner.save(history / 'decision-0.json', {'action': 'STOP', 'reason': 'verified'})
                return 'Human prose is ignored'
            with patch.object(runner, 'call', side_effect=call):
                self.assertEqual(runner.invoke([], 'coordinator', 'prompt', config, registry, history / 'sessions.json', history, 'coordinator'), ('STOP', 'verified'))
            self.assertEqual(registry['replacements'][0]['old_session_id'], 'old')

    def test_workflow_reloads_project_prompts_for_the_next_phase(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            task = tasks / '001-check.md'
            task.write_text('# Check', encoding='utf-8')
            config = runner.configuration(runner.ROOT / 'agent_orch_config.json')
            config.update(auto_commit=False, project_dir=str(root), orchestrator_root=str(root), agent_prompts_file='agent_prompts.json')
            prompts = root / 'agent_prompts.json'
            runner.save(prompts, {'phases': {'implement': 'Worker override'}})
            calls = []

            def invoke(command, role, prompt, *args, **kwargs):
                calls.append((role, prompt))
                if role == 'worker':
                    runner.save(prompts, {'phases': {'working_review': 'Reviewer override'}})
                return 'PASS', 'Verified'

            args = SimpleNamespace(codex='codex', resume_task=None)
            with (patch.object(runner, 'executable_command', return_value=[]),
                  patch.object(runner, 'invoke', side_effect=invoke), patch('builtins.print')):
                runner.execute_task(args, config, task, root / 'history')
            self.assertIn('Worker override', calls[0][1])
            self.assertIn('Reviewer override', calls[1][1])
            self.assertIn('Start your final response with exactly PASS', calls[1][1])
    def test_independent_verification_gates_in_either_order(self):
        for first in ('review_only', 'tests_only'):
            with self.subTest(first=first), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                tasks = root / 'tasks'
                tasks.mkdir()
                for name in ('001-first.md', '002-second.md'):
                    (tasks / name).write_text('# Work', encoding='utf-8')
                history = root / 'history'
                config = runner.configuration(runner.ROOT / 'agent_orch_config.json')
                config.update(project_dir=str(root), task_dir=str(tasks), orch_history_dir=str(history),
                              schedule='dependencies', workflow_mode='implement_only')
                base, entries = runner.inventory(tasks, history)
                entries[1]['depends'] = ['001']
                runner.save_inventory(base, tasks, entries)
                calls = []
                def invoke(command, role, prompt, *args, **kwargs):
                    calls.append((role, prompt))
                    return 'PASS', 'Work for the current phase completed.'
                settings = SimpleNamespace(resolved_config=config, codex='codex',
                                           max_tasks=None, resume_task=None, status=False)
                with (patch.object(runner, 'executable_command', return_value=[]),
                      patch.object(runner, 'invoke', side_effect=invoke), patch('builtins.print')):
                    runner.execute(settings)
                    after_implementation = runner.inventory(tasks, history)[1]
                    self.assertEqual([role for role, prompt in calls], ['worker', 'worker'])
                    self.assertTrue(all(entry['review_pending'] and entry['tests_pending']
                                        for entry in after_implementation))
                    self.assertFalse((tasks / '_completed.md').exists())

                    calls.clear()
                    config['workflow_mode'] = first
                    runner.execute(settings)
                    after_first_gate = runner.inventory(tasks, history)[1]
                    outstanding = ('tests_pending' if first == 'review_only' else 'review_pending')
                    self.assertTrue(all(entry[outstanding] for entry in after_first_gate))
                    self.assertTrue(all(not entry['review_pending' if first == 'review_only' else 'tests_pending']
                                        for entry in after_first_gate))
                    self.assertTrue(calls)
                    self.assertTrue(all('Do not run tests' in prompt if first == 'review_only'
                                        else 'Workflow mode: Tests only.' in prompt for _, prompt in calls))
                    self.assertFalse((tasks / '_completed.md').exists())

                    config['workflow_mode'] = 'tests_only' if first == 'review_only' else 'review_only'
                    runner.execute(settings)
                    self.assertEqual([entry['status'] for entry in runner.inventory(tasks, history)[1]],
                                     ['finished', 'finished'])
                    self.assertCountEqual((tasks / '_completed.md').read_text(encoding='utf-8').splitlines(),
                                          ['001-first.md', '002-second.md'])

    def test_disabling_independent_reviewer_keeps_review_and_tests_gates(self):
        for mode in ('rigorous', 'review_only'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                tasks = root / 'tasks'
                tasks.mkdir()
                task = tasks / '001-check.md'
                task.write_text('# Check', encoding='utf-8')
                config = runner.configuration(runner.ROOT / 'agent_orch_config.json')
                config.update(project_dir=str(root), workflow_mode=mode, independent_reviewer_enabled=False,
                              initial_rework_by='working_reviewer')
                args = SimpleNamespace(codex='codex', resume_task=None)
                history = root / 'history'
                base = history / runner.directory_hash(tasks)
                state_path = base / task.stem / 'state.json'
                calls = []

                def invoke(command, role, prompt, *args, **kwargs):
                    calls.append((role, prompt))
                    return 'PASS', 'Checks passed.'

                with (patch.object(runner, 'executable_command', return_value=[]),
                      patch.object(runner, 'invoke', side_effect=invoke), patch('builtins.print')):
                    runner.execute_task(args, config, task, history)
                    self.assertEqual([role for role, _ in calls], ['worker', 'working_reviewer'])
                    self.assertTrue(json.loads(state_path.read_bytes())['review_complete'])
                    if mode == 'review_only':
                        entry = runner.inventory(tasks, history)[1][0]
                        self.assertTrue(entry['tests_pending'])
                        self.assertFalse((tasks / '_completed.md').exists())
                        config['workflow_mode'] = 'tests_only'
                        args.resume_task = '001'
                        calls.clear()
                        runner.execute_task(args, config, task, history)
                        self.assertEqual([role for role, _ in calls], ['working_reviewer'])
                        self.assertIn('Workflow mode: Tests only.', calls[0][1])
                        self.assertNotIn('Fix issues yourself', calls[0][1])
                    else:
                        self.assertIn('Report PASS only when both checks pass.', calls[1][1])
                self.assertEqual(json.loads(state_path.read_bytes())['phase'], 'done')
                self.assertTrue((tasks / '_completed.md').exists())

    def test_disabling_independent_reviewer_reroutes_a_stopped_independent_phase(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            task = tasks / '001-check.md'
            task.write_text('# Check', encoding='utf-8')
            history = root / 'history'
            config = runner.configuration(runner.ROOT / 'agent_orch_config.json')
            config.update(project_dir=str(root))
            state_path = history / runner.directory_hash(tasks) / task.stem / 'state.json'
            runner.save(state_path, {'phase': 'stopped', 'stopped_phase': 'independent_review', 'config': config,
                                     'feedback': 'Keep the old findings.', 'worker_loops': 0, 'reviewer_loops': 0})
            config['independent_reviewer_enabled'] = False
            args = SimpleNamespace(codex='codex', resume_task='001')
            with (patch.object(runner, 'executable_command', return_value=[]),
                  patch.object(runner, 'invoke', return_value=('PASS', 'Verified')) as invoke, patch('builtins.print')):
                runner.execute_task(args, config, task, history)
            invoke.assert_called_once()
            self.assertEqual(invoke.call_args.args[1], 'working_reviewer')
            self.assertIn('Keep the old findings.', invoke.call_args.args[2])
            self.assertEqual(json.loads(state_path.read_bytes())['phase'], 'done')

    def test_completion_commits_once(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            task = tasks / '001-check.md'
            task.write_text('# Check\n', encoding='utf-8')
            (root / '.gitignore').write_text('history/\n', encoding='utf-8')
            def git(*args):
                return subprocess.check_output(['git', *args], cwd=root, text=True).strip()
            git('init')
            git('config', 'user.name', 'Orchestrator Test')
            git('config', 'user.email', 'test@example.invalid')
            git('add', '.')
            git('commit', '-m', 'Fixture')
            config = {'auto_commit': True, 'task_group_sessions': [], 'tasks_per_session': 5, 'initial_rework_by': 'worker', 'max_worker_loops': 1, 'max_reviewer_loops': 1, 'roles': {role: {'model': 'test', 'reasoning_effort': 'medium'} for role in (*runner.ROLES, 'coordinator')}}
            args = SimpleNamespace(codex='codex', resume_task=None)
            with patch.object(runner, 'ROOT', root), patch.object(runner, 'executable_command', return_value=[]), patch.object(runner, 'invoke', return_value=('PASS', 'verified')):
                runner.execute_task(args, config, task, root / 'history')
                self.assertEqual(git('rev-list', '--count', 'HEAD'), '2')
                self.assertIn(task.name, (tasks / '_completed.md').read_text())
                with self.assertRaises(RuntimeError):
                    runner.execute_task(args, config, task, root / 'history')
                self.assertEqual(git('rev-list', '--count', 'HEAD'), '2')


if __name__ == '__main__':
    unittest.main()
