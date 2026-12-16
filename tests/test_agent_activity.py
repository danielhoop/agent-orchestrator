from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from internal.agent_activity import CodexActivity, command_label
import agent_orchestrator as runner


class AgentActivityTests(unittest.TestCase):
    def test_read_and_search_commands(self):
        self.assertEqual(command_label('Get-Content src/main.py | Select-Object -First 10'), 'Reading src/main.py')
        self.assertEqual(command_label("bash -lc 'cat README.md'"), 'Reading README.md')
        self.assertEqual(command_label("sed -n '1,20p' src/main.py"), 'Reading src/main.py')
        self.assertEqual(command_label('rg TODO src'), 'Searching files')

    def test_tracks_actions_and_splits_them_between_messages(self):
        activity = CodexActivity()
        def event(kind, **item):
            return activity.observe({'type': kind, 'item': item})
        self.assertEqual(event('item.started', type='reasoning'), {'mode': 'thinking'})
        self.assertEqual(event('item.started', id='1', type='command_execution', command='cat a.py')['label'], 'Reading a.py')
        event('item.completed', id='1', type='command_execution', command='cat a.py', exit_code=0)
        self.assertEqual(event('item.started', type='agent_message'), {'mode': 'responding'})
        first = activity.message_actions()
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]['exit_code'], 0)
        event('item.completed', id='2', type='file_change', changes=[{'path': 'a.py', 'kind': 'update'}])
        self.assertEqual(activity.final_actions()[-1]['label'], 'Editing a.py')
        second = activity.message_actions()
        self.assertEqual(len(second), 1)
        self.assertEqual(second[0]['kind'], 'file_change')

    def test_call_publishes_role_activity_and_final_actions(self):
        server = """
import json, pathlib, sys
sys.stdin.read()
events = [
    {'type': 'thread.started', 'thread_id': 'session'},
    {'type': 'item.started', 'item': {'id': '1', 'type': 'command_execution', 'command': 'cat a.py'}},
    {'type': 'item.completed', 'item': {'id': '2', 'type': 'agent_message', 'text': 'Done'}},
    {'type': 'item.completed', 'item': {'id': '3', 'type': 'file_change',
        'changes': [{'path': 'b.py', 'kind': 'update'}]}}
]
for event in events:
    print(json.dumps(event), flush=True)
pathlib.Path(sys.argv[sys.argv.index('--output-last-message') + 1]).write_text('Done', encoding='utf-8')
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            received = []
            def sink(role, identifier, event, **data):
                received.append((role, event, data))
            settings = {'model': 'test', 'reasoning_effort': 'low', 'project_dir': directory, 'activity_sink': sink}
            with patch('builtins.print'):
                result = runner.call([sys.executable, '-u', '-c', server], 'worker', 'Work', settings,
                                     {'roles': {}}, root / 'sessions.json', root / 'history', 'implement')
            self.assertEqual(result, 'Done')
            self.assertTrue(all(role == 'worker' for role, _, _ in received))
            self.assertEqual(received[0][1], 'started')
            self.assertEqual(received[-1][1], 'finished')
            self.assertEqual([a['label'] for a in received[-1][2]['actions']], ['Reading a.py', 'Editing b.py'])


if __name__ == '__main__':
    unittest.main()
