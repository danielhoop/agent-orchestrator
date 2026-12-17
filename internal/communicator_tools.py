"""Project-scoped MCP reads and explicit requests for a web chat turn."""
from __future__ import annotations

import json
from pathlib import Path
import sys
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import agent_orchestrator as runner
from internal.orchestrator_tools import TEXT, schema, serve
from internal.task_mutations import TASK_MUTATION_NAMES, TASK_MUTATION_TOOLS, prepare_task_mutation
from internal.task_setup import resolve_task_plan, validate_task_plan


WORKFLOW_ROLES = (*runner.ROLES, 'coordinator')
ROLE = {'type': 'string', 'enum': list(WORKFLOW_ROLES)}
OFFSET = {'type': 'integer', 'minimum': 0}
TOOLS = [
    {'name': 'task_status',
     'description': 'List task statuses in queue order, the current role, and the latest resumable task. '
                    'Pass an exact task ID for its description. Use offset to see older pages.',
     'inputSchema': schema({'task': TEXT, 'offset': OFFSET}, [])},
    {'name': 'task_history',
     'description': 'Read saved findings, decisions and role responses for an exact task ID or the latest '
                    'resumable task. Newest responses first. Use offset for older pages.',
     'inputSchema': schema({'task': TEXT, 'role': ROLE, 'offset': OFFSET}, [])},
    {'name': 'role_chat',
     'description': 'Read the saved direct workflow-session chat responses for a role, newest first. '
                    'For task execution responses, use task_history.',
     'inputSchema': schema({'role': ROLE, 'offset': OFFSET}, ['role'])},
    {'name': 'task_setup_guide',
     'description': 'Read README_AGENT.md for the project task format, numbering, and dependency conventions.',
     'inputSchema': schema({}, [])},
    {'name': 'create_tasks',
     'description': 'Stage one explicitly requested task batch. Dependencies can reference a key in this '
                    'batch or the ID of an existing task. The server assigns IDs and publishes files after the turn.',
     'inputSchema': schema({'tasks': {'type': 'array', 'minItems': 1,
                                      'items': schema({'key': TEXT, 'title': TEXT, 'instructions': TEXT,
                                                       'depends_on': {'type': 'array', 'items': TEXT}},
                                                      ['key', 'title', 'instructions'])}}, ['tasks'])},
    *TASK_MUTATION_TOOLS,
    {'name': 'forward_handoff',
     'description': 'Stage one explicitly requested handoff for the web workflow to apply after this turn. '
                    'Omit task when resuming the latest task, or for unscoped queue guidance when not resuming.',
     'inputSchema': schema({'role': ROLE, 'text': TEXT, 'task': TEXT, 'resume': {'type': 'boolean'}},
                           ['role', 'text', 'resume'])},
]
ATTEMPTS = '[0-9][0-9][0-9][0-9]-attempt.json'
EXCERPT_LIMIT = 3500


def validate_handoff(arguments):
    if not isinstance(arguments, dict) or arguments.keys() - {'role', 'text', 'task', 'resume'}:
        raise ValueError('Invalid handoff arguments.')
    role, text = arguments.get('role'), arguments.get('text')
    task, resume = arguments.get('task'), arguments.get('resume')
    if role not in WORKFLOW_ROLES or not isinstance(text, str) or not text.strip() or len(text) > 100000:
        raise ValueError('Specify a workflow role and a nonempty handoff of up to 100,000 characters.')
    if task is not None and (not isinstance(task, str) or not task.strip()):
        raise ValueError('Provide a task ID or omit task.')
    if type(resume) is not bool:
        raise ValueError('Specify whether to resume.')
    return dict(role=role, text=text, task=task.strip() if task else None, resume=resume)


def project_path(root, path):
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError('The requested record is outside this project history.')
    return path


def read_record(root, path):
    return json.loads(project_path(root, path).read_text(encoding='utf-8-sig'))


def stage_task_mutation(context, name, arguments):
    activity = context.get('activity') or {}
    if activity.get('running') or activity.get('workflow_starting'):
        raise ValueError('Pause the workflow before changing task queue state.')
    task_plan = context.get('task_plan')
    if task_plan and Path(task_plan).is_file():
        raise ValueError('Create new tasks and change existing task queue state in separate chat turns.')
    config = context['config']
    folder = Path(config['task_dir']).resolve()
    base, entries = runner.inventory(folder, Path(config['orch_history_dir']), config.get('completed_file'))
    _base, _entries, action = prepare_task_mutation(context, name, arguments, (base, entries))
    staged = {'name': name, 'arguments': action}
    request = Path(context['task_mutation'])
    if request.is_file():
        if staged != read_record(request.parent, request):
            raise ValueError('Only one task queue change can be staged per turn.')
    else:
        runner.save(request, staged)
    return {'status': 'staged', **action,
            'detail': 'The workflow service will apply the validated change after this chat turn succeeds.'}


def excerpt(value, limit=EXCERPT_LIMIT):
    return value[:limit] + ('\n[Excerpt truncated]' if len(value) > limit else '')


def responses(records, role, offset):
    page = []
    for root, path, prefix in records:
        record = read_record(root, path)
        if role and record.get('role') != role:
            continue
        response = record.get('response')
        if not isinstance(response, str) or not response:
            continue
        if offset:
            offset -= 1
            continue
        if len(page) == 5:
            return page, True
        page.append({'role': record.get('role'), 'phase': record.get('phase'),
                     'text': excerpt(response), 'source': prefix + path.relative_to(root).as_posix()})
    return page, False


def handle(context, name, arguments):
    if name == 'task_setup_guide':
        path = runner.ROOT / 'README_AGENT.md'
        return {'source': str(path), 'guide': path.read_text(encoding='utf-8')}

    if name == 'create_tasks':
        task_mutation = context.get('task_mutation')
        if task_mutation and Path(task_mutation).is_file():
            raise ValueError('Create new tasks and change existing task queue state in separate chat turns.')
        specs = validate_task_plan(arguments)
        config = context['config']
        _, entries = runner.inventory(Path(config['task_dir']), Path(config['orch_history_dir']), config.get('completed_file'))
        resolved = resolve_task_plan(specs, entries)
        request = Path(context['task_plan'])
        action = {'tasks': specs}
        if request.is_file():
            if action != read_record(request.parent, request):
                raise ValueError('Only one task batch can be staged per turn.')
        else:
            runner.save(request, action)
        return {'status': 'staged', 'tasks': [item['entry'] for item in resolved],
                'detail': 'IDs are provisional until the web workflow publishes the plan.'}

    if name in TASK_MUTATION_NAMES:
        return stage_task_mutation(context, name, arguments)

    if name == 'forward_handoff':
        action = validate_handoff(arguments)
        request = Path(context['request'])
        if request.is_file():
            if action != read_record(request.parent, request):
                raise ValueError('Only one handoff request can be staged per turn.')
        else:
            runner.save(request, action)
        return {'status': 'staged', 'detail': 'The web workflow will validate and apply this after a successful turn.'}

    offset = arguments.get('offset', 0)
    role = arguments.get('role')
    task = arguments.get('task')
    if type(offset) is not int or offset < 0 or (role is not None and role not in WORKFLOW_ROLES):
        raise ValueError('Invalid page offset or role.')
    if task is not None and (not isinstance(task, str) or not task.strip()):
        raise ValueError('Invalid task ID.')

    config = context['config']
    folder = Path(config['task_dir']).resolve()
    base, entries = runner.inventory(folder, Path(config['orch_history_dir']), config.get('completed_file'))
    if name == 'role_chat':
        if not role:
            raise ValueError('Specify a workflow role.')
        records = [(base, path, '') for path in (base / 'chat' / 'workflow' / role).glob(ATTEMPTS)]
        # Before the Communicator, the browser stored coordinator chat calls here.
        if role == 'coordinator':
            chat_root = Path(context['web_chat_root'])
            records.extend((chat_root, path, 'web-chat/') for path in (chat_root / 'calls').glob(ATTEMPTS))
        records.sort(key=lambda record: record[1].stat().st_mtime_ns, reverse=True)
        history, more = responses(records, role, offset)
        return {'responses': history, 'next_offset': offset + len(history) if more else None}

    args = SimpleNamespace(**context['schedule'])
    selected = None
    if task:
        selected = runner.workflow_task_by_id(entries, task)
    elif name == 'task_history':
        selected = runner.latest_workflow_task(base, entries, args, config)
        if selected is None:
            raise ValueError('No resumable task. Specify an exact task ID to see its history.')

    if name == 'task_status':
        if selected:
            path = project_path(folder, folder / selected['file'])
            with path.open(encoding='utf-8-sig') as file:
                description = excerpt(file.read(8001), 8000)
            return {'task': selected, 'description': description, 'source': selected['file']}
        try:
            latest = runner.latest_workflow_task(base, entries, args, config)
            latest_error = None
        except (ValueError, RuntimeError) as exc:
            latest, latest_error = None, str(exc)
        return {'workflow_at_chat_start': context['activity'], 'latest_resumable': latest,
                'selection_issue': latest_error, 'tasks': entries[offset:offset + 25],
                'next_offset': offset + 25 if offset + 25 < len(entries) else None}

    if name == 'task_history':
        history = project_path(base, base / Path(selected['file']).stem)
        state_path = history / 'state.json'
        state = read_record(base, state_path) if state_path.is_file() else {}
        paths = sorted(history.glob(ATTEMPTS), reverse=True)
        attempts, more = responses(((base, path, '') for path in paths), role, offset)
        decisions = []
        for path in sorted(history.glob('decision-*.json'), key=lambda path: path.stat().st_mtime_ns, reverse=True)[:5]:
            record = read_record(base, path)
            decisions.append({'action': record.get('action'), 'task': record.get('task'),
                              'reason': excerpt(record.get('reason', '')), 'source': path.relative_to(base).as_posix()})
        return {'task': selected, 'feedback': excerpt(state.get('feedback') or ''),
                'feedback_source': state_path.relative_to(base).as_posix() if state else None,
                'decisions': decisions, 'responses': attempts, 'next_offset': offset + 5 if more else None}
    raise ValueError('Unknown Communicator tool.')


if __name__ == '__main__':
    context = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))
    serve(context, 'workflow-guide', TOOLS, handle)
