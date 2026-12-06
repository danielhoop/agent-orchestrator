"""Run migration tasks sequentially with persistent role sessions and recorded handoffs."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import shutil
import threading
import time
import tempfile
import uuid
from copy import copy
from contextlib import contextmanager
from graphlib import CycleError, TopologicalSorter

ROOT = Path(__file__).resolve().parent


class ConsoleControl:
    """Serialize console commands and workflow transitions around a durable queue."""
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.data = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {'messages': [], 'audit': [], 'pause': False}
        self.task = None
        self.role = None
        self.launch = None
        self.reset_limits = None
        self.running = None

    def persist(self):
        save(self.path, self.data)

    def command(self, line):
        with self.lock:
            parts = line.strip().split(maxsplit=2)
            if not parts:
                return
            command = parts[0].lower()
            if command == '/help':
                print('\n'.join([
                    '------------',
                    '/message [@role|role] text: Queue guidance for the active, specified, or next role',
                    '/message@role text: Queue guidance for a specified role',
                    '  Roles: worker, reviewer, working_reviewer, independent_reviewer, coordinator',
                    '/messages or /messagequeue: List messages and delivery status',
                    '/edit ID text: Replace the text of a queued message',
                    '/delete ID: Delete a queued message',
                    '/status: Show the current task and role',
                    '/pause or /stop: Finish the current call and pause before the next phase',
                    '/resetlimit [TASK]: Reset review limits for a stopped task before resuming',
                    '/resume or /resume next: Recover unfinished work or continue the queue',
                    '/start ROLE [TASK] or /resume ROLE [TASK]: Start or resume work in console mode',
                    '/quit: Leave console mode when idle',
                    '/help: Show these commands',
                    'In console mode use /resume ROLE [TASK] after pausing; otherwise restart with resume TASK_NUMBER.',
                    '------------',
                ]), flush=True)
            elif command.startswith('/message@') or command == '/message':
                rest = line.strip()[len(parts[0]):].strip()
                target = command[len('/message@'):] if command.startswith('/message@') else None
                aliases = {'reviewer': 'working_reviewer', **{r: r for r in (*ROLES, 'coordinator')}}
                first, separator, remaining = rest.partition(' ')
                if not target and (first.startswith('@') or (separator and first.lower() in aliases)):
                    target = first.lstrip('@')
                    rest = remaining.strip()
                role = aliases.get(target.lower()) if target else self.role
                if not rest or (not role and (target or not self.launch)):
                    print('Usage: /message [@role] text', flush=True)
                    return
                message = {'id': uuid.uuid4().hex[:8], 'role': role, 'text': rest, 'status': 'queued'}
                self.data['messages'].append(message)
                self.persist()
                print(f"Queued {message['id']} for {role or 'the next agent'}", flush=True)
            elif command in ('/messages', '/messagequeue'):
                for message in self.data['messages']:
                    recipient = '@' + message['role'] if message['role'] else '(next agent)'
                    print(f"{message['id']} {recipient} [{message['status']}] {message['text']}", flush=True)
            elif command in ('/edit', '/delete'):
                item = next ( (m for m in self.data['messages'] if len(parts) > 1 and m['id'] == parts[1]), None)
                if not item or item['status'] != 'queued' or (command == '/edit' and (len(parts) < 3 or not parts[2].strip())):
                    print('Message not found, no longer queued, or replacement text missing', flush=True)
                    return
                self.data['audit'].append({'action': command[1:], 'message': dict(item)})
                if command == '/edit':
                    item['text'] = parts[2]
                else:
                    item['status'] = 'deleted'
                self.persist()
                print(f"{command[1:].title()}d {item['id']}", flush=True)
            elif command in ('/start', '/resume'):
                if not self.launch:
                    print('Start and resume are available in console mode.', flush=True)
                elif command == '/resume' and (len(parts) == 1 or (len(parts) == 2 and parts[1].lower() == 'next')):
                    self.launch(None, None)
                elif len(parts) < 2:
                    print('Usage: /start ROLE [TASK] or /resume ROLE [TASK]', flush=True)
                else:
                    self.launch(parts[1], parts[2] if len(parts) > 2 else None)
            elif command == '/resetlimit':
                if not self.reset_limits or len(parts) > 2:
                    print('Usage in console mode: /resetlimit [TASK]', flush=True)
                else:
                    self.reset_limits(parts[1] if len(parts) == 2 else None)
            elif command == '/status':
                print(f'Task: {self.task or "(none)"}; role: {self.role or "(none)"}', flush=True)
            elif command in ('/pause', '/stop'):
                self.data['pause'] = True
                self.persist()
                print('Pause requested; the current call will finish.', flush=True)
            else:
                print('Unknown console command', flush=True)

    def read_console(self):
        for line in sys.stdin:
            if line.strip().lower() in ('/quit', '/exit') and self.launch:
                with self.lock:
                    if self.running and self.running.is_alive():
                        print('Work is active; use /pause and wait before quitting.', flush=True)
                        continue
                break
            self.command(line)
        if self.launch and self.running:
            self.running.join()


class PauseRequested(Exception):
    pass


def executable_command(executable):
    path = shutil.which(executable)
    if path is None:
        raise ValueError(f'Codex executable not found: {executable}')
    path = Path(path)
    if os.name == 'nt' and path.suffix.lower() in ('.cmd', '.bat', '.ps1'):
        package_root = path.parent.parent if path.parent.name.casefold() == '.bin' else path.parent / 'node_modules'
        script = package_root / '@openai/codex/bin/codex.js'
        node = shutil.which('node')
        if not script.is_file() or not node:
            raise ValueError('Cannot resolve npm Codex launcher; specify the native codex.exe')
        return [node, str(script)]
    return [str(path)]

ROLES = ('worker', 'working_reviewer', 'independent_reviewer')
STATUSES = {'PASS', 'CHANGES_REQUIRED', 'BLOCKED', 'DECISION_REQUIRED'}
COORDINATOR_STATUSES = {'CONTINUE_WORKER', 'CONTINUE_REVIEWER', 'STOP'}


class CallFailed(RuntimeError):
    pass


class TaskSwitch(Exception):
    def __init__(self, target):
        self.target = target


def directory_hash(folder):
    return hashlib.sha256(str(folder).replace('\\', '/').encode()).hexdigest()[:16]


@contextmanager
def runner_lock(config):
    folder = Path(config['task_dir']).resolve()
    root = Path(config['orch_history_dir']).resolve()
    path = root / directory_hash(folder) / 'runner.lock'
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as stream:
        stream.write(b'0')
        stream.flush()
        stream.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError('Another orchestrator is active for this task directory') from exc
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == 'nt':
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream, fcntl.LOCK_UN)


def process_alive(pid):
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        api = ctypes.WinDLL('kernel32', use_last_error=True)
        api.OpenProcess.restype = wintypes.HANDLE
        handle = api.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() == 5  # Access denied is not proof of termination.
        code = wintypes.DWORD()
        try:
            api.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            return not api.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == 259
        finally:
            api.CloseHandle.argtypes = [wintypes.HANDLE]
            api.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def git_output(*arguments, project_dir=None):
    return subprocess.check_output(['git', *arguments], cwd=project_dir or ROOT, text=True, encoding='utf-8').strip()


def task_id(value):
    match = re.fullmatch(r'([a-zA-Z]*)([0-9]+)', value)
    if not match:
        raise ValueError(f'Invalid task ID: {value!r}')
    prefix = match.group(1).casefold()
    return prefix + str(int(match.group(2)))


def dependency_graph(entries, *, allow_partial_dependencies=False):
    by_id = {task_id(entry['id']): entry for entry in entries}
    graph = {}
    for identifier, entry in by_id.items():
        depends = entry.get('depends', [])
        if not isinstance(depends, list) or any(not isinstance(item, str) for item in depends):
            raise ValueError(f"Task {entry['id']} depends must be a list of task IDs")
        prerequisites = [task_id(item) for item in depends]
        if len(set(prerequisites)) != len(prerequisites):
            raise ValueError(f"Task {entry['id']} has duplicate dependencies")
        for prerequisite in prerequisites:
            if prerequisite not in by_id:
                raise ValueError(f"Task {entry['id']} depends on unknown task {prerequisite}")
        graph[identifier] = prerequisites
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as exc:
        cycle = ' -> '.join(by_id[item]['id'] for item in exc.args[1])
        raise ValueError(f'Dependency cycle: {cycle}') from exc
    satisfied = ('finished', 'partial') if allow_partial_dependencies else ('finished',)
    return {
        identifier: [by_id[item]['id'] for item in prerequisites if by_id[item]['status'] not in satisfied]
        for identifier, prerequisites in graph.items()
    }


def eligible_tasks(entries, args, config):
    statuses = ('not_started',) if getattr(args, 'skip_partial', False) else ('not_started', 'partial')
    candidates = [entry for entry in entries if entry['status'] == 'running'] or [
        entry for entry in entries if entry['status'] in statuses
    ]
    if candidates and scheduling_mode(args, config) == 'dependencies':
        waiting = dependency_graph(entries, allow_partial_dependencies=getattr(args, 'allow_partial_dependencies', False))
        ready = [entry for entry in candidates if not waiting[task_id(entry['id'])]]
        if not ready:
            examples = '; '.join(f"{entry['id']} waits for {', '.join(waiting[task_id(entry['id'])])}"
                                 for entry in candidates[:5])
            raise RuntimeError(f'No eligible tasks have all prerequisites finished. {examples}')
        return ready
    return candidates


def task_group(task, groups):
    match = re.match(r'^([a-zA-Z]*[0-9]+)-', task.name)
    if not match:
        return None
    identifier = task_id(match.group(1))
    for group in groups:
        normalized = sorted(task_id(item) for item in group)
        if identifier in normalized:
            return normalized
    return None


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    os.replace(tmp, path)


def configuration(path):
    data = json.loads(path.read_text(encoding='utf-8-sig'))
    if data.get('schedule', 'fixed') not in ('fixed', 'dependencies'):
        raise ValueError('schedule must be fixed or dependencies')
    if type(data.get('auto_commit', False)) is not bool:
        raise ValueError('auto_commit must be true or false')
    for key in ('project_dir', 'task_dir', 'orch_history_dir', 'completed_file', 'review_python'):
        if key in data and (not isinstance(data[key], str) or not data[key].strip()):
            raise ValueError(f'{key} must be a nonempty path')
    commands = data.get('tool_commands', {})
    if not isinstance(commands, dict):
        raise ValueError('tool_commands must map tool names to command argument lists')
    for name, argv in commands.items():
        if (not name.strip() or not isinstance(argv, list) or not argv
                or any(not isinstance(arg, str) or '\x00' in arg for arg in argv)
                or not argv[0].strip()):
            raise ValueError(f'Invalid tool_commands entry for {name!r}')
    for role in (*ROLES, 'coordinator'):
        entry = data.get('roles', {}).get(role, {})
        for key in ('model', 'reasoning_effort'):
            if not isinstance(entry.get(key), str) or not entry[key].strip():
                raise ValueError(f'{role}.{key} must be a nonempty string')
    if data.get('initial_rework_by') not in ('worker', 'working_reviewer'):
        raise ValueError('initial_rework_by must be worker or working_reviewer')
    for key in ('max_worker_loops', 'max_reviewer_loops', 'tasks_per_session'):
        value = data.get(key)
        if type(value) is not int or value < (1 if key == 'tasks_per_session' else 0):
            raise ValueError(f'Invalid {key}')
    groups = data.get('task_group_sessions', [])
    if not isinstance(groups, list):
        raise ValueError('task_group_sessions must be a list of nonempty task ID lists')
    seen = set()
    for group in groups:
        if not isinstance(group, list) or not group:
            raise ValueError('Each task session group must be a nonempty list')
        for item in group:
            if not isinstance(item, str):
                raise ValueError('Task IDs must be strings')
            if item.casefold().startswith('t'):
                raise ValueError(f'Omit the T prefix from task group IDs: {item}')
            identifier = task_id(item)
            if identifier in seen:
                raise ValueError(f'Task ID appears more than once in task_group_sessions: {item}')
            seen.add(identifier)
    return data


def resolve_config(args):
    selected_project = getattr(args, 'project_dir', None)
    project_hint = Path(selected_project or Path.cwd()).expanduser().resolve()
    config_path = Path(args.config).expanduser().resolve() if args.config else project_hint / 'agent_orchestrator_config.json'
    config = configuration(config_path)
    project_value = selected_project or config.get('project_dir') or str(config_path.parent)
    project_path = Path(project_value).expanduser()
    project = (Path.cwd() / project_path).resolve() if not project_path.is_absolute() else project_path.resolve()
    def beneath(value):
        path = Path(value).expanduser()
        return (project / path).resolve() if not path.is_absolute() else path.resolve()
    tasks = beneath(getattr(args, 'task_dir', None) or config.get('task_dir', 'tasks'))
    history = beneath(getattr(args, 'orch_history_dir', None) or config.get('orch_history_dir', '.orchestrator-history'))
    completion_setting = getattr(args, 'completed_file', None) or config.get('completed_file')
    completed_file = beneath(completion_setting) if completion_setting else tasks / '_completed.md'
    if not project.is_dir() or not tasks.is_dir():
        raise ValueError('project_dir and task_dir must be existing directories')
    if history == project or history == tasks:
        raise ValueError('orch_history_dir must be distinct from project_dir and task_dir')
    config.update(project_dir=str(project), task_dir=str(tasks), orch_history_dir=str(history), completed_file=str(completed_file))
    args.config_path = config_path
    return config


def scheduling_mode(args, config):
    return getattr(args, 'schedule', None) or config.get('schedule', 'fixed')


def parse_response(message, statuses=STATUSES):
    lines = message.splitlines()
    if lines and statuses is COORDINATOR_STATUSES and re.fullmatch(r'RESUME [a-zA-Z]*[0-9]+', lines[0]) and '\n'.join(lines[1:]).strip():
        return lines[0], '\n'.join(lines[1:]).strip()
    if not lines or lines[0] not in statuses or not '\n'.join(lines[1:]).strip():
        return None
    return lines[0], '\n'.join(lines[1:]).strip()


def call(command, role, prompt, settings, registry, registry_path, history, phase, kind='work'):
    tool_commands = settings.get('tool_commands', {})
    if tool_commands:
        prompt += ('\nUse these configured commands when invoking the named tools. Each JSON array is a '
                   'command prefix: the first element is the executable and the remaining elements are '
                   'fixed arguments. Append task-specific arguments and run from the project directory.\n'
                   + json.dumps(tool_commands, ensure_ascii=False, indent=2))
    history.mkdir(parents=True, exist_ok=True)
    sequence = 1 + max((int(p.name[:4]) for p in history.glob('[0-9][0-9][0-9][0-9]-request.md')), default=0)
    prefix = f'{sequence:04d}'
    (history / f'{prefix}-request.md').write_text(f'Role: {role}\n\n{prompt}\n', encoding='utf-8')
    output = history / f'{prefix}-response.md'
    events = history / f'{prefix}-events.jsonl'
    errors = history / f'{prefix}-stderr.txt'
    session = registry['roles'].get(role)
    attempt_path = history / f'{prefix}-attempt.json'
    attempt = {'phase': phase, 'role': role, 'prompt': prompt, 'session_id': session['id'] if session else None, 'status': 'started', 'kind': kind}
    save(attempt_path, attempt)
    args = command + ['exec']
    if session:
        args += ['resume', session['id']]
    else:
        args += ['--sandbox', 'read-only' if role in ('independent_reviewer', 'coordinator') else 'workspace-write']
    args += ['--json', '--model', settings['model'], '-c', 'model_reasoning_effort=' + json.dumps(settings['reasoning_effort']),
             '-c', 'project_doc_max_bytes=0', '--output-last-message', str(output), '-']
    if role == 'coordinator' and settings.get('tool_context'):
        args[-1:-1] = ['-c', 'mcp_servers.task_orchestrator.command=' + json.dumps(Path(sys.executable).as_posix()),
                      '-c', 'mcp_servers.task_orchestrator.default_tools_approval_mode="approve"',
                      '-c', 'mcp_servers.task_orchestrator.args=' + json.dumps([(ROOT / 'internal/orchestrator_tools.py').as_posix(), settings['tool_context']])]
    error_log = errors.open('w', encoding='utf-8')
    try:
        print(f'\n[{role.replace("_", " ").title()}] Starting agent call\n--------------------------------------', flush=True)
        process = subprocess.Popen(args, cwd=settings.get('project_dir', ROOT), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=error_log,
                                   text=True, encoding='utf-8', errors='replace', bufsize=1)
        attempt['pid'] = process.pid
        save(attempt_path, attempt)
    except BaseException:
        error_log.close()
        raise
    try:
        process.stdin.write(prompt)
        process.stdin.close()
        with events.open('w', encoding='utf-8') as log:
            for line in process.stdout:
                log.write(line)
                log.flush()
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if event.get('type') == 'thread.started' and event.get('thread_id'):
                    thread_id = event['thread_id']
                    if session and session['id'] != thread_id:
                        raise RuntimeError('Codex resumed an unexpected session')
                    if not session:
                        session = {'id': thread_id, 'tasks': 0}
                        registry['roles'][role] = session
                        save(registry_path, registry)
                    attempt['session_id'] = thread_id
                    save(attempt_path, attempt)
                item = event.get('item', {})
                if event.get('type') == 'item.completed' and item.get('type') == 'agent_message':
                    print(item.get('text', ''), flush=True)
        code = process.wait()
        if code or not session:
            attempt.update(status='failed', exit_code=code)
            save(attempt_path, attempt)
            raise CallFailed(f'Codex failed for {role} (exit {code}); see {events} and {errors}')
        response = output.read_text(encoding='utf-8-sig') if output.exists() else ''
        attempt.update(status='completed', response=response, exit_code=code)
        save(attempt_path, attempt)
        return response
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait()
        error_log.close()


def invoke(command, role, prompt, config, registry, registry_path, history, phase, previous=None, retry_used=False, decision_suffix=''):
    settings = dict(config['roles'][role])
    settings['project_dir'] = config.get('project_dir', str(ROOT))
    settings['tool_commands'] = config.get('tool_commands', {})
    review_python = config.get('review_python')
    if review_python and 'python' not in settings['tool_commands'] and role in ('working_reviewer', 'independent_reviewer'):
        # Preserve the virtualenv launcher path even when it is a symlink.
        interpreter = (Path(settings['project_dir']) / Path(review_python).expanduser()).absolute()
        prompt += (f'\nUse the configured Python interpreter `{interpreter}` for Python verification. '
                   'Its environment contains the project test dependencies.')
    decision_path = None
    if role == 'coordinator':
        state = json.loads((history / 'state.json').read_text(encoding='utf-8'))
        decision_path = history / f"decision-{state.get('attempt_after', 0)}{decision_suffix}.json"
        if decision_path.exists():
            decision = json.loads(decision_path.read_text(encoding='utf-8'))
            return decision['action'], decision['reason']
        context_path = history / 'tool-context.json'
        save(context_path, {'config': config, 'history': str(history), 'decision_path': str(decision_path)})
        settings['tool_context'] = context_path.as_posix()
        prompt += ('\nUse task_orchestrator tools to insert or reorder queued tasks or set their direct prerequisites if needed, then record one successful decide call. '
                   'Include the task argument only for RESUME. If a tool call is rejected, correct it and retry. '
                   'Your final prose is for humans only; Python will not parse it.')
    try:
        result = previous if previous is not None else call(command, role, prompt, settings, registry, registry_path, history, phase)
    except CallFailed as exc:
        # A failed follow-up may already have written a decision. Do not apply it
        # as a successful delivery; recovery will request a fresh decision.
        if decision_suffix and decision_path and decision_path.exists():
            raise
        if role != 'coordinator' or not registry['roles'].get(role):
            raise
        old = registry['roles'].pop(role)
        registry.setdefault('replacements', []).append({'old_session_id': old['id'], 'reason': str(exc), 'task_history': str(history)})
        save(registry_path, registry)
        prompt += '\nThe previous coordinator session failed. This is a new session. Read the current task and recorded history before deciding.'
        result = call(command, role, prompt, settings, registry, registry_path, history, phase, 'session_replacement')
    if role == 'coordinator':
        if not decision_path.exists():
            retry_prompt = (prompt + '\nYour previous response recorded no decision. '
                            'Call decide again and correct any rejected arguments. '
                            'Only RESUME accepts the task argument. Record one successful decision.')
            call(command, role, retry_prompt, settings, registry, registry_path, history, phase, 'decision_retry')
        if not decision_path.exists():
            raise RuntimeError('Coordinator did not record a decision after a retry; inspect its history and resume.')
        decision = json.loads(decision_path.read_text(encoding='utf-8'))
        return decision['action'], decision['reason']
    statuses = STATUSES
    parsed = parse_response(result, statuses)
    if parsed is None:
        if retry_used:
            raise RuntimeError('The response was invalid after one retry; inspect the recorded history.')
        options = ', '.join(sorted(statuses)) + (', or RESUME <task number>' if role == 'coordinator' else '')
        result = call(command, role, 'Your response did not follow the required structure. Start with one of ' + options + ' on the first line, followed by a human-readable explanation. Do not repeat the work; report its actual outcome.', settings, registry, registry_path, history, phase, 'format_retry')
        parsed = parse_response(result, statuses)
    if parsed is None:
        raise RuntimeError('The response was invalid after one retry; inspect the recorded history.')
    return parsed


def recover_attempt(history, after, phase, role, registry):
    paths = sorted(p for p in history.glob('[0-9][0-9][0-9][0-9]-attempt.json') if int(p.name[:4]) > after)
    if not paths:
        return None, None, False
    attempts = [json.loads(p.read_text(encoding='utf-8-sig')) for p in paths]
    attempt = attempts[-1]
    retry_used = any(item.get('kind') == 'format_retry' for item in attempts)
    if attempt['phase'] != phase or attempt['role'] != role:
        raise RuntimeError('Interrupted attempt does not match saved task phase.')
    if attempt['status'] == 'completed':
        return attempt, attempt['response'], retry_used
    if attempt.get('pid') and process_alive(attempt['pid']):
        raise RuntimeError(f"Previous Codex process {attempt['pid']} may still be running; wait for it to exit before resuming")
    session = registry['roles'].get(role)
    session_id = attempt.get('session_id') or (session and session['id'])
    if not session_id or not session or session['id'] != session_id:
        raise RuntimeError('Interrupted invocation has no matching saved session; inspect history manually.')
    return attempt, None, retry_used


def execute_task(args, config, task, history_root):
    project = Path(config.get('project_dir', ROOT))
    folder_key = directory_hash(task.parent)
    base = history_root / folder_key
    group = task_group(task, config.get('task_group_sessions', []))
    if group is None and config.get('task_group_sessions'):
        group = [task_id(task.name.split('-', 1)[0])]  # Inserted tasks get their own role sessions.
    group_key = hashlib.sha256(json.dumps(group).encode()).hexdigest()[:16] if group else None
    registry_path = base / (f'sessions-group-{group_key}.json' if group else 'sessions.json')
    registry = json.loads(registry_path.read_text(encoding='utf-8')) if registry_path.exists() else {'roles': {}}
    coordinator_path = base / 'coordinator-session.json'
    coordinator_registry = json.loads(coordinator_path.read_text(encoding='utf-8')) if coordinator_path.exists() else {'roles': {}}
    history = base / task.stem
    state_path = history / 'state.json'
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding='utf-8'))
        if state['phase'] == 'stopped' and args.resume_task:
            state['phase'] = state.get('stopped_phase', 'working_review')
            state['worker_loops'] = 0
            state['reviewer_loops'] = 0
            save(state_path, state)
        if state['phase'] in ('done', 'stopped'):
            raise RuntimeError(f"Task is {state['phase']}; inspect {state_path} before starting another run")
        if state.get('in_progress') and not args.resume_task:
            raise RuntimeError(f'An invocation was interrupted. Use resume for {task.name}.')
        saved_config = dict(state['config'])
        saved_config['roles'] = dict(saved_config.get('roles', {}))
        saved_config['roles'].setdefault('coordinator', config['roles']['coordinator'])
        if 'completed_file' not in saved_config and 'completed_file' in config:
            saved_config['completed_file'] = config['completed_file']
        # Scheduling and the review test environment can change on resume.
        runtime_settings = {'schedule', 'review_python', 'tool_commands'}
        for key in runtime_settings:
            saved_config.pop(key, None)
        if saved_config != {key: value for key, value in config.items() if key not in runtime_settings}:
            raise RuntimeError('Configuration changed during this task; restore it before resuming')
    else:
        if config.get('auto_commit') and git_output('status', '--porcelain', '--untracked-files=all', project_dir=project):
            raise RuntimeError('auto_commit requires a clean working tree before starting a task')
        state = {'phase': 'implement', 'worker_loops': 0, 'reviewer_loops': 0, 'feedback': '', 'config': config}
        partial = next((item for item in inventory(task.parent, history_root, config.get('completed_file'))[1] if item['file'] == task.name and item['status'] == 'partial'), None)
        if partial:
            state['feedback'] = 'Existing work is partial. Preserve completed work. Remaining work: ' + partial['remaining']
        elif args.resume_task:
            state['feedback'] = 'Existing work predates this runner. Inspect the working tree, task instructions, and recorded evidence before continuing; preserve completed work.'
        if not group:
            for role in ROLES:
                session = registry['roles'].get(role)
                if session and session['tasks'] >= config['tasks_per_session']:
                    del registry['roles'][role]
        save(registry_path, registry)
        save(state_path, state)
    requested_role = getattr(args, 'requested_role', None)
    if requested_role:
        phase_roles = {'implement': 'worker', 'worker_fix': 'worker', 'working_review': 'working_reviewer',
                       'reviewer_fix': 'working_reviewer', 'independent_review': 'independent_reviewer', 'coordinator': 'coordinator'}
        if state.get('in_progress') and phase_roles.get(state['phase']) != requested_role:
            raise RuntimeError(f"Interrupted {phase_roles.get(state['phase'])} call must be recovered before switching roles")
        if not state.get('in_progress') and phase_roles.get(state['phase']) != requested_role:
            old_phase = state['phase']
            state['phase'] = {'worker': 'worker_fix' if state.get('feedback') else 'implement',
                              'working_reviewer': 'working_review', 'independent_reviewer': 'independent_review',
                              'coordinator': 'coordinator'}[requested_role]
            state.setdefault('role_selections', []).append({'from_phase': old_phase, 'phase': state['phase'], 'role': requested_role})
            save(state_path, state)
    command = executable_command(args.codex)
    control = getattr(args, '_console_control', None)
    if control is None:
        control = ConsoleControl(base / 'console.json')
        args._console_control = control
        if sys.stdin.isatty():
            threading.Thread(target=control.read_console, daemon=True).start()
    with control.lock:
        control.task = task.name
        if args.resume_task and not control.launch and control.data.get('pause'):
            control.data['pause'] = False
            control.persist()
    common = (f'Task file: {task}\nRead the task and relevant referenced material. Inspect the current working tree. '
              'Preserve unrelated changes. Do not commit, stage changes, or edit the completion record. '
              'If blocked by permissions or required verification, report BLOCKED. '
              'If a decision is needed, including additional task proposals, report DECISION_REQUIRED with details. '
              'Start your final response with exactly PASS, CHANGES_REQUIRED, BLOCKED or DECISION_REQUIRED on its own line, '
              'followed by a nonempty explanation with findings and verification.\n')
    actions = {
        'implement': ('worker', 'Implement the task and run appropriate tests.'),
        'working_review': ('working_reviewer', 'Review the implementation and run appropriate tests. Report actionable findings.'),
        'worker_fix': ('worker', 'Address the review findings and run appropriate tests.'),
        'reviewer_fix': ('working_reviewer', 'Address the review findings yourself and run appropriate tests.'),
        'independent_review': ('independent_reviewer', 'Independently inspect the actual changes against the task and acceptance criteria. Run appropriate tests. Do not modify implementation files. Do not approve unverified required work.'),
        'coordinator': ('coordinator', 'Consider the reported issue and task requirements. Use insert_task for necessary tasks within the authorized project scope. Use reorder_task to adjust the queue after checking task prerequisites. Use decide to select CONTINUE_WORKER, CONTINUE_REVIEWER, STOP, or RESUME with a task number. Do not edit files directly. Stop if permission or a user scope decision is needed.'),
    }
    while state['phase'] not in ('done', 'stopped'):
        phase = state['phase']
        role, instruction = actions[phase]
        with control.lock:
            control.role = role
        active_registry = coordinator_registry if role == 'coordinator' else registry
        active_registry_path = coordinator_path if role == 'coordinator' else registry_path
        if phase == 'working_review' and config['initial_rework_by'] == 'working_reviewer':
            instruction += ' Fix issues yourself before reporting; report CHANGES_REQUIRED only for remaining issues.'
        if role == 'coordinator':
            prompt = (f'Task file: {task}\nCurrent task history: {history}\n'
                      'Read relevant task requirements and inspect current changes. '
                      'Preserve unrelated changes; do not commit or edit files.\n' + instruction)
        else:
            prompt = common + instruction
        prompt += '\nPrevious findings:\n' + (state['feedback'] or '(none)')
        previous = None
        retry_used = False
        if state.get('in_progress') and 'agent_result' not in state and not state.get('delivery'):
            attempt, previous, retry_used = recover_attempt(
                history, state.get('attempt_after', 0), phase, role, active_registry)
            if attempt and attempt['status'] != 'completed':
                prompt += '\nThe previous invocation was interrupted. Inspect the current working tree and prior work before continuing; do not repeat completed work.'
        elif not state.get('in_progress'):
            existing_attempts = list(history.glob('[0-9][0-9][0-9][0-9]-attempt.json'))
            state['attempt_after'] = max((int(p.name[:4]) for p in existing_attempts), default=0)
        fresh_phase = not state.get('in_progress')
        state['in_progress'] = True
        if fresh_phase:
            # Reserve guidance before the first call, so it shapes the work itself.
            with control.lock:
                pending = [m for m in control.data['messages'] if m['role'] in (None, role) and m['status'] == 'queued']
                if pending:
                    state['delivery'] = {'ids': [m['id'] for m in pending], 'messages': [dict(m) for m in pending],
                                         'attempt_after': state['attempt_after']}
                    save(state_path, state)
                    for m in pending:
                        m['role'] = role
                        m['status'] = 'delivering'
                    control.persist()
        save(state_path, state)
        if 'agent_result' not in state and not state.get('delivery'):
            status, detail = invoke(command, role, prompt, config, active_registry, active_registry_path, history, phase, previous, retry_used)
            state['agent_result'] = [status, detail]
            save(state_path, state)
        while True:
            with control.lock:
                delivery = state.get('delivery')
                if not delivery:
                    pending = [m for m in control.data['messages'] if m['role'] in (None, role) and m['status'] == 'queued']
                    if not pending:
                        # This lock is also held by command parsing: no accepted message can
                        # slip between the final queue check and closing this role.
                        control.lock.acquire()  # Hold through the phase transition.
                        break
                    delivery = {'ids': [m['id'] for m in pending], 'messages': [dict(m) for m in pending],
                                'attempt_after': max((int(p.name[:4]) for p in history.glob('[0-9][0-9][0-9][0-9]-attempt.json')), default=0)}
                    state['delivery'] = delivery
                    save(state_path, state)
                for m in control.data['messages']:
                    if m['id'] in delivery['ids'] and m['status'] == 'queued':
                        m['role'] = role
                        m['status'] = 'delivering'
                control.persist()
            follow_prompt = (prompt + '\nUser guidance for this role follows. Incorporate it into your work and report the complete current outcome.\n' +
                             '\n'.join(f"[{m['id']}] {m['text']}" for m in delivery['messages']))
            if 'result' in delivery:
                status, detail = delivery['result']
            else:
                attempt, follow_previous, follow_retry_used = recover_attempt(
                    history, delivery['attempt_after'], phase, role, active_registry)
                if attempt and attempt['status'] != 'completed':
                    follow_prompt += '\nThe previous delivery was interrupted. Inspect prior work and apply the guidance; do not repeat completed work.'
                    if role == 'coordinator':
                        delivery['decision_retry'] = max(int(p.name[:4]) for p in history.glob('[0-9][0-9][0-9][0-9]-attempt.json'))
                        save(state_path, state)
                status, detail = invoke(command, role, follow_prompt, config, active_registry, active_registry_path, history, phase,
                                        follow_previous, follow_retry_used, decision_suffix='-message-' + delivery['ids'][0] + (('-retry-' + str(delivery['decision_retry'])) if delivery.get('decision_retry') else ''))
            state['agent_result'] = [status, detail]
            # Persist result before marking delivery complete, so recovery never loses it.
            delivery['result'] = [status, detail]
            save(state_path, state)
            with control.lock:
                for m in control.data['messages']:
                    if m['id'] in delivery['ids'] and m['status'] != 'delivered':
                        m['status'] = 'delivered'
                        control.data['audit'].append({'action': 'delivered', 'message': dict(m)})
                control.persist()
            del state['delivery']
            save(state_path, state)
        try:
            status, detail = state['agent_result']
            with control.lock:
                if control.data.get('pause'):
                    save(state_path, state)
                    print(f'Paused after {role}; resume task {task.name}. History: {history}', flush=True)
                    control.role = None
                    raise PauseRequested()
            state.pop('agent_result', None)
            state['in_progress'] = False
            state['feedback'] = detail
            if phase == 'coordinator':
                state.pop('requested_resume', None)
                if status == 'STOP':
                    state['phase'] = 'stopped'
                elif status.startswith('RESUME '):
                    state['phase'] = 'stopped'
                    state['requested_resume'] = status.split(' ', 1)[1]
                else:
                    state['fix_origin'] = state.get('checkpoint_origin', 'working_review')
                    state['phase'] = 'worker_fix' if status == 'CONTINUE_WORKER' else 'reviewer_fix'
                    state['coordinator_interventions'] = state.get('coordinator_interventions', 0) + 1
                    if scheduling_mode(args, config) == 'dependencies':
                        _, entries = inventory(task.parent, history_root, config.get('completed_file'))
                        waiting = dependency_graph(
                            entries, allow_partial_dependencies=getattr(args, 'allow_partial_dependencies', False)
                        )
                        unmet = waiting[task_id(task.name.split('-', 1)[0])]
                        if unmet:
                            phase = state['phase']
                            state['phase'] = 'stopped'
                            state['feedback'] += '\nWaiting for prerequisites: ' + ', '.join(unmet)
            elif status in ('BLOCKED', 'DECISION_REQUIRED'):
                state['checkpoint_origin'] = phase
                state['phase'] = 'stopped' if state.get('coordinator_interventions', 0) >= 1 else 'coordinator'
            elif phase in ('implement', 'worker_fix', 'reviewer_fix'):
                state['phase'] = ('independent_review' if state.get('fix_origin') == 'independent_review' and phase in ('worker_fix', 'reviewer_fix') else 'working_review') if status == 'PASS' else 'stopped'
            elif phase == 'working_review':
                if status == 'PASS':
                    state['phase'] = 'independent_review'
                elif state['worker_loops'] >= config['max_worker_loops']:
                    state['checkpoint_origin'] = phase
                    state['feedback'] = 'Working review cycle limit reached. Findings:\n' + detail
                    state['phase'] = 'stopped' if state.get('coordinator_interventions', 0) >= 1 else 'coordinator'
                else:
                    state['worker_loops'] += 1
                    state['fix_origin'] = phase
                    state['phase'] = 'worker_fix' if config['initial_rework_by'] == 'worker' else 'reviewer_fix'
            else:
                if status == 'PASS':
                    state['phase'] = 'done'
                elif state['reviewer_loops'] >= config['max_reviewer_loops']:
                    state['checkpoint_origin'] = phase
                    state['feedback'] = 'Independent review cycle limit reached. Findings:\n' + detail
                    state['phase'] = 'stopped' if state.get('coordinator_interventions', 0) >= 1 else 'coordinator'
                else:
                    state['reviewer_loops'] += 1
                    state['fix_origin'] = phase
                    state['phase'] = 'reviewer_fix'
            if state['phase'] == 'done':
                completed_path = Path(config.get('completed_file', task.parent / '_completed.md'))
                record_completion(completed_path, task.parent, task.name)
                if config.get('auto_commit'):
                    marker = 'Orchestrator-Task: ' + str(task)
                    if marker not in git_output('log', '-1', '--format=%B', project_dir=project):
                        subprocess.run(['git', 'add', '-A'], cwd=project, check=True)
                        subprocess.run(['git', 'commit', '-m', f'Complete task {task.stem}', '-m', marker], cwd=project, check=True)
                counted = registry.setdefault('counted_tasks', [])
                if task.name not in counted:
                    counted.append(task.name)
                    for session in registry['roles'].values():
                        session['tasks'] += 1
                    save(registry_path, registry)
            if state['phase'] == 'stopped':
                state['stopped_phase'] = phase
            save(state_path, state)
            control.role = None
        finally:
            control.lock.release()
        print(f"Phase {phase}: {status}; next: {state['phase']}", flush=True)
    if state['phase'] == 'stopped':
        if state.get('requested_resume'):
            raise TaskSwitch(state['requested_resume'])
        raise RuntimeError(f'Workflow stopped: {state["feedback"]}\nHistory: {history}')
    print(f'Task review passed. History: {history}')


def completion_data(path):
    if not path.exists():
        return {'version': 1, 'task_directories': {}}
    data = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict) or data.get('version') != 1 or not isinstance(data.get('task_directories'), dict):
        raise ValueError(f'Invalid completion record: {path}')
    for key, names in data['task_directories'].items():
        if not isinstance(key, str) or not isinstance(names, list) or any(not isinstance(name, str) for name in names):
            raise ValueError(f'Invalid completion record: {path}')
    return data


def completed_names(path, folder):
    if path.suffix.casefold() != '.json':
        return {line.strip() for line in path.read_text(encoding='utf-8-sig').splitlines() if line.strip()} if path.exists() else set()
    data = completion_data(path)
    names = set(data['task_directories'].get(str(folder.resolve()), []))
    legacy = folder / '_completed.md'
    if legacy.exists():
        names.update(line.strip() for line in legacy.read_text(encoding='utf-8-sig').splitlines() if line.strip())
    return names


def record_completion(path, folder, name):
    # Completion files may be shared by runners with different task directories.
    key = hashlib.sha256(os.path.normcase(str(path.resolve())).encode()).hexdigest()
    lock_path = Path(tempfile.gettempdir()) / f'agent-orchestrator-completion-{key}.lock'
    with lock_path.open('a+b') as stream:
        stream.write(b'0')
        stream.flush()
        stream.seek(0)
        if os.name == 'nt':
            import msvcrt
            while True:
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.05)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            _record_completion(path, folder, name)
        finally:
            stream.seek(0)
            if os.name == 'nt':
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream, fcntl.LOCK_UN)


def _record_completion(path, folder, name):
    if path.suffix.casefold() != '.json':
        names = completed_names(path, folder)
        names.add(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + '.tmp')
        temporary.write_text('\n'.join(sorted(names)) + '\n', encoding='utf-8')
        os.replace(temporary, path)
        return
    data = completion_data(path)
    names = completed_names(path, folder)
    names.add(name)
    data['task_directories'][str(folder.resolve())] = sorted(names)
    save(path, data)


def inventory(folder, history_root, completed_file=None):
    pattern = re.compile(r'^([a-zA-Z]*)([0-9]+)-.+\.md$', re.IGNORECASE)
    tasks = []
    seen = set()
    for path in folder.iterdir():
        match = pattern.fullmatch(path.name)
        if not path.is_file() or not match or path.name.endswith('-feedback.md'):
            continue
        identifier = task_id(match.group(1) + match.group(2))
        if identifier in seen:
            raise ValueError(f'Duplicate task ID: {identifier}')
        seen.add(identifier)
        tasks.append((match.group(1).casefold(), int(match.group(2)), path.name, path))
    tasks.sort()
    completed = completed_names(Path(completed_file), folder) if completed_file else completed_names(folder / '_completed.md', folder)
    base = history_root / directory_hash(folder)
    inventory_path = base / 'tasks.json'
    saved = json.loads(inventory_path.read_text(encoding='utf-8-sig')) if inventory_path.exists() else {}
    prior = {entry['file']: entry for entry in saved.get('tasks', [])}
    entries = []
    for _, _, _, path in tasks:
        state_path = base / path.stem / 'state.json'
        state = json.loads(state_path.read_text(encoding='utf-8')) if state_path.exists() else None
        if state:
            phase = state['phase']
            status = 'finished' if phase == 'done' else 'stopped' if phase == 'stopped' else 'running'
        else:
            old = prior.get(path.name, {})
            phase = old.get('phase')
            status = 'partial' if old.get('status') == 'partial' else 'finished' if path.name in completed else old.get('status', 'not_started')
        old = prior.get(path.name, {})
        sort_key = old.get('sort_key', len(entries) * 1000 + 1000)
        if type(sort_key) is not int:
            raise ValueError(f'Invalid sort_key for {path.name}; use an integer')
        entry = {'id': path.name.split('-', 1)[0], 'file': path.name,
                 'sort_key': sort_key, 'status': status, 'phase': phase}
        if status != 'finished' and 'remaining' in old:
            entry['remaining'] = old['remaining']
        if 'depends' in old:
            entry['depends'] = old['depends']
        if status == 'partial' and (not isinstance(entry.get('remaining'), str) or not entry['remaining'].strip()):
            raise ValueError(f'Partial task {path.name} requires a nonempty remaining description')
        entries.append(entry)
    entries.sort(key=lambda entry: (entry['sort_key'], task_id(entry['id'])))
    return base, entries


def save_inventory(base, folder, entries):
    data = {'task_dir': str(folder),
            'task_files': {entry['id']: entry['file'] for entry in entries},
            'tasks': entries}
    save(base / 'tasks.json', data)
    return data


def execute(args):
    config = getattr(args, 'resolved_config', None) or resolve_config(args)
    folder = Path(config['task_dir']).expanduser().resolve()
    history_root = Path(config['orch_history_dir']).expanduser().resolve()
    if getattr(args, 'config_path', None):
        save(args.config_path, config)
    if args.max_tasks is not None and args.max_tasks < 1:
        raise ValueError('--max-tasks must be positive')
    insertion_dir = history_root / directory_hash(folder) / 'insertions'
    for journal in insertion_dir.glob('*.json'):
        operation = json.loads(journal.read_text(encoding='utf-8'))
        if operation.get('status') == 'prepared':
            from internal.orchestrator_tools import handle
            handle({'config': config, 'history': str(insertion_dir.parent)}, 'insert_task', operation['arguments'])
    base, entries = inventory(folder, history_root, config.get('completed_file'))
    use_dependencies = scheduling_mode(args, config) == 'dependencies'
    allow_partial_dependencies = getattr(args, 'allow_partial_dependencies', False)
    if use_dependencies:
        dependency_graph(entries)
    data = save_inventory(base, folder, entries)
    groups = config.get('task_group_sessions', [])
    if groups:
        grouped = {task_id(item) for group in groups for item in group}
        for journal in (base / 'insertions').glob('*.json'):
            inserted = json.loads(journal.read_text(encoding='utf-8'))
            if inserted.get('status') in ('prepared', 'completed') and (folder / inserted['file']).exists():
                grouped.add(task_id(inserted['id']))
        missing = [entry['id'] for entry in entries if task_id(entry['id']) not in grouped and entry['status'] != 'finished']
        if missing:
            raise ValueError('Every unfinished task must belong to a task_group_sessions group: ' + ', '.join(missing))
    if args.status:
        print(json.dumps(data, indent=2))
        return
    skip_partial = getattr(args, 'skip_partial', False)
    running = [entry for entry in entries if entry['status'] == 'running']
    stopped = [entry for entry in entries if entry['status'] == 'stopped']
    if len(running) > 1:
        raise RuntimeError('Multiple tasks have unfinished state; resolve them before continuing')
    if running and not args.resume_task and not stopped:
        raise RuntimeError(f"Task {running[0]['id']} is running; use resume {running[0]['id']}")
    pending = []
    for entry in stopped:
        path = base / Path(entry['file']).stem / 'state.json'
        saved_state = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
        if saved_state.get('requested_resume'):
            pending.append((entry, saved_state['requested_resume']))
    if stopped and not args.resume_task and not pending:
        task_history = base / Path(stopped[0]['file']).stem
        raise RuntimeError(f"Task {stopped[0]['file']} is stopped; inspect its history before continuing\nHistory: {task_history}")
    def run_task(entry):
        if use_dependencies:
            _, current_entries = inventory(folder, history_root, config.get('completed_file'))
            waiting = dependency_graph(current_entries, allow_partial_dependencies=allow_partial_dependencies)
            unmet = waiting[task_id(entry['id'])]
            if unmet:
                raise RuntimeError(f"Task {entry['id']} is waiting for: {', '.join(unmet)}")
        try:
            execute_task(args, config, folder / entry['file'], history_root)
        finally:
            new_base, new_entries = inventory(folder, history_root, config.get('completed_file'))
            save_inventory(new_base, folder, new_entries)

    def run_switch(source, target):
        visited = {task_id(source['id'])}
        while True:
            identifier = task_id(target)
            if identifier in visited:
                raise RuntimeError(f'Coordinator requested a circular task switch: {target}')
            visited.add(identifier)
            current_base, current_entries = inventory(folder, history_root, config.get('completed_file'))
            matches = [item for item in current_entries if task_id(item['id']) == identifier]
            if not matches:
                raise RuntimeError(f'Coordinator requested an unknown task: {target}')
            current = matches[0]
            if skip_partial and current['status'] == 'partial':
                raise RuntimeError(f'Coordinator requested partial task {target}; rerun without --skip-partial to follow the recorded switch')
            if current['status'] != 'finished':
                args.resume_task = current['id']
                args.requested_role = None
                try:
                    run_task(current)
                except TaskSwitch:
                    raise RuntimeError(f'Task {current["id"]} requested another task switch; inspect the recorded decisions before continuing.')
            source_path = current_base / Path(source['file']).stem / 'state.json'
            source_state = json.loads(source_path.read_text(encoding='utf-8'))
            source_state.pop('requested_resume', None)
            source_state['switch_completed'] = current['id']
            save(source_path, source_state)
            print(f"Task {current['id']} finished; task {source['id']} remains stopped for review.")
            return

    if pending and not args.resume_task:
        if len(pending) != 1 or (running and task_id(running[0]['id']) != task_id(pending[0][1])):
            raise RuntimeError('Conflicting pending task switches require inspection')
        run_switch(*pending[0])
        return
    count = 0
    if args.resume_task:
        selected = [entry for entry in entries if task_id(entry['id']) == task_id(args.resume_task)]
        if not selected:
            raise ValueError(f'Unknown task: {args.resume_task}')
        if selected[0]['status'] == 'finished':
            raise ValueError('The selected task is already finished')
        if running and running[0]['id'] != selected[0]['id']:
            raise RuntimeError('Another task is running; resume it first')
        try:
            run_task(selected[0])
        except TaskSwitch as switch:
            run_switch(selected[0], switch.target)
        return
    while True:
        if args.max_tasks is not None and count >= args.max_tasks:
            break
        candidates = eligible_tasks(entries, args, config)
        if not candidates:
            break
        try:
            run_task(candidates[0])
        except TaskSwitch as switch:
            run_switch(candidates[0], switch.target)
            return
        base, entries = inventory(folder, history_root, config.get('completed_file'))
        count += 1
    print(f'Finished {count} task(s).')



def interactive_console(args, config):
    """Keep a command prompt open while the normal runner works in a thread."""
    folder = Path(config['task_dir']).expanduser().resolve()
    history_root = Path(config['orch_history_dir']).expanduser().resolve()
    control = ConsoleControl(history_root / directory_hash(folder) / 'console.json')
    aliases = {'reviewer': 'working_reviewer', **{r: r for r in (*ROLES, 'coordinator')}}

    def reset_limits(identifier):
        if control.running and control.running.is_alive():
            print('Work is active; use /pause and wait before resetting limits.', flush=True)
            return
        try:
            base, entries = inventory(folder, history_root, config.get('completed_file'))
            stopped = [entry for entry in entries if entry['status'] == 'stopped'
                       and (identifier is None or task_id(entry['id']) == task_id(identifier))]
            if len(stopped) > 1:
                raise ValueError('Several tasks are stopped. Use /resetlimit TASK to choose one.')
            if not stopped:
                raise ValueError('No matching stopped task.')
            selected = stopped[0]
            state_path = base / Path(selected['file']).stem / 'state.json'
            state = json.loads(state_path.read_text(encoding='utf-8'))
            if state['phase'] != 'stopped' or state.get('in_progress'):
                raise ValueError('The task must be stopped with no call in progress.')
            state.update(worker_loops=0, reviewer_loops=0, coordinator_interventions=0)
            save(state_path, state)
        except (OSError, ValueError) as exc:
            print(f'Cannot reset limits: {exc}', flush=True)
            return
        print(f"Review limits reset for task {selected['id']}. Resume the task when ready.", flush=True)

    def launch(role_name, identifier):
        if control.running and control.running.is_alive():
            print('Work is already active; use /pause and wait before starting another role.', flush=True)
            return
        role = aliases.get(role_name.lstrip('@').lower()) if role_name else None
        if role_name and not role:
            print('Unknown role. Use /help for available roles.', flush=True)
            return
        try:
            base, entries = inventory(folder, history_root, config.get('completed_file'))
            selected = None
            if not role:
                running = [entry for entry in entries if entry['status'] == 'running']
                stopped = [entry for entry in entries if entry['status'] == 'stopped']
                # Let the main runner apply pending coordinator switches.
                pending_switch = any(
                    json.loads((base / Path(entry['file']).stem / 'state.json').read_text(encoding='utf-8')).get('requested_resume')
                    for entry in stopped if (base / Path(entry['file']).stem / 'state.json').exists()
                )
                unfinished = [] if pending_switch else running or stopped
                if len(unfinished) > 1:
                    raise ValueError('Several tasks need attention. Use /resume ROLE TASK to choose one.')
                if unfinished:
                    selected = unfinished[0]
            elif identifier:
                normalized = task_id(identifier)
                by_id = {task_id(entry['id']): entry for entry in entries}
                matches = [by_id[normalized]] if normalized in by_id else []
                if not matches:
                    number = re.sub(r'^[a-z]+', '', normalized)
                    same_number = {key: entry for key, entry in by_id.items()
                                   if re.sub(r'^[a-z]+', '', key) == number}
                    if len(same_number) == 1 and (normalized == number or number in same_number):
                        matches = list(same_number.values())
                    else:
                        message = f'No task {identifier} found.'
                        if len(same_number) > 1:
                            candidates = ', '.join(entry['id'] for entry in same_number.values())
                            message += f' Use an exact ID from these matches: {candidates}.'
                        raise ValueError(message)
            else:
                matches = [entry for entry in entries if entry['status'] in ('running', 'stopped')]
                if not matches:
                    matches = eligible_tasks(entries, args, config)
                elif len(matches) > 1:
                    raise ValueError('Several tasks need attention; specify a task number.')
            if role:
                if not matches or matches[0]['status'] == 'finished':
                    raise ValueError('No matching unfinished task; specify an unfinished task number.')
                selected = matches[0]
        except (OSError, ValueError, RuntimeError) as exc:
            print(f'Cannot start: {exc}', flush=True)
            return
        run_args = copy(args)
        run_args._console_control = control
        run_args.resume_task = selected['id'] if selected else None
        run_args.requested_role = role
        run_args.status = False
        def work():
            try:
                execute(run_args)
                # Continue the ordinary queue after the selected task completes.
                if selected:
                    run_args.resume_task = None
                    run_args.requested_role = None
                    if getattr(run_args, 'max_tasks', None) is not None:
                        run_args.max_tasks -= 1
                    if getattr(run_args, 'max_tasks', None) is None or run_args.max_tasks > 0:
                        execute(run_args)
            except PauseRequested:
                pass
            except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as exc:
                print(f'Orchestrator stopped: {exc}', flush=True)
            finally:
                with control.lock:
                    control.role = None
                    control.task = None
                print('Console ready. Use /help for commands.', flush=True)
        control.running = threading.Thread(target=work, daemon=False)
        if control.data.get('pause'):
            control.data['pause'] = False
            control.persist()
        if role:
            print(f"Starting {role} for task {selected['id']}", flush=True)
        elif selected:
            print(f"Resuming task {selected['id']} at its saved phase.", flush=True)
        else:
            print('Continuing the task queue.', flush=True)
        control.running.start()

    control.launch = launch
    control.reset_limits = reset_limits
    print('Orchestrator console ready. Use /help for commands.', flush=True)
    control.read_console()

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', nargs='?', choices=['resume', 'console'], help='Resume a task or open the interactive console')
    parser.add_argument('resume_task', nargs='?', help='Task number to resume')
    parser.add_argument('--config', help='Configuration file (default: project_dir/agent_orchestrator_config.json)')
    parser.add_argument('--codex', default='codex')
    parser.add_argument('--project-dir', '--project_dir', dest='project_dir', help='Agent working directory (default: current directory)')
    parser.add_argument('--task-dir', '--task_dir', dest='task_dir', help='Task directory (default: project_dir/tasks)')
    parser.add_argument('--orch-history-dir', '--orch_history_dir', dest='orch_history_dir', help='History directory (default: project_dir/.orchestrator-history)')
    parser.add_argument('--completed-file', '--completed_file', dest='completed_file', help='Completion record path (default: task_dir/_completed.md)')
    parser.add_argument('--max-tasks', type=int, help='Stop after this many completed tasks')
    parser.add_argument('--skip-partial', action='store_true', help='Skip tasks marked partial when continuing the queue')
    parser.add_argument('--allow-partial-dependencies', action='store_true',
                        help='In dependency mode, let partial tasks satisfy prerequisites for this run')
    parser.add_argument('--schedule', choices=('fixed', 'dependencies'),
                        help='Override the config scheduling mode for this invocation')
    parser.add_argument('--status', action='store_true', help='Show the task inventory without running agents')
    args = parser.parse_args()
    if (args.action == 'resume') != bool(args.resume_task):
        parser.error('Use resume TASK_NUMBER together')
    if args.resume_task and args.skip_partial:
        parser.error('--skip-partial continues the queue and cannot be used with resume TASK_NUMBER')
    try:
        args.resolved_config = resolve_config(args)
        with runner_lock(args.resolved_config):
            if args.action == 'console':
                interactive_console(args, args.resolved_config)
            else:
                execute(args)
    except PauseRequested:
        return 0
    except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as exc:
        print(f'Orchestrator stopped: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
