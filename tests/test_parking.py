import unittest
from unittest.mock import patch

from letee import cockpit, operations, parking
from letee.names import PaneTarget, Target


class ParkingTests(unittest.TestCase):
    def test_membership_and_stale_generation(self):
        rows = [f'cockpit\t1\t%1\t%2\t%{n}\t55\t0\t54\told\tssh:h:a\tkey\t0\t80\t24\t.' for n in (1, 2)]
        entries = []
        self.assertEqual(parking.snapshot(rows, entries), '%2')
        self.assertEqual(entries, [])
        rows[1] = rows[1].replace('cockpit', 'park')
        self.assertIsNone(parking.snapshot(rows, entries))

    def test_rows_filters_floating_panes(self):
        self.out.return_value = 'a\nb\n'
        self.assertEqual(parking.rows(), ['a', 'b'])
        args = self.out.call_args.args
        self.assertEqual(args[args.index('-f') + 1], '#{!=:#{pane_floating_flag},1}')

    def test_promotion_ignores_floating_popup_when_finding_right_pane(self):
        # With Find open, next-3.9 resolves {right} to the floating popup.
        self.out.side_effect = ['%3\t999\t0\tlaunch\t1', '%3']
        with patch.object(parking.tmux, 'tmux'), self.assertRaises(SystemExit):
            self.exchange([self.a, self.b], '%2', Target('ssh', 'b', 'h'))
        verify, recover = (c.args for c in self.out.call_args_list)
        self.assertIn(f"list-panes -t letee:cockpit -f '{parking.RIGHT}'", verify[-1])
        self.assertNotIn('{right}', verify[-1])
        self.assertEqual(recover[:5], ('list-panes', '-t', 'letee:cockpit', '-f', parking.RIGHT))

    def test_cockpit_stays_valid_while_popup_is_open(self):
        # next-3.9 lists the Find popup as a floating pane; tmux drops it when -f is passed.
        rows = [f'cockpit\t1\t%1\t%2\t%{n}\t55\t0\t\t\t\t\t0\t80\t24\t.' for n in (1, 2, 9)]
        self.out.side_effect = lambda *args, **_: '\n'.join(rows[:2] if '-f' in args else rows)
        self.assertEqual(cockpit.right_pane(), '%2')
        cockpit.require_cockpit()

    def test_lru_reserves_foreground_and_groups_aliases(self):
        entries = [parking.Entry(f'%{n}', 'a' * 32, f'ssh:{host}:s', key, n, '123')
                   for n, (host, key) in enumerate([('a', 'x'), ('b', 'y'), ('alias', 'x'), ('c', 'z')])]
        self.assertEqual(parking.victims(entries, 'x', 3, 2), entries[:2])
        self.assertEqual(parking.victims(entries, '', 0, 0), entries)

    def setUp(self):
        self.a = parking.Entry('%2', 'a' * 32, 'ssh:h:a', 'key', 10, '123')
        self.b = parking.Entry('%3', 'b' * 32, 'ssh:h:b', 'key', 11, '124')
        self.enterContext(patch.object(parking.config, 'load_hosts', return_value=['h']))
        self.enterContext(patch.object(parking, 'settings', return_value=''))
        self.enterContext(patch.object(parking, 'key', side_effect=lambda master: 'key' if master else ''))
        self.control = self.enterContext(patch.object(parking, 'control', return_value=True))
        self.out = self.enterContext(patch.object(parking.tmux, 'out'))

    def exchange(self, entries, right, target, launch='launch', **fields):
        return parking.exchange(entries, right, target, target.host, launch, lambda slot: 'markers', fields, reuse=True)

    def test_remote_local_remote_uses_disposable_slot_then_restores_physical_pane(self):
        self.out.side_effect = ['%4', '%4\t0\t1\told\t1', '%2\t123\t0\tlaunch\t1']
        self.assertEqual(self.exchange([self.a], '%2', Target('local', 'work')), ('%4', False))
        self.assertEqual(self.exchange([self.a], '%4', Target('ssh', 'a', 'h')), ('%2', True))
        new_window = self.out.call_args_list[0].args
        self.assertEqual(new_window[new_window.index('-t') + 1], 'letee:')
        self.assertNotEqual(new_window[-1], '', 'tmux empty panes corrupt nested redraws after respawn')
        self.assertIn('swap-pane -Z -s %4 -t %2', self.out.call_args_list[1].args[-1])
        self.assertIn('kill-pane -t %4', self.out.call_args.args[-1])
        self.assertEqual([c.args for c in self.control.call_args_list],
                         [(self.a.attachment, op) for op in ('park', 'arm', 'resume')])

    def test_direct_swap_and_exact_selection_after_commit(self):
        self.out.side_effect = ['%3\t124\t0\tone\t1', '%2\t123\t0\ttwo\t1']
        entries = [self.a, self.b]
        self.assertEqual(self.exchange(entries, '%2', Target('ssh', 'b', 'h'), 'one'), ('%3', True))
        fields = dict(window_id='@2', pane_id='%9', session_id='$1', socket_path='/sock')
        self.assertEqual(self.exchange(entries, '%3', Target('ssh', 'a', 'h'), 'two', **fields), ('%2', True))
        self.control.assert_called_with(self.a.attachment, 'resume', launch='two', **fields)
        for call in self.out.call_args_list:
            self.assertIn('swap-pane -Z', call.args[-1])
            self.assertNotIn('kill-pane', call.args[-1])
        self.assertEqual([c.args[1] for c in self.control.call_args_list], ['arm', 'park', 'resume'] * 2)

    def test_same_target_and_detached_commit(self):
        self.out.return_value = '%2\t123\t0\tlaunch\t0'
        self.assertEqual(self.exchange([self.a], '%2', Target('ssh', 'a', 'h')), ('%2', True))
        self.assertNotIn('swap-pane', self.out.call_args.args[-1])
        self.control.assert_called_with(self.a.attachment, 'detach', launch='launch')

    def test_unverified_outgoing_is_never_parked(self):
        self.control.return_value = False
        self.assertEqual(self.exchange([self.a], '%2', Target('local', 'work')), ('%2', False))
        self.out.assert_not_called()

    def test_partial_swap_fails_closed_and_reconciles_actual_slot(self):
        self.out.side_effect = ['%3\t999\t0\tlaunch\t1', '%3']
        with patch.object(parking.tmux, 'tmux') as command, self.assertRaises(SystemExit):
            self.exchange([self.a, self.b], '%2', Target('ssh', 'b', 'h'))
        command.assert_called_once_with('set-option', '-t', 'letee', '@letee_right_pane', '%3', check=False)
        self.control.assert_called_with(self.b.attachment, 'shutdown', launch='launch')
        self.assertNotIn('resume', [c.args[1] for c in self.control.call_args_list])

    def test_failed_new_window_reverifies_visible_relay(self):
        self.out.side_effect = OSError
        with self.assertRaises(OSError):
            self.exchange([self.a], '%2', Target('local', 'work'))
        self.control.assert_called_with(self.a.attachment, 'restore')

    def test_finder_preserves_exact_ids_and_skips_cold_validation_on_hit(self):
        pane = PaneTarget(Target('ssh', 'a', 'h'), '@4', '%8', '/sock', session_id='$2')
        def lookup(*, entries=None):
            if entries is not None:
                entries.append(self.a)
            return '%2'
        with (patch.object(cockpit, 'right_pane', side_effect=lookup),
              patch.object(parking, 'candidate', return_value=True),
              patch.object(cockpit.sessions, 'validate_destination') as validate,
              patch.object(cockpit.sessions, 'warm_master', return_value='/master'),
              patch.object(operations, '_state', return_value={'launch': '', 'invalidated': []}),
              patch.object(operations.config, 'save_operations') as save):
            self.out.side_effect = lambda *args: '%2\t123\t0\t' + save.call_args.args[0]['launch'] + '\t1'
            operations.navigate(pane, attach_command=lambda: self.fail('prepared cold command'),
                                agent_id='agent', session_id='$2', socket_path='/sock')
            validate.assert_not_called()
            self.control.assert_called_with(self.a.attachment, 'resume', launch=save.call_args.args[0]['launch'],
                                            session_id='$2', socket_path='/sock', window_id='@4', pane_id='%8')
            self.assertIn('@letee_current_agent agent', self.out.call_args.args[-1])
            operations.navigate(pane, session_id='$2', socket_path='/sock',
                                attach_command='cold', cancelled=lambda: True)
            save.assert_called_once()

    def test_host_removal_evicts_only_parked_entries_and_revokes_the_foreground(self):
        def read(_rows, entries):
            entries.extend([self.a, self.b])
            return self.a.pane
        with (patch.object(parking, 'snapshot', side_effect=read),
              patch.object(parking.config, 'load_hosts', return_value=[]),
              patch.object(parking, 'evict') as evict, patch.object(parking.tmux, 'tmux')):
            parking.reconcile()
        evict.assert_called_once_with(self.b)
        self.control.assert_called_once_with(self.a.attachment, 'disable')

    def test_warm_return_does_not_prepare_or_respawn(self):
        target = Target('ssh', 'a', 'h')
        entry = parking.Entry('%3', 'a' * 32, target.format(), 'key', 10, '123')
        def lookup(*, entries=None):
            if entries is not None:
                entries.append(entry)
            return '%2'
        with (patch.object(cockpit, 'right_pane', side_effect=lookup),
              patch.object(cockpit.sessions, 'warm_master', return_value='/master'),
              patch.object(parking, 'control', return_value=True) as control,
              patch.object(cockpit.tmux, 'out', return_value='%3\t123\t0\tlaunch\t1'),
              patch.object(cockpit.tmux, 'tmux') as command):
            cockpit.switch(target, lambda: self.fail('cold preparation'), launch_id='launch')
        self.assertEqual([c.args[1] for c in control.call_args_list], ['arm', 'resume'])
        self.assertNotIn('respawn-pane', str(command.call_args_list))
