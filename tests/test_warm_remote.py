import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch

from letee import warm_remote as remote


class WarmRemoteTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.base = ['tmux', '-S', str(self.root / 'server')]
        self.message = dict(attachment='a' * 32, launch='b' * 32)
        self.identity = f'100\t999\t{self.base[2]}\t$1'
        self.row = f'{os.getpid()}\t/dev/pts/4\t{self.identity}\t@2\t%3\twork'
        self.rows = '55\t/dev/pts/5\t' + self.identity + '\t@2\t%3\twork\n' + self.row
        self.calls = []
        (self.root / 'rendezvous').mkdir()
        self.enterContext(patch.object(remote, '_root', return_value=self.root / 'rendezvous'))
        self.enterContext(patch.object(remote, 'paste_root', return_value=self.root))
        self.enterContext(patch.object(remote, '_tmux', side_effect=self.tmux))
        self.enterContext(patch.object(os, 'ttyname', return_value='/dev/pts/4'))
        self.exec = self.enterContext(patch.object(os, 'execvpe'))
        self.addCleanup(remote.close)
        self.attach()

    def tmux(self, base, *args):
        self.assertEqual(base, self.base)
        self.calls.append(args)
        if args[0] == 'display-message':
            return self.identity + '\t\twork'
        if args[0] == 'list-clients':
            return self.rows
        if args[0] == 'list-panes':
            return '$1\t@7\t%8'
        if args[0] == 'select-window':
            self.rows = self.rows.replace('@2\t%3', '@7\t%8')
        return ''

    def attach(self, paste='1'):
        remote.attach(self.message['attachment'], 'work', json.dumps(self.base), 'exec tmux', paste)

    def call(self, op, **fields):
        if op == 'prepare':
            digit = '2' if self.message['attachment'] == 'c' * 32 else '1'
            fields['socket_name'] = 'b-' + digit * 16 + '.sock'
        return remote.handle({**self.message, 'op': op, **fields})

    def verify(self, **fields):
        return self.call('verify', session='work', **fields)['ok']

    def test_pins_exact_client_and_server_lifetime(self):
        self.assertTrue(self.verify())
        for old, new in [('100', '101'), ('999', '998'), ('$1', '$2'), ('work', 'other'),
                         ('/dev/pts/4', '/dev/pts/5'), (self.base[2], '/another')]:
            with self.subTest(old=old):
                self.rows = self.row.replace(old, new)
                self.assertFalse(self.verify(launch=os.urandom(16).hex()))
        self.rows = self.row + '\n' + self.row
        self.assertFalse(self.verify(launch='f' * 32))

    def test_exact_selection_and_membership(self):
        self.assertTrue(self.verify(session_id='$1', socket_path=self.base[2], window_id='@7', pane_id='%8'))
        self.assertIn(('select-window', '-t', '$1:@7', ';', 'select-pane', '-t', '$1:@7.%8'), self.calls)
        self.assertFalse(self.verify(launch='c' * 32, window_id='@7', pane_id='%9'))
        self.assertFalse(self.verify(launch='d' * 32, session_id='$2'))
        self.assertFalse(self.verify(launch='e' * 32, socket_path='/another'))

    def test_release_during_membership_check_prevents_selection(self):
        def cancel_during_check(base, *args):
            if args[0] == 'list-panes':
                self.call('release')
            return self.tmux(base, *args)
        with patch.object(remote, '_tmux', side_effect=cancel_during_check):
            self.assertFalse(self.verify(window_id='@7', pane_id='%8'))
        self.assertFalse(any(call[0] == 'select-window' for call in self.calls))
        self.assertFalse(self.verify())

    def test_superseded_verify_keeps_unread_rendezvous_record(self):
        (self.root / 'rendezvous' / self.message['attachment']).unlink()
        sleep, results = remote.time.sleep, {}
        def run(launch):
            results[launch] = self.verify(launch=launch)
        newer = threading.Thread(target=run, args=('c' * 32,))
        def supersede_before_next_poll(seconds):
            # The record lands and a newer verify replaces the visit before the first one polls again.
            if not newer.is_alive() and not results:
                self.attach()
                newer.start()
                while remote._terminals[self.message['attachment']].visit.launch != 'c' * 32:
                    sleep(.001)
            sleep(seconds)
        with patch.object(remote.time, 'sleep', side_effect=supersede_before_next_poll):
            run('b' * 32)
            newer.join(5)
        self.assertEqual(results, {'b' * 32: False, 'c' * 32: True})

    def test_foreground_lease_recreates_directory_and_cleans_exact_publication(self):
        self.assertTrue(self.verify())
        directory = Path(self.call('prepare')['directory'])
        directory.rmdir()
        self.assertEqual(self.call('prepare')['directory'], str(directory))
        path = directory / ('b-' + '1' * 16 + '.sock')
        sock = self.enterContext(socket.socket(socket.AF_UNIX))
        sock.bind(str(path))
        fields = dict(socket=str(path), token='1' * 64)
        self.assertTrue(self.call('publish', **fields)['ok'])
        metadata = directory / 'connection.json'
        self.assertEqual(metadata.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(metadata.read_text()), dict(socketPath=str(path), token=fields['token']))
        self.assertTrue(self.call('release')['ok'])
        self.assertFalse(metadata.exists())
        self.assertFalse(path.exists())
        self.assertFalse(self.call('publish', **fields)['ok'])
        self.assertTrue(self.verify(launch='c' * 32))
        self.call('release')
        self.assertEqual(self.call('prepare', launch='c' * 32)['directory'], str(directory))

    def test_release_cleans_only_reserved_socket_before_publication(self):
        self.assertTrue(self.verify())
        directory = Path(self.call('prepare')['directory'])
        reserved = directory / ('b-' + '1' * 16 + '.sock')
        other = directory / ('b-' + '2' * 16 + '.sock')
        for path in (reserved, other):
            self.enterContext(socket.socket(socket.AF_UNIX)).bind(str(path))
        self.assertFalse(self.call('publish', socket=str(other), token='1' * 64)['ok'])
        self.call('release')
        self.assertFalse(reserved.exists())
        self.assertTrue(other.exists())

    def test_same_server_handoff_and_stale_release(self):
        self.assertTrue(self.verify())
        directory = Path(self.call('prepare')['directory'])
        def forward(digit):
            path = directory / ('b-' + digit * 16 + '.sock')
            sock = self.enterContext(socket.socket(socket.AF_UNIX))
            sock.bind(str(path))
            return dict(socket=str(path), token=digit * 64)
        first = forward('1')
        self.assertTrue(self.call('publish', **first)['ok'])
        old = self.message.copy()
        self.message = dict(attachment='c' * 32, launch='d' * 32)
        self.attach()
        self.assertTrue(self.verify())
        self.assertEqual(self.call('prepare')['directory'], str(directory))
        second = forward('2')
        self.assertFalse(self.call('publish', **second)['ok'])
        self.assertTrue(self.call('release', **old)['ok'])
        self.assertTrue(self.call('publish', **second)['ok'])
        self.call('drop', **old)
        self.assertTrue(Path(second['socket']).exists())
        remote.close()
        self.assertFalse(Path(second['socket']).exists())
        self.assertFalse((directory / 'connection.json').exists())

    def test_replacement_during_cold_attach_cannot_inherit_early_key(self):
        self.rows = self.row.replace('$1', '$2')
        self.assertFalse(self.verify())
        self.assertFalse(self.call('prepare')['ok'])

    def test_new_session_gets_early_shell_local_directory_without_secrets(self):
        self.message['attachment'] = 'd' * 32
        with patch.object(remote, '_early_paste', return_value=('d' * 32, '')):
            with patch.dict(os.environ, PI_PASTE_TOKEN='secret', PI_PASTE_SOCKET='socket'):
                self.attach()
        shell, argv, env = self.exec.call_args.args
        self.assertEqual(argv, [shell, '-c', f"PI_PASTE_DIR={self.root / ('d' * 32)}; exec tmux"])
        self.assertFalse(set(env).intersection({'PI_PASTE_DIR', 'PI_PASTE_TOKEN', 'PI_PASTE_SOCKET'}))
        self.assertTrue(self.verify())
        self.assertEqual(self.call('prepare')['directory'], str(self.root / ('d' * 32)))

    def test_slow_preparation_cannot_authorize_superseded_launch(self):
        self.assertTrue(self.verify())
        entered, resume = threading.Event(), threading.Event()
        results = []
        def pause(path):
            entered.set()
            resume.wait(2)
            return path
        with patch.object(remote, 'private_directory', side_effect=pause):
            worker = threading.Thread(target=lambda: results.append(self.call('prepare')))
            worker.start()
            try:
                self.assertTrue(entered.wait(1))
                self.assertTrue(self.verify(launch='d' * 32))
            finally:
                resume.set()
                worker.join(2)
        self.assertEqual(results, [{'ok': False}])

    def test_disabled_paste_and_invalid_input(self):
        self.message['attachment'] = 'c' * 32
        self.attach('0')
        self.assertTrue(self.verify())
        self.assertFalse(self.call('prepare')['ok'])
        self.assertFalse(self.call('verify', attachment='../bad')['ok'])
        self.assertFalse(self.call('publish', socket='/tmp/other', token='t')['ok'])
        self.assertFalse(self.call('unknown')['ok'])
