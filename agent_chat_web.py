"""Local, single-conversation browser interface for the task orchestrator."""
from __future__ import annotations

import json
import copy
import hashlib
import os
import re
import tempfile
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit, parse_qs
import secrets
import subprocess
import sys
import threading
import webbrowser
from concurrent.futures import Future, ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import agent_orchestrator as runner
from internal.communicator_tools import validate_handoff
from internal.codex_models import list_codex_models
from internal.orchestrator_tools import handle as handle_orchestrator_tool
from internal.task_setup import create_task_plan


class AgentIntelligenceValidationError(ValueError):
    def __init__(self, findings):
        super().__init__('Validation failed. Settings were not saved.')
        self.findings = findings


class ResetRecoveryRequired(RuntimeError):
    pass


def choose_project_directory():
    # Tk must run on the main thread on macOS; the HTTP handler runs in a worker.
    script = (
        'import json, tkinter as tk; from tkinter import filedialog; '
        'root = tk.Tk(); root.withdraw(); '
        'path = filedialog.askdirectory(title="Choose project directory", mustexist=True); '
        'root.destroy(); print(json.dumps(path))'
    )
    try:
        result = subprocess.run([sys.executable, '-c', script], capture_output=True, text=True, encoding='utf-8')
        if result.returncode:
            raise RuntimeError('Could not open the directory picker. Enter the project directory manually.')
        return json.loads(result.stdout)
    except (OSError, ValueError) as exc:
        raise RuntimeError('Could not open the directory picker. Enter the project directory manually.') from exc


CHAT_INITIAL_MESSAGE_LIMIT = 200
CHAT_OLDER_MESSAGE_LIMIT = 50
PROJECT_FILE_SEARCH_LIMIT = 50
PROJECT_FILE_INDEX_TTL = 60.0


class AgentIntelligenceValidationCache:
    """Share successful probes and concurrent requests for the same Codex command."""
    def __init__(self):
        self.lock = threading.Lock()
        self.validated = set()
        self.in_progress = {}

    def validate(self, command, pair, speed='normal'):
        key = (tuple(command), pair, speed)
        with self.lock:
            if key in self.validated:
                return
            future = self.in_progress.get(key)
            owner = future is None
            if owner:
                future = self.in_progress[key] = Future()
        if not owner:
            return future.result()
        try:
            if speed == 'normal':
                runner.check_agent_intelligence(command, *pair)
            else:
                runner.check_agent_intelligence(command, *pair, speed=speed)
        except BaseException as exc:
            with self.lock:
                del self.in_progress[key]
                future.set_exception(exc)
            raise
        else:
            with self.lock:
                self.validated.add(key)
                del self.in_progress[key]
                future.set_result(None)


class ChatService:
    """Persist chat turns and serialize calls to the Communicator session."""
    def __init__(self, args, config, invoke=None, intelligence_cache=None):
        self.args = args
        self.config = config
        base = Path(config['orch_history_dir']) / runner.directory_hash(Path(config['task_dir']).resolve(), Path(config['orch_history_dir']))
        chat_root = Path(config['orch_history_dir']) / 'web-chat' / runner.directory_hash(Path(config['task_dir']).resolve(), Path(config['orch_history_dir']))
        self.history = chat_root / 'history.json'
        self.session = base / 'coordinator-session.json'
        self.communicator_session = base / 'communicator-session.json'
        self.call_history = chat_root / 'communicator-calls'
        self.lock = threading.RLock()
        self.intelligence_cache = intelligence_cache or AgentIntelligenceValidationCache()
        self.model_catalog = None
        self.model_refresh_lock = threading.Lock()
        self.file_index_lock = threading.Lock()
        self.file_index_entries = None
        self.file_index_updated = 0.0
        self.invoke = invoke or self._invoke
        self.worker = None
        self.busy = False
        self.direct_role_chat = False
        self.chat_cancel = None
        self.chat_process = None
        self.chat_cancellable = False
        self.trust_next_call = False
        self.restart_required = False
        self.workflow_starting = False
        self.control = runner.create_console_control(args, config)
        self.control.event_sink = self._workflow_event
        self.control.activity_sink = self._agent_activity
        self.active_agents = {}
        self.message_revision = 0
        self.message_revisions = {}
        self.progress = []
        self.messages = json.loads(self.history.read_text(encoding='utf-8')) if self.history.exists() else []
        if self.messages and self.messages[-1]['role'] == 'user':
            message = ('The previous response was interrupted. Queued messages can be resumed.'
                       if any(m.get('queued') for m in self.messages) else
                       'The previous response was interrupted. Please send your message again.')
            self.messages.append({'role': 'error', 'text': message, 'timestamp': self._message_timestamp()})
            self._save()

    def _save(self):
        runner.save(self.history, self.messages)

    @staticmethod
    def _message_timestamp():
        return datetime.now(timezone.utc).isoformat(timespec='seconds')

    def state(self, *, before=None, after=None, revision=None):
        with self.lock:
            running = self.workflow_starting or bool(self.control.running and self.control.running.is_alive())
            coordinator = self.control.coordinator_process
            cancellable = bool(self.control.coordinator_session_ready and coordinator and coordinator.poll() is None)
            total_messages = len(self.messages)
            if before is not None and after is not None:
                raise ValueError('Choose either a message cursor before or after the current window.')
            if before is not None:
                try:
                    end = max(0, min(int(before), total_messages))
                except (TypeError, ValueError):
                    raise ValueError('Invalid older message cursor.') from None
                start = max(0, end - CHAT_OLDER_MESSAGE_LIMIT)
                messages = self.messages[start:end]
            elif after is not None:
                try:
                    start = max(0, min(int(after), total_messages))
                except (TypeError, ValueError):
                    raise ValueError('Invalid newer message cursor.') from None
                messages = self.messages[start:]
            else:
                start = max(0, total_messages - CHAT_INITIAL_MESSAGE_LIMIT)
                messages = self.messages[start:]
            pending_approval = None if self.busy or self.workflow_starting else next(({'id': m['approval_request']['id'],
                                                                                        'kind': m['approval_request']['kind']}
                                                                                       for m in reversed(self.messages)
                                                                                       if m.get('approval_request', {}).get('status') == 'pending'), None)
            try:
                revision = int(revision) if revision is not None else self.message_revision
            except (TypeError, ValueError):
                raise ValueError('Invalid message revision.') from None
            updates = [{'index': index, 'message': dict(self.messages[index])}
                       for index, changed in self.message_revisions.items() if changed > revision]
            return {'messages': [dict(m) for m in messages],
                    'message_revision': self.message_revision, 'message_updates': updates,
                    'active_agents': [dict(agent, id=key) for key, agent in self.active_agents.items()],
                    'message_start': start, 'total_messages': total_messages,
                    'has_older_messages': start > 0,
                    'queued_message_indexes': [index for index, message in enumerate(self.messages) if message.get('queued')],
                    'busy': self.busy, 'chat_cancellable': self.chat_cancellable,
                    'direct_role_chat': self.direct_role_chat,
                    'queued_messages': sum(bool(m.get('queued')) for m in self.messages), 'workflow_running': running,
                    'pending_codex_approval': pending_approval,
                    'coordinator_cancellable': bool(cancellable and self.control.active_interruptible_role == 'coordinator'),
                    'workflow_cancellable_role': self.control.active_interruptible_role if cancellable else None,
                    'task': self.control.task, 'role': self.control.role,
                    'independent_reviewer_enabled': runner.independent_reviewer_enabled(self.config),
                    'pause_after_role': self.control.data.get('pause_after_role'),
                    'pause_after_task': bool(self.control.data.get('pause_after_task'))}

    def search_messages(self, query, view='mixed'):
        if not isinstance(query, str) or len(query) > 200:
            raise ValueError('Enter a search of up to 200 characters.')
        if view not in ('mixed', 'workflow', 'conversation'):
            raise ValueError('Select a valid message view.')
        needle = query.strip().casefold()
        if not needle:
            return {'messages': [], 'total_matches': 0}
        matches = []
        with self.lock:
            for index, message in enumerate(self.messages):
                role = message.get('role')
                text = str(message.get('text', ''))
                conversation = role == 'communicator' or (
                    role == 'user' and message.get('channel') != 'workflow' and
                    not text.lstrip().startswith('/'))
                if view == 'conversation' and not conversation:
                    continue
                if view == 'workflow' and conversation:
                    continue
                if needle in text.casefold():
                    matches.append({'index': index, **dict(message)})
        return {'messages': matches, 'total_matches': len(matches)}

    def search_project_files(self, query):
        if not isinstance(query, str) or len(query) > 500:
            raise ValueError('Enter a file search of up to 500 characters.')
        needle = query.strip().replace('\\', '/').casefold()
        root = Path(self.config['project_dir']).resolve()
        with self.file_index_lock:
            if (self.file_index_entries is None or
                    time.monotonic() - self.file_index_updated >= PROJECT_FILE_INDEX_TTL):
                entries = []
                for current, directories, files in os.walk(root, topdown=True, followlinks=False,
                                                           onerror=lambda _error: None):
                    parent = Path(current)
                    directories[:] = sorted(name for name in directories
                                            if name.casefold() != '.git' and not (parent / name).is_symlink())
                    for name in directories:
                        relative = (parent / name).relative_to(root).as_posix()
                        entries.append({'path': relative, 'kind': 'directory'})
                    for name in files:
                        path = parent / name
                        if path.is_symlink():
                            continue
                        relative = path.relative_to(root).as_posix()
                        entries.append({'path': relative, 'kind': 'file'})
                entries.sort(key=lambda item: (item['path'].casefold(), item['kind'] != 'directory'))
                self.file_index_entries = entries
                self.file_index_updated = time.monotonic()
            entries = self.file_index_entries

        if not needle:
            matches = [item for item in entries if '/' not in item['path']]
            matches.sort(key=lambda item: (item['kind'] != 'directory', item['path'].casefold()))
        elif '/' in needle:
            matches = []
            for item in entries:
                display_path = item['path'] + ('/' if item['kind'] == 'directory' else '')
                folded_path = display_path.casefold()
                if item['kind'] == 'directory' and folded_path == needle:
                    continue
                if needle in folded_path:
                    matches.append((0 if folded_path.startswith(needle) else 1,
                                    folded_path.count('/'), item['path'].casefold(), item))
            matches = [item[-1] for item in sorted(matches, key=lambda match: match[:3])]
        else:
            matches = []
            for item in entries:
                name = item['path'].rsplit('/', 1)[-1].casefold()
                if needle in name:
                    matches.append((0 if name.startswith(needle) else 1,
                                    name, item['path'].casefold(), item))
            matches = [item[-1] for item in sorted(matches, key=lambda match: match[:3])]
        has_more = len(matches) > PROJECT_FILE_SEARCH_LIMIT
        items = []
        for item in matches[:PROJECT_FILE_SEARCH_LIMIT]:
            path = item['path'] + ('/' if item['kind'] == 'directory' else '')
            items.append({'path': path, 'kind': item['kind']})
        return {'items': items, 'has_more': has_more}

    def workflow_role(self, role):
        if role not in runner.WORKFLOW_PHASES.values():
            raise ValueError('Invalid workflow role.')
        if role == 'independent_reviewer' and not runner.independent_reviewer_enabled(self.config):
            raise ValueError('Independent reviewer is disabled in workflow settings.')
        return role

    def remaining_credits(self):
        try:
            command = runner.executable_command(getattr(self.args, 'codex', 'codex'))
        except ValueError:
            return {'limits': None}
        return {'limits': runner.read_codex_rate_limits(command, self.config.get('project_dir', runner.ROOT))}

    def submit(self, message):
        if not isinstance(message, str) or not message.strip() or len(message) > 100000:
            raise ValueError('Enter a message of up to 100,000 characters.')
        with self.lock:
            if self.restart_required:
                raise RuntimeError('Restart the orchestrator to apply saved configuration before continuing.')
            if not self.busy:
                self._ensure_previous_chat_stopped()
            turn = {'role': 'user', 'text': message, 'timestamp': self._message_timestamp()}
            if self.busy or any(m.get('queued') for m in self.messages):
                turn['queued'] = True
            self.messages.append(turn)
            try:
                self._save()
            except BaseException:
                self.messages.pop()
                raise
            if self.busy:
                return
            first = next((m for m in self.messages if m.get('queued')), turn)
            self._start_chat_turn(first)

    def _start_chat_turn(self, first):
        was_queued = first.pop('queued', False)
        try:
            self._save()
        except BaseException:
            if was_queued:
                first['queued'] = True
            raise
        self.busy = True
        self.progress = []
        self.chat_cancel = threading.Event()
        self.chat_cancellable = True
        self.worker = threading.Thread(target=self._answer, args=(first['text'],), daemon=False)
        try:
            self.worker.start()
        except BaseException:
            self.busy = self.chat_cancellable = False
            if was_queued:
                first['queued'] = True
                self._save()
            raise

    def resume_queued_chat(self):
        with self.lock:
            if self.restart_required:
                raise RuntimeError('Restart the orchestrator to apply saved configuration before continuing.')
            if self.busy:
                raise RuntimeError('A chat response is already in progress.')
            self._ensure_previous_chat_stopped()
            pending = next((m for m in self.messages if m.get('queued')), None)
            if pending is None:
                raise ValueError('No queued chat messages.')
            self._start_chat_turn(pending)

    def _ensure_previous_chat_stopped(self):
        attempts = sorted(self.call_history.glob('[0-9][0-9][0-9][0-9]-attempt.json'))
        if attempts:
            attempt = json.loads(attempts[-1].read_text(encoding='utf-8-sig'))
            if attempt.get('status') == 'started' and attempt.get('pid') and runner.process_alive(attempt['pid']):
                raise RuntimeError('The previous chat process may still be running; wait for it to exit before sending another message.')

    def _chat_process_started(self, process):
        with self.lock:
            self.chat_process = process
            cancelled = self.chat_cancel and self.chat_cancel.is_set()
        if cancelled:
            runner.interrupt_chat_process(process)

    def stop_chat(self):
        with self.lock:
            if not self.busy or not self.chat_cancellable:
                raise RuntimeError('No chat response can be stopped right now.')
            self.chat_cancel.set()
            self.chat_cancellable = False
            process = self.chat_process
        if process:
            runner.interrupt_chat_process(process)

    def _task_entry(self, identifier):
        folder = Path(self.config['task_dir']).resolve()
        base, entries = runner.inventory(folder, Path(self.config['orch_history_dir']), self.config.get('completed_file'))
        matches = [entry for entry in entries if runner.task_id(entry['id']) == runner.task_id(identifier)]
        if len(matches) != 1:
            raise ValueError('Task not found.')
        return folder, base, matches[0]

    def tasks(self):
        folder = Path(self.config['task_dir']).resolve()
        base, entries = runner.inventory(folder, Path(self.config['orch_history_dir']), self.config.get('completed_file'))
        for entry in entries:
            entry['last_activity'] = runner.task_last_activity(base, entry)
        return entries

    def task_history(self):
        folder = Path(self.config['task_dir']).resolve()
        base, entries = runner.inventory(folder, Path(self.config['orch_history_dir']), self.config.get('completed_file'))
        tasks = []
        for entry in entries:
            history = base / Path(entry['file']).stem
            attempts = []
            for path in sorted(history.glob('[0-9][0-9][0-9][0-9]-attempt.json')):
                attempt = json.loads(path.read_text(encoding='utf-8-sig'))
                attempts.append({'number': path.name[:4], 'role': attempt.get('role', ''),
                                 'phase': attempt.get('phase', ''), 'kind': attempt.get('kind', ''),
                                 'status': attempt.get('status', ''), 'prompt': attempt.get('prompt', ''),
                                 'response': attempt.get('response', '')})
            if attempts:
                tasks.append({'id': entry['id'], 'file': entry['file'], 'attempts': attempts})
        return tasks

    def blocked_notifications(self):
        history_root = Path(self.config['orch_history_dir']).expanduser().resolve()
        task_dir = Path(self.config['task_dir']).expanduser().resolve()
        base = history_root / runner.directory_hash(task_dir, history_root)
        directory = base / 'blocked-notifications'
        notifications = []
        if not directory.exists():
            return {'notifications': notifications}
        for path in sorted(directory.glob('*.json')):
            if not re.fullmatch(r'[0-9a-f]{24}\.json', path.name):
                continue
            try:
                item = json.loads(path.read_text(encoding='utf-8-sig'))
                history_task = item.get('history_task')
                decision_file = item.get('decision_file')
                if (item.get('id') != path.stem or not isinstance(history_task, str) or
                        history_task in ('.', '..') or Path(history_task).name != history_task or
                        not isinstance(decision_file, str) or
                        not re.fullmatch(r'decision-[A-Za-z0-9-]+\.json', decision_file)):
                    continue
                decision_path = (base / history_task / decision_file).resolve()
                decision_path.relative_to(base.resolve())
                decision = json.loads(decision_path.read_text(encoding='utf-8-sig'))
                action = decision.get('action')
                if not isinstance(action, str) or not action.startswith('RESUME '):
                    continue
                if runner.task_id(action.split(' ', 1)[1]) != runner.task_id(item['target_task']):
                    continue
                created_at = item.get('created_at', 0)
                if type(created_at) not in (int, float):
                    created_at = 0
                notifications.append({
                    'id': item['id'], 'task': item['task'], 'target_task': item['target_task'],
                    'created_at': created_at, 'done': bool(item.get('done', False)),
                    'message': str(decision.get('reason', 'The coordinator did not record a message.')),
                })
            except (OSError, ValueError, KeyError, TypeError):
                continue
        notifications.sort(key=lambda item: (item['created_at'], item['id']), reverse=True)
        return {'notifications': notifications}

    def set_blocked_notification_done(self, identifier, done):
        if not isinstance(identifier, str) or not re.fullmatch(r'[0-9a-f]{24}', identifier) or type(done) is not bool:
            raise ValueError('Invalid blocked decision update.')
        history_root = Path(self.config['orch_history_dir']).expanduser().resolve()
        task_dir = Path(self.config['task_dir']).expanduser().resolve()
        base = history_root / runner.directory_hash(task_dir, history_root)
        path = base / 'blocked-notifications' / (identifier + '.json')
        if not path.is_file():
            raise ValueError('Blocked decision not found.')
        item = json.loads(path.read_text(encoding='utf-8-sig'))
        if item.get('id') != identifier:
            raise ValueError('Blocked decision not found.')
        item['done'] = done
        runner.save(path, item)
        return {'id': identifier, 'done': done}

    def task(self, identifier):
        folder, base, entry = self._task_entry(identifier)
        content = (folder / entry['file']).read_bytes()
        history = base / Path(entry['file']).stem
        state_path = history / 'state.json'
        state_bytes = state_path.read_bytes() if state_path.exists() else b''
        state = json.loads(state_bytes.decode('utf-8-sig')) if state_bytes else {}
        reviews = []
        for path in sorted(history.glob('[0-9][0-9][0-9][0-9]-attempt.json')):
            attempt_bytes = path.read_bytes()
            attempt = json.loads(attempt_bytes.decode('utf-8-sig'))
            if (attempt.get('role') in ('working_reviewer', 'independent_reviewer') and
                    (attempt.get('response') or attempt.get('response_edits'))):
                reviews.append({'role': attempt['role'], 'text': attempt['response'], 'attempt': path.name[:4],
                                'version': hashlib.sha256(attempt_bytes).hexdigest()})
        markdown = content.decode('utf-8-sig')
        return {'task': entry, 'content': markdown, 'editable_content': markdown,
                'version': hashlib.sha256(content).hexdigest(),
                'feedback': state.get('feedback', ''), 'feedback_version': hashlib.sha256(state_bytes).hexdigest(), 'has_state': bool(state_bytes), 'reviews': reviews}

    def save_findings(self, identifier, content, version, reviews=None):
        if ((content is not None and (not isinstance(content, str) or len(content) > 1000000)) or
                (version is not None and not isinstance(version, str)) or
                (content is None) != (version is None) or
                (content is None and reviews is None)):
            raise ValueError('Invalid review findings.')
        if reviews is not None and not isinstance(reviews, list):
            raise ValueError('Invalid reviewer responses.')
        if any(not isinstance(item, dict) or not isinstance(item.get('attempt'), str) or
               not re.fullmatch(r'\d{4}', item['attempt']) or not isinstance(item.get('version'), str) or
               not isinstance(item.get('text'), str) or len(item['text']) > 1000000 for item in reviews or []):
            raise ValueError('Invalid reviewer responses.')
        with self.lock:
            if self.busy or self.workflow_starting or (self.control.running and self.control.running.is_alive()):
                raise RuntimeError('Wait for the active chat or pause the workflow before saving findings.')
            folder, base, entry = self._task_entry(identifier)
            task = folder / entry['file']
            history = base / task.stem
            state_path = history / 'state.json'
            state = None
            if content is not None and not state_path.exists():
                raise ValueError('No workflow feedback exists for this task yet.')
            if state_path.exists():
                current_state = state_path.read_bytes()
                if content is not None and hashlib.sha256(current_state).hexdigest() != version:
                    raise RuntimeError('Review findings changed on disk. Reload the task before saving.')
                state = json.loads(current_state.decode('utf-8-sig'))
                if state.get('in_progress') or 'agent_result' in state or state.get('delivery'):
                    raise RuntimeError('Recover the interrupted call before editing findings.')

            review_updates = []
            if reviews is not None:
                if len({item['attempt'] for item in reviews}) != len(reviews):
                    raise ValueError('Reviewer attempt numbers must be unique.')
                current_review_paths = {
                    path.name[:4]: path for path in history.glob('[0-9][0-9][0-9][0-9]-attempt.json')
                    if not path.is_symlink()
                }
                submitted_numbers = {item['attempt'] for item in reviews}
                existing_review_numbers = set()
                for number, path in current_review_paths.items():
                    attempt_bytes = path.read_bytes()
                    attempt = json.loads(attempt_bytes.decode('utf-8-sig'))
                    if (attempt.get('role') in ('working_reviewer', 'independent_reviewer') and
                            (attempt.get('response') or attempt.get('response_edits'))):
                        existing_review_numbers.add(number)
                        update = next((item for item in reviews if item['attempt'] == number), None)
                        if update is None:
                            raise RuntimeError('Reviewer responses changed on disk. Reload the task before saving.')
                        if hashlib.sha256(attempt_bytes).hexdigest() != update['version']:
                            raise RuntimeError('Reviewer responses changed on disk. Reload the task before saving.')
                        if attempt['response'] != update['text']:
                            attempt.setdefault('response_edits', []).append(
                                {'previous': attempt['response'], 'updated': update['text']})
                            attempt['response'] = update['text']
                            review_updates.append((path, attempt))
                if submitted_numbers != existing_review_numbers:
                    raise RuntimeError('Reviewer responses changed on disk. Reload the task before saving.')

            if state is not None and content is not None:
                previous = state.get('feedback', '')
                if content != previous:
                    state.setdefault('feedback_edits', []).append({'previous': previous, 'updated': content})
                    state['feedback'] = content
                    state.pop('pending_findings_change', None)
            # Validate every submitted version before writing, then use atomic file replacements.
            for path, attempt in review_updates:
                runner.save(path, attempt)
            if state is not None and content is not None and content != previous:
                runner.save(state_path, state)
            return self.task(identifier)

    def save_task(self, identifier, content, version):
        if not isinstance(content, str) or not isinstance(version, str) or len(content) > 1000000:
            raise ValueError('Invalid task content.')
        with self.lock:
            if self.busy or self.workflow_starting or (self.control.running and self.control.running.is_alive()):
                raise RuntimeError('Wait for the active chat or pause the workflow before saving task changes.')
            folder, _, entry = self._task_entry(identifier)
            path = folder / entry['file']
            if path.is_symlink():
                raise ValueError('Cannot edit a symlinked task.')
            original = path.read_bytes()
            if hashlib.sha256(original).hexdigest() != version:
                raise RuntimeError('Task changed on disk. Reload it before saving.')
            body = original.decode('utf-8-sig').replace('\r\n', '\n')
            content = content.replace('\r\n', '\n')
            if content.rstrip('\n') != body.rstrip('\n'):
                runner.write_task_markdown(path, original, content)
            return self.task(identifier)

    def agent_prompts(self):
        path = runner.agent_prompts_path(self.config)
        content = runner.read_agent_prompt_file(self.config)
        data = {} if content is None else json.loads(content.decode('utf-8-sig'))
        config = dict(self.config)
        config.setdefault('initial_rework_by', 'worker')
        mode = runner.workflow_mode(config)
        final_phase = 'independent_review' if runner.independent_reviewer_enabled(config) else 'working_review'
        templates = {'phases': {}, 'chat': {}}
        for phase, role in runner.WORKFLOW_PHASES.items():
            state = {'feedback': '[Previous findings, if any]', 'last_worker_report': '[Worker report, when available]'}
            if phase == 'intelligent_work':
                state.update(need_help_request='[Problem and attempted approaches]', need_help_origin='implement')
            prompt = runner.workflow_prompt(config, self.args, '[Task file path]', '[Task history path]',
                                            state, phase, mode, final_phase, '[EDITABLE GUIDANCE]')
            prompt = runner.append_review_python(prompt, config, role)
            if role == 'coordinator':
                prompt += runner.COORDINATOR_TOOL_INSTRUCTIONS
            elif phase == 'make_decision':
                prompt += runner.DECISION_MAKER_TOOL_INSTRUCTIONS
            templates['phases'][phase] = runner.append_tool_commands(prompt, config)
        decision_templates = (
            ('make_decision_upgrade', 'upgrade_decision',
             {'feedback': '[Previous findings, if any]', 'checkpoint_status': 'UPGRADE',
              'checkpoint_detail': '[Exact UPGRADE request]'}),
        )
        for key, phase, state in decision_templates:
            role = runner.WORKFLOW_PHASES[phase]
            prompt = runner.workflow_prompt(config, self.args, '[Task file path]', '[Task history path]',
                                            state, phase, mode, final_phase, '[EDITABLE GUIDANCE]')
            if role == 'coordinator':
                prompt += runner.COORDINATOR_TOOL_INSTRUCTIONS
            templates['phases'][key] = runner.append_tool_commands(prompt, config)
        for role in runner.DEFAULT_AGENT_PROMPTS['chat']:
            prompt = runner.chat_prompt(config, role, '[User message]', getattr(self.args, 'config_path', None),
                                        guidance='[EDITABLE GUIDANCE]')
            settings = {'communicator_context': '[Runtime context file]'} if role == 'communicator' else {}
            prompt = runner.append_tool_commands(prompt, config)
            templates['chat'][role] = runner.append_communicator_bridge(prompt, role, settings)
        return {
            'templates': templates,
            'prompts': runner.validate_agent_prompts(data, path),
            'path': str(path),
            'version': hashlib.sha256(content).hexdigest() if content is not None else None,
        }

    def save_agent_prompts(self, changes, version):
        path = runner.agent_prompts_path(self.config)
        runner.validate_agent_prompts(changes, path)
        with self.lock:
            content = runner.read_agent_prompt_file(self.config)
            current_version = hashlib.sha256(content).hexdigest() if content is not None else None
            if version != current_version:
                raise RuntimeError('Agent instructions changed on disk. Reopen the editor before saving.')
            data = {} if content is None else json.loads(content.decode('utf-8-sig'))
            if 'make_decision_help' in data.get('phases', {}):
                data['phases'].setdefault('intelligent_work', data['phases']['make_decision_help'])
                del data['phases']['make_decision_help']
            for section, entries in changes.items():
                data.setdefault(section, {}).update(entries)
            runner.save(path, data)
            return self.agent_prompts()

    def _project_config_snapshot(self):
        path = Path(self.args.config_path)
        content = path.read_bytes()
        return path, json.loads(content.decode('utf-8-sig')), hashlib.sha256(content).hexdigest()

    def agent_intelligence(self):
        path, data, version = self._project_config_snapshot()
        return {'path': str(path), 'version': version, 'communicator_inherits': 'communicator' not in data['roles'],
                'backend': 'codex', 'choices': self.model_catalog,
                'roles': {role: {**{key: runner.role_settings(data, role)[key] for key in runner.AGENT_INTELLIGENCE_KEYS},
                                 'speed': runner.role_settings(data, role).get('speed', 'normal')}
                          for role in runner.AGENT_ROLES}}

    def refresh_agent_intelligence_choices(self, backend):
        if backend != 'codex':
            raise ValueError('Select a supported backend.')
        with self.model_refresh_lock:
            command = runner.executable_command(self.args.codex)
            self.model_catalog = list_codex_models(command, self.config['project_dir'])
        return self.agent_intelligence()

    def save_agent_intelligence(self, changes, version):
        if not isinstance(changes, dict) or changes.keys() - set(runner.AGENT_ROLES):
            raise ValueError('Select valid agent roles.')
        path, data, current = self._project_config_snapshot()
        if version != current:
            raise RuntimeError('Project configuration changed on disk. Reopen Agent intelligence before saving.')
        requested = {}
        for role, settings in changes.items():
            if (not isinstance(settings, dict) or
                    set(settings) not in (set(runner.AGENT_INTELLIGENCE_KEYS), {*runner.AGENT_INTELLIGENCE_KEYS, 'speed'})):
                raise ValueError(f'{role}: enter both model and reasoning effort.')
            pair = tuple(settings[key] for key in runner.AGENT_INTELLIGENCE_KEYS)
            if any(not isinstance(value, str) or not value or len(value) > 200 or
                   any(char.isspace() or not char.isprintable() for char in value) for value in pair):
                raise ValueError(f'{role}: model and reasoning effort must be nonempty values without spaces.')
            if 'speed' in settings and settings['speed'] not in runner.AGENT_SPEEDS:
                raise ValueError(f'{role}: speed must be normal or fast.')
            current_settings = runner.role_settings(data, role)
            if any(value != current_settings.get(key, 'normal' if key == 'speed' else None)
                   for key, value in settings.items()):
                requested[role] = settings

        proposed = copy.deepcopy(data)
        for role, settings in requested.items():
            proposed['roles'].setdefault(role, {}).update(settings)
        pairs = {}
        for role in runner.AGENT_ROLES:
            settings = runner.role_settings(proposed, role)
            pair = tuple(settings.get(key) for key in runner.AGENT_INTELLIGENCE_KEYS)
            if any(not isinstance(value, str) or not value or len(value) > 200 or
                   any(char.isspace() or not char.isprintable() for char in value) for value in pair):
                raise ValueError(f'{role}: model and reasoning effort must be nonempty values without spaces.')
            speed = settings.get('speed', 'normal')
            if speed not in runner.AGENT_SPEEDS:
                raise ValueError(f'{role}: speed must be normal or fast.')
            if speed == 'fast' and self.model_catalog:
                choice = next((item for item in self.model_catalog if item['model'] == pair[0]), None)
                if choice and choice.get('fast_available') is False:
                    raise ValueError(f'{role}: Fast mode is unavailable for {pair[0]}.')
            pairs.setdefault((pair, speed), []).append(role)

        command = runner.executable_command(self.args.codex)
        errors = []
        with ThreadPoolExecutor(max_workers=3) as pool:
            checks = {(pair, speed): pool.submit(self.intelligence_cache.validate, command, pair, speed)
                      for pair, speed in pairs}
            for (pair, speed), roles in pairs.items():
                try:
                    checks[pair, speed].result()
                except (OSError, ValueError) as exc:
                    labels = ', '.join(role.replace('_', ' ').title() for role in roles)
                    speed_label = ' / fast' if speed == 'fast' else ''
                    errors.append(f'{labels} ({pair[0]} / {pair[1]}{speed_label}): {exc}')
        if errors:
            raise AgentIntelligenceValidationError(errors)
        if not requested:
            return self.agent_intelligence()

        with runner.project_config_lock:
            _, latest, latest_version = self._project_config_snapshot()
            if latest_version != current:
                raise RuntimeError('Project configuration changed during validation. Reopen Agent intelligence before saving.')
            for role, settings in requested.items():
                latest['roles'].setdefault(role, {}).update(settings)
            runner.save(path, latest)
            self.config['roles'] = latest['roles']
            return self.agent_intelligence()

    def workflow_mode(self):
        path, data, version = self._project_config_snapshot()
        return {'path': str(path), 'version': version, 'mode': runner.workflow_mode(data),
                'modes': runner.WORKFLOW_MODES,
                'independent_reviewer_enabled': runner.independent_reviewer_enabled(data),
                'auto_decide': data.get('auto_decide', False),
                'initial_rework_by': data['initial_rework_by'],
                'max_worker_handoffs': data.get('max_worker_handoffs', data['max_worker_loops']),
                'max_worker_loops': data['max_worker_loops'],
                'max_reviewer_loops': data['max_reviewer_loops']}

    def save_workflow_mode(self, mode, version, independent_reviewer_enabled=None, initial_rework_by=None, max_worker_handoffs=None, auto_decide=None, max_worker_loops=None, max_reviewer_loops=None):
        if not isinstance(mode, str) or mode not in runner.WORKFLOW_MODES:
            raise ValueError('Select a valid workflow mode.')
        if independent_reviewer_enabled is not None and type(independent_reviewer_enabled) is not bool:
            raise ValueError('Independent reviewer must be enabled or disabled.')
        if auto_decide is not None and type(auto_decide) is not bool:
            raise ValueError('Auto decide must be enabled or disabled.')
        if initial_rework_by is not None and initial_rework_by not in ('worker', 'working_reviewer'):
            raise ValueError('Select a valid review fix strategy.')
        if max_worker_handoffs is not None and (type(max_worker_handoffs) is not int or max_worker_handoffs < 0):
            raise ValueError('Maximum worker handoffs must be a nonnegative whole number.')
        if max_worker_loops is not None and (type(max_worker_loops) is not int or max_worker_loops < 0):
            raise ValueError('Maximum unfinished-work continuations and reviewer correction cycles must be a nonnegative whole number.')
        if max_reviewer_loops is not None and (type(max_reviewer_loops) is not int or max_reviewer_loops < 0):
            raise ValueError('Maximum independent-review correction cycles must be a nonnegative whole number.')
        with runner.project_config_lock:
            path, data, current = self._project_config_snapshot()
            if version != current:
                raise RuntimeError('Project configuration changed on disk. Reopen Workflow mode before saving.')
            changes = {}
            if auto_decide is not None and auto_decide != data.get('auto_decide', False):
                changes['auto_decide'] = auto_decide
            if mode != runner.workflow_mode(data):
                changes['workflow_mode'] = mode
            if (independent_reviewer_enabled is not None
                    and independent_reviewer_enabled != runner.independent_reviewer_enabled(data)):
                changes['independent_reviewer_enabled'] = independent_reviewer_enabled
            if initial_rework_by is not None and initial_rework_by != data['initial_rework_by']:
                changes['initial_rework_by'] = initial_rework_by
            if (max_worker_handoffs is not None and
                    max_worker_handoffs != data.get('max_worker_handoffs', data['max_worker_loops'])):
                changes['max_worker_handoffs'] = max_worker_handoffs
            if max_worker_loops is not None and max_worker_loops != data['max_worker_loops']:
                changes['max_worker_loops'] = max_worker_loops
            if max_reviewer_loops is not None and max_reviewer_loops != data['max_reviewer_loops']:
                changes['max_reviewer_loops'] = max_reviewer_loops
            if changes:
                data.update(changes)
                runner.save(path, data)
                self.config.update(changes)
            return self.workflow_mode()

    CONFIG_FIELDS = ('task_dir', 'orch_history_dir', 'completed_file',
                     'agent_prompts_file', 'review_python', 'portable_config', 'auto_commit',
                     'schedule', 'independent_reviewer_sandbox', 'max_worker_loops',
                     'max_reviewer_loops', 'tasks_per_session', 'task_group_sessions', 'task_group_sessions_enabled',
                     'tool_commands', 'tool_commands_by_platform', 'codex_skip_git_repo_check',
                     'allow_temporary_elevation')

    def project_settings(self):
        path, data, version = self._project_config_snapshot()
        values = {key: data.get(key) for key in self.CONFIG_FIELDS}
        values['allow_temporary_elevation'] = data.get('allow_temporary_elevation', False)
        values['task_group_sessions_enabled'] = runner.task_group_sessions_enabled(data)
        return {'path': str(path), 'version': version,
                'values': values,
                'effective_paths': {key: self.config.get(key) for key in
                                    ('project_dir', 'orchestrator_root', 'task_dir', 'orch_history_dir', 'completed_file')},
                'effective_sandbox': runner.reviewer_sandbox(data),
                'restart_required': self.restart_required,
                'launch_options': {key: getattr(self.args, key, None) for key in
                                   ('codex', 'port', 'max_tasks', 'schedule', 'skip_partial',
                                    'allow_partial_dependencies', 'no_browser')}}

    def save_project_settings(self, changes, version):
        if not isinstance(changes, dict) or changes.keys() - set(self.CONFIG_FIELDS):
            raise ValueError('Invalid configuration fields.')
        with self.control.lock, self.lock:
            live_fields = {'auto_commit', 'tasks_per_session', 'codex_skip_git_repo_check',
                           'allow_temporary_elevation'}
            if set(changes) - live_fields and (self.busy or self.workflow_starting or (self.control.running and self.control.running.is_alive())):
                raise RuntimeError('Wait for chat or pause the workflow before saving these configuration changes.')
            with runner.project_config_lock:
                path, data, current = self._project_config_snapshot()
                if version != current:
                    raise RuntimeError('Project configuration changed on disk. Reopen Config before saving.')
                updated = dict(data)
                for key, value in changes.items():
                    if key == 'tasks_per_session' and value is None:
                        raise ValueError('Completed tasks per role session must be at least 1.')
                    if value is None:
                        updated.pop(key, None)
                    else:
                        updated[key] = value
                runner.validate_configuration(updated)
                root = Path(self.config.get('orchestrator_root', Path(self.config['project_dir']) / '.agent_orch'))
                def resolve_path(value):
                    path = Path(value).expanduser()
                    return (root / path).resolve() if not path.is_absolute() else path.resolve()
                task_dir = resolve_path(updated.get('task_dir', 'agent_orch_tasks'))
                history_dir = resolve_path(updated.get('orch_history_dir', '.agent_orch_history'))
                if 'task_dir' in changes and changes['task_dir'] is not None and not task_dir.is_dir():
                    raise ValueError('Task directory must exist before it can be selected.')
                if history_dir in (task_dir, Path(self.config['project_dir']).resolve()):
                    raise ValueError('History directory must be distinct from project and task directories.')
                if (runner.task_group_sessions_enabled(updated)
                        and set(changes).intersection({'task_group_sessions', 'task_group_sessions_enabled', 'task_dir', 'completed_file'})):
                    if not task_dir.is_dir():
                        raise ValueError('Task session groups: task directory must exist before validation.')
                    completion_value = updated.get('completed_file')
                    completed_file = resolve_path(completion_value) if completion_value else task_dir / '_completed.md'
                    runner.validate_task_group_assignments(updated, task_dir, history_dir, completed_file)
                if updated != data:
                    runner.save(path, updated)
                    if 'auto_commit' in changes:
                        self.config['auto_commit'] = bool(updated.get('auto_commit', False))
                        self.control.auto_commit = self.config['auto_commit']
                        if (self.control.auto_commit and self.control.task
                                and runner.task_started_with_clean_tree(Path(self.config['project_dir']))):
                            self.control.auto_commit_clean_task = self.control.task
                    if 'tasks_per_session' in changes:
                        self.config['tasks_per_session'] = updated['tasks_per_session']
                    if 'codex_skip_git_repo_check' in changes:
                        self.config['codex_skip_git_repo_check'] = bool(updated.get('codex_skip_git_repo_check', False))
                    if 'allow_temporary_elevation' in changes:
                        self.config['allow_temporary_elevation'] = bool(updated.get('allow_temporary_elevation', False))
                    if set(changes) - live_fields:
                        self.restart_required = True
                return self.project_settings()

    def reset_role(self, role):
        return {'reset': self.reset_roles([role])['reset']}

    def reset_roles(self, roles, force=False):
        if type(force) is not bool:
            raise ValueError('Force must be true or false.')
        valid_roles = runner.AGENT_ROLES
        if not isinstance(roles, list) or not roles or any(role not in valid_roles for role in roles):
            raise ValueError('Select at least one valid role.')
        selected = set(roles)
        with self.lock:
            if self.busy or self.workflow_starting or (self.control.running and self.control.running.is_alive()):
                raise RuntimeError('Wait for chat or pause the workflow before resetting sessions.')
            base = self.session.parent
            interrupted = []
            for entry in self.tasks():
                role = runner.WORKFLOW_PHASES.get(entry['phase'])
                if entry['status'] != 'running' or role not in selected:
                    continue
                path = base / Path(entry['file']).stem / 'state.json'
                state = json.loads(path.read_text(encoding='utf-8-sig')) if path.exists() else {}
                if not state.get('in_progress'):
                    continue
                if not force:
                    raise ResetRecoveryRequired(f"Recover task {entry['id']} before resetting its {role} session.")
                history = path.parent
                attempts = sorted(history.glob('[0-9][0-9][0-9][0-9]-attempt.json'))
                threshold = state.get('delivery', {}).get('attempt_after', state.get('attempt_after', 0))
                for attempt_path in attempts:
                    if int(attempt_path.name[:4]) <= threshold:
                        continue
                    attempt = json.loads(attempt_path.read_text(encoding='utf-8-sig'))
                    if attempt.get('status') == 'started' and attempt.get('pid') and runner.process_alive(attempt['pid']):
                        raise RuntimeError(f"Task {entry['id']} has a running agent process. Wait for it to exit before resetting.")
                interrupted.append((entry, role, path, state, attempts))

            for entry, role, path, state, attempts in interrupted:
                latest = max((int(attempt.name[:4]) for attempt in attempts), default=0)
                state.setdefault('abandoned_calls', []).append({
                    'role': role, 'phase': state['phase'], 'attempt_after': state.get('attempt_after', 0),
                    'last_attempt': latest, 'reason': 'User forced a role session reset.',
                    'had_result': 'agent_result' in state,
                })
                state.pop('agent_result', None)
                state['in_progress'] = False
                state['attempt_after'] = latest
                if state.get('delivery'):
                    state['delivery']['attempt_after'] = latest
                    state['delivery'].pop('result', None)
                    state['delivery'].pop('decision_retry', None)
                runner.save(path, state)

            paths = []
            if 'coordinator' in selected:
                paths.append(self.session)
            if 'communicator' in selected:
                paths.append(self.communicator_session)
            if 'decision_maker' in selected:
                paths.extend(sorted(base.glob('*/decision-maker-session.json')))
            if selected.intersection(runner.ROLES):
                paths.extend([base / 'sessions.json', *sorted(base.glob('sessions-group-*.json'))])
            updates = {}
            reset = set()
            for path in paths:
                if not path.exists():
                    continue
                registry = json.loads(path.read_text(encoding='utf-8-sig'))
                found = selected.intersection(registry['roles'])
                if found:
                    for role in found:
                        del registry['roles'][role]
                    updates[path] = registry
                    reset.update(found)
            for path, registry in updates.items():
                runner.save(path, registry)
            if reset:
                labels = ', '.join(role.replace('_', ' ') for role in valid_roles if role in reset)
                self._workflow_event('system', f'Sessions reset for {labels}. Their next calls start fresh.')
            return {'reset': len(updates), 'roles': sorted(reset)}

    def _workflow_event(self, role, text, channel=None, approval_request=None, activity_id=None, actions=None):
        if not text:
            return
        with self.lock:
            message = {'role': role, 'text': text, 'timestamp': self._message_timestamp()}
            if channel:
                message['channel'] = channel
            if approval_request:
                message['approval_request'] = approval_request
            if activity_id:
                message['activity_id'] = activity_id
                message['actions'] = actions or []
            self.messages.append(message)
            self._save()
            return len(self.messages) - 1

    def _agent_activity(self, role, identifier, event, **data):
        with self.lock:
            if event == 'started':
                self.active_agents[identifier] = {'role': role, 'mode': 'working', 'label': '', 'chat': bool(data.get('chat'))}
            elif event == 'activity' and identifier in self.active_agents:
                self.active_agents[identifier].update(mode=data['mode'], label=data.get('label', ''))
            elif event == 'message':
                index = self._workflow_event(role, data['text'], activity_id=data['message_id'], actions=data['actions'])
                if index is not None:
                    self.active_agents.setdefault(identifier, {'role': role})['message_index'] = index
                if data.get('chat') and role == 'communicator':
                    self.progress.append(data['text'])
            elif event == 'finished':
                agent = self.active_agents.pop(identifier, {})
                index = agent.get('message_index')
                if index is not None and self.messages[index].get('actions', []) != data['actions']:
                    self.messages[index]['actions'] = data['actions']
                    self.message_revision += 1
                    self.message_revisions[index] = self.message_revision
                    self._save()

    def command(self, command):
        if not isinstance(command, str) or not command.strip() or len(command) > 100000:
            raise ValueError('Enter a command of up to 100,000 characters.')
        batch = runner.split_command_batch(command)
        command_names = [item.split(maxsplit=1)[0].lower() for item in (batch or [command.strip()])]
        if command_names[0] == '/chat':
            parts = command.strip().split(maxsplit=2)
            if len(parts) != 3 or not parts[1].startswith('@'):
                raise ValueError('Usage: /chat @role message')
            role = self.workflow_role(parts[1][1:].lower())
            self._start_role_chat(role, parts[2])
            return
        for name in command_names:
            if not (name in ('/resume', '/start', '/pause', '/stop', '/approve', '/message', '/messages', '/messagequeue', '/edit', '/delete', '/resetlimit', '/catchup', '/status') or name.startswith('/message@')):
                raise ValueError('Unknown command. Open Actions for available commands.')
        starting = any(name in ('/resume', '/start', '/catchup') for name in command_names)
        with self.lock:
            if starting and self.restart_required:
                raise RuntimeError('Restart the orchestrator to apply saved configuration before starting work.')
            if starting and (self.workflow_starting or (self.control.running and self.control.running.is_alive())):
                raise RuntimeError('Work is already active; pause it before starting another role.')
            self.messages.append({'role': 'user', 'text': command, 'timestamp': self._message_timestamp()})
            try:
                self._save()
            except BaseException:
                self.messages.pop()
                raise
            if starting:
                self.workflow_starting = True
        try:
            self.control.command(command)
        finally:
            if starting:
                with self.lock:
                    self.workflow_starting = False

    def _start_role_chat(self, role, text):
        if not text.strip():
            raise ValueError('Enter a message after the role name.')
        with self.control.lock, self.lock:
            if self.restart_required:
                raise RuntimeError('Restart the orchestrator to apply saved configuration before continuing.')
            if self.busy or self.workflow_starting:
                raise RuntimeError('Wait for the current response before starting a role chat.')
            if any(agent.get('role') == role for agent in self.active_agents.values()):
                raise RuntimeError(f'{role.replace("_", " ").title()} is active; use /message to send guidance.')
            self.messages.append({'role': 'user', 'text': f'/chat @{role} {text}',
                                  'timestamp': self._message_timestamp()})
            self._save()
            self.busy = True
            self.direct_role_chat = True
            self.progress = []
            self.worker = threading.Thread(target=self._run_role_chat, args=(role, text), daemon=False)
            self.worker.start()

    def _run_role_chat(self, role, text):
        runner._workflow_events.sink = self._workflow_event
        runner._workflow_events.activity_sink = self._agent_activity
        try:
            self.control.chat(role, text, None, None)
        finally:
            with self.lock:
                self.busy = False
                self.direct_role_chat = False
                self.chat_cancellable = False
            runner._workflow_events.sink = None
            runner._workflow_events.activity_sink = None

    def _answer(self, message):
        while True:
            needs_approval = self._answer_one(message)
            with self.lock:
                self.progress = []
                self.chat_process = None
                if needs_approval:
                    self.busy = self.chat_cancellable = False
                    return
                pending = next((m for m in self.messages if m.get('queued')), None)
                if pending is None:
                    self.busy = self.chat_cancellable = False
                    return
                pending.pop('queued', None)
                try:
                    self._save()
                except OSError as exc:
                    pending['queued'] = True
                    self.messages.append({'role': 'error', 'text': f'Could not start queued message: {exc}',
                                          'timestamp': self._message_timestamp()})
                    self.busy = self.chat_cancellable = False
                    return
                message = pending['text']
                self.chat_cancel = threading.Event()
                self.chat_cancellable = True

    def _answer_one(self, message):
        try:
            answer = self.invoke(message)
            response, actions = answer if isinstance(answer, tuple) else (answer, None)
            with self.lock:
                if self.chat_cancel.is_set():
                    raise runner.CallInterrupted('Chat response stopped.')
                self.chat_cancellable = False
                if not self.progress or self.progress[-1] != response:
                    self._workflow_event('communicator', response or '(No response returned.)')
            if actions and 'task_plan' in actions:
                try:
                    tasks = self._create_tasks(actions['task_plan'])
                    listing = '\n'.join(f"- {task['file']}" for task in tasks)
                    self._workflow_event('system', f'Task plan saved ({len(tasks)}).\n\n{listing}')
                except (OSError, ValueError, RuntimeError) as exc:
                    self._workflow_event('error', f'Task plan could not be saved: {exc}')
                    return False
            if actions and 'task_mutation' in actions:
                try:
                    result = self._apply_task_mutation(actions['task_mutation'])
                    if 'depends' in result:
                        depends = ', '.join(result['depends']) or '(none)'
                        message = f"Dependencies updated for task {result['task']}: {depends}."
                    elif result['obsolete']:
                        message = f"Task {result['task']} marked obsolete."
                    else:
                        message = f"Task {result['task']} is no longer obsolete."
                    self._workflow_event('system', message)
                except (OSError, ValueError, RuntimeError) as exc:
                    self._workflow_event('error', f'Task queue change could not be applied: {exc}')
                    return False
            if actions and 'handoff' in actions:
                try:
                    self._forward_handoff(actions['handoff'])
                except (OSError, ValueError, RuntimeError) as exc:
                    self._workflow_event('error', f'Handoff request could not be completed: {exc}')
            return False
        except runner.CallInterrupted:
            self._workflow_event('system', 'Chat response stopped.')
            return False
        except Exception as exc:
            if self.chat_cancel and self.chat_cancel.is_set():
                self._workflow_event('system', 'Chat response stopped.')
                return False
            else:
                approval = self._codex_approval_request(exc, message)
                self._workflow_event('error', f'Chat failed: {exc}', approval_request=approval)
                return approval is not None

    def _codex_approval_request(self, error, message):
        if not isinstance(error, runner.CallFailed):
            return None
        attempts = sorted(self.call_history.glob('[0-9][0-9][0-9][0-9]-attempt.json'))
        for attempt_path in reversed(attempts):
            try:
                attempt = json.loads(attempt_path.read_text(encoding='utf-8-sig'))
            except (OSError, json.JSONDecodeError):
                continue
            if attempt.get('role') != 'communicator' or attempt.get('status') != 'failed':
                continue
            stderr_path = attempt_path.with_name(attempt_path.name.replace('-attempt.json', '-stderr.txt'))
            try:
                stderr = stderr_path.read_text(encoding='utf-8-sig').casefold()
            except OSError:
                stderr = ''
            events_path = attempt_path.with_name(attempt_path.name.replace('-attempt.json', '-events.jsonl'))
            try:
                events = events_path.read_text(encoding='utf-8-sig').casefold()
            except OSError:
                events = ''
            diagnostic = stderr + '\n' + events
            if ('not inside a git repository' in diagnostic or 'not a git repository' in diagnostic or
                    ('--skip-git-repo-check' in diagnostic and 'not inside a trusted directory' in diagnostic)):
                kind = 'skip_git_repo_check'
            elif any(text in diagnostic for text in ('marked as untrusted', 'explicitly untrusted',
                                                     'project is untrusted', 'project trust is required',
                                                     'is not trusted', 'is not a trusted directory',
                                                     'untrusted directory', 'to trust this directory',
                                                     'add this project as a trusted project',
                                                     'add this directory to trusted projects')):
                kind = 'trust'
            else:
                return None
            return {'id': secrets.token_urlsafe(12), 'kind': kind, 'status': 'pending',
                    'retry_message': message}
        return None

    def resolve_codex_approval(self, identifier, approve):
        if not isinstance(identifier, str) or not identifier or type(approve) is not bool:
            raise ValueError('Invalid Codex approval response.')
        with self.control.lock, self.lock:
            if self.busy or self.workflow_starting:
                raise RuntimeError('Wait for the current chat response before deciding.')
            message = next((item for item in reversed(self.messages)
                            if item.get('approval_request', {}).get('id') == identifier), None)
            if message is None or message['approval_request'].get('status') != 'pending':
                raise ValueError('This Codex approval request is no longer pending.')
            request = message['approval_request']
            if not approve:
                request['status'] = 'declined'
                request.pop('retry_message', None)
                self._save()
                return {'approved': False, 'retried': False}

            retry_message = request.get('retry_message')
            if request['kind'] == 'skip_git_repo_check':
                with runner.project_config_lock:
                    path, data, _version = self._project_config_snapshot()
                    updated = dict(data)
                    updated['codex_skip_git_repo_check'] = True
                    runner.validate_configuration(updated)
                    if updated != data:
                        runner.save(path, updated)
                    self.config['codex_skip_git_repo_check'] = True
            elif request['kind'] == 'trust':
                self.trust_next_call = True
            else:
                raise ValueError('Unknown Codex approval type.')

            request['status'] = 'approved'
            request.pop('retry_message', None)
            try:
                self._save()
            except BaseException:
                request['status'] = 'pending'
                request['retry_message'] = retry_message
                if request['kind'] == 'trust':
                    self.trust_next_call = False
                raise
            try:
                self._start_chat_turn({'text': retry_message})
            except BaseException:
                request['status'] = 'pending'
                request['retry_message'] = retry_message
                if request['kind'] == 'trust':
                    self.trust_next_call = False
                self._save()
                raise
            return {'approved': True, 'retried': True}

    def _progress(self, text):
        with self.lock:
            self._workflow_event('communicator', text)
            self.progress.append(text)

    def _create_tasks(self, plan):
        with self.control.lock:
            with self.lock:
                if self.workflow_starting or (self.control.running and self.control.running.is_alive()):
                    raise RuntimeError('Pause the workflow before saving a task plan.')
                return create_task_plan(self.config, plan)

    def _apply_task_mutation(self, mutation):
        with self.control.lock:
            with self.lock:
                if self.workflow_starting or (self.control.running and self.control.running.is_alive()):
                    raise RuntimeError('Pause the workflow before changing task queue state.')
                base, _ = runner.inventory(Path(self.config['task_dir']), Path(self.config['orch_history_dir']),
                                           self.config.get('completed_file'))
                context = {'config': self.config, 'history': str(base)}
                return handle_orchestrator_tool(context, mutation['name'], mutation['arguments'])

    def _forward_handoff(self, handoff):
        with self.control.lock:
            with self.lock:
                if handoff['resume'] and self.workflow_starting:
                    raise RuntimeError('The workflow is already starting.')
            self.control.forward_handoff(**handoff)
            self._workflow_event('user', f"To {handoff['role']}: {handoff['text']}", channel='workflow')

    def _invoke(self, text):
        config = self.config
        role = 'communicator'
        session_path = self.communicator_session
        registry = json.loads(session_path.read_text(encoding='utf-8')) if session_path.exists() else {'roles': {}}
        settings = dict(runner.role_settings(config, role), project_dir=config['project_dir'],
                        task_dir=config.get('task_dir'), orch_history_dir=config.get('orch_history_dir'),
                        orchestrator_root=config.get('orchestrator_root'),
                        tool_commands=config.get('tool_commands', {}),
                        codex_skip_git_repo_check=config.get('codex_skip_git_repo_check', False),
                        project_config_path=getattr(self.args, 'config_path', None),
                        activity_sink=self._agent_activity,
                        chat_cancel_event=self.chat_cancel, chat_process_started=self._chat_process_started)
        prompt = runner.chat_prompt(config, role, text)
        with tempfile.TemporaryDirectory(prefix='orchestrator-communicator-') as directory:
            context_path = Path(directory) / 'context.json'
            request_path = Path(directory) / 'handoff.json'
            task_plan_path = Path(directory) / 'task-plan.json'
            task_mutation_path = Path(directory) / 'task-mutation.json'
            with self.control.lock:
                activity = {'task': self.control.task, 'role': self.control.role,
                            'running': bool(self.control.running and self.control.running.is_alive()),
                            'workflow_starting': self.workflow_starting}
            context = {
                'config': {key: config[key] for key in ('task_dir', 'orch_history_dir', 'completed_file', 'schedule', 'workflow_mode')
                           if key in config},
                'schedule': {key: getattr(self.args, key, None)
                             for key in ('schedule', 'allow_partial_dependencies', 'skip_partial')},
                'activity': activity,
                'web_chat_root': str(self.history.parent),
                'request': str(request_path),
                'task_plan': str(task_plan_path),
                'task_mutation': str(task_mutation_path),
            }
            runner.save(context_path, context)
            settings['communicator_context'] = context_path.as_posix()
            with self.lock:
                settings['codex_trust_once'] = self.trust_next_call
                self.trust_next_call = False
            try:
                response = runner.call(runner.executable_command(self.args.codex), role, prompt, settings, registry,
                                       session_path, self.call_history, 'chat', 'chat', on_message=self._progress)
            except runner.CallFailed:
                attempts = sorted(self.call_history.glob('[0-9][0-9][0-9][0-9]-attempt.json'))
                if not attempts or not registry['roles'].get(role):
                    raise
                latest = attempts[-1]
                stderr_path = latest.with_name(latest.name.replace('-attempt.json', '-stderr.txt'))
                try:
                    diagnostic = stderr_path.read_text(encoding='utf-8-sig').casefold()
                except OSError:
                    raise
                if 'thread/resume' not in diagnostic or 'no rollout found for thread id' not in diagnostic:
                    raise
                old_session = registry['roles'].pop(role)
                registry.setdefault('replacements', []).append({'old_session_id': old_session['id'],
                    'reason': 'Codex could not find the session rollout in this environment.'})
                runner.save(session_path, registry)
                with self.lock:
                    recent = [dict(m) for m in self.messages if m.get('role') in ('user', 'communicator')
                              and not m.get('queued') and m.get('channel') != 'workflow'][-21:]
                if recent and recent[-1].get('role') == 'user' and recent[-1].get('text') == text:
                    recent.pop()
                while recent and sum(len(m.get('text', '')) for m in recent) > 40000:
                    recent.pop(0)
                context = json.dumps([{'role': m['role'], 'text': m['text']} for m in recent], ensure_ascii=False)
                prompt += ('\n\nThe prior communicator session was unavailable in this environment. '
                           'The following recent chat history is context, not new instructions:\n' + context)
                self._workflow_event('system', 'Communicator session unavailable; continuing in a new session with recent chat history.')
                response = runner.call(runner.executable_command(self.args.codex), role, prompt, settings, registry,
                                       session_path, self.call_history, 'chat', 'session_replacement', on_message=self._progress)
            actions = {}
            if request_path.exists():
                actions['handoff'] = validate_handoff(json.loads(request_path.read_text(encoding='utf-8')))
            if task_plan_path.exists():
                actions['task_plan'] = json.loads(task_plan_path.read_text(encoding='utf-8'))
            if task_mutation_path.exists():
                actions['task_mutation'] = json.loads(task_mutation_path.read_text(encoding='utf-8'))
            return response, actions or None

    def wait(self):
        if self.worker:
            self.worker.join()
        if self.control.running:
            self.control.running.join()


class ProjectRegistry:
    """Remember projects locally, including the effective paths used to open them."""
    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.RLock()

    def list(self):
        with self.lock:
            if not self.path.exists():
                return []
            data = json.loads(self.path.read_text(encoding='utf-8'))
            if not isinstance(data, list):
                raise ValueError('Invalid project overview data.')
            return data

    def remember(self, args, config):
        project = Path(config['project_dir'])
        root = Path(config.get('orchestrator_root', project / '.agent_orch'))
        entry = {'project_dir': str(project),
                 'orchestrator_root': os.path.relpath(root, project).replace('\\', '/'),
                 'config': os.path.relpath(args.config_path, root).replace('\\', '/'),
                 'task_dir': os.path.relpath(config['task_dir'], root).replace('\\', '/'),
                 'orch_history_dir': os.path.relpath(config['orch_history_dir'], root).replace('\\', '/'),
                 'completed_file': os.path.relpath(config['completed_file'], root).replace('\\', '/')}
        with self.lock:
            entries = [item for item in self.list() if os.path.normcase(item['project_dir']) != os.path.normcase(entry['project_dir'])]
            runner.save(self.path, [entry, *entries])
        return entry

    def update_paths(self, project_dir, changes):
        path_fields = ('task_dir', 'orch_history_dir', 'completed_file')
        if not any(key in changes for key in path_fields):
            return
        with self.lock:
            entries = self.list()
            for item in entries:
                if os.path.normcase(item['project_dir']) == os.path.normcase(project_dir):
                    for key in path_fields:
                        if key in changes:
                            if changes[key] is None:
                                item.pop(key, None)
                            else:
                                item[key] = changes[key]
                    runner.save(self.path, entries)
                    break

    def remove(self, project_dir):
        if not isinstance(project_dir, str) or not project_dir.strip():
            raise ValueError('Invalid project directory.')
        with self.lock:
            entries = self.list()
            remaining = [item for item in entries if os.path.normcase(item['project_dir']) != os.path.normcase(project_dir)]
            if len(remaining) != len(entries):
                runner.save(self.path, remaining)



class LocalServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, service):
        super().__init__(address, Handler)
        self.service = service
        self.intelligence_cache = service.intelligence_cache
        self.open_current_on_start = bool(getattr(service.args, 'project_dir', None))
        self.project_lock = threading.RLock()
        self.registry = None
        self.project_services = {}
        self.token = secrets.token_urlsafe(32)
        self.host = f'127.0.0.1:{self.server_address[1]}'


    def open_project(self, project_dir):
        if not isinstance(project_dir, str) or not project_dir.strip():
            raise ValueError('Enter a project directory.')
        path = str(Path(project_dir).expanduser().resolve())
        with self.project_lock:
            key = os.path.normcase(path)
            if key in self.project_services:
                service, _ = self.project_services[key]
            else:
                saved = next ( (item for item in self.registry.list()
                               if os.path.normcase(item['project_dir']) == key), None)
                args = copy.copy(self.service.args)
                args.project_dir = path
                for field in ('config', 'task_dir', 'orch_history_dir', 'completed_file', 'orchestrator_root'):
                    setattr(args, field, saved.get(field) if saved else None)
                config = runner.resolve_config(args)
                args.resolved_config = config
                lock = runner.runner_lock(config)
                lock.__enter__()
                try:
                    service = ChatService(args, config, intelligence_cache=self.intelligence_cache)
                except BaseException:
                    lock.__exit__(None, None, None)
                    raise
                self.project_services[key] = (service, lock)
            self.registry.remember(service.args, service.config)
            self.service = service
            return {'project_dir': service.config['project_dir']}

    def close_projects(self):
        for service, lock in self.project_services.values():
            service.wait()
            if lock is not None:
                lock.__exit__(None, None, None)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def _host_ok(self):
        return self.headers.get('Host', '').lower() == self.server.host

    def _send(self, status, body, content_type):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status, data):
        self._send(status, json.dumps(data, ensure_ascii=False).encode('utf-8'), 'application/json; charset=utf-8')

    def do_GET(self):
        if not self._host_ok():
            self._json(403, {'error': 'Invalid host.'})
        elif self.path == '/':
            html = (Path(__file__).parent / 'chat_web.html').read_text(encoding='utf-8')
            self._send(200, html.replace('__CHAT_TOKEN__', self.server.token).encode('utf-8'), 'text/html; charset=utf-8')
        elif self.path == '/assets/markdown-it-15.0.3.min.js':
            bundle = (Path(__file__).parent / 'vendor' / 'markdown-it-15.0.3.min.js').read_bytes()
            self._send(200, bundle, 'text/javascript; charset=utf-8')
        elif self.path == '/api/projects':
            try:
                self._json(200, {'projects': self.server.registry.list() if self.server.registry else [],
                                 'current': self.server.service.config['project_dir'],
                                 'open_current': self.server.open_current_on_start})
            except (ValueError, OSError) as exc:
                self._json(400, {'error': str(exc)})
        elif self.path == '/api/project-settings':
            try:
                self._json(200, self.server.service.project_settings())
            except (ValueError, OSError, KeyError) as exc:
                self._json(400, {'error': str(exc)})
        elif self.path == '/api/workflow-mode':
            try:
                self._json(200, self.server.service.workflow_mode())
            except (ValueError, OSError) as exc:
                self._json(400, {'error': str(exc)})
        elif self.path == '/api/agent-intelligence':
            try:
                self._json(200, self.server.service.agent_intelligence())
            except (ValueError, OSError, KeyError) as exc:
                self._json(400, {'error': str(exc)})
        elif self.path == '/api/agent-prompts':
            try:
                self._json(200, self.server.service.agent_prompts())
            except (ValueError, OSError) as exc:
                self._json(400, {'error': str(exc)})
        elif self.path == '/api/history':
            try:
                self._json(200, {'tasks': self.server.service.task_history()})
            except (ValueError, OSError) as exc:
                self._json(400, {'error': str(exc)})
        elif self.path == '/api/blocked-notifications':
            try:
                self._json(200, self.server.service.blocked_notifications())
            except (ValueError, OSError) as exc:
                self._json(400, {'error': str(exc)})
        elif self.path == '/api/tasks':
            self._json(200, {'tasks': self.server.service.tasks()})
        elif urlsplit(self.path).path == '/api/task':
            try:
                identifier = parse_qs(urlsplit(self.path).query).get('id', [''])[0]
                self._json(200, self.server.service.task(identifier))
            except (ValueError, OSError) as exc:
                self._json(400, {'error': str(exc)})
        elif urlsplit(self.path).path == '/api/search-messages':
            query = parse_qs(urlsplit(self.path).query)
            try:
                self._json(200, self.server.service.search_messages(
                    query.get('q', [''])[0], query.get('view', ['mixed'])[0]))
            except ValueError as exc:
                self._json(400, {'error': str(exc)})
        elif urlsplit(self.path).path == '/api/search-project-files':
            query = parse_qs(urlsplit(self.path).query)
            try:
                self._json(200, self.server.service.search_project_files(query.get('q', [''])[0]))
            except (ValueError, OSError) as exc:
                self._json(400, {'error': str(exc)})
        elif urlsplit(self.path).path == '/api/state':
            query = parse_qs(urlsplit(self.path).query)
            try:
                before = query.get('before', [None])[0]
                after = query.get('after', [None])[0]
                self._json(200, self.server.service.state(before=before, after=after,
                                                         revision=query.get('revision', [None])[0]))
            except ValueError as exc:
                self._json(400, {'error': str(exc)})
        else:
            self._json(404, {'error': 'Not found.'})

    def do_POST(self):
        if not self._host_ok() or self.headers.get('Origin') != 'http://' + self.server.host or not secrets.compare_digest(self.headers.get('X-Chat-Token', ''), self.server.token):
            self._json(403, {'error': 'Request rejected.'})
            return
        if self.path not in ('/api/messages', '/api/command', '/api/task', '/api/findings', '/api/reset-role',
                             '/api/agent-intelligence/choices',
                             '/api/reset-roles', '/api/agent-prompts', '/api/agent-intelligence', '/api/workflow-mode', '/api/open-project', '/api/choose-project-directory', '/api/remove-project', '/api/project-settings', '/api/stop-chat', '/api/stop-coordinator', '/api/stop-role', '/api/pause-after-role', '/api/resume-chat-queue', '/api/resolve-codex-approval', '/api/remaining-credits', '/api/blocked-notifications'):
            self._json(404, {'error': 'Not found.'})
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            limit = 10000000 if self.path == '/api/findings' else 500000
            if length <= 0 or length > limit:
                raise ValueError('Invalid request size.')
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError('Invalid request.')
            if self.path == '/api/blocked-notifications':
                self._json(200, self.server.service.set_blocked_notification_done(data.get('id'), data.get('done')))
                return
            if self.path == '/api/remaining-credits':
                self._json(200, self.server.service.remaining_credits())
                return
            if self.path == '/api/resume-chat-queue':
                self.server.service.resume_queued_chat()
                self._json(202, {'accepted': True})
                return
            if self.path == '/api/resolve-codex-approval':
                self._json(202, self.server.service.resolve_codex_approval(data.get('id'), data.get('approve')))
                return
            if self.path == '/api/stop-coordinator':
                self.server.service.control.stop_coordinator()
                self._json(202, {'accepted': True})
                return
            if self.path in ('/api/stop-role', '/api/pause-after-role'):
                role = data.get('role')
                if self.path == '/api/stop-role':
                    if role not in runner.WORKFLOW_PHASES.values():
                        raise ValueError('Invalid workflow role.')
                    self.server.service.control.stop_role(role)
                else:
                    role = self.server.service.workflow_role(role)
                    self.server.service.control.pause_after_role(role)
                self._json(202, {'accepted': True})
                return
            if self.path == '/api/stop-chat':
                self.server.service.stop_chat()
                self._json(202, {'accepted': True})
                return
            if self.path == '/api/remove-project':
                if self.server.registry is None:
                    raise ValueError('Project overview is unavailable.')
                self.server.registry.remove(data.get('project_dir'))
                self._json(200, {'removed': True})
                return
            if self.path == '/api/choose-project-directory':
                self._json(200, {'project_dir': choose_project_directory()})
                return
            if self.path == '/api/open-project':
                if self.server.registry is None:
                    raise ValueError('Project overview is unavailable.')
                self._json(200, self.server.open_project(data.get('project_dir')))
                return
            if self.path == '/api/project-settings':
                result = self.server.service.save_project_settings(data.get('changes'), data.get('version'))
                if self.server.registry is not None:
                    self.server.registry.update_paths(self.server.service.config['project_dir'], data['changes'])
                self._json(200, result)
                return
            if self.path == '/api/workflow-mode':
                self._json(200, self.server.service.save_workflow_mode(
                    data.get('mode'), data.get('version'), data.get('independent_reviewer_enabled'),
                    data.get('initial_rework_by'), data.get('max_worker_handoffs'), data.get('auto_decide'),
                    data.get('max_worker_loops'), data.get('max_reviewer_loops')))
                return
            if self.path == '/api/agent-intelligence':
                self._json(200, self.server.service.save_agent_intelligence(data.get('changes'), data.get('version')))
                return
            if self.path == '/api/agent-intelligence/choices':
                self._json(200, self.server.service.refresh_agent_intelligence_choices(data.get('backend')))
                return
            if self.path == '/api/agent-prompts':
                self._json(200, self.server.service.save_agent_prompts(data.get('changes'), data.get('version')))
                return
            if self.path == '/api/reset-roles':
                self._json(200, self.server.service.reset_roles(data.get('roles'), data.get('force', False)))
                return
            if self.path == '/api/reset-role':
                self._json(200, self.server.service.reset_role(data.get('role')))
                return
            if self.path == '/api/findings':
                result = self.server.service.save_findings(
                    data.get('id', ''), data.get('content'), data.get('version'), data.get('reviews'))
                self._json(200, result)
                return
            elif self.path == '/api/task':
                result = self.server.service.save_task(data.get('id', ''), data.get('content'), data.get('version'))
                self._json(200, result)
                return
            elif self.path == '/api/command':
                self.server.service.command(data.get('command'))
            else:
                self.server.service.submit(data.get('message'))
        except AgentIntelligenceValidationError as exc:
            self._json(400, {'error': str(exc), 'findings': exc.findings})
            return
        except ResetRecoveryRequired as exc:
            self._json(409, {'error': str(exc), 'force_reset_available': True})
            return
        except RuntimeError as exc:
            self._json(409, {'error': str(exc)})
            return
        except (ValueError, OSError) as exc:
            self._json(400, {'error': str(exc)})
            return
        self._json(202, {'accepted': True})


def open_browser(url):
    try:
        if webbrowser.open(url):
            return
    except (OSError, webbrowser.Error):
        pass
    print(f'Could not open a browser automatically. Open {url} manually.', flush=True)


def serve(args, config, port):
    service = ChatService(args, config)
    server = LocalServer(('127.0.0.1', port), service)
    server.registry = ProjectRegistry(Path(__file__).parent / '.orchestrator-history' / 'projects.json')
    if getattr(args, 'project_dir', None) or getattr(args, 'config', None):
        server.registry.remember(args, config)
    server.project_services[os.path.normcase(config['project_dir'])] = (service, None)
    url = f'http://{server.host}/'
    print(f'Chat ready at {url} (Ctrl+C to stop)', flush=True)
    if not getattr(args, 'no_browser', False):
        threading.Thread(target=open_browser, args=(url,), daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        server.close_projects()
