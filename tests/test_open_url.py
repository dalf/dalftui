"""The xdg-open stand-in on SSH servers: its helper, the shell shim and its PATH wiring.

The helper is checked with mocked tmux and bridge calls, then end to end on a
disposable tmux server whose attached client carries the bridge credentials,
answered by a fake bridge. The shim runs from a copied checkout with a fake
helper and a fake system xdg-open, so nothing opens on this computer.
"""
from contextlib import redirect_stderr
import errno
import io
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bridge_protocol import (
    LEGACY_URL_ERROR, OPEN_URL_ACTION, error_message, read_message, send_message,
    success_message,
)
from dalftui.linux import open_url, session_owner

SHIM = ROOT / 'dalftui/linux/path/xdg-open'
HELPER = ROOT / 'bin/open_url.py'
TOKEN = 'ab' * 32
OTHER_TOKEN = 'cd' * 32
URL = 'https://login.example.com/device?code=ABC-123'

# Record how it ran: one line with DALFTUI_XDG_OPEN ("self" when it names the
# shim this opener replaced by exec), then one per argument.
RECORDER = ('#!/bin/sh\n'
            'guard=${DALFTUI_XDG_OPEN-}; [ "$guard" != "$$" ] || guard=self\n'
            '{ printf "%s\\n" "env=$guard"; printf "arg=%s\\n" "$@"; } >> "$RECORD_FILE"\n'
            'exit "${FAKE_STATUS:-0}"\n')
# A system opener that opens the target again through xdg-open on PATH, once:
# directly like a wrapper script, or from a program it started, like a pager's
# or an editor's shell.
NESTING = ('#!/bin/sh\n'
           'if [ -z "${NESTED-}" ]; then\n'
           '    NESTED=1; export NESTED\n'
           '    if [ "$NEST" = direct ]; then xdg-open "$@"; exit $?; fi\n'
           '    /bin/sh -c \'xdg-open "$1"; exit $?\' sh "$@"; exit $?\n'
           'fi\n' + RECORDER.split('\n', 1)[1])
FAKE_HELPER = ('import os, sys\n'
               'with open(os.environ["HELPER_RECORD"], "a") as record:\n'
               '    record.write(repr(sys.argv[1:]) + "\\n")\n'
               'sys.exit(int(os.environ.get("HELPER_STATUS", "0")))\n')


def refused(errno_class, number):
    error = RuntimeError('Cannot reach local VS Code.')
    error.__cause__ = errno_class(number, os.strerror(number))
    return error


def run_helper(*args):
    stderr = io.StringIO()
    with redirect_stderr(stderr):
        status = open_url.main(list(args))
    return status, stderr.getvalue()


class HelperTests(unittest.TestCase):
    """open_url.main with the bridge client and tmux lookups mocked."""
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='dalftui-open-')
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.urls = patch('dalftui.vscode.open_url_request').start()
        self.folders = patch('dalftui.vscode.request').start()
        self.addCleanup(patch.stopall)

    def plain(self, **extra):
        env = {'DALFTUI_EDITOR_SOCKET': '/run/bridge', 'DALFTUI_EDITOR_TOKEN': TOKEN, **extra}
        return patch.dict(os.environ, env, clear=True)

    def in_tmux(self, clients, environments, starts=None):
        """A pane in session $1 whose clients have these environments, by PID."""
        pane_env = {'TMUX': '/tmp/tmux-1000/default,42,1', 'TMUX_PANE': '%3',
                    # Never used inside tmux: panes keep stale or no credentials.
                    'DALFTUI_EDITOR_SOCKET': '/stale', 'DALFTUI_EDITOR_TOKEN': OTHER_TOKEN}
        patch.dict(os.environ, pane_env, clear=True).start()
        patch.object(session_owner, 'pane_session', return_value='$1').start()
        patch.object(session_owner, 'list_clients', return_value=clients).start()
        patch('dalftui.linux.tmux_editor.client_environment',
              side_effect=lambda pid: dict(environments[pid])).start()
        patch.object(session_owner, 'process_start',
                     side_effect=starts or (lambda pid: 1000 + pid)).start()

    def test_plain_shell_sends_urls_with_its_own_credentials(self):
        with self.plain():
            self.assertEqual(run_helper(URL), (0, ''))
            self.assertEqual(run_helper('HTTP://example.com/'), (0, ''))
        self.assertEqual([call.args for call in self.urls.call_args_list],
                         [('/run/bridge', URL, TOKEN),
                          ('/run/bridge', 'HTTP://example.com/', TOKEN)])
        self.folders.assert_not_called()

    def test_directories_open_as_their_real_server_path(self):
        real = self.directory / 'project'
        real.mkdir()
        (self.directory / 'link').symlink_to(real, target_is_directory=True)
        previous = os.getcwd()
        os.chdir(self.directory)
        self.addCleanup(os.chdir, previous)
        with self.plain():
            self.assertEqual(run_helper('link'), (0, ''))
            self.assertEqual(run_helper('.'), (0, ''))
        expected = [('/run/bridge', os.path.realpath(real), TOKEN),
                    ('/run/bridge', os.path.realpath(self.directory), TOKEN)]
        self.assertEqual([call.args for call in self.folders.call_args_list], expected)
        self.urls.assert_not_called()

    def test_other_targets_are_left_to_the_system_opener_quietly(self):
        document = self.directory / 'notes.txt'
        document.write_text('x', encoding='utf-8')
        with self.plain():
            for target in (str(document), str(self.directory / 'missing'), 'mailto:me@example.com',
                           'file:///etc', 'ftp://example.com/', '--help'):
                with self.subTest(target=target):
                    self.assertEqual(run_helper(target), (open_url.NOT_HANDLED, ''))
            status, errors = run_helper(URL, URL)
        self.assertEqual(status, open_url.NOT_HANDLED)
        self.assertIn('Usage', errors)
        self.urls.assert_not_called()
        self.folders.assert_not_called()

    def test_local_urls_are_refused_with_a_device_code_hint(self):
        with self.plain():
            for url in ('http://localhost:8400/callback?code=1', 'http://127.0.0.1:9000/',
                        'http://[::1]/', 'http://192.168.1.10/', 'http://app.localhost/'):
                with self.subTest(url=url):
                    status, errors = run_helper(url)
                    self.assertEqual(status, open_url.NOT_HANDLED)
                    self.assertIn('device-code', errors)
        self.urls.assert_not_called()

    def test_invalid_web_urls_are_not_handled(self):
        with self.plain():
            status, errors = run_helper('https://user:secret@example.com/')
        self.assertEqual(status, open_url.NOT_HANDLED)
        self.assertIn('without credentials', errors)
        self.urls.assert_not_called()

    def test_no_bridge_in_a_plain_shell_is_left_to_the_system_opener_quietly(self):
        # Plain ssh, or a VS Code Remote-SSH terminal: the system xdg-open still works.
        with patch.dict(os.environ, {'SSH_CONNECTION': '10.0.0.1 1 10.0.0.2 22'}, clear=True):
            self.assertEqual(run_helper(URL), (open_url.NOT_HANDLED, ''))
            self.assertEqual(run_helper(str(self.directory)), (open_url.NOT_HANDLED, ''))
        self.urls.assert_not_called()
        self.folders.assert_not_called()

    def test_old_desktop_answer_becomes_an_update_hint_with_the_url(self):
        self.urls.side_effect = RuntimeError(LEGACY_URL_ERROR)
        with self.plain():
            status, errors = run_helper(URL)
        self.assertEqual(status, open_url.NOT_HANDLED)
        self.assertIn(open_url.UPDATE_HINT, errors)
        self.assertIn(URL, errors)
        self.assertNotIn(LEGACY_URL_ERROR, errors)

    def test_other_desktop_errors_are_reported_and_not_handled(self):
        self.urls.side_effect = RuntimeError('This connection opened 3 URLs in the last 10 seconds.')
        with self.plain():
            status, errors = run_helper(URL)
        self.assertEqual(status, open_url.NOT_HANDLED)
        self.assertIn('opened 3 URLs', errors)

    def test_tmux_uses_the_most_recent_client_of_the_pane_session(self):
        clients = [session_owner.Client(10, 100, 500, '$1', '/dev/pts/1'),
                   session_owner.Client(11, 200, 900, '$1', '/dev/pts/2'),
                   session_owner.Client(12, 300, 999, '$2', '/dev/pts/3')]
        environments = {
            10: {'DALFTUI_EDITOR_SOCKET': '/old', 'DALFTUI_EDITOR_TOKEN': TOKEN},
            11: {'DALFTUI_EDITOR_SOCKET': 'tcp:127.0.0.1:4000', 'DALFTUI_EDITOR_TOKEN': TOKEN},
            12: {'DALFTUI_EDITOR_SOCKET': '/other', 'DALFTUI_EDITOR_TOKEN': OTHER_TOKEN},
        }
        self.in_tmux(clients, environments)
        self.assertEqual(run_helper(URL), (0, ''))
        self.urls.assert_called_once_with('tcp:127.0.0.1:4000', URL, TOKEN)

    def test_tmux_escaped_client_sessions_match_the_pane_session(self):
        # tmux 3.4 escapes "$" in format output; pane_session already removes it.
        clients = [session_owner.Client(11, 200, 900, '\\$1', '/dev/pts/2'),
                   session_owner.Client(12, 300, 999, '\\$12', '/dev/pts/3')]
        environments = {
            11: {'DALFTUI_EDITOR_SOCKET': '/run/bridge', 'DALFTUI_EDITOR_TOKEN': TOKEN},
            12: {'DALFTUI_EDITOR_SOCKET': '/other', 'DALFTUI_EDITOR_TOKEN': OTHER_TOKEN},
        }
        self.in_tmux(clients, environments)
        self.assertEqual(run_helper(URL), (0, ''))
        self.urls.assert_called_once_with('/run/bridge', URL, TOKEN)

    def test_tmux_without_an_attached_client_is_not_handled(self):
        self.in_tmux([session_owner.Client(12, 300, 999, '$2', '/dev/pts/3')],
                     {12: {'DALFTUI_EDITOR_SOCKET': '/other', 'DALFTUI_EDITOR_TOKEN': TOKEN}})
        status, errors = run_helper(URL)
        self.assertEqual(status, open_url.NOT_HANDLED)
        self.assertIn('No terminal is attached', errors)
        self.urls.assert_not_called()

    def test_tmux_client_without_credentials_is_not_handled(self):
        self.in_tmux([session_owner.Client(10, 100, 500, '$1', '/dev/pts/1')], {10: {}})
        status, errors = run_helper(str(self.directory))
        self.assertEqual(status, open_url.NOT_HANDLED)
        self.assertIn('No dalftui editor bridge', errors)
        self.folders.assert_not_called()

    def test_tmux_errors_are_not_handled(self):
        self.in_tmux([], {})
        session_owner.pane_session.side_effect = session_owner.TmuxError('no server running')
        status, errors = run_helper(URL)
        self.assertEqual(status, open_url.NOT_HANDLED)
        self.assertIn('no server running', errors)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'process start times come from Linux /proc')
    def test_a_client_pid_reused_while_reading_is_rejected(self):
        starts = iter([5000, 7000])
        self.in_tmux([session_owner.Client(10, 100, 500, '$1', '/dev/pts/1')],
                     {10: {'DALFTUI_EDITOR_SOCKET': '/run/bridge', 'DALFTUI_EDITOR_TOKEN': TOKEN}},
                     starts=lambda pid: next(starts))
        status, errors = run_helper(URL)
        self.assertEqual(status, open_url.NOT_HANDLED)
        self.assertIn('closed', errors)
        self.urls.assert_not_called()

    def test_a_reconnect_that_replaced_the_bridge_is_retried_once(self):
        clients = [session_owner.Client(10, 100, 500, '$1', '/dev/pts/1')]
        environments = {10: {'DALFTUI_EDITOR_SOCKET': '/gone', 'DALFTUI_EDITOR_TOKEN': TOKEN},
                        11: {'DALFTUI_EDITOR_SOCKET': '/new', 'DALFTUI_EDITOR_TOKEN': OTHER_TOKEN}}
        self.in_tmux(clients, environments)

        def takeover(_delay):
            clients[:] = [session_owner.Client(11, 200, 900, '$1', '/dev/pts/2')]
        sleep = patch.object(open_url.time, 'sleep', side_effect=takeover).start()
        self.urls.side_effect = [refused(ConnectionRefusedError, errno.ECONNREFUSED), None]
        self.assertEqual(run_helper(URL), (0, ''))
        sleep.assert_called_once_with(open_url.RETRY_DELAY)
        self.assertEqual([call.args for call in self.urls.call_args_list],
                         [('/gone', URL, TOKEN), ('/new', URL, OTHER_TOKEN)])

    def test_an_unchanged_or_other_failure_is_not_retried(self):
        patch.object(open_url.time, 'sleep').start()
        with self.plain():
            self.urls.side_effect = refused(FileNotFoundError, errno.ENOENT)
            status, errors = run_helper(URL)
            self.assertEqual(self.urls.call_count, 1)
            self.urls.reset_mock()
            self.urls.side_effect = refused(PermissionError, errno.EACCES)
            self.assertEqual(run_helper(URL)[0], open_url.NOT_HANDLED)
            self.assertEqual(self.urls.call_count, 1)
        self.assertEqual(status, open_url.NOT_HANDLED)
        self.assertIn('Cannot reach local VS Code', errors)
        open_url.time.sleep.assert_called_once()

    def test_the_helper_never_runs_xdg_open(self):
        # Run the real launcher with a recording xdg-open first on PATH.
        tools = self.directory / 'tools'
        tools.mkdir()
        fake = tools / 'xdg-open'
        fake.write_text(RECORDER, encoding='utf-8')
        fake.chmod(0o755)
        record = self.directory / 'record'
        document = self.directory / 'file.txt'
        document.write_text('x', encoding='utf-8')
        env = {'PATH': f'{tools}{os.pathsep}{os.environ.get("PATH", "")}', 'RECORD_FILE': str(record),
               'DALFTUI_EDITOR_SOCKET': f'{self.directory / "missing.sock"}',
               'DALFTUI_EDITOR_TOKEN': TOKEN}
        for target in (URL, 'http://localhost/', str(self.directory), str(document), 'mailto:x@example.com'):
            with self.subTest(target=target):
                result = subprocess.run([sys.executable, str(HELPER), target], env=env,
                                        capture_output=True, text=True, timeout=30, check=False)
                self.assertEqual(result.returncode, open_url.NOT_HANDLED, result.stderr)
        self.assertFalse(record.exists())


class FakeBridge:
    """A desktop bridge on a Unix socket that records requests and answers them."""
    def __init__(self, test, path, response=None):
        self.path = str(path)
        self.response = response or success_message()
        self.requests = []
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(self.path)
        self.listener.listen(4)
        self.listener.settimeout(0.1)
        self.running = True
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()
        test.addCleanup(self.stop)

    def serve(self):
        while self.running:
            try:
                connection, _ = self.listener.accept()
            except OSError:
                continue
            with connection:
                connection.settimeout(5)
                self.requests.append(read_message(connection, deadline=time.monotonic() + 5))
                send_message(connection, self.response)

    def stop(self):
        self.running = False
        self.thread.join(5)
        self.listener.close()


@unittest.skipUnless(sys.platform.startswith('linux') and shutil.which('tmux'),
                     'client environments come from Linux /proc; tmux is required')
class TmuxClientTests(unittest.TestCase):
    """The helper in a pane of a disposable tmux server with a real attached client."""
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='dalftui-open-', dir='/tmp')
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        runtime = self.directory / 'run'
        runtime.mkdir(mode=0o700)
        self.env = dict(os.environ, HOME=str(self.directory), TMUX_TMPDIR=str(self.directory),
                        XDG_RUNTIME_DIR=str(runtime), SHELL='/bin/sh', TERM='xterm-256color', ENV='')
        for name in ('TMUX', 'TMUX_PANE', 'DALFTUI_EDITOR_SOCKET', 'DALFTUI_EDITOR_TOKEN',
                     'DALFTUI_XDG_OPEN', 'SSH_CONNECTION', 'SSH_CLIENT'):
            self.env.pop(name, None)
        from test_install import stop_private_tmux
        self.addCleanup(stop_private_tmux, ['tmux', '-f', '/dev/null'], self.env)

    def tmux(self, *args):
        return subprocess.run(['tmux', '-f', '/dev/null', *args], env=self.env, capture_output=True,
                              text=True, timeout=10, check=True).stdout

    def attach(self, credentials):
        from test_session_owner import Client
        client = Client(self, ['tmux', '-f', '/dev/null', 'attach-session', '-t', 'work'],
                        dict(self.env, **credentials))
        deadline = time.monotonic() + 10
        while not self.tmux('list-clients', '-t', 'work', '-F', '#{client_pid}').strip():
            if time.monotonic() > deadline:
                self.fail('the client did not attach')
            time.sleep(0.05)
        return client

    def run_in_pane(self, target):
        """Run the helper with the pane's TMUX and TMUX_PANE, and stale pane credentials."""
        pane = self.tmux('list-panes', '-t', 'work', '-F', '#{pane_id}').split()[0]
        tmux_value = self.tmux('display-message', '-p', '-t', pane,
                               '#{socket_path},#{pid},#{session_id}').strip()
        tmux_value = tmux_value.replace('\\', '').replace('$', '')
        env = dict(self.env, TMUX=tmux_value, TMUX_PANE=pane,
                   DALFTUI_EDITOR_SOCKET=f'{self.directory / "stale.sock"}',
                   DALFTUI_EDITOR_TOKEN=OTHER_TOKEN)
        return subprocess.run([sys.executable, str(HELPER), target], env=env, capture_output=True,
                              text=True, timeout=30, check=False)

    def test_pane_requests_use_the_attached_client_credentials(self):
        self.tmux('new-session', '-d', '-s', 'work', '-x', '80', '-y', '24')
        result = self.run_in_pane(URL)
        self.assertEqual(result.returncode, open_url.NOT_HANDLED)
        self.assertIn('No terminal is attached', result.stderr)

        bridge = FakeBridge(self, self.directory / 'bridge.sock')
        self.attach({'DALFTUI_EDITOR_SOCKET': f'{bridge.path}', 'DALFTUI_EDITOR_TOKEN': TOKEN})
        result = self.run_in_pane(URL)
        self.assertEqual((result.returncode, result.stderr), (0, ''))
        folder = self.directory / 'project'
        folder.mkdir()
        result = self.run_in_pane(str(folder))
        self.assertEqual((result.returncode, result.stderr), (0, ''))
        self.assertEqual(len(bridge.requests), 2)
        first, second = bridge.requests[0], bridge.requests[1]
        self.assertEqual((first['action'], first['url'], first['token']), (OPEN_URL_ACTION, URL, TOKEN))
        self.assertNotIn('folder', first)
        self.assertEqual((second['folder'], second['token']), (os.path.realpath(folder), TOKEN))
        self.assertNotIn('action', second)

    def test_old_desktop_answer_reaches_the_pane_as_an_update_hint(self):
        self.tmux('new-session', '-d', '-s', 'work', '-x', '80', '-y', '24')
        bridge = FakeBridge(self, self.directory / 'bridge.sock',
                            error_message(ValueError(LEGACY_URL_ERROR)))
        self.attach({'DALFTUI_EDITOR_SOCKET': f'{bridge.path}', 'DALFTUI_EDITOR_TOKEN': TOKEN})
        result = self.run_in_pane(URL)
        self.assertEqual(result.returncode, open_url.NOT_HANDLED)
        self.assertIn(open_url.UPDATE_HINT, result.stderr)
        self.assertIn(URL, result.stderr)


@unittest.skipIf(sys.platform == 'win32', 'the stand-in is a POSIX shell script')
class ShimTests(unittest.TestCase):
    """The shim from a copied checkout, reached through a link like ~/.config/dalftui."""
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='dalftui-shim-')
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        checkout = self.directory / 'checkout'
        (checkout / 'dalftui/linux/path').mkdir(parents=True)
        (checkout / 'bin').mkdir()
        shutil.copy2(SHIM, checkout / 'dalftui/linux/path/xdg-open')
        (checkout / 'bin/open_url.py').write_text(FAKE_HELPER, encoding='utf-8')
        (self.directory / 'link').symlink_to(checkout, target_is_directory=True)
        self.shim_directory = self.directory / 'link/dalftui/linux/path'
        # Only the commands the shim needs: no real xdg-open can answer.
        self.tools = self.directory / 'tools'
        self.tools.mkdir()
        for name in ('python3', 'readlink', 'dirname', 'basename', 'grep'):
            found = shutil.which(name)
            if not found:
                self.skipTest(f'{name} is required')
            (self.tools / name).symlink_to(found)
        self.system = self.directory / 'system'
        self.helper_record = self.directory / 'helper'
        self.system_record = self.directory / 'system-record'
        self.work = self.directory / 'work'
        (self.work / 'folder').mkdir(parents=True)
        (self.work / 'file.txt').write_text('x', encoding='utf-8')

    def fake_system(self, directory=None):
        directory = directory or self.system
        directory.mkdir(exist_ok=True)
        fake = directory / 'xdg-open'
        fake.write_text(RECORDER, encoding='utf-8')
        fake.chmod(0o755)

    def run_shim(self, *args, path=None, **extra):
        path = path or [self.shim_directory, self.system, self.tools]
        env = {'PATH': os.pathsep.join(map(str, path)), 'HELPER_RECORD': str(self.helper_record),
               'RECORD_FILE': str(self.system_record), **extra}
        result = subprocess.run(['xdg-open', *args], env=env, cwd=self.work, capture_output=True,
                                text=True, timeout=30, check=False)
        return result

    def helper_calls(self):
        if not self.helper_record.exists():
            return []
        return self.helper_record.read_text(encoding='utf-8').splitlines()

    def system_calls(self):
        if not self.system_record.exists():
            return []
        return self.system_record.read_text(encoding='utf-8').splitlines()

    def test_web_urls_and_directories_go_to_the_helper(self):
        self.fake_system()
        for target in (URL, 'HTTP://example.com/', 'folder', str(self.work / 'folder')):
            with self.subTest(target=target):
                self.assertEqual(self.run_shim(target).returncode, 0)
        self.assertEqual(self.helper_calls(), [repr([URL]), repr(['HTTP://example.com/']),
                                               repr(['folder']), repr([str(self.work / 'folder')])])
        self.assertEqual(self.system_calls(), [])

    def test_other_targets_go_to_the_next_xdg_open_with_the_guard(self):
        self.fake_system()
        for args in (['file.txt'], ['mailto:me@example.com'], ['ftp://example.com/'],
                     [URL, 'folder'], []):
            with self.subTest(args=args):
                self.system_record.unlink(missing_ok=True)
                result = self.run_shim(*args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.system_calls(), ['env=self', *[f'arg={arg}' for arg in args]]
                                 if args else ['env=self', 'arg='])
        self.assertEqual(self.helper_calls(), [])

    def test_unhandled_targets_fall_back_with_the_same_arguments_and_status(self):
        self.fake_system()
        result = self.run_shim(URL, HELPER_STATUS='3', FAKE_STATUS='4')
        self.assertEqual(result.returncode, 4)
        self.assertEqual(self.helper_calls(), [repr([URL])])
        self.assertEqual(self.system_calls(), ['env=self', f'arg={URL}'])

    def test_the_guard_skips_the_helper_only_for_the_system_opener_itself(self):
        self.system.mkdir()
        nesting = self.system / 'xdg-open'
        nesting.write_text(NESTING, encoding='utf-8')
        nesting.chmod(0o755)
        # A wrapper calling xdg-open again: the helper declined the target once.
        result = self.run_shim(URL, NEST='direct', HELPER_STATUS='3')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.helper_calls(), [repr([URL])])
        self.assertEqual(len(self.system_calls()), 2)
        # A program the opener started (vim gx, a pager's shell) reaches the desktop.
        self.helper_record.unlink()
        self.system_record.unlink()
        result = self.run_shim(URL, NEST='child', HELPER_STATUS='3')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.helper_calls(), [repr([URL]), repr([URL])])
        # An inherited guard from another process does not turn the stand-in off.
        self.helper_record.unlink()
        self.system_record.unlink()
        self.assertEqual(self.run_shim(URL, DALFTUI_XDG_OPEN='1').returncode, 0)
        self.assertEqual(self.helper_calls(), [repr([URL])])
        self.assertEqual(self.system_calls(), [])

    def test_without_a_system_xdg_open_the_arguments_are_printed(self):
        result = self.run_shim('file.txt', path=[self.shim_directory, self.tools])
        self.assertEqual((result.returncode, result.stderr), (3, 'file.txt\n'))
        result = self.run_shim(URL, path=[self.shim_directory, self.tools], HELPER_STATUS='3')
        self.assertEqual((result.returncode, result.stderr), (3, f'{URL}\n'))

    def test_itself_and_other_copies_are_never_the_system_opener(self):
        # The same directory twice, by its real path, and a second checkout's copy.
        other = self.directory / 'other'
        other.mkdir()
        shutil.copy2(SHIM, other / 'xdg-open')
        real = self.shim_directory.resolve()
        path = [self.shim_directory, real, other, self.tools]
        result = self.run_shim('file.txt', path=path)
        self.assertEqual((result.returncode, result.stderr), (3, 'file.txt\n'))
        self.fake_system()
        result = self.run_shim('file.txt', path=[*path[:-1], self.system, self.tools])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.system_calls(), ['env=self', 'arg=file.txt'])

    def test_the_shim_is_executable_and_alone_in_its_directory(self):
        self.assertEqual(os.listdir(SHIM.parent), ['xdg-open'])
        self.assertTrue(os.access(SHIM, os.X_OK))
        self.assertTrue(SHIM.read_text(encoding='utf-8').startswith('#!/bin/sh\n'))
        if shutil.which('git'):
            listed = subprocess.run(['git', 'ls-files', '-s', '--', str(SHIM)], cwd=ROOT,
                                    capture_output=True, text=True, timeout=10, check=False).stdout
            if listed:
                self.assertTrue(listed.startswith('100755 '), listed)


@unittest.skipIf(sys.platform == 'win32', 'bash loader')
class PromptPathTests(unittest.TestCase):
    """config/prompt.bash puts the shim directory first on PATH over SSH only, once."""
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='dalftui-prompt-')
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        (self.directory / 'home').mkdir()
        self.link = self.directory / 'dalftui'
        self.link.symlink_to(ROOT, target_is_directory=True)

    def shell_path(self, rc_lines, prefix=(), **extra):
        rc = self.directory / 'rc'
        rc.write_text('\n'.join(rc_lines) + '\n', encoding='utf-8')
        # Leave out mise and oh-my-posh, so the loader stops after the PATH change.
        path = [part for part in os.environ['PATH'].split(os.pathsep)
                if not (Path(part) / 'mise').exists() and not (Path(part) / 'oh-my-posh').exists()]
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(('MISE_', '__MISE', 'TMUX', 'SSH_'))}
        env.update(HOME=str(self.directory / 'home'), PATH=os.pathsep.join([*prefix, *path]), **extra)
        result = subprocess.run(['bash', '--noprofile', '--rcfile', str(rc), '-i', '-c', 'echo "$PATH"'],
                                env=env, capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip().split(os.pathsep)

    def test_ssh_shells_get_the_shim_directory_first_once(self):
        source = f'. {self.link}/config/prompt.bash'
        entry = f'{self.link}/dalftui/linux/path'
        for name in ('SSH_CONNECTION', 'SSH_CLIENT'):
            with self.subTest(name=name):
                path = self.shell_path([source, source], **{name: '10.0.0.2 50000 10.0.0.1 22'})
                self.assertEqual(path[0], entry)
                self.assertEqual(path.count(entry), 1)
        # A nested shell inherits the entry and adds none.
        path = self.shell_path([source], prefix=('/usr/local/bin', entry),
                               SSH_CONNECTION='10.0.0.2 50000 10.0.0.1 22')
        self.assertEqual(path.count(entry), 1)

    def test_local_shells_keep_their_path(self):
        path = self.shell_path([f'. {self.link}/config/prompt.bash'])
        self.assertFalse(any(part.endswith('dalftui/linux/path') for part in path), path)


if __name__ == '__main__':
    unittest.main()
