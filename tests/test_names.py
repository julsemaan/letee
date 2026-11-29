import unittest
from unittest.mock import patch

from letee import diagnostics, names

from letee.names import (
    INNER_SERVER_SOCKET,
    PaneTarget,
    Target,
    legacy_server_socket,
    normalize_server,
    server_socket,
    validate_server,
)


class NameDiagnosticsTest(unittest.TestCase):
    def test_rejections_report_only_safe_reason_codes(self):
        target = Target("local", "work")
        cases = (
            lambda: names.validate_name("secret name", "secret label"),
            lambda: names.validate_host("-secret"),
            lambda: names.validate_server("-secret"),
            lambda: Target("secret", "work"),
            lambda: Target("local", "work", "secret"),
            lambda: Target("ssh", "work"),
            lambda: PaneTarget("secret", "@1", "%2", "secret"),
            lambda: PaneTarget(target, "secret", "%2", "secret"),
            lambda: PaneTarget(target, "@1", "secret", "secret"),
            lambda: PaneTarget(target, "@1", "%2", ""),
            lambda: names.parse_target("secret"),
        )
        reasons = (
            "invalid_name", "host_option_prefix", "server_option_prefix", "invalid_target_kind",
            "local_target_host", "missing_target_host", "invalid_pane_target", "invalid_window_id",
            "invalid_pane_id", "empty_socket_path", "invalid_target_format",
        )
        for reason, reject in zip(reasons, cases, strict=True):
            with self.subTest(reason=reason), patch.object(diagnostics, "error", create=True) as error:
                with self.assertRaises(SystemExit):
                    reject()
                error.assert_called_once()
                self.assertEqual(error.call_args.kwargs, {"handling": "exit", "reason": reason})
                self.assertNotIn("secret", repr(error.call_args))


class SessionNameTest(unittest.TestCase):
    def test_creation_names_are_strict_and_returned_unchanged(self):
        for value in ("a", "-V", "Work_123-abc", "x" * 64):
            with self.subTest(value=value):
                self.assertEqual(names.validate_session_name(value), value)
        for value in ("", ".", "work.one", "a:b", "a b", "a/b", "a\n", "a\t", "a\x00", "café", "x" * 65):
            with self.subTest(value=value), patch.object(diagnostics, "error") as error:
                with self.assertRaisesRegex(SystemExit, "Invalid session"):
                    names.validate_session_name(value)
                error.assert_called_once_with(handling="exit", reason="invalid_session_name")

    def test_legacy_targets_and_dotted_hostnames_remain_readable(self):
        for text in ("local:work.one", "ssh:dev.example:work.one"):
            self.assertEqual(names.parse_target(text).format(), text)
        self.assertEqual(names.validate_host("dev.example"), "dev.example")

    def test_hosts_accept_one_optional_user_prefix(self):
        for value in ("julien@example.com", "a_b@dev.example", "dev.example"):
            with self.subTest(value=value):
                self.assertEqual(names.validate_host(value), value)
        long_host = "u@" + "h" * 63
        for value in ("@dev", "julien@", "a@b@c", "-x@dev", "julien@-dev", "bad host", long_host):
            with self.subTest(value=value):
                with self.assertRaisesRegex(SystemExit, rf"Invalid host: {value!r}"):
                    names.validate_host(value)
        text = "ssh:julien@example.com:work"
        self.assertEqual(names.parse_target(text).format(), text)


class ServerNameTest(unittest.TestCase):
    def test_default_and_named_servers_map_to_private_outer_socket_names(self):
        self.assertEqual(normalize_server(None), "default")
        self.assertEqual(server_socket("default"), "letee@v1")
        self.assertEqual(server_socket("work"), "letee@v1-work")
        self.assertEqual(INNER_SERVER_SOCKET, "letee.inner")

    def test_generated_socket_names_do_not_overlap_legacy_server_names(self):
        for server, legacy_server in (("default", "v1"), ("work", "v1-work")):
            with self.subTest(server=server):
                self.assertNotEqual(server_socket(server), legacy_server_socket(legacy_server))

    def test_legacy_server_socket_names_remain_available_for_cleanup(self):
        self.assertEqual(legacy_server_socket("default"), "letee")
        self.assertEqual(legacy_server_socket("work"), "letee-work")

    def test_server_names_use_safe_name_format(self):
        for value in ("work", "personal_1", "prod.dev-2"):
            self.assertEqual(validate_server(value), value)
        for value in ("", "bad name", "/tmp/socket", "-V", "@", "x" * 65):
            with self.subTest(value=value), self.assertRaisesRegex(SystemExit, "Invalid server"):
                validate_server(value)


class TargetTest(unittest.TestCase):
    def test_accepts_valid_local_and_ssh_targets(self):
        self.assertEqual(Target("local", "-V").format(), "local:-V")
        self.assertEqual(Target("ssh", "work", "dev").format(), "ssh:dev:work")

    def test_rejects_invalid_construction(self):
        cases = (
            (("other", "work", None), "Invalid target kind"),
            (("local", "bad name", None), "Invalid session"),
            (("local", "work", "dev"), "Local target must not have host"),
            (("ssh", "work", None), "Invalid host"),
            (("ssh", "work", "-V"), "Invalid host"),
        )
        for args, message in cases:
            with self.subTest(args=args), self.assertRaisesRegex(SystemExit, message):
                Target(*args)


class PaneTargetTest(unittest.TestCase):
    def test_accepts_valid_local_and_ssh_panes_by_value(self):
        local = PaneTarget(Target("local", "work"), "@1", "%2", "/tmp/tmux.sock")
        self.assertEqual(local, PaneTarget(Target("local", "work"), "@1", "%2", "/tmp/tmux.sock"))
        self.assertEqual(
            PaneTarget(Target("ssh", "work", "dev"), "@3", "%4", "/run/tmux/socket"),
            PaneTarget(Target("ssh", "work", "dev"), "@3", "%4", "/run/tmux/socket"),
        )

    def test_window_name_does_not_change_identity(self):
        target = Target("local", "work")
        pane = PaneTarget(target, "@1", "%2", "/tmp/tmux.sock", "editor")
        renamed = PaneTarget(target, "@1", "%2", "/tmp/tmux.sock", "shell")

        self.assertEqual(pane, renamed)
        self.assertEqual(hash(pane), hash(renamed))

    def test_rejects_invalid_ids_and_empty_socket(self):
        target = Target("local", "work")
        for args, message in (
            ((target, "1", "%2", "/tmp/tmux"), "Invalid window ID"),
            ((target, "@1", "2", "/tmp/tmux"), "Invalid pane ID"),
            ((target, "@1", "%2", ""), "Invalid socket path"),
        ):
            with self.subTest(args=args), self.assertRaisesRegex(SystemExit, message):
                PaneTarget(*args)


if __name__ == "__main__":
    unittest.main()
