"""File links are data, scoped to the clicked pane's window and server."""
import io
import json
import os
from pathlib import Path
import pty
import shutil
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch
from urllib.parse import quote

from letee import open_file, tmux
from letee.__main__ import main


class ParseUriTest(unittest.TestCase):
    def test_decodes_once_and_accepts_optional_positive_line(self):
        path = "/tmp/space ' | $(touch nope) # %20 雪\nfile"
        uri = "letee-open://" + quote(path, safe="/")
        self.assertEqual(open_file.parse_uri(uri), (path, None))
        self.assertEqual(open_file.parse_uri(uri + "?line=23"), (path, 23))

    def test_rejects_invalid_or_ambiguous_links(self):
        for uri in (
            "https:///tmp/a", "file:///tmp/a", "letee-open://host/tmp/a",
            "letee-open:relative", "letee-open:/tmp/a", "letee-open:///tmp/a#x",
            "letee-open:///tmp/a?line=0", "letee-open:///tmp/a?line=-1",
            "letee-open:///tmp/a?line=1&line=2", "letee-open:///tmp/a?pane=%251",
            "letee-open:///tmp/a?line=", "letee-open:///tmp/a?line=1.5",
            "letee-open:///tmp/%00", "letee-open:///tmp/%ZZ", "letee-open:///tmp/%FF",
            "letee-open:///tmp/a?", "letee-open:///tmp/a#",
        ):
            with self.subTest(uri=uri), self.assertRaises(ValueError):
                open_file.parse_uri(uri)


class RealNvimTest(unittest.TestCase):
    @unittest.skipUnless(tmux.bundled_tmux_path() or shutil.which("tmux"), "tmux not installed")
    @unittest.skipUnless(os.environ.get("NVIM_TEST_BIN") or shutil.which("nvim"), "Neovim not installed")
    def test_real_tmux_routes_only_to_source_window_and_never_falls_back(self):
        binary = os.environ.get("NVIM_TEST_BIN") or shutil.which("nvim")
        tmux_binary = str(tmux.bundled_tmux_path() or shutil.which("tmux"))
        real_run = subprocess.run
        with tempfile.TemporaryDirectory() as directory:
            socket = str(Path(directory) / "tmux.sock")
            processes = []

            def command(*args):
                return real_run([tmux_binary, "-S", socket, *args], check=True,
                                capture_output=True, text=True, timeout=5).stdout.strip()

            def expr(server, expression):
                return real_run([binary, "--server", server, "--remote-expr", expression],
                                check=True, capture_output=True, text=True, timeout=5).stdout.strip()

            try:
                session, window_a, source = command(
                    "-f", "/dev/null", "new-session", "-d", "-s", "routing", "-n", "A",
                    "-P", "-F", "#{session_id}\t#{window_id}\t#{pane_id}", "sleep 60").split("\t")
                editor_a = command("split-window", "-d", "-t", source, "-P", "-F", "#{pane_id}", "sleep 60")
                editor_b = command("new-window", "-d", "-t", session, "-n", "B",
                                   "-P", "-F", "#{pane_id}", "sleep 60")
                servers = [str(Path(directory) / f"nvim-{name}.sock") for name in ("a", "b")]
                for pane, server in zip((editor_a, editor_b), servers):
                    process = subprocess.Popen([binary, "--clean", "--headless", "-n", "--listen", server],
                                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                               stderr=subprocess.DEVNULL)
                    processes.append(process)
                    deadline = time.monotonic() + 5
                    while not Path(server).exists():
                        if process.poll() is not None or time.monotonic() > deadline:
                            self.fail("scratch Neovim did not start")
                        time.sleep(0.01)
                    command("set-option", "-p", "-t", pane, "@letee_nvim_socket", server)
                    command("set-option", "-p", "-t", pane, "@letee_nvim_executable", str(Path(binary).resolve()))
                server_a, server_b = servers
                command("select-window", "-t", window_a)
                command("select-pane", "-t", source)
                path = Path(directory) / "target.txt"
                path.write_text("one\ntwo\nthree\n")
                uri = "letee-open://" + quote(str(path)) + "?line=2"
                with patch.dict(os.environ, {"PATH": ""}):
                    open_file.open_uri(socket, source, uri, tmux=tmux_binary)
                self.assertEqual(json.loads(expr(server_a, "json_encode(expand('%:p'))")), str(path))
                self.assertEqual(expr(server_a, "line('.')"), "2")
                self.assertEqual(expr(server_b, "bufnr('$')"), "1")
                self.assertEqual(expr(server_b, "expand('%:p')"), "")
                self.assertEqual(command("display-message", "-p", "-t", session,
                                         "#{window_id}\t#{pane_id}"), f"{window_a}\t{editor_a}")

                command("select-pane", "-t", source)
                focus = command("display-message", "-p", "-t", session, "#{window_id}\t#{pane_id}")
                for registration in (None, str(Path(directory) / "stale.sock")):
                    with self.subTest(registration=registration):
                        if registration is None:
                            command("set-option", "-p", "-u", "-t", editor_a, "@letee_nvim_socket")
                        else:
                            command("set-option", "-p", "-t", editor_a, "@letee_nvim_socket", registration)
                        with patch.dict(os.environ, {"PATH": ""}), \
                                self.assertRaisesRegex(ValueError, "exactly one.*found 0"):
                            open_file.open_uri(socket, source, uri, tmux=tmux_binary)
                        self.assertEqual(expr(server_b, "1"), "1")
                        self.assertEqual(expr(server_b, "bufnr('$')"), "1")
                        self.assertEqual(expr(server_b, "expand('%:p')"), "")
                        self.assertEqual(command("display-message", "-p", "-t", session,
                                                 "#{window_id}\t#{pane_id}"), focus)
            finally:
                for process in processes:
                    process.terminate()
                    process.wait(timeout=5)
                real_run([tmux_binary, "-S", socket, "kill-server"], check=False,
                         capture_output=True, timeout=5)

    @unittest.skipUnless(os.environ.get("NVIM_TEST_BIN") or shutil.which("nvim"), "Neovim not installed")
    def test_real_rpc_treats_filename_as_data_and_preserves_modified_buffer(self):
        binary = os.environ.get("NVIM_TEST_BIN") or shutil.which("nvim")
        real_run = subprocess.run
        with tempfile.TemporaryDirectory() as directory:
            socket = str(Path(directory) / "nvim.sock")
            process = subprocess.Popen([binary, "--clean", "--headless", "-n", "--listen", socket],
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                deadline = time.monotonic() + 5
                while not Path(socket).exists():
                    if process.poll() is not None or time.monotonic() > deadline:
                        self.fail("scratch Neovim did not start")
                    time.sleep(0.01)

                def expr(expression):
                    return real_run([binary, "--server", socket, "--remote-expr", expression],
                                    check=True, capture_output=True, text=True, timeout=5).stdout.strip()

                old = int(expr("bufnr('%')"))
                original_tab = expr("nvim_get_current_tabpage()")
                expr("setline(1, 'unsaved scratch text')")
                path = Path(directory) / "a' | call system('touch INJECTED') | 雪\n%20.txt"
                path.write_text("one\ntwo\nthree\n")
                calls = []

                def run(argv, **kwargs):
                    calls.append(argv)
                    if argv[0] == "nvim":
                        # RPC clients inherit a terminal in manual host commands.
                        master, slave = pty.openpty()
                        try:
                            return real_run([binary, *argv[1:]], stdin=slave, **kwargs)
                        finally:
                            os.close(slave)
                            os.close(master)
                    if "display-message" in argv:
                        output = "@4\n"
                    elif "list-panes" in argv:
                        output = f"%2\t{socket}\n"
                    else:
                        output = ""
                    return subprocess.CompletedProcess(argv, 0, output, "")

                with patch.object(open_file.subprocess, "run", side_effect=run):
                    open_file.open_uri("/tmp/inner socket", "%9", "letee-open://" + quote(str(path)) + "?line=42")
                self.assertEqual(json.loads(expr("json_encode(expand('%:p'))")), str(path))
                tabs = json.loads(expr("json_encode(nvim_list_tabpages())"))
                target_tab = expr("nvim_get_current_tabpage()")
                target_win = expr("nvim_get_current_win()")
                self.assertEqual(tabs, [int(original_tab), int(target_tab)])
                self.assertEqual(expr("line('.')"), "3")
                self.assertEqual(expr(f"getbufvar({old}, '&modified')"), "1")
                self.assertEqual(json.loads(expr(f"json_encode(getbufline({old}, 1, '$'))")), ["unsaved scratch text"])
                self.assertEqual(calls[-1][-3:], ["select-pane", "-t", "%2"])
                # Reopening an already modified target without a line must neither
                # reload its contents nor reset the cursor.
                expr("setline(1, 'unsaved target text')")
                target = expr("bufnr('%')")
                expr("execute('tabprevious')")
                self.assertEqual(expr("nvim_get_current_tabpage()"), original_tab)
                with patch.object(open_file.subprocess, "run", side_effect=run):
                    open_file.open_uri("/tmp/inner socket", "%9", "letee-open://" + quote(str(path)))
                self.assertEqual(expr("nvim_get_current_win()"), target_win)
                self.assertEqual(json.loads(expr("json_encode(nvim_list_tabpages())")), tabs)
                self.assertEqual(expr("line('.')"), "3")
                self.assertEqual(json.loads(expr("json_encode(getline(1))")), "unsaved target text")
                self.assertEqual(expr("&modified"), "1")
                self.assertFalse((Path(directory) / "INJECTED").exists())
                # A hidden target should gain a tab without reloading the buffer.
                expr("execute('tabclose!')")
                self.assertEqual(expr(f"bufloaded({target})"), "1")
                self.assertEqual(expr(f"empty(win_findbuf({target}))"), "1")
                with patch.object(open_file.subprocess, "run", side_effect=run):
                    open_file.open_uri("/tmp/inner socket", "%9", "letee-open://" + quote(str(path)))
                self.assertEqual(expr("tabpagenr('$')"), "2")
                self.assertEqual(expr("bufnr('%')"), target)
                self.assertEqual(expr("&modified"), "1")
                self.assertEqual(expr("getline(1)"), "unsaved target text")

                # Opening a third file must leave the modified wipe buffer visible.
                expr("setbufvar(bufnr('%'), '&bufhidden', 'wipe')")
                other = Path(directory) / "other.txt"
                with patch.object(open_file.subprocess, "run", side_effect=run):
                    open_file.open_uri("/tmp/inner socket", "%9", "letee-open://" + quote(str(other)))
                self.assertEqual(json.loads(expr("json_encode(expand('%:p'))")), str(other))
                self.assertEqual(expr("tabpagenr('$')"), "3")
                self.assertEqual(expr(f"len(win_findbuf({target}))"), "1")
                self.assertEqual(expr(f"getbufvar({target}, '&modified')"), "1")
                self.assertEqual(expr(f"getbufline({target}, 1)[0]"), "unsaved target text")
                self.assertEqual(expr(f"getbufline({old}, 1)[0]"), "unsaved scratch text")
                self.assertEqual(calls[-1][-3:], ["select-pane", "-t", "%2"])
            finally:
                process.terminate()
                process.wait(timeout=5)


class OpenFileTest(unittest.TestCase):
    def run_fake(self, panes="%1\t/stale\n%2\t/live\n%3\t\n", live=("/live",), fail_open=False, executable="nvim"):
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            if argv[0] == executable:
                if argv[-1] == "1":
                    return subprocess.CompletedProcess(argv, 0 if argv[2] in live else 1, "1", "")
                if fail_open:
                    raise subprocess.CalledProcessError(1, argv, stderr="RPC failed")
                return subprocess.CompletedProcess(argv, 0, "1", "")
            self.assertEqual(argv[:3], ["tmux", "-S", "/tmp/inner socket"])
            if "display-message" in argv:
                self.assertIn("%9", argv)
                return subprocess.CompletedProcess(argv, 0, "@4\n", "")
            if "list-panes" in argv:
                self.assertIn("@4", argv)
                self.assertNotIn("-a", argv)
                self.assertNotIn("-s", argv)
                return subprocess.CompletedProcess(argv, 0, panes, "")
            self.assertIn("select-pane", argv)
            self.assertEqual(argv[-2:], ["-t", "%2"])
            return subprocess.CompletedProcess(argv, 0, "", "")
        return calls, run

    def test_probes_all_and_opens_only_live_candidate_before_focus(self):
        calls, run = self.run_fake()
        path = "/tmp/a' | execute('evil')\n雪"
        with patch.object(open_file.subprocess, "run", side_effect=run):
            open_file.open_uri("/tmp/inner socket", "%9", "letee-open://" + quote(path) + "?line=42")
        self.assertEqual([c[2] for c in calls if c[0] == "nvim" and c[-1] == "1"], ["/stale", "/live"])
        expression = calls[-2][-1]
        self.assertIn("json_decode('", expression)
        literal = expression.split("json_decode('", 1)[1].rsplit("'))", 1)[0].replace("''", "'")
        self.assertEqual(json.loads(literal), [path, 42])
        self.assertNotIn(path, expression)
        self.assertEqual(calls[-1][3], "select-pane")

    def test_probe_and_open_clients_are_headless(self):
        calls, run = self.run_fake()
        with patch.object(open_file.subprocess, "run", side_effect=run):
            open_file.open_uri("/tmp/inner socket", "%9", "letee-open:///tmp/a")
        clients = [call for call in calls if "--remote-expr" in call]
        self.assertEqual(len(clients), 3)
        for client in clients:
            self.assertIn("--headless", client)

    def test_registered_executable_does_not_depend_on_tmux_server_path(self):
        executable = "/opt/editor with spaces/bin/nvim"
        calls, run = self.run_fake(panes=f"%2\t/live\t{executable}\n", executable=executable)
        with patch.object(open_file.subprocess, "run", side_effect=run):
            open_file.open_uri("/tmp/inner socket", "%9", "letee-open:///tmp/a")
        self.assertEqual([c[0] for c in calls if "--remote-expr" in c], [executable, executable])
        self.assertIn("select-pane", calls[-1])

    def test_removed_registered_executable_is_stale(self):
        calls, run = self.run_fake(panes="%1\t/stale\t/removed/nvim\n%2\t/live\n")

        def missing(argv, **kwargs):
            if argv[0] == "/removed/nvim":
                raise FileNotFoundError(argv[0])
            return run(argv, **kwargs)

        with patch.object(open_file.subprocess, "run", side_effect=missing):
            open_file.open_uri("/tmp/inner socket", "%9", "letee-open:///tmp/a")
        self.assertIn("select-pane", calls[-1])

    def test_no_focus_when_none_or_multiple_are_live(self):
        for live in ((), ("/stale", "/live")):
            calls, run = self.run_fake(live=live)
            with patch.object(open_file.subprocess, "run", side_effect=run), self.assertRaisesRegex(ValueError, "exactly one"):
                open_file.open_uri("/tmp/inner socket", "%9", "letee-open:///tmp/a")
            self.assertFalse(any("select-pane" in c for c in calls))

    def test_missing_window_fails_before_discovery(self):
        with patch.object(open_file.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run, \
                self.assertRaisesRegex(ValueError, "window no longer exists"):
            open_file.open_uri("/tmp/inner socket", "%9", "letee-open:///tmp/a")
        self.assertEqual(run.call_count, 1)

    def test_open_failure_never_focuses(self):
        calls, run = self.run_fake(fail_open=True)
        with patch.object(open_file.subprocess, "run", side_effect=run), self.assertRaises(subprocess.CalledProcessError):
            open_file.open_uri("/tmp/inner socket", "%9", "letee-open:///tmp/a")
        self.assertFalse(any("select-pane" in c for c in calls))

    def test_invalid_targets_fail_before_any_command(self):
        for socket, pane in (("relative", "%1"), ("/tmp/sock", "1"), ("/tmp/sock", "%1;kill-server")):
            with patch.object(open_file.subprocess, "run") as run, self.assertRaises(ValueError):
                open_file.open_uri(socket, pane, "letee-open:///tmp/a")
            run.assert_not_called()

    def test_timeout_is_stale_and_bad_rpc_result_does_not_focus(self):
        calls, run = self.run_fake()

        def timeout(argv, **kwargs):
            if argv[0] == "nvim" and argv[2] == "/stale":
                raise subprocess.TimeoutExpired(argv, 3)
            result = run(argv, **kwargs)
            if argv[0] == "nvim" and argv[-1] != "1":
                result.stdout = "0"
            return result
        with patch.object(open_file.subprocess, "run", side_effect=timeout), self.assertRaisesRegex(ValueError, "RPC"):
            open_file.open_uri("/tmp/inner socket", "%9", "letee-open:///tmp/a")
        self.assertFalse(any("select-pane" in c for c in calls))

    def test_cli_dispatch_does_not_configure_or_launch_cockpit(self):
        with patch("letee.open_file.open_uri") as opener, patch("letee.__main__._configure_server") as configure, \
                patch("letee.tmux.tmux_executable", return_value="tmux"):
            self.assertEqual(main(["open-file", "--socket", "/tmp/sock", "--pane", "%9", "letee-open:///tmp/a"]), 0)
        opener.assert_called_once_with("/tmp/sock", "%9", "letee-open:///tmp/a", tmux="tmux")
        configure.assert_not_called()

    def test_standalone_errors_are_clear(self):
        with redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(open_file.main(["--socket", "relative", "--pane", "%9", "letee-open:///tmp/a"]), 1)
        self.assertIn("absolute", stderr.getvalue())
