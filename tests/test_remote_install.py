import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

from letee import remote_install, sessions
from letee.names import Target

TARGET = Target("ssh", "work", "dev")
SAVED = ["saved-termios"]


class _Stop(Exception):
    pass


class RemoteInstallTest(unittest.TestCase):
    def run_screen(self, keys, returncodes=()):
        """Feed keys (None = no input this frame), then stop the screen once they run out."""
        keys = list(keys)

        def fake_select(readers, *_):
            if not keys:
                raise _Stop
            if keys[0] is None:
                keys.pop(0)
                return [], [], []
            return readers, [], []

        def fake_read(_fd, _size):
            return keys.pop(0)

        output = io.StringIO()
        with (
            patch.object(remote_install.sys, "stdin", Mock(fileno=Mock(return_value=7))),
            patch.object(remote_install.termios, "tcgetattr", return_value=SAVED),
            patch.object(remote_install.termios, "tcsetattr") as restore,
            patch.object(remote_install.tty, "setcbreak") as cbreak,
            patch.object(remote_install.select, "select", side_effect=fake_select),
            patch.object(remote_install.os, "read", side_effect=fake_read),
            patch.object(remote_install.subprocess, "run",
                         side_effect=[Mock(returncode=code) for code in returncodes]) as run,
            redirect_stdout(output),
            self.assertRaises(_Stop),
        ):
            remote_install.main(TARGET)
        return output.getvalue(), run, restore, cbreak

    def test_only_i_starts_install(self):
        output, run, *_ = self.run_screen([b"x", None, b"q"])
        run.assert_not_called()
        self.assertIn("Press i to install letee on dev.", output)
        self.assertIn(f"Or run on dev: {sessions.INSTALL_COMMAND}", output)

        _, run, *_ = self.run_screen([b"x", b"i"], returncodes=[0])
        run.assert_called_once_with(sessions.install_argv("dev"))

    def test_success_keeps_waiting_for_connection_and_ignores_keys(self):
        output, run, *_ = self.run_screen([b"i", None, b"i"], returncodes=[0])
        run.assert_called_once()
        self.assertIn("letee installed on dev. Connecting...", output)

    def test_failure_shows_status_and_accepts_retry(self):
        output, run, *_ = self.run_screen([b"i", None, b"i"], returncodes=[1, 0])
        self.assertEqual(run.call_count, 2)
        self.assertIn("Install failed with exit status 1. Press i to try again.", output)
        self.assertIn("Connecting...", output)

    def test_terminal_is_restored_around_every_wait(self):
        _, _, restore, cbreak = self.run_screen([b"i"], returncodes=[0])
        self.assertEqual(cbreak.call_count, 2)
        self.assertEqual(restore.call_count, 2)
        for invocation in restore.call_args_list:
            self.assertEqual(invocation.args, (7, remote_install.termios.TCSADRAIN, SAVED))

    def test_install_records_outcome(self):
        for code, outcome in ((0, "installed"), (2, "failed")):
            span = Mock(fields={})
            operation = Mock(return_value=Mock(__enter__=Mock(return_value=span), __exit__=Mock(return_value=False)))
            with (
                patch.object(remote_install.diagnostics, "operation", operation),
                patch.object(remote_install.subprocess, "run", return_value=Mock(returncode=code)),
            ):
                self.assertEqual(remote_install.install("dev"), code)
            operation.assert_called_once_with("remote_install.install", host="dev")
            self.assertEqual((span.outcome, span.fields), (outcome, {"returncode": code}))

    def test_screen_shows_header_and_spinner(self):
        output, *_ = self.run_screen([None])
        self.assertIn("letee not installed", output)
        self.assertIn("dev", output)
        self.assertIn(remote_install.PROGRESS, output)

if __name__ == "__main__":
    unittest.main()
