"""Interactive command queue checks."""
from contextlib import nullcontext
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import agent_orchestrator as runner


class EntryPointTests(unittest.TestCase):
    def test_web_project_bootstraps_defaults_and_preserves_existing_config(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / 'New Project'
            project.mkdir()
            with patch('agent_chat_web.serve') as serve:
                self.assertEqual(runner.main(['web', '--project', str(project), '--no-browser']), 0)
                config = serve.call_args.args[1]
                self.assertEqual(Path(config['task_dir']), project / '.agent_orch' / 'agent_orch_tasks')
                self.assertEqual(config['schedule'], 'dependencies')
                self.assertTrue((project / '.agent_orch' / 'agent_orch_tasks').is_dir())
                ignore = project / '.agent_orch' / '.gitignore'
                self.assertEqual(ignore.read_bytes(), b'.agent_orch_history/\n')
                path = project / '.agent_orch' / 'agent_orch_config.json'
                original = path.read_bytes()
                self.assertTrue(json.loads(original)['portable_config'])
                self.assertEqual(runner.main(['web', '--project', str(project), '--no-browser']), 0)
                self.assertEqual(path.read_bytes(), original)
                self.assertFalse((project / '.agent_orch' / 'agent_orch_tasks' / '_completed.md').exists())
                custom = b'local-settings.json\r\n!.agent_orch_history/\r\n'
                ignore.write_bytes(custom)
                self.assertEqual(runner.main(['web', '--project', str(project), '--no-browser']), 0)
                self.assertEqual(ignore.read_bytes(), custom)
                ignore.unlink()
                self.assertEqual(runner.main(['web', '--project', str(project), '--no-browser']), 0)
                self.assertFalse(ignore.exists())

    def test_history_ignore_creation_preserves_existing_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ignore = root / '.gitignore'
            ignore.write_bytes(b'local-settings.json\r\n!temporary.txt')
            runner.create_history_gitignore(root)
            self.assertEqual(ignore.read_bytes(), b'local-settings.json\r\n!temporary.txt')

    def test_custom_orchestrator_root_uses_prefixed_files(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            with patch('agent_chat_web.serve') as serve:
                self.assertEqual(runner.main(['web', '--project', str(project),
                                              '--orchestrator-root', '.', '--no-browser']), 0)
            config = serve.call_args.args[1]
            self.assertEqual(Path(config['task_dir']), project / 'agent_orch_tasks')
            self.assertEqual(Path(config['orch_history_dir']), project / '.agent_orch_history')
            self.assertEqual(runner.agent_prompts_path(config), project / 'agent_orch_prompts.json')
            self.assertTrue((project / 'agent_orch_config.json').is_file())

    def test_default_web_and_explicit_shell_entry_points(self):
        config = {'project_dir': 'project'}
        cases = [
            (['--no-browser', '--port', '0'], 'web'),
            (['web'], 'web'),
            (['cli'], 'shell'),
            (['console'], 'shell'),
            (['--status'], 'execute'),
            (['run', '--max-tasks', '1'], 'execute'),
            (['resume', '026'], 'execute'),
        ]
        for argv, expected in cases:
            with (self.subTest(argv=argv),
                  patch.object(runner, 'resolve_config', return_value=config),
                  patch.object(runner, 'runner_lock', return_value=nullcontext()),
                  patch.object(runner, 'interactive_console') as shell,
                  patch.object(runner, 'execute') as execute,
                  patch('agent_chat_web.serve') as web):
                self.assertEqual(runner.main(argv), 0)
                handlers = {'web': web, 'shell': shell, 'execute': execute}
                for mode, handler in handlers.items():
                    self.assertEqual(handler.call_count, int(mode == expected))
                args = handlers[expected].call_args.args[0]
                if '--port' in argv:
                    self.assertEqual(web.call_args.args[2], 0)
                    self.assertTrue(args.no_browser)
                if '--status' in argv:
                    self.assertTrue(args.status)
                if '--max-tasks' in argv:
                    self.assertEqual(args.max_tasks, 1)
                if argv[0] == 'resume':
                    self.assertEqual(args.resume_task, '026')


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
            for role in ('worker', 'reviewer', 'working_reviewer', 'independent_reviewer', 'coordinator', 'orchestrator'):
                self.assertIn(role, help_text)

    def test_orchestrator_alias_and_invalid_role_help(self):
        with tempfile.TemporaryDirectory() as directory:
            control = runner.ConsoleControl(Path(directory) / 'console.json')
            with patch('builtins.print') as output:
                control.command('/message @orchestrator reset the limit for task 027')
                control.command('/message@orchestrator another instruction')
                control.command('/message orchestrator third instruction')
                control.command('/message @unknown text')
            self.assertEqual([m['role'] for m in control.data['messages']], ['coordinator'] * 3)
            self.assertIn('Roles:', output.call_args.args[0])
            self.assertIn('orchestrator', output.call_args.args[0])

    def test_standalone_chat_conversation_does_not_start_tasks(self):
        with tempfile.TemporaryDirectory() as directory:
            control = runner.ConsoleControl(Path(directory) / 'console.json')
            calls, launches = [], []
            control.chat = lambda role, message, task, isolated: calls.append((role, message))
            control.launch = lambda role, task: launches.append((role, task))
            with patch('builtins.print'):
                control.command('/chat @orchestrator')
                control.command('What is the status?')
                control.command('What should we do next?')
                control.command('/endchat')
                control.command('outside chat')
            self.assertEqual(calls, [('coordinator', 'What is the status?'),
                                     ('coordinator', 'What should we do next?')])
            self.assertEqual(launches, [])
            self.assertEqual(control.data['messages'], [])
            self.assertIsNone(control.chat_role)

    def test_multiline_draft_and_paste_are_single_messages(self):
        import io
        with tempfile.TemporaryDirectory() as directory:
            control = runner.ConsoleControl(Path(directory) / 'console.json')
            calls = []
            control.chat = lambda role, message, task, isolated: calls.append(message)
            control.launch = lambda role, task: None
            commands = io.StringIO('/chat @worker\n/multiline\nfirst line\n\n/quit\nlast line\n/send\n'
                                   '/multiline\ndiscarded\n/cancel\n'
                                   '\x1b[200~pasted first\n/pause\npasted last\x1b[201~\n/endchat\n/quit\n')
            with patch.object(runner.sys, 'stdin', commands), patch('builtins.print'):
                control.read_console()
            self.assertEqual(calls, ['first line\n\n/quit\nlast line', 'pasted first\n/pause\npasted last'])
            self.assertFalse(control.data['pause'])

    def test_paste_can_be_submitted_without_end_marker(self):
        import io
        with tempfile.TemporaryDirectory() as directory:
            control = runner.ConsoleControl(Path(directory) / 'console.json')
            calls = []
            control.chat = lambda role, message, task, isolated: calls.append(message)
            control.launch = lambda role, task: None
            commands = io.StringIO('/chat @worker\n\x1b[200~first\nsecond\n\n/send\n'
                                   '\x1b[200~cancelled\n/cancel\n'
                                   '\x1b[200~last\x1b[201~/send\n/endchat\n/quit\n')
            with patch.object(runner.sys, 'stdin', commands), patch('builtins.print'):
                control.read_console()
            self.assertEqual(calls, ['first\nsecond', 'last'])

    def test_incomplete_paste_is_not_sent(self):
        import io
        with tempfile.TemporaryDirectory() as directory:
            control = runner.ConsoleControl(Path(directory) / 'console.json')
            calls = []
            control.chat = lambda *args: calls.append(args)
            control.launch = lambda role, task: None
            with patch.object(runner.sys, 'stdin', io.StringIO('/chat @worker\n\x1b[200~unfinished\n')), patch('builtins.print'):
                control.read_console()
            self.assertEqual(calls, [])

    def test_start_and_resume_accept_optional_guidance(self):
        with tempfile.TemporaryDirectory() as directory:
            control = runner.ConsoleControl(Path(directory) / 'console.json')
            calls = []
            control.launch = lambda role, task: calls.append((role, task))
            with patch('builtins.print'):
                control.command('/start reviewer 027 Check the failing tests')
                control.command('/resume coordinator 028 Continue the task')
                control.command('/start worker 029')
                control.command('/start worker')
            self.assertEqual(calls, [('working_reviewer', '027'), ('coordinator', '028'),
                                     ('worker', '029'), ('worker', None)])
            self.assertEqual([m['text'] for m in control.data['messages']],
                             ['Check the failing tests', 'Continue the task'])

    def test_start_guidance_with_explicit_or_automatic_task(self):
        with tempfile.TemporaryDirectory() as directory:
            control = runner.ConsoleControl(Path(directory) / 'console.json')
            calls = []
            control.launch = lambda role, task: calls.append((role, task))
            with patch('builtins.print'):
                control.command('/start @coordinator Resume where the last task has stopped. If there is a hard stop, reset it')
                control.command('/start @reviewer #T027 Check the tests')
                control.command('/resume @worker #028')
                control.command('/start @worker T029 Continue')
                control.command('/start @worker #bad Check')
            self.assertEqual(calls, [('coordinator', None), ('working_reviewer', 'T027'),
                                     ('worker', '028'), ('worker', 'T029')])
            self.assertEqual([m['text'] for m in control.data['messages']],
                             ['Resume where the last task has stopped. If there is a hard stop, reset it',
                              'Check the tests', 'Continue'])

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

    def test_stop_active_coordinator_preserves_recoverable_attempt(self):
        from types import SimpleNamespace
        import sys
        import threading
        import time
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake = root / 'fake_codex.py'
            fake.write_text("import json, sys, time\n"
                            "sys.stdin.read()\n"
                            "print(json.dumps({'type':'thread.started','thread_id':'coord-session'}), flush=True)\n"
                            "time.sleep(30)\n", encoding='utf-8')
            control = runner.ConsoleControl(root / 'console.json')
            control.task, control.role = '001-work.md', 'coordinator'
            settings = {'model': 'test', 'reasoning_effort': 'low', 'project_dir': str(root)}
            registry = {'roles': {}}
            failures = []
            def work():
                runner._workflow_events.control = control
                try:
                    runner.call([sys.executable, str(fake)], 'coordinator', 'Decide', settings, registry,
                                root / 'registry.json', root / 'attempts', 'coordinator')
                except Exception as exc:
                    failures.append(exc)
            thread = threading.Thread(target=work)
            thread.start()
            deadline = time.monotonic() + 10
            while not control.coordinator_session_ready and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertTrue(control.coordinator_session_ready)
            control.queue_message('coordinator', 'Additional guidance', '001')
            control.stop_coordinator()
            thread.join(10)
            self.assertFalse(thread.is_alive())
            self.assertEqual(len(failures), 1)
            self.assertIsInstance(failures[0], runner.CallInterrupted)
            self.assertTrue(control.data['pause'])
            self.assertEqual(control.data['messages'][0]['status'], 'queued')
            attempt, previous, _ = runner.recover_attempt(root / 'attempts', 0, 'coordinator', 'coordinator', registry)
            self.assertEqual(attempt['status'], 'interrupted')
            self.assertIsNone(previous)

    def test_pause_after_task_waits_for_mode_and_does_not_start_next(self):
        from types import SimpleNamespace
        for mode, expected_roles in [('rigorous', ['worker', 'working_reviewer', 'independent_reviewer']),
                                     ('review_only', ['worker', 'working_reviewer', 'independent_reviewer']),
                                     ('implement_only', ['worker'])]:
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                tasks = root / 'tasks'
                tasks.mkdir()
                for number in ('001', '002'):
                    (tasks / f'{number}-work.md').write_text('# Work', encoding='utf-8')
                history = root / 'history'
                config = runner.configuration(runner.ROOT / 'agent_orch_config.json')
                config.update(project_dir=str(root), task_dir=str(tasks), orch_history_dir=str(history),
                              auto_commit=False, workflow_mode=mode)
                args = SimpleNamespace(resolved_config=config, codex='codex', resume_task=None,
                                       max_tasks=None, status=False)
                control = runner.create_console_control(args, config)
                args._console_control = control
                calls = []
                requested = []
                def invoke(command, role, prompt, *rest, **kwargs):
                    calls.append((control.task, role, prompt))
                    if not requested:
                        requested.append(True)
                        control.command('/pause after task')
                        control.command('/message @reviewer Pending guidance')
                    return 'PASS', 'Verified.'
                with (patch.object(runner, 'executable_command', return_value=[]),
                      patch.object(runner, 'invoke', side_effect=invoke), patch('builtins.print')):
                    with self.assertRaises(runner.PauseRequested):
                        runner.execute(args)
                    self.assertEqual([role for _, role, _ in calls], expected_roles)
                    self.assertTrue(all(name == '001-work.md' for name, _, _ in calls))
                    self.assertNotIn('pause_after_task', control.data)
                    entries = runner.inventory(tasks, history)[1]
                    self.assertEqual(entries[0]['status'], 'finished' if mode == 'rigorous' else
                                     ('tests_pending' if mode == 'review_only' else 'review_pending'))
                    self.assertEqual(entries[1]['status'], 'not_started')
                    if mode != 'implement_only':
                        self.assertIn('Pending guidance', calls[1][2])
                    calls.clear()
                    runner.execute(args)
                    self.assertTrue(calls)
                    self.assertEqual(calls[0][0], '002-work.md')

    def test_pause_after_selected_role_overrides_previous_target_and_finishes_task(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            for number in ('001', '002'):
                (tasks / f'{number}-work.md').write_text('# Work', encoding='utf-8')
            history = root / 'history'
            config = runner.configuration(runner.ROOT / 'agent_orch_config.json')
            config.update(project_dir=str(root), task_dir=str(tasks), orch_history_dir=str(history),
                          auto_commit=False, workflow_mode='rigorous')
            args = SimpleNamespace(resolved_config=config, codex='codex', resume_task=None, max_tasks=None, status=False)
            control = runner.create_console_control(args, config)
            args._console_control = control
            calls = []
            def invoke(command, role, prompt, *rest, **kwargs):
                calls.append(role)
                if role == 'worker':
                    control.pause_after_role('coordinator')
                    control.pause_after_role('independent_reviewer')
                return 'PASS', 'Verified.'
            with (patch.object(runner, 'executable_command', return_value=[]),
                  patch.object(runner, 'invoke', side_effect=invoke), patch('builtins.print')):
                with self.assertRaises(runner.PauseRequested):
                    runner.execute(args)
            self.assertEqual(calls, ['worker', 'working_reviewer', 'independent_reviewer'])
            self.assertNotIn('pause_after_role', control.data)
            self.assertEqual([entry['status'] for entry in runner.inventory(tasks, history)[1]], ['finished', 'not_started'])

    def test_stop_each_workflow_role_preserves_recoverable_attempt(self):
        import sys
        import threading
        import time
        for phase, role in [('implement', 'worker'), ('working_review', 'working_reviewer'),
                            ('independent_review', 'independent_reviewer')]:
            with self.subTest(role=role), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                fake = root / 'fake.py'
                fake.write_text("import json, sys, time\nsys.stdin.read()\nprint(json.dumps({'type':'thread.started','thread_id':'session'}), flush=True)\ntime.sleep(30)\n", encoding='utf-8')
                control = runner.ConsoleControl(root / 'console.json')
                control.role = role
                registry, failures = {'roles': {}}, []
                def work():
                    runner._workflow_events.control = control
                    try:
                        runner.call([sys.executable, str(fake)], role, 'Work', {'model':'test', 'reasoning_effort':'low', 'project_dir':str(root)}, registry, root / 'registry.json', root / 'attempts', phase)
                    except Exception as exc:
                        failures.append(exc)
                thread = threading.Thread(target=work)
                thread.start()
                deadline = time.monotonic() + 10
                while not control.coordinator_session_ready and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertTrue(control.coordinator_session_ready)
                with self.assertRaises(RuntimeError):
                    control.stop_role('coordinator')
                control.stop_role(role)
                thread.join(10)
                self.assertFalse(thread.is_alive())
                self.assertIsInstance(failures[0], runner.CallInterrupted)
                attempt, _, _ = runner.recover_attempt(root / 'attempts', 0, phase, role, registry)
                self.assertEqual(attempt['status'], 'interrupted')

    def test_auto_decision_updates_task_and_returns_to_requesting_role(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            task = tasks / '001-work.md'
            task.write_text('# Work', encoding='utf-8')
            config = runner.configuration(runner.ROOT / 'agent_orch_config.json')
            config.update(project_dir=str(root), task_dir=str(tasks), orch_history_dir=str(root / 'history'),
                          auto_commit=False, auto_decide=True, workflow_mode='rigorous')
            args = SimpleNamespace(resolved_config=config, codex='codex', resume_task=None, max_tasks=1, status=False)
            control = runner.create_console_control(args, config)
            args._console_control = control
            calls = []
            def invoke(command, role, prompt, *rest, **kwargs):
                calls.append((role, prompt))
                if len(calls) == 1:
                    return 'DECISION_REQUIRED', 'Which timeout?'
                if role == 'decision_maker':
                    self.assertIn('Which timeout?', prompt)
                    task.write_text('# Work\nTimeout: 30 seconds', encoding='utf-8')
                    return 'PASS', 'Use 30 seconds; updated the task.'
                if role == 'coordinator':
                    self.assertIn('Use 30 seconds', prompt)
                    return 'CONTINUE_WORKER', 'No additional prerequisites.'
                return 'PASS', 'Done.'
            with (patch.object(runner, 'executable_command', return_value=[]),
                  patch.object(runner, 'invoke', side_effect=invoke), patch('builtins.print')):
                runner.execute(args)
            self.assertEqual([role for role, _ in calls], ['worker', 'decision_maker', 'coordinator', 'worker', 'working_reviewer', 'independent_reviewer'])
            self.assertIn('Use 30 seconds', calls[3][1])
            self.assertIn('Timeout: 30 seconds', task.read_text(encoding='utf-8'))

    def test_decision_maker_session_is_shared_within_each_task_only(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            for number in ('001', '002'):
                (tasks / f'{number}-work.md').write_text('# Work', encoding='utf-8')
            config = runner.configuration(runner.ROOT / 'agent_orch_config.json')
            config.update(project_dir=str(root), task_dir=str(tasks), orch_history_dir=str(root / 'history'),
                          auto_commit=False, auto_decide=True, workflow_mode='rigorous')
            args = SimpleNamespace(resolved_config=config, codex='codex', resume_task=None, max_tasks=2, status=False)
            control = runner.create_console_control(args, config)
            args._console_control = control
            workers, sessions = {}, {}
            def invoke(command, role, prompt, config, registry, registry_path, history, phase, *rest, **kwargs):
                name = history.name
                if role == 'worker':
                    workers[name] = workers.get(name, 0) + 1
                    if workers[name] <= 2:
                        return 'DECISION_REQUIRED', 'Choose a default.'
                if role == 'decision_maker':
                    previous = registry['roles'].get(role)
                    sessions.setdefault(name, []).append((registry_path, previous))
                    if previous is None:
                        registry['roles'][role] = {'id': name, 'tasks': 0}
                        runner.save(registry_path, registry)
                    return 'PASS', 'Selected and recorded a default.'
                if role == 'coordinator':
                    return 'CONTINUE_WORKER', 'Plan applied.'
                return 'PASS', 'Done.'
            with (patch.object(runner, 'executable_command', return_value=[]),
                  patch.object(runner, 'invoke', side_effect=invoke), patch('builtins.print')):
                runner.execute(args)
            self.assertEqual(set(sessions), {'001-work', '002-work'})
            for name, entries in sessions.items():
                self.assertIsNone(entries[0][1])
                self.assertEqual(entries[1][1]['id'], name)
                self.assertEqual(entries[0][0], entries[1][0])
            self.assertNotEqual(sessions['001-work'][0][0], sessions['002-work'][0][0])

    def test_automatic_decision_coordinator_adds_prerequisite_and_resumes_source(self):
        from types import SimpleNamespace
        from internal.orchestrator_tools import handle
        for schedule in ('fixed', 'dependencies'):
            with self.subTest(schedule=schedule), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                tasks = root / 'tasks'
                tasks.mkdir()
                (tasks / '001-work.md').write_text('# Work', encoding='utf-8')
                config = runner.configuration(runner.ROOT / 'agent_orch_config.json')
                config.update(project_dir=str(root), task_dir=str(tasks), orch_history_dir=str(root / 'history'),
                              auto_commit=False, auto_decide=True, workflow_mode='rigorous', schedule=schedule)
                args = SimpleNamespace(resolved_config=config, codex='codex', resume_task=None, max_tasks=1, status=False)
                control = runner.create_console_control(args, config)
                args._console_control = control
                calls = []
                def invoke(command, role, prompt, config, registry, registry_path, history, phase, *rest, **kwargs):
                    calls.append((history.name, role))
                    if history.name == '001-work' and role == 'worker' and len(calls) == 1:
                        return 'DECISION_REQUIRED', 'Need a prerequisite task.'
                    if role == 'decision_maker':
                        return 'PASS', 'Create a prerequisite and make task 001 depend on it.'
                    if role == 'coordinator':
                        context = {'config': config, 'history': str(history)}
                        created = handle(context, 'insert_task', {'request_id':'pre-1', 'title':'Prerequisite',
                                         'instructions':'Implement required preparation.', 'before_task':'001'})
                        earlier = handle(context, 'insert_task', {'request_id':'pre-2', 'title':'Earlier prerequisite',
                                         'instructions':'Implement initial preparation.', 'before_task':created['task']})
                        handle(context, 'set_dependencies', {'task':created['task'], 'depends':[earlier['task']], 'reason':'Required first.'})
                        handle(context, 'set_dependencies', {'task':'001', 'depends':[created['task']], 'reason':'Required first.'})
                        return 'CONTINUE_WORKER', 'Prerequisite created.'
                    return 'PASS', 'Done.'
                with (patch.object(runner, 'executable_command', return_value=[]),
                      patch.object(runner, 'invoke', side_effect=invoke), patch('builtins.print')):
                    runner.execute(args)
                self.assertEqual(calls[:3], [('001-work', 'worker'), ('001-work', 'decision_maker'), ('001-work', 'coordinator')])
                self.assertEqual(calls[3:6], [('003-earlier-prerequisite', 'worker'), ('003-earlier-prerequisite', 'working_reviewer'), ('003-earlier-prerequisite', 'independent_reviewer')])
                self.assertEqual(calls[6:9], [('002-prerequisite', 'worker'), ('002-prerequisite', 'working_reviewer'), ('002-prerequisite', 'independent_reviewer')])
                self.assertEqual(calls[9:], [('001-work', 'worker'), ('001-work', 'working_reviewer'), ('001-work', 'independent_reviewer')])
                entries = runner.inventory(tasks, root / 'history')[1]
                self.assertTrue(all(entry['status'] == 'finished' for entry in entries))

    def test_automatic_prerequisite_recovers_after_pause(self):
        from types import SimpleNamespace
        from internal.orchestrator_tools import handle
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            (tasks / '001-work.md').write_text('# Work', encoding='utf-8')
            config = runner.configuration(runner.ROOT / 'agent_orch_config.json')
            config.update(project_dir=str(root), task_dir=str(tasks), orch_history_dir=str(root / 'history'),
                          auto_commit=False, auto_decide=True, workflow_mode='rigorous', schedule='dependencies')
            args = SimpleNamespace(resolved_config=config, codex='codex', resume_task=None, max_tasks=1, status=False)
            control = runner.create_console_control(args, config)
            args._console_control = control
            calls = []
            def invoke(command, role, prompt, config, registry, registry_path, history, phase, *rest, **kwargs):
                calls.append((history.name, role))
                if len(calls) == 1:
                    return 'DECISION_REQUIRED', 'Need preparation.'
                if role == 'decision_maker':
                    return 'PASS', 'Create prerequisite.'
                if role == 'coordinator':
                    context = {'config': config, 'history': str(history)}
                    created = handle(context, 'insert_task', {'request_id':'pre-1', 'title':'Prerequisite',
                                     'instructions':'Preparation.', 'before_task':'001'})
                    handle(context, 'set_dependencies', {'task':'001', 'depends':[created['task']], 'reason':'Required first.'})
                    return 'CONTINUE_WORKER', 'Plan applied.'
                if history.name == '002-prerequisite' and role == 'worker':
                    control.command('/pause')
                return 'PASS', 'Done.'
            with (patch.object(runner, 'executable_command', return_value=[]),
                  patch.object(runner, 'invoke', side_effect=invoke), patch('builtins.print')):
                with self.assertRaises(runner.PauseRequested):
                    runner.execute(args)
                control.data['pause'] = False
                args.resume_task = '002'
                runner.execute(args)
            self.assertEqual(calls.count(('002-prerequisite', 'worker')), 1)
            self.assertEqual(calls[-3:], [('001-work', 'worker'), ('001-work', 'working_reviewer'), ('001-work', 'independent_reviewer')])
            self.assertTrue(all(entry['status'] == 'finished' for entry in runner.inventory(tasks, root / 'history')[1]))

    def test_automatic_prerequisite_checkpoints_source_before_separate_task_commit(self):
        from types import SimpleNamespace
        from internal.orchestrator_tools import handle
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            (tasks / '001-work.md').write_text('# Work', encoding='utf-8')
            (root / '.gitignore').write_text('history/\ntasks/\n', encoding='utf-8')
            def git(*args):
                return subprocess.check_output(['git', *args], cwd=root, text=True, encoding='utf-8').strip()
            git('init')
            git('config', 'user.name', 'Orchestrator Test')
            git('config', 'user.email', 'test@example.invalid')
            git('add', '.')
            git('commit', '-m', 'Initial')
            config = runner.configuration(runner.ROOT / 'agent_orch_config.json')
            config.update(project_dir=str(root), task_dir=str(tasks), orch_history_dir=str(root / 'history'),
                          auto_commit=True, auto_decide=True, workflow_mode='rigorous', schedule='dependencies')
            args = SimpleNamespace(resolved_config=config, codex='codex', resume_task=None, max_tasks=1, status=False)
            control = runner.create_console_control(args, config)
            args._console_control = control
            calls = []
            def invoke(command, role, prompt, config, registry, registry_path, history, phase, *rest, **kwargs):
                calls.append((history.name, role))
                if history.name == '001-work' and role == 'worker' and len(calls) == 1:
                    (root / 'source.txt').write_text('In-progress source', encoding='utf-8')
                    return 'DECISION_REQUIRED', 'Need preparation.'
                if role == 'decision_maker':
                    (root / 'decision.txt').write_text('Decision', encoding='utf-8')
                    return 'PASS', 'Create a prerequisite.'
                if role == 'coordinator':
                    context = {'config': config, 'history': str(history)}
                    created = handle(context, 'insert_task', {'request_id':'pre-1', 'title':'Prerequisite',
                                     'instructions':'Preparation.', 'before_task':'001'})
                    handle(context, 'set_dependencies', {'task':'001', 'depends':[created['task']], 'reason':'Required first.'})
                    return 'CONTINUE_WORKER', 'Plan applied.'
                if history.name == '002-prerequisite' and role == 'worker':
                    self.assertEqual(git('status', '--porcelain'), '')
                    (root / 'prerequisite.txt').write_text('Prerequisite work', encoding='utf-8')
                return 'PASS', 'Done.'
            with (patch.object(runner, 'executable_command', return_value=[]),
                  patch.object(runner, 'invoke', side_effect=invoke), patch('builtins.print')):
                runner.execute(args)
            subjects = git('log', '--format=%s').splitlines()
            self.assertEqual(subjects[:3], ['Complete task 001-work', 'Complete task 002-prerequisite',
                                           'Checkpoint task 001-work before prerequisites'])
            self.assertEqual(set(git('show', '--format=', '--name-only', 'HEAD~2').splitlines()), {'source.txt', 'decision.txt'})
            self.assertEqual(git('show', '--format=', '--name-only', 'HEAD~1'), 'prerequisite.txt')
            self.assertEqual(git('status', '--porcelain'), '')

    def test_decision_maker_prompt_requires_a_decision_not_another_decision_request(self):
        from types import SimpleNamespace
        config = runner.configuration(runner.ROOT / 'agent_orch_config.json')
        state = {'feedback': 'Choose the policy.'}
        prompt = runner.workflow_prompt(config, SimpleNamespace(), Path('task.md'), Path('history'), state,
                                        'make_decision', 'rigorous', 'independent_review',
                                        runner.DEFAULT_AGENT_PROMPTS['phases']['make_decision'])
        self.assertIn('exactly PASS', prompt)
        self.assertNotIn('report DECISION_REQUIRED', prompt)

    def test_prerequisite_checkpoint_requires_safe_baseline_and_recovers_after_save_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def git(*args):
                return subprocess.check_output(['git', *args], cwd=root, text=True, encoding='utf-8').strip()
            git('init')
            git('config', 'user.name', 'Orchestrator Test')
            git('config', 'user.email', 'test@example.invalid')
            (root / '.gitignore').write_text('history/\n', encoding='utf-8')
            git('add', '.')
            git('commit', '-m', 'Initial')
            (root / 'work.txt').write_text('work', encoding='utf-8')
            state_path = root / 'history' / 'state.json'
            state = {'auto_commit_safe': False, 'config': {'auto_commit': False}, 'attempt_after': 1}
            runner.save(state_path, state)
            control = runner.ConsoleControl(root / 'history' / 'console.json')
            control.auto_commit = True
            with self.assertRaisesRegex(RuntimeError, 'no clean working-tree checkpoint'):
                runner.checkpoint_before_prerequisites(root, root / '001.md', state_path, control, {})
            self.assertEqual(git('status', '--porcelain'), '?? work.txt')
            state['auto_commit_safe'] = True
            runner.save(state_path, state)
            with patch.object(runner, 'save', side_effect=OSError('simulated crash')):
                with self.assertRaises(OSError):
                    runner.checkpoint_before_prerequisites(root, root / '001.md', state_path, control, {})
            self.assertEqual(git('rev-list', '--count', 'HEAD'), '2')
            runner.checkpoint_before_prerequisites(root, root / '001.md', state_path, control, {})
            self.assertEqual(git('rev-list', '--count', 'HEAD'), '2')
            self.assertEqual(json.loads(state_path.read_text(encoding='utf-8'))['prerequisite_checkpoint']['commit'], git('rev-parse', 'HEAD'))

    def test_auto_decide_recovers_stopped_coordinator_decision_checkpoint(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            task = tasks / '001-work.md'
            task.write_text('# Work', encoding='utf-8')
            config = runner.configuration(runner.ROOT / 'agent_orch_config.json')
            config.update(project_dir=str(root), task_dir=str(tasks), orch_history_dir=str(root / 'history'),
                          auto_commit=False, auto_decide=False, workflow_mode='rigorous')
            args = SimpleNamespace(resolved_config=config, codex='codex', resume_task=None, max_tasks=1, status=False)
            control = runner.create_console_control(args, config)
            args._console_control = control
            calls = []
            def invoke(command, role, prompt, *rest, **kwargs):
                calls.append((role, prompt))
                if len(calls) == 1:
                    return 'DECISION_REQUIRED', 'Choose quota mechanism.'
                if role == 'coordinator':
                    return ('STOP', 'Waiting for user.') if not config['auto_decide'] else ('CONTINUE_WORKER', 'Plan applied.')
                if role == 'decision_maker':
                    return 'PASS', 'Use project quotas.'
                return 'PASS', 'Done.'
            with (patch.object(runner, 'executable_command', return_value=[]),
                  patch.object(runner, 'invoke', side_effect=invoke), patch('builtins.print')):
                with self.assertRaises(RuntimeError):
                    runner.execute_task(args, config, task, root / 'history')
                config['auto_decide'] = True
                config['roles']['decision_maker'] = dict(config['roles']['coordinator'])
                config['roles']['decision_maker']['extra_setting'] = 'changed'
                config['max_worker_loops'] += 1
                config['max_reviewer_loops'] += 1
                config['completed_file'] = str(tasks / 'completed.md')
                config['custom_setting'] = 'updated'
                args.resume_task = '001'
                runner.execute_task(args, config, task, root / 'history')
            self.assertEqual([role for role, _ in calls], ['worker', 'coordinator', 'decision_maker', 'coordinator', 'worker', 'working_reviewer', 'independent_reviewer'])
            self.assertIn('Choose quota mechanism', calls[2][1])

    def test_project_directory_is_checked_on_resume(self):
        config = runner.configuration(runner.ROOT / 'agent_orch_config.json')
        before = runner.execution_config_signature(config)
        config['roles']['decision_maker'] = dict(config['roles']['coordinator'])
        self.assertEqual(before, runner.execution_config_signature(config))
        config['roles']['decision_maker']['extra_setting'] = 'changed'
        self.assertEqual(before, runner.execution_config_signature(config))
        config['project_dir'] = 'another-project'
        self.assertNotEqual(before, runner.execution_config_signature(config))

    def test_review_limits_can_change_during_a_task(self):
        config = runner.configuration(runner.ROOT / 'agent_orch_config.json')
        before = runner.execution_config_signature(config)
        config['max_worker_loops'] += 1
        config['max_reviewer_loops'] += 1
        self.assertEqual(before, runner.execution_config_signature(config))

    def test_legacy_decision_checkpoint_reads_original_attempt(self):
        with tempfile.TemporaryDirectory() as directory:
            history = Path(directory)
            runner.save(history / '0001-attempt.json', {'phase': 'reviewer_fix', 'status': 'completed',
                        'response': 'DECISION_REQUIRED\nChoose a quota mechanism.'})
            state = {'checkpoint_origin': 'reviewer_fix', 'feedback': 'Coordinator stopped.'}
            self.assertEqual(runner.decision_checkpoint(history, state), 'Choose a quota mechanism.')

    def test_pause_after_task_finishes_tests_only_mode(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            task = tasks / '001-work.md'
            task.write_text('# Work', encoding='utf-8')
            history = root / 'history'
            config = runner.configuration(runner.ROOT / 'agent_orch_config.json')
            config.update(auto_commit=False, project_dir=str(root), task_dir=str(tasks), orch_history_dir=str(history),
                          workflow_mode='tests_only', independent_reviewer_enabled=False)
            base = history / runner.directory_hash(tasks, history) / task.stem
            runner.save(base / 'state.json', {'phase': 'deferred', 'config': dict(config), 'feedback': '',
                        'worker_loops': 0, 'reviewer_loops': 0, 'implementation_complete': True,
                        'review_complete': False, 'tests_complete': False})
            args = SimpleNamespace(codex='codex', resume_task='001')
            def invoke(command, role, prompt, *rest, **kwargs):
                args._console_control.command('/pause after task')
                return 'PASS', 'Tests passed.'
            with (patch.object(runner, 'executable_command', return_value=[]),
                  patch.object(runner, 'invoke', side_effect=invoke) as call, patch('builtins.print')):
                with self.assertRaises(runner.PauseRequested):
                    runner.execute_task(args, config, task, history)
            self.assertEqual(call.call_args.args[1], 'working_reviewer')
            state = json.loads((base / 'state.json').read_text())
            self.assertTrue(state['tests_complete'])
            self.assertFalse(state['review_complete'])
            self.assertEqual(state['phase'], 'deferred')
            self.assertNotIn('pause_after_task', args._console_control.data)

    def test_pause_after_task_stays_pending_if_task_is_blocked(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            task = tasks / '001-work.md'
            task.write_text('# Work', encoding='utf-8')
            config = runner.configuration(runner.ROOT / 'agent_orch_config.json')
            config.update(auto_commit=False, project_dir=str(root))
            args = SimpleNamespace(codex='codex', resume_task=None)
            calls = []
            def invoke(command, role, prompt, *rest, **kwargs):
                calls.append(role)
                if role == 'worker':
                    args._console_control.command('/pause after task')
                    return 'BLOCKED', 'Needs a decision.'
                return 'STOP', 'Awaiting input.'
            with (patch.object(runner, 'executable_command', return_value=[]),
                  patch.object(runner, 'invoke', side_effect=invoke), patch('builtins.print')):
                with self.assertRaisesRegex(RuntimeError, 'Workflow stopped'):
                    runner.execute_task(args, config, task, root / 'history')
            self.assertEqual(calls, ['worker', 'coordinator'])
            self.assertEqual(args._console_control.data['pause_after_task'], task.name)

    def test_pause_after_task_is_persisted_and_pause_overrides_it(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'console.json'
            control = runner.ConsoleControl(path)
            control.task = '001-work.md'
            with patch('builtins.print'):
                control.command('/pause after task')
                self.assertEqual(runner.ConsoleControl(path).data['pause_after_task'], '001-work.md')
                self.assertFalse(control.data['pause'])
                control.command('/pause')
            self.assertNotIn('pause_after_task', control.data)
            self.assertTrue(control.data['pause'])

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

    def test_new_guidance_reaches_interrupted_coordinator_before_decision(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            task = tasks / '027-check.md'
            task.write_text('# Check', encoding='utf-8')
            config = {'auto_commit': False, 'task_group_sessions': [], 'tasks_per_session': 5,
                      'initial_rework_by': 'worker', 'max_worker_loops': 1, 'max_reviewer_loops': 1,
                      'roles': {r: {'model': 'test', 'reasoning_effort': 'medium'} for r in (*runner.ROLES, 'coordinator')}}
            args = SimpleNamespace(codex='codex', resume_task=None)
            calls = []
            def invoke(command, role, prompt, *rest, **kwargs):
                calls.append((role, prompt))
                if role == 'worker' and len(calls) == 1:
                    return 'BLOCKED', 'Needs decision'
                if role == 'coordinator' and len(calls) == 2:
                    raise RuntimeError('decision not recorded')
                if role == 'coordinator':
                    return 'CONTINUE_REVIEWER', 'Continue'
                return 'PASS', 'verified'
            with patch.object(runner, 'executable_command', return_value=[]), patch.object(runner, 'invoke', side_effect=invoke), patch('builtins.print'):
                with self.assertRaisesRegex(RuntimeError, 'decision not recorded'):
                    runner.execute_task(args, config, task, root / 'history')
                args._console_control.command('/message @coordinator Continue with the reviewer')
                args.resume_task = '027'
                runner.execute_task(args, config, task, root / 'history')
            self.assertEqual(calls[2][0], 'coordinator')
            self.assertIn('Continue with the reviewer', calls[2][1])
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
    def test_standalone_chat_reuses_session_without_workflow(self):
        import io
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            config = {'task_dir': str(tasks), 'orch_history_dir': str(root / 'history'),
                      'project_dir': str(root), 'roles': {r: {'model': 'test', 'reasoning_effort': 'medium'}
                                                        for r in (*runner.ROLES, 'coordinator')}}
            args = SimpleNamespace(codex='codex')
            seen = []
            def fake_call(command, role, prompt, settings, registry, registry_path, history, phase, kind):
                seen.append((role, prompt, dict(registry['roles']), phase))
                registry['roles'][role] = {'id': 'chat-session'}
                runner.save(registry_path, registry)
                return 'response'
            commands = io.StringIO('/chat @coordinator\nHello\nFollow up\n/endchat\n/quit\n')
            with (patch.object(runner.sys, 'stdin', commands),
                  patch.object(runner, 'executable_command', return_value=['codex']),
                  patch.object(runner, 'call', side_effect=fake_call),
                  patch.object(runner, 'execute') as execute, patch('builtins.print')):
                runner.interactive_console(args, config)
            execute.assert_not_called()
            self.assertEqual([item[0] for item in seen], ['coordinator', 'coordinator'])
            self.assertEqual(seen[0][2], {})
            self.assertEqual(seen[1][2]['coordinator']['id'], 'chat-session')
            self.assertTrue(all(item[3] == 'chat' for item in seen))
            self.assertIn('User: Follow up', seen[1][1])
            self.assertEqual(list(tasks.iterdir()), [])

    def test_chat_prompts_label_user_turns(self):
        import io
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            config = {'task_dir': str(tasks), 'orch_history_dir': str(root / 'history'), 'project_dir': str(root),
                      'roles': {r: {'model': 'test', 'reasoning_effort': 'medium'} for r in (*runner.ROLES, 'coordinator')}}
            commands = io.StringIO('/chat @coordinator\nHello\n/endchat\n/quit\n')
            output = io.StringIO()
            with (patch.object(runner.sys, 'stdin', commands), patch.object(runner.sys, 'stdout', output),
                  patch.object(runner, 'executable_command', return_value=['codex']), patch.object(runner, 'call')):
                runner.interactive_console(SimpleNamespace(codex='codex'), config)
            self.assertGreaterEqual(output.getvalue().count('You\n---'), 1)

    def test_chat_uses_workflow_registry_and_isolated_does_not(self):
        import io
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            history = root / 'history'
            base = history / runner.directory_hash(tasks)
            config = {'task_dir': str(tasks), 'orch_history_dir': str(history), 'project_dir': str(root),
                      'task_group_sessions': [], 'roles': {r: {'model': 'test', 'reasoning_effort': 'medium'}
                                                          for r in (*runner.ROLES, 'coordinator')}}
            runner.save(base / 'coordinator-session.json', {'roles': {'coordinator': {'id': 'existing', 'tasks': 0}}})
            seen = []
            def fake_call(command, role, prompt, settings, registry, registry_path, history_dir, phase, kind):
                seen.append((role, registry_path, dict(registry['roles'])))
                registry['roles'].setdefault(role, {'id': 'created', 'tasks': 0})
                runner.save(registry_path, registry)
                return 'response'
            commands = io.StringIO('/chat @coordinator\nHello\n/endchat\n/chat @reviewer\nHello\n/endchat\n/chat @coordinator isolated\nHello\n/endchat\n/quit\n')
            with (patch.object(runner.sys, 'stdin', commands),
                  patch.object(runner, 'executable_command', return_value=['codex']),
                  patch.object(runner, 'call', side_effect=fake_call),
                  patch.object(runner, 'execute') as execute, patch('builtins.print')):
                runner.interactive_console(SimpleNamespace(codex='codex'), config)
            execute.assert_not_called()
            self.assertEqual(seen[0][2]['coordinator']['id'], 'existing')
            self.assertEqual(seen[1][1], base / 'sessions.json')
            registry = json.loads((base / 'sessions.json').read_text())
            self.assertEqual(registry['roles']['working_reviewer']['id'], 'created')
            self.assertNotEqual(seen[2][1], base / 'coordinator-session.json')
            self.assertEqual(seen[2][2], {})
            self.assertEqual(json.loads((base / 'coordinator-session.json').read_text())['roles']['coordinator']['id'], 'existing')

    def test_group_chat_selects_same_registry_as_workflow(self):
        import io
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            task = tasks / '027-example.md'
            task.write_text('# Example', encoding='utf-8')
            config = {'task_dir': str(tasks), 'orch_history_dir': str(root / 'history'), 'project_dir': str(root),
                      'task_group_sessions': [['027']], 'roles': {r: {'model': 'test', 'reasoning_effort': 'medium'}
                                                                  for r in (*runner.ROLES, 'coordinator')}}
            paths = []
            def fake_call(command, role, prompt, settings, registry, registry_path, history_dir, phase, kind):
                paths.append(registry_path)
                registry['roles'][role] = {'id': 'reviewer-session', 'tasks': 0}
                runner.save(registry_path, registry)
                return 'response'
            commands = io.StringIO('/chat @reviewer #027\nHello\n/endchat\n/quit\n')
            with (patch.object(runner.sys, 'stdin', commands),
                  patch.object(runner, 'executable_command', return_value=['codex']),
                  patch.object(runner, 'call', side_effect=fake_call), patch('builtins.print')):
                runner.interactive_console(SimpleNamespace(codex='codex'), config)
            expected, _ = runner.workflow_registry_path(root / 'history' / runner.directory_hash(tasks), task, config)
            self.assertEqual(paths, [expected])
            self.assertEqual(json.loads(expected.read_text())['roles']['working_reviewer']['id'], 'reviewer-session')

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
