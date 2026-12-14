import os
import subprocess
import tempfile
import unittest
import json
import threading
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import agent_chat_web as web
import agent_orchestrator as runner


class ProjectOverviewTests(unittest.TestCase):
    def test_directory_picker_http_selection_cancellation_and_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = {'project_dir': str(root), 'task_dir': str(root / 'tasks'),
                      'orch_history_dir': str(root / 'history')}
            service = web.ChatService(SimpleNamespace(project_dir=None), config)
            server = web.LocalServer(('127.0.0.1', 0), service)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            url = 'http://' + server.host
            try:
                with patch.object(web, 'choose_project_directory', side_effect=[str(root), '', RuntimeError('Picker unavailable')]):
                    with self.assertRaises(HTTPError) as rejected:
                        urlopen(Request(url + '/api/choose-project-directory', data=b'{}', headers={'Origin': url}))
                    self.assertEqual(rejected.exception.code, 403)
                    rejected.exception.close()
                    for expected in (str(root), ''):
                        request = Request(url + '/api/choose-project-directory', data=b'{}',
                                          headers={'Origin': url, 'X-Chat-Token': server.token})
                        with urlopen(request) as response:
                            self.assertEqual(json.load(response)['project_dir'], expected)
                    request = Request(url + '/api/choose-project-directory', data=b'{}',
                                      headers={'Origin': url, 'X-Chat-Token': server.token})
                    with self.assertRaises(HTTPError) as failed:
                        urlopen(request)
                    self.assertEqual(json.load(failed.exception)['error'], 'Picker unavailable')
                    failed.exception.close()
            finally:
                server.shutdown()
                server.server_close()
                thread.join()

    def test_remembers_and_reopens_project_with_its_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first, second = root / 'first', root / 'second'
            first.mkdir()
            second.mkdir()
            args = SimpleNamespace(action='web', status=False, config=None, project_dir=str(first),
                                   task_dir=None, orch_history_dir=None, completed_file=None, codex='codex')
            config = runner.resolve_config(args)
            service = web.ChatService(args, config)
            registry = web.ProjectRegistry(root / 'projects.json')
            registry.remember(args, config)
            server = web.LocalServer(('127.0.0.1', 0), service)
            server.registry = registry
            server.project_services[os.path.normcase(config['project_dir'])] = (service, None)
            try:
                server.open_project(str(second))
                self.assertEqual(Path(server.service.config['project_dir']), second.resolve())
                self.assertEqual([p['project_dir'] for p in registry.list()], [str(second.resolve()), config['project_dir']])
                server.open_project(str(first))
                self.assertIs(server.service, service)
                self.assertEqual(registry.list()[0]['task_dir'], 'agent_orch_tasks')
            finally:
                server.close_projects()
                server.server_close()

    def test_startup_selection_reflects_explicit_project_argument(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = {'project_dir': str(root), 'task_dir': str(root / 'tasks'),
                      'orch_history_dir': str(root / 'history')}
            for explicit in (None, str(root)):
                service = web.ChatService(SimpleNamespace(project_dir=explicit), config)
                server = web.LocalServer(('127.0.0.1', 0), service)
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    with urlopen('http://' + server.host + '/api/projects') as response:
                        self.assertEqual(json.load(response)['open_current'], bool(explicit))
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join()

    def test_remove_project_http_persists_without_deleting_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / 'project'
            project.mkdir()
            (project / 'keep.txt').write_text('keep', encoding='utf-8')
            config = {'project_dir': str(project), 'task_dir': str(project / 'tasks'),
                      'orch_history_dir': str(project / 'history'), 'completed_file': str(project / 'done')}
            args = SimpleNamespace(project_dir=str(project), config_path=project / 'config.json')
            service = web.ChatService(args, config)
            server = web.LocalServer(('127.0.0.1', 0), service)
            server.registry = web.ProjectRegistry(root / 'projects.json')
            server.registry.remember(args, config)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            url = 'http://' + server.host
            body = json.dumps({'project_dir': str(project)}).encode()
            try:
                with self.assertRaises(HTTPError) as rejected:
                    urlopen(Request(url + '/api/remove-project', data=body, headers={'Origin': url}))
                self.assertEqual(rejected.exception.code, 403)
                rejected.exception.close()
                request = Request(url + '/api/remove-project', data=body,
                                  headers={'Origin': url, 'X-Chat-Token': server.token})
                with urlopen(request) as response:
                    self.assertTrue(json.load(response)['removed'])
                self.assertEqual(web.ProjectRegistry(root / 'projects.json').list(), [])
                self.assertEqual((project / 'keep.txt').read_text(encoding='utf-8'), 'keep')
            finally:
                server.shutdown()
                server.server_close()
                thread.join()

    def test_history_api_returns_task_attempts_in_sequence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            task = tasks / '001-work.md'
            task.write_text('# Work', encoding='utf-8')
            (tasks / '002-empty.md').write_text('# Empty', encoding='utf-8')
            config = {'task_dir': str(tasks), 'orch_history_dir': str(root / 'history'), 'project_dir': str(root)}
            service = web.ChatService(SimpleNamespace(), config)
            _, base, entry = service._task_entry('001')
            history = base / Path(entry['file']).stem
            runner.save(history / '0002-attempt.json', {'role': 'working_reviewer', 'phase': 'working_review',
                        'status': 'completed', 'prompt': 'Review it', 'response': 'PASS\nLooks good'})
            runner.save(history / '0001-attempt.json', {'role': 'worker', 'phase': 'implement',
                        'status': 'completed', 'prompt': 'Implement it', 'response': 'PASS\nDone'})
            server = web.LocalServer(('127.0.0.1', 0), service)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with urlopen('http://' + server.host + '/api/history') as response:
                    result = json.load(response)['tasks']
                self.assertEqual(len(result), 1)
                self.assertEqual([a['number'] for a in result[0]['attempts']], ['0001', '0002'])
                self.assertEqual(result[0]['attempts'][0]['prompt'], 'Implement it')
                self.assertEqual(result[0]['attempts'][1]['response'], 'PASS\nLooks good')
            finally:
                server.shutdown()
                server.server_close()
                thread.join()

    def test_instruction_preview_uses_runner_prompt_builder(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = {'project_dir': str(root), 'task_dir': str(root / 'tasks'),
                      'orch_history_dir': str(root / 'history'), 'initial_rework_by': 'worker'}
            service = web.ChatService(SimpleNamespace(), config)
            result = service.agent_prompts()
            preview = result['templates']['phases']['working_review']
            expected = runner.workflow_prompt(config, service.args, '[Task file path]', '[Task history path]',
                {'feedback': '[Previous findings, if any]', 'last_worker_report': '[Worker report, when available]'},
                'working_review', 'rigorous', 'independent_review', '[EDITABLE GUIDANCE]')
            self.assertEqual(preview, expected)
            self.assertIn('Task file: [Task file path]', preview)
            self.assertIn('CONTINUE_WORKER', preview)
            self.assertIn('[EDITABLE GUIDANCE]', preview)
            self.assertIn('[User message]', result['templates']['chat']['communicator'])

    def test_incomplete_report_returns_to_worker_before_review(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            task = tasks / '001-work.md'
            task.write_text('# Work', encoding='utf-8')
            config = runner.configuration(runner.ROOT / 'agent_orch_config.json')
            config.update(auto_commit=False, project_dir=str(root), orchestrator_root=str(root),
                          initial_rework_by='working_reviewer', max_worker_loops=2)
            calls = []
            def invoke(command, role, prompt, *args, **kwargs):
                calls.append((role, prompt))
                if len(calls) == 1:
                    return 'CHANGES_REQUIRED', "I haven't implemented the export yet."
                if len(calls) == 2:
                    return 'CONTINUE_WORKER', 'Implement the missing export.'
                return 'PASS', 'Completed and verified.'
            args = SimpleNamespace(codex='codex', resume_task=None)
            with (patch.object(runner, 'executable_command', return_value=[]),
                  patch.object(runner, 'invoke', side_effect=invoke), patch('builtins.print')):
                runner.execute_task(args, config, task, root / 'history')
            self.assertEqual([role for role, _ in calls],
                             ['worker', 'working_reviewer', 'worker', 'working_reviewer', 'independent_reviewer'])
            self.assertIn("I haven't implemented the export yet.", calls[1][1])
            self.assertIn('Implement the missing export.', calls[2][1])

    def test_review_handoff_limit_then_reviewer_fixes(self):
        for limit in (0, 2):
            with self.subTest(limit=limit), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                tasks = root / 'tasks'
                tasks.mkdir()
                task = tasks / '001-work.md'
                task.write_text('# Work', encoding='utf-8')
                config = runner.configuration(runner.ROOT / 'agent_orch_config.json')
                config.update(auto_commit=False, project_dir=str(root), orchestrator_root=str(root),
                              initial_rework_by='worker', max_worker_loops=1, max_worker_handoffs=limit)
                calls = []
                def invoke(command, role, prompt, *args, **kwargs):
                    phase = args[4]
                    calls.append((role, phase))
                    if phase == 'working_review' and not any(item[1] == 'reviewer_fix' for item in calls):
                        return 'CHANGES_REQUIRED', 'Fix the defect.'
                    return 'PASS', 'Done.'
                args = SimpleNamespace(codex='codex', resume_task=None)
                with (patch.object(runner, 'executable_command', return_value=[]),
                      patch.object(runner, 'invoke', side_effect=invoke), patch('builtins.print')):
                    runner.execute_task(args, config, task, root / 'history')
                self.assertEqual(sum(phase == 'worker_fix' for _, phase in calls), limit)
                self.assertEqual(sum(phase == 'reviewer_fix' for _, phase in calls), 1)
                self.assertEqual(calls[-1], ('independent_reviewer', 'independent_review'))

    def test_direct_review_fixes_without_worker_handoff(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            task = tasks / '001-work.md'
            task.write_text('# Work', encoding='utf-8')
            config = runner.configuration(runner.ROOT / 'agent_orch_config.json')
            config.update(auto_commit=False, project_dir=str(root), orchestrator_root=str(root),
                          initial_rework_by='working_reviewer', max_worker_loops=2)
            calls = []
            def invoke(command, role, prompt, *args, **kwargs):
                phase = args[4]
                calls.append((role, phase, prompt))
                if phase == 'working_review' and not any(item[1] == 'reviewer_fix' for item in calls):
                    return 'CHANGES_REQUIRED', 'Fix remaining issue.'
                return 'PASS', 'Done.'
            with (patch.object(runner, 'executable_command', return_value=[]),
                  patch.object(runner, 'invoke', side_effect=invoke), patch('builtins.print')):
                runner.execute_task(SimpleNamespace(codex='codex', resume_task=None), config, task, root / 'history')
            self.assertIn('Fix issues yourself before reporting', calls[1][2])
            self.assertEqual([phase for _, phase, _ in calls],
                             ['implement', 'working_review', 'reviewer_fix', 'working_review', 'independent_review'])

    def test_review_settings_persist_and_are_validated(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / 'agent_orch_config.json'
            config = runner.configuration(runner.ROOT / 'agent_orch_config.json')
            runner.save(path, config)
            effective = dict(config, project_dir=str(root), task_dir=str(root / 'tasks'), orch_history_dir=str(root / 'history'))
            service = web.ChatService(SimpleNamespace(config_path=path), effective)
            original = service.workflow_mode()
            updated = service.save_workflow_mode(original['mode'], original['version'], initial_rework_by='working_reviewer', max_worker_handoffs=5)
            self.assertEqual(updated['initial_rework_by'], 'working_reviewer')
            self.assertEqual(updated['max_worker_handoffs'], 5)
            self.assertEqual(service.config['max_worker_handoffs'], 5)
            self.assertEqual(runner.configuration(path)['initial_rework_by'], 'working_reviewer')
            self.assertEqual(runner.execution_config_signature(config), runner.execution_config_signature(runner.configuration(path)))
            with self.assertRaises(ValueError):
                service.save_workflow_mode('rigorous', updated['version'], max_worker_handoffs=-1)
            with self.assertRaises(ValueError):
                service.save_workflow_mode('rigorous', updated['version'], max_worker_handoffs=True)

    def test_project_config_validation_concurrency_and_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / 'agent_orch_config.json'
            config = runner.configuration(runner.ROOT / 'agent_orch_config.json')
            runner.save(path, config)
            effective = dict(config, project_dir=str(root), task_dir=str(root / 'tasks'), orch_history_dir=str(root / 'history'))
            service = web.ChatService(SimpleNamespace(config_path=path), effective)
            snapshot = service.project_settings()
            original = path.read_bytes()
            with self.assertRaises(ValueError):
                service.save_project_settings({'tool_commands': {'python': []}}, snapshot['version'])
            self.assertEqual(path.read_bytes(), original)
            (root / '.agent_orch' / 'custom-tasks').mkdir(parents=True)
            updated = service.save_project_settings({'auto_commit': True, 'schedule': 'dependencies',
                              'tool_commands': {'python': ['python3']}, 'task_dir': 'custom-tasks'}, snapshot['version'])
            self.assertEqual(updated['values']['task_dir'], 'custom-tasks')
            self.assertTrue(runner.configuration(path)['auto_commit'])
            self.assertTrue(service.config['auto_commit'])
            with self.assertRaisesRegex(RuntimeError, 'Restart'):
                service.command('/resume')
            with self.assertRaisesRegex(RuntimeError, 'changed on disk'):
                service.save_project_settings({'auto_commit': False}, snapshot['version'])

    def test_project_config_path_changes_update_saved_project_overrides(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = SimpleNamespace(action='web', status=False, config=None, project_dir=str(root),
                                   task_dir=None, orch_history_dir=None, completed_file=None, codex='codex')
            config = runner.resolve_config(args)
            service = web.ChatService(args, config)
            (root / '.agent_orch' / 'other-tasks').mkdir()
            server = web.LocalServer(('127.0.0.1', 0), service)
            server.registry = web.ProjectRegistry(root / 'projects.json')
            server.registry.remember(args, config)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            url = 'http://' + server.host
            try:
                version = service.project_settings()['version']
                body = json.dumps({'changes': {'task_dir': 'other-tasks'}, 'version': version}).encode()
                request = Request(url + '/api/project-settings', data=body,
                                  headers={'Origin': url, 'X-Chat-Token': server.token})
                with urlopen(request) as response:
                    self.assertEqual(json.load(response)['values']['task_dir'], 'other-tasks')
                self.assertEqual(server.registry.list()[0]['task_dir'], 'other-tasks')
                restarted = web.LocalServer(('127.0.0.1', 0), service)
                restarted.registry = server.registry
                try:
                    restarted.open_project(str(root))
                    self.assertEqual(Path(restarted.service.config['task_dir']), (root / '.agent_orch' / 'other-tasks').resolve())
                finally:
                    restarted.close_projects()
                    restarted.server_close()
            finally:
                server.shutdown()
                server.server_close()
                thread.join()

    def test_auto_commit_can_change_during_work_and_applies_to_current_task(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            task = tasks / '001-work.md'
            task.write_text('# Work', encoding='utf-8')
            (root / '.gitignore').write_text('history/\nconfig.json\n', encoding='utf-8')
            def git(*args):
                return subprocess.check_output(['git', *args], cwd=root, text=True, stderr=subprocess.DEVNULL).strip()
            git('init')
            git('config', 'user.name', 'Orchestrator Test')
            git('config', 'user.email', 'test@example.invalid')
            git('add', '.')
            git('commit', '-m', 'Fixture')
            config = runner.configuration(runner.ROOT / 'agent_orch_config.json')
            config.update(auto_commit=False, project_dir=str(root), task_dir=str(tasks),
                          orch_history_dir=str(root / 'history'), portable_config=True)
            path = root / 'config.json'
            runner.save(path, config)
            args = SimpleNamespace(config_path=path, codex='codex', resume_task=None)
            service = web.ChatService(args, config)
            args._console_control = service.control
            service.control.running = SimpleNamespace(is_alive=lambda: True)
            calls = []
            def invoke(command, role, prompt, *extra, **kwargs):
                calls.append(role)
                if len(calls) == 1:
                    service.save_project_settings({'auto_commit': True}, service.project_settings()['version'])
                    self.assertFalse(service.restart_required)
                    (root / 'implemented.txt').write_text('done', encoding='utf-8')
                return 'PASS', 'Done.'
            with (patch.object(runner, 'executable_command', return_value=[]),
                  patch.object(runner, 'invoke', side_effect=invoke), patch('builtins.print')):
                runner.execute_task(args, dict(config), task, root / 'history')
            self.assertEqual(git('rev-list', '--count', 'HEAD'), '2')
            self.assertIn('implemented.txt', git('show', '--pretty=', '--name-only', 'HEAD'))
            self.assertTrue(service.control.auto_commit)

    def test_disabling_auto_commit_applies_to_resumed_task(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            task = tasks / '001-work.md'
            task.write_text('# Work', encoding='utf-8')
            history = root / 'history'
            config = runner.configuration(runner.ROOT / 'agent_orch_config.json')
            config.update(auto_commit=True, project_dir=str(root), task_dir=str(tasks),
                          orch_history_dir=str(history), independent_reviewer_enabled=False)
            path = root / 'config.json'
            runner.save(path, config)
            service = web.ChatService(SimpleNamespace(config_path=path), config)
            base = history / runner.directory_hash(tasks, history) / task.stem
            runner.save(base / 'state.json', {'phase': 'working_review', 'config': dict(config), 'feedback': '',
                                            'worker_loops': 0, 'reviewer_loops': 0, 'implementation_complete': True,
                                            'auto_commit_safe': True})
            service.control.running = SimpleNamespace(is_alive=lambda: True)
            result = service.save_project_settings({'auto_commit': False}, service.project_settings()['version'])
            self.assertFalse(result['restart_required'])
            args = SimpleNamespace(codex='codex', resume_task='001', _console_control=service.control)
            with (patch.object(runner, 'executable_command', return_value=[]),
                  patch.object(runner, 'invoke', return_value=('PASS', 'Verified')), patch.object(runner, 'git_output') as git,
                  patch('builtins.print')):
                runner.execute_task(args, dict(config, auto_commit=True), task, history)
            git.assert_not_called()
            self.assertTrue((tasks / '_completed.md').exists())

    def test_resumed_legacy_task_accepts_clean_checkpoint(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            task = tasks / '001-work.md'
            task.write_text('# Work', encoding='utf-8')
            (root / '.gitignore').write_text('history/\n', encoding='utf-8')
            def git(*args):
                return subprocess.check_output(['git', *args], cwd=root, text=True, stderr=subprocess.DEVNULL).strip()
            git('init')
            git('config', 'user.name', 'Orchestrator Test')
            git('config', 'user.email', 'test@example.invalid')
            git('add', '.')
            git('commit', '-m', 'Fixture')
            history = root / 'history'
            config = runner.configuration(runner.ROOT / 'agent_orch_config.json')
            config.update(auto_commit=True, project_dir=str(root), task_dir=str(tasks),
                          orch_history_dir=str(history), independent_reviewer_enabled=False)
            base = history / runner.directory_hash(tasks, history) / task.stem
            runner.save(base / 'state.json', {'phase': 'working_review', 'config': dict(config, auto_commit=False),
                        'feedback': '', 'worker_loops': 0, 'reviewer_loops': 0, 'implementation_complete': True})
            def invoke(*args, **kwargs):
                (root / 'review-fix.txt').write_text('fix', encoding='utf-8')
                return 'PASS', 'Verified.'
            with (patch.object(runner, 'executable_command', return_value=[]),
                  patch.object(runner, 'invoke', side_effect=invoke), patch('builtins.print')):
                runner.execute_task(SimpleNamespace(codex='codex', resume_task='001'), config, task, history)
            self.assertEqual(git('rev-list', '--count', 'HEAD'), '2')
            self.assertEqual(json.loads((base / 'state.json').read_text())['auto_commit_checkpoint'],
                             'clean working tree before resume')
            self.assertIn('review-fix.txt', git('show', '--pretty=', '--name-only', 'HEAD'))

    def test_enable_auto_commit_on_clean_tree_during_task(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            task = tasks / '001-work.md'
            task.write_text('# Work', encoding='utf-8')
            (root / '.gitignore').write_text('history/\nconfig.json\n', encoding='utf-8')
            def git(*args):
                return subprocess.check_output(['git', *args], cwd=root, text=True, stderr=subprocess.DEVNULL).strip()
            git('init')
            git('config', 'user.name', 'Orchestrator Test')
            git('config', 'user.email', 'test@example.invalid')
            git('add', '.')
            git('commit', '-m', 'Fixture')
            dirty = root / 'unrelated.txt'
            dirty.write_text('unrelated', encoding='utf-8')
            config = runner.configuration(runner.ROOT / 'agent_orch_config.json')
            config.update(auto_commit=False, project_dir=str(root), task_dir=str(tasks),
                          orch_history_dir=str(root / 'history'), portable_config=True)
            path = root / 'config.json'
            runner.save(path, config)
            args = SimpleNamespace(config_path=path, codex='codex', resume_task=None)
            service = web.ChatService(args, config)
            args._console_control = service.control
            service.control.running = SimpleNamespace(is_alive=lambda: True)
            calls = []
            def invoke(command, role, prompt, *extra, **kwargs):
                calls.append(role)
                if len(calls) == 1:
                    dirty.unlink()
                    service.save_project_settings({'auto_commit': True}, service.project_settings()['version'])
                    (root / 'implementation.txt').write_text('done', encoding='utf-8')
                return 'PASS', 'Verified.'
            with (patch.object(runner, 'executable_command', return_value=[]),
                  patch.object(runner, 'invoke', side_effect=invoke), patch('builtins.print')):
                runner.execute_task(args, dict(config), task, root / 'history')
            self.assertEqual(git('rev-list', '--count', 'HEAD'), '2')
            base = root / 'history' / runner.directory_hash(tasks, root / 'history') / task.stem
            self.assertEqual(json.loads((base / 'state.json').read_text())['auto_commit_checkpoint'],
                             'clean working tree when auto-commit was enabled')

    def test_old_unverified_task_does_not_auto_commit_unrelated_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            task = tasks / '001-work.md'
            task.write_text('# Work', encoding='utf-8')
            history = root / 'history'
            config = runner.configuration(runner.ROOT / 'agent_orch_config.json')
            config.update(auto_commit=True, project_dir=str(root), task_dir=str(tasks),
                          orch_history_dir=str(history), independent_reviewer_enabled=False)
            base = history / runner.directory_hash(tasks, history) / task.stem
            saved = dict(config, auto_commit=False)
            runner.save(base / 'state.json', {'phase': 'working_review', 'config': saved, 'feedback': '',
                                            'worker_loops': 0, 'reviewer_loops': 0, 'implementation_complete': True})
            args = SimpleNamespace(codex='codex', resume_task='001')
            with (patch.object(runner, 'executable_command', return_value=[]),
                  patch.object(runner, 'invoke', return_value=('PASS', 'Verified')) as invoke, patch('builtins.print'),
                  self.assertRaisesRegex(RuntimeError, 'no clean working-tree checkpoint')):
                runner.execute_task(args, config, task, history)
            invoke.assert_not_called()
            self.assertFalse((tasks / '_completed.md').exists())

    def test_each_workflow_mode_commits_and_reports_pending_verification(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            task = tasks / '001-work.md'
            task.write_text('# Work', encoding='utf-8')
            (root / '.gitignore').write_text('history/\n', encoding='utf-8')
            def git(*args):
                return subprocess.check_output(['git', *args], cwd=root, text=True, stderr=subprocess.DEVNULL).strip()
            git('init')
            git('config', 'user.name', 'Orchestrator Test')
            git('config', 'user.email', 'test@example.invalid')
            git('add', '.')
            git('commit', '-m', 'Fixture')
            history = root / 'history'
            config = runner.configuration(runner.ROOT / 'agent_orch_config.json')
            config.update(auto_commit=True, project_dir=str(root), task_dir=str(tasks), orch_history_dir=str(history),
                          workflow_mode='implement_only', independent_reviewer_enabled=False)
            args = SimpleNamespace(codex='codex', resume_task=None)
            def invoke(command, role, prompt, *extra, **kwargs):
                if role == 'worker':
                    (root / 'implementation.txt').write_text('done', encoding='utf-8')
                return 'PASS', 'Verified.'
            with (patch.object(runner, 'executable_command', return_value=[]),
                  patch.object(runner, 'invoke', side_effect=invoke), patch('builtins.print')):
                runner.execute_task(args, config, task, history)
                self.assertIn('Pending verification: review, tests', git('log', '-1', '--format=%B'))
                self.assertFalse((tasks / '_completed.md').exists())
                self.assertEqual(git('rev-list', '--count', 'HEAD'), '2')
                args.resume_task = '001'
                runner.execute_task(args, config, task, history)
                self.assertEqual(git('rev-list', '--count', 'HEAD'), '2')
                config['workflow_mode'] = 'review_only'
                runner.execute_task(args, config, task, history)
                self.assertIn('Pending verification: tests', git('log', '-1', '--format=%B'))
                self.assertEqual(git('rev-list', '--count', 'HEAD'), '3')
                self.assertFalse((tasks / '_completed.md').exists())
                config['workflow_mode'] = 'tests_only'
                runner.execute_task(args, config, task, history)
                self.assertIn('Pending verification: none', git('log', '-1', '--format=%B'))
                self.assertEqual(git('rev-list', '--count', 'HEAD'), '4')
                self.assertTrue((tasks / '_completed.md').exists())

    def test_deferred_commit_recovery_does_not_duplicate(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            task = tasks / '001-work.md'
            task.write_text('# Work', encoding='utf-8')
            (root / '.gitignore').write_text('history/\n', encoding='utf-8')
            def git(*args):
                return subprocess.check_output(['git', *args], cwd=root, text=True, stderr=subprocess.DEVNULL).strip()
            git('init')
            git('config', 'user.name', 'Orchestrator Test')
            git('config', 'user.email', 'test@example.invalid')
            git('add', '.')
            git('commit', '-m', 'Fixture')
            history = root / 'history'
            config = runner.configuration(runner.ROOT / 'agent_orch_config.json')
            config.update(auto_commit=True, project_dir=str(root), task_dir=str(tasks), orch_history_dir=str(history),
                          workflow_mode='implement_only')
            args = SimpleNamespace(codex='codex', resume_task=None)
            actual_save = runner.save
            failed = []
            def fail_after_commit(path, data):
                if (path.name == 'state.json' and data.get('phase') == 'deferred' and not failed):
                    failed.append(True)
                    raise OSError('simulated interruption after commit')
                return actual_save(path, data)
            with (patch.object(runner, 'executable_command', return_value=[]),
                  patch.object(runner, 'invoke', return_value=('PASS', 'Implemented')) as invoke,
                  patch.object(runner, 'save', side_effect=fail_after_commit), patch('builtins.print')):
                with self.assertRaisesRegex(OSError, 'simulated interruption'):
                    runner.execute_task(args, config, task, history)
                self.assertEqual(git('rev-list', '--count', 'HEAD'), '2')
                args.resume_task = '001'
                runner.execute_task(args, config, task, history)
                self.assertEqual(git('rev-list', '--count', 'HEAD'), '2')
                invoke.assert_called_once()

    def test_tests_only_commit_notes_pending_review(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            task = tasks / '001-work.md'
            task.write_text('# Work', encoding='utf-8')
            (root / '.gitignore').write_text('history/\n', encoding='utf-8')
            def git(*args):
                return subprocess.check_output(['git', *args], cwd=root, text=True, stderr=subprocess.DEVNULL).strip()
            git('init')
            git('config', 'user.name', 'Orchestrator Test')
            git('config', 'user.email', 'test@example.invalid')
            git('add', '.')
            git('commit', '-m', 'Fixture')
            history = root / 'history'
            config = runner.configuration(runner.ROOT / 'agent_orch_config.json')
            config.update(auto_commit=True, project_dir=str(root), task_dir=str(tasks), orch_history_dir=str(history),
                          workflow_mode='tests_only', independent_reviewer_enabled=False)
            base = history / runner.directory_hash(tasks, history) / task.stem
            runner.save(base / 'state.json', {'phase': 'deferred', 'config': dict(config), 'feedback': '',
                        'worker_loops': 0, 'reviewer_loops': 0, 'implementation_complete': True,
                        'review_complete': False, 'tests_complete': False, 'auto_commit_safe': True})
            with (patch.object(runner, 'executable_command', return_value=[]),
                  patch.object(runner, 'invoke', return_value=('PASS', 'Tests passed')), patch('builtins.print')):
                runner.execute_task(SimpleNamespace(codex='codex', resume_task='001'), config, task, history)
            self.assertIn('Pending verification: review', git('log', '-1', '--format=%B'))
            self.assertEqual(git('rev-list', '--count', 'HEAD'), '2')
            self.assertFalse((tasks / '_completed.md').exists())

    def test_invalid_project_does_not_replace_current(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = SimpleNamespace(action='web', status=False, config=None, project_dir=str(root),
                                   task_dir=None, orch_history_dir=None, completed_file=None, codex='codex')
            config = runner.resolve_config(args)
            service = web.ChatService(args, config)
            server = web.LocalServer(('127.0.0.1', 0), service)
            server.registry = web.ProjectRegistry(root / 'projects.json')
            try:
                with self.assertRaises(ValueError):
                    server.open_project(str(root / 'missing'))
                self.assertIs(server.service, service)
            finally:
                server.server_close()


if __name__ == '__main__':
    unittest.main()
