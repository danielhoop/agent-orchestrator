"""POSIX pseudo-terminal coverage for chat key input."""
import os
import sys
import unittest


@unittest.skipIf(os.name == 'nt', 'POSIX pseudo-terminal required')
class ChatTerminalTests(unittest.TestCase):
    def test_shift_enter_and_paste_preserve_lines(self):
        import json
        import pty
        import select
        import subprocess
        import tempfile
        from pathlib import Path

        master, slave = pty.openpty()
        root = Path(__file__).resolve().parent.parent
        script = (
            'import sys, json; from pathlib import Path; '
            'from agent_orchestrator import ConsoleControl; '
            'c=ConsoleControl(Path(sys.argv[1])); '
            'print("READY", flush=True); '
            'result=c.read_enhanced_chat_input(); '
            'print("RESULT=" + json.dumps(result), flush=True)'
        )
        with tempfile.TemporaryDirectory() as directory:
            process = subprocess.Popen([sys.executable, '-c', script, str(Path(directory) / 'control.json')],
                                       cwd=root, stdin=slave, stdout=slave, stderr=slave, close_fds=True)
            os.close(slave)
            output = bytearray()
            def wait_for(marker):
                import time
                end = time.monotonic() + 5
                while marker not in output and time.monotonic() < end:
                    ready, _, _ = select.select([master], [], [], max(0, end - time.monotonic()))
                    if not ready:
                        break
                    try:
                        output.extend(os.read(master, 4096))
                    except OSError:
                        break
                self.assertIn(marker, output, bytes(output))
            try:
                wait_for(b'\x1b[?u')
                os.write(master, b'\x1b[?0u')
                wait_for(b'\x1b[>9u')
                os.write(master, b'\x1b[104u\x1b[105u\x1b[13;2u\x1b[200~paste\nline\x1b[201~\x1b[13u')
                wait_for(b'RESULT=')
                process.wait(timeout=5)
                self.assertEqual(process.returncode, 0, bytes(output))
                self.assertIn(b'RESULT="hi\\npaste\\nline\\n"', output)
                self.assertIn(b'\x1b[<u', output)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
                os.close(master)
