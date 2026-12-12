"""The Communicator can perform requested project edits before a handoff."""
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import agent_chat_web as web
import agent_orchestrator as runner


class CommunicatorProjectWorkTests(unittest.TestCase):
    def test_prompt_authorizes_requested_work_and_orders_handoff(self):
        prompt = runner.chat_prompt({'project_dir': 'project'}, 'communicator', 'Update task specifications')
        self.assertIn('make the requested changes', prompt)
        self.assertIn('task files outside the currently selected queue', prompt)
        self.assertIn('finish the edits first', prompt)
        self.assertIn('Do not resume work unless asked', prompt)
        self.assertNotIn('Do not edit project files, task', prompt)

    def test_communicator_sandbox_includes_configured_task_roots(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            process = MagicMock()
            process.pid = 123
            process.stdout = io.StringIO()
            process.wait.return_value = process.poll.return_value = 1
            for resumed in (False, True):
                process.stdout = io.StringIO()
                settings = {'model': 'test', 'reasoning_effort': 'low', 'project_dir': str(root),
                            'task_dir': str(root / 'external-tasks'), 'orchestrator_root': str(root / 'orch')}
                registry = {'roles': {'communicator': {'id': 'session'}} if resumed else {}}
                with self.subTest(resumed=resumed), patch.object(runner.subprocess, 'Popen', return_value=process) as launch:
                    with self.assertRaises(runner.CallFailed):
                        runner.call(['codex'], 'communicator', 'Work', settings, registry,
                                    root / 'sessions.json', root / str(resumed), 'chat')
                args = launch.call_args.args[0]
                expected = [str((root / 'external-tasks').resolve()), str((root / 'orch').resolve())]
                self.assertIn('sandbox_workspace_write.writable_roots=' + json.dumps(expected), args)
                if resumed:
                    self.assertIn('sandbox_mode="workspace-write"', args)
                else:
                    self.assertEqual(args[args.index('--sandbox') + 1], 'workspace-write')

    def test_project_edits_finish_before_requested_handoff(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = root / '.agent_orch' / 'tasks'
            aws = root / 'web' / 'migration-plan' / 'aws' / 'tasks'
            tasks.mkdir(parents=True)
            aws.mkdir(parents=True)
            first = tasks / '077-spec.md'
            second = aws / 'a005-spec.md'
            first.write_text('First task\n', encoding='utf-8')
            second.write_text('AWS task\n', encoding='utf-8')
            fake = root / 'fake_codex.py'
            fake.write_text('''import json, subprocess, sys
from pathlib import Path
args = sys.argv[1:]
prompt = sys.stdin.read()
assert 'make the requested changes' in prompt
assert 'finish the edits first' in prompt
for name in ('.agent_orch/tasks/077-spec.md', 'web/migration-plan/aws/tasks/a005-spec.md'):
    with Path(name).open('a', encoding='utf-8') as f:
        f.write('Approved default applied.\\n')
def setting(key):
    return json.loads(next(arg.partition('=')[2] for arg in args if arg.startswith(key + '=')))
exe = setting('mcp_servers.workflow_guide.command')
helper = setting('mcp_servers.workflow_guide.args')
request = {'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':'forward_handoff',
    'arguments':{'role':'working_reviewer','text':'Specifications updated; inform the worker.','resume':False}}}
result = subprocess.run([exe, *helper], input=json.dumps(request)+'\\n', text=True, capture_output=True, check=True)
assert json.loads(result.stdout)['result']['content']
print(json.dumps({'type':'thread.started','thread_id':'communicator-work'}), flush=True)
Path(args[args.index('--output-last-message') + 1]).write_text('Updated both task descriptions.', encoding='utf-8')
''', encoding='utf-8')
            config = {'project_dir': str(root), 'task_dir': str(tasks),
                      'orchestrator_root': str(root / '.agent_orch'), 'orch_history_dir': str(root / 'history'),
                      'roles': {'coordinator': {'model': 'test', 'reasoning_effort': 'low'}},
                      'tool_commands': {'python': [sys.executable]}}
            service = web.ChatService(SimpleNamespace(codex='codex'), config)
            handoffs = []
            def handoff(action):
                self.assertIn('Approved default applied.', first.read_text(encoding='utf-8'))
                self.assertIn('Approved default applied.', second.read_text(encoding='utf-8'))
                handoffs.append(action)
            with (patch.object(runner, 'executable_command', return_value=[sys.executable, str(fake)]),
                  patch.object(service, '_forward_handoff', side_effect=handoff), patch('builtins.print')):
                service.submit('Update both task descriptions, then tell the reviewer to inform the worker.')
                service.wait()
            self.assertEqual(len(handoffs), 1)
            self.assertEqual(handoffs[0]['role'], 'working_reviewer')
            self.assertFalse(handoffs[0]['resume'])
            self.assertIn('Updated both task descriptions.', [item['text'] for item in service.state()['messages']])


if __name__ == '__main__':
    unittest.main()
