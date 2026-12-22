"""Forward only hyperlink support reported by the outer tmux client."""

import subprocess
import unittest
from unittest.mock import patch

from letee import sessions
from letee.names import PaneTarget, Target


class AttachmentFeaturesTest(unittest.TestCase):
    def setUp(self):
        clipboard = patch.object(sessions, "load_ssh_image_paste", return_value=False)
        clipboard.start()
        self.addCleanup(clipboard.stop)

    def test_requires_exact_hyperlinks_feature(self):
        for features, expected in (
            ("RGB,clipboard,hyperlinks", "clipboard,hyperlinks"),
            ("hyperlinks", "clipboard,hyperlinks"),
            ("hyperlinks,RGB", "clipboard,hyperlinks"),
            ("", "clipboard"),
            ("RGB,clipboard", "clipboard"),
            ("nohyperlinks,hyperlinks-extra", "clipboard"),
        ):
            with self.subTest(features=features), patch.object(sessions.tmux, "out", return_value=features) as query:
                self.assertEqual(sessions._attach_features(), expected)
                query.assert_called_once_with("display-message", "-p", "#{client_termfeatures}")

    def test_command_failures_fall_back_to_clipboard(self):
        for error in (
            OSError("tmux unavailable"),
            subprocess.CalledProcessError(1, "tmux"),
            subprocess.TimeoutExpired("tmux", 2),
            SystemExit("tmux timed out"),
        ):
            with self.subTest(error=error), patch.object(sessions.tmux, "out", side_effect=error):
                self.assertEqual(sessions._attach_features(), "clipboard")

    def test_does_not_hide_programming_errors(self):
        with patch.object(sessions.tmux, "out", side_effect=ValueError("unexpected")):
            with self.assertRaises(ValueError):
                sessions._attach_features()

    def test_all_local_and_remote_attachment_paths_forward_features(self):
        for kind in ("local", "ssh"):
            target = Target(kind, "work", "dev" if kind == "ssh" else None)
            pane = PaneTarget(target, "@1", "%2", "/tmp/inner socket", session_id="$3")
            paths = (
                lambda: sessions.attach_command(target, overlay=False),
                lambda: sessions.attach_command(target, overlay=False, attach_only=True),
                lambda: sessions.pane_attach_command(pane, overlay=False),
                lambda: sessions.existing_attach_command(target, "$3", pane.socket_path, overlay=False),
                lambda: sessions.existing_pane_attach_command(pane, overlay=False),
            )
            for features, expected in (("RGB,hyperlinks", "clipboard,hyperlinks"), ("RGB", "clipboard")):
                for index, prepare in enumerate(paths):
                    with (
                        self.subTest(kind=kind, features=features, path=index),
                        patch.object(sessions.tmux, "out", return_value=features) as query,
                        patch.object(sessions.tmux, "tmux_executable", return_value="tmux"),
                        patch.object(sessions, "remote_tmux", return_value="tmux"),
                        patch.object(sessions, "load_session_restore", return_value=False),
                        patch.object(sessions, "_run_inner", return_value="$3\t@1\t%2\n") as discover,
                    ):
                        command = prepare()
                        self.assertIn(f"-T {expected} ", command)
                        query.assert_called_once_with("display-message", "-p", "#{client_termfeatures}")
                        for call in discover.call_args_list:
                            self.assertNotIn("-T", call.args[2])

    def test_create_does_not_query_or_declare_client_features(self):
        for kind in ("local", "ssh"):
            target = Target(kind, "work", "dev" if kind == "ssh" else None)
            with (
                self.subTest(kind=kind),
                patch.object(sessions.tmux, "out") as query,
                patch.object(sessions.tmux, "tmux_executable", return_value="tmux"),
                patch.object(sessions, "remote_tmux", return_value="tmux"),
                patch.object(sessions, "load_session_restore", return_value=False),
                patch.object(sessions, "_run") as run,
            ):
                sessions.create(target, overlay=False)
                query.assert_not_called()
                run.assert_called_once()
                self.assertNotIn("-T", " ".join(run.call_args.args[2]))
