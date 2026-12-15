import json
import os
import shlex
import signal
import sys
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from letee import clipboard, config, paste_paths, sessions
from letee.names import Target


class ClipboardTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="lp-", dir="/tmp")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.base = json.dumps(["tmux", "-S", "/scratch/socket"])
        for module in (clipboard, paste_paths):
            root_patch = patch.object(module, "paste_root", return_value=self.root)
            root_patch.start()
            self.addCleanup(root_patch.stop)
        attached_patch = patch.object(clipboard, "attached", return_value=True)
        attached_patch.start()
        self.addCleanup(attached_patch.stop)
        self.env = patch.dict(os.environ, {"LETEE_CONFIG_DIR": str(self.root / "config")})
        self.env.start()
        self.addCleanup(self.env.stop)

    def envelope(self):
        return shlex.join(["env", "LETEE_PASTE_TMUX_BASE=" + self.base, "attach", "paste attach"])

    def test_server_identity_separates_sockets_and_preserves_aliases(self):
        key = "a" * 32
        with patch.dict(os.environ, {"TMUX_TMPDIR": str(self.root)}):
            named = clipboard.prepare(key, json.dumps(["tmux", "-L", "one"]))
            absolute = clipboard.prepare(key, json.dumps(["tmux", "-S", str(self.root / f"tmux-{os.getuid()}" / "one")]))
            other = clipboard.prepare(key, json.dumps(["tmux", "-L", "two"]))
        self.assertEqual(named, absolute)
        self.assertNotEqual(named, other)

    def test_spawn_cancellation_reaps_both_daemon_and_attach(self):
        real_popen = subprocess.Popen
        daemon = self.root / "daemon-cli.js"
        daemon.touch()
        directory = clipboard.private_directory(self.root / ("a" * 32))
        sock = directory / "b-1234567890abcdef.sock"
        env = {"PI_PASTE_DIR": str(directory), "PI_PASTE_SOCKET": str(sock), "PI_PASTE_TOKEN": "b" * 64}
        for site in ("daemon", "attach"):
            children = []
            def spawn(*args, **kwargs):
                child = real_popen([sys.executable, "-c", "import time; time.sleep(60)"], close_fds=True)
                children.append(child)
                os.kill(os.getpid(), signal.SIGTERM)
                return child
            try:
                with (self.subTest(site=site), patch.dict(os.environ, env),
                      patch.object(config, "load_ssh_image_paste", return_value=True),
                      patch.object(clipboard, "daemon_path", return_value=daemon),
                      patch.object(clipboard, "validate_remote_directory", return_value=directory),
                      patch.object(clipboard.subprocess, "run", return_value=subprocess.CompletedProcess([], 1)),
                      patch.object(clipboard.subprocess, "Popen", side_effect=spawn)):
                    with self.assertRaises(SystemExit):
                        if site == "daemon":
                            with clipboard.connection(Target("ssh", "s", "h"), ["ssh", "h", self.envelope()]):
                                self.fail("cancelled connection yielded")
                        else:
                            clipboard.attach("s", self.base, "original")
                    self.assertEqual(len(children), 1)
                    self.assertIsNotNone(children[0].returncode, "spawned child was not reaped")
            finally:
                for child in children:
                    if child.poll() is None:
                        child.kill()
                    child.wait()

    def test_deferred_spawn_does_not_block_child_signals(self):
        script = "import json, signal; print(json.dumps([int(s) for s in signal.pthread_sigmask(signal.SIG_BLOCK, [])]))"
        with clipboard._cancellation(), clipboard._defer_cancellation():
            child = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True)
        output, _ = child.communicate(timeout=3)
        self.assertEqual(child.returncode, 0)
        self.assertNotIn(int(signal.SIGTERM), json.loads(output))
        self.assertNotIn(int(signal.SIGINT), json.loads(output))

    def test_server_owner_conflicts_across_clients_and_session_names(self):
        directories = [clipboard.private_directory(self.root / (char * 32)) for char in "abcd"]
        sockets = [directory / "b-1234567890abcdef.sock" for directory in directories]
        for path in sockets:
            server = socket.socket(socket.AF_UNIX)
            server.bind(str(path))
            self.addCleanup(server.close)
        def environment(index):
            return {"PI_PASTE_DIR": str(directories[index]), "PI_PASTE_SOCKET": str(sockets[index]), "PI_PASTE_TOKEN": "e" * 64}
        outer_child = unittest.mock.Mock()
        inner_child = unittest.mock.Mock()
        inner_child.wait.return_value = 0
        plain_child = unittest.mock.Mock()
        plain_child.wait.return_value = 0
        def attached(*args, **kwargs):
            outer_child.wait.side_effect = None
            outer_child.wait.return_value = 0
            original = (directories[0] / "connection.json").read_text()
            for index, session in ((1, "same"), (2, "renamed")):
                with patch.dict(os.environ, environment(index)):
                    self.assertEqual(clipboard.attach(session, self.base, "original"), 0)
                env = clipboard.subprocess.Popen.call_args.kwargs["env"]
                for key in ("PI_PASTE_DIR", "PI_PASTE_TOKEN", "PI_PASTE_SOCKET"):
                    self.assertNotIn(key, env)
                self.assertFalse(sockets[index].exists())
                self.assertFalse((directories[index] / "connection.json").exists())
                self.assertEqual((directories[0] / "connection.json").read_text(), original)
            with patch.dict(os.environ, environment(3)):
                self.assertEqual(clipboard.attach("same", json.dumps(["tmux", "-S", "/scratch/other"]), "original"), 0)
            return 0
        outer_child.wait.side_effect = attached
        with (patch.dict(os.environ, environment(0)),
              patch.object(clipboard, "validate_remote_directory", side_effect=lambda value: Path(value)),
              patch.object(clipboard.subprocess, "run", return_value=subprocess.CompletedProcess([], 1)),
              patch.object(clipboard.subprocess, "Popen", side_effect=[outer_child, plain_child, plain_child, inner_child])):
            self.assertEqual(clipboard.attach("same", self.base, "original"), 0)
        self.assertFalse(sockets[0].exists())

    def test_disabled_and_local_do_nothing(self):
        argv = ["ssh", "host", "command"]
        for target, enabled in ((Target("ssh", "s", "h"), False), (Target("local", "s"), True)):
            with patch.object(config, "load_ssh_image_paste", return_value=enabled), patch.object(subprocess, "Popen") as popen:
                with clipboard.connection(target, argv) as actual:
                    self.assertIs(actual, argv)
                popen.assert_not_called()

    def test_keys_are_stable_and_isolated(self):
        target = Target("ssh", "s", "h")
        key = clipboard.connection_key(target)
        self.assertRegex(key, r"^[a-f0-9]{32}$")
        self.assertEqual(key, clipboard.connection_key(target))
        self.assertNotEqual(key, clipboard.connection_key(Target("ssh", "other", "h")))
        self.assertNotEqual(key, clipboard.connection_key(Target("ssh", "s", "other")))
        with patch.object(config, "config_dir", return_value=self.root / "other"):
            self.assertNotEqual(key, clipboard.connection_key(target))
        self.assertEqual((self.root / "config/paste/client-id").stat().st_mode & 0o777, 0o600)

    def test_client_identity_lock_does_not_block_optional_setup(self):
        target = Target("ssh", "s", "h")
        clipboard.connection_key(target)
        with config.file_lock(self.root / "config/paste/client-id.lock"):
            with self.assertRaises(BlockingIOError):
                clipboard.connection_key(target)

    def test_private_directory_rejects_symlinks_and_wide_modes(self):
        directory = self.root / "private"
        clipboard.private_directory(directory)
        directory.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "private"):
            clipboard.private_directory(directory)
        link = self.root / "link"
        link.symlink_to(directory)
        with self.assertRaises(ValueError):
            clipboard.private_directory(link)

    def test_prepare_rejects_invalid_keys(self):
        for key in ("a" * 64, "A" * 32, "../bad"):
            with self.assertRaises(ValueError):
                clipboard.prepare(key, self.base)

    def test_invalid_envelope_fails_before_spawning(self):
        for command in (
            "attach", "env WRONG=[] attach", "env LETEE_PASTE_TMUX_BASE=[] attach",
            shlex.join(["env", "LETEE_PASTE_TMUX_BASE=[]", "plain", "paste"]),
            shlex.join(["env", 'LETEE_PASTE_TMUX_BASE=["tmux", "-L", "../bad"]', "plain", "paste"]),
            shlex.join(["env", "LETEE_PASTE_TMUX_BASE=" + self.base, "", "paste"]),
            self.envelope() + " ; executable-fallback",
        ):
            with (self.subTest(command=command), patch.object(config, "load_ssh_image_paste", return_value=True),
                  patch.object(clipboard.subprocess, "Popen") as child):
                with self.assertRaises(ValueError):
                    with clipboard.connection(Target("ssh", "s", "h"), ["ssh", "h", command]):
                        self.fail("invalid envelope yielded")
                child.assert_not_called()

    def remote_setup_result(self, command, **kwargs):
        if "-G" in command:
            return subprocess.CompletedProcess(command, 0, "controlpath /scratch/managed-master\n", "")
        return subprocess.CompletedProcess(command, 0, f"/tmp/letee-paste-{os.getuid()}/{'c' * 32}\n", "")

    def test_persistent_connection_reuses_master_and_cancels_exact_forward(self):
        target = Target("ssh", "s", "h")
        command = shlex.join(["env", "LETEE_PASTE_TMUX_BASE=" + self.base, "plain attach", "wrapped attach"])
        argv = list(sessions.ssh_command("-t", "user@h", command, persistent_ssh=True, interactive=True))
        daemon = self.root / "daemon-cli.js"
        daemon.touch()
        process = unittest.mock.Mock()
        process.poll.return_value = None
        def start(command, **kwargs):
            sock = socket.socket(socket.AF_UNIX)
            sock.bind(command[-1])
            self.addCleanup(sock.close)
            self.assertIn("PI_PASTE_TOKEN", kwargs["env"])
            return process
        key = "a" * 32
        trace = self.root / "trace.jsonl"
        logger = clipboard.diagnostics.Diagnostics(trace)
        self.addCleanup(logger.close)
        with (patch.object(clipboard.diagnostics, "get_diagnostics", return_value=logger),
              patch.object(config, "load_ssh_image_paste", return_value=True),
              patch.object(config, "load_persistent_ssh", return_value=True),
              patch.object(clipboard, "daemon_path", return_value=daemon),
              patch.object(clipboard, "connection_key", return_value=key),
              patch.object(clipboard.subprocess, "Popen", side_effect=start),
              patch.object(clipboard.subprocess, "run", side_effect=self.remote_setup_result) as run):
            with clipboard.connection(target, argv) as actual:
                self.assertEqual(actual[:-1], argv[:-1])
                self.assertIn("ControlPath=~/.ssh/letee-%C", actual)
                self.assertNotIn("ControlPath=none", actual)
                self.assertNotIn("-R", actual)
                self.assertEqual(actual[-2], "user@h")
                self.assertIn("PI_PASTE_DIR=", actual[-1])
                self.assertIn("paste-bridge", actual[-1])
                self.assertIn("wrapped attach", actual[-1])
                self.assertIn("BatchMode=yes", run.call_args_list[0].args[0])
                self.assertEqual(len(run.call_args_list), 3)
                forward = run.call_args.args[0]
                self.assertEqual(forward[:7], ["ssh", "-F", "/dev/null", "-S", "/scratch/managed-master", "-O", "forward"])
                self.assertEqual(forward[-1], "user@h")
                specification = forward[forward.index("-R") + 1]
                remote, local = specification.split(":")
                self.assertIn(f"PI_PASTE_SOCKET={remote}", actual[-1])
                self.assertTrue(Path(local).is_socket())
                token = shlex.split(actual[-1])[2].removeprefix("PI_PASTE_TOKEN=")
                logger.flush()
                records = [json.loads(line) for line in trace.read_text().splitlines()]
                completed = [record for record in records if record["event"] == "operation_end"]
                self.assertEqual([record["name"] for record in completed], [
                    "clipboard.daemon", "clipboard.identity", "clipboard.remote_prepare", "clipboard.daemon_wait",
                    "clipboard.control_path", "clipboard.forward", "clipboard.setup",
                ])
                self.assertTrue(all(record["duration_ms"] >= 0 for record in completed))
                self.assertTrue(all(record["outcome"] == "completed" for record in completed))
            logger.flush()
            contents = trace.read_text()
            self.assertNotIn(token, contents)
            self.assertNotIn("wrapped attach", contents)
            self.assertNotIn("plain attach", contents)
            records = [json.loads(line) for line in contents.splitlines()]
            self.assertEqual(records[-1]["name"], "clipboard.forward_cancel")
            cancel = run.call_args.args[0]
            self.assertEqual(cancel, [*forward[:6], "cancel", *forward[7:]])
            self.assertEqual(run.call_count, 4)
            for call in run.call_args_list:
                self.assertGreater(call.kwargs["timeout"], 0)
            self.assertFalse(Path(local).exists())
            process.terminate.assert_called_once()
            process.wait.assert_called()

    def test_warm_revoke_reaps_before_late_setup_and_cancels_exact_forward(self):
        import threading
        daemon = self.root / 'daemon-cli.js'
        daemon.touch()
        for phase in ('prepare', 'forward', 'publish', 'ready'):
            with self.subTest(phase=phase):
                reached, proceed = threading.Event(), threading.Event()
                child = unittest.mock.Mock()
                child.poll.return_value = None
                calls = []

                def spawn(command, **kwargs):
                    with socket.socket(socket.AF_UNIX) as sock:
                        sock.bind(command[-1])
                    return child

                def pause(op):
                    if op == phase:
                        reached.set()
                        proceed.wait(3)

                def request(launch, op, **fields):
                    calls.append((launch, op))
                    pause(op)
                    return {'ok': True, 'directory': '/tmp/letee-paste-123/' + 'c' * 32}

                def run(command, **kwargs):
                    pause(command[6])

                def log(event, **kwargs):
                    if event == 'attachment_paste_ready':
                        pause('ready')

                with (patch.object(clipboard, 'daemon_path', return_value=daemon),
                      patch.object(clipboard.subprocess, 'Popen', side_effect=spawn),
                      patch.object(clipboard.subprocess, 'run', side_effect=run) as ssh,
                      patch.object(clipboard.diagnostics, 'log', side_effect=log)):
                    bridge = clipboard.Activation(request, 'a', 'host', '/fake/master')
                    bridge.start()
                    try:
                        self.assertTrue(reached.wait(3))
                        bridge.revoke()
                        child.kill.assert_called_once()
                        child.wait.assert_called_once()
                    finally:
                        proceed.set()
                        bridge.join(3)
                    self.assertFalse(bridge.is_alive())
                    self.assertEqual(calls[-1], ('a', 'release'))
                    if phase in ('prepare', 'forward'):
                        self.assertNotIn(('a', 'publish'), calls)
                    if phase == 'prepare':
                        ssh.assert_not_called()
                    else:
                        forward, cancel = [call.args[0] for call in ssh.call_args_list]
                        self.assertEqual(cancel, [*forward[:6], 'cancel', *forward[7:]])

    def test_nonpersistent_connection_keeps_dedicated_forward(self):
        daemon = self.root / "daemon-cli.js"
        daemon.touch()
        child = unittest.mock.Mock()
        child.poll.return_value = None
        def start(command, **kwargs):
            sock = socket.socket(socket.AF_UNIX)
            sock.bind(command[-1])
            self.addCleanup(sock.close)
            return child
        argv = ["ssh", "-t", "user@h", self.envelope()]
        with (patch.object(config, "load_ssh_image_paste", return_value=True),
              patch.object(config, "load_persistent_ssh", return_value=False),
              patch.object(clipboard, "daemon_path", return_value=daemon),
              patch.object(clipboard.subprocess, "Popen", side_effect=start),
              patch.object(clipboard.subprocess, "run", side_effect=self.remote_setup_result) as run):
            with clipboard.connection(Target("ssh", "s", "user@h"), argv) as actual:
                self.assertEqual(actual[1:7], ["-o", "ControlMaster=no", "-o", "ControlPath=none", "-o", "ControlPersist=no"])
                self.assertNotIn("ExitOnForwardFailure=yes", actual)
                self.assertIn("-R", actual)
                self.assertEqual(actual[-3:-1], argv[-3:-1])
                self.assertIn("paste attach", actual[-1])
            run.assert_called_once()
            self.assertNotIn("ControlPath=~/.ssh/letee-%C", run.call_args.args[0])
            child.terminate.assert_called_once()
            child.wait.assert_called_once()

    def test_connection_pauses_daemon_while_detached(self):
        daemon = self.root / "daemon-cli.js"
        daemon.touch()
        first, second = unittest.mock.Mock(), unittest.mock.Mock()
        first.poll.return_value = second.poll.return_value = None
        children = iter([first, second])
        starts = []
        def start(daemon, local_socket, token):
            starts.append((local_socket, token))
            if len(starts) == 1:
                sock = socket.socket(socket.AF_UNIX)
                sock.bind(str(local_socket))
                self.addCleanup(sock.close)
            return next(children)
        states = iter([False, True])
        resumed = threading.Event()
        def attached():
            state = next(states, None)
            if state is None:
                resumed.set()
                return True
            return state
        argv = ["ssh", "-t", "user@h", self.envelope()]
        with (patch.object(config, "load_ssh_image_paste", return_value=True),
              patch.object(config, "load_persistent_ssh", return_value=False),
              patch.object(clipboard, "daemon_path", return_value=daemon),
              patch.object(clipboard, "ATTACHED_POLL", 0.001),
              patch.object(clipboard, "attached", side_effect=attached),
              patch.object(clipboard, "_daemon", side_effect=start),
              patch.object(clipboard, "_stop") as stop,
              patch.object(clipboard.subprocess, "run", side_effect=self.remote_setup_result)):
            with clipboard.connection(Target("ssh", "s", "user@h"), argv):
                self.assertTrue(resumed.wait(5))
                stop.assert_called_once_with(first)
                self.assertEqual(starts[1], starts[0])
            self.assertEqual(stop.call_args_list[-1], unittest.mock.call(second))

    def test_forward_setup_failure_releases_before_plain_fallback(self):
        daemon = self.root / "daemon-cli.js"
        daemon.touch()
        for failure in (subprocess.CalledProcessError(255, "secret"),
                        subprocess.TimeoutExpired("secret", 5), OSError("secret")):
            child = unittest.mock.Mock()
            child.poll.return_value = None
            def start(command, **kwargs):
                sock = socket.socket(socket.AF_UNIX)
                sock.bind(command[-1])
                self.addCleanup(sock.close)
                return child
            def run(command, **kwargs):
                if "forward" in command:
                    raise failure
                return self.remote_setup_result(command, **kwargs)
            with (self.subTest(failure=type(failure).__name__),
                  patch.object(config, "load_ssh_image_paste", return_value=True),
                  patch.object(config, "load_persistent_ssh", return_value=True),
                  patch.object(clipboard, "daemon_path", return_value=daemon),
                  patch.object(clipboard.subprocess, "Popen", side_effect=start),
                  patch.object(clipboard.subprocess, "run", side_effect=run) as execute,
                  patch.object(clipboard.diagnostics, "log") as log):
                argv = ["ssh", "h", self.envelope()]
                with clipboard.connection(Target("ssh", "s", "h"), argv) as actual:
                    self.assertEqual(actual, ["ssh", "h", "attach"])
                    self.assertEqual(execute.call_count, 4)
                    forward, cancel = [call.args[0] for call in execute.call_args_list[-2:]]
                    self.assertEqual(cancel, [*forward[:6], "cancel", *forward[7:]])
                    child.terminate.assert_called_once()
                    child.wait.assert_called_once()
                self.assertEqual(execute.call_count, 4)
                self.assertNotIn("secret", str(log.call_args_list))
                fallback = [call for call in log.call_args_list if call.args[0] == "clipboard_fallback"]
                self.assertEqual(fallback[0].kwargs["stage"], "forwarding")

    def test_signal_during_forward_acquisition_or_cleanup_releases_resources(self):
        daemon = self.root / "daemon-cli.js"
        daemon.touch()
        for operation in ("forward", "cancel"):
            child = unittest.mock.Mock()
            child.poll.return_value = None
            def start(command, **kwargs):
                sock = socket.socket(socket.AF_UNIX)
                sock.bind(command[-1])
                self.addCleanup(sock.close)
                return child
            def run(command, **kwargs):
                if operation in command:
                    os.kill(os.getpid(), signal.SIGTERM)
                return self.remote_setup_result(command, **kwargs)
            with (self.subTest(operation=operation),
                  patch.object(config, "load_ssh_image_paste", return_value=True),
                  patch.object(config, "load_persistent_ssh", return_value=True),
                  patch.object(clipboard, "daemon_path", return_value=daemon),
                  patch.object(clipboard.subprocess, "Popen", side_effect=start),
                  patch.object(clipboard.subprocess, "run", side_effect=run) as execute,
                  patch.object(clipboard.diagnostics, "log") as log):
                yields = 0
                with self.assertRaises(SystemExit) as caught:
                    with clipboard.connection(Target("ssh", "s", "h"), ["ssh", "h", self.envelope()]):
                        yields += 1
                self.assertEqual(caught.exception.code, 143)
                self.assertEqual(yields, int(operation == "cancel"))
                self.assertEqual(execute.call_count, 4)
                self.assertEqual(execute.call_args.args[0][5:7], ["-O", "cancel"])
                self.assertFalse(any(call.args[0] == "clipboard_fallback" for call in log.call_args_list))
                child.terminate.assert_called_once()
                child.wait.assert_called_once()

    def test_cancel_failure_is_bounded_and_redacted(self):
        for failure in (subprocess.CalledProcessError(255, "secret"),
                        subprocess.TimeoutExpired("secret", 1), OSError("secret")):
            with (self.subTest(failure=type(failure).__name__),
                  patch.object(clipboard.subprocess, "run", side_effect=failure) as run,
                  patch.object(clipboard.diagnostics, "log") as log):
                clipboard._cancel_forward(["ssh", "secret"])
                run.assert_called_once()
                self.assertEqual(run.call_args.kwargs["timeout"], clipboard.STOP_TIMEOUT)
                log.assert_called_once_with("clipboard_forward_cleanup_failed")

    def test_missing_daemon_falls_back_before_ssh(self):
        with (patch.object(config, "load_ssh_image_paste", return_value=True),
              patch.object(clipboard, "daemon_path", return_value=self.root / "missing"),
              patch.object(clipboard.subprocess, "run") as run):
            with clipboard.connection(Target("ssh", "s", "h"), ["ssh", "h", self.envelope()]) as actual:
                self.assertEqual(actual, ["ssh", "h", "attach"])
            run.assert_not_called()

    def test_remote_preparation_runs_while_daemon_socket_is_not_ready(self):
        daemon = self.root / "daemon-cli.js"
        daemon.touch()
        child = unittest.mock.Mock()
        child.poll.return_value = None
        sockets = []
        def start(command, **kwargs):
            sockets.append(Path(command[-1]))
            return child
        def prepare(command, **kwargs):
            self.assertFalse(sockets[0].exists(), "daemon unexpectedly ready before preparation")
            sock = socket.socket(socket.AF_UNIX)
            sock.bind(str(sockets[0]))
            self.addCleanup(sock.close)
            return self.remote_setup_result(command, **kwargs)
        with (patch.object(config, "load_ssh_image_paste", return_value=True),
              patch.object(config, "load_persistent_ssh", return_value=False),
              patch.object(clipboard, "daemon_path", return_value=daemon),
              patch.object(clipboard.subprocess, "Popen", side_effect=start),
              patch.object(clipboard.subprocess, "run", side_effect=prepare) as run):
            with clipboard.connection(Target("ssh", "s", "h"), ["ssh", "h", self.envelope()]) as actual:
                self.assertIn("-R", actual)
            run.assert_called_once()
            child.terminate.assert_called_once()
            child.wait.assert_called_once()

    def test_cancellation_during_prepare_reaps_starting_daemon(self):
        daemon = self.root / "daemon-cli.js"
        daemon.touch()
        real_popen = subprocess.Popen
        children = []
        def start(command, **kwargs):
            child = real_popen([sys.executable, "-c", "import time; time.sleep(60)"],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            children.append(child)
            return child
        def prepare(*args, **kwargs):
            os.kill(os.getpid(), signal.SIGTERM)
            self.fail("cancellation did not propagate")
        try:
            with (patch.object(config, "load_ssh_image_paste", return_value=True),
                  patch.object(clipboard, "daemon_path", return_value=daemon),
                  patch.object(clipboard.subprocess, "Popen", side_effect=start),
                  patch.object(clipboard.subprocess, "run", side_effect=prepare),
                  patch.object(clipboard.diagnostics, "log") as log):
                with self.assertRaises(SystemExit):
                    with clipboard.connection(Target("ssh", "s", "h"), ["ssh", "h", self.envelope()]):
                        self.fail("cancelled preparation yielded")
                self.assertEqual(len(children), 1)
                self.assertIsNotNone(children[0].returncode)
                self.assertFalse(any(call.args[0] == "clipboard_fallback" for call in log.call_args_list))
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                child.wait()

    def test_daemon_readiness_timeout_is_bounded_and_reaps(self):
        daemon = self.root / "daemon-cli.js"
        daemon.touch()
        child = unittest.mock.Mock()
        child.poll.return_value = None
        with (patch.object(config, "load_ssh_image_paste", return_value=True),
              patch.object(clipboard, "daemon_path", return_value=daemon),
              patch.object(clipboard.subprocess, "Popen", return_value=child),
              patch.object(clipboard.time, "monotonic", side_effect=[0, clipboard.SETUP_TIMEOUT + 1]),
              patch.object(clipboard.subprocess, "run", side_effect=self.remote_setup_result) as run):
            with clipboard.connection(Target("ssh", "s", "h"), ["ssh", "h", self.envelope()]) as actual:
                self.assertEqual(actual, ["ssh", "h", "attach"])
                child.wait.assert_called_once_with(timeout=clipboard.STOP_TIMEOUT)
            child.terminate.assert_called_once()
            child.wait.assert_called_once_with(timeout=clipboard.STOP_TIMEOUT)
            run.assert_called_once()

    def test_remote_setup_failures_fall_back_and_redact_diagnostics(self):
        daemon = self.root / "daemon-cli.js"
        daemon.touch()
        target = Target("ssh", "s", "h")
        plain = "'/custom tmux' -S '/private socket' attach-session -t '=quoted name'"
        argv = ["ssh", "-o", "ControlMaster=auto", "-t", "h",
                shlex.join(["env", "LETEE_PASTE_TMUX_BASE=" + self.base, plain, "paste attach"])]
        for result, reason in (
            (subprocess.CompletedProcess([], 1, "secret remote error", "secret"), "prepare_failed"),
            (subprocess.CompletedProcess([], 0, "/untrusted/secret\n", ""), "invalid_directory"),
            (subprocess.TimeoutExpired("secret command", 5, output="secret"), "timeout"),
            (OSError("secret command"), "setup_failed"),
        ):
            child = unittest.mock.Mock()
            child.poll.return_value = None
            def start(command, **kwargs):
                sock = socket.socket(socket.AF_UNIX)
                sock.bind(command[-1])
                self.addCleanup(sock.close)
                return child
            with (self.subTest(reason=reason),
                  patch.object(config, "load_ssh_image_paste", return_value=True),
                  patch.object(clipboard, "daemon_path", return_value=daemon),
                  patch.object(clipboard.subprocess, "Popen", side_effect=start),
                  patch.object(clipboard.subprocess, "run", side_effect=[result]) as prepare,
                  patch.object(clipboard.diagnostics, "log") as log):
                with clipboard.connection(target, argv) as actual:
                    self.assertEqual(actual, [*argv[:-1], plain])
                    child.terminate.assert_called_once()
                    child.wait.assert_called_once_with(timeout=clipboard.STOP_TIMEOUT)
                self.assertEqual(prepare.call_count, 1)
                fallback_logs = [call for call in log.call_args_list if call.args[0] == "clipboard_fallback"]
                self.assertEqual(fallback_logs, [unittest.mock.call(
                    "clipboard_fallback", target=target.format(), stage="remote_prepare", reason=reason)])
                self.assertNotIn("secret", str(log.call_args_list))

    def test_attachment_body_failure_or_cancellation_never_falls_back(self):
        daemon = self.root / "daemon-cli.js"
        daemon.touch()
        for failure in (ValueError("secret"), subprocess.TimeoutExpired("secret", 1), SystemExit(143)):
            child = unittest.mock.Mock()
            child.poll.return_value = None
            def start(command, **kwargs):
                sock = socket.socket(socket.AF_UNIX)
                sock.bind(command[-1])
                self.addCleanup(sock.close)
                return child
            with (self.subTest(failure=type(failure).__name__),
                  patch.object(config, "load_ssh_image_paste", return_value=True),
                  patch.object(clipboard, "daemon_path", return_value=daemon),
                  patch.object(clipboard.subprocess, "Popen", side_effect=start),
                  patch.object(config, "load_persistent_ssh", return_value=True),
                  patch.object(clipboard.subprocess, "run", side_effect=self.remote_setup_result) as prepare,
                  patch.object(clipboard.diagnostics, "log") as log):
                yields = 0
                with self.assertRaises(type(failure)):
                    with clipboard.connection(Target("ssh", "s", "h"), ["ssh", "h", self.envelope()]):
                        yields += 1
                        raise failure
                self.assertEqual(yields, 1)
                self.assertEqual(prepare.call_count, 4)
                self.assertEqual(prepare.call_args.args[0][5:7], ["-O", "cancel"])
                self.assertFalse(any(call.args[0] == "clipboard_fallback" for call in log.call_args_list))
                child.terminate.assert_called_once()
                child.wait.assert_called_once()

    def test_terminate_escalates_to_kill_and_reaps(self):
        child = unittest.mock.Mock()
        child.poll.return_value = None
        child.wait.side_effect = [subprocess.TimeoutExpired("redacted", 1), 0]
        clipboard._stop(child)
        child.terminate.assert_called_once()
        child.kill.assert_called_once()
        self.assertEqual(child.wait.call_count, 2)

    def test_attachment_failure_does_not_print_secret_arguments(self):
        from letee import attachment
        import contextlib
        import io
        output = io.StringIO()
        with (patch.object(attachment.sys, "argv", ["attachment", "ssh:h:s", "--", "ssh", "h", "secret"]),
              patch.object(clipboard, "connection", side_effect=subprocess.TimeoutExpired("secret", 1)),
              contextlib.redirect_stderr(output)):
            self.assertEqual(attachment.main(), 1)
        self.assertNotIn("secret", output.getvalue())
        self.assertIn("image paste transport failed", output.getvalue())

    def test_cleanup_only_removes_own_metadata_and_socket(self):
        own = self.root / "b-1234567890abcdef.sock"
        own.touch()
        metadata = self.root / "connection.json"
        metadata.write_text(json.dumps({"socketPath": "replacement", "token": "new"}))
        clipboard.cleanup(self.root, own, "old")
        self.assertTrue(metadata.exists())
        self.assertFalse(own.exists())

    def test_metadata_requires_private_owned_file_and_valid_token(self):
        path = self.root / "connection.json"
        path.write_text(json.dumps({"socketPath": "socket", "token": "a" * 64}))
        path.chmod(0o644)
        with self.assertRaises(ValueError):
            clipboard._metadata(path)
        path.chmod(0o600)
        self.assertEqual(clipboard._metadata(path)["token"], "a" * 64)
        path.write_text('{"token": 42}')
        with self.assertRaises(ValueError):
            clipboard._metadata(path)
        path.unlink()
        path.symlink_to(self.root / "missing")
        with self.assertRaises(OSError):
            clipboard._metadata(path)

    def test_cli_contract_dispatches_before_server_configuration(self):
        from letee import __main__ as cli
        with (patch.object(clipboard, "attach", return_value=7) as attach,
              patch.object(cli, "_configure_server") as configure):
            self.assertEqual(cli.main(["paste-bridge", "attach", "s", '["tmux", "-S", "/scratch/socket"]', "original"]), 7)
            attach.assert_called_once_with("s", '["tmux", "-S", "/scratch/socket"]', "original")
            configure.assert_not_called()
        with patch.object(clipboard, "prepare", return_value=self.root) as prepare:
            import contextlib
            import io
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["paste-bridge", "prepare", "a" * 32, self.base]), 0)
            prepare.assert_called_once_with("a" * 32, self.base)

    def test_unsafe_owner_lock_rejected_before_publication(self):
        directory = clipboard.private_directory(self.root / ("a" * 32))
        base = clipboard.tmux_base(self.base)
        import hashlib
        owner = hashlib.sha256(str(clipboard.server_socket(base)).encode()).hexdigest()[:32]
        lock = self.root / f"owner-{owner}.lock"
        lock.touch(mode=0o644)
        sock = directory / "b-1234567890abcdef.sock"
        server = socket.socket(socket.AF_UNIX)
        self.addCleanup(server.close)
        server.bind(str(sock))
        env = {"PI_PASTE_DIR": str(directory), "PI_PASTE_SOCKET": str(sock), "PI_PASTE_TOKEN": "b" * 64}
        with (patch.dict(os.environ, env), patch.object(clipboard, "validate_remote_directory", return_value=directory),
              patch.object(clipboard.subprocess, "run") as run):
            with self.assertRaisesRegex(ValueError, "owner lock"):
                clipboard.attach("s", self.base, "original")
            run.assert_not_called()
        self.assertFalse(sock.exists())
        self.assertFalse((directory / "connection.json").exists())

    def test_attach_uses_explicit_tmux_and_runs_plain_on_lock_conflict(self):
        directory = self.root / ("a" * 32)
        clipboard.private_directory(directory)
        sock = directory / "b-1234567890abcdef.sock"
        server = socket.socket(socket.AF_UNIX)
        self.addCleanup(server.close)
        server.bind(str(sock))
        env = {"PI_PASTE_DIR": str(directory), "PI_PASTE_SOCKET": str(sock), "PI_PASTE_TOKEN": "b" * 64}
        base = ["/explicit/tmux", "-S", "/scratch/sock"]
        def run(argv, **kwargs):
            original = (directory / "connection.json").read_text()
            self.assertEqual(json.loads(original)["socketPath"], str(sock))
            calls = execute.call_count
            self.assertEqual(clipboard.attach("s", json.dumps(base), "original"), 0)
            self.assertEqual(execute.call_count, calls)
            for key in ("PI_PASTE_DIR", "PI_PASTE_TOKEN", "PI_PASTE_SOCKET"):
                self.assertNotIn(key, child.call_args.kwargs["env"])
            self.assertEqual((directory / "connection.json").read_text(), original)
            return subprocess.CompletedProcess(argv, 0)
        with (patch.dict(os.environ, env), patch.object(clipboard, "validate_remote_directory", return_value=directory),
              patch.object(clipboard.subprocess, "run", side_effect=run) as execute,
              patch.object(clipboard.subprocess, "Popen") as child):
            child.return_value.wait.return_value = 0
            self.assertEqual(clipboard.attach("s", json.dumps(base), "original"), 0)
        self.assertEqual(child.call_args.kwargs["env"]["PI_PASTE_DIR"], str(directory))
        self.assertNotIn("PI_PASTE_TOKEN", child.call_args.kwargs["env"])
        self.assertNotIn("PI_PASTE_SOCKET", child.call_args.kwargs["env"])
        self.assertEqual(execute.call_args_list[0].args[0], [*base, "has-session", "-t", "=s"])
        self.assertEqual(execute.call_args_list[1].args[0], [*base, "set-environment", "-t", "=s", "PI_PASTE_DIR", str(directory)])
        self.assertFalse((directory / "connection.json").exists())

    def test_attach_without_forwarded_socket_runs_plain(self):
        directory = clipboard.private_directory(self.root / ("a" * 32))
        sock = directory / "b-1234567890abcdef.sock"
        env = {"PI_PASTE_DIR": str(directory), "PI_PASTE_SOCKET": str(sock), "PI_PASTE_TOKEN": "b" * 64}
        with (patch.dict(os.environ, env), patch.object(clipboard, "validate_remote_directory", return_value=directory),
              patch.object(clipboard.subprocess, "run") as run,
              patch.object(clipboard.subprocess, "Popen") as child):
            child.return_value.wait.return_value = 0
            self.assertEqual(clipboard.attach("s", self.base, "original"), 0)
        run.assert_not_called()
        for key in ("PI_PASTE_DIR", "PI_PASTE_TOKEN", "PI_PASTE_SOCKET"):
            self.assertNotIn(key, child.call_args.kwargs["env"])
        self.assertFalse((directory / "connection.json").exists())


if __name__ == "__main__":
    unittest.main()
