"""The SSH tab reconnects by itself after a lost connection, without opening SSH."""
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import MagicMock, patch

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dalftui import ssh as picker
from dalftui import reconnect
from dalftui.linux import ssh_picker as linux_ssh
from dalftui.reconnect import Action, Attempt, End, ReconnectPolicy
from dalftui.windows import ssh as windows_ssh

UNSET = picker.UNSET_PROBE_VALUE
ALL_UNSET = {'serveraliveinterval': UNSET, 'serveralivecountmax': UNSET,
             'connecttimeout': UNSET, 'escapechar': '~'}


class FakeTerminal:
    """Records titles and countdowns; keys come from a list, then none."""
    def __init__(self, clock, keys=()):
        self.clock = clock
        self.keys = list(keys)
        self.titles = []
        self.resets = 0
        self.waits = []

    def set_terminal_title(self, title):
        self.titles.append(title)

    def reset_terminal_modes(self):
        self.resets += 1

    @contextmanager
    def key_reader(self):
        def read(timeout):
            self.waits.append(timeout)
            if self.keys:
                key = self.keys.pop(0)
                if isinstance(key, BaseException):
                    raise key
                return key
            self.clock.now += timeout
            return None
        yield read


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def session(status, lasted):
    return Attempt(End.SESSION, status, lasted)


FAILED = Attempt(End.FAILED, 1)


class ReconnectPolicyTests(unittest.TestCase):
    """The rules alone: no ssh, terminal, clock or mock."""
    @staticmethod
    def decide(*steps, interactive=True):
        """Feed (attempt, overhead) steps to a new window; return the decisions.

        Going on after ASK or GIVE_UP is the user answering r."""
        policy, decisions = ReconnectPolicy(), []
        for attempt, overhead in steps:
            decision = policy.after(attempt, overhead, interactive=interactive)
            decisions.append(decision.delay or decision.action)
        return decisions

    def until_it_asks(self, attempt, overhead):
        """Lose a session, then repeat attempt; return the waits and the seconds outside sessions."""
        policy, waits, outside = ReconnectPolicy(), [], 0
        decision = policy.after(session(255, 60), 0)
        while decision.action is Action.RECONNECT:
            self.assertLess(len(waits), 100, 'the automatic attempts are not bounded')
            waits.append(decision.delay)
            outside += decision.delay + overhead
            decision = policy.after(attempt, overhead)
        self.assertIs(decision.action, Action.GIVE_UP)
        self.assertEqual(decision.failures, len(waits))
        # Answering r gives a full budget again.
        self.assertEqual(policy.after(FAILED, 0), reconnect.Decision(Action.RECONNECT, 5))
        return waits, outside

    def test_one_attempt(self):
        cancelled, invalid = Attempt(End.CANCELLED, 130), Attempt(End.INVALID, 1)
        for attempt, first, later in (
                (session(0, 600), Action.CLOSE, Action.CLOSE),
                (session(0, 1), Action.CLOSE, Action.CLOSE),
                (session(255, 10), 3, 5),
                (session(255, 9.9), Action.ASK, 5),
                (session(255, 180), 3, 3),
                (session(23, 600), Action.ASK, Action.ASK),
                # The remote shell's own 130 is not a Ctrl+C here.
                (session(130, 5), Action.ASK, Action.ASK),
                (FAILED, Action.ASK, 5),
                (invalid, Action.ASK, Action.ASK),
                (cancelled, Action.CLOSE, Action.ASK)):
            with self.subTest(attempt=attempt):
                self.assertEqual(self.decide((attempt, 0)), [first])
                self.assertEqual(self.decide((session(255, 60), 0), (attempt, 0)), [3, later])

    def test_without_a_terminal_it_asks(self):
        self.assertEqual(self.decide((session(255, 600), 0), interactive=False), [Action.ASK])

    def test_nothing_reconnects_by_itself_before_a_stable_session(self):
        self.assertEqual(self.decide((FAILED, 0), (FAILED, 0), (session(255, 2), 0), (session(255, 60), 0),
                                     (FAILED, 0)),
                         [Action.ASK, Action.ASK, Action.ASK, 5, 10])

    def test_only_a_long_session_or_the_user_starts_the_waits_over(self):
        lost = (session(255, 60), 0)
        self.assertEqual(self.decide(lost, (FAILED, 0), (session(255, 179), 0), (session(255, 180), 0)),
                         [3, 5, 10, 3])
        self.assertEqual(self.decide(lost, (FAILED, 0), (session(23, 5), 0), (FAILED, 0)),
                         [3, 5, Action.ASK, 5])

    def test_a_long_session_also_starts_the_budget_over(self):
        # 200 + 150 s of failed attempts would exceed one budget.
        self.assertEqual(self.decide((session(255, 60), 0), (FAILED, 200), (session(255, 180), 0), (FAILED, 150)),
                         [3, 5, 3, 5])

    def test_the_waits_and_slow_attempts_share_one_budget(self):
        # A refused connection, an unreachable host, a login prompt nobody answers until
        # the server's 120 s limit, and a server that stalls until the preparation deadline.
        for overhead, attempts, seconds in ((0, 12, 278), (15, 8, 278), (121, 3, 381), (192, 2, 392)):
            with self.subTest(overhead=overhead):
                waits, outside = self.until_it_asks(FAILED, overhead)
                self.assertEqual((len(waits), outside), (attempts, seconds))
        for overhead in range(0, reconnect.SLEPT_SECONDS, 7):
            waits, outside = self.until_it_asks(FAILED, overhead)
            # Only the attempt that was running when the budget ended exceeds it.
            self.assertLessEqual(outside, reconnect.RECONNECT_BUDGET_SECONDS + overhead)

    def test_time_in_a_session_is_not_spent_but_its_attempts_stay_bounded(self):
        # An unstable network that keeps dropping sessions after two minutes.
        waits, _ = self.until_it_asks(session(255, 130), 0)
        self.assertEqual(len(waits), 12)

    def test_a_sleep_during_an_attempt_is_not_spent_but_its_attempt_counts(self):
        # 3 + 200 + 5 + 10 + 15 + 20 s are spent; the eight hours are not.
        self.assertEqual(self.decide((session(255, 60), 0), (FAILED, 200), (FAILED, 8 * 3600), (FAILED, 15)),
                         [3, 5, 10, 20])
        # Attempts that only look like a sleep, on a very slow computer, still end.
        for overhead in (reconnect.SLEPT_SECONDS, 8 * 3600):
            waits, _ = self.until_it_asks(FAILED, overhead)
            self.assertEqual(len(waits), 12)
        # The longest attempt that is possible without a sleep is spent.
        waits, _ = self.until_it_asks(FAILED, 210)
        self.assertEqual(len(waits), 2)


class ReconnectTests(unittest.TestCase):
    def connect(self, sessions, *, observed=None, keys=(), answers=('',), tty=True,
                prepared=True, keepalive='', mode='normal', check=None, cleanup_effect=None,
                clock=None):
        """Run connect() with each session given as (status, seconds) or an exception.

        A session entry that is an exception is raised by prepare instead, after
        the seconds given with it, if any.
        """
        clock = clock or Clock()
        terminal = FakeTerminal(clock, keys)
        sessions = list(sessions)
        calls = {'run': [], 'prepare': [], 'bridges': []}

        settings = picker.SshSettings('alice', {} if observed is None else dict(observed))

        def bridge(*_args):
            number = len(calls['bridges'])
            created = MagicMock(name=f'bridge-{number}')
            directory = f'/tmp/dalftui-bridge-{number}'
            created.configure_mock(remote_directory=directory,
                                   remote_owner_file=directory + '/claim.owner',
                                   remote_token_file=directory + '/token',
                                   remote_socket=directory + '/editor.sock',
                                   forward_spec=directory + '/editor.sock:127.0.0.1:4000')
            calls['bridges'].append(created)
            return created

        def prepare(*args, **kwargs):
            calls['prepare'].append((args, kwargs))
            error, seconds = sessions[0] if isinstance(sessions[0], tuple) else (sessions[0], 0)
            if isinstance(error, BaseException):
                sessions.pop(0)
                clock.now += seconds
                raise error
            return prepared

        def run(command, **_kwargs):
            calls['run'].append(command)
            status, seconds = sessions.pop(0)
            clock.now += seconds
            return subprocess.CompletedProcess(command, status)

        output, errors = io.StringIO(), io.StringIO()
        prompt = MagicMock(side_effect=list(answers))
        with (patch.object(picker, 'configured_settings', return_value=settings) as lookup,
              patch.object(picker, 'EditorBridge', side_effect=bridge),
              patch.object(picker, 'prepare_editor_credentials', side_effect=prepare),
              patch.object(picker, 'cleanup_editor_bridge', side_effect=cleanup_effect) as cleanup,
              patch.object(picker.subprocess, 'run', side_effect=run),
              patch.object(picker.time, 'monotonic', clock),
              patch.object(picker, 'local_terminal', return_value=terminal),
              patch.object(picker, 'stdin_is_terminal', return_value=tty),
              patch.object(picker, 'saved_checks',
                           return_value=[picker.SavedCheck('health', 'true')]),
              patch.dict(os.environ, {picker.KEEPALIVE_ENV: keepalive}),
              patch('builtins.input', prompt),
              redirect_stdout(output), redirect_stderr(errors)):
            status = picker.connect('prod', 'tcp', mode=mode, check=check)
        self.assertEqual(sessions, [], 'not every scripted session ran')
        # Reconnecting reuses what the one resolution before the first attempt saw.
        lookup.assert_called_once_with('prod')
        return types.SimpleNamespace(status=status, output=output.getvalue(), errors=errors.getvalue(),
                                     terminal=terminal, prompt=prompt, cleanup=cleanup, **calls)

    @staticmethod
    def script(command):
        return command[-1]

    @staticmethod
    def added_options(command):
        """The -o options that connect() put right after -t."""
        index, options = command.index('-t') + 1, []
        while command[index] == '-o':
            options += command[index:index + 2]
            index += 2
        return options

    def test_a_lost_long_session_reconnects_by_itself_with_a_new_bridge(self):
        result = self.connect([(255, 600), (0, 30)], observed=ALL_UNSET)
        self.assertEqual(result.status, 0)
        result.prompt.assert_not_called()
        self.assertEqual(len(result.bridges), 2)
        self.assertIsNot(result.bridges[0], result.bridges[1])
        # Each attempt prepares and cleans up its own bridge, once.
        self.assertEqual([call.args[2] for call in result.cleanup.call_args_list], result.bridges)
        self.assertEqual([args[2] for args, _ in result.prepare], result.bridges)
        for bridge, command in zip(result.bridges, result.run):
            self.assertEqual(command[command.index('-R') + 1], bridge.forward_spec)
        self.assertIn('\nConnection to prod lost.\n', result.output)
        self.assertIn('Tip: when a session freezes, press Enter, then ~. to end it at once.',
                      result.output)
        self.assertIn('If prod runs tmux, the session is resumed; otherwise a new shell opens.',
                      result.output)
        self.assertIn('press q here to close the window.', result.output)
        self.assertIn('\rReconnecting in 3 s \N{EM DASH} Enter: now, q: close ', result.output)
        self.assertIn('\rReconnecting in 1 s', result.output)
        self.assertIn('Reconnecting to prod …\n', result.output)
        self.assertEqual(result.output.count('Connecting to prod …\n'), 1)
        self.assertEqual(sum(result.terminal.waits), 3)
        # The dead session's title and terminal modes are restored.
        self.assertEqual(result.terminal.titles, ['alice@prod', 'alice@prod'])
        self.assertEqual(result.terminal.resets, 1)
        # The same tab key reaches both attempts; only the second is a reconnect.
        first, second = (self.script(command) for command in result.run)
        key = first.split('dalftui_tab_key=', 1)[1][:16]
        self.assertRegex(key, r'\A[0-9a-f]{16}\Z')
        self.assertIn(f'dalftui_tab_key={key}', second)
        self.assertNotIn('dalftui_reconnect=1', first)
        self.assertIn('dalftui_reconnect=1', second)

    def test_enter_reconnects_at_once_and_q_closes(self):
        result = self.connect([(255, 60), (0, 30)], keys=['x', '\x1b[A', '\r'])
        self.assertEqual(result.status, 0)
        self.assertEqual(len(result.run), 2)
        self.assertLess(sum(result.terminal.waits), 3.01)
        for key in ('q', 'Q', '\x03', '\x04', KeyboardInterrupt()):
            with self.subTest(key=key):
                result = self.connect([(255, 60)], keys=[key])
                self.assertEqual(result.status, 255)
                self.assertEqual(len(result.run), 1)
                result.prompt.assert_not_called()

    def test_failed_reconnects_stop_after_the_budget_and_ask(self):
        # Scripted failures take no time, so only the waits count here.
        failures = 12
        result = self.connect([(255, 60)] + [RuntimeError('unreachable')] * 6 + [(255, 0)] * 6)
        self.assertEqual(round(sum(result.terminal.waits)), 3 + 5 + 10 + 20 + 8 * 30)
        self.assertEqual(result.status, 255)
        self.assertIn(f'Stopped reconnecting to prod after {failures} attempts.', result.output)
        self.assertIn('Could not reconnect to prod.', result.output)
        self.assertIn('unreachable', result.errors)
        result.prompt.assert_called_once_with('Press Enter to close, or r then Enter to reconnect: ')
        self.assertEqual(len(result.bridges), failures + 1)
        self.assertEqual(result.cleanup.call_count, failures + 1)

    def test_time_spent_preparing_and_cleaning_up_uses_the_budget(self):
        # An unreachable host: 10 s to give up connecting, then 5 s for the cleanup SSH.
        clock = Clock()

        def cleanup(*_args):
            clock.now += 5
        unreachable = [(RuntimeError('unreachable'), 10)] * 8
        result = self.connect([(255, 60), *unreachable], cleanup_effect=cleanup, clock=clock)
        self.assertIn('Stopped reconnecting to prod after 8 attempts.', result.output)
        # From the first countdown to the question; the first cleanup came before it.
        self.assertEqual(round(clock.now - 1000 - 60 - 5), 278)

    def test_time_in_short_reconnected_sessions_does_not_use_the_budget(self):
        result = self.connect([(255, 60)] + [(255, 130)] * 12)
        self.assertIn('Stopped reconnecting to prod after 12 attempts.', result.output)
        # Each of them did reconnect.
        self.assertNotIn('Could not reconnect', result.output)
        result.prompt.assert_called_once()

    def test_the_session_lasts_only_as_long_as_its_ssh(self):
        clock = Clock()

        def prepare(*_args, **_kwargs):
            clock.now += 60
            return False

        def run(command, **_kwargs):
            clock.now += 2
            return subprocess.CompletedProcess(command, 255)
        connection = picker.Connection('prod', 'alice', {}, 'tcp', {'host_label': 'alice@prod'},
                                       ALL_UNSET, FakeTerminal(clock))
        with (patch.object(picker, 'prepare_editor_credentials', side_effect=prepare),
              patch.object(picker.subprocess, 'run', side_effect=run),
              patch.object(picker.time, 'monotonic', clock)):
            # A slow login before a short session does not make that session stable.
            self.assertEqual(connection.attempt(True), session(255, 2))

    def test_ctrl_c_during_cleanup_still_reconnects_a_lost_session(self):
        # The frozen session took Ctrl+C as plain bytes; the next one reaches
        # the cleanup SSH that waits on the dead network.
        result = self.connect([(255, 60), (0, 5)], cleanup_effect=[KeyboardInterrupt(), None])
        self.assertEqual(result.status, 0)
        self.assertIn('Connection to prod lost.', result.output)
        self.assertEqual(len(result.bridges), 2)
        result.prompt.assert_not_called()
        # Interrupting the cleanup after a short session asks with its status.
        result = self.connect([(255, 2)], cleanup_effect=[KeyboardInterrupt()])
        self.assertEqual(result.status, 255)
        result.prompt.assert_called_once()

    def test_ctrl_c_cancels_until_ssh_exits_then_only_shortens_the_cleanup(self):
        cancelled, ended = Attempt(End.CANCELLED, 130), Attempt(End.SESSION, 255, 60)
        for moment, expected in (('prepare', cancelled), ('ssh', cancelled),
                                 ('close', ended), ('cleanup', ended)):
            for reconnecting in (False, True):
                with self.subTest(moment=moment, reconnecting=reconnecting):
                    clock = Clock()

                    def interrupt(now, moment=moment):
                        if now == moment:
                            raise KeyboardInterrupt

                    def run(command, clock=clock, interrupt=interrupt, **_kwargs):
                        interrupt('ssh')
                        clock.now += 60
                        return subprocess.CompletedProcess(command, 255)
                    bridge = MagicMock()
                    bridge.__enter__.return_value = bridge
                    bridge.__exit__.side_effect = lambda *_args, interrupt=interrupt: interrupt('close')
                    connection = picker.Connection('prod', 'alice', {}, 'tcp', {'host_label': 'alice@prod'},
                                                   ALL_UNSET, FakeTerminal(clock))
                    with (patch.object(picker, 'EditorBridge', return_value=bridge),
                          patch.object(picker, 'prepare_editor_credentials',
                                       side_effect=lambda *_args, interrupt=interrupt, **_kwargs:
                                       interrupt('prepare') or True),
                          patch.object(picker, 'ssh_command', return_value=['ssh']),
                          patch.object(picker.subprocess, 'run', side_effect=run),
                          patch.object(picker.time, 'monotonic', clock),
                          patch.object(picker, 'cleanup_editor_bridge',
                                       side_effect=lambda *_args, interrupt=interrupt:
                                       interrupt('cleanup')) as cleanup):
                        self.assertEqual(connection.attempt(reconnecting), expected)
                    cleanup.assert_called_once()

    def test_fast_failures_and_other_statuses_ask_and_keep_the_status(self):
        for sessions, status in (([(255, 2)], 255), ([(23, 600)], 23), ([(1, 1)], 1),
                                 ([RuntimeError('no bridge')], 1)):
            with self.subTest(sessions=sessions):
                result = self.connect(sessions)
                self.assertEqual(result.status, status)
                self.assertIn(f'\nSSH to prod ended with status {status}.\n', result.output)
                result.prompt.assert_called_once_with(
                    'Press Enter to close, or r then Enter to reconnect: ')
                self.assertEqual(result.terminal.waits, [])
                self.assertNotIn('Connection to prod lost', result.output)
        # A fast failure gives no tip; a long session that ended in 255 without a terminal does.
        self.assertNotIn('Tip:', self.connect([(255, 2)]).output)
        result = self.connect([(255, 600)], tty=False)
        self.assertIn('Tip:', result.output)
        result.prompt.assert_called_once()
        self.assertEqual(result.terminal.waits, [])

    def test_ctrl_c_or_end_of_input_at_the_prompt_close_with_the_status(self):
        for answer in (EOFError(), KeyboardInterrupt(), '', 'x'):
            with self.subTest(answer=answer):
                result = self.connect([(42, 1)], answers=[answer])
                self.assertEqual(result.status, 42)
                self.assertEqual(len(result.run), 1)

    def test_r_reconnects_from_the_prompt(self):
        result = self.connect([(255, 1), (0, 1)], answers=['r'], observed=ALL_UNSET)
        self.assertEqual(result.status, 0)
        self.assertEqual(len(result.bridges), 2)
        self.assertIn('dalftui_reconnect=1', self.script(result.run[1]))
        self.assertIn('ConnectTimeout=10', result.run[1])
        self.assertEqual(result.prepare[1][1]['ssh_options'],
                         ['-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=3', '-o', 'ConnectTimeout=10'])

    def test_status_zero_closes_without_a_prompt(self):
        result = self.connect([(0, 600)])
        self.assertEqual(result.status, 0)
        result.prompt.assert_not_called()
        self.assertEqual(result.terminal.resets, 0)

    def test_ctrl_c_while_a_reconnect_asks_for_a_password_returns_to_the_prompt(self):
        result = self.connect([(255, 60), KeyboardInterrupt(), (0, 5)], answers=['r'])
        self.assertEqual(result.status, 0)
        self.assertIn('SSH to prod ended with status 130.', result.output)
        self.assertEqual(result.cleanup.call_count, 3)
        # The first attempt keeps the usual meaning: cancel and close.
        result = self.connect([KeyboardInterrupt()])
        self.assertEqual(result.status, 130)
        result.prompt.assert_not_called()

    def test_keepalive_and_reconnect_timeout_only_for_unset_options(self):
        cases = (
            (ALL_UNSET, '', ['-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=3'],
             ['-o', 'ConnectTimeout=10']),
            (dict(ALL_UNSET, serveraliveinterval='0', connecttimeout='4'), 'on',
             ['-o', 'ServerAliveCountMax=3'], []),
            (dict(ALL_UNSET, serveralivecountmax='5'), ' Off', [], ['-o', 'ConnectTimeout=10']),
            # Without probed values (as from a replaced configured_settings), nothing is added.
            (None, '', [], []),
        )
        for observed, setting, keepalive, timeout in cases:
            with self.subTest(observed=observed, setting=setting):
                result = self.connect([(255, 60), (0, 5)], observed=observed, keys=['\r'],
                                      keepalive=setting)
                first, second = result.run
                self.assertEqual(self.added_options(first), keepalive)
                self.assertEqual(self.added_options(second), keepalive + timeout)
                # Preparation logs in first, so it has the session's keepalives; only a reconnect
                # also bounds it as a whole.
                self.assertEqual(result.prepare[0][1]['ssh_options'], keepalive)
                self.assertIsNone(result.prepare[0][1]['deadline'])
                self.assertEqual(result.prepare[1][1]['ssh_options'], keepalive + timeout)
                self.assertEqual(result.prepare[1][1]['deadline'], picker.RECONNECT_PREPARE_SECONDS)

    def test_a_preparation_past_its_deadline_is_stopped_and_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / 'terminated'
            # Stands in for an ssh whose login succeeded and whose remote preparation stalls.
            stalled = [sys.executable, '-c', 'import signal, sys, time\n'
                       f'signal.signal(signal.SIGTERM, lambda *_: (open({str(marker)!r}, "w").close(), sys.exit(1)))\n'
                       'sys.stdin.read()\ntime.sleep(60)\n']
            started = time.monotonic()
            with self.assertRaisesRegex(RuntimeError, 'took longer than 0.5 s'):
                picker.run_with_deadline(stalled, b'token\n', None, 0.5)
            self.assertLess(time.monotonic() - started, 10)
            if sys.platform != 'win32':  # Windows has no SIGTERM handler: terminate() ends the process.
                self.assertTrue(marker.exists(), 'ssh got no chance to restore the terminal')
        self.assertEqual(picker.run_with_deadline([sys.executable, '-c', 'import sys; sys.exit(len(sys.stdin.read()))'],
                                                  b'token\n', None, 30), 6)

    @unittest.skipIf(sys.platform == 'win32', 'Windows ends the tree with taskkill /T, without SIGTERM')
    def test_a_stopped_preparation_also_stops_what_ssh_started(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / 'proxy-terminated'
            # A ProxyJump ssh still asking for the jump host's password when the deadline ends.
            proxy = ('import signal, sys, time\n'
                     f'signal.signal(signal.SIGTERM, lambda *_: (open({str(marker)!r}, "w").close(), sys.exit(1)))\n'
                     'time.sleep(60)\n')
            outer = ('import subprocess, sys, time\n'
                     f'subprocess.Popen([sys.executable, "-c", {proxy!r}])\n'
                     'sys.stdin.read()\ntime.sleep(60)\n')
            with self.assertRaisesRegex(RuntimeError, 'took longer than'):
                picker.run_with_deadline([sys.executable, '-c', outer], b'token\n', None, 1)
            for _ in range(50):
                if marker.exists():
                    break
                time.sleep(0.1)
            self.assertTrue(marker.exists(), 'the proxy child kept running')

    def test_a_reconnect_whose_preparation_stalls_counts_down_again(self):
        stalled = RuntimeError('Preparing the VS Code bridge on the SSH server took longer than 180 s.')
        result = self.connect([(255, 60), stalled, (0, 5)], keys=['\r', '\r'])
        self.assertEqual(result.status, 0)
        self.assertIn('took longer than 180 s', result.errors)
        self.assertEqual(len(result.prepare), 3)

    def test_modes_describe_what_a_reconnect_opens(self):
        check = 'health'
        for mode, text in (('plain', 'Reconnecting opens a new shell on prod.'),
                           ('check', 'Reconnecting reruns the health check, then opens a new shell.'),
                           ('ops', 'Reconnecting opens a new ops session on prod.')):
            with self.subTest(mode=mode):
                result = self.connect([(255, 60), (0, 5)], keys=['\r'], mode=mode, check=check)
                self.assertIn(text, result.output)
                self.assertNotIn('dalftui_tab_key', self.script(result.run[1]))
                self.assertEqual(result.status, 0)

    def test_without_a_bridge_reconnects_do_not_clean_up(self):
        result = self.connect([(255, 60), (0, 5)], keys=['\r'], prepared=False)
        self.assertEqual(result.status, 0)
        result.cleanup.assert_not_called()
        self.assertNotIn('-R', result.run[1])

    def test_escape_sequence_follows_the_configured_escape_character(self):
        for value, expected in (('~', '~.'), ('%', '%.'), ('none', None),
                                ('\\^A', 'Ctrl+A, then .'), ('^]', 'Ctrl+], then .')):
            with self.subTest(value=value):
                self.assertEqual(picker.escape_sequence({'escapechar': value}), expected)
        self.assertEqual(picker.escape_sequence({}), '~.')
        result = self.connect([(255, 60)], observed=dict(ALL_UNSET, escapechar='none'), keys=['q'])
        self.assertNotIn('Tip:', result.output)
        self.assertNotIn('also reconnects', result.output)


class ConfigurationProbeTests(unittest.TestCase):
    def setUp(self):
        if not shutil.which(picker.ssh_executable()):
            self.skipTest('OpenSSH is not installed')
        temporary = tempfile.TemporaryDirectory(prefix='dalftui-ssh-probe-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        if sys.platform == 'win32':
            windows_ssh.secure_ssh_directory(self.root)
        self.config = self.root / 'config'
        self.system = self.root / 'ssh_config'

    def probe(self, user_config, system_config=None):
        self.config.write_text(user_config, encoding='utf-8')
        if system_config is None:
            self.system.unlink(missing_ok=True)
        else:
            self.system.write_text(system_config, encoding='utf-8')
        with (patch.object(picker, 'SSH_CONFIG', self.config),
              patch.object(picker, 'system_ssh_config', return_value=self.system)):
            settings = picker.configured_settings('vm-alias')
            self.assertEqual(picker.configured_login('vm-alias'), settings.user)
        return settings

    def test_each_option_is_probed_separately_and_explicit_values_win(self):
        user, observed = self.probe('Host vm-alias\n    User alice\n    ServerAliveInterval 0\n')
        self.assertEqual(user, 'alice')
        self.assertEqual(observed['serveraliveinterval'], '0')
        self.assertEqual(observed['serveralivecountmax'], UNSET)
        self.assertEqual(observed['connecttimeout'], UNSET)
        self.assertEqual(picker.keepalive_options(observed, {}), ['-o', 'ServerAliveCountMax=3'])
        _, observed = self.probe('Host *\n    ServerAliveCountMax 7\n    ConnectTimeout 4\n'
                                 '    EscapeChar none\n')
        self.assertEqual(picker.keepalive_options(observed, {}), ['-o', 'ServerAliveInterval=15'])
        self.assertEqual(picker.unset_options(observed, (picker.RECONNECT_TIMEOUT_OPTION,)), [])
        self.assertIsNone(picker.escape_sequence(observed))

    def test_system_configuration_sets_options_but_never_the_user(self):
        user, observed = self.probe('Host vm-alias\n    HostName 127.0.0.1\n',
                                    'Host *\n    User bob\n    ServerAliveInterval 30\n')
        self.assertIsNone(user)
        self.assertEqual(observed['serveraliveinterval'], '30')
        self.assertEqual(observed['serveralivecountmax'], UNSET)
        # A system file that this probe cannot read never prevents connecting.
        user, observed = self.probe('Host vm-alias\n    User alice\n', 'NotAnOption yes\n')
        self.assertEqual(user, 'alice')
        self.assertEqual(observed['serveraliveinterval'], UNSET)

    def test_a_system_file_that_cannot_be_checked_is_skipped(self):
        self.config.write_text('Host vm-alias\n    User alice\n', encoding='utf-8')
        system = MagicMock()
        system.is_file.side_effect = PermissionError('denied')
        system.__fspath__ = MagicMock(side_effect=PermissionError('denied'))
        with (patch.object(picker, 'SSH_CONFIG', self.config),
              patch.object(picker, 'system_ssh_config', return_value=system)):
            user, observed = picker.configured_settings('vm-alias')
        self.assertEqual(user, 'alice')
        self.assertEqual(observed['serveraliveinterval'], UNSET)

    def test_settings_return_the_first_pass_values_directly(self):
        settings = self.probe('Host vm-alias\n    User alice\n    ConnectTimeout 4\n'
                              '    EscapeChar %\n')
        self.assertIsInstance(settings, picker.SshSettings)
        self.assertEqual(settings.user, 'alice')
        self.assertEqual(dict(settings.observed), {
            'serveraliveinterval': UNSET, 'serveralivecountmax': UNSET,
            'connecttimeout': '4', 'escapechar': '%'})
        with self.assertRaises(TypeError):
            settings.observed['connecttimeout'] = '1'  # type: ignore[index]
        # No state survives between calls: a later host sees only its own values.
        self.assertEqual(self.probe('Host *\n    ConnectTimeout 9\n').observed['connecttimeout'], '9')

    def test_canonical_passes_keep_the_first_pass_values(self):
        # Without User on the first pass, the later passes decide it (unset here,
        # as no canonicalization happens), and the first pass's values still come back.
        settings = self.probe('Host vm-alias\n    ServerAliveInterval 0\n'
                              'Match canonical\n    User carol\n')
        self.assertIsNone(settings.user)
        self.assertEqual(settings.observed['serveraliveinterval'], '0')
        self.assertEqual(settings.observed['connecttimeout'], UNSET)

    def test_a_value_set_only_for_the_canonical_name_is_not_seen(self):
        _, observed = self.probe('CanonicalizeHostname yes\nHost vm-alias\n    HostName 127.0.0.1\n'
                                 '    User alice\nHost 127.0.0.1\n    ServerAliveInterval 5\n')
        self.assertEqual(observed['serveraliveinterval'], UNSET)


@unittest.skipIf(sys.platform == 'win32', 'POSIX terminals only')
class PosixKeyReaderTests(unittest.TestCase):
    def test_reads_keys_with_a_timeout_and_restores_the_terminal(self):
        import pty
        import termios
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        before = termios.tcgetattr(slave)
        # Read the echo like a real terminal would: on macOS, TCSADRAIN on
        # restore waits until the master side has read all pending output.
        def drain():
            try:
                while os.read(master, 1024):
                    pass
            except OSError:
                pass
        threading.Thread(target=drain, daemon=True).start()
        os.write(master, b'typed for a frozen session')
        stream = os.fdopen(os.dup(slave), 'r')
        self.addCleanup(stream.close)
        with patch.object(linux_ssh.sys, 'stdin', stream):
            with linux_ssh.key_reader() as read:
                self.assertFalse(termios.tcgetattr(slave)[3] & termios.ICANON)
                self.assertIsNone(read(0.05))
                os.write(master, b'q')
                self.assertEqual(read(1), 'q')
                os.write(master, b'\x1b[A')
                self.assertEqual(read(1), '\x1b[A')
        # macOS's kernel sets PENDIN itself when canonical mode returns.
        after = termios.tcgetattr(slave)
        after[3] &= ~getattr(termios, 'PENDIN', 0)
        self.assertEqual(after, before)

    def test_without_a_terminal_it_refuses(self):
        with patch.object(linux_ssh.sys, 'stdin', io.StringIO()):
            with self.assertRaises(OSError):
                with linux_ssh.key_reader():
                    pass

    def test_reset_writes_only_to_a_terminal(self):
        class Output(io.StringIO):
            def isatty(self):
                return True
        output = Output()
        with patch.object(linux_ssh.sys, 'stdout', output):
            linux_ssh.reset_terminal_modes()
        self.assertIn('\x1b[?1049l', output.getvalue())
        self.assertIn('\x1b[?25h', output.getvalue())
        output = io.StringIO()
        with patch.object(linux_ssh.sys, 'stdout', output):
            linux_ssh.reset_terminal_modes()
        self.assertEqual(output.getvalue(), '')


class WindowsKeyReaderTests(unittest.TestCase):
    def fake_console(self, keys):
        pending = list(keys)
        console = types.SimpleNamespace(kbhit=lambda: bool(pending), getwch=lambda: pending.pop(0))
        return console, pending

    def test_discards_typed_ahead_keys_and_skips_function_key_prefixes(self):
        console, pending = self.fake_console(['a', 'b'])
        stdin = MagicMock()
        stdin.isatty.return_value = True
        with (patch.dict(sys.modules, {'msvcrt': console}),
              patch.object(windows_ssh.sys, 'stdin', stdin),
              patch.object(windows_ssh.time, 'sleep')):
            with windows_ssh.key_reader() as read:
                self.assertEqual(pending, [])
                self.assertIsNone(read(0))
                pending.extend(['\xe0', 'H', 'q'])
                self.assertEqual(read(1), '')
                self.assertEqual(read(1), 'q')

    def test_without_a_console_it_refuses(self):
        console, _ = self.fake_console([])
        with (patch.dict(sys.modules, {'msvcrt': console}),
              patch.object(windows_ssh.sys, 'stdin', io.StringIO())):
            with self.assertRaises(OSError):
                with windows_ssh.key_reader():
                    pass

    def test_system_configuration_path_uses_program_data(self):
        data = Path(tempfile.gettempdir()).resolve()
        with patch.dict(os.environ, {'ProgramData': str(data)}):
            self.assertEqual(windows_ssh.system_config_path(), data / 'ssh/ssh_config')
        with patch.dict(os.environ, {'ProgramData': 'relative'}):
            self.assertEqual(windows_ssh.system_config_path(), Path('C:/ProgramData/ssh/ssh_config'))


if __name__ == '__main__':
    unittest.main()
