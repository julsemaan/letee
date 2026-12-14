import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from uuid import uuid4

from letee import broker


# Run the real remote dispatcher with an in-memory handler, never SSH or tmux.
_REMOTE = '''
import os, sys, time, json, types
from letee import broker

def record(op):
    with open(sys.argv[1], 'a') as log:
        print(json.dumps(op), file=log)

def handle(message):
    record(message)
    if message['op'] == 'wait':
        if not released.wait(3):
            raise ValueError('verification blocked')
    if message['op'] == 'verify':
        released.set()
    if message['op'] == 'error':
        raise ValueError('sensitive details')
    if message['op'] == 'crash':
        os._exit(1)
    return {'pid': os.getpid(), 'launch': message['launch']}

import threading
released = threading.Event()
sys.modules['letee.warm_remote'] = types.SimpleNamespace(handle=handle, close=lambda: record('close'))
record('start')
sys.exit(broker.serve())
'''


def message(attachment, op):
    return {'attachment': attachment, 'op': op, 'launch': uuid4().hex}


class BrokerTests(unittest.TestCase):
    def setUp(self):
        self.log = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'events'
        self.ssh = self.enterContext(patch('letee.sessions.ssh_command', return_value=(sys.executable, '-c', _REMOTE, str(self.log))))
        self.key = (uuid4().hex, 'host', '/private/master')
        self.a, self.b = uuid4().hex, uuid4().hex

    def wait_for(self, event, count=1):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if self.log.exists():
                events = [json.loads(line) for line in self.log.read_text().splitlines()]
                if events.count(event) >= count:
                    return events
            time.sleep(.01)
        self.fail(f'missing {event}')

    def test_aliases_share_channel_and_concurrent_requests_are_correlated(self):
        alias = (self.key[0], 'alias', self.key[2])
        slow, fast = message(self.a, 'wait'), message(self.b, 'verify')
        with broker.lease(*self.key, self.a):
            with broker.lease(*alias, self.b), ThreadPoolExecutor() as pool:
                first = pool.submit(broker.request, *self.key, slow)
                self.wait_for(slow)
                reply = broker.request(*alias, fast)
                self.assertEqual(reply['launch'], fast['launch'])
                self.assertEqual(first.result(), {'pid': reply['pid'], 'launch': slow['launch']})
            self.wait_for({'op': 'drop', 'attachment': self.b, 'launch': self.b})
            self.assertEqual(broker.request(*self.key, message(self.a, 'verify'))['pid'], reply['pid'])
        events = self.wait_for('close')
        self.assertEqual(events.count('start'), 1)
        self.assertIn({'op': 'drop', 'attachment': self.a, 'launch': self.a}, events)
        self.assertIn('-T', self.ssh.call_args.args)
        self.assertIn('warm-control', self.ssh.call_args.args[-1])

    def test_distinct_cockpits_do_not_share_leases(self):
        other = (uuid4().hex, *self.key[1:])
        with broker.lease(*self.key, self.a), broker.lease(*other, self.b):
            with self.assertRaises(OSError):
                broker.request(*other, message(self.a, 'verify'))
            self.assertNotEqual(broker.request(*self.key, message(self.a, 'verify'))['pid'],
                                broker.request(*other, message(self.b, 'verify'))['pid'])
        self.wait_for('close', 2)

    def test_timeout_and_handler_failure_do_not_poison_later_requests(self):
        with broker.lease(*self.key, self.a):
            slow = message(self.a, 'wait')
            with self.assertRaises(TimeoutError):
                broker.request(*self.key, slow, timeout=.1)
            self.wait_for(slow)
            with self.assertRaises(OSError) as exc:
                broker.request(*self.key, message(self.a, 'error'))
            self.assertNotIn('sensitive', str(exc.exception))
            verify = message(self.a, 'verify')
            self.assertEqual(broker.request(*self.key, verify)['launch'], verify['launch'])
        self.wait_for('close')

    def test_lease_close_drops_without_waiting_for_pending_requests(self):
        slow = message(self.a, 'wait')
        with broker.lease(*self.key, self.a):
            with self.assertRaises(TimeoutError):
                broker.request(*self.key, slow, timeout=.1)
            self.wait_for(slow)
        closed = time.monotonic()
        self.wait_for({'op': 'drop', 'attachment': self.a, 'launch': self.a})
        # The fake remote holds `wait` for 3s, so a drop queued behind it would be late.
        self.assertLess(time.monotonic() - closed, 1.5)
        self.wait_for('close')

    def test_relay_crash_releases_only_its_lease(self):
        with broker.lease(*self.key, self.a):
            # This child has no SSH command available, even if the broker dies.
            script = '''
import os, sys
from unittest.mock import patch
from letee import broker
with patch.object(broker, '_start', side_effect=AssertionError), broker.lease(*sys.argv[1:]):
    os._exit(0)
'''
            subprocess.run([sys.executable, '-c', script, *self.key, self.b], check=True, timeout=5)
            self.wait_for({'op': 'drop', 'attachment': self.b, 'launch': self.b})
            broker.request(*self.key, message(self.a, 'verify'))
        self.wait_for('close')

    def test_wrong_launch_reply_fails_closed(self):
        fake = '''
import sys, json
frame = json.loads(sys.stdin.readline())
print(json.dumps(dict(v=1, id=frame['id'], attachment=frame['message']['attachment'],
                      launch='stale', result={'ok': True})), flush=True)
'''
        self.ssh.return_value = (sys.executable, '-c', fake)
        with broker.lease(*self.key, self.a), self.assertRaises(OSError):
            broker.request(*self.key, message(self.a, 'verify'))

    def test_helper_exit_fails_pending_request(self):
        with broker.lease(*self.key, self.a):
            with self.assertRaises(OSError):
                broker.request(*self.key, message(self.a, 'crash'))
        self.assertEqual(self.ssh.call_count, 1)

    def test_rejects_invalid_identity_and_oversize_messages_before_connect(self):
        for invalid in [message('bad', 'verify'), message(self.a, 'x' * 100000),
                        {**message(self.a, 'verify'), 'launch': None}]:
            with self.assertRaises(ValueError):
                broker.request(*self.key, invalid)
        self.ssh.assert_not_called()
