"""Exercise queue tools locally; --live additionally asks Codex to call them."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid
import shutil
from contextlib import contextmanager
from types import SimpleNamespace

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'internal'))
from orchestrator_tools import handle
from agent_orchestrator import ROOT, configuration, executable_command, inventory, save, save_inventory, execute_task


@contextmanager
def fixture_directory(parent):
    path = parent / ('tool-verification-' + uuid.uuid4().hex)
    path.mkdir()
    try:
        yield str(path)
    finally:
        if path.resolve().parent != parent.resolve():
            raise RuntimeError('Fixture cleanup escaped its parent')
        shutil.rmtree(path)


def main():
    parent = ROOT / '.orchestrator-history'
    parent.mkdir(parents=True, exist_ok=True)
    with fixture_directory(parent) as temporary:
        root = Path(temporary)
        tasks = root / 'tasks'
        tasks.mkdir()
        (tasks / '001-example.md').write_text('# Example\n', encoding='utf-8')
        config = configuration(ROOT / 'agent_orchestrator_config.json')
        config.update(task_dir=str(tasks), orch_history_dir=str(root / 'history'), task_group_sessions=[])
        context = {'config': config, 'history': str(root), 'decision_path': str(root / 'decision.json')}
        args = {'request_id': 'verification', 'title': 'Prerequisite', 'instructions': 'Document the example.', 'before_task': '001'}
        first = handle(context, 'insert_task', args)
        assert handle(context, 'insert_task', args) == first
        history_root = Path(config['orch_history_dir'])
        base, entries = inventory(tasks, history_root)
        assert [entry['id'] for entry in entries] == ['002', '001']
        entries[1].update(status='partial', remaining='Verify the example.')
        save_inventory(base, tasks, entries)
        move = {'request_id': 'move-1', 'task': '1', 'before_task': '002', 'reason': 'Verify partial work first'}
        moved = handle(context, 'reorder_task', move)
        _, entries = inventory(tasks, history_root)
        assert [entry['id'] for entry in entries] == ['001', '002']
        assert entries[0]['status'] == 'partial' and entries[0]['remaining'] == 'Verify the example.'
        handle(context, 'reorder_task', {**move, 'request_id': 'move-2', 'task': '002', 'before_task': '001'})
        assert handle(context, 'reorder_task', move) == moved
        _, entries = inventory(tasks, history_root)
        assert [entry['id'] for entry in entries] == ['002', '001']
        assert handle(context, 'decide', {'action': 'RESUME', 'task': '002', 'reason': 'Verify routing'})['action'] == 'RESUME 002'
        print('Insertion, idempotency, ordering, and decision validation passed.', flush=True)
        if '--workflow' in sys.argv:
            config['auto_commit'] = False
            task = tasks / '004-workflow-check.md'
            task.write_text('# Workflow verification\nThis is a read-only orchestration smoke check. Read this file and confirm that it contains the token ORCHESTRATOR_SMOKE_OK. No implementation changes or test commands are needed. Acceptance: report finding the token; reviewers independently read the file. Preserve all repository files.\nORCHESTRATOR_SMOKE_OK\n', encoding='utf-8')
            execute_task(SimpleNamespace(codex='codex', resume_task=None), config, task, Path(config['orch_history_dir']))
            _, checked = inventory(tasks, Path(config['orch_history_dir']))
            assert next(entry for entry in checked if entry['id'] == '004')['status'] == 'finished'
            print('Live worker/reviewer/independent-review workflow passed.', flush=True)
        if '--live' in sys.argv:
            context['decision_path'] = str(root / 'live-decision.json')
            context_path = root / 'context.json'
            save(context_path, context)
            command = executable_command('codex') + ['exec', '--sandbox', 'read-only', '--model', config['roles']['coordinator']['model'],
                '-c', 'mcp_servers.task_orchestrator.command=' + json.dumps(Path(sys.executable).as_posix()),
                '-c', 'mcp_servers.task_orchestrator.default_tools_approval_mode="approve"',
                '-c', 'mcp_servers.task_orchestrator.args=' + json.dumps([(ROOT / 'internal/orchestrator_tools.py').as_posix(), context_path.as_posix()]),
                'This is an isolated tool integration check. Call task_orchestrator.insert_task with request_id live-check, title Live prerequisite, instructions Document the live example, before_task 001. Then call task_orchestrator.decide with action STOP and reason Verification complete. Do not use any other tools.']
            result = subprocess.run(command, cwd=ROOT)
            assert result.returncode == 0
            assert json.loads(Path(context['decision_path']).read_text())['action'] == 'STOP'
            assert len(list(tasks.glob('*.md'))) == 3
            print('Live Codex MCP integration passed.', flush=True)


if __name__ == '__main__':
    main()
