"""Local stdio MCP tools for coordinator decisions and queue changes."""
import hashlib
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_orchestrator import dependency_graph, inventory, save, save_inventory, task_id


def schema(properties, required):
    return {'type': 'object', 'properties': properties, 'required': required, 'additionalProperties': False}


TEXT = {'type': 'string', 'minLength': 1}
TOOLS = [
    {'name': 'insert_task', 'description': 'Create a task and insert it before an existing task. Reuse request_id when retrying.',
     'inputSchema': schema({'request_id': TEXT, 'title': TEXT, 'instructions': TEXT, 'before_task': TEXT}, ['request_id', 'title', 'instructions', 'before_task'])},
    {'name': 'reorder_task', 'description': 'Move a queued task immediately before another queued task. Both must be not_started or partial. Reuse request_id when retrying.',
     'inputSchema': schema({'request_id': TEXT, 'task': TEXT, 'before_task': TEXT, 'reason': TEXT},
                           ['request_id', 'task', 'before_task', 'reason'])},
    {'name': 'set_dependencies', 'description': 'Replace an unfinished task’s direct prerequisite IDs. Use an empty list to clear them. Fix dependencies before deciding whether to continue or switch tasks.',
     'inputSchema': schema({'task': TEXT, 'depends': {'type': 'array', 'items': TEXT}, 'reason': TEXT},
                           ['task', 'depends', 'reason'])},
    {'name': 'decide', 'description': 'Record exactly one coordinator decision for this checkpoint. For a role full-access request, choose UPGRADE_APPROVED or UPGRADE_DECLINED.',
     'inputSchema': schema({'action': {'type': 'string', 'enum': ['CONTINUE_WORKER', 'CONTINUE_REVIEWER', 'STOP', 'RESUME', 'UPGRADE_APPROVED', 'UPGRADE_DECLINED']}, 'task': {'type': 'string'}, 'reason': TEXT}, ['action', 'reason'])},
]


def next_task_number(entries):
    return max((int(re.search(r'\d+$', entry['id']).group()) for entry in entries), default=0) + 1


def task_filename(identifier, title):
    slug = re.sub(r'[^a-z0-9]+', '-', title.lower()).strip('-')[:80].rstrip('-') or 'task'
    if slug == 'feedback' or slug.endswith('-feedback'):
        slug += '-task'
    return identifier + '-' + slug + '.md'


def reorder_task(base, folder, entries, arguments):
    key = hashlib.sha256(arguments['request_id'].encode()).hexdigest()
    journal = base / 'reorders' / (key + '.json')
    if journal.exists():
        operation = json.loads(journal.read_text(encoding='utf-8'))
        if operation['arguments'] != arguments:
            raise ValueError('request_id was already used for different reorder arguments')
        if operation['status'] == 'completed':
            return operation['result']

    queued = [entry for entry in entries if entry['status'] in ('not_started', 'partial')]
    by_id = {task_id(entry['id']): entry for entry in queued}
    source = by_id.get(task_id(arguments['task']))
    target = by_id.get(task_id(arguments['before_task']))
    if source is None or target is None:
        raise ValueError('Reordering requires two queued tasks (not_started or partial)')
    if source is target:
        raise ValueError('Cannot move a task before itself')

    result = {'task': source['id'], 'before_task': target['id']}
    operation = {'arguments': arguments, 'result': result, 'status': 'prepared'}
    save(journal, operation)
    queued.remove(source)
    queued.insert(queued.index(target), source)
    reordered = iter(queued)
    entries = [next(reordered) if entry['status'] in ('not_started', 'partial') else entry for entry in entries]
    for index, entry in enumerate(entries, 1):
        entry['sort_key'] = index * 1000
    save_inventory(base, folder, entries)
    operation['status'] = 'completed'
    save(journal, operation)
    return result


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
    if any(not isinstance(value, str) or not value.strip() for key, value in arguments.items() if key != 'depends'):
        raise ValueError('Arguments must be nonempty strings')
    if context.get('upgrade_request') and name != 'decide':
        raise ValueError('A full-access request only permits a coordinator decision')
    if name == 'set_dependencies':
        identifier = task_id(arguments['task'])
        task = next((entry for entry in entries if task_id(entry['id']) == identifier), None)
        if task is None or task['status'] == 'finished':
            raise ValueError('set_dependencies requires an existing unfinished task')
        previous = task.get('depends', [])
        task['depends'] = arguments['depends']
        dependency_graph(entries)
        result = {'task': task['id'], 'depends': task['depends']}
        if previous != task['depends']:
            change = {**result, 'previous': previous, 'reason': arguments['reason']}
            key = hashlib.sha256(json.dumps(change, sort_keys=True).encode()).hexdigest()
            save(history / 'dependency-edits' / (key + '.json'), change)
        save_inventory(base, folder, entries)
        return result
    if name == 'decide':
        action = arguments['action']
        upgrade_request = bool(context.get('upgrade_request'))
        if action not in ('CONTINUE_WORKER', 'CONTINUE_REVIEWER', 'STOP', 'RESUME', 'UPGRADE_APPROVED', 'UPGRADE_DECLINED'):
            raise ValueError('Invalid action')
        if upgrade_request and action not in ('UPGRADE_APPROVED', 'UPGRADE_DECLINED'):
            raise ValueError('A role full-access request requires UPGRADE_APPROVED or UPGRADE_DECLINED')
        if (upgrade_request and action == 'UPGRADE_APPROVED'
                and not context.get('allow_temporary_elevation', False)):
            raise ValueError('Temporary full-access escalation is disabled in project configuration')
        if not upgrade_request and action in ('UPGRADE_APPROVED', 'UPGRADE_DECLINED'):
            raise ValueError('There is no pending full-access request')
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
    if name == 'reorder_task':
        return reorder_task(base, folder, entries, arguments)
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
        identifier = f'{next_task_number(entries):03d}'
        filename = task_filename(identifier, arguments['title'])
        # Re-space the queue in the journal so publication can be replayed after interruption.
        index = entries.index(target)
        entries.insert(index, {'id': identifier, 'file': filename, 'status': 'not_started', 'phase': None})
        for index, entry in enumerate(entries, 1):
            entry['sort_key'] = index * 1000
        operation = {'arguments': arguments, 'file': filename, 'id': identifier, 'entries': entries,
                     'content': ('# ' + identifier + ' — ' + arguments['title'] + '\n\n' + arguments['instructions']).rstrip() + '\n',
                     'status': 'prepared'}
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


def serve(context, name, tools, handler):
    for line in sys.stdin:
        request = json.loads(line)
        if 'id' not in request:
            continue
        method = request.get('method')
        try:
            if method == 'initialize':
                result = {'protocolVersion': request['params']['protocolVersion'], 'capabilities': {'tools': {}}, 'serverInfo': {'name': name, 'version': '1.0'}}
            elif method == 'tools/list':
                result = {'tools': tools}
            elif method == 'tools/call':
                params = request['params']
                value = handler(context, params['name'], params.get('arguments', {}))
                result = {'content': [{'type': 'text', 'text': json.dumps(value)}]}
            elif method == 'ping':
                result = {}
            else:
                raise ValueError('Unsupported method')
        except (ValueError, OSError, KeyError) as exc:
            result = {'isError': True, 'content': [{'type': 'text', 'text': str(exc)}]}
        print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': result}), flush=True)


def main():
    context = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))
    serve(context, 'task-orchestrator', TOOLS, handle)


if __name__ == '__main__':
    main()
