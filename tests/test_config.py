import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from letee import config, diagnostics


class ConfigTest(unittest.TestCase):
    def setUp(self):
        config.load_timing.cache_clear()
        self.addCleanup(config.load_timing.cache_clear)
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.env = patch.dict("letee.config.os.environ", {"LETEE_CONFIG_DIR": self.tempdir.name}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        config.set_server("default")

    def write_config(self, text):
        path = Path(self.tempdir.name) / "config.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def test_ssh_image_paste_defaults_enabled_and_allows_opt_out(self):
        self.assertTrue(config.load_ssh_image_paste())
        self.assertIn("ssh_image_paste = true", config.CONFIG_TEXT)
        self.write_config("hosts = []\n")
        self.assertTrue(config.load_ssh_image_paste())
        self.write_config("ssh_image_paste = false\n")
        self.assertFalse(config.load_ssh_image_paste())
        self.write_config("ssh_image_paste = true\n")
        self.assertTrue(config.load_ssh_image_paste())
        for value in ('"true"', "1", "[]"):
            self.write_config(f"ssh_image_paste = {value}\n")
            with self.assertRaisesRegex(SystemExit, "ssh_image_paste must be a boolean"):
                config.load_ssh_image_paste()

    def test_invalid_config_reports_safe_exit_decision(self):
        cases = (
            ('prefix = "secret value"', config.load_prefix),
            ('hosts = ["secret value"]', config.load_hosts),
            ('[timing]\nsecret = 1', config.load_timing),
            ('[keybindings]\nsecret = "secret"', config.load_keybindings),
            ('secret = [', config.load_prefix),
        )
        for text, load in cases:
            with self.subTest(text=text), patch.object(diagnostics, "error", create=True) as error:
                self.write_config(text)
                with self.assertRaises(SystemExit):
                    load()
                self.assertTrue(error.called)
                self.assertEqual(error.call_args.kwargs["handling"], "exit")
                self.assertNotIn("secret", repr(error.call_args.kwargs))

    def test_validation_branches_report_specific_safe_exit_reasons(self):
        cases = (
            ({"timing": []}, config.load_timing, "invalid_timing_table"),
            ({"timing": {"private": 1}}, config.load_timing, "unknown_timing_key"),
            ({"timing": {"local_command_timeout": 0}}, config.load_timing, "invalid_timing_value"),
            ({"timing": {"retry_initial_delay": 9}}, config.load_timing, "invalid_retry_delay_range"),
            ({"timing": {"remote_command_max_timeout": 2}}, config.load_timing, "invalid_remote_command_timeout_range"),
            ({"keybindings": []}, config.load_keybindings, "invalid_keybindings_table"),
            ({"keybindings": {"private": "z"}}, config.load_keybindings, "unknown_keybinding_action"),
            ({"keybindings": {"agents": "z", "focus_agents": "x"}}, config.load_keybindings, "duplicate_keybinding_action"),
            ({"keybindings": {"focus_agents": 1}}, config.load_keybindings, "invalid_keybinding_type"),
            ({"sidebar_keybindings": {"rename": "private"}}, config.load_sidebar_keybindings, "invalid_sidebar_key"),
            ({"sidebar_keybindings": {"rename": "1"}}, config.load_sidebar_keybindings, "reserved_sidebar_key"),
            ({"keybindings": {"focus_agents": "prefix+"}}, config.load_keybindings, "empty_keybinding_token"),
            ({"keybindings": {"focus_agents": "private"}}, config.load_keybindings, "invalid_keybinding_token"),
            ({"keybindings": {"focus_agents": "1"}}, config.load_keybindings, "reserved_tmux_key"),
            ({"keybindings": {"focus_agents": "C-s"}}, config.load_keybindings, "keybinding_prefix_conflict"),
            ({"keybindings": {"focus_agents": "z", "focus_sessions": "z"}}, config.load_keybindings, "duplicate_keybinding"),
            ({"prefix": "a"}, config.load_keybindings, "default_keybinding_prefix_conflict"),
            ({"prefix": "private value"}, config.load_keybindings, "invalid_prefix"),
            ({"prefix": "private value"}, config.load_sidebar_keybindings, "invalid_prefix"),
            ({"sidebar_width": 0}, config.load_sidebar_width, "invalid_sidebar_width"),
            ({"sidebar_width": 1}, config.load_sidebar_width, "compact_sidebar_too_narrow"),
            ({"sidebar_collapse_mode": "private"}, config.load_sidebar_collapse_mode, "invalid_sidebar_collapse_mode"),
            ({"status_timeout": 0}, config.load_status_timeout, "invalid_status_timeout"),
            ({"agent_panel_resize_step": 0}, config.load_agent_panel_resize_step, "invalid_agent_panel_resize_step"),
            ({"persistent_ssh": "private"}, config.load_persistent_ssh, "invalid_persistent_ssh"),
            ({"tmux_config_overlay": "private"}, config.load_tmux_config_overlay, "invalid_tmux_config_overlay"),
            ({"session_restore": "private"}, config.load_session_restore, "invalid_session_restore"),
            ({"session_restore_pane_contents": "private"}, config.load_session_restore_pane_contents,
             "invalid_session_restore_pane_contents"),
            ({"hosts": "private"}, config.load_hosts, "invalid_hosts_list"),
            ({"hosts": ["private value"]}, config.load_hosts, "invalid_config_host"),
        )
        for data, load, reason in cases:
            with (
                self.subTest(reason=reason, loader=load.__name__),
                patch.object(config, "_load_config", return_value=(Path("/private/config"), data)),
                patch.object(diagnostics, "error") as error,
            ):
                config.load_timing.cache_clear()
                with self.assertRaises(SystemExit):
                    load()
                self.assertEqual(error.call_args.kwargs, {"handling": "exit", "reason": reason})
                self.assertNotIn("private", repr(error.call_args.kwargs))

    def test_timing_numeric_overflow_logs_safe_fallback_and_exit(self):
        for key in ("local_command_timeout", "ssh_connect_timeout"):
            with self.subTest(key=key), patch.object(diagnostics, "error") as error:
                config.load_timing.cache_clear()
                self.write_config(f"[timing]\n{key} = {10**400}\n")
                with self.assertRaisesRegex(SystemExit, "Invalid config.*timing"):
                    config.load_timing()
                self.assertEqual(error.call_count, 2)
                overflow, invalid = error.call_args_list
                self.assertIsInstance(overflow.args[0], OverflowError)
                self.assertEqual(overflow.kwargs, {"handling": "fallback", "reason": "timing_value_overflow"})
                self.assertEqual(invalid.kwargs, {"handling": "exit", "reason": "invalid_timing_value"})
                self.assertNotIn(str(10**400), repr(error.call_args_list))
                self.assertNotIn(self.tempdir.name, repr(error.call_args_list))

    def test_filesystem_failures_are_logged_and_reraised_unchanged(self):
        self.write_config("hosts = []")
        config.save_sessions([])
        cases = (
            ("mkdir", config.ensure_config),
            ("read_text", config.load_prefix),
            ("read_text", config.load_sessions),
            ("write_text", lambda: config.save_sessions([])),
        )
        for operation, run in cases:
            failure = PermissionError("secret")
            with (
                self.subTest(operation=operation, run=run),
                patch.object(Path, operation, side_effect=failure),
                patch.object(diagnostics, "error", create=True) as error,
            ):
                with self.assertRaises(PermissionError) as raised:
                    run()
                self.assertIs(raised.exception, failure)
                self.assertIs(error.call_args.args[0], failure)
                self.assertEqual(error.call_args.kwargs["handling"], "raise")
                self.assertNotIn("secret", repr(error.call_args.kwargs))

    def test_invalid_favorite_reports_safe_line_number(self):
        (Path(self.tempdir.name) / "sessions").write_text("\nsecret\n")
        with patch.object(diagnostics, "error", create=True) as error:
            with self.assertRaises(SystemExit):
                config.load_sessions()
        self.assertEqual(error.call_args.kwargs["line_number"], 2)
        self.assertNotIn("secret", repr(error.call_args.kwargs))

    def test_fresh_config_contains_default_prefix(self):
        cfg, wrapper = config.ensure_config()

        self.assertEqual(cfg.read_text(), config.CONFIG_TEXT)
        self.assertEqual(config.tomllib.loads(cfg.read_text())["prefix"], "C-s")
        self.assertNotIn("prefix", wrapper.read_text())
        self.assertNotIn("send-prefix", wrapper.read_text())
        self.assertIn("set -g mouse on", wrapper.read_text())

    def test_timing_defaults_and_generated_config(self):
        self.write_config("hosts = []\n")
        self.assertEqual(config.load_timing(), config.Timing())
        self.assertEqual(config.tomllib.loads(config.CONFIG_TEXT)["timing"], config.asdict(config.Timing()))

    def test_timing_partial_override_is_cached_and_immutable(self):
        self.write_config("[timing]\nlocal_command_timeout = 0.25\n")
        timing = config.load_timing()
        self.assertEqual(timing.local_command_timeout, 0.25)
        self.assertEqual(timing.ssh_auth_timeout, 60)
        self.write_config("[timing]\nlocal_command_timeout = 8\n")
        self.assertIs(config.load_timing(), timing)
        with self.assertRaises(AttributeError):
            timing.local_command_timeout = 8
        config.load_timing.cache_clear()
        self.assertEqual(config.load_timing().local_command_timeout, 8)

    def test_invalid_timing_values(self):
        for text in (
            'timing = "bad"',
            "[timing]\nunknown = 1",
            "[timing]\nlocal_command_timeout = true",
            '[timing]\nlocal_command_timeout = "2"',
            "[timing]\nlocal_command_timeout = 0",
            "[timing]\nlocal_command_timeout = -1",
            "[timing]\nlocal_command_timeout = inf",
            "[timing]\nlocal_command_timeout = nan",
            f"[timing]\nlocal_command_timeout = {10**400}",
            f"[timing]\nssh_connect_timeout = {10**400}",
            "[timing]\nssh_connect_timeout = 1.5",
            "[timing]\nssh_keepalive_interval = 1.0",
            "[timing]\nssh_keepalive_count_max = true",
            "[timing]\nretry_initial_delay = 6\nretry_max_delay = 5",
            "[timing]\nremote_command_max_timeout = 2",
            "[timing]\nremote_command_timeout = 12",
            "[timing]\nremote_command_max_timeout = true",
            "[timing]\nremote_command_max_timeout = 0",
            "[timing]\nremote_command_max_timeout = -1",
            "[timing]\nremote_command_max_timeout = inf",
        ):
            with self.subTest(text=text):
                config.load_timing.cache_clear()
                self.write_config(text)
                with self.assertRaisesRegex(SystemExit, "Invalid config.*timing"):
                    config.load_timing()

    def test_existing_wrapper_is_preserved(self):
        wrapper = Path(self.tempdir.name) / "wrapper.tmux.conf"
        wrapper.parent.mkdir(parents=True, exist_ok=True)
        wrapper.write_text("set -g mouse off\n")

        config.ensure_config()

        self.assertEqual(wrapper.read_text(), "set -g mouse off\n")

    def test_missing_prefix_uses_default(self):
        self.write_config("hosts = []\n")

        self.assertEqual(config.load_prefix(), "C-s")

    def test_custom_prefix_loads(self):
        self.write_config('hosts = []\nprefix = "C-g"\n')

        self.assertEqual(config.load_prefix(), "C-g")

    def test_invalid_prefix_values_fail_clearly(self):
        for value in ("42", '""', '"C x"', '"C-\\t"'):
            with self.subTest(value=value):
                self.write_config(f"hosts = []\nprefix = {value}\n")
                with self.assertRaisesRegex(SystemExit, "prefix must be a non-empty, printable, whitespace-free string"):
                    config.load_prefix()

    def test_sidebar_width_defaults_to_40_and_accepts_custom_value(self):
        self.write_config("hosts = []\n")
        self.assertEqual(config.load_sidebar_width(), 40)

        self.write_config("sidebar_width = 52\n")
        self.assertEqual(config.load_sidebar_width(), 52)

    def test_compact_sidebar_width_must_be_at_least_eight(self):
        for mode_setting in ('', 'sidebar_collapse_mode = "compact"\n'):
            for width in range(1, 9):
                with self.subTest(mode_setting=mode_setting, width=width):
                    self.write_config(f"sidebar_width = {width}\n{mode_setting}")
                    if width < 8:
                        with self.assertRaisesRegex(SystemExit, "sidebar_width must be at least 8.*compact"):
                            config.load_sidebar_width()
                    else:
                        self.assertEqual(config.load_sidebar_width(), width)

    def test_hidden_sidebar_accepts_small_positive_widths(self):
        for width in range(1, 6):
            with self.subTest(width=width):
                self.write_config(f'sidebar_width = {width}\nsidebar_collapse_mode = "hidden"\n')
                self.assertEqual(config.load_sidebar_width(), width)

    def test_sidebar_collapse_mode_defaults_and_allowed_values(self):
        self.write_config("hosts = []\n")
        self.assertEqual(config.load_sidebar_collapse_mode(), "compact")
        self.assertEqual(config.COMPACT_SIDEBAR_WIDTH, 5)
        for mode in ("compact", "hidden"):
            self.write_config(f'sidebar_collapse_mode = "{mode}"\n')
            self.assertEqual(config.load_sidebar_collapse_mode(), mode)

    def test_invalid_sidebar_collapse_mode_fails_clearly(self):
        for value in ('"other"', '""', "true", "5", "[]"):
            with self.subTest(value=value):
                self.write_config(f"sidebar_collapse_mode = {value}\n")
                with self.assertRaisesRegex(SystemExit, "sidebar_collapse_mode must be"):
                    config.load_sidebar_collapse_mode()

    def test_invalid_sidebar_width_fails_clearly(self):
        for value in ("0", "-1", '"40"', "true"):
            with self.subTest(value=value):
                self.write_config(f"sidebar_width = {value}\n")
                with self.assertRaisesRegex(SystemExit, "sidebar_width must be a positive integer"):
                    config.load_sidebar_width()

    def test_status_timeout_defaults_to_5_and_accepts_custom_value(self):
        self.write_config("hosts = []\n")
        self.assertEqual(config.load_status_timeout(), 5)

        self.write_config("status_timeout = 12\n")
        self.assertEqual(config.load_status_timeout(), 12)

    def test_invalid_status_timeout_fails_clearly(self):
        for value in ("0", "-1", '"5"', "true"):
            with self.subTest(value=value):
                self.write_config(f"status_timeout = {value}\n")
                with self.assertRaisesRegex(SystemExit, "status_timeout must be a positive integer"):
                    config.load_status_timeout()

    def test_agent_panel_resize_step_defaults_to_5_and_accepts_range(self):
        self.write_config("hosts = []\n")
        self.assertEqual(config.load_agent_panel_resize_step(), 5)

        for value in (1, 5, 100):
            with self.subTest(value=value):
                self.write_config(f"agent_panel_resize_step = {value}\n")
                self.assertEqual(config.load_agent_panel_resize_step(), value)

    def test_invalid_agent_panel_resize_step_fails_clearly(self):
        for value in ("true", "false", '"5"', "0", "-1", "101"):
            with self.subTest(value=value):
                self.write_config(f"agent_panel_resize_step = {value}\n")
                with self.assertRaisesRegex(
                    SystemExit, "agent_panel_resize_step must be an integer from 1 through 100"
                ):
                    config.load_agent_panel_resize_step()

    def test_remote_session_cache_limits(self):
        for name, default in (("remote_session_cache_size", 20), ("remote_session_cache_size_per_host", 6)):
            load = getattr(config, f"load_{name}")
            self.write_config("hosts = []\n")
            self.assertEqual(load(), default)
            self.assertEqual(config.tomllib.loads(config.CONFIG_TEXT)[name], default)
            for value in (0, 50):
                self.write_config(f"{name} = {value}\n")
                self.assertEqual(load(), value)
            for value in ("true", "false", "-1", "1.5", '"2"'):
                self.write_config(f"{name} = {value}\n")
                with self.assertRaisesRegex(SystemExit, f"{name} must be a nonnegative integer"):
                    load()

    def test_persistent_ssh_defaults_enabled_and_accepts_booleans(self):
        self.write_config("hosts = []\n")
        self.assertTrue(config.load_persistent_ssh())

        self.write_config("persistent_ssh = true\n")
        self.assertTrue(config.load_persistent_ssh())

        self.write_config("persistent_ssh = false\n")
        self.assertFalse(config.load_persistent_ssh())

    def test_invalid_persistent_ssh_fails_clearly(self):
        for value in ('"true"', "1", "[]"):
            with self.subTest(value=value):
                self.write_config(f"persistent_ssh = {value}\n")
                with self.assertRaisesRegex(SystemExit, "persistent_ssh must be a boolean"):
                    config.load_persistent_ssh()

    def test_tmux_config_overlay_defaults_enabled_and_accepts_booleans(self):
        self.write_config("hosts = []\n")
        self.assertTrue(config.load_tmux_config_overlay())

        self.write_config("tmux_config_overlay = true\n")
        self.assertTrue(config.load_tmux_config_overlay())

        self.write_config("tmux_config_overlay = false\n")
        self.assertFalse(config.load_tmux_config_overlay())

    def test_invalid_tmux_config_overlay_fails_clearly(self):
        for value in ('"true"', "1", "[]", "{ a = 1 }"):
            with self.subTest(value=value):
                self.write_config(f"tmux_config_overlay = {value}\n")
                with self.assertRaisesRegex(SystemExit, "tmux_config_overlay must be a boolean"):
                    config.load_tmux_config_overlay()

    def test_session_restore_defaults_enabled_and_accepts_booleans(self):
        self.write_config("hosts = []\n")
        self.assertTrue(config.load_session_restore())
        self.write_config("session_restore = false\n")
        self.assertFalse(config.load_session_restore())
        self.assertTrue(config.tomllib.loads(config.CONFIG_TEXT)["session_restore"])

    def test_invalid_session_restore_fails_clearly(self):
        for value in ('"true"', "1"):
            with self.subTest(value=value):
                self.write_config(f"session_restore = {value}\n")
                with self.assertRaisesRegex(SystemExit, "session_restore must be a boolean"):
                    config.load_session_restore()

    def test_session_restore_pane_contents_defaults_enabled_and_accepts_booleans(self):
        self.write_config("hosts = []\n")
        self.assertTrue(config.load_session_restore_pane_contents())
        self.write_config("session_restore_pane_contents = false\n")
        self.assertFalse(config.load_session_restore_pane_contents())
        self.assertTrue(config.tomllib.loads(config.CONFIG_TEXT)["session_restore_pane_contents"])

    def test_invalid_session_restore_pane_contents_fails_clearly(self):
        for value in ('"true"', "1"):
            with self.subTest(value=value):
                self.write_config(f"session_restore_pane_contents = {value}\n")
                with self.assertRaisesRegex(SystemExit, "session_restore_pane_contents must be a boolean"):
                    config.load_session_restore_pane_contents()

    def test_session_timing_overrides(self):
        self.write_config("[timing]\nsession_save_interval = 15\nsession_restore_timeout = 2.5\n")
        timing = config.load_timing()
        self.assertEqual((timing.session_save_interval, timing.session_restore_timeout), (15, 2.5))

    def test_option_like_hosts_are_rejected(self):
        for host in ("-V", "-F", "--help"):
            with self.subTest(host=host):
                self.write_config(f'hosts = ["{host}"]\n')
                with self.assertRaisesRegex(SystemExit, rf"Invalid config .*Invalid host: {host!r}"):
                    config.load_hosts()

    def test_add_and_remove_host_keep_comments_and_other_keys(self):
        text = '# letee\nhosts = ["dev"]  # remotes\nprefix = "C-a"\n\n[timing]\n# tuned\nretry_max_delay = 7\n'
        self.write_config(text)

        config.add_host("prod")

        written = (Path(self.tempdir.name) / "config.toml").read_text()
        self.assertEqual(written, text.replace('["dev"]', '["dev", "prod"]'))
        self.assertEqual(config.load_hosts(), ["dev", "prod"])

        config.remove_host("dev")

        self.assertEqual((Path(self.tempdir.name) / "config.toml").read_text(), text.replace('["dev"]', '["prod"]'))
        self.assertFalse((Path(self.tempdir.name) / "config.toml.tmp").exists())

    def test_add_host_creates_missing_hosts_key(self):
        self.write_config('prefix = "C-a"\n\n[timing]\nretry_max_delay = 7\n')

        config.add_host("dev")

        self.assertEqual(config.load_hosts(), ["dev"])
        self.assertEqual(config.load_prefix(), "C-a")
        self.assertEqual(config.load_timing().retry_max_delay, 7)

    def test_add_and_remove_user_at_host(self):
        self.write_config('hosts = ["dev"]\n')

        config.add_host("julien@example.com")
        self.assertEqual(config.load_hosts(), ["dev", "julien@example.com"])

        config.remove_host("julien@example.com")
        self.assertEqual(config.load_hosts(), ["dev"])

    def test_remove_host_removes_duplicate_entries(self):
        self.write_config('hosts = ["dev", "dev", "prod"]\n')

        config.remove_host("dev")

        self.assertEqual(config.load_hosts(), ["prod"])

    def test_host_edits_reject_duplicates_unknown_and_invalid_hosts(self):
        self.write_config('hosts = ["dev"]\n')
        cases = (
            (config.add_host, "dev", "already configured"),
            (config.remove_host, "prod", "not configured"),
            (config.add_host, "bad host", "Invalid host"),
            (config.add_host, "-oProxy", "Invalid host"),
        )
        for edit, host, message in cases:
            with self.subTest(edit=edit.__name__, host=host):
                with self.assertRaisesRegex(SystemExit, message):
                    edit(host)
                self.assertEqual(config.load_hosts(), ["dev"])

    def test_host_edits_report_write_failures(self):
        self.write_config('hosts = ["dev"]\n')

        with patch("letee.config.os.replace", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(SystemExit, "Could not update config .*disk full"):
                config.add_host("prod")

        self.assertEqual(config.load_hosts(), ["dev"])

    def test_host_edits_reject_invalid_toml_without_writing(self):
        self.write_config("hosts = [\n")

        with self.assertRaisesRegex(SystemExit, "Invalid config TOML"):
            config.add_host("dev")

        self.assertEqual((Path(self.tempdir.name) / "config.toml").read_text(), "hosts = [\n")

    def test_config_revision_changes_after_host_write(self):
        self.write_config("hosts = []\n")
        before = config.config_revision()

        with patch("letee.config.os.replace", wraps=config.os.replace) as replace:
            config.add_host("dev")

        replace.assert_called_once()
        self.assertIsNotNone(before)
        self.assertNotEqual(config.config_revision(), before)

    def test_config_revision_is_none_without_config(self):
        self.assertIsNone(config.config_revision())

    def test_missing_sessions_file_loads_empty(self):
        self.assertEqual(config.load_sessions(), [])

    def test_sessions_preserve_order_ignore_blanks_and_deduplicate(self):
        stars = Path(self.tempdir.name) / "sessions"
        stars.write_text("\nssh:dev:notes\nlocal:work\nssh:dev:notes\n\n")

        self.assertEqual(
            config.load_sessions(),
            [config.parse_target("ssh:dev:notes"), config.parse_target("local:work")],
        )

    def test_invalid_session_reports_file_context(self):
        stars = Path(self.tempdir.name) / "sessions"
        stars.write_text("bad target\n")

        with self.assertRaisesRegex(SystemExit, rf"Invalid favorite in {stars}"):
            config.load_sessions()

    def test_save_sessions_preserves_supplied_order(self):
        favorites = [config.parse_target("ssh:dev:work"), config.parse_target("local:notes")]

        config.save_sessions(favorites)

        self.assertEqual((Path(self.tempdir.name) / "sessions").read_text(), "ssh:dev:work\nlocal:notes\n")

    def test_replace_session_preserves_order_and_removes_duplicates(self):
        old = config.parse_target("local:old")
        renamed = config.parse_target("local:new")
        other = config.parse_target("ssh:dev:other")
        config.save_sessions([old, renamed, other, renamed])

        self.assertEqual(config.replace_session(old, renamed), [renamed, other])
        self.assertEqual(config.load_sessions(), [renamed, other])

    def test_replace_session_updates_only_current_server(self):
        old = config.parse_target("local:old")
        renamed = config.parse_target("local:new")
        config.save_sessions([old], server="named")
        config.set_server("default")
        config.save_sessions([old])

        config.replace_session(old, renamed)

        self.assertEqual(config.load_sessions(), [renamed])
        self.assertEqual(config.load_sessions(server="named"), [old])

    def test_named_server_sessions_are_isolated_under_servers(self):
        target = config.parse_target("local:work")

        config.set_server("work")
        self.assertEqual(config.load_sessions(), [])
        config.save_sessions([target])

        named_path = Path(self.tempdir.name) / "servers" / "work" / "sessions"
        self.assertEqual(named_path.read_text(), "local:work\n")
        config.set_server("default")
        self.assertEqual(config.load_sessions(), [])

    def test_server_argument_selects_sessions_without_changing_shared_config_paths(self):
        target = config.parse_target("local:personal")

        config.save_sessions([target], server="personal")

        self.assertEqual(config.load_sessions(server="personal"), [target])
        self.assertEqual(config.paths(), (
            Path(self.tempdir.name) / "config.toml",
            Path(self.tempdir.name) / "wrapper.tmux.conf",
        ))


class KeybindingConfigTest(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.env = patch.dict("letee.config.os.environ", {"LETEE_CONFIG_DIR": self.tempdir.name}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        config.set_server("default")

    def write_config(self, text):
        path = Path(self.tempdir.name) / "config.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def test_keybindings_default_without_table(self):
        self.write_config("hosts = []\n")
        self.assertEqual(config.load_keybindings(), config.DEFAULT_KEYBINDINGS)
        self.assertEqual(config.load_keybindings()["jump_alert"], "prefix+j")
        self.assertEqual(config.load_sidebar_keybindings(), config.DEFAULT_SIDEBAR_KEYBINDINGS)

    def test_session_cycle_defaults(self):
        self.assertEqual(config.load_keybindings()["previous_session"], "prefix+Up")
        self.assertEqual(config.load_keybindings()["next_session"], "prefix+Down")

    def test_session_arrow_tokens_accept_modifiers_and_both_tables(self):
        for token in ("Up", "Down", "C-Up", "M-Down", "S-Down", "C-M-S-Up", "prefix+S-Up"):
            with self.subTest(token=token):
                self.write_config(f'[keybindings]\nprevious_session = "{token}"\n')
                self.assertEqual(config.load_keybindings()["previous_session"], token)

    def test_session_cycle_binding_conflicts_are_rejected(self):
        self.write_config('[keybindings]\nnext_session = "prefix+Up"\n')
        with self.assertRaisesRegex(SystemExit, "duplicate binding"):
            config.load_keybindings()
        self.write_config('prefix = "Up"\n')
        with self.assertRaisesRegex(SystemExit, "conflicts with prefix"):
            config.load_keybindings()

    def test_agent_cycle_defaults(self):
        self.assertEqual(config.load_keybindings()["previous_agent"], "prefix+Left")
        self.assertEqual(config.load_keybindings()["next_agent"], "prefix+Right")

    def test_arrow_tokens_accept_modifiers_and_both_tables(self):
        for token in ("Left", "Right", "C-Left", "M-Right", "S-Right", "C-M-S-Left", "prefix+S-Left"):
            with self.subTest(token=token):
                self.write_config(f'[keybindings]\nprevious_agent = "{token}"\n')
                self.assertEqual(config.load_keybindings()["previous_agent"], token)

    def test_agent_cycle_binding_conflicts_are_rejected(self):
        self.write_config('[keybindings]\nnext_agent = "prefix+Left"\n')
        with self.assertRaisesRegex(SystemExit, "duplicate binding"):
            config.load_keybindings()
        self.write_config('prefix = "Left"\n')
        with self.assertRaisesRegex(SystemExit, "conflicts with prefix"):
            config.load_keybindings()

    def test_partial_override_merges_with_defaults(self):
        self.write_config('[keybindings]\nfocus_agents = "C-a"\n')
        result = config.load_keybindings()
        self.assertEqual(result["focus_agents"], "C-a")
        self.assertEqual(result["focus_sessions"], "prefix+s")
        self.assertEqual(len(result), len(config.DEFAULT_KEYBINDINGS))
        self.write_config('[sidebar_keybindings]\nrename = "R"\n')
        sresult = config.load_sidebar_keybindings()
        self.assertEqual(sresult["rename"], "R")
        self.assertEqual(sresult["remove"], "r")

    def test_prefix_form_is_accepted_and_preserved(self):
        self.write_config('[keybindings]\nfocus_agents = "prefix+C-a"\n')
        result = config.load_keybindings()
        self.assertEqual(result["focus_agents"], "prefix+C-a")
        self.write_config('[keybindings]\nfocus_agents = "prefix+a"\n')
        self.assertEqual(config.load_keybindings()["focus_agents"], "prefix+a")
        # plain without prefix is global binding
        self.write_config('[keybindings]\nfocus_agents = "C-a"\n')
        self.assertEqual(config.load_keybindings()["focus_agents"], "C-a")

    def test_existing_alert_binding_override_remains_valid(self):
        self.write_config('[keybindings]\njump_alert = "prefix+!"\n')

        self.assertEqual(config.load_keybindings()["jump_alert"], "prefix+!")

    def test_outer_alias_normalizes_to_canonical_action(self):
        self.write_config('[keybindings]\nagents = "C-a"\n')

        result = config.load_keybindings()

        self.assertEqual(result["focus_agents"], "C-a")
        self.assertNotIn("agents", result)

    def test_sidebar_alias_normalizes_to_canonical_action(self):
        self.write_config('[sidebar_keybindings]\ndown = "d"\n')

        result = config.load_sidebar_keybindings()

        self.assertEqual(result["navigate_down"], "d")
        self.assertNotIn("down", result)

    def test_alias_and_canonical_action_cannot_both_be_configured(self):
        self.write_config('[keybindings]\nfocus_agents = "C-a"\nagents = "C-b"\n')

        with self.assertRaisesRegex(SystemExit, "duplicate keybindings action 'focus_agents'"):
            config.load_keybindings()

    def test_existing_config_without_tables_remains_valid(self):
        self.write_config('hosts = []\nprefix = "C-s"\nsidebar_width = 40\n')
        # should not raise
        self.assertEqual(config.load_keybindings()["quit"], "prefix+q")
        self.assertEqual(config.load_sidebar_keybindings()["navigate_down"], "j")

    def test_unknown_outer_action_fails(self):
        self.write_config('[keybindings]\nunknown_action = "a"\n')
        with self.assertRaisesRegex(SystemExit, "unknown"):
            config.load_keybindings()

    def test_unknown_sidebar_action_fails(self):
        self.write_config('[sidebar_keybindings]\nunknown = "a"\n')
        with self.assertRaisesRegex(SystemExit, "unknown"):
            config.load_sidebar_keybindings()

    def test_duplicate_outer_binding_fails(self):
        self.write_config('[keybindings]\nfocus_agents = "z"\nfocus_sessions = "z"\n')
        with self.assertRaisesRegex(SystemExit, "duplicate"):
            config.load_keybindings()

    def test_duplicate_sidebar_binding_fails(self):
        self.write_config('[sidebar_keybindings]\nrename = "x"\nremove = "x"\n')
        with self.assertRaisesRegex(SystemExit, "duplicate"):
            config.load_sidebar_keybindings()

    def test_reserved_numeric_slots_are_rejected(self):
        for slot in ("1", "5", "9"):
            with self.subTest(slot=slot):
                self.write_config(f'[keybindings]\nfocus_agents = "{slot}"\n')
                with self.assertRaisesRegex(SystemExit, "reserved"):
                    config.load_keybindings()

    def test_prefix_conflict_is_rejected(self):
        self.write_config('prefix = "C-a"\n[keybindings]\nfocus_agents = "C-a"\n')
        with self.assertRaisesRegex(SystemExit, "conflicts with prefix"):
            config.load_keybindings()
        # default that conflicts with new prefix also fails
        self.write_config('prefix = "a"\n')
        with self.assertRaisesRegex(SystemExit, "conflicts with prefix"):
            config.load_keybindings()

    def test_invalid_tmux_tokens_are_rejected(self):
        for token in ('"C-"', '""', '"C x"', '"invalid"', '"prefix+Enter"', '"left"', '"C-Leftward"', '"up"', '"C-Downward"'):
            with self.subTest(token=token):
                self.write_config(f"[keybindings]\nfocus_agents = {token}\n")
                with self.assertRaisesRegex(SystemExit, "tmux key token"):
                    config.load_keybindings()

    def test_sidebar_single_character_validation(self):
        for value in ('"ab"', '""', '" "', '"\\t"'):
            with self.subTest(value=value):
                self.write_config(f"[sidebar_keybindings]\nrename = {value}\n")
                with self.assertRaisesRegex(SystemExit, "single-character"):
                    config.load_sidebar_keybindings()
        # valid single chars pass
        self.write_config('[sidebar_keybindings]\nrename = "R"\n')
        self.assertEqual(config.load_sidebar_keybindings()["rename"], "R")

    def test_sidebar_reserved_slots_rejected(self):
        self.write_config('[sidebar_keybindings]\nrename = "1"\n')
        with self.assertRaisesRegex(SystemExit, "reserved"):
            config.load_sidebar_keybindings()


if __name__ == "__main__":
    unittest.main()
