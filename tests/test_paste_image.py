"""Native image paste, using only private throwaway Unix sockets."""
import base64
import contextlib
import importlib
import io
import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from letee import clipboard

cli = importlib.import_module("letee.__main__")
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAAC0lEQVR4nGNgAAIAAAUAAXpeqz8AAAAASUVORK5CYII=")
TOKEN = "a" * 64


def image_response(data=PNG, **changes):
    payload = {"kind": "image", "mime": "image/png", "byteLength": len(data),
               "dataBase64": base64.b64encode(data).decode("ascii")}
    payload.update(changes)
    return {"version": 1, "ok": True, "payload": payload}


class PasteImageTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="lpi-", dir="/tmp")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.directory = self.root / "bridge"
        self.directory.mkdir(mode=0o700)
        self.output = self.root / "images"
        self.metadata = self.directory / "connection.json"
        self.env = patch.dict(os.environ, {"HOME": str(self.root / "empty-home"), "PATH": "",
                                          "PI_PASTE_DIR": str(self.directory)}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        # Any unmocked process would escape this test's private socket transport.
        self.run = patch.object(clipboard.subprocess, "run", side_effect=AssertionError("Unexpected subprocess"))
        self.run_mock = self.run.start()
        self.addCleanup(self.run.stop)

    def write_metadata(self, path, token=TOKEN):
        self.metadata.write_text(json.dumps({"socketPath": str(path), "token": token}))
        self.metadata.chmod(0o600)

    @contextlib.contextmanager
    def bridge(self, response=None, *, raw=None, token=TOKEN, name="b-1234567890abcdef.sock",
               delay=0, interval=0, max_bytes=None, path=None):
        """One bounded connection; exceptions in the server thread fail the test.

        An explicit path serves a bare socket without bridge metadata."""
        bare = path is not None
        path = Path(path) if bare else self.directory / name
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(server.close)
        server.bind(str(path))
        server.listen(1)
        server.settimeout(2)
        if not bare:
            self.write_metadata(path, token)
        wire = raw if raw is not None else (json.dumps(response or image_response()) + "\n").encode()
        requests, failures = [], []
        stop = threading.Event()

        def serve():
            try:
                with server.accept()[0] as connection:
                    connection.settimeout(2)
                    request = bytearray()
                    while not request.endswith(b"\n"):
                        chunk = connection.recv(4096)
                        if not chunk or len(request) + len(chunk) > 4096:
                            raise AssertionError("Missing or oversized request line")
                        request.extend(chunk)
                    requests.append(json.loads(request))
                    if stop.wait(delay):
                        return
                    chunks = (bytes([byte]) for byte in wire) if interval else (wire,)
                    for chunk in chunks:
                        if stop.is_set():
                            return
                        try:
                            connection.sendall(chunk)
                        except (BrokenPipeError, ConnectionResetError):
                            return  # The client deliberately rejects malformed/oversized frames.
                        if interval and stop.wait(interval):
                            return
            except Exception as error:
                failures.append(error)

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        completed = False
        try:
            yield path
            completed = True
        finally:
            stop.set()
            thread.join(3)
            server.close()
            path.unlink(missing_ok=True)
            self.assertFalse(thread.is_alive(), "Paste test server did not stop")
            if completed:
                self.assertEqual(failures, [])
                self.assertEqual(requests, [{"version": 1, "method": "paste.get", "token": token,
                                            "maxBytes": clipboard.PASTE_MAX_BYTES if max_bytes is None else max_bytes}])

    def test_native_paste_defaults_match_protocol_limits(self):
        self.assertEqual(clipboard.PASTE_MAX_BYTES, 20 * 1024 * 1024)
        self.assertEqual(clipboard.PASTE_TIMEOUT, 10)
        self.assertEqual(clipboard.PASTE_IMAGE_DIR, Path(f"/tmp/letee-paste-images-{os.getuid()}"))
        self.assertEqual(clipboard.PASTE_IMAGE_EXTENSIONS,
                         {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif"})

    def test_command_dispatches_without_configuring_cockpit(self):
        with patch.object(clipboard, "paste_image", return_value=0) as paste, patch.object(cli, "_configure_server") as configure:
            self.assertEqual(cli.main(["paste-image"]), 0)
        paste.assert_called_once_with()
        configure.assert_not_called()

    def test_native_command_saves_private_png_without_node_profile_or_helpers(self):
        with (self.bridge(), patch.object(clipboard, "PASTE_IMAGE_DIR", self.output),
              patch.object(clipboard, "daemon_path", side_effect=AssertionError("Package must not be checked")),
              contextlib.redirect_stdout(io.StringIO()) as stdout,
              contextlib.redirect_stderr(io.StringIO()) as stderr):
            self.assertEqual(clipboard.paste_image(), 0)
        saved = Path(stdout.getvalue().strip())
        self.assertEqual(stdout.getvalue(), str(saved) + "\n")
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(saved.parent, self.output)
        self.assertEqual(saved.suffix, ".png")
        self.assertEqual(saved.read_bytes(), PNG)
        self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.output.stat().st_mode), 0o700)
        self.assertEqual(self.output.stat().st_uid, os.getuid())
        self.assertFalse(Path(os.environ["HOME"]).exists())
        self.run_mock.assert_not_called()

    def test_current_tmux_session_overrides_stale_shell_environment(self):
        with (patch.dict(os.environ, {"TMUX": "/private/so,cket,123,0", "TMUX_PANE": "%4", "PI_PASTE_DIR": "/stale"}),
              patch("letee.tmux.tmux_executable", return_value="/bundled/tmux"),
              patch.object(clipboard.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, f"PI_PASTE_DIR={self.directory}\n")) as run,
              self.bridge(), patch.object(clipboard, "PASTE_IMAGE_DIR", self.output),
              contextlib.redirect_stdout(io.StringIO())):
            self.assertEqual(clipboard.paste_image(), 0)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0], ["/bundled/tmux", "-S", "/private/so,cket", "show-environment", "-t", "%4", "PI_PASTE_DIR"])
        self.assertGreater(run.call_args.kwargs["timeout"], 0)

    def test_failed_session_lookup_never_uses_stale_directory(self):
        results = (subprocess.CompletedProcess([], 1, ""), subprocess.CompletedProcess([], 0, "-PI_PASTE_DIR\n"),
                   subprocess.CompletedProcess([], 0, "PI_PASTE_DIR=\n"))
        for result in results:
            with (self.subTest(result=result),
                  patch.dict(os.environ, {"TMUX": "/private/socket,123,0", "TMUX_PANE": "%4", "SSH_CONNECTION": "1 2 3 4"}),
                  patch("letee.tmux.tmux_executable", return_value="/bundled/tmux"),
                  patch.object(clipboard, "_daemon", side_effect=AssertionError("Must not spawn")),
                  patch.object(clipboard.subprocess, "run", return_value=result) as run):
                with self.assertRaisesRegex(ValueError, "bridge"):
                    clipboard.paste_image()
                self.assertEqual(run.call_count, 1)

    def test_missing_bridge_does_not_check_package_or_spawn(self):
        with (patch.dict(os.environ, {"SSH_CONNECTION": "1 2 3 4"}, clear=True),
              patch.object(clipboard, "daemon_path", side_effect=AssertionError("Package must not be checked"))):
            with self.assertRaisesRegex(ValueError, "bridge"):
                clipboard.paste_image()
        self.run_mock.assert_not_called()

    @contextlib.contextmanager
    def local_daemon(self, *, exits=False):
        """Fake laptop daemon: serves the socket path paste_image() hands to _daemon."""
        package = self.root / "daemon-cli.js"
        package.touch()
        child = unittest.mock.Mock()
        child.poll.return_value = 1 if exits else None
        state = {}
        servers = contextlib.ExitStack()

        def spawn(daemon, local_socket, token):
            self.assertEqual(daemon, package)
            state["socket"] = local_socket
            if not exits:
                servers.enter_context(self.bridge(token=token, path=local_socket))
            return child

        with (servers, patch.object(clipboard, "daemon_path", return_value=package),
              patch.object(clipboard, "_daemon", side_effect=spawn) as daemon,
              patch.object(clipboard, "_stop") as stop):
            yield state, daemon
        stop.assert_called_once_with(child)
        self.assertFalse(state["socket"].parent.exists())

    def test_local_pane_without_bridge_uses_laptop_daemon(self):
        with (patch.dict(os.environ, {}, clear=True), self.local_daemon() as (state, daemon),
              patch.object(clipboard, "PASTE_IMAGE_DIR", self.output),
              contextlib.redirect_stdout(io.StringIO()) as stdout):
            self.assertEqual(clipboard.paste_image(), 0)
        daemon.assert_called_once()
        self.assertEqual(Path(stdout.getvalue().strip()).read_bytes(), PNG)
        self.run_mock.assert_not_called()

    def test_tmux_pane_without_bridge_falls_back_to_local(self):
        with (patch.dict(os.environ, {"TMUX": "/private/socket,123,0", "TMUX_PANE": "%4"}, clear=True),
              patch("letee.tmux.tmux_executable", return_value="/bundled/tmux"),
              patch.object(clipboard.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "")),
              self.local_daemon(), patch.object(clipboard, "PASTE_IMAGE_DIR", self.output),
              contextlib.redirect_stdout(io.StringIO()) as stdout):
            self.assertEqual(clipboard.paste_image(), 0)
        self.assertEqual(Path(stdout.getvalue().strip()).read_bytes(), PNG)

    def test_local_paste_requires_package(self):
        with (patch.dict(os.environ, {}, clear=True),
              patch.object(clipboard, "daemon_path", return_value=self.root / "missing.js"),
              patch.object(clipboard, "_daemon", side_effect=AssertionError("Must not spawn"))):
            with self.assertRaisesRegex(ValueError, "ssh-paste-image package"):
                clipboard.paste_image()

    def test_local_daemon_that_exits_early_is_reported_and_stopped(self):
        with patch.dict(os.environ, {}, clear=True), self.local_daemon(exits=True):
            with self.assertRaisesRegex(ValueError, "Local clipboard daemon failed to start"):
                clipboard.paste_image()

    def test_socket_errors_are_reported_without_traceback_or_stdout(self):
        for failure in (ValueError("No clipboard bridge"), ConnectionRefusedError("Bridge disconnected"),
                        FileNotFoundError("Bridge socket is missing"), TimeoutError("Image paste timed out")):
            with (self.subTest(failure=failure), patch.object(clipboard, "paste_image", side_effect=failure),
                  contextlib.redirect_stderr(io.StringIO()) as stderr,
                  contextlib.redirect_stdout(io.StringIO()) as stdout):
                self.assertEqual(cli.main(["paste-image"]), 1)
                self.assertIn("image paste failed", stderr.getvalue())
                self.assertNotIn("Traceback", stderr.getvalue())
                self.assertEqual(stdout.getvalue(), "")

    def test_each_explicit_paste_rereads_rotated_connection_metadata(self):
        with patch.object(clipboard, "PASTE_IMAGE_DIR", self.output), contextlib.redirect_stdout(io.StringIO()) as stdout:
            for index, token in enumerate((TOKEN, "b" * 64)):
                with self.bridge(token=token, name=f"b-{index:016x}.sock"):
                    self.assertEqual(clipboard.paste_image(), 0)
        paths = [Path(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual(len(set(paths)), 2)
        self.assertTrue(all(path.read_bytes() == PNG for path in paths))

    def test_supported_mime_types_use_expected_extensions(self):
        for mime, extension in {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif"}.items():
            with self.subTest(mime=mime), self.bridge(image_response(mime=mime)):
                self.assertEqual(clipboard._request_paste_image(self.directory), (PNG, extension))

    def test_invalid_response_envelopes_and_payloads_are_rejected(self):
        responses = [[], None, {"version": 2, "ok": True, "payload": image_response()["payload"]},
                     {"version": True, "ok": True, "payload": image_response()["payload"]},
                     {"version": 1, "ok": 1, "payload": image_response()["payload"]},
                     {"version": 1, "ok": False, "error": "Clipboard daemon failed: " + TOKEN},
                     {"version": 1, "ok": True}, {"version": 1, "ok": True, "payload": []},
                     {"version": 1, "ok": True, "payload": {"kind": "text", "text": "PRIVATE_CLIPBOARD_SENTINEL"}},
                     image_response(kind="files"), image_response(mime="text/plain"),
                     image_response(mime=[]), image_response(mime={}), image_response(dataBase64=None)]
        for response in responses:
            with self.subTest(response=response), self.bridge(raw=(json.dumps(response) + "\n").encode()):
                with self.assertRaises(ValueError) as error:
                    clipboard._request_paste_image(self.directory)
                self.assertNotIn("PRIVATE_CLIPBOARD_SENTINEL", str(error.exception))
                self.assertNotIn(TOKEN, str(error.exception))

    def test_malformed_json_is_sanitized(self):
        for wire in (b'{"PRIVATE_CLIPBOARD_SENTINEL":\n', b'\xff\n'):
            with self.subTest(wire=wire), self.bridge(raw=wire):
                with self.assertRaises(ValueError) as error:
                    clipboard._request_paste_image(self.directory)
                self.assertNotIn("PRIVATE_CLIPBOARD_SENTINEL", str(error.exception))
                self.assertNotIsInstance(error.exception, json.JSONDecodeError)

    def test_base64_must_be_canonical_and_match_integer_byte_length(self):
        invalid = [image_response(b"x", dataBase64=value) for value in ("", "eA", "eA===", "eA==\n", "eB==", "!!!!")]
        invalid += [image_response(b"x", byteLength=value) for value in (0, 2, -1, "1", True, 1.0)]
        for response in invalid:
            with self.subTest(response=response), self.bridge(response):
                with self.assertRaises(ValueError):
                    clipboard._request_paste_image(self.directory)

    def test_image_size_limit_includes_decoded_and_encoded_lengths(self):
        with patch.object(clipboard, "PASTE_MAX_BYTES", 16):
            with self.bridge(image_response(b"x" * 16), max_bytes=16):
                self.assertEqual(clipboard._request_paste_image(self.directory), (b"x" * 16, "png"))
            for response in (image_response(b"x" * 17), image_response(b"x" * 19),
                             image_response(b"x", byteLength=17)):
                with self.subTest(response=response), self.bridge(response, max_bytes=16):
                    with self.assertRaises(ValueError):
                        clipboard._request_paste_image(self.directory)

    def test_eof_without_newline_and_oversized_frame_are_rejected(self):
        with patch.object(clipboard, "PASTE_MAX_BYTES", 16):
            for wire in (json.dumps(image_response(b"x")).encode(), b" " * 100000 + b"\n"):
                with self.subTest(size=len(wire)), self.bridge(raw=wire, max_bytes=16):
                    with self.assertRaises(ValueError):
                        clipboard._request_paste_image(self.directory)

    def test_total_deadline_expires_for_both_idle_and_trickled_replies(self):
        with patch.object(clipboard, "PASTE_TIMEOUT", 0.15):
            for options in ({"delay": 1}, {"interval": 0.03}):
                with self.subTest(options=options), self.bridge(**options):
                    started = time.monotonic()
                    with self.assertRaises(TimeoutError):
                        clipboard._request_paste_image(self.directory)
                    self.assertLess(time.monotonic() - started, 0.6, "Timeout restarted for each incoming byte")

    def test_metadata_requires_private_regular_owned_file(self):
        self.write_metadata(self.directory / "s.sock")
        self.metadata.chmod(0o644)
        with self.assertRaises(ValueError):
            clipboard._metadata(self.metadata)
        self.metadata.chmod(0o600)
        with patch.object(clipboard.os, "getuid", return_value=os.getuid() + 1):
            with self.assertRaises(ValueError):
                clipboard._metadata(self.metadata)
        target = self.directory / "real.json"
        self.metadata.rename(target)
        self.metadata.symlink_to(target)
        with self.assertRaises((OSError, ValueError)):
            clipboard._metadata(self.metadata)
        self.metadata.unlink()
        self.metadata.mkdir(mode=0o700)
        with self.assertRaises((OSError, ValueError)):
            clipboard._metadata(self.metadata)

    def test_metadata_size_is_bounded_even_with_valid_json_prefix(self):
        self.write_metadata(self.directory / "s.sock")
        self.metadata.write_text(self.metadata.read_text() + " " * 4096)
        with self.assertRaises(ValueError):
            clipboard._metadata(self.metadata)

    def test_metadata_json_errors_and_invalid_tokens_are_sanitized(self):
        for text in ('{"PRIVATE_METADATA_SENTINEL":', '[]', *(
                json.dumps({"socketPath": "/unused", "token": token}) for token in (None, [], "a" * 63, "A" * 64))):
            self.metadata.write_text(text)
            self.metadata.chmod(0o600)
            with self.subTest(text=text), self.assertRaises(ValueError) as error:
                clipboard._metadata(self.metadata)
            self.assertNotIn("PRIVATE_METADATA_SENTINEL", str(error.exception))
            self.assertNotIsInstance(error.exception, json.JSONDecodeError)

    def test_socket_path_must_be_canonical_direct_child_owned_unix_socket(self):
        real = self.directory / "b-0123456789abcdef.sock"
        bound = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(bound.close)
        bound.bind(str(real))
        link = self.directory / "link.sock"
        link.symlink_to(real)
        regular = self.directory / "file.sock"
        regular.touch()
        nested = self.directory / "nested"
        nested.mkdir(mode=0o700)
        outside = self.root / "outside.sock"
        other = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(other.close)
        other.bind(str(outside))
        for path in (str(link), str(regular), str(nested / "s.sock"), str(outside),
                     str(self.directory) + "/../bridge/" + real.name, str(self.directory) + "/./" + real.name, real.name, [], None):
            with self.subTest(path=path):
                self.metadata.write_text(json.dumps({"socketPath": path, "token": TOKEN}))
                self.metadata.chmod(0o600)
                with self.assertRaises(ValueError):
                    clipboard._request_paste_image(self.directory)
        original = Path.lstat

        def foreign_socket(path, *args, **kwargs):
            info = original(path, *args, **kwargs)
            if path == real:
                values = list(info)
                values[4] = os.getuid() + 1
                return os.stat_result(values)
            return info

        self.write_metadata(real)
        with patch.object(Path, "lstat", foreign_socket):
            with self.assertRaises(ValueError):
                clipboard._request_paste_image(self.directory)

    def test_bridge_accepts_aliased_temp_root_but_rejects_symlinked_bridge_parent(self):
        real = self.root / "real"
        (real / "letee-paste" / "key").mkdir(mode=0o700, parents=True)
        (self.root / "alias").symlink_to(real)
        self.directory = self.root / "alias" / "letee-paste" / "key"
        self.metadata = self.directory / "connection.json"
        with self.bridge():
            self.assertEqual(clipboard._request_paste_image(self.directory), (PNG, "png"))
        (real / "link").symlink_to(real / "letee-paste")
        for directory in (real / "link" / "key", Path(str(real / "letee-paste") + "/../letee-paste/key")):
            with self.subTest(directory=directory), self.assertRaises(ValueError):
                clipboard._request_paste_image(directory)

    def test_output_directory_rejects_permissive_mode_symlink_and_foreign_owner(self):
        self.output.mkdir(mode=0o755)
        with patch.object(clipboard, "PASTE_IMAGE_DIR", self.output):
            with self.assertRaises(ValueError):
                clipboard._save_pasted_image(PNG, "png")
            self.output.chmod(0o700)
            with patch.object(clipboard.os, "getuid", return_value=os.getuid() + 1):
                with self.assertRaises(ValueError):
                    clipboard._save_pasted_image(PNG, "png")
        link = self.root / "linked-images"
        link.symlink_to(self.output)
        with patch.object(clipboard, "PASTE_IMAGE_DIR", link):
            with self.assertRaises(ValueError):
                clipboard._save_pasted_image(PNG, "png")
        self.assertEqual(list(self.output.iterdir()), [])

    def test_saving_image_never_overwrites_existing_files_or_follows_symlinks(self):
        self.output.mkdir(mode=0o700)
        target = self.root / "untouched"
        target.write_bytes(b"keep")
        existing = self.output / "existing.png"
        existing.write_bytes(b"existing")
        (self.output / "linked.png").symlink_to(target)
        with patch.object(clipboard, "PASTE_IMAGE_DIR", self.output):
            first = clipboard._save_pasted_image(PNG, "png")
            second = clipboard._save_pasted_image(PNG, "png")
        self.assertNotEqual(first, second)
        for path in (first, second):
            self.assertEqual(path.parent, self.output)
            self.assertTrue(stat.S_ISREG(path.lstat().st_mode))
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(path.read_bytes(), PNG)
        self.assertEqual(existing.read_bytes(), b"existing")
        self.assertEqual(target.read_bytes(), b"keep")
