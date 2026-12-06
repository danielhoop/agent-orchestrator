"""Focused recovery and completion checks, without model calls."""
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
    def test_directory_hash_normalizes_path_separators(self):
        self.assertEqual(runner.directory_hash(r'C:\projects\tasks'),
                         runner.directory_hash('C:/projects/tasks'))

    def test_default_completion_path_is_saved_and_reused(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / 'tasks'
            tasks.mkdir()
            path = root / 'agent_orchestrator_config.json'
            template = runner.configuration(Path(__file__).resolve().parent.parent / 'agent_orchestrator_config.json')
            runner.save(path, template)
            args = SimpleNamespace(config=str(path), project_dir=str(root), task_dir=None,
                                   orch_history_dir=None, completed_file=None, max_tasks=None,
                                   status=True, resume_task=None)
            args.resolved_config = runner.resolve_config(args)
            with patch('builtins.print'):
                runner.execute(args)
            saved = json.loads(path.read_text(encoding='utf-8'))
            expected = str(tasks / '_completed.md')
            self.assertEqual(saved['completed_file'], expected)
            args.project_dir = None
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

    def test_directory_defaults_and_history_lookup(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            (project / 'tasks').mkdir()
            args = SimpleNamespace(config='unused', project_dir=str(project), task_dir=None, orch_history_dir=None)
            with patch.object(runner, 'configuration', return_value={}):
                config = runner.resolve_config(args)
            self.assertEqual(config['task_dir'], str(project / 'tasks'))
            self.assertEqual(config['orch_history_dir'], str(project / '.orchestrator-history'))
            self.assertEqual(config['completed_file'], str(project / 'tasks' / '_completed.md'))
            self.assertEqual(args.config_path, Path('unused').resolve())
            self.assertEqual(config['project_dir'], str(project))

    def test_agent_launch_uses_project_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            process = MagicMock()
            process.stdout = iter([])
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
            process.stdout = iter([])
            process.wait.return_value = process.poll.return_value = 0
            process.pid = 123
            commands = {'python': ['./.venv-linux/bin/python', '-B'], 'java': ['/opt/jdk/bin/java']}
            settings = {'model': 'test', 'reasoning_effort': 'medium', 'project_dir': str(project),
                        'tool_commands': commands}
            for role in (*runner.ROLES, 'coordinator'):
                with self.subTest(role=role), patch.object(runner.subprocess, 'Popen', return_value=process):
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
