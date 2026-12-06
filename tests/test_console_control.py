"""Interactive command queue checks."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import agent_orchestrator as runner


class ConsoleTests(unittest.TestCase):
    def test_help_lists_commands_and_resume_instruction(self):
        with tempfile.TemporaryDirectory() as directory:
            control = runner.ConsoleControl(Path(directory) / 'console.json')
            with patch('builtins.print') as output:
                control.command('/help')
            help_text = output.call_args.args[0]
            for command in ('/message', '/messages', '/messagequeue', '/edit', '/delete', '/status', '/pause', '/stop', '/resetlimit', '/help'):
                self.assertIn(command, help_text)
            self.assertIn('resume TASK_NUMBER', help_text)

    def test_targeting_and_queue_audit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'console.json'
            control = runner.ConsoleControl(path)
            control.role = 'worker'
            with patch('builtins.print'):
                control.command('/message hello')
                control.command('/message reviewer review this')
                control.command('/message@independent_reviewer independently')
                control.command('/message @coordinator decide')
                first = control.data['messages'][0]
                control.command('/edit ' + first['id'] + ' revised')
                second = control.data['messages'][1]
                control.command('/delete ' + second['id'])
                first['status'] = 'delivering'
                control.command('/edit ' + first['id'] + ' forbidden')
                control.command('/delete ' + first['id'])
                control.command('/pause')
            data = json.loads(path.read_text(encoding='utf-8'))
            self.assertEqual([m['role'] for m in data['messages']], ['worker', 'working_reviewer', 'independent_reviewer', 'coordinator'])
            self.assertEqual(data['messages'][0]['text'], 'revised')
            self.assertEqual(data['messages'][0]['status'], 'delivering')
            self.assertEqual(data['messages'][1]['status'], 'deleted')
            self.assertEqual([a['action'] for a in data['audit']], ['edit', 'delete'])
            self.assertTrue(runner.ConsoleControl(path).data['pause'])

class WorkflowConsoleTests(unittest.TestCase):
    def test_completion_race_pause_and_resume(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            task = tasks / '001-check.md'
            task.write_text('# Check', encoding='utf-8')
            config = {'auto_commit': False, 'task_group_sessions': [], 'tasks_per_session': 5,
                      'initial_rework_by': 'worker', 'max_worker_loops': 1, 'max_reviewer_loops': 1,
                      'roles': {r: {'model': 'test', 'reasoning_effort': 'medium'} for r in (*runner.ROLES, 'coordinator')}}
            args = SimpleNamespace(codex='codex', resume_task=None)
            calls = []
            def invoke(command, role, prompt, *rest, **kwargs):
                calls.append((role, prompt))
                if len(calls) == 1:
                    args._console_control.command('/message near completion')
                    args._console_control.command('/message @reviewer later')
                    args._console_control.command('/stop')
                return 'PASS', 'result ' + str(len(calls))
            with patch.object(runner, 'executable_command', return_value=[]), patch.object(runner, 'invoke', side_effect=invoke), patch('builtins.print'):
                with self.assertRaises(runner.PauseRequested):
                    runner.execute_task(args, config, task, root / 'history')
                self.assertEqual([c[0] for c in calls], ['worker', 'worker'])
                self.assertIn('near completion', calls[1][1])
                self.assertEqual([m['status'] for m in args._console_control.data['messages']], ['delivered', 'queued'])
                args.resume_task = '001'
                runner.execute_task(args, config, task, root / 'history')
                self.assertEqual([c[0] for c in calls], ['worker', 'worker', 'working_reviewer', 'independent_reviewer'])
                self.assertIn('later', calls[2][1])
                self.assertEqual([m['status'] for m in args._console_control.data['messages']], ['delivered', 'delivered'])

    def test_interrupted_delivery_is_retried(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            task = tasks / '001-check.md'
            task.write_text('# Check', encoding='utf-8')
            config = {'auto_commit': False, 'task_group_sessions': [], 'tasks_per_session': 5,
                      'initial_rework_by': 'worker', 'max_worker_loops': 1, 'max_reviewer_loops': 1,
                      'roles': {r: {'model': 'test', 'reasoning_effort': 'medium'} for r in (*runner.ROLES, 'coordinator')}}
            args = SimpleNamespace(codex='codex', resume_task=None)
            calls = []
            def invoke(command, role, prompt, *rest, **kwargs):
                calls.append((role, prompt))
                if len(calls) == 1:
                    args._console_control.command('/message recover this')
                if len(calls) == 2:
                    raise RuntimeError('interrupted')
                return 'PASS', 'verified'
            with patch.object(runner, 'executable_command', return_value=[]), patch.object(runner, 'invoke', side_effect=invoke), patch('builtins.print'):
                with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                    runner.execute_task(args, config, task, root / 'history')
                self.assertEqual(args._console_control.data['messages'][0]['status'], 'delivering')
                args.resume_task = '001'
                runner.execute_task(args, config, task, root / 'history')
                self.assertIn('recover this', calls[2][1])
                self.assertEqual(args._console_control.data['messages'][0]['status'], 'delivered')

    def test_coordinator_followup_uses_fresh_recorded_decision(self):
        with tempfile.TemporaryDirectory() as directory:
            history = Path(directory)
            runner.save(history / 'state.json', {'attempt_after': 3})
            runner.save(history / 'decision-3.json', {'action': 'STOP', 'reason': 'old'})
            config = {'roles': {'coordinator': {'model': 'test', 'reasoning_effort': 'medium'}}}
            def call(command, role, prompt, settings, registry, registry_path, history, phase, *rest):
                context = json.loads(Path(settings['tool_context']).read_text(encoding='utf-8'))
                runner.save(Path(context['decision_path']), {'action': 'CONTINUE_WORKER', 'reason': 'new'})
                return 'human prose'
            with patch.object(runner, 'call', side_effect=call):
                result = runner.invoke([], 'coordinator', 'guidance', config, {'roles': {}}, history / 'sessions.json', history, 'coordinator', decision_suffix='-message-123')
            self.assertEqual(result, ('CONTINUE_WORKER', 'new'))
            self.assertEqual(json.loads((history / 'decision-3.json').read_text())['action'], 'STOP')


class InteractiveEntryTests(unittest.TestCase):
    def test_roleless_resume_delivers_idle_guidance_and_continues_queue(self):
        import io
        from types import SimpleNamespace
        for command, stopped in (('/resume', True), ('/resume next', False)):
            with self.subTest(command=command), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                tasks = root / 'tasks'
                tasks.mkdir()
                history = root / 'history'
                base = history / runner.directory_hash(tasks)
                for name in ('027-work', '028-next'):
                    (tasks / f'{name}.md').write_text('# Work', encoding='utf-8')
                config = {'task_dir': str(tasks), 'orch_history_dir': str(history),
                          'auto_commit': False, 'tasks_per_session': 5, 'initial_rework_by': 'worker',
                          'max_worker_loops': 1, 'max_reviewer_loops': 1,
                          'roles': {role: {} for role in (*runner.ROLES, 'coordinator')}}
                if stopped:
                    runner.save(base / '027-work' / 'state.json', {
                        'phase': 'stopped', 'stopped_phase': 'working_review', 'feedback': 'Review again',
                        'worker_loops': 1, 'reviewer_loops': 0, 'config': config,
                    })
                runner.save(base / 'console.json', {'messages': [], 'audit': [], 'pause': True})
                calls = []

                def invoke(command, role, prompt, config, registry, registry_path, task_history, *rest, **kwargs):
                    calls.append((task_history.name, role, prompt))
                    return 'PASS', 'verified'

                args = SimpleNamespace(resolved_config=config, codex='codex', max_tasks=None)
                commands = io.StringIO(f'/message Continue with the next task\n{command}\n')
                with (patch.object(runner.sys, 'stdin', commands),
                      patch.object(runner, 'executable_command', return_value=[]),
                      patch.object(runner, 'invoke', side_effect=invoke), patch('builtins.print')):
                    runner.interactive_console(args, config)
                first_role = 'working_reviewer' if stopped else 'worker'
                self.assertEqual(calls[0][:2], ('027-work', first_role))
                self.assertIn('Continue with the next task', calls[0][2])
                self.assertEqual([(task, role) for task, role, _ in calls if task == '028-next'][0],
                                 ('028-next', 'worker'))
                control = runner.ConsoleControl(base / 'console.json')
                self.assertEqual(control.data['messages'][0]['status'], 'delivered')
                self.assertEqual(control.data['messages'][0]['role'], first_role)

    def test_resetlimit_restores_budgets_and_resumes_saved_review(self):
        import io
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks, history = root / 'tasks', root / 'history'
            tasks.mkdir()
            task = tasks / '027-work.md'
            task.write_text('# Work', encoding='utf-8')
            config = {'task_dir': str(tasks), 'orch_history_dir': str(history),
                      'auto_commit': False, 'tasks_per_session': 5, 'initial_rework_by': 'worker',
                      'max_worker_loops': 1, 'max_reviewer_loops': 1,
                      'roles': {role: {} for role in (*runner.ROLES, 'coordinator')}}
            saved = history / runner.directory_hash(tasks) / task.stem / 'state.json'
            findings = 'Working review cycle limit reached. Findings: check this'
            runner.save(saved, {'phase': 'stopped', 'stopped_phase': 'working_review',
                                'worker_loops': 1, 'reviewer_loops': 1, 'coordinator_interventions': 1,
                                'feedback': findings, 'config': config})
            calls = []

            def invoke(command, role, prompt, *args, **kwargs):
                calls.append(role)
                state = json.loads(saved.read_text(encoding='utf-8'))
                for key in ('worker_loops', 'reviewer_loops', 'coordinator_interventions'):
                    self.assertEqual(state[key], 0)
                if role == 'working_reviewer':
                    self.assertIn(findings, prompt)
                return 'PASS', 'verified'

            args = SimpleNamespace(resolved_config=config, codex='codex', max_tasks=None)
            with (patch.object(runner.sys, 'stdin', io.StringIO('/resetlimit 027\n/resume\n')),
                  patch.object(runner, 'executable_command', return_value=[]),
                  patch.object(runner, 'invoke', side_effect=invoke), patch('builtins.print')):
                runner.interactive_console(args, config)
            self.assertEqual(calls, ['working_reviewer', 'independent_reviewer'])

    def test_console_launches_selected_role_and_continues_queue(self):
        import io
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            (tasks / '026-work.md').write_text('# Work', encoding='utf-8')
            config = {'task_dir': str(tasks), 'orch_history_dir': str(root / 'history')}
            args = SimpleNamespace()
            calls = []
            def execute(run_args):
                calls.append((run_args.resume_task, run_args.requested_role,
                              run_args._console_control.data['messages'][0]['text']))
            commands = io.StringIO('/message reviewer Clean up task 026\n/start reviewer 026\n')
            with patch.object(runner.sys, 'stdin', commands), patch.object(runner, 'execute', side_effect=execute), patch('builtins.print'):
                runner.interactive_console(args, config)
            self.assertEqual(calls, [('026', 'working_reviewer', 'Clean up task 026'),
                                     (None, None, 'Clean up task 026')])

    def test_console_resolves_only_unambiguous_prefix_changes(self):
        import io
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            for identifier in ('027', 'QA028', 'A029', 'B029', '030', 'T030'):
                (tasks / f'{identifier}-work.md').write_text('# Work', encoding='utf-8')
            config = {'task_dir': str(tasks), 'orch_history_dir': str(root / 'history')}
            cases = [('/start reviewer T027', '027', None),
                     ('/resume reviewer 028', 'QA028', None),
                     ('/start reviewer 029', None, 'A029, B029'),
                     ('/start reviewer QA030', None, '030, T030'),
                     ('/start reviewer 031', None, 'No task 031 found.'),
                     ('/start reviewer 030', '030', None),
                     ('/start reviewer T030', 'T030', None)]
            for command, expected_task, error in cases:
                with self.subTest(command=command):
                    launched = []
                    with patch.object(runner.sys, 'stdin', io.StringIO(command + '\n')), \
                         patch.object(runner, 'execute', side_effect=lambda args: launched.append(args.resume_task)), \
                         patch('builtins.print') as output:
                        runner.interactive_console(SimpleNamespace(), config)
                    if error:
                        self.assertEqual(launched, [])
                        self.assertTrue(any(error in call.args[0] for call in output.call_args_list))
                    else:
                        self.assertEqual(launched, [expected_task, None])

    def test_selected_reviewer_receives_guidance_before_first_call(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            task = tasks / '026-work.md'
            task.write_text('# Work', encoding='utf-8')
            config = {'auto_commit': False, 'task_group_sessions': [], 'tasks_per_session': 5,
                      'initial_rework_by': 'worker', 'max_worker_loops': 1, 'max_reviewer_loops': 1,
                      'roles': {r: {'model': 'test', 'reasoning_effort': 'medium'} for r in (*runner.ROLES, 'coordinator')}}
            control = runner.ConsoleControl(root / 'console.json')
            control.command('/message reviewer Clean up task 026')
            args = SimpleNamespace(codex='codex', resume_task='026', requested_role='working_reviewer', _console_control=control)
            calls = []
            def invoke(command, role, prompt, *rest, **kwargs):
                calls.append((role, prompt))
                return 'PASS', 'verified'
            with patch.object(runner, 'executable_command', return_value=[]), patch.object(runner, 'invoke', side_effect=invoke), patch('builtins.print'):
                runner.execute_task(args, config, task, root / 'history')
            self.assertEqual([role for role, _ in calls], ['working_reviewer', 'independent_reviewer'])
            self.assertIn('Clean up task 026', calls[0][1])
            self.assertEqual(control.data['messages'][0]['status'], 'delivered')

    def test_interrupted_role_cannot_be_switched(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            task = tasks / '026-work.md'
            task.write_text('# Work', encoding='utf-8')
            config = {'auto_commit': False, 'task_group_sessions': [], 'tasks_per_session': 5,
                      'initial_rework_by': 'worker', 'max_worker_loops': 1, 'max_reviewer_loops': 1,
                      'roles': {r: {'model': 'test', 'reasoning_effort': 'medium'} for r in (*runner.ROLES, 'coordinator')}}
            state_path = root / 'history' / runner.directory_hash(tasks) / task.stem / 'state.json'
            runner.save(state_path, {'phase': 'implement', 'in_progress': True, 'feedback': '', 'worker_loops': 0, 'reviewer_loops': 0, 'config': config})
            args = SimpleNamespace(codex='codex', resume_task='026', requested_role='working_reviewer')
            with self.assertRaisesRegex(RuntimeError, 'must be recovered'):
                runner.execute_task(args, config, task, root / 'history')
            self.assertEqual(json.loads(state_path.read_text())['phase'], 'implement')
