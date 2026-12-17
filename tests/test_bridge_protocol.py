"""Check the bridge contract against frozen peers, not two matching new peers."""
# AGENTS.md keeps every compatibility check against the frozen peers in this module.
# pylint: disable=too-many-lines
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import bridge_protocol as protocol
from dalftui import vscode
from dalftui.linux import ops, remote_bootstrap
from dalftui.windows import vscode as windows_vscode

spec = importlib.util.spec_from_file_location(
    'frozen_bridge_protocol_v1', Path(__file__).parent / 'fixtures/bridge_protocol_v1.py')
legacy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(legacy)

bootstrap_spec = importlib.util.spec_from_file_location(
    'frozen_ssh_bootstrap_v1', Path(__file__).parent / 'fixtures/ssh_bootstrap_v1.py')
historical_bootstrap = importlib.util.module_from_spec(bootstrap_spec)
bootstrap_spec.loader.exec_module(historical_bootstrap)

v2_spec = importlib.util.spec_from_file_location(
    'frozen_bridge_protocol_v2', Path(__file__).parent / 'fixtures/bridge_protocol_v2.py')
frozen_v2 = importlib.util.module_from_spec(v2_spec)
sys.modules[v2_spec.name] = frozen_v2
v2_spec.loader.exec_module(frozen_v2)

bootstrap_v2_spec = importlib.util.spec_from_file_location(
    'frozen_ssh_bootstrap_v2', Path(__file__).parent / 'fixtures/ssh_bootstrap_v2.py')
bootstrap_v2 = importlib.util.module_from_spec(bootstrap_v2_spec)
bootstrap_v2_spec.loader.exec_module(bootstrap_v2)


URL = 'https://login.example.com/device?code=ONE-TIME&state=a%20b#frag'


def sshd_remote_forward(test, bridge):
    """Model sshd serving the bridge's -R forward from its remote Unix socket."""
    path, port = bridge.forward_spec.split(':127.0.0.1:')
    test.assertEqual((path, int(port)), (bridge.remote_socket, bridge.local_port))
    listener = socket.socket(socket.AF_UNIX)
    test.addCleanup(listener.close)
    listener.bind(path)
    listener.listen(1)

    def pump(source, target):
        while data := source.recv(65536):
            target.sendall(data)
        target.shutdown(socket.SHUT_WR)

    def serve():
        remote = listener.accept()[0]
        with remote, socket.create_connection(('127.0.0.1', int(port))) as local:
            back = threading.Thread(target=pump, args=(local, remote))
            back.start()
            pump(remote, local)
            back.join()

    worker = threading.Thread(target=serve, daemon=True)
    worker.start()
    test.addCleanup(worker.join, 5)


@unittest.skipIf(sys.platform == 'win32', 'Remote bootstrap executes in a POSIX shell')
class BootstrapCompatibilityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='dalftui-bootstrap-compatibility-')
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.home = self.directory / "remote home's $cash ; é"
        self.home.mkdir()
        self.bin = self.directory / 'bin'
        self.bin.mkdir()
        for command in ('sh', 'stat', 'id', 'mkdir', 'cat', 'rm', 'rmdir'):
            (self.bin / command).symlink_to(shutil.which(command))
        (self.bin / 'python3').symlink_to(sys.executable)
        tmux = self.bin / 'tmux'
        tmux.write_text('#!/bin/sh\nexit 0\n')
        tmux.chmod(0o755)
        # No SSH login variables or real runtime directory reach the session helper.
        from test_install import isolated_environment
        self.env = isolated_environment(self.directory, HOME=str(self.home), XDG_CONFIG_HOME='',
                                        PATH=str(self.bin))

    def run_script(self, script, *, token=None):
        return subprocess.run([str(self.bin / 'sh'), '-c', script],
                              input=token, env=self.env, cwd=self.directory,
                              capture_output=True, text=True, timeout=5)

    def bridge(self, transport):
        directory = self.directory / (transport + " credentials' $cash ; é")
        # No bridge object or current protocol helpers construct this peer.
        return SimpleNamespace(transport=transport, remote_directory=str(directory),
                               remote_owner_file=str(directory / 'claim.owner'),
                               remote_token_file=str(directory / 'token'),
                               remote_socket=str(directory / 'editor.sock'))

    def install_historical(self, *, version=1):
        checkout = self.directory / 'historical root checkout'
        (checkout / 'config').mkdir(parents=True)
        # Each fixture keeps its version's deployed command path and declaration.
        editor = checkout / ('vscode.py' if version == 1 else 'bin/vscode.py')
        editor.parent.mkdir(parents=True, exist_ok=True)
        fixture = 'bridge_protocol_v1.py' if version == 1 else 'bridge_protocol_v2.py'
        shutil.copy2(Path(__file__).parent / 'fixtures' / fixture, editor)
        (checkout / 'config/tmux.conf').write_text('# Historical editor integration\n')
        declaration = historical_bootstrap if version == 1 else bootstrap_v2
        (checkout / 'bridge_protocol.py').write_text(declaration.PROTOCOL_DECLARATION)
        installed = self.home / '.config/dalftui'
        installed.parent.mkdir()
        installed.symlink_to(checkout, target_is_directory=True)
        return checkout

    def test_frozen_v1_desktop_probe_rejects_current_bin_installation(self):
        for config_home in ('', 'relative-config', str(self.directory / "custom config's $cash ; é")):
            with self.subTest(config_home=config_home):
                self.env['XDG_CONFIG_HOME'] = config_home
                config = Path(config_home) if config_home.startswith('/') else self.home / '.config'
                installed = config / 'dalftui'
                installed.parent.mkdir(parents=True, exist_ok=True)
                if not installed.is_symlink():
                    installed.symlink_to(ROOT, target_is_directory=True)
                result = self.run_script(historical_bootstrap.REMOTE_EDITOR_CHECK)
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertEqual(result.stdout + result.stderr, '')

    def test_current_desktop_refuses_credentials_for_historical_root_installation(self):
        self.install_historical()
        for transport in ('unix', 'tcp'):
            with self.subTest(transport=transport):
                bridge = self.bridge(transport)
                result = self.run_script(remote_bootstrap.prepare_credentials_script(
                    bridge, check_installation=True), token=legacy.TOKEN + '\n')
                self.assertEqual(result.returncode, 4, result.stderr)
                self.assertEqual(result.stdout + result.stderr, '')
                self.assertFalse(Path(bridge.remote_directory).exists())

    def test_current_desktop_probe_and_setup_recognize_frozen_v2_bin_installation(self):
        self.install_historical(version=2)
        for transport in ('unix', 'tcp'):
            with self.subTest(transport=transport):
                bridge = self.bridge(transport)
                result = self.run_script(remote_bootstrap.prepare_credentials_script(
                    bridge, check_installation=True), token=legacy.TOKEN + '\n')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout + result.stderr, '')
                self.assertEqual(Path(bridge.remote_token_file).read_text(encoding='utf-8'), legacy.TOKEN + '\n')
                self.assertTrue(Path(bridge.remote_owner_file).is_file())
                cleanup = self.run_script(remote_bootstrap.cleanup_script(bridge))
                self.assertEqual(cleanup.returncode, 0, cleanup.stderr)
                self.assertFalse(Path(bridge.remote_directory).exists())

    def test_frozen_v2_desktop_probe_recognizes_current_bin_installation(self):
        installed = self.home / '.config/dalftui'
        installed.parent.mkdir()
        installed.symlink_to(ROOT, target_is_directory=True)
        result = self.run_script(bootstrap_v2.REMOTE_EDITOR_CHECK)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout + result.stderr, '')

    def test_new_session_modes_deliver_credentials_to_a_historical_remote_client(self):
        check = SimpleNamespace(name='health', command='true', timeout=2)
        self.assert_session_credentials((mode, mode, check) for mode in ('plain', 'check', 'ops'))

    def test_rgb_session_hint_preserves_historical_remote_editor_access(self):
        self.assert_session_credentials((('normal-rgb', 'normal', None),
                                         ('ops-rgb', 'ops', None)), rgb=True)

    def test_system_overviews_preserve_editor_access_for_a_historical_remote_client(self):
        check = SimpleNamespace(name='system', command=ops.system_status_script(), timeout=20)
        self.assert_session_credentials((('system-check', 'check', check), ('ops-system', 'ops', None)))

    def test_reattaching_policy_preserves_historical_remote_editor_access(self):
        # Issue 17: a lone detached session is reattached with attach-session -d.
        # The attachment still carries this window's credentials to a pane's
        # historical client; neither the wire format nor delivery changes.
        self.assert_session_credentials((('reattach', 'normal', None),), rows='$5 0 work\n')

    def test_policy_refusal_without_a_terminal_removes_credentials_on_historical_installation(self):
        # Issue 17: several sessions, or one attached over SSH, need a choice.
        # Without a terminal the policy exits before tmux starts a client, and
        # the bootstrap's EXIT trap still removes the consumed credentials.
        self.install_historical(version=2)
        log = self.directory / 'tmux-commands'
        (self.bin / 'tmux').write_text('#!/bin/sh\n'
                                       'printf "%s\\n" "$1" >> "$TEST_TMUX_COMMANDS"\n'
                                       '[ "$1" = list-sessions ] || exit 99\n'
                                       'printf "%s" "$TEST_SESSION_ROWS"\n')
        self.env.update(TEST_TMUX_COMMANDS=str(log), SSH_CONNECTION='10.8.0.2 51000 10.8.0.1 22')
        for transport, rows in (('unix', '$5 1 0\n'), ('tcp', '$5 0 work\n$9 1 0\n')):
            with self.subTest(transport=transport, rows=rows):
                log.unlink(missing_ok=True)
                bridge = self.bridge(transport)
                prepared = self.run_script(remote_bootstrap.prepare_credentials_script(
                    bridge, check_installation=True), token=legacy.TOKEN + '\n')
                self.assertEqual(prepared.returncode, 0, prepared.stderr)
                result = subprocess.run([str(self.bin / 'sh'), '-c', remote_bootstrap.session_script(
                    bridge, host_label='alice@historical-host')], input='1\ny\n',
                    env=dict(self.env, TEST_SESSION_ROWS=rows), cwd=self.directory,
                    capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn('needs a terminal', result.stderr)
                self.assertNotIn(legacy.TOKEN, result.stdout + result.stderr)
                self.assertEqual(log.read_text().splitlines(), ['list-sessions'])
                self.assertFalse(Path(bridge.remote_directory).exists())

    def test_agent_alias_sessions_keep_historical_remote_editor_access(self):
        # Issue 17: when the host's tmux has loaded the dalftui hooks, the SSH
        # launcher starts a new session with a private agent alias. Credentials
        # still come only from this attachment and reach the pane's historical
        # client; they never enter the session's -e environment.
        if not Path('/proc/self/environ').exists():
            self.skipTest('Agent aliases need Linux /proc')
        runtime = self.directory / 'run'
        runtime.mkdir(mode=0o700)
        arguments = self.directory / 'tmux-arguments'
        self.env.update(SSH_CONNECTION='10.8.0.2 51000 10.8.0.1 22', XDG_RUNTIME_DIR=str(runtime),
                        SSH_AUTH_SOCK='/tmp/ssh-forwarded/agent.1', TEST_TMUX_ARGUMENTS=str(arguments))
        self.assert_session_credentials((('alias', 'normal', None),), current=True)
        words = arguments.read_text()
        self.assertRegex(words, r'\[new-session\]\[-e\]\[SSH_AUTH_SOCK=' + re.escape(str(runtime))
                         + r'/dalftui-agent/[0-9a-f]{32}\]\[-A\]\[-D\]\[-s\]\[0\]')
        self.assertNotIn('DALFTUI_EDITOR', words)

    def test_historical_installation_keeps_the_raw_agent_socket(self):
        # Issue 17: a frozen v2 installation has no agent helper, so the current
        # launcher keeps tmux's usual SSH_AUTH_SOCK handling there.
        arguments = self.directory / 'tmux-arguments'
        self.env.update(SSH_CONNECTION='10.8.0.2 51000 10.8.0.1 22',
                        SSH_AUTH_SOCK='/tmp/ssh-forwarded/agent.1', TEST_TMUX_ARGUMENTS=str(arguments))
        self.assert_session_credentials((('historical', 'normal', None),))
        words = arguments.read_text()
        self.assertIn('[new-session][-A][-D][-s][0][;][set-option]', words)
        self.assertNotIn('SSH_AUTH_SOCK', words)

    def test_reconnect_resume_preserves_historical_remote_editor_access(self):
        # A reconnecting tab resumes its own session: attached only by its stale
        # client, it is taken over; detached, it is attached. The desktop embeds
        # this policy, so a historical v2 installation runs it unchanged, and the
        # new attachment still carries this connection's credentials to a
        # pane's historical client. Wire format and delivery do not change.
        if not Path('/proc/self/environ').exists():
            self.skipTest('Tab clients are read from /proc')
        key = '0123456789abcdef'
        stale = subprocess.Popen(['sleep', '30'], env=dict(self.env, DALFTUI_TAB=key,
                                                            PATH=os.defpath))
        self.addCleanup(stale.wait)
        self.addCleanup(stale.kill)
        (self.bin / 'tr').symlink_to(shutil.which('tr'))
        tab = {'tab_key': key, 'reconnect': True}
        self.env.update(SSH_CONNECTION='10.8.0.2 51000 10.8.0.1 22',
                        TEST_CLIENT_ROWS=f'$5 {stale.pid}\n')
        self.assert_session_credentials((('resume-held', 'normal', None),),
                                        rows=f'$5 1 {key} work\n', script_options=tab,
                                        expected=['no detach-client', 'no attach-session'])
        self.env['TEST_CLIENT_ROWS'] = ''
        self.assert_session_credentials((('resume-detached', 'normal', None),),
                                        rows=f'$5 0 {key} work\n', script_options=tab,
                                        expected=['no list-clients', 'no attach-session'],
                                        installed=True)

    def assert_session_credentials(self, cases, *, rgb=False, rows='', current=False,
                                   script_options=None, expected=None, installed=False):
        if installed:
            pass  # A previous call in this test already installed the remote.
        elif current:
            installed = self.home / '.config/dalftui'
            installed.parent.mkdir()
            installed.symlink_to(ROOT, target_is_directory=True)
        else:
            self.install_historical(version=2)
        for command in ('timeout', 'awk'):
            if not (self.bin / command).exists():
                (self.bin / command).symlink_to(shutil.which(command))
        client = self.directory / 'historical-client.py'
        fixture = Path(__file__).parent / 'fixtures/bridge_protocol_v1.py'
        client.write_text('import importlib.util, os\n'
                          f'spec = importlib.util.spec_from_file_location("old_peer", {str(fixture)!r})\n'
                          'peer = importlib.util.module_from_spec(spec)\nspec.loader.exec_module(peer)\n'
                          'peer.request(os.environ["DALFTUI_EDITOR_SOCKET"], peer.FOLDER, '
                          'os.environ["DALFTUI_EDITOR_TOKEN"])\n', encoding='utf-8')
        shell = self.bin / 'login-shell'
        shell.write_text('#!/bin/sh\nexec python3 "$TEST_HISTORICAL_CLIENT"\n')
        shell.chmod(0o755)
        tmux = self.bin / 'tmux'
        tmux.write_text('#!/bin/sh\n'
                        'rgb=no\n'
                        'if [ "$1" = -T ]; then\n'
                        '  [ "$2" = RGB ] || exit 99\n'
                        '  rgb=yes\n  shift 2\n'
                        'fi\n'
                        'printf "%s %s\\n" "$rgb" "$1" >> "$TEST_TMUX_COMMANDS"\n'
                        '[ -z "${TEST_TMUX_ARGUMENTS:-}" ] || printf "[%s]" "$@" >> "$TEST_TMUX_ARGUMENTS"\n'
                        'case "$1" in\n'
                        '-V) exit 0 ;;\n'
                        # A current installation asks whether the server loaded the hooks.
                        'show-options) printf "on\\n"; exit 0 ;;\n'
                        'list-sessions) printf "%s" "$TEST_SESSION_ROWS"; exit 0 ;;\n'
                        'list-clients) printf "%s" "${TEST_CLIENT_ROWS:-}"; exit 0 ;;\n'
                        'detach-client) exit 0 ;;\n'
                        # The session policy reattaches with -d; ops attaches its new session.
                        'attach-session) [ "$2" != -d ] || exec "$SHELL" -l ;;\n'
                        'new-session)\n'
                        '  if [ "$2" = -d ]; then\n'
                        "    printf '$42 %%70\\n'\n"
                        '  else\n    exec "$SHELL" -l\n  fi ;;\n'
                        'split-window)\n'
                        '  if [ "$2" = -v ]; then\n'
                        '    for argument do :; done\n'
                        '    sh -c "$argument" > "$TEST_SYSTEM_REPORT" || exit $?\n'
                        '  fi\n'
                        "  printf '%%71\\n' ;;\nesac\n")
        self.env.update(SHELL=str(shell), TEST_HISTORICAL_CLIENT=str(client), TEST_SESSION_ROWS=rows)
        for name, mode, check in cases:
            with (self.subTest(mode=name), patch.object(vscode, 'launch') as launch,
                  vscode.EditorBridge('alice@historical-host', transport='tcp') as bridge):
                # macOS limits Unix socket paths to 104 bytes; its temporary directory is long.
                short = tempfile.mkdtemp(prefix='dalftui-', dir='/tmp')
                self.addCleanup(shutil.rmtree, short, True)
                bridge.remote_directory = short + '/credentials'
                bridge.remote_owner_file = bridge.remote_directory + '/claim.owner'
                bridge.remote_token_file = bridge.remote_directory + '/token'
                bridge.remote_socket = bridge.remote_directory + '/editor.sock'
                prepared = self.run_script(remote_bootstrap.prepare_credentials_script(
                    bridge, check_installation=True), token=bridge.token + '\n')
                self.assertEqual(prepared.returncode, 0, prepared.stderr)
                # The Windows-style desktop listener is TCP; the server side is a Unix socket.
                sshd_remote_forward(self, bridge)
                report = self.directory / (name + '-report')
                command_log = self.directory / (name + '-tmux-commands')
                self.env['TEST_SYSTEM_REPORT'] = str(report)
                self.env['TEST_TMUX_COMMANDS'] = str(command_log)
                # Current connects always label the session for the terminal title.
                script = remote_bootstrap.session_script(bridge, mode=mode, check=check, rgb=rgb,
                                                         host_label='alice@historical-host',
                                                         **(script_options or {}))
                self.assertNotIn(bridge.token, script)
                result = self.run_script(script)
                self.assertEqual(result.returncode, 0, result.stderr)
                launch.assert_called_once()
                self.assertEqual(launch.call_args.args[:2], (legacy.FOLDER, 'alice@historical-host'))
                if expected is not None:
                    self.assertEqual(command_log.read_text().splitlines()[-len(expected):], expected)
                if mode in ('normal', 'ops'):
                    commands = command_log.read_text().splitlines()
                    hint = 'yes' if rgb else 'no'
                    self.assertIn(f'{hint} new-session' if mode == 'ops' or not rows else
                                  f'{hint} attach-session', commands)
                    if mode == 'ops':
                        self.assertIn(f'{hint} attach-session', commands)
                if mode == 'ops' or name == 'system-check':
                    output = report.read_text() if mode == 'ops' else result.stdout
                    self.assertIn('System overview', output)
                    self.assertIn('Failed units: unknown', output)
                    if mode == 'ops':
                        self.assertNotIn('Check exit status:', output)
                        self.assertIn('ERR  Some status information is unavailable.', output)
                self.assertFalse(Path(bridge.remote_directory).exists())

    def test_current_desktop_refuses_credentials_without_a_supported_readable_declaration(self):
        checkout = self.install_historical(version=2)
        declaration = checkout / 'bridge_protocol.py'
        cases = (('undeclared', None), ('unreadable', None),
                 ('unsupported', 'print(999)\n'), ('malformed', 'print("unknown")\n'),
                 ('failed', 'raise SystemExit(1)\n'))
        for name, content in cases:
            declaration.unlink(missing_ok=True)
            if name == 'unreadable':
                declaration.symlink_to(checkout / 'missing-declaration.py')
            elif content is not None:
                declaration.write_text(content)
            for transport in ('unix', 'tcp'):
                with self.subTest(declaration=name, transport=transport):
                    bridge = self.bridge(transport)
                    result = self.run_script(remote_bootstrap.prepare_credentials_script(
                        bridge, check_installation=True), token=legacy.TOKEN + '\n')
                    self.assertEqual(result.returncode, 4, result.stderr)
                    self.assertEqual(result.stdout + result.stderr, '')
                    self.assertFalse(Path(bridge.remote_directory).exists())


@unittest.skipUnless(sys.platform.startswith('linux'), 'Client routing reads Linux /proc')
@unittest.skipUnless(shutil.which('tmux'), 'tmux is required')
class HookedServerCompatibilityTests(unittest.TestCase):
    """Old desktops on a server whose tmux keeps one client per session (issue 17)."""
    def old_laptop(self, token):
        """A frozen v1 laptop listener that records the one request it may receive."""
        listener = socket.socket(socket.AF_INET)
        self.addCleanup(listener.close)
        listener.bind(('127.0.0.1', 0))
        listener.listen(1)
        listener.settimeout(0.1)
        outcome = {}
        stop = threading.Event()

        def serve():
            while not stop.is_set():
                try:
                    connection, _ = listener.accept()
                except OSError:
                    continue
                with connection:
                    connection.settimeout(5)
                    outcome['message'] = legacy.serve_connection(connection, token)
                return

        worker = threading.Thread(target=serve, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 10)
        self.addCleanup(stop.set)
        return f'tcp:127.0.0.1:{listener.getsockname()[1]}', worker, outcome

    def test_hooked_takeover_routes_the_editor_to_the_old_desktop_that_attached_last(self):
        # An older desktop's chooser attaches without -d, so the server's hook
        # performs the takeover. Credentials stay attachment-specific: the
        # remaining client's F3 reaches its own historical laptop, never the
        # evicted one's.
        from dalftui.linux.setup import MARKER, tmux_quote
        from test_install import processes_with_environment, stop_private_tmux
        from test_session_owner import Client
        directory = Path(tempfile.mkdtemp(prefix='dalftui-hooked-', dir='/tmp'))
        self.addCleanup(shutil.rmtree, directory, True)
        home = directory / 'home'
        (home / '.config').mkdir(parents=True)
        (home / '.config/dalftui').symlink_to(ROOT, target_is_directory=True)
        (home / '.tmux.conf').write_text(f'{MARKER}\nset -g @dalftui_profile server\n'
                                         f'source-file {tmux_quote(ROOT / "config/tmux.conf")}\n',
                                         encoding='utf-8')
        runtime = directory / 'run'
        runtime.mkdir(mode=0o700)
        env = dict(os.environ, HOME=str(home), TMUX_TMPDIR=str(directory), XDG_RUNTIME_DIR=str(runtime),
                   SHELL='/bin/sh', TERM='xterm-256color')
        for name in ('TMUX', 'TMUX_PANE', 'SSH_CONNECTION', 'SSH_CLIENT', 'SSH_TTY', 'SSH_AUTH_SOCK',
                     'XDG_CONFIG_HOME', protocol.SOCKET_ENV, protocol.TOKEN_ENV):
            env.pop(name, None)

        def tmux(*args):
            return subprocess.run(['tmux', *args], env=env, capture_output=True, text=True,
                                  timeout=10).stdout.strip()

        def wait_for(predicate, message):
            deadline = time.monotonic() + 10
            while not (value := predicate()):
                if time.monotonic() > deadline:
                    self.fail(message)
                time.sleep(0.05)
            return value

        # The hooks' background helpers outlive the server; they finish before
        # the private runtime directory, registered first, is removed.
        self.addCleanup(stop_private_tmux, ['tmux'], env)
        folder = directory / 'project.with.dot "quoted" $cash'
        folder.mkdir()
        session = tmux('new-session', '-d', '-s', 'work', '-c', str(folder), '-P', '-F',
                       '#{session_id}').lstrip('\\')
        laptops, clients = [], []
        for address, token in (('10.8.0.2', 'aa' * 32), ('10.8.0.3', 'bb' * 32)):
            endpoint, worker, outcome = self.old_laptop(token)
            laptops.append((worker, outcome))
            client_env = dict(env, SSH_CONNECTION=f'{address} 51000 10.8.0.1 22',
                              **{protocol.SOCKET_ENV: endpoint, protocol.TOKEN_ENV: token})
            client = Client(self, ['tmux', 'attach-session', '-t', session], client_env)
            clients.append(client)
            wait_for(lambda client=client: str(client.process.pid) in tmux(
                'list-clients', '-t', session, '-F', '#{client_pid}').split(), 'no client attached')
        evicted = laptops[0][1]
        remaining, received = laptops[1]
        clients[0].process.wait(10)
        self.assertIn('Another terminal took over this tmux session.', clients[0].text())
        wait_for(lambda: tmux('list-clients', '-t', session, '-F', '#{client_pid}')
                 == str(clients[1].process.pid), 'the hook did not leave one client')
        clients[1].send('\x02\x1bOR')  # Ctrl+B, then F3.
        remaining.join(10)
        self.assertEqual(received['message']['folder'], str(folder))
        self.assertEqual(received['message']['token'], 'bb' * 32)
        self.assertEqual(received['message']['protocol_version'], 1)
        self.assertNotIn('message', evicted)
        self.assertIsNone(clients[1].process.poll())
        # The hooks' helpers ran with the private runtime directory.
        self.assertTrue((runtime / 'dalftui-agent').is_dir())
        self.assertTrue(processes_with_environment(
            os.fsencode('XDG_RUNTIME_DIR=' + str(runtime))), 'the server is not running')


class MemoryConnection:
    """Socket-shaped stream for codec checks, with realistic recv size limits."""
    def __init__(self, data=b'', *, fragment_size=None):
        self.data = bytearray(data)
        self.fragment_size = fragment_size
        self.sent = bytearray()
        self.timeouts = []
        self.reads = 0

    def recv(self, size):
        self.reads += 1
        if self.fragment_size is not None:
            size = min(size, self.fragment_size)
        result = bytes(self.data[:size])
        del self.data[:size]
        return result

    def sendall(self, data):
        self.sent.extend(data)

    def settimeout(self, value):
        self.timeouts.append(value)


class FrozenPeerTests(unittest.TestCase):
    def old_laptop(self, *, launch_error=None):
        """A real TCP listener running only the frozen server implementation."""
        listener = socket.socket(socket.AF_INET)
        self.addCleanup(listener.close)
        listener.bind(('127.0.0.1', 0))
        listener.listen(1)
        listener.settimeout(5)
        outcome = {}

        def serve():
            try:
                connection, _ = listener.accept()
                with connection:
                    connection.settimeout(5)
                    outcome['message'] = legacy.serve_connection(
                        connection, legacy.TOKEN, launch_error=launch_error)
            # Report any historical peer failure on the test's main thread.
            except BaseException as error:  # pylint: disable=broad-exception-caught
                outcome['error'] = error

        worker = threading.Thread(target=serve, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 6)
        return f'tcp:127.0.0.1:{listener.getsockname()[1]}', worker, outcome

    def assert_old_laptop_finished(self, worker, outcome):
        worker.join(6)
        self.assertFalse(worker.is_alive(), 'The historical server did not finish.')
        if 'error' in outcome:
            raise outcome['error']
        self.assertIn('message', outcome)

    def test_old_remote_client_opens_folder_on_current_laptop(self):
        with patch.object(vscode, 'launch') as launch:
            with vscode.EditorBridge('alice@fixed-server', transport='tcp') as bridge:
                legacy.request(f'tcp:127.0.0.1:{bridge.local_port}',
                               legacy.FOLDER, bridge.token)
                launch.assert_called_once()
                args, kwargs = launch.call_args
                self.assertEqual(args[0], legacy.FOLDER)
                self.assertEqual(args[1], 'alice@fixed-server')
                self.assertIs(kwargs['runner'].__self__, bridge)

    @unittest.skipIf(os.name == 'nt', 'The server side is a POSIX Unix socket')
    def test_old_remote_client_reaches_tcp_laptop_through_remote_unix_socket(self):
        with (tempfile.TemporaryDirectory(prefix='dalftui-remote-') as directory,
              patch.object(vscode, 'launch') as launch,
              vscode.EditorBridge('alice@fixed-server', transport='tcp') as bridge):
            bridge.remote_socket = directory + '/editor.sock'
            self.assertEqual(frozen_v2.parse_endpoint(bridge.remote_socket),
                             ('unix', bridge.remote_socket))
            sshd_remote_forward(self, bridge)
            legacy.request(bridge.remote_socket, legacy.FOLDER, bridge.token)
            self.assertEqual(launch.call_args.args[:2], (legacy.FOLDER, 'alice@fixed-server'))

    def test_old_remote_client_reads_current_laptop_error(self):
        with patch.object(vscode, 'launch', side_effect=RuntimeError('Editor unavailable.')):
            with vscode.EditorBridge('server', transport='tcp') as bridge:
                with self.assertRaisesRegex(RuntimeError, 'Editor unavailable'):
                    legacy.request(f'tcp:127.0.0.1:{bridge.local_port}',
                                   legacy.FOLDER, bridge.token)

    def test_old_remote_client_reads_current_laptop_folder_limit(self):
        with patch.object(vscode, 'launch'), patch.object(vscode, 'MAX_NEW_FOLDERS', 0):
            with vscode.EditorBridge('server', transport='tcp') as bridge:
                with self.assertRaisesRegex(RuntimeError, 'new folders'):
                    legacy.request(f'tcp:127.0.0.1:{bridge.local_port}',
                                   legacy.FOLDER, bridge.token)

    def test_old_remote_client_uses_current_configured_windows_editor(self):
        with tempfile.TemporaryDirectory(prefix='dalftui-historical-windows-') as directory:
            root = Path(directory).resolve()
            application = root / "VS Code's %PATH% & é" / 'Code.exe'
            cli = application.parent / 'resources/app/out/cli.js'
            cli.parent.mkdir(parents=True)
            cli.touch()
            application.touch()
            local_app_data = root / 'local application data'
            config = local_app_data / windows_vscode.WINDOWS_CONFIG
            config.parent.mkdir(parents=True)
            config.write_text(json.dumps({'code': str(application)}, ensure_ascii=False),
                              encoding='utf-8-sig')
            env = dict(LOCALAPPDATA=str(local_app_data), PATH='untrusted-alternative',
                       VSCODE_DEV='1', TMUX='stale', TMUX_PANE='%9',
                       VSCODE_IPC_HOOK_CLI='stale')
            original_env = dict(env)
            with (patch.object(vscode, 'WINDOWS', True),
                  patch.object(windows_vscode, 'windows_code_command',
                               wraps=windows_vscode.windows_code_command) as select,
                  patch.object(vscode.shutil, 'which', side_effect=AssertionError('unsafe discovery'))):
                with vscode.EditorBridge('alice@fixed-server', env, transport='tcp') as bridge:
                    with patch.object(bridge, 'run_editor',
                                      return_value=subprocess.CompletedProcess([], 0, '', '')) as run:
                        legacy.request(f'tcp:127.0.0.1:{bridge.local_port}',
                                       legacy.FOLDER, bridge.token)
                    select.assert_called_once()
                    run.assert_called_once()
                    self.assertEqual(run.call_args.args[0],
                                     [str(application), str(cli), '--new-window', '--folder-uri',
                                      'vscode-remote://ssh-remote+alice@fixed-server/'
                                      'home/alice/project.with.dot%20%22quoted%22%20'
                                      '%24cash%20%23%3F%C3%A9'])
                    selected_env = run.call_args.kwargs['env']
                    self.assertEqual(selected_env,
                                     {'LOCALAPPDATA': str(local_app_data),
                                      'PATH': 'untrusted-alternative', 'ELECTRON_RUN_AS_NODE': '1'})
                    self.assertFalse(run.call_args.kwargs.get('shell', False))
                    self.assertEqual(run.call_args.kwargs['timeout'], vscode.LAUNCH_TIMEOUT)
                    self.assertEqual(bridge.env, original_env)
            self.assertEqual(env, original_env)

    def test_current_remote_client_opens_folder_on_old_laptop(self):
        endpoint, worker, outcome = self.old_laptop()
        vscode.request(endpoint, legacy.FOLDER, legacy.TOKEN)
        self.assert_old_laptop_finished(worker, outcome)
        self.assertEqual(outcome['message']['folder'], legacy.FOLDER)
        self.assertEqual(outcome['message']['token'], legacy.TOKEN)
        # The old server must ignore the newly explicit v1 metadata.
        self.assertEqual(outcome['message']['protocol_version'], 1)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Client routing reads Linux /proc')
    def test_bin_editor_entrypoint_routes_client_credentials_to_old_laptop(self):
        self.check_bin_editor_entrypoint_routes_client_credentials_to_old_laptop(escaped=False)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Client routing reads Linux /proc')
    def test_tmux_34_path_output_reaches_old_laptop_without_extra_escapes(self):
        self.check_bin_editor_entrypoint_routes_client_credentials_to_old_laptop(escaped=True)

    def check_bin_editor_entrypoint_routes_client_credentials_to_old_laptop(self, *, escaped):
        with tempfile.TemporaryDirectory(prefix='dalftui-historical-entrypoint-') as directory:
            root = Path(directory).resolve()
            checkout = root / "checkout's $cash ; é"
            for relative in ('bin/vscode.py', 'bridge_protocol.py', 'dalftui/__init__.py',
                             'dalftui/vscode.py', 'dalftui/linux/__init__.py',
                             'dalftui/linux/tmux_editor.py'):
                destination = checkout / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / relative, destination)
            outside = root / 'unrelated directory'
            outside.mkdir()
            binary = root / 'bin'
            binary.mkdir()
            tmux = binary / 'tmux'
            tmux.write_text("#!/bin/sh\n"
                            "[ \"$#\" -eq 5 ] && [ \"$1\" = display-message ] &&\n"
                            "[ \"$2\" = -p ] && [ \"$3\" = -t ] && [ \"$4\" = %7 ] &&\n"
                            "[ \"$5\" = '$DALFTUI_PATH:#{pane_current_path}' ] || exit 99\n"
                            "printf '%s\\n' \"$TEST_PANE_FOLDER\"\n")
            tmux.chmod(0o755)
            endpoint, worker, outcome = self.old_laptop()
            client_env = dict(os.environ, DALFTUI_EDITOR_SOCKET=endpoint,
                              DALFTUI_EDITOR_TOKEN=legacy.TOKEN, SSH_CONNECTION='remote')
            client_env.pop('PYTHONPATH', None)
            # /proc exposes the attach client's initial environment. Keep a
            # separate disposable client alive with credentials supplied at exec.
            client = subprocess.Popen([sys.executable, '-I', '-c',
                                       'import sys; sys.stdin.buffer.read()'],
                                      stdin=subprocess.PIPE, env=client_env)
            try:
                path_output = '$DALFTUI_PATH:' + legacy.FOLDER
                if escaped:
                    path_output = path_output.replace('$', '\\$')
                command_env = dict(client_env, PATH=str(binary), TEST_PANE_FOLDER=path_output,
                                   DALFTUI_EDITOR_SOCKET='tcp:127.0.0.1:0',
                                   DALFTUI_EDITOR_TOKEN='wrong-client-token')
                result = subprocess.run(
                    [sys.executable, str(checkout / 'bin/vscode.py'), '--pane', '%7',
                     '--client', str(client.pid), '--client-tty', '/dev/pts/probe'],
                    cwd=outside, env=command_env, capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, '')
                self.assertEqual(result.stderr, '')
                self.assert_old_laptop_finished(worker, outcome)
                self.assertEqual(outcome['message']['folder'], legacy.FOLDER)
                self.assertEqual(outcome['message']['token'], legacy.TOKEN)
                self.assertEqual(outcome['message']['protocol_version'], 1)
            finally:
                client.stdin.close()
                client.wait(timeout=5)

    def test_current_remote_client_reads_old_laptop_error(self):
        endpoint, worker, outcome = self.old_laptop(launch_error='Historical editor error.')
        with self.assertRaisesRegex(RuntimeError, 'Historical editor error'):
            vscode.request(endpoint, legacy.FOLDER, legacy.TOKEN)
        self.assert_old_laptop_finished(worker, outcome)

    def test_maximum_legacy_folder_request_still_reaches_old_laptop(self):
        seed = {'folder': '/', 'token': legacy.TOKEN}
        size = len(json.dumps(seed).encode('utf-8')) + 1
        folder = '/' + 'x' * (16384 - size)
        self.assertEqual(len(json.dumps(dict(seed, folder=folder)).encode('utf-8')) + 1,
                         16384)

        endpoint, worker, outcome = self.old_laptop()
        vscode.request(endpoint, folder, legacy.TOKEN)
        self.assert_old_laptop_finished(worker, outcome)
        self.assertEqual(outcome['message'], {'folder': folder, 'token': legacy.TOKEN})
        # Adding optional metadata must not make a previously valid v1 request
        # exceed the deployed peer's fixed limit. Missing metadata still means v1.
        self.assertEqual(protocol.parse_request(outcome['message']).protocol_version, 1)

    def test_current_remote_url_request_gets_legacy_error_from_old_laptop(self):
        # A launch error proves that the old laptop never reached its launch.
        endpoint, worker, outcome = self.old_laptop(launch_error='The old laptop launched.')
        with self.assertRaises(RuntimeError) as caught:
            vscode.open_url_request(endpoint, URL, legacy.TOKEN)
        self.assertEqual(str(caught.exception), protocol.LEGACY_URL_ERROR)
        self.assert_old_laptop_finished(worker, outcome)
        self.assertEqual(outcome['message'], {'protocol_version': 1, 'action': 'open_url',
                                              'url': URL, 'token': legacy.TOKEN})
        self.assertNotIn('folder', outcome['message'])

    def test_frozen_v2_laptop_rejects_url_request_before_launch(self):
        for version in (1, 2):
            with self.subTest(protocol_version=version):
                message = protocol.url_request_message(URL, legacy.TOKEN, protocol_version=version)
                self.assertNotIn('folder', message)
                connection = MemoryConnection()
                protocol.send_message(connection, message)
                decoded = frozen_v2.read_message(MemoryConnection(connection.sent))
                # The v2 bridge parses before admission and launch, so a
                # decoding error means no editor was started.
                with self.assertRaises(ValueError) as caught:
                    frozen_v2.parse_request(decoded)
                self.assertEqual(str(caught.exception), protocol.LEGACY_URL_ERROR)

    def test_legacy_url_error_is_what_frozen_laptops_answer_without_a_folder(self):
        for peer in (legacy, frozen_v2):
            with self.subTest(peer=peer.__name__):
                with self.assertRaises(ValueError) as caught:
                    peer.validate_folder(None)
                self.assertEqual(str(caught.exception), protocol.LEGACY_URL_ERROR)

    def test_old_remote_client_never_reaches_the_current_laptop_browser(self):
        with (patch.object(vscode, 'launch') as launch,
              patch.object(vscode.EditorBridge, 'open_url') as open_url):
            with vscode.EditorBridge('alice@fixed-server', transport='tcp') as bridge:
                legacy.request(f'tcp:127.0.0.1:{bridge.local_port}', legacy.FOLDER, bridge.token)
        launch.assert_called_once()
        open_url.assert_not_called()

    def test_current_remote_url_request_reaches_current_laptop_browser(self):
        with (patch.object(vscode, 'launch') as launch,
              patch.object(vscode.EditorBridge, 'open_url') as open_url):
            with vscode.EditorBridge('alice@fixed-server', transport='tcp') as bridge:
                vscode.open_url_request(f'tcp:127.0.0.1:{bridge.local_port}', URL, bridge.token)
        open_url.assert_called_once_with(URL)
        launch.assert_not_called()

    def test_current_laptop_rejects_unknown_protocol_before_launch(self):
        with patch.object(vscode, 'launch') as launch:
            with vscode.EditorBridge('server', transport='tcp') as bridge:
                with socket.create_connection(('127.0.0.1', bridge.local_port), timeout=5) as connection:
                    legacy.send_message(connection, {'folder': legacy.FOLDER,
                                                     'token': bridge.token,
                                                     'protocol_version': 999})
                    response = legacy.read_message(connection)
                self.assertIn('error', response)
                with self.assertRaisesRegex(RuntimeError, 'protocol'):
                    protocol.parse_response(response)
                launch.assert_not_called()


class ContractTests(unittest.TestCase):
    def test_v2_layout_keeps_v1_messages_and_credential_environment_names(self):
        self.assertEqual(protocol.PROTOCOL_VERSION, 2)
        self.assertEqual(protocol.MESSAGE_PROTOCOL_VERSION, 1)
        self.assertEqual(protocol.SUPPORTED_PROTOCOL_VERSIONS, frozenset({1, 2}))
        self.assertEqual(protocol.SOCKET_ENV, 'DALFTUI_EDITOR_SOCKET')
        self.assertEqual(protocol.TOKEN_ENV, 'DALFTUI_EDITOR_TOKEN')
        self.assertEqual(protocol.SOCKET_ENV, legacy.SOCKET_ENV)
        self.assertEqual(protocol.TOKEN_ENV, legacy.TOKEN_ENV)

    def test_cli_reports_version_without_loading_editor_or_picker(self):
        result = subprocess.run([sys.executable, '-I', str(ROOT / 'bridge_protocol.py'), '--version'],
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, '2\n')
        self.assertEqual(result.stderr, '')

    def test_historical_request_and_responses_remain_readable(self):
        decoded = protocol.read_message(MemoryConnection(legacy.REQUEST_LINE, fragment_size=7))
        request = protocol.parse_request(decoded)
        self.assertEqual(request.folder, legacy.FOLDER)
        self.assertEqual(request.token, legacy.TOKEN)
        self.assertEqual(request.protocol_version, 1)
        protocol.parse_response(protocol.read_message(MemoryConnection(legacy.SUCCESS_LINE)))
        with self.assertRaisesRegex(RuntimeError, 'Could not start VS Code'):
            protocol.parse_response(protocol.read_message(MemoryConnection(legacy.ERROR_LINE)))

    def test_current_messages_are_understood_by_frozen_decoder(self):
        messages = [protocol.request_message(legacy.FOLDER, legacy.TOKEN),
                    protocol.success_message(), protocol.error_message('Editor failed.')]
        for message in messages:
            with self.subTest(message=message):
                connection = MemoryConnection()
                protocol.send_message(connection, message)
                self.assertTrue(connection.sent.endswith(b'\n'))
                self.assertEqual(legacy.read_message(MemoryConnection(connection.sent)), message)
                self.assertEqual(message['protocol_version'], 1)

    def test_explicit_v1_and_optional_unknown_fields_preserve_request(self):
        request = protocol.parse_request({'folder': legacy.FOLDER, 'token': legacy.TOKEN,
                                         'protocol_version': 1,
                                         'destination': 'untrusted-server',
                                         'future_optional_metadata': {'ignored': True}})
        self.assertEqual((request.folder, request.token, request.protocol_version),
                         (legacy.FOLDER, legacy.TOKEN, 1))
        with self.assertRaises((AttributeError, TypeError)):
            request.folder = '/mutated'

    def test_v2_messages_are_understood_by_independent_frozen_v2_codec(self):
        message = protocol.request_message(legacy.FOLDER, legacy.TOKEN, protocol_version=2)
        connection = MemoryConnection()
        protocol.send_message(connection, message)
        request = frozen_v2.parse_request(frozen_v2.read_message(MemoryConnection(connection.sent)))
        self.assertEqual((request.folder, request.token, request.protocol_version),
                         (legacy.FOLDER, legacy.TOKEN, 2))
        current = protocol.parse_request(frozen_v2.request_message(
            legacy.FOLDER, legacy.TOKEN, protocol_version=2))
        self.assertEqual((current.folder, current.token, current.protocol_version),
                         (legacy.FOLDER, legacy.TOKEN, 2))
        frozen_v2.parse_response({'protocol_version': 2, 'ok': True})
        protocol.parse_response({'protocol_version': 2, 'ok': True})

    def test_url_request_message_is_an_optional_action_without_a_folder(self):
        message = protocol.url_request_message(URL, legacy.TOKEN)
        self.assertEqual(message, {'protocol_version': 1, 'action': 'open_url',
                                   'url': URL, 'token': legacy.TOKEN})
        connection = MemoryConnection()
        protocol.send_message(connection, message)
        self.assertEqual(legacy.read_message(MemoryConnection(connection.sent)), message)
        request = protocol.parse_request(protocol.read_message(MemoryConnection(connection.sent)))
        self.assertEqual(request, protocol.OpenUrlRequest(URL, legacy.TOKEN, 1))
        request = protocol.parse_request(protocol.url_request_message(
            URL, legacy.TOKEN, protocol_version=2))
        self.assertEqual(request, protocol.OpenUrlRequest(URL, legacy.TOKEN, 2))
        # Messages without metadata are v1, as for folder requests.
        request = protocol.parse_request({'action': 'open_url', 'url': URL, 'token': legacy.TOKEN})
        self.assertEqual(request.protocol_version, 1)

    def test_folder_requests_without_action_decode_as_before(self):
        request = protocol.parse_request(protocol.read_message(MemoryConnection(legacy.REQUEST_LINE)))
        self.assertEqual(request, protocol.OpenFolderRequest(legacy.FOLDER, legacy.TOKEN, 1))
        # A URL field without an action is an ignored unknown field.
        request = protocol.parse_request({'folder': legacy.FOLDER, 'token': legacy.TOKEN, 'url': URL})
        self.assertEqual(request, protocol.OpenFolderRequest(legacy.FOLDER, legacy.TOKEN, 1))

    def test_unknown_actions_and_actions_with_folders_are_rejected(self):
        messages = [
            {'action': 'open_url', 'url': URL, 'folder': legacy.FOLDER},
            {'action': 'open_url', 'folder': legacy.FOLDER},
            {'action': 'open_folder', 'folder': legacy.FOLDER},
            {'action': 'open_file', 'url': URL},
            {'action': 'OPEN_URL', 'url': URL},
            {'action': None, 'folder': legacy.FOLDER},
            {'action': '', 'url': URL},
            {'action': ['open_url'], 'url': URL},
        ]
        for message in messages:
            with self.subTest(message=message):
                with self.assertRaises(ValueError) as caught:
                    protocol.parse_request(dict(message, token=legacy.TOKEN))
                self.assertEqual(str(caught.exception), protocol.UNSUPPORTED_REQUEST_ERROR)
        # Credentials are still checked first and the version before both.
        with self.assertRaisesRegex(ValueError, 'credentials'):
            protocol.parse_request({'action': 'open_url', 'url': URL, 'token': 'wrong'})
        with self.assertRaises(protocol.IncompatibleProtocolError):
            protocol.parse_request({'action': 'open_url', 'url': URL, 'token': legacy.TOKEN,
                                    'protocol_version': 3})
        with self.assertRaisesRegex(ValueError, 'http and https'):
            protocol.parse_request({'action': 'open_url', 'token': legacy.TOKEN})

    def test_only_plain_http_and_https_urls_are_valid(self):
        valid = ('http://example.com', 'https://example.com/', 'HTTPS://Example.COM:8443/a?b=c#d',
                 'https://example.com/path;p?q=a%20b&r=%22', 'http://[2001:db8::1]:8080/',
                 'https://xn--bcher-kva.example/', 'https://login.microsoftonline.com/common/oauth2/'
                 "v2.0/authorize?client_id=x&redirect_uri=http%3A%2F%2Flocalhost%3A8400&scope=a+b'c",
                 'https://example.com/' + 'x' * (protocol.MAX_URL_LENGTH - 20))
        for url in valid:
            with self.subTest(url=url[:80]):
                protocol.validate_url(url)
                self.assertEqual(protocol.parse_request(
                    protocol.url_request_message(url, legacy.TOKEN)).url, url)
        invalid = (None, b'https://example.com', 1, [], '', 'example.com', '//example.com/',
                   'file:///etc/passwd', 'javascript:alert(1)', 'vscode://file/etc/passwd',
                   'ms-settings:privacy', 'mailto:alice@example.com', 'ftp://example.com/',
                   'data:text/html,hi', '-https://example.com', '--help', 'http:example.com',
                   'http:///path', 'https://', 'https://:443/', 'https://example.com/a b',
                   'https://example.com/\t', 'https://example.com/\n', 'https://example.com/\0',
                   'https://example.com/\x7f', 'https://example.com/\x1b[31m',
                   'https://example.com\\@evil.example/', 'https://example.com/"', 'https://example.com/<a>',
                   'https://example.com/`id`', 'https://exämple.com/', 'https://example.com/\u00e9',
                   'https://user@example.com/', 'https://user:secret@example.com/',
                   'https://:secret@example.com/', 'http://[::1/', 'http://[example]/',
                   'https://example.com/' + 'x' * (protocol.MAX_URL_LENGTH - 19))
        for url in invalid:
            with self.subTest(url=url if not isinstance(url, str) else url[:80]):
                with self.assertRaises(ValueError) as caught:
                    protocol.validate_url(url)
                self.assertEqual(str(caught.exception), protocol.INVALID_URL_ERROR)
                with self.assertRaises(ValueError):
                    protocol.url_request_message(url, legacy.TOKEN)
                with self.assertRaises(ValueError):
                    protocol.parse_request({'action': 'open_url', 'url': url, 'token': legacy.TOKEN})
        self.assertEqual(len('https://example.com/' + 'x' * (protocol.MAX_URL_LENGTH - 20)),
                         protocol.MAX_URL_LENGTH)

    def test_longest_url_request_fits_the_legacy_message_limit(self):
        url = 'https://example.com/' + '%' * (protocol.MAX_URL_LENGTH - 20)
        message = protocol.url_request_message(url, legacy.TOKEN, protocol_version=2)
        connection = MemoryConnection()
        protocol.send_message(connection, message)
        self.assertLess(len(connection.sent), protocol.MAX_MESSAGE_BYTES // 2 + 512)
        self.assertEqual(legacy.read_message(MemoryConnection(connection.sent)), message)

    def test_url_request_client_checks_before_connecting(self):
        with patch.object(vscode.socket, 'socket', side_effect=AssertionError('connected')):
            with self.assertRaises(ValueError):
                vscode.open_url_request('tcp:127.0.0.1:9', 'file:///etc/passwd', legacy.TOKEN)
            with self.assertRaises(ValueError):
                vscode.open_url_request('tcp:localhost:9', URL, legacy.TOKEN)
            with self.assertRaisesRegex(RuntimeError, 'credentials'):
                vscode.open_url_request('tcp:127.0.0.1:9', URL, None)

    def test_unreachable_url_bridge_reports_a_connection_error(self):
        listener = socket.socket(socket.AF_INET)
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
        listener.close()
        with self.assertRaises(RuntimeError) as caught:
            vscode.open_url_request(f'tcp:127.0.0.1:{port}', URL, legacy.TOKEN)
        self.assertIsInstance(caught.exception.__cause__, OSError)
        self.assertNotIn('ONE-TIME', str(caught.exception))

    def test_unsupported_or_malformed_request_versions_fail_closed(self):
        for version in (0, 3, -1, 999, True, False, '1', 1.0, None, [], {}):
            with self.subTest(version=version):
                with self.assertRaises(protocol.IncompatibleProtocolError):
                    protocol.parse_request({'folder': legacy.FOLDER, 'token': legacy.TOKEN,
                                            'protocol_version': version})

    def test_unsupported_or_malformed_response_versions_fail_closed(self):
        for version in (0, 3, -1, 999, True, False, '1', 1.0, None, [], {}):
            for response in ({'ok': True}, {'error': 'Editor failed.'}):
                with self.subTest(version=version, response=response):
                    with self.assertRaises(protocol.IncompatibleProtocolError):
                        protocol.parse_response(dict(response, protocol_version=version))

    def test_legacy_and_versioned_response_semantics(self):
        for metadata in ({}, {'protocol_version': 1}, {'protocol_version': 2}):
            with self.subTest(metadata=metadata):
                self.assertIsNone(protocol.parse_response(dict(metadata, ok=True,
                                                              future_optional_field='ignored')))
                with self.assertRaisesRegex(RuntimeError, 'Permission denied'):
                    protocol.parse_response(dict(metadata, error='Permission denied.'))
                for bad_ok in (False, 1, 'true', None):
                    with self.subTest(ok=bad_ok):
                        with self.assertRaises(ValueError):
                            protocol.parse_response(dict(metadata, ok=bad_ok))

    def test_token_format_is_exact_lowercase_256_bit_hex(self):
        self.assertTrue(protocol.valid_token(legacy.TOKEN))
        invalid = (None, True, 1, [], {}, '', 'a' * 63, 'a' * 65,
                   'A' * 64, 'é' * 64, 'a' * 64 + '\n', '\ud800', 'g' * 64)
        for token in invalid:
            with self.subTest(token=token):
                self.assertFalse(protocol.valid_token(token))
                with self.assertRaises((ValueError, RuntimeError)):
                    protocol.request_message(legacy.FOLDER, token)
                with self.assertRaises(ValueError):
                    protocol.parse_request({'folder': legacy.FOLDER, 'token': token})

    def test_remote_folder_is_an_absolute_posix_path_and_preserves_text(self):
        for folder in ('/', legacy.FOLDER, '/srv/with\nnewline', '/srv/../project'):
            with self.subTest(folder=folder):
                protocol.validate_folder(folder)
                self.assertEqual(protocol.parse_request(
                    {'folder': folder, 'token': legacy.TOKEN}).folder, folder)
        for folder in (None, True, 1, [], {}, '', 'relative', 'C:\\project', '/has\0null'):
            with self.subTest(folder=folder):
                with self.assertRaises(ValueError):
                    protocol.validate_folder(folder)
                with self.assertRaises(ValueError):
                    protocol.request_message(folder, legacy.TOKEN)
                with self.assertRaises(ValueError):
                    protocol.parse_request({'folder': folder, 'token': legacy.TOKEN})

    def test_only_loopback_tcp_endpoints_are_accepted(self):
        for port in (1, 49152, 65535):
            with self.subTest(port=port):
                self.assertEqual(protocol.parse_endpoint(f'tcp:127.0.0.1:{port}'),
                                 ('tcp', ('127.0.0.1', port)))
        endpoints = ('tcp:127.0.0.1:0', 'tcp:127.0.0.1:65536', 'tcp:127.0.0.1:-1',
                     'tcp:127.0.0.1:22\n', 'tcp:localhost:22', 'tcp:0.0.0.0:22',
                     'tcp:192.0.2.1:22', 'tcp:[::1]:22', 'tcp:127.0.0.1:abc')
        for endpoint in endpoints:
            with self.subTest(endpoint=endpoint):
                with self.assertRaises(ValueError):
                    protocol.parse_endpoint(endpoint)
        self.assertEqual(protocol.parse_endpoint('/tmp/é space/editor.sock'),
                         ('unix', '/tmp/é space/editor.sock'))

    def test_utf8_json_line_framing_is_preserved(self):
        message = {'folder': legacy.FOLDER, 'token': legacy.TOKEN}
        line = json.dumps(message, ensure_ascii=False).encode('utf-8') + b'\n'
        self.assertEqual(protocol.read_message(MemoryConnection(line, fragment_size=1)), message)
        invalid_lines = (b'', b'{}', b'[]\n', b'null\n', b'not json\n',
                         b'{}\n{}\n', b'{"folder":"\xff"}\n')
        for line in invalid_lines:
            with self.subTest(line=line):
                with self.assertRaises((ValueError, UnicodeError)):
                    protocol.read_message(MemoryConnection(line))

    def test_utf16_and_utf32_json_lines_are_outside_the_utf8_contract(self):
        for encoding in ('utf-16-be', 'utf-32-be'):
            with self.subTest(encoding=encoding):
                line = '{}\n'.encode(encoding)
                # Big endian input ends with a literal newline byte, so the
                # framing check alone cannot enforce the declared UTF-8 codec.
                self.assertTrue(line.endswith(b'\n'))
                self.assertEqual(legacy.read_message(MemoryConnection(line)), {})
                with self.assertRaises((ValueError, UnicodeError)):
                    protocol.read_message(MemoryConnection(line))

    def test_exact_16384_byte_legacy_limit_includes_newline(self):
        message = {'folder': legacy.FOLDER, 'token': legacy.TOKEN, 'padding': ''}
        size = len(json.dumps(message).encode()) + 1
        message['padding'] = 'x' * (16384 - size)
        line = json.dumps(message).encode() + b'\n'
        self.assertEqual(len(line), 16384)
        self.assertEqual(protocol.read_message(MemoryConnection(line)), message)
        self.assertEqual(legacy.read_message(MemoryConnection(line)), message)
        oversized = line[:-3] + b'x' + line[-3:]
        self.assertEqual(len(oversized), 16385)
        with self.assertRaises(ValueError):
            protocol.read_message(MemoryConnection(oversized))

    def test_outbound_limit_includes_newline_and_rejects_before_sending(self):
        message = protocol.request_message(legacy.FOLDER, legacy.TOKEN)
        message['padding'] = ''
        size = len(json.dumps(message).encode('utf-8')) + 1
        message['padding'] = 'x' * (16384 - size)
        connection = MemoryConnection()
        protocol.send_message(connection, message)
        self.assertEqual(len(connection.sent), 16384)
        self.assertTrue(connection.sent.endswith(b'\n'))
        self.assertEqual(legacy.read_message(MemoryConnection(connection.sent)), message)

        message['padding'] += 'x'
        self.assertEqual(len(json.dumps(message).encode('utf-8')) + 1, 16385)
        connection = MemoryConnection()
        with self.assertRaises(ValueError):
            protocol.send_message(connection, message)
        self.assertEqual(connection.sent, b'')

    def test_maximum_legacy_error_keeps_v1_semantics_without_optional_metadata(self):
        size = len(json.dumps({'error': ''}).encode('utf-8')) + 1
        error = 'x' * (16384 - size)
        message = protocol.error_message(error)
        self.assertEqual(message, {'error': error})
        connection = MemoryConnection()
        protocol.send_message(connection, message)
        self.assertEqual(len(connection.sent), 16384)
        decoded = legacy.read_message(MemoryConnection(connection.sent))
        self.assertEqual(decoded, {'error': error})
        with self.assertRaises(RuntimeError) as caught:
            protocol.parse_response(decoded)
        self.assertEqual(str(caught.exception), error)

    def test_deadline_expiration_is_checked_before_reading(self):
        connection = MemoryConnection(legacy.REQUEST_LINE)
        with patch.object(protocol.time, 'monotonic', return_value=100.0):
            with self.assertRaises(TimeoutError):
                protocol.read_message(connection, deadline=100.0)
        self.assertEqual(connection.reads, 0)

    def test_deadline_expiration_is_checked_after_reading(self):
        connection = MemoryConnection(legacy.REQUEST_LINE)
        with patch.object(protocol.time, 'monotonic', side_effect=[100.0, 101.0]):
            with self.assertRaises(TimeoutError):
                protocol.read_message(connection, deadline=101.0)
        self.assertEqual(connection.timeouts, [1.0])


if __name__ == '__main__':
    unittest.main()
