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
from contextlib import contextmanager
from graphlib import CycleError, TopologicalSorter

ROOT = Path(__file__).resolve().parent


def executable_command(executable):
    path = shutil.which(executable)
    if path is None:
        raise ValueError(f'Codex executable not found: {executable}')
    path = Path(path)
    if os.name == 'nt' and path.suffix.lower() in ('.cmd', '.bat', '.ps1'):
        script = path.parent / 'node_modules/@openai/codex/bin/codex.js'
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
    for key in ('project_dir', 'task_dir', 'orch_history_dir', 'completed_file'):
        if key in data and (not isinstance(data[key], str) or not data[key].strip()):
            raise ValueError(f'{key} must be a nonempty path')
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
        print(f'\n[{role.replace("_", " ").title()}] Starting agent call', flush=True)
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


def invoke(command, role, prompt, config, registry, registry_path, history, phase, previous=None, retry_used=False):
    settings = dict(config['roles'][role])
    settings['project_dir'] = config.get('project_dir', str(ROOT))
    decision_path = None
    if role == 'coordinator':
        state = json.loads((history / 'state.json').read_text(encoding='utf-8'))
        decision_path = history / f"decision-{state.get('attempt_after', 0)}.json"
        if decision_path.exists():
            decision = json.loads(decision_path.read_text(encoding='utf-8'))
            return decision['action'], decision['reason']
        context_path = history / 'tool-context.json'
        save(context_path, {'config': config, 'history': str(history), 'decision_path': str(decision_path)})
        settings['tool_context'] = context_path.as_posix()
        prompt += ('\nUse task_orchestrator tools to insert or reorder queued tasks or set their direct prerequisites if needed, then call decide exactly once. '
                   'Your final prose is for humans only; Python will not parse it.')
    try:
        result = previous if previous is not None else call(command, role, prompt, settings, registry, registry_path, history, phase)
    except CallFailed as exc:
        if role != 'coordinator' or not registry['roles'].get(role):
            raise
        old = registry['roles'].pop(role)
        registry.setdefault('replacements', []).append({'old_session_id': old['id'], 'reason': str(exc), 'task_history': str(history)})
        save(registry_path, registry)
        prompt += '\nThe previous coordinator session failed. This is a new session. Read the current task and recorded history before deciding.'
        result = call(command, role, prompt, settings, registry, registry_path, history, phase, 'session_replacement')
    if role == 'coordinator':
        if not decision_path.exists():
            raise RuntimeError('Coordinator finished without calling the decide tool; resume to retry.')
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
        # Scheduling controls which tasks can start, independently of saved role sessions.
        saved_config.pop('schedule', None)
        if saved_config != {key: value for key, value in config.items() if key != 'schedule'}:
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
    command = executable_command(args.codex)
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
        if state.get('in_progress'):
            attempts = sorted(history.glob('[0-9][0-9][0-9][0-9]-attempt.json'))
            attempts = [p for p in attempts if int(p.name[:4]) > state.get('attempt_after', 0)]
            if not attempts:
                # No attempt was recorded, so no subprocess could have been started.
                attempt = None
            else:
                attempt = json.loads(attempts[-1].read_text(encoding='utf-8-sig'))
                retry_used = any(json.loads(p.read_text(encoding='utf-8-sig')).get('kind') == 'format_retry' for p in attempts)
            if attempt is None:
                pass
            elif attempt['phase'] != phase or attempt['role'] != role:
                raise RuntimeError('Interrupted attempt does not match saved task phase.')
            elif attempt['status'] == 'completed':
                previous = attempt['response']
            else:
                if attempt.get('pid') and process_alive(attempt['pid']):
                    raise RuntimeError(f"Previous Codex process {attempt['pid']} may still be running; wait for it to exit before resuming")
                session = active_registry['roles'].get(role)
                if not attempt.get('session_id') and session:
                    # The registry is saved before the attempt receives the thread ID.
                    attempt['session_id'] = session['id']
                if not attempt.get('session_id') or not session or session['id'] != attempt['session_id']:
                    raise RuntimeError('Interrupted invocation has no matching saved session; inspect history manually.')
                prompt += '\nThe previous invocation was interrupted. Inspect the current working tree and prior work before continuing; do not repeat completed work.'
        else:
            existing_attempts = list(history.glob('[0-9][0-9][0-9][0-9]-attempt.json'))
            state['attempt_after'] = max((int(p.name[:4]) for p in existing_attempts), default=0)
        state['in_progress'] = True
        save(state_path, state)
        status, detail = invoke(command, role, prompt, config, active_registry, active_registry_path, history, phase, previous, retry_used)
        state['in_progress'] = False
        state['feedback'] = detail
        if phase == 'coordinator':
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
            if inserted.get('status') == 'completed':
                grouped.add(task_id(inserted['id']))
        missing = [entry['id'] for entry in entries if task_id(entry['id']) not in grouped and entry['status'] != 'finished']
        if missing:
            raise ValueError('Every unfinished task must belong to a task_group_sessions group: ' + ', '.join(missing))
    if args.status:
        print(json.dumps(data, indent=2))
        return
    skip_partial = getattr(args, 'skip_partial', False)
    queued_statuses = ('not_started',) if skip_partial else ('not_started', 'partial')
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
        candidates = [entry for entry in entries if entry['status'] == 'running'] or [
            entry for entry in entries if entry['status'] in queued_statuses
        ]
        if not candidates:
            break
        if use_dependencies:
            waiting = dependency_graph(entries, allow_partial_dependencies=allow_partial_dependencies)
            ready = [entry for entry in candidates if not waiting[task_id(entry['id'])]]
            if not ready:
                examples = '; '.join(f"{entry['id']} waits for {', '.join(waiting[task_id(entry['id'])])}"
                                     for entry in candidates[:5])
                raise RuntimeError(f'No eligible tasks have all prerequisites finished. {examples}')
            candidates = ready
        try:
            run_task(candidates[0])
        except TaskSwitch as switch:
            run_switch(candidates[0], switch.target)
            return
        base, entries = inventory(folder, history_root, config.get('completed_file'))
        count += 1
    print(f'Finished {count} task(s).')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', nargs='?', choices=['resume'], help='Resume an interrupted or stopped task')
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
    if bool(args.action) != bool(args.resume_task):
        parser.error('Use resume TASK_NUMBER together')
    if args.resume_task and args.skip_partial:
        parser.error('--skip-partial continues the queue and cannot be used with resume TASK_NUMBER')
    try:
        args.resolved_config = resolve_config(args)
        with runner_lock(args.resolved_config):
            execute(args)
    except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as exc:
        print(f'Orchestrator stopped: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
