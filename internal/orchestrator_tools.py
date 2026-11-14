"""Local stdio MCP tools for coordinator decisions and durable task insertion."""
import hashlib
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_orchestrator import inventory, save, save_inventory, task_id


def schema(properties, required):
    return {'type': 'object', 'properties': properties, 'required': required, 'additionalProperties': False}


TEXT = {'type': 'string', 'minLength': 1}
TOOLS = [
    {'name': 'insert_task', 'description': 'Create a task and insert it before an existing task. Reuse request_id when retrying.',
     'inputSchema': schema({'request_id': TEXT, 'title': TEXT, 'instructions': TEXT, 'before_task': TEXT}, ['request_id', 'title', 'instructions', 'before_task'])},
    {'name': 'decide', 'description': 'Record exactly one coordinator decision for this checkpoint.',
     'inputSchema': schema({'action': {'type': 'string', 'enum': ['CONTINUE_WORKER', 'CONTINUE_REVIEWER', 'STOP', 'RESUME']}, 'task': {'type': 'string'}, 'reason': TEXT}, ['action', 'reason'])},
]


def handle(context, name, arguments):
    history = Path(context['history'])
    folder = Path(context['config']['task_dir']).resolve()
    history_root = Path(context['config']['orch_history_dir']).resolve()
    base, entries = inventory(folder, history_root, context['config'].get('completed_file'))
    definition = next((tool for tool in TOOLS if tool['name'] == name), None)
    if not definition or not isinstance(arguments, dict):
        raise ValueError('Unknown tool or invalid arguments')
    spec = definition['inputSchema']
    if set(arguments) - set(spec['properties']) or set(spec['required']) - set(arguments):
        raise ValueError('Unexpected or missing arguments')
    if any(not isinstance(value, str) or not value.strip() for value in arguments.values()):
        raise ValueError('Arguments must be nonempty strings')
    if name == 'decide':
        action = arguments['action']
        if action not in ('CONTINUE_WORKER', 'CONTINUE_REVIEWER', 'STOP', 'RESUME'):
            raise ValueError('Invalid action')
        if action == 'RESUME':
            target = task_id(arguments.get('task', ''))
            if not any(task_id(entry['id']) == target and entry['status'] != 'finished' for entry in entries):
                raise ValueError('RESUME requires an existing unfinished task')
            action += ' ' + arguments['task']
        elif 'task' in arguments:
            raise ValueError('Only RESUME accepts a task')
        result = {'action': action, 'reason': arguments['reason']}
        path = Path(context['decision_path'])
        if path.exists() and json.loads(path.read_text(encoding='utf-8')) != result:
            raise ValueError('A different decision has already been recorded')
        save(path, result)
        return result
    key = hashlib.sha256(arguments['request_id'].encode()).hexdigest()
    journal = base / 'insertions' / (key + '.json')
    if journal.exists():
        operation = json.loads(journal.read_text(encoding='utf-8'))
        if operation['arguments'] != arguments:
            raise ValueError('request_id was already used for different arguments')
    else:
        target = next((entry for entry in entries if task_id(entry['id']) == task_id(arguments['before_task'])), None)
        if not target:
            raise ValueError('Unknown before_task')
        number = max((int(re.search(r'\d+$', entry['id']).group()) for entry in entries), default=0) + 1
        identifier = f'{number:03d}'
        slug = re.sub(r'[^a-z0-9]+', '-', arguments['title'].lower()).strip('-')[:80] or 'task'
        filename = identifier + '-' + slug + '.md'
        # Re-space the queue in the journal so publication can be replayed after interruption.
        index = entries.index(target)
        entries.insert(index, {'id': identifier, 'file': filename, 'status': 'not_started', 'phase': None})
        for index, entry in enumerate(entries, 1):
            entry['sort_key'] = index * 1000
        operation = {'arguments': arguments, 'file': filename, 'id': identifier, 'entries': entries,
                     'content': '# ' + identifier + ' — ' + arguments['title'] + '\n\n' + arguments['instructions'] + '\n', 'status': 'prepared'}
        save(journal, operation)
    if operation['status'] != 'completed':
        path = folder / operation['file']
        if path.exists() and path.read_text(encoding='utf-8') != operation['content']:
            raise ValueError('Task file conflicts with recorded insertion')
        if not path.exists():
            temporary = path.with_suffix('.md.pending')
            temporary.write_text(operation['content'], encoding='utf-8')
            temporary.replace(path)
        save_inventory(base, folder, operation['entries'])
        operation['status'] = 'completed'
        save(journal, operation)
    return {'task': operation['id'], 'file': operation['file']}


def main():
    context = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))
    for line in sys.stdin:
        request = json.loads(line)
        if 'id' not in request:
            continue
        method = request.get('method')
        try:
            if method == 'initialize':
                result = {'protocolVersion': request['params']['protocolVersion'], 'capabilities': {'tools': {}}, 'serverInfo': {'name': 'task-orchestrator', 'version': '1.0'}}
            elif method == 'tools/list':
                result = {'tools': TOOLS}
            elif method == 'tools/call':
                params = request['params']
                value = handle(context, params['name'], params.get('arguments', {}))
                result = {'content': [{'type': 'text', 'text': json.dumps(value)}]}
            elif method == 'ping':
                result = {}
            else:
                raise ValueError('Unsupported method')
        except (ValueError, OSError, KeyError) as exc:
            result = {'isError': True, 'content': [{'type': 'text', 'text': str(exc)}]}
        print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': result}), flush=True)


if __name__ == '__main__':
    main()
