"""Remote paste setup must retain the attachment's exact tmux server."""
import shlex
import unittest
from unittest.mock import patch

from letee import clipboard, sessions
from letee.names import PaneTarget, Target, WindowTarget


class ClipboardSessionTests(unittest.TestCase):
    def test_all_remote_attachment_paths_supply_explicit_server(self):
        target = Target("ssh", "work", "dev")
        pane = PaneTarget(target, "@1", "%2", "/tmp/private socket", session_id="$3")
        for prepare, expected in (
            (lambda: sessions.attach_command(target, overlay=False), ["tmux", "-L", "letee.inner"]),
            (lambda: sessions.pane_attach_command(pane, overlay=False), ["tmux", "-S", pane.socket_path]),
            (lambda: sessions.existing_pane_attach_command(pane, overlay=False), ["tmux", "-S", pane.socket_path]),
            (lambda: sessions.existing_attach_command(target, "$3", pane.socket_path, overlay=False), ["tmux", "-S", pane.socket_path]),
            (lambda: sessions.window_attach_command(WindowTarget(target, "$3", "@1", pane.socket_path), overlay=False),
             ["tmux", "-S", pane.socket_path]),
        ):
            with (
                self.subTest(expected=expected),
                patch.object(sessions, "load_ssh_image_paste", return_value=True),
                patch.object(sessions, "load_session_restore", return_value=False),
                patch.object(sessions, "_attach_features", return_value="clipboard"),
                patch.object(sessions, "remote_tmux", return_value="tmux"),
                patch.object(sessions, "_run_inner", return_value="$3\t@1\t%2\n"),
                patch.object(sessions, "remote_letee_command", return_value="wrapped-paste") as wrap,
            ):
                command = prepare()
                remote = shlex.split(shlex.split(command)[-1])
                self.assertEqual(remote[0], "env")
                self.assertEqual(len(remote), 4)
                self.assertEqual(sessions.json.loads(remote[1].removeprefix("LETEE_PASTE_TMUX_BASE=")), expected)
                self.assertNotIn("PI_PASTE_DIR", remote[2])
                if "new-session" in remote[3]:
                    self.assertIn('-e "PI_PASTE_DIR=$PI_PASTE_DIR"', remote[3])
                wrap.assert_not_called()
                with (patch.object(clipboard.config, "load_ssh_image_paste", return_value=True),
                      patch.object(clipboard, "daemon_path") as daemon):
                    daemon.return_value.is_file.return_value = False
                    with clipboard.connection(target, shlex.split(command)) as fallback:
                        self.assertEqual(fallback, [*shlex.split(command)[:-1], remote[2]])

    def test_fallback_matches_disabled_commands_with_overlay_and_guards(self):
        target = Target("ssh", "work", "user@dev")
        pane = PaneTarget(target, "@1", "%2", "/tmp/socket 'quoted'; $literal", session_id="$3")
        builders = (
            lambda: sessions.attach_command(target, overlay=True, require_ready=True),
            lambda: sessions.attach_command(target, overlay=True, attach_only=True),
            lambda: sessions.pane_attach_command(pane, overlay=True),
            lambda: sessions.existing_pane_attach_command(pane, overlay=True),
            lambda: sessions.existing_attach_command(target, "$3", pane.socket_path, overlay=True),
            lambda: sessions.window_attach_command(WindowTarget(target, "$3", "@1", pane.socket_path), overlay=True),
        )
        with (patch.object(sessions, "load_session_restore", return_value=True),
              patch.object(sessions, "_attach_features", return_value="clipboard,hyperlinks"),
              patch.object(sessions, "remote_tmux", return_value="/custom tmux's/bin/tmux"),
              patch.object(sessions, "_run_inner", return_value="$3\t@1\t%2\n"),
              patch.object(sessions.resurrect, "remote_guard", return_value="restore-guard"),
              patch.object(clipboard.config, "load_ssh_image_paste", return_value=True),
              patch.object(clipboard, "daemon_path") as daemon):
            daemon.return_value.is_file.return_value = False
            for build in builders:
                with patch.object(sessions, "load_ssh_image_paste", return_value=False):
                    plain = shlex.split(build())
                with patch.object(sessions, "load_ssh_image_paste", return_value=True):
                    wrapped = shlex.split(build())
                with clipboard.connection(target, wrapped) as actual:
                    self.assertEqual(actual, plain)
                    self.assertNotIn("PI_PASTE_", actual[-1])

    def test_disabled_and_local_attachments_do_not_gain_paste_setup(self):
        for kind in ("local", "ssh"):
            with (
                self.subTest(kind=kind),
                patch.object(sessions, "load_ssh_image_paste", return_value=False),
                patch.object(sessions, "load_session_restore", return_value=False),
                patch.object(sessions, "_attach_features", return_value="clipboard"),
                patch.object(sessions, "remote_tmux", return_value="tmux"),
                patch.object(sessions.tmux, "tmux_executable", return_value="tmux"),
                patch.object(sessions, "remote_letee_command") as wrap,
            ):
                command = sessions.attach_command(Target(kind, "work", "dev" if kind == "ssh" else None), overlay=False)
                self.assertNotIn("PI_PASTE_DIR", command)
                wrap.assert_not_called()
