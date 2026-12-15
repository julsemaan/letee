"""Exercise the relay with real PTYs, never host tmux or SSH."""
import errno
import io
import json
import os
import pty
import select
import shlex
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
import termios
import time
import unittest
from unittest.mock import patch

from letee import attachment, clipboard
from letee.names import Target


class AttachmentTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config_dir = directory.name
        (Path(self.config_dir) / "config.toml").write_text("ssh_image_paste = false\n")

    def start(self, script, *, ascii_mode=False, runner_script=None, initial_input=b"", debug_log=""):
        master, slave = pty.openpty()
        termios.tcsetwinsize(slave, (31, 97))
        original = termios.tcgetattr(slave)
        if initial_input:
            os.write(master, initial_input)
            self.assertTrue(select.select([slave], [], [], 5)[0], "input was not queued")
        command, path = attachment.command(Target('ssh', 'work', 'dev'), shlex.join([sys.executable, '-c', script]))
        self.addCleanup(path.unlink, missing_ok=True)
        process = subprocess.Popen(
            [sys.executable, "-c", runner_script] if runner_script else shlex.split(command),
            stdin=slave, stdout=slave, stderr=slave,
            env={**os.environ, "LETEE_ASCII": "1" if ascii_mode else "0", "LETEE_CONFIG_DIR": self.config_dir,
                 "LETEE_DEBUG_LOG": str(debug_log)},
        )
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        def cleanup():
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=5)
        self.addCleanup(cleanup)
        return process, master, slave, original

    def read_until(self, master, expected, timeout=5):
        data = b""
        deadline = time.monotonic() + timeout
        while expected not in data and time.monotonic() < deadline:
            if select.select([master], [], [], max(0, deadline - time.monotonic()))[0]:
                try:
                    chunk = os.read(master, 65536)
                except OSError as error:
                    if error.errno == errno.EIO:
                        break
                    raise
                if not chunk:
                    break
                data += chunk
        self.assertIn(expected, data)
        return data

    def test_private_argv_file_keeps_large_commands_short_and_round_trips(self):
        target = Target('ssh', 'work', 'dev')
        argv = ['ssh', '-t', 'dev', 'payload' * 5000, "quotes'\"", 'line\nbreak', 'space here', '$(false); & |', '']
        directory = Path(self.config_dir) / "space ' $;"
        directory.mkdir()
        with patch.object(attachment.tempfile, 'tempdir', str(directory)):
            command, path = attachment.command(target, shlex.join(argv))
        self.addCleanup(path.unlink, missing_ok=True)
        self.assertLess(len(command.encode()), 1024)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(path.read_text()), argv)
        self.assertEqual(shlex.split(command), [sys.executable, '-m', 'letee.attachment', target.format(), '--argv-file', str(path)])
        for warm in (False, True):
            if warm:
                command, path = attachment.command(target, shlex.join(argv))
                self.addCleanup(path.unlink, missing_ok=True)
            def relay(actual_target, actual_argv):
                self.assertFalse(path.exists())
                self.assertEqual(actual_argv, argv)
                return 7
            with (self.subTest(warm=warm),
                  patch.dict(os.environ, LETEE_MASTER='/master' if warm else '', LETEE_ATTACHMENT_ID='f' * 32),
                  patch.object(attachment.sys, 'argv', shlex.split(command)[2:]),
                  patch('letee.sessions.warm_argv', side_effect=lambda target, args, identity: args) as warm_argv,
                  patch.object(clipboard.config, 'load_ssh_image_paste', return_value=False),
                  patch.object(clipboard, 'connection', wraps=clipboard.connection) as connection,
                  patch.object(attachment, 'run', side_effect=relay)):
                self.assertEqual(attachment.main(), 7)
                if warm:
                    warm_argv.assert_called_once_with(target, argv, 'f' * 32)
                    connection.assert_not_called()
                else:
                    connection.assert_called_once_with(target, argv)

    def test_argv_file_is_removed_when_staging_or_decoding_fails(self):
        target = Target('ssh', 'work', 'dev')
        with (patch.object(attachment.tempfile, 'tempdir', self.config_dir),
              patch.object(attachment.json, 'dump', side_effect=OSError('SECRET payload')),
              self.assertRaises(OSError)):
            attachment.command(target, 'ssh dev private')
        self.assertEqual(list(Path(self.config_dir).glob('letee-attachment-*')), [])
        for contents in ('SECRET invalid json', '{"secret": "SECRET"}', '[1]'):
            path = Path(self.config_dir) / 'argv.json'
            path.write_text(contents)
            with (self.subTest(contents=contents),
                  patch.object(attachment.sys, 'argv', ['attachment', target.format(), '--argv-file', str(path)]),
                  patch.object(attachment.sys, 'stderr', new_callable=io.StringIO) as stderr,
                  patch.object(attachment, 'run') as run):
                self.assertEqual(attachment.main(), 1)
                self.assertFalse(path.exists())
                self.assertNotIn('SECRET', stderr.getvalue())
                run.assert_not_called()

    def test_optional_setup_fallback_runs_attachment_once_and_preserves_exit(self):
        import json
        import shlex
        envelope = shlex.join(["env", "LETEE_PASTE_TMUX_BASE=" + json.dumps(["tmux", "-L", "letee.inner"]),
                               "ordinary attachment", "paste attachment"])
        target = Target("ssh", "work", "dev")
        for outcome in (0, 1, SystemExit(143)):
            with (self.subTest(outcome=outcome),
                  patch.object(attachment.sys, "argv", ["attachment", target.format(), "--", "ssh", "dev", envelope]),
                  patch.object(clipboard.config, "load_ssh_image_paste", return_value=True),
                  patch.object(clipboard, "daemon_path", return_value=Path(self.config_dir) / "missing"),
                  patch.object(attachment, "run", side_effect=[outcome]) as run):
                if isinstance(outcome, SystemExit):
                    with self.assertRaises(SystemExit) as cancelled:
                        attachment.main()
                    self.assertEqual(cancelled.exception.code, 143)
                else:
                    self.assertEqual(attachment.main(), outcome)
                run.assert_called_once_with(target, ["ssh", "dev", "ordinary attachment"])

    def test_fast_output_has_no_waiting_flash_and_preserves_exit(self):
        process, master, slave, original = self.start("print('connected', flush=True); raise SystemExit(7)")
        data = self.read_until(master, b"connected")
        self.assertNotIn(b"Preparing", data)
        self.assertEqual(process.wait(timeout=5), 7)
        self.assertEqual(termios.tcgetattr(slave), original)

    def test_first_output_timing_is_recorded_once_without_terminal_contents(self):
        trace = Path(self.config_dir) / "trace.jsonl"
        process, master, _, _ = self.start(
            "import time; print('SECRET output', flush=True); time.sleep(.1); print('done', flush=True)",
            debug_log=trace,
        )
        self.read_until(master, b"done")
        self.assertEqual(process.wait(timeout=5), 0)
        contents = trace.read_text()
        records = [json.loads(line) for line in contents.splitlines()]
        events = [record for record in records if record["event"].startswith("attachment_")]
        self.assertEqual([record["event"] for record in events], [
            "attachment_start", "attachment_relay_start", "attachment_first_output", "attachment_child_exit",
        ])
        self.assertEqual(events[-1]["returncode"], 0)
        self.assertGreater(events[-1]["child_pid"], 0)
        self.assertEqual([record["monotonic_ns"] for record in events],
                         sorted(record["monotonic_ns"] for record in events))
        self.assertEqual(len({record["run_id"] for record in events}), 1)
        self.assertTrue(all(record["target"] == "ssh:dev:work" for record in events))
        self.assertNotIn("SECRET", contents)

    def test_clean_detach_and_installer_failure_preserve_exit_status(self):
        for status in (0, 23):
            with self.subTest(status=status):
                process, _, slave, original = self.start(f"raise SystemExit({status})")
                self.assertEqual(process.wait(timeout=5), status)
                self.assertEqual(termios.tcgetattr(slave), original)

    def test_waiting_animation_clears_before_auth_prompt_and_never_resumes(self):
        process, master, slave, original = self.start(
            "import time; time.sleep(.4); print('Password: ', end='', flush=True); "
            "answer=input(); time.sleep(.2); print('answer='+answer, flush=True)",
            ascii_mode=True,
        )
        data = self.read_until(master, b"Password: ")
        self.assertIn(b"+-- Switching session --+", data)
        self.assertIn(b"work", data)
        self.assertIn(b"dev", data)
        self.assertGreaterEqual(data.count(b"Preparing"), 2)
        self.assertTrue(data.endswith(b"\x1b[H\x1b[2JPassword: "))
        os.write(master, b"secret\n")
        tail = self.read_until(master, b"answer=secret")
        self.assertNotIn(b"Preparing", tail)
        self.assertEqual(process.wait(timeout=5), 0)
        self.assertEqual(termios.tcgetattr(slave), original)

    def test_input_queued_before_startup_reaches_child(self):
        process, master, slave, original = self.start(
            "print('answer='+input(), flush=True)",
            initial_input=b"typed-ahead\n",
        )
        self.read_until(master, b"answer=typed-ahead")
        self.assertEqual(process.wait(timeout=5), 0)
        self.assertEqual(termios.tcgetattr(slave), original)

    def test_initial_size_and_resize_reach_child(self):
        script = (
            "import signal, termios, time; "
            "report=lambda *_: print('size='+str(termios.tcgetwinsize(0)), flush=True); "
            "signal.signal(signal.SIGWINCH, report); report(); time.sleep(10)"
        )
        process, master, slave, original = self.start(script)
        self.read_until(master, b"size=(31, 97)")
        termios.tcsetwinsize(slave, (42, 109))
        process.send_signal(signal.SIGWINCH)
        self.read_until(master, b"size=(42, 109)")
        process.send_signal(signal.SIGHUP)
        self.assertEqual(process.wait(timeout=5), 128 + signal.SIGHUP)
        self.assertEqual(termios.tcgetattr(slave), original)

    def test_cancellation_reaps_child_even_when_it_ignores_hangup(self):
        process, master, slave, original = self.start(
            "import os, signal, time; signal.signal(signal.SIGHUP, signal.SIG_IGN); "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "print('pid='+str(os.getpid())+'!', flush=True); time.sleep(60)"
        )
        data = self.read_until(master, b"!")
        pid = int(data.split(b"pid=")[1].split(b"!")[0])
        process.terminate()
        self.assertEqual(process.wait(timeout=5), 128 + signal.SIGTERM)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        self.assertEqual(termios.tcgetattr(slave), original)

    def test_switching_away_while_waiting_clears_spinner_and_reaps_child(self):
        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / "pid"
            process, master, slave, original = self.start(
                "import os, time; "
                f"open({str(pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(60)"
            )
            self.read_until(master, b"Preparing")
            child = int(pid_file.read_text())
            process.send_signal(signal.SIGHUP)
            self.read_until(master, b"\x1b[H\x1b[2J")
            self.assertEqual(process.wait(timeout=5), 128 + signal.SIGHUP)
            with self.assertRaises(ProcessLookupError):
                os.kill(child, 0)
            self.assertEqual(termios.tcgetattr(slave), original)

    def test_cancellation_during_fork_waits_until_child_pid_is_registered(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "unregistered-child"
            runner = f"""
import os, pty, signal, time
from pathlib import Path
from letee import attachment
from letee.names import Target
original = pty.fork
def fork():
    pid, master = original()
    if pid:
        try:
            os.kill(os.getpid(), signal.SIGTERM)
        except SystemExit:
            # Reproduce the race without leaving the orphan behind on failure.
            Path({str(marker)!r}).touch()
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
            raise
        return pid, master
    time.sleep(60)
    os._exit(0)
pty.fork = fork
raise SystemExit(attachment.run(Target('ssh', 'work', 'dev'), ['unused']))
"""
            process, _, slave, original = self.start("", runner_script=runner)
            self.assertEqual(process.wait(timeout=5), 128 + signal.SIGTERM)
            self.assertFalse(marker.exists(), "cancellation ran before PID assignment")
            self.assertEqual(termios.tcgetattr(slave), original)

    def test_connection_failure_is_visible_and_nonzero(self):
        from letee import attachment
        command, path = attachment.command(Target('ssh', 'work', 'dev'), "ssh -t dev true")
        self.addCleanup(path.unlink, missing_ok=True)
        self.assertIn("letee.attachment", command)
        process, master, _, _ = self.start("raise SystemExit('connection refused')")
        self.read_until(master, b"connection refused")
        self.assertEqual(process.wait(timeout=5), 1)

    def test_unicode_animation_and_silent_exit_clear_screen(self):
        process, master, _, _ = self.start("import time; time.sleep(.3)")
        data = self.read_until(master, "╭─ Switching session ─╮".encode())
        if data.count(b"\x1b[H\x1b[2J") < 2:
            data += self.read_until(master, b"\x1b[H\x1b[2J")
        self.assertTrue(data.endswith(b"\x1b[H\x1b[2J"))
        self.assertEqual(process.wait(timeout=5), 0)

    def test_large_paste_does_not_block_child_output(self):
        count = 200000
        process, master, _, _ = self.start(
            "import os, tty; tty.setraw(0); os.write(1, b'READY'); "
            f"os.write(1, b'x'*{count}); remaining={count}\n"
            "while remaining: remaining -= len(os.read(0, remaining))\n"
            "os.write(1, b'DONE')"
        )
        self.read_until(master, b"READY")
        os.set_blocking(master, False)
        pending = b"a" * count
        received = b""
        deadline = time.monotonic() + 5
        while b"DONE" not in received and time.monotonic() < deadline:
            readable, writable, _ = select.select([master], [master] if pending else [], [], .1)
            if readable:
                received += os.read(master, 65536)
            if writable:
                pending = pending[os.write(master, pending[:65536]):]
        self.assertIn(b"DONE", received)
        self.assertEqual(process.wait(timeout=5), 0)

    def test_warm_attach_bypasses_one_shot_paste_and_never_retries_child(self):
        from letee import sessions
        target = Target('ssh', 'work', 'dev')
        env = dict(LETEE_ATTACHMENT_ID='f' * 32, LETEE_MASTER='/master')
        with (patch.dict(os.environ, env),
              patch.object(attachment.sys, 'argv', ['attachment', target.format(), '--', 'ssh', 'dev', 'plain']),
              patch.object(sessions, 'warm_argv', return_value=['ssh', 'dev', 'wrapped']) as warm,
              patch.object(clipboard, 'connection') as connection,
              patch.object(attachment, 'run', return_value=1) as run):
            self.assertEqual(attachment.main(), 1)
            warm.assert_called_once_with(target, ['ssh', 'dev', 'plain'], 'f' * 32)
            run.assert_called_once_with(target, ['ssh', 'dev', 'wrapped'])
            connection.assert_not_called()

    def test_parked_output_suppresses_split_osc52_without_losing_bells_or_screen(self):
        from letee.warm_relay import Relay
        relay = Relay.__new__(Relay)
        relay.output_tail = b''
        relay.output_hidden = False
        relay.state = 'park'
        self.assertEqual(relay.output(b'bell\a\033]5'), b'bell\a')
        self.assertEqual(relay.output(b'2;c;dGVzdA==\aok'), b'\033]9999;c;dGVzdA==\aok')
        relay.state = 'active'
        self.assertEqual(relay.output(b'\033]52;c;dGVzdA==\a'), b'\033]52;c;dGVzdA==\a')
        relay.state = 'park'
        self.assertEqual(relay.output(b'\033]5'), b'')
        relay.state = 'active'
        self.assertEqual(relay.output(b'2;c;dGVzdA==\a'), b'\033]9999;c;dGVzdA==\a')
        relay.state = 'park'
        self.assertEqual(relay.output(b'\033]5'), b'')
        relay.state = 'active'
        self.assertEqual(relay.output(b'2'), b'')
        self.assertEqual(relay.output(b';c;eA==\a'), b'\033]9999;c;eA==\a')

    def test_master_slots_shared_across_cockpits_without_starting_another_helper(self):
        from letee import broker, warm_relay
        env = dict(LETEE_ATTACHMENT_ID='f' * 32, LETEE_LAUNCH_ID='a' * 32,
                   LETEE_SCOPE='second', LETEE_MASTER='/master')
        with (patch.dict(os.environ, env), patch.object(warm_relay, '_root', return_value=Path(self.config_dir)),
              patch.object(warm_relay.config, 'load_remote_session_cache_size_per_host', return_value=1),
              patch.object(broker, 'lease') as lease):
            with warm_relay._slot('/master'), warm_relay._slot('/other'):
                relay = warm_relay.Relay(Target('ssh', 'work', 'alias'))
                try:
                    relay.update(select.select([relay.results], [], [], 2)[0])
                    self.assertTrue(relay.writing)
                    self.assertFalse(relay._apply({'op': 'park'}))
                    lease.assert_not_called()
                finally:
                    relay.close()
            with warm_relay._slot('/master'):
                pass

    def test_one_shot_survives_client_hooks_but_verified_relay_fails_closed(self):
        from letee import broker, warm_relay
        env = dict(LETEE_ATTACHMENT_ID='f' * 32, LETEE_LAUNCH_ID='a' * 32,
                   LETEE_SCOPE='test', LETEE_MASTER='/master')
        with (patch.dict(os.environ, env), patch.object(warm_relay, '_root', return_value=Path(self.config_dir)),
              patch.object(clipboard, 'attached', return_value=True),
              patch.object(warm_relay.config, 'load_ssh_image_paste', return_value=False),
              patch.object(broker, 'request', return_value={'ok': True}), patch.object(termios, 'tcflush')):
            with patch.object(broker, 'lease', side_effect=OSError):
                relay = warm_relay.Relay(Target('ssh', 'work', 'dev'))
                try:
                    relay.update(select.select([relay.results], [], [], 2)[0])
                    self.assertTrue(relay.writing)
                    self.assertFalse(relay._apply({'op': 'detach'}))
                    self.assertFalse(relay._apply({'op': 'attach'}))
                    self.assertEqual(relay.state, 'active')
                finally:
                    relay.close()
            with patch.object(broker, 'lease'):
                relay = warm_relay.Relay(Target('ssh', 'work', 'dev'))
                try:
                    relay.update(select.select([relay.results], [], [], 2)[0])
                    self.assertTrue(relay.verified)
                    self.assertTrue(relay._apply({'op': 'detach'}))
                    relay.requests.put(None)  # Helper goes away while detached.
                    relay.update(select.select([relay.results], [], [], 2)[0])
                    self.assertFalse(relay._apply({'op': 'attach'}))
                    self.assertEqual(relay.state, 'failed')
                finally:
                    relay.close()

    def test_detach_before_verification_cannot_publish_and_reattach_reverifies(self):
        import threading
        from letee import broker, warm_relay
        env = dict(LETEE_ATTACHMENT_ID='f' * 32, LETEE_LAUNCH_ID='a' * 32,
                   LETEE_SCOPE='test', LETEE_MASTER='/master')
        released = threading.Event()

        def reply(scope, host, master, message, timeout):
            if message['op'] == 'release' and message['launch'] == 'a' * 32:
                released.set()
            return {'ok': True}

        with (patch.dict(os.environ, env), patch.object(warm_relay, '_root', return_value=Path(self.config_dir)),
              patch.object(warm_relay.config, 'load_remote_session_cache_size_per_host', return_value=1),
              patch.object(warm_relay.config, 'load_ssh_image_paste', return_value=True),
              patch.object(broker, 'lease'), patch.object(broker, 'request', side_effect=reply) as request,
              patch.object(clipboard, 'Activation') as paste, patch.object(termios, 'tcflush')):
            relay = warm_relay.Relay(Target('ssh', 'work', 'dev'))
            try:
                self.assertTrue(relay._apply({'op': 'detach'}))
                self.assertTrue(released.wait(1))
                relay.update(select.select([relay.results], [], [], 2)[0])
                paste.assert_not_called()
                self.assertFalse(relay.reading)
                for _ in range(2):
                    previous = relay.launch
                    self.assertTrue(relay._apply({'op': 'attach'}))
                    self.assertNotEqual(previous, relay.launch)
                    self.assertFalse(relay.writing)
                    relay.update(select.select([relay.results], [], [], 2)[0])
                    self.assertTrue(relay.writing)
                    self.assertEqual(request.call_args.args[3]['launch'], relay.launch)
                self.assertEqual(paste.return_value.start.call_count, 2)
                paste.return_value.revoke.assert_called_once()
                self.assertTrue(relay._apply({'op': 'park'}))
                self.assertEqual(paste.return_value.revoke.call_count, 2)
                with patch.object(warm_relay.time, 'monotonic', return_value=relay.expires):
                    relay.update([])
                self.assertEqual(relay.state, 'failed')
            finally:
                relay.close()

    def test_detached_start_and_interrupted_exact_selection_survive_until_attach(self):
        from letee import broker, warm_relay
        env = dict(LETEE_ATTACHMENT_ID='f' * 32, LETEE_LAUNCH_ID='a' * 32,
                   LETEE_SCOPE='test', LETEE_MASTER='/master')
        with (patch.dict(os.environ, env), patch.object(warm_relay, '_root', return_value=Path(self.config_dir)),
              patch.object(clipboard, 'attached', return_value=False),
              patch.object(warm_relay.config, 'load_ssh_image_paste', return_value=True),
              patch.object(broker, 'lease'), patch.object(broker, 'request', return_value={'ok': True}) as request,
              patch.object(clipboard, 'Activation') as paste, patch.object(termios, 'tcflush')):
            relay = warm_relay.Relay(Target('ssh', 'work', 'dev'))
            try:
                relay.update(select.select([relay.results], [], [], 2)[0])
                self.assertEqual(relay.state, 'detach')
                paste.assert_not_called()
                self.assertTrue(relay._apply(dict(op='arm', launch='c' * 32)))
                fields = dict(session_id='$2', pane_id='%9', socket_path='/sock', window_id='@4')
                self.assertTrue(relay._apply(dict(op='detach', launch='c' * 32, **fields)))
                self.assertTrue(relay._apply(dict(op='attach')))
                relay.update(select.select([relay.results], [], [], 2)[0])
                self.assertTrue(relay.writing)
                self.assertTrue(fields.items() <= request.call_args.args[3].items())
                relay.update([relay.lease])
                self.assertEqual(relay.state, 'failed')
                self.assertFalse(relay.writing)
                paste.return_value.revoke.assert_called_once()
            finally:
                relay.close()

    def test_resume_races_with_client_hooks(self):
        from letee import broker, warm_relay
        env = dict(LETEE_ATTACHMENT_ID='f' * 32, LETEE_LAUNCH_ID='a' * 32,
                   LETEE_SCOPE='test', LETEE_MASTER='/master')
        fields = dict(session_id='$2', pane_id='%9', socket_path='/sock', window_id='@4')
        with (patch.dict(os.environ, env), patch.object(warm_relay, '_root', return_value=Path(self.config_dir)),
              patch.object(clipboard, 'attached', return_value=True) as attached,
              patch.object(warm_relay.config, 'load_ssh_image_paste', return_value=False),
              patch.object(broker, 'lease'), patch.object(broker, 'request', return_value={'ok': True}) as request,
              patch.object(termios, 'tcflush')):
            relay = warm_relay.Relay(Target('ssh', 'work', 'dev'))
            try:
                relay.update(select.select([relay.results], [], [], 2)[0])
                self.assertTrue(relay.writing)
                # Last client detaches between the promotion sample and resume.
                self.assertTrue(relay._apply(dict(op='arm', launch='b' * 32)))
                self.assertTrue(relay._apply(dict(op='detach')))
                self.assertTrue(relay._apply(dict(op='resume', launch='b' * 32, **fields)))
                self.assertEqual(relay.state, 'detach')
                self.assertTrue(relay._apply(dict(op='attach')))
                relay.update(select.select([relay.results], [], [], 2)[0])
                self.assertTrue(relay.writing)
                self.assertTrue(fields.items() <= request.call_args.args[3].items())
                # A client attaches while armed: its hook is rejected, resume verifies.
                self.assertTrue(relay._apply(dict(op='arm', launch='c' * 32)))
                self.assertFalse(relay._apply(dict(op='attach')))
                self.assertTrue(relay._apply(dict(op='resume', launch='c' * 32, **fields)))
                self.assertEqual(relay.state, 'checking')
                relay.update(select.select([relay.results], [], [], 2)[0])
                self.assertTrue(relay.writing)
                # No client when resume arrives: stay detached until attach.
                attached.return_value = False
                self.assertTrue(relay._apply(dict(op='arm', launch='d' * 32)))
                self.assertTrue(relay._apply(dict(op='resume', launch='d' * 32, **fields)))
                self.assertEqual(relay.state, 'detach')
                self.assertTrue(relay._apply(dict(op='attach')))
            finally:
                relay.close()

    def test_warm_relay_buffers_only_current_launch_and_drops_failed_input(self):
        from letee import warm_relay
        import uuid
        identity = uuid.uuid4().hex
        root = Path(self.config_dir)
        runner = f"""
import contextlib, os, sys, time
from pathlib import Path
from letee import attachment, broker
from letee.names import Target
root = Path({self.config_dir!r})
os.environ.update(LETEE_ATTACHMENT_ID={identity!r}, LETEE_LAUNCH_ID='a'*32,
                  LETEE_MASTER='/tmp/fake-master', LETEE_SCOPE='test')
broker.lease = lambda *args: contextlib.nullcontext()
def request(scope, host, master, message, **kwargs):
    launch = message['launch'][0]
    (root / launch).touch()
    while launch in ('b', 'c') and not (root / ('release-' + launch)).exists():
        time.sleep(.005)
    return {{'ok': launch != 'd'}}
broker.request = request
script = "import tty; tty.setraw(0); print('READY', flush=True); exec('while True: print(input(), flush=True)')"
raise SystemExit(attachment.run(Target('ssh', 'work', 'dev'), [sys.executable, '-c', script]))
"""
        process, master, _, _ = self.start('', runner_script=runner)
        self.read_until(master, b'READY')

        def wait_for(condition):
            deadline = time.monotonic() + 3
            while not condition():
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.005)

        wait_for(lambda: warm_relay.control(identity, 'park'))
        os.write(master, b'parked\n')
        for launch in ('b', 'c', 'd'):
            self.assertTrue(warm_relay.control(identity, 'arm', launch=launch * 32))
            self.assertFalse(warm_relay.control(identity, 'resume', launch='e' * 32))
            self.assertTrue(warm_relay.control(identity, 'resume', launch=launch * 32))
            wait_for(lambda: (root / launch).exists())
            if launch == 'd':
                break
            os.write(master, launch.encode() + b'\n')
            self.assertFalse(select.select([master], [], [], .05)[0])
            if launch == 'b':
                self.assertTrue(warm_relay.control(identity, 'park'))
            (root / ('release-' + launch)).touch()
            if launch == 'c':
                self.assertEqual(self.read_until(master, b'c\n'), b'c\n')
                self.assertTrue(warm_relay.control(identity, 'park'))
        self.assertNotEqual(process.wait(timeout=5), 0)
        self.assertFalse(warm_relay.control(identity, 'park'))

    def test_child_signal_exit_status(self):
        process, _, slave, original = self.start(
            "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"
        )
        self.assertEqual(process.wait(timeout=5), 128 + signal.SIGTERM)
        self.assertEqual(termios.tcgetattr(slave), original)
