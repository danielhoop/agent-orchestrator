import sys
import tempfile
import unittest

from internal.codex_models import list_codex_models


class CodexModelsTests(unittest.TestCase):
    def test_reads_paginated_catalog_and_preserves_effort_order(self):
        server = """
import json, sys
for line in sys.stdin:
    message = json.loads(line)
    if 'id' not in message:
        continue
    if message['method'] == 'initialize':
        result = {}
    elif not message['params'].get('cursor'):
        assert message['params']['includeHidden']
        result = {'data': [{'model': 'first', 'displayName': 'First',
                  'supportedReasoningEfforts': [{'reasoningEffort': 'high'}, {'reasoningEffort': 'low'}],
                  'serviceTiers': [{'id': 'priority', 'name': 'Fast'}],
                  'defaultReasoningEffort': 'low'}], 'nextCursor': 'next'}
    else:
        assert message['params']['cursor'] == 'next'
        result = {'data': [{'id': 'second', 'hidden': True,
                  'supportedReasoningEfforts': [{'reasoningEffort': 'medium'}]}]}
    print(json.dumps({'id': message['id'], 'result': result}), flush=True)
"""
        with tempfile.TemporaryDirectory() as directory:
            choices = list_codex_models([sys.executable, '-u', '-c', server], directory)
        self.assertEqual([item['model'] for item in choices], ['first', 'second'])
        self.assertEqual(choices[0]['efforts'], ['high', 'low'])
        self.assertEqual(choices[0]['default_effort'], 'low')
        self.assertTrue(choices[0]['fast_available'])
        self.assertFalse(choices[1]['fast_available'])
        self.assertTrue(choices[1]['hidden'])

    def test_reports_server_errors(self):
        server = """
import json, sys
message = json.loads(sys.stdin.readline())
print(json.dumps({'id': message['id'], 'error': {'message': 'not signed in'}}), flush=True)
"""
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, 'not signed in'):
                list_codex_models([sys.executable, '-u', '-c', server], directory)


if __name__ == '__main__':
    unittest.main()
