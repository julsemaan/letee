"""Inner sessions run on letee's bundled tmux, locally and on remote hosts."""

import io
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import Mock, patch

from letee import cockpit, config, sessions
from letee.__main__ import main
from letee.names import PaneTarget, Target
from tests import disable_session_restore


def setUpModule():
    disable_session_restore()
    for name, value in (("_attach_features", "clipboard"), ("load_ssh_image_paste", False)):
        patcher = patch.object(sessions, name, return_value=value)
        patcher.start()
        unittest.addModuleCleanup(patcher.stop)


LOCAL_TMUX = "/opt/letee/bundle/tmux"
REMOTE_TMUX = "/home/me/.local/share/letee/tmux"


def ssh_result(stdout="", returncode=0, stderr=""):
    """Fake the remote_tmux ssh Popen: write output to its files and exit with returncode."""
    process = Mock(pid=None)
    process.wait.return_value = returncode

    def popen(args, **kwargs):
        kwargs["stdout"].write(stdout)
        kwargs["stderr"].write(stderr)
        process.args = args
        return process
    popen.process = process
    return popen


class TmuxPathCommandTest(unittest.TestCase):
    def test_prints_marker_with_resolved_tmux(self):
        cases = (
            (LOCAL_TMUX, LOCAL_TMUX, LOCAL_TMUX),
            ("tmux", "/opt/homebrew/bin/tmux", "/opt/homebrew/bin/tmux"),
            ("tmux", None, "tmux"),
        )
        for executable, resolved, expected in cases:
            with self.subTest(executable=executable, resolved=resolved), \
                    patch("letee.tmux.tmux_executable", return_value=executable), \
                    patch("letee.__main__.shutil.which", return_value=resolved) as which, \
                    redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(main(["tmux-path"]), 0)
            which.assert_called_once_with(executable)
            self.assertEqual(stdout.getvalue(), f"LETEE_WARM=1\nLETEE_TMUX={expected}\n")


class TmuxCommandTest(unittest.TestCase):
    def test_execs_letee_tmux_with_verbatim_arguments_and_bundle_path(self):
        cases = (
            (["tmux", "-L", "letee.inner", "ls"], ["-L", "letee.inner", "ls"]),
            (["-L", "work", "tmux", "-V"], ["-V"]),
            (["-Lwork", "tmux", "-V"], ["-V"]),
            (["tmux"], []),
        )
        for argv, expected in cases:
            with self.subTest(argv=argv), \
                    patch.dict(os.environ, {"PATH": "/usr/bin"}, clear=True), \
                    patch("letee.tmux.tmux_executable", return_value=LOCAL_TMUX), \
                    patch("letee.__main__.os.execvpe", side_effect=SystemExit(0)) as execvpe, \
                    self.assertRaises(SystemExit):
                main(argv)
            execvpe.assert_called_once_with(LOCAL_TMUX, [LOCAL_TMUX, *expected], {"PATH": "/opt/letee/bundle:/usr/bin"})

    def test_other_commands_do_not_exec_tmux(self):
        with patch("letee.__main__.os.execvpe") as execvpe, redirect_stdout(io.StringIO()):
            main(["version"])
        execvpe.assert_not_called()

    def test_help_and_unknown_options_before_tmux_go_to_argparse(self):
        for argv in (["--help", "tmux"], ["--bogus", "tmux"]):
            with self.subTest(argv=argv), \
                    patch("letee.__main__.os.execvpe") as execvpe, \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit):
                main(argv)
            execvpe.assert_not_called()


class PathPrefixTest(unittest.TestCase):
    def test_local_env_puts_bundle_dir_first_only_for_absolute_tmux(self):
        with patch.dict(os.environ, {"PATH": "/usr/bin", "TMUX": "x"}, clear=True):
            with patch("letee.tmux.tmux_executable", return_value=LOCAL_TMUX):
                self.assertEqual(sessions._inner_server_env(), {"PATH": "/opt/letee/bundle:/usr/bin"})
            with patch("letee.tmux.tmux_executable", return_value="tmux"):
                self.assertEqual(sessions._inner_server_env(), {"PATH": "/usr/bin"})

    def test_local_attach_string_prefixes_path_only_for_absolute_tmux(self):
        target = Target("local", "work")
        with patch("letee.tmux.tmux_executable", return_value=LOCAL_TMUX):
            self.assertEqual(
                sessions.attach_command(target, overlay=False),
                f'env -u TMUX PATH=/opt/letee/bundle:"$PATH" {LOCAL_TMUX} -L letee.inner -T clipboard new-session -A -s work',
            )
        with patch("letee.tmux.tmux_executable", return_value="tmux"):
            self.assertEqual(
                sessions.attach_command(target, overlay=False),
                "env -u TMUX tmux -L letee.inner -T clipboard new-session -A -s work",
            )

    def test_remote_commands_use_remote_tmux_with_path_prefix(self):
        target = Target("ssh", "work", "dev")
        prefix = f'PATH=/home/me/.local/share/letee:"$PATH" {REMOTE_TMUX}'
        with patch("letee.sessions.remote_tmux", return_value=REMOTE_TMUX), \
                patch("letee.sessions.subprocess.run") as run:
            sessions.kill(target)
            self.assertEqual(run.call_args.args[0][-1], f"{prefix} -L letee.inner kill-session -t work")
            sessions.kill_agent(PaneTarget(target, "@3", "%7", "/tmp/sock"))
            self.assertIn(f" -- {REMOTE_TMUX} /tmp/sock %7 ", run.call_args.args[0][-1])
        with patch("letee.sessions.remote_tmux", return_value="tmux"), \
                patch("letee.sessions.subprocess.run") as run:
            sessions.kill(target)
            self.assertEqual(run.call_args.args[0][-1], "tmux -L letee.inner kill-session -t work")


class RemoteLeteeCommandTest(unittest.TestCase):
    def test_resolution_executes_path_first_then_default_and_reports_missing(self):
        with tempfile.TemporaryDirectory(prefix="remote home ' ") as directory:
            home = Path(directory)
            fallback = home / ".local/bin/letee"
            fallback.parent.mkdir(parents=True)
            path_bin = home / "path bin"
            path_bin.mkdir()
            # Keep the test independent of host login profiles while checking -lc.
            shell = home / "login shell"
            shell.write_text('#!/bin/sh\n[ "$1" = -lc ] || exit 99\nexec /bin/sh -c "$2"\n')
            shell.chmod(0o755)
            env = {"HOME": str(home), "PATH": str(path_bin), "SHELL": str(shell),
                   "XDG_CONFIG_HOME": str(home / "config")}

            def install(path, marker):
                path.write_text(f"#!/bin/sh\nprintf 'LETEE_TMUX=/{marker}/tmux\\n'\n")
                path.chmod(0o755)

            install(fallback, "fallback")
            for on_path in (False, True):
                with self.subTest(on_path=on_path):
                    if on_path:
                        install(path_bin / "letee", "path")
                    result = subprocess.run(sessions._REMOTE_TMUX_PATH, shell=True,
                                            env=env, capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    expected = "path" if on_path else "fallback"
                    self.assertEqual(result.stdout, f"LETEE_TMUX=/{expected}/tmux\n")
            (path_bin / "letee").unlink()
            fallback.unlink()
            result = subprocess.run(sessions._REMOTE_TMUX_PATH, shell=True,
                                    env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 127)


class RemoteTmuxTest(unittest.TestCase):
    def setUp(self):
        sessions.forget_remote_tmux()
        self.addCleanup(sessions.forget_remote_tmux)

    def test_miss_resolves_through_login_shell_and_caches(self):
        noise = "Welcome to dev\nLETEE_TMUX=/stale/tmux\nmotd\n"
        with patch("letee.sessions.subprocess.Popen", side_effect=ssh_result(f"{noise}LETEE_TMUX={REMOTE_TMUX}\n")) as run:
            self.assertEqual(sessions.remote_tmux("dev"), REMOTE_TMUX)
            self.assertEqual(sessions.remote_tmux("dev"), REMOTE_TMUX)
        run.assert_called_once()
        command = run.call_args.args[0]
        self.assertEqual(command[-2:], ("dev", sessions._REMOTE_TMUX_PATH))
        self.assertIn("BatchMode=yes", command)
        self.assertEqual(json.loads(config.remote_tmux_cache_path().read_text()), {"dev": REMOTE_TMUX})

    def test_warm_master_requires_capability_and_caches_only_successful_resolution(self):
        with patch.object(sessions.subprocess, "run", side_effect=[
            OSError(), Mock(stdout="controlpath relative\n"), Mock(stdout="controlpath /ssh/managed\n"),
        ]) as run:
            for marker in ("", "LETEE_WARM=2\n", "LETEE_WARM=1\n"):
                sessions.forget_remote_tmux()
                result = ssh_result(f"{marker}LETEE_TMUX={REMOTE_TMUX}\n")
                with patch.object(sessions.subprocess, "Popen", side_effect=result):
                    self.assertEqual(sessions.remote_tmux("dev"), REMOTE_TMUX)
                self.assertEqual(sessions.cached_remote_tmux("dev"), REMOTE_TMUX)
                if marker != "LETEE_WARM=1\n":
                    self.assertEqual(sessions.warm_master("dev"), "")
            for name in ("load_persistent_ssh", "load_remote_session_cache_size", "load_remote_session_cache_size_per_host"):
                with patch.object(sessions, name, return_value=0):
                    self.assertEqual(sessions.warm_master("dev"), "")
            run.assert_not_called()
            self.assertEqual(sessions.warm_master("dev"), "")
            self.assertEqual(sessions.warm_master("dev"), "")
            self.assertEqual(sessions.warm_master("dev"), "/ssh/managed")
            self.assertEqual(sessions.warm_master("dev"), "/ssh/managed")
            self.assertEqual(run.call_count, 3)
            self.assertEqual(run.call_args.args[0], sessions.ssh_command("-G", "dev", persistent_ssh=True))

    def test_miss_honors_caller_timeouts(self):
        with patch("letee.sessions.subprocess.Popen", side_effect=ssh_result(f"LETEE_TMUX={REMOTE_TMUX}\n")) as run:
            sessions.remote_tmux("dev", connect_timeout=7, timeout=12.5)
        self.assertIn("ConnectTimeout=7", run.call_args.args[0])
        run.side_effect.process.wait.assert_called_once_with(timeout=12.5)

    def test_missing_letee_raises_install_hint_and_caches_nothing(self):
        for result in (ssh_result("Welcome\n"), ssh_result("", 127, "sh: letee: not found")):
            with self.subTest(result=result), patch("letee.sessions.subprocess.Popen", side_effect=result), \
                    self.assertRaises(sessions.RemoteLeteeMissing) as raised:
                sessions.remote_tmux("dev")
            self.assertIn("letee is not installed on dev", str(raised.exception))
            self.assertIn("install.sh | sh", str(raised.exception))
        self.assertFalse(config.remote_tmux_cache_path().exists())

    def test_missing_letee_lists_only_hosts_without_letee(self):
        errors = {"bare": sessions.RemoteLeteeMissing("missing"), "down": SystemExit("dev: timed out")}

        def resolve(host):
            if host in errors:
                raise errors[host]
            return REMOTE_TMUX

        with patch("letee.sessions.remote_tmux", side_effect=resolve):
            self.assertEqual(sessions.missing_letee(["ok", "bare", "down"]), ["bare"])

    def test_missing_letee_caches_every_host_resolved_in_parallel(self):
        hosts = ["a", "b", "c"]
        barrier = threading.Barrier(len(hosts), timeout=5)
        load = sessions._load_remote_tmux

        def popen(args, **kwargs):
            barrier.wait()
            return ssh_result(f"LETEE_TMUX=/{args[-2]}/tmux\n")(args, **kwargs)

        def slow_load():
            cache = load()
            time.sleep(0.05)
            return cache

        with patch("letee.sessions.subprocess.Popen", side_effect=popen), \
                patch("letee.sessions._load_remote_tmux", side_effect=slow_load):
            self.assertEqual(sessions.missing_letee(hosts), [])
        self.assertEqual(json.loads(config.remote_tmux_cache_path().read_text()),
                         {host: f"/{host}/tmux" for host in hosts})

    def test_unreachable_host_reports_ssh_error(self):
        with patch("letee.sessions.subprocess.Popen", side_effect=ssh_result("", 255, "ssh: connect to host dev: Connection refused\n")), \
                self.assertRaises(SystemExit) as raised:
            sessions.remote_tmux("dev")
        self.assertEqual(str(raised.exception), "ssh: connect to host dev: Connection refused")

    def test_hands_ssh_process_to_on_spawn(self):
        fake = ssh_result(f"LETEE_TMUX={REMOTE_TMUX}\n")
        on_spawn = Mock()
        with patch("letee.sessions.subprocess.Popen", side_effect=fake) as popen:
            self.assertEqual(sessions.remote_tmux("dev", on_spawn=on_spawn), REMOTE_TMUX)
        on_spawn.assert_called_once_with(fake.process)
        self.assertTrue(popen.call_args.kwargs["start_new_session"])

    def test_timeout_kills_and_reaps_ssh(self):
        fake = ssh_result()
        fake.process.pid = 4242
        fake.process.wait.side_effect = [subprocess.TimeoutExpired(("ssh",), 3), -9]
        with patch("letee.sessions.subprocess.Popen", side_effect=fake), \
                patch("letee.sessions.os.killpg") as killpg, self.assertRaises(SystemExit) as raised:
            sessions.remote_tmux("dev", timeout=3)
        self.assertEqual(str(raised.exception), "dev: timed out")
        killpg.assert_called_once_with(4242, signal.SIGKILL)
        self.assertEqual(fake.process.wait.call_count, 2)
        self.assertFalse(config.remote_tmux_cache_path().exists())

    def test_forget_clears_cache(self):
        with patch("letee.sessions.subprocess.Popen", side_effect=ssh_result(f"LETEE_TMUX={REMOTE_TMUX}\n")) as run:
            sessions.remote_tmux("dev")
            sessions.forget_remote_tmux()
            sessions.remote_tmux("dev")
        self.assertEqual(run.call_count, 2)


class CurrentTargetTest(unittest.TestCase):
    def assert_parses(self, command, expected):
        with (
            patch.object(cockpit, "_option", return_value=""),
            patch.object(cockpit, "right_pane", return_value="%2"),
            patch.object(cockpit.tmux, "out", return_value=command),
        ):
            self.assertEqual(cockpit.current_target(), expected)

    def test_parses_absolute_tmux_with_path_prefix_and_bare_tmux(self):
        for executable in (LOCAL_TMUX, "tmux"):
            with self.subTest(executable=executable), \
                    patch("letee.tmux.tmux_executable", return_value=executable), \
                    patch("letee.sessions.remote_tmux", return_value=executable), \
                    patch("letee.sessions.load_persistent_ssh", return_value=False):
                local, remote = Target("local", "work"), Target("ssh", "work", "dev")
                self.assert_parses(sessions.attach_command(local, overlay=False), local)
                self.assert_parses(sessions.attach_command(remote, overlay=False), remote)
                pane = PaneTarget(local, "@3", "%7", "/tmp/tmux-1000/letee.inner")
                self.assert_parses(sessions.pane_attach_command(pane, overlay=False), local)

    def test_ssh_attach_string_shape(self):
        with patch("letee.sessions.remote_tmux", return_value=REMOTE_TMUX), \
                patch("letee.sessions.load_persistent_ssh", return_value=False):
            command = sessions.attach_command(Target("ssh", "work", "dev"), overlay=False)
        self.assertTrue(shlex.split(command)[-1].startswith(f'PATH=/home/me/.local/share/letee:"$PATH" {REMOTE_TMUX} -L'))


if __name__ == "__main__":
    unittest.main()
