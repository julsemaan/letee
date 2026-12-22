"""The preparation entry point must stay stdlib-only and preserve validation."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


class EntrypointTests(unittest.TestCase):
    def test_warm_commands_dispatch_without_reinterpreting_shell_arguments(self):
        from letee import entrypoint, __main__ as cli
        from unittest.mock import Mock
        remote = Mock()
        remote.attach.return_value = 7
        broker = Mock()
        broker.serve.return_value = 8
        args = ["attachment", "-session", '["tmux", "-S", "/socket"]', "exec tmux ...", "0"]
        with patch.dict(sys.modules, {"letee.warm_remote": remote, "letee.broker": broker}):
            for run in (entrypoint.run_cli, cli.main):
                self.assertEqual(run(["warm-attach", *args]), 7)
                remote.attach.assert_called_with(*args)
                self.assertEqual(run(["warm-control"]), 8)
                broker.serve.assert_called_with()

    def test_prepare_avoids_full_cli_and_configuration_imports(self):
        with tempfile.TemporaryDirectory() as directory:
            script = """
import sys
from pathlib import Path
from unittest.mock import patch
from letee import entrypoint, paste_paths
with patch.object(paste_paths, 'paste_root', return_value=Path(sys.argv[1])):
    result = entrypoint.run_cli(['paste-bridge', 'prepare', 'a' * 32, '["tmux", "-S", "/scratch/socket"]'])
assert result == 0
assert 'letee.__main__' not in sys.modules
assert 'letee.config' not in sys.modules
assert 'tomlkit' not in sys.modules
"""
            result = subprocess.run([sys.executable, "-c", script, directory],
                                    capture_output=True, text=True, timeout=5, check=True)
            path = Path(result.stdout.strip())
            self.assertEqual(path.parent, Path(directory))
            self.assertEqual(path.stat().st_mode & 0o777, 0o700)

    def test_prepare_matches_existing_server_identity(self):
        from letee import clipboard, entrypoint, paste_paths
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = json.dumps(["tmux", "-S", "/scratch/socket"])
            with patch.object(paste_paths, "paste_root", return_value=root):
                expected = clipboard.prepare("a" * 32, base)
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    self.assertEqual(entrypoint.run_cli(["paste-bridge", "prepare", "a" * 32, base]), 0)
                self.assertEqual(output.getvalue(), str(expected) + "\n")

    def test_prepare_errors_are_redacted_and_other_commands_delegate(self):
        from letee import entrypoint, paste_paths, __main__ as cli
        error = io.StringIO()
        with (patch.object(paste_paths, "prepare", side_effect=ValueError("SECRET")),
              contextlib.redirect_stderr(error)):
            self.assertEqual(entrypoint.run_cli(["paste-bridge", "prepare", "bad", "[]"]), 1)
        self.assertNotIn("SECRET", error.getvalue())
        for argv in (["version"], ["paste-bridge", "prepare"], ["-L", "other", "version"]):
            with patch.object(cli, "run_cli", return_value=7) as run:
                self.assertEqual(entrypoint.run_cli(argv), 7)
                run.assert_called_once_with(argv)

    def test_remote_command_preserves_login_environment_and_arguments(self):
        from letee import sessions
        arguments = ["paste-bridge", "prepare", "a" * 32, '["custom tmux", "-S", "/socket \'quoted\'"]']
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / "custom bin"
            binary.mkdir()
            executable = binary / "letee"
            executable.write_text(f"#!{sys.executable}\nimport json, os, sys\n"
                                  "assert os.environ['LETEE_LOGIN_READY'] == 'yes'\nprint(json.dumps(sys.argv[1:]))\n")
            executable.chmod(0o700)
            marker = root / "login-used"
            shell = root / "login-shell"
            import shlex
            shell.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(marker))}\n"
                             f"export PATH={shlex.quote(str(binary))}:/usr/bin:/bin\n"
                             "export LETEE_LOGIN_READY=yes\nexec /bin/sh -c \"$2\"\n")
            shell.chmod(0o700)
            installed = root / ".local/bin/letee"
            for location in ("path", "installer", "login"):
                if location == "installer":
                    installed.parent.mkdir(parents=True)
                    installed.symlink_to(executable)
                elif location == "login":
                    installed.unlink()
                env = {**os.environ, "HOME": str(root), "SHELL": str(shell),
                       "PATH": str(binary) + ":/usr/bin:/bin" if location == "path" else "/usr/bin:/bin"}
                command = "env PI_PASTE_TOKEN=SECRET " + sessions.remote_letee_command(*arguments)
                result = subprocess.run(["/bin/sh", "-c", command],
                                        env=env, check=True, capture_output=True, text=True, timeout=5)
                self.assertEqual(json.loads(result.stdout), arguments)
                self.assertTrue(marker.exists())
