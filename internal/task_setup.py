"""Validate, publish, and recover task batches created from the Communicator."""
from __future__ import annotations

import hashlib
import json
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
import re

import agent_orchestrator as runner
from internal.orchestrator_tools import next_task_number, task_filename


def validate_task_plan(arguments):
    if not isinstance(arguments, dict) or arguments.keys() != {'tasks'}:
        raise ValueError('Provide a tasks array.')
    tasks = arguments['tasks']
    if not isinstance(tasks, list) or not tasks:
        raise ValueError('Provide at least one task.')
    result = []
    keys = set()
    for item in tasks:
        if (not isinstance(item, dict) or {'key', 'title', 'instructions'} - item.keys()
                or item.keys() - {'key', 'title', 'instructions', 'depends_on'}):
            raise ValueError('Each task needs a key, title, and Markdown instructions.')
        key, title, instructions = (item[field] for field in ('key', 'title', 'instructions'))
        if not isinstance(key, str) or not re.fullmatch(r'[a-z]+(?:-[a-z][a-z0-9]*)*', key):
            raise ValueError('Task keys must use lowercase words separated by hyphens.')
        if key in keys:
            raise ValueError(f'Duplicate task key: {key}.')
        keys.add(key)
        if not isinstance(title, str) or len(title.strip().splitlines()) != 1 or not isinstance(instructions, str) or not instructions.strip():
            raise ValueError(f'{key}: provide a one-line title and nonempty Markdown instructions.')
        depends = item.get('depends_on', [])
        if not isinstance(depends, list) or any(not isinstance(value, str) or not value.strip() for value in depends):
            raise ValueError(f'{key}: depends_on must contain task keys or existing IDs.')
        result.append({'key': key, 'title': title.strip(), 'instructions': instructions.strip(),
                       'depends_on': [value.strip() for value in depends]})
    return result


def resolve_task_plan(specs, entries):
    by_key = {spec['key']: spec for spec in specs}
    graph = {}
    for spec in specs:
        graph[spec['key']] = [value for value in spec['depends_on'] if value in by_key]
    try:
        order = tuple(TopologicalSorter(graph).static_order())
    except CycleError as exc:
        raise ValueError('Task plan has a dependency cycle: ' + ' → '.join(exc.args[1])) from exc

    first = next_task_number(entries)
    ids = {key: f'{index:03d}' for index, key in enumerate(order, first)}
    order_key = max((entry['sort_key'] for entry in entries), default=0)
    items = []
    for index, key in enumerate(order, 1):
        spec = by_key[key]
        identifier = ids[key]
        depends = [ids[value] if value in ids else runner.workflow_task_by_id(entries, value)['id']
                   for value in spec['depends_on']]
        entry = {'id': identifier, 'file': task_filename(identifier, spec['title']), 'status': 'not_started',
                 'phase': None, 'sort_key': order_key + index * 1000, 'depends': depends}
        content = f"# {identifier} — {spec['title']}\n\n{spec['instructions']}\n"
        items.append({'key': key, 'entry': entry, 'content': content})
    runner.dependency_graph([*entries, *(item['entry'] for item in items)])
    return items


def _publish(config, journal, plan):
    if plan['status'] == 'completed':
        return
    folder = Path(config['task_dir'])
    base, entries = runner.inventory(folder, Path(config['orch_history_dir']), config.get('completed_file'))
    by_id = {runner.task_id(entry['id']): entry for entry in entries}
    for item in plan['items']:
        entry = item['entry']
        target = folder / entry['file']
        existing = by_id.get(runner.task_id(entry['id']))
        if (existing and existing['file'] != entry['file']) or target.is_symlink():
            raise ValueError(f"Task ID {entry['id']} conflicts with a recorded task plan.")
        if target.exists() and target.read_text(encoding='utf-8') != item['content']:
            raise ValueError(f"Task file {entry['file']} conflicts with a recorded task plan.")
        if existing:
            existing.update(depends=entry['depends'], sort_key=entry['sort_key'])
        else:
            entries.append(entry)

    runner.dependency_graph(entries)
    for item in plan['items']:
        target = folder / item['entry']['file']
        if not target.exists():
            with target.open('x', encoding='utf-8', newline='\n') as stream:
                stream.write(item['content'])
    runner.save_inventory(base, folder, entries)
    plan['status'] = 'completed'
    runner.save(journal, plan)


def recover_task_plans(config):
    folder = Path(config['task_dir'])
    base = Path(config['orch_history_dir']) / runner.directory_hash(folder, Path(config['orch_history_dir']))
    ids = set()
    for journal in sorted((base / 'task-plans').glob('*.json')):
        plan = json.loads(journal.read_text(encoding='utf-8'))
        _publish(config, journal, plan)
        ids.update(runner.task_id(item['entry']['id']) for item in plan['items'])
    return ids


def create_task_plan(config, arguments):
    specs = validate_task_plan(arguments)
    recover_task_plans(config)
    folder = Path(config['task_dir'])
    base, entries = runner.inventory(folder, Path(config['orch_history_dir']), config.get('completed_file'))
    key = hashlib.sha256(json.dumps(specs, sort_keys=True).encode()).hexdigest()
    journal = base / 'task-plans' / (key + '.json')
    if journal.exists():
        plan = json.loads(journal.read_text(encoding='utf-8'))
    else:
        plan = {'status': 'prepared', 'items': resolve_task_plan(specs, entries)}
        runner.save(journal, plan)
    _publish(config, journal, plan)
    return [item['entry'] for item in plan['items']]
