"""Local, single-conversation browser interface for the task orchestrator."""
from __future__ import annotations

import json
import hashlib
import os
import tempfile
from urllib.parse import urlsplit, parse_qs
import secrets
import threading
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import agent_orchestrator as runner
from internal.communicator_tools import validate_handoff
from internal.task_setup import create_task_plan


class AgentIntelligenceValidationError(ValueError):
    def __init__(self, findings):
        super().__init__('Validation failed. Settings were not saved.')
        self.findings = findings


class ChatService:
    """Persist chat turns and serialize calls to the Communicator session."""
    def __init__(self, args, config, invoke=None):
        self.args = args
        self.config = config
        base = Path(config['orch_history_dir']) / runner.directory_hash(Path(config['task_dir']).resolve())
        chat_root = Path(config['project_dir']) / '.orchestrator-history' / 'web-chat' / runner.directory_hash(Path(config['task_dir']).resolve())
        self.history = chat_root / 'history.json'
        self.session = base / 'coordinator-session.json'
        self.communicator_session = base / 'communicator-session.json'
        self.call_history = chat_root / 'communicator-calls'
        self.lock = threading.RLock()
        self.invoke = invoke or self._invoke
        self.worker = None
        self.busy = False
        self.workflow_starting = False
        self.control = runner.create_console_control(args, config)
        self.control.event_sink = self._workflow_event
        self.progress = []
        self.messages = json.loads(self.history.read_text(encoding='utf-8')) if self.history.exists() else []
        if self.messages and self.messages[-1]['role'] == 'user':
            self.messages.append({'role': 'error', 'text': 'The previous response was interrupted. Please send your message again.'})
            self._save()

    def _save(self):
        runner.save(self.history, self.messages)

    def state(self):
        with self.lock:
            running = self.workflow_starting or bool(self.control.running and self.control.running.is_alive())
            return {'messages': [dict(m) for m in self.messages],
                    'busy': self.busy, 'workflow_running': running,
                    'task': self.control.task, 'role': self.control.role}

    def submit(self, message):
        if not isinstance(message, str) or not message.strip() or len(message) > 100000:
            raise ValueError('Enter a message of up to 100,000 characters.')
        with self.lock:
            if self.busy:
                raise RuntimeError('A response is already in progress.')
            self.messages.append({'role': 'user', 'text': message})
            try:
                self._save()
            except BaseException:
                self.messages.pop()
                raise
            self.busy = True
            self.progress = []
            self.worker = threading.Thread(target=self._answer, args=(message,), daemon=False)
            try:
                self.worker.start()
            except BaseException:
                self.busy = False
                raise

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

    def task(self, identifier):
        folder, base, entry = self._task_entry(identifier)
        content = (folder / entry['file']).read_bytes()
        history = base / Path(entry['file']).stem
        state_path = history / 'state.json'
        state_bytes = state_path.read_bytes() if state_path.exists() else b''
        state = json.loads(state_bytes.decode('utf-8-sig')) if state_bytes else {}
        reviews = []
        for path in sorted(history.glob('[0-9][0-9][0-9][0-9]-attempt.json')):
            attempt = json.loads(path.read_text(encoding='utf-8-sig'))
            if attempt.get('role') in ('working_reviewer', 'independent_reviewer') and attempt.get('response'):
                reviews.append({'role': attempt['role'], 'text': attempt['response'], 'attempt': path.name[:4]})
        markdown = content.decode('utf-8-sig')
        return {'task': entry, 'content': markdown, 'editable_content': markdown,
                'version': hashlib.sha256(content).hexdigest(),
                'feedback': state.get('feedback', ''), 'feedback_version': hashlib.sha256(state_bytes).hexdigest(), 'has_state': bool(state_bytes), 'reviews': reviews}

    def save_findings(self, identifier, content, version):
        if not isinstance(content, str) or not isinstance(version, str) or len(content) > 1000000:
            raise ValueError('Invalid review findings.')
        with self.lock:
            if self.busy or self.workflow_starting or (self.control.running and self.control.running.is_alive()):
                raise RuntimeError('Wait for the active chat or pause the workflow before saving findings.')
            folder, base, entry = self._task_entry(identifier)
            task = folder / entry['file']
            path = base / task.stem / 'state.json'
            if not path.exists():
                raise ValueError('No workflow feedback exists for this task yet.')
            current = path.read_bytes()
            if hashlib.sha256(current).hexdigest() != version:
                raise RuntimeError('Review findings changed on disk. Reload the task before saving.')
            state = json.loads(current.decode('utf-8-sig'))
            if state.get('in_progress') or 'agent_result' in state or state.get('delivery'):
                raise RuntimeError('Recover the interrupted call before editing findings.')
            previous = state.get('feedback', '')
            if content != previous:
                state.setdefault('feedback_edits', []).append({'previous': previous, 'updated': content})
                state['feedback'] = content
                state.pop('pending_findings_change', None)
                runner.save(path, state)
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
        return {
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
                'roles': {role: {key: runner.role_settings(data, role)[key] for key in runner.AGENT_INTELLIGENCE_KEYS}
                          for role in runner.AGENT_ROLES}}

    def save_agent_intelligence(self, changes, version):
        if not isinstance(changes, dict) or changes.keys() - set(runner.AGENT_ROLES):
            raise ValueError('Select valid agent roles.')
        path, data, current = self._project_config_snapshot()
        if version != current:
            raise RuntimeError('Project configuration changed on disk. Reopen Agent intelligence before saving.')
        requested = {}
        for role, settings in changes.items():
            if not isinstance(settings, dict) or settings.keys() != set(runner.AGENT_INTELLIGENCE_KEYS):
                raise ValueError(f'{role}: enter both model and reasoning effort.')
            pair = tuple(settings[key] for key in runner.AGENT_INTELLIGENCE_KEYS)
            if any(not isinstance(value, str) or not value or len(value) > 200 or
                   any(char.isspace() or not char.isprintable() for char in value) for value in pair):
                raise ValueError(f'{role}: model and reasoning effort must be nonempty values without spaces.')
            if any(settings[key] != runner.role_settings(data, role).get(key) for key in runner.AGENT_INTELLIGENCE_KEYS):
                requested.setdefault(pair, []).append(role)
        if not requested:
            return self.agent_intelligence()

        command = runner.executable_command(self.args.codex)
        errors = []
        with ThreadPoolExecutor(max_workers=3) as pool:
            checks = {pair: pool.submit(runner.check_agent_intelligence, command, *pair) for pair in requested}
            for pair, roles in requested.items():
                try:
                    checks[pair].result()
                except (OSError, ValueError) as exc:
                    labels = ', '.join(role.replace('_', ' ').title() for role in roles)
                    errors.append(f'{labels} ({pair[0]} / {pair[1]}): {exc}')
        if errors:
            raise AgentIntelligenceValidationError(errors)

        with runner.project_config_lock:
            _, latest, latest_version = self._project_config_snapshot()
            if latest_version != current:
                raise RuntimeError('Project configuration changed during validation. Reopen Agent intelligence before saving.')
            for (model, effort), roles in requested.items():
                for role in roles:
                    latest['roles'].setdefault(role, {}).update(model=model, reasoning_effort=effort)
            runner.save(path, latest)
            self.config['roles'] = latest['roles']
            return self.agent_intelligence()

    def workflow_mode(self):
        path, data, version = self._project_config_snapshot()
        return {'path': str(path), 'version': version, 'mode': runner.workflow_mode(data),
                'modes': runner.WORKFLOW_MODES}

    def save_workflow_mode(self, mode, version):
        if not isinstance(mode, str) or mode not in runner.WORKFLOW_MODES:
            raise ValueError('Select a valid workflow mode.')
        with runner.project_config_lock:
            path, data, current = self._project_config_snapshot()
            if version != current:
                raise RuntimeError('Project configuration changed on disk. Reopen Workflow mode before saving.')
            if mode != runner.workflow_mode(data):
                data['workflow_mode'] = mode
                runner.save(path, data)
                self.config['workflow_mode'] = mode
            return self.workflow_mode()

    def reset_role(self, role):
        return {'reset': self.reset_roles([role])['reset']}

    def reset_roles(self, roles):
        valid_roles = (*runner.ROLES, 'coordinator', 'communicator')
        if not isinstance(roles, list) or not roles or any(role not in valid_roles for role in roles):
            raise ValueError('Select at least one valid role.')
        selected = set(roles)
        with self.lock:
            if self.busy or self.workflow_starting or (self.control.running and self.control.running.is_alive()):
                raise RuntimeError('Wait for chat or pause the workflow before resetting sessions.')
            base = self.session.parent
            for entry in self.tasks():
                role = runner.WORKFLOW_PHASES.get(entry['phase'])
                if entry['status'] != 'running' or role not in selected:
                    continue
                path = base / Path(entry['file']).stem / 'state.json'
                if path.exists() and json.loads(path.read_text(encoding='utf-8-sig')).get('in_progress'):
                    raise RuntimeError(f"Recover task {entry['id']} before resetting its {role} session.")

            paths = []
            if 'coordinator' in selected:
                paths.append(self.session)
            if 'communicator' in selected:
                paths.append(self.communicator_session)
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

    def _workflow_event(self, role, text):
        if not text:
            return
        with self.lock:
            self.messages.append({'role': role, 'text': text})
            self._save()

    def command(self, command):
        if not isinstance(command, str) or not command.strip() or len(command) > 100000:
            raise ValueError('Enter a command of up to 100,000 characters.')
        name = command.strip().split(maxsplit=1)[0].lower()
        if not (name in ('/resume', '/start', '/pause', '/stop', '/message', '/messages', '/messagequeue', '/resetlimit', '/recentlimit', '/status') or name.startswith('/message@')):
            raise ValueError('Unknown command. Open Actions for available commands.')
        starting = name in ('/resume', '/start')
        with self.lock:
            if starting and (self.workflow_starting or (self.control.running and self.control.running.is_alive())):
                raise RuntimeError('Work is already active; pause it before starting another role.')
            self.messages.append({'role': 'user', 'text': command})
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

    def _answer(self, message):
        try:
            answer = self.invoke(message)
            response, actions = answer if isinstance(answer, tuple) else (answer, None)
            with self.lock:
                if not self.progress or self.progress[-1] != response:
                    self._workflow_event('communicator', response or '(No response returned.)')
            if actions and 'task_plan' in actions:
                try:
                    tasks = self._create_tasks(actions['task_plan'])
                    listing = '\n'.join(f"- {task['file']}" for task in tasks)
                    self._workflow_event('system', f'Task plan saved ({len(tasks)}).\n\n{listing}')
                except (OSError, ValueError, RuntimeError) as exc:
                    self._workflow_event('error', f'Task plan could not be saved: {exc}')
                    return
            if actions and 'handoff' in actions:
                try:
                    self._forward_handoff(actions['handoff'])
                except (OSError, ValueError, RuntimeError) as exc:
                    self._workflow_event('error', f'Handoff request could not be completed: {exc}')
        except Exception as exc:
            self._workflow_event('error', f'Chat failed: {exc}')
        finally:
            with self.lock:
                self.progress = []
                self.busy = False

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

    def _forward_handoff(self, handoff):
        with self.control.lock:
            with self.lock:
                if handoff['resume'] and self.workflow_starting:
                    raise RuntimeError('The workflow is already starting.')
            self.control.forward_handoff(**handoff)

    def _invoke(self, text):
        config = self.config
        role = 'communicator'
        session_path = self.communicator_session
        registry = json.loads(session_path.read_text(encoding='utf-8')) if session_path.exists() else {'roles': {}}
        settings = dict(runner.role_settings(config, role), project_dir=config['project_dir'])
        prompt = runner.chat_prompt(config, role, text)
        with tempfile.TemporaryDirectory(prefix='orchestrator-communicator-') as directory:
            context_path = Path(directory) / 'context.json'
            request_path = Path(directory) / 'handoff.json'
            task_plan_path = Path(directory) / 'task-plan.json'
            with self.control.lock:
                activity = {'task': self.control.task, 'role': self.control.role,
                            'running': bool(self.control.running and self.control.running.is_alive())}
            context = {
                'config': {key: config[key] for key in ('task_dir', 'orch_history_dir', 'completed_file', 'schedule', 'workflow_mode')
                           if key in config},
                'schedule': {key: getattr(self.args, key, None)
                             for key in ('schedule', 'allow_partial_dependencies', 'skip_partial')},
                'activity': activity,
                'web_chat_root': str(self.history.parent),
                'request': str(request_path),
                'task_plan': str(task_plan_path),
            }
            runner.save(context_path, context)
            settings['communicator_context'] = context_path.as_posix()
            response = runner.call(runner.executable_command(self.args.codex), role, prompt, settings, registry,
                                   session_path, self.call_history, 'chat', 'chat', on_message=self._progress)
            actions = {}
            if request_path.exists():
                actions['handoff'] = validate_handoff(json.loads(request_path.read_text(encoding='utf-8')))
            if task_plan_path.exists():
                actions['task_plan'] = json.loads(task_plan_path.read_text(encoding='utf-8'))
            return response, actions or None

    def wait(self):
        if self.worker:
            self.worker.join()
        if self.control.running:
            self.control.running.join()


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, service):
        super().__init__(address, Handler)
        self.service = service
        self.token = secrets.token_urlsafe(32)
        self.host = f'127.0.0.1:{self.server_address[1]}'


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
        elif self.path == '/api/tasks':
            self._json(200, {'tasks': self.server.service.tasks()})
        elif urlsplit(self.path).path == '/api/task':
            try:
                identifier = parse_qs(urlsplit(self.path).query).get('id', [''])[0]
                self._json(200, self.server.service.task(identifier))
            except (ValueError, OSError) as exc:
                self._json(400, {'error': str(exc)})
        elif self.path == '/api/state':
            self._json(200, self.server.service.state())
        else:
            self._json(404, {'error': 'Not found.'})

    def do_POST(self):
        if not self._host_ok() or self.headers.get('Origin') != 'http://' + self.server.host or not secrets.compare_digest(self.headers.get('X-Chat-Token', ''), self.server.token):
            self._json(403, {'error': 'Request rejected.'})
            return
        if self.path not in ('/api/messages', '/api/command', '/api/task', '/api/findings', '/api/reset-role',
                             '/api/reset-roles', '/api/agent-prompts', '/api/agent-intelligence', '/api/workflow-mode'):
            self._json(404, {'error': 'Not found.'})
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if length <= 0 or length > 500000:
                raise ValueError('Invalid request size.')
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError('Invalid request.')
            if self.path == '/api/workflow-mode':
                self._json(200, self.server.service.save_workflow_mode(data.get('mode'), data.get('version')))
                return
            if self.path == '/api/agent-intelligence':
                self._json(200, self.server.service.save_agent_intelligence(data.get('changes'), data.get('version')))
                return
            if self.path == '/api/agent-prompts':
                self._json(200, self.server.service.save_agent_prompts(data.get('changes'), data.get('version')))
                return
            if self.path == '/api/reset-roles':
                self._json(200, self.server.service.reset_roles(data.get('roles')))
                return
            if self.path == '/api/reset-role':
                self._json(200, self.server.service.reset_role(data.get('role')))
                return
            if self.path == '/api/findings':
                result = self.server.service.save_findings(data.get('id', ''), data.get('content'), data.get('version'))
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
        service.wait()
