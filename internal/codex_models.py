"""Read the model picker catalog from the local Codex app server."""
import json
import queue
import subprocess
import tempfile
import threading
import time


def list_codex_models(command, project_dir):
    deadline = time.monotonic() + 60
    messages = queue.Queue()
    with tempfile.TemporaryFile(mode='w+t', encoding='utf-8', errors='replace') as errors:
        process = subprocess.Popen([*command, 'app-server', '--listen', 'stdio://'],
                                   cwd=project_dir, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=errors, text=True, encoding='utf-8', errors='replace')

        def read_messages():
            try:
                for line in process.stdout:
                    messages.put(line)
            finally:
                messages.put(None)

        reader = threading.Thread(target=read_messages, daemon=True)
        reader.start()

        def send(message):
            process.stdin.write(json.dumps(message) + '\n')
            process.stdin.flush()

        def request(identifier, method, params):
            send({'id': identifier, 'method': method, 'params': params})
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError('Codex model discovery timed out.')
                try:
                    line = messages.get(timeout=remaining)
                except queue.Empty:
                    raise ValueError('Codex model discovery timed out.') from None
                if line is None:
                    errors.seek(0)
                    detail = errors.read().strip()[-500:]
                    raise ValueError('Codex app server closed before returning the model catalog. ' + detail)
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(message, dict) or message.get('id') != identifier:
                    continue
                if 'error' in message:
                    raise ValueError('Codex model discovery failed. ' + str(message['error'].get('message', ''))[:500])
                return message.get('result', {})

        try:
            request(0, 'initialize', {'clientInfo': {'name': 'agent_orchestrator', 'version': '1.0'}})
            send({'method': 'initialized', 'params': {}})
            models, cursor, seen, seen_cursors = [], None, set(), set()
            identifier = 1
            while True:
                params = {'limit': 100, 'includeHidden': True}
                if cursor is not None:
                    params['cursor'] = cursor
                result = request(identifier, 'model/list', params)
                for item in result.get('data', []):
                    model = item.get('model') or item.get('id')
                    efforts = [entry['reasoningEffort'] for entry in item.get('supportedReasoningEfforts', [])
                               if isinstance(entry, dict) and isinstance(entry.get('reasoningEffort'), str)]
                    tiers = [entry.get('id', '').casefold() for entry in item.get('serviceTiers', [])
                             if isinstance(entry, dict) and isinstance(entry.get('id'), str)]
                    tiers.extend(value.casefold() for value in item.get('additionalSpeedTiers', [])
                                 if isinstance(value, str))
                    if isinstance(model, str) and model and efforts and model not in seen:
                        seen.add(model)
                        models.append({'model': model, 'label': item.get('displayName') or model,
                                       'efforts': list(dict.fromkeys(efforts)),
                                       'default_effort': item.get('defaultReasoningEffort'),
                                       'fast_available': any(tier in ('fast', 'priority') for tier in tiers),
                                       'hidden': bool(item.get('hidden'))})
                cursor = result.get('nextCursor')
                if not cursor:
                    break
                if cursor in seen_cursors:
                    raise ValueError('Codex returned a repeated model catalog cursor.')
                seen_cursors.add(cursor)
                identifier += 1
            if not models:
                raise ValueError('Codex returned no models with reasoning effort choices.')
            return models
        except (BrokenPipeError, OSError) as exc:
            raise ValueError('Could not communicate with the Codex app server.') from exc
        finally:
            try:
                process.stdin.close()
            except OSError:
                pass
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            reader.join(timeout=1)
            process.stdout.close()
