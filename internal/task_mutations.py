"""Shared task dependency and obsolete-status operations for workflow roles."""
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_orchestrator import (dependency_graph, inventory, save, save_inventory, task_id,
                                workflow_task_by_id)


def schema(properties, required):
    return {'type': 'object', 'properties': properties, 'required': required, 'additionalProperties': False}


TEXT = {'type': 'string', 'minLength': 1}
TASK_MUTATION_TOOLS = [
    {'name': 'set_dependencies',
     'description': 'Replace an existing unfinished task’s complete direct prerequisite list. Use an empty list to clear it.',
     'inputSchema': schema({'task': TEXT, 'depends': {'type': 'array', 'items': TEXT}, 'reason': TEXT},
                           ['task', 'depends', 'reason'])},
    {'name': 'set_task_obsolete',
     'description': 'Mark or unmark an unfinished task obsolete. A task can be marked obsolete only when no other task depends on it.',
     'inputSchema': schema({'task': TEXT, 'obsolete': {'type': 'boolean'}, 'reason': TEXT},
                           ['task', 'obsolete', 'reason'])},
]
TASK_MUTATION_NAMES = {tool['name'] for tool in TASK_MUTATION_TOOLS}


def prepare_task_mutation(context, name, arguments, snapshot=None):
    """Validate and canonicalize shared Communicator/coordinator task mutations."""
    definition = next((tool for tool in TASK_MUTATION_TOOLS if tool['name'] == name), None)
    if definition is None or not isinstance(arguments, dict):
        raise ValueError('Unknown task mutation or invalid arguments')
    required = set(definition['inputSchema']['required'])
    if set(arguments) != required:
        raise ValueError('Unexpected or missing task mutation arguments')
    if not isinstance(arguments.get('task'), str) or not arguments['task'].strip():
        raise ValueError('Provide a task ID.')
    if not isinstance(arguments.get('reason'), str) or not arguments['reason'].strip():
        raise ValueError('Provide a reason for the task change.')
    if name == 'set_dependencies':
        if (not isinstance(arguments.get('depends'), list)
                or any(not isinstance(value, str) or not value.strip() for value in arguments['depends'])):
            raise ValueError('Provide the complete depends list using task IDs.')
    elif type(arguments.get('obsolete')) is not bool:
        raise ValueError('Specify obsolete as true or false.')

    config = context['config']
    folder = Path(config['task_dir']).resolve()
    if snapshot is None:
        base, entries = inventory(folder, Path(config['orch_history_dir']), config.get('completed_file'))
    else:
        base, entries = snapshot
    task = workflow_task_by_id(entries, arguments['task'])

    action = {'task': task['id'], 'reason': arguments['reason'].strip()}
    candidate_entries = [dict(entry) for entry in entries]
    candidate = next(entry for entry in candidate_entries if task_id(entry['id']) == task_id(task['id']))
    if name == 'set_dependencies':
        if task['status'] in ('finished', 'obsolete'):
            raise ValueError('Dependencies can only be changed for an unfinished, non-obsolete task.')
        depends = [workflow_task_by_id(entries, value)['id'] for value in arguments['depends']]
        candidate['depends'] = depends
        dependency_graph(candidate_entries)
        action['depends'] = depends
    else:
        obsolete = arguments['obsolete']
        if obsolete:
            if task['status'] == 'finished':
                raise ValueError('A finished task cannot be marked obsolete.')
            if task['status'] != 'obsolete':
                dependents = []
                for entry in entries:
                    dependencies = entry.get('depends', [])
                    if isinstance(dependencies, list) and any(
                            isinstance(value, str) and task_id(value) == task_id(task['id'])
                            for value in dependencies):
                        dependents.append(entry['id'])
                if dependents:
                    raise ValueError(f"Task {task['id']} cannot be marked obsolete; depended on by: " +
                                     ', '.join(dependents))
        elif task['status'] != 'obsolete':
            raise ValueError(f"Task {task['id']} is not obsolete.")
        if obsolete:
            candidate['status_before_obsolete'] = task.get('status_before_obsolete', task['status'])
            candidate['obsolete'] = True
            candidate['status'] = 'obsolete'
        else:
            candidate['status'] = task.get('status_before_obsolete', 'not_started')
            candidate.pop('status_before_obsolete', None)
            candidate.pop('obsolete', None)
        dependency_graph(candidate_entries)
        action['obsolete'] = obsolete
    return base, entries, action


def apply_task_mutation(context, name, arguments, snapshot=None):
    base, entries, action = prepare_task_mutation(context, name, arguments, snapshot)
    folder = Path(context['config']['task_dir']).resolve()
    task = next(entry for entry in entries if task_id(entry['id']) == task_id(action['task']))
    if name == 'set_dependencies':
        previous = task.get('depends', [])
        task['depends'] = action['depends']
        if previous != task['depends']:
            change = {'task': action['task'], 'depends': task['depends'],
                      'previous': previous, 'reason': action['reason']}
            key = hashlib.sha256(json.dumps(change, sort_keys=True).encode()).hexdigest()
            save(base / 'dependency-edits' / (key + '.json'), change)
        save_inventory(base, folder, entries)
        return {'task': action['task'], 'depends': action['depends']}

    was_obsolete = task['status'] == 'obsolete'
    if action['obsolete'] == was_obsolete:
        return {'task': action['task'], 'status': task['status'], 'obsolete': was_obsolete}
    if action['obsolete']:
        task['status_before_obsolete'] = task['status']
        task['obsolete'] = True
        task['status'] = 'obsolete'
    else:
        task['status'] = task.get('status_before_obsolete', 'not_started')
        task.pop('status_before_obsolete', None)
        task.pop('obsolete', None)
    change = {'task': action['task'], 'obsolete': action['obsolete'], 'reason': action['reason']}
    key = hashlib.sha256(json.dumps(change, sort_keys=True).encode()).hexdigest()
    save(base / 'obsolete-edits' / (key + '.json'), change)
    save_inventory(base, folder, entries)
    return {'task': action['task'], 'status': task['status'], 'obsolete': action['obsolete']}
