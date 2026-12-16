"""Translate Codex JSON events into short, user-facing activity descriptions."""
import re


def command_label(command):
    # Codex may wrap a command in a shell invocation.
    unwrapped = re.sub(r'^.*?(?:bash|sh|pwsh|powershell)(?:\.exe)?\s+(?:-lc|-c|-Command)\s+', '',
                       command, flags=re.IGNORECASE).strip(" \"'")
    match = re.search(r'(?:^|[;&|]\s*)(?:Get-Content|cat|type|head|tail)\s+(?:-\w+\s+)*("[^"]+"|\x27[^\x27]+\x27|[^\s;&|]+)',
                      unwrapped, re.IGNORECASE)
    if match:
        return 'Reading ' + match[1].strip("\"'")
    match = re.search(r'(?:^|[;&|]\s*)sed\s+.*?\s+("[^"]+"|\x27[^\x27]+\x27|[^\s;&|]+)$',
                      unwrapped, re.IGNORECASE)
    if match:
        return 'Reading ' + match[1].strip("\"'")
    match = re.search(r'(?:^|[;&|]\s*)(?:rg|grep|Select-String)\s+', unwrapped, re.IGNORECASE)
    if match:
        return 'Searching files'
    return 'Running ' + (unwrapped[:210] + ('…' if len(unwrapped) > 210 else ''))


class CodexActivity:
    def __init__(self):
        self.actions = {}
        self.cursor = 0
        self.last_message_start = 0
        self.message_count = 0

    def observe(self, event):
        item = event.get('item')
        if not isinstance(item, dict) or event.get('type') not in ('item.started', 'item.updated', 'item.completed'):
            return None
        kind = item.get('type')
        if kind == 'agent_message':
            return {'mode': 'responding'}
        if kind == 'reasoning':
            return {'mode': 'thinking'}
        identifier = str(item.get('id', ''))
        status = item.get('status') or ('completed' if event['type'] == 'item.completed' else 'in_progress')
        entries = []
        if kind == 'command_execution':
            command = str(item.get('command', ''))
            entries.append((command_label(command), command, item.get('exit_code')))
        elif kind == 'file_change':
            for change in item.get('changes') or []:
                path = str(change.get('path', ''))
                verb = {'add': 'Creating', 'delete': 'Deleting', 'update': 'Editing'}.get(change.get('kind'), 'Changing')
                entries.append((verb + ' ' + path, path, None))
        elif kind == 'mcp_tool_call':
            name = '.'.join(str(item.get(key, '')) for key in ('server', 'tool')).strip('.')
            entries.append(('Using ' + name, name, None))
        elif kind == 'web_search':
            query = str(item.get('query', ''))
            entries.append(('Searching the web' + (': ' + query if query else ''), query, None))
        elif kind == 'todo_list':
            entries.append(('Updating the plan', '\n'.join(str(x.get('text', '')) for x in item.get('items') or []
                                                          if isinstance(x, dict)), None))
        elif kind == 'collab_tool_call':
            tool = str(item.get('tool', ''))
            entries.append(('Using ' + (tool or 'collaboration tool'), tool, None))
        elif kind in ('tool_call', 'function_call') or (isinstance(kind, str) and 'tool_call' in kind):
            name = str(item.get('name') or item.get('tool') or item.get('server') or '').strip()
            command = item.get('command')
            if command:
                detail = str(command)
                label = command_label(detail)
            else:
                detail = name
                label = 'Using ' + (name or 'tool')
            entries.append((label, detail, None))
        elif kind == 'error':
            message = str(item.get('message', ''))
            entries.append(('Error', message, None))
        elif isinstance(kind, str) and kind:
            entries.append((kind.replace('_', ' ').capitalize(), '', None))
        else:
            return None
        if not identifier:
            return {'mode': 'working', 'label': entries[-1][0]} if entries else None
        for index, (label, detail, exit_code) in enumerate(entries):
            self.actions[(identifier, index)] = {'kind': kind, 'label': label, 'detail': detail[:4000],
                                                 'status': status, 'exit_code': exit_code}
        if entries:
            return {'mode': 'working', 'label': entries[-1][0]}
        return None

    def message_actions(self):
        self.last_message_start = self.cursor
        actions = list(self.actions.values())[self.cursor:]
        self.cursor = len(self.actions)
        self.message_count += 1
        return actions

    def final_actions(self):
        return list(self.actions.values())[self.last_message_start:] if self.message_count else []
