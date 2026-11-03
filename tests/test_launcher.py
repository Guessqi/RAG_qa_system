"""启动器的隔离测试：不启动服务、不占用端口。"""

import contextlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

SPEC = importlib.util.spec_from_file_location("backend_launcher", Path(__file__).resolve().parents[1] / "run.py")
launcher = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = launcher
SPEC.loader.exec_module(launcher)


class LauncherTests(unittest.TestCase):
    def test_dry_run_never_starts_processes_or_creates_logs(self):
        output = io.StringIO()
        with patch.object(launcher.subprocess, "Popen") as spawn, \
                patch.object(Path, "mkdir") as mkdir, contextlib.redirect_stdout(output):
            self.assertEqual(launcher.main(["--dry-run", "--services", "parse", "console"]), 0)
        spawn.assert_not_called()
        mkdir.assert_not_called()
        self.assertIn("parse-service", output.getvalue())
        self.assertNotIn("[embed]", output.getvalue())
        self.assertNotIn("--reload", output.getvalue())

    def test_env_quotes_comments_and_environment_precedence(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text('A=file\nB="abc # def" # note\nC=C:\\models # note\n', encoding="utf-8")
            env = {"A": "shell"}
            launcher.load_env(path, env)
            self.assertEqual(env, {"A": "shell", "B": "abc # def", "C": "C:\\models"})

    def test_preflight_failure_never_starts_processes(self):
        with patch.object(Path, "is_file", return_value=True), \
                patch.object(launcher, "load_env"), \
                patch.object(launcher, "port_open", return_value=True), \
                patch.object(launcher.subprocess, "Popen") as spawn, \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(launcher.main(["--services", "storage"]), 1)
        spawn.assert_not_called()

    def test_startup_failure_cleans_owned_process(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "services/storage-service").mkdir(parents=True)
            python = root / "python.exe"
            python.touch()
            proc = Mock()
            proc.pid = 1234
            proc.returncode = 2
            proc.poll.return_value = 2
            with patch.object(launcher, "ROOT", root), \
                    patch.object(launcher, "port_open", return_value=False), \
                    patch.object(launcher.subprocess, "Popen", return_value=proc), \
                    patch.object(launcher, "stop_all") as cleanup, \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(launcher.main(["--python", str(python), "--services", "storage"]), 1)
                self.assertEqual(cleanup.call_args.args[0][0][1], proc)

    def test_cleanup_escalates_to_kill_after_timeout(self):
        proc = Mock()
        proc.poll.return_value = None
        proc.wait.side_effect = [subprocess.TimeoutExpired("mock", 8), 0]
        with contextlib.redirect_stdout(io.StringIO()):
            launcher.stop_all([(launcher.SERVICES[0], proc, Path("unused.log"))])
        proc.kill.assert_called_once()

    def test_saved_model_reaches_spawn_environment(self):
        relative = Path('packages/ingest_contracts/src/ingest_contracts/model_config.py')
        source = (launcher.ROOT / relative).read_text(encoding='utf-8')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / relative).parent.mkdir(parents=True)
            (root / relative).write_text(source, encoding='utf-8')
            (root / '.console').mkdir()
            (root / '.console/models.json').write_text(json.dumps({'embedding': {
                'mode': 'api_key', 'protocol': 'openai', 'model': 'saved-model',
                'base_url': 'https://provider.example/v1', 'api_key': 'launcher-secret',
                'timeout_s': 60, 'dim': 1024}}), encoding='utf-8')
            (root / 'services/storage-service').mkdir(parents=True)
            python = root / 'python.exe'
            python.touch()
            proc = Mock(pid=42, returncode=2)
            proc.poll.return_value = 2
            with patch.object(launcher, 'ROOT', root), \
                    patch.object(launcher, 'port_open', return_value=False), \
                    patch.object(launcher.subprocess, 'Popen', return_value=proc) as spawn, \
                    patch.object(launcher, 'stop_all'), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(launcher.main(['--python', str(python), '--services', 'storage']), 1)
            env = spawn.call_args.kwargs['env']
            self.assertEqual(env['INGEST_EMBED_BACKEND'], 'openai')
            self.assertEqual(env['INGEST_EMBED_MODEL'], 'saved-model')
            self.assertEqual(env['INGEST_EMBED_API_KEY'], 'launcher-secret')


if __name__ == "__main__":
    unittest.main()
