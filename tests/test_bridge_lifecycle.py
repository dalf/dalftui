"""Portable bridge lifecycle tests using isolated sockets and harmless editor stubs."""
import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dalftui import vscode

URL = 'https://example.com/device?code=SECRET-CODE'


class FakeOpener:
    """A finished opener process, for platform command checks."""
    def __init__(self, returncode=0):
        self.returncode = returncode

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):  # pylint: disable=unused-argument
        return self.returncode


class ObservedBridge(vscode.EditorBridge):
    """Observe handler entry/completion without replacing request processing."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.observed = threading.Condition()
        self.started = 0
        self.finished = 0
        self.active = 0
        self.peak = 0

    def handle(self, connection, deadline):
        with self.observed:
            self.started += 1
            self.active += 1
            self.peak = max(self.peak, self.active)
            self.observed.notify_all()
        try:
            super().handle(connection, deadline)
        finally:
            with self.observed:
                self.finished += 1
                self.active -= 1
                self.observed.notify_all()

    def wait_for(self, attribute, count):
        with self.observed:
            return self.observed.wait_for(lambda: getattr(self, attribute) >= count, timeout=5)


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.launch_patch = patch.object(vscode, 'launch')
        self.launch = self.launch_patch.start()
        self.addCleanup(self.launch_patch.stop)

    def bridge(self, **kwargs):
        kwargs.setdefault('transport', 'tcp')
        return self.enterContext(ObservedBridge('fixed-host', **kwargs))

    def connect(self, bridge):
        connection = socket.socket(socket.AF_INET if bridge.transport == 'tcp' else socket.AF_UNIX)
        self.addCleanup(connection.close)
        connection.settimeout(5)
        connection.connect(('127.0.0.1', bridge.local_port)
                           if bridge.transport == 'tcp' else bridge.local_socket)
        return connection

    def background(self, function):
        done = threading.Event()
        outcome = []

        def run():
            try:
                outcome.append(function())
            # Report any background failure on the test's main thread.
            except BaseException as error:  # pylint: disable=broad-exception-caught
                outcome.append(error)
            finally:
                done.set()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        return done, outcome, thread

    def trickle(self, connection):
        stop = threading.Event()
        sent = []

        def write():
            while not stop.is_set():
                try:
                    connection.sendall(b' ')
                    sent.append(time.monotonic())
                except OSError:
                    return
                stop.wait(0.04)

        thread = threading.Thread(target=write, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(stop.set)
        return stop, sent

    def valid(self, bridge, folder='/project'):
        endpoint = (f'tcp:127.0.0.1:{bridge.local_port}'
                    if bridge.transport == 'tcp' else bridge.local_socket)
        vscode.request(endpoint, folder, bridge.token)

    def recover(self, bridge):
        # Completion notification can precede the final socket close by a few
        # instructions. Retry a rejected connection while that slot is released.
        until = time.monotonic() + 5
        pause = threading.Event()
        while True:
            try:
                with bridge.lock:
                    available = len(bridge.connections) < bridge.max_connections
                if not available:
                    if time.monotonic() >= until:
                        self.fail('Connection capacity was not released')
                    pause.wait(0.02)
                    continue
                self.valid(bridge)
                while time.monotonic() < until:
                    with bridge.lock:
                        if len(bridge.connections) < bridge.max_connections:
                            return
                    pause.wait(0.02)
                self.fail('Completed request did not release capacity')
            except RuntimeError:
                if time.monotonic() >= until:
                    raise
                pause.wait(0.02)

    def assert_closed(self, connection):
        try:
            data = connection.recv(vscode.MAX_REQUEST + 1)
        except (ConnectionResetError, ConnectionAbortedError):
            return
        self.assertEqual(data, b'')

    def assert_rejected(self, bridge):
        try:
            connection = self.connect(bridge)
        except (ConnectionResetError, ConnectionAbortedError):
            # Windows may report the immediate close during connect itself.
            return
        self.assert_closed(connection)
        connection.close()

    def stop_bridge(self, bridge):
        done, outcome, thread = self.background(bridge.__exit__)
        self.assertTrue(done.wait(3), 'Bridge shutdown did not interrupt its handlers')
        thread.join()
        self.assertEqual(outcome, [None])
        self.assertFalse(bridge.thread.is_alive())
        self.assertTrue(all(not worker.is_alive() for worker in bridge.workers))
        self.assertFalse(bridge.connections)
        self.assertFalse(bridge.processes)

    def test_trickling_unauthenticated_request_has_an_absolute_deadline(self):
        bridge = self.bridge(request_timeout=1)
        connection = self.connect(bridge)
        self.assertTrue(bridge.wait_for('started', 1))
        stop, sent = self.trickle(connection)
        response = vscode.read_message(connection)
        stop.set()
        self.assertIn('error', response)
        self.assertGreaterEqual(len(sent), 3, 'Probe must send multiple partial reads')
        self.assertTrue(bridge.wait_for('finished', 1))
        self.assert_closed(connection)
        self.launch.assert_not_called()
        self.recover(bridge)

    def test_valid_request_finishes_while_unauthenticated_input_is_still_trickling(self):
        bridge = self.bridge(request_timeout=10, max_connections=2)
        slow = self.connect(bridge)
        self.assertTrue(bridge.wait_for('started', 1))
        stop, _ = self.trickle(slow)
        done, outcome, _ = self.background(lambda: self.valid(bridge))
        self.assertTrue(done.wait(5), 'Valid request was blocked behind unauthenticated input')
        self.assertEqual(outcome, [None])
        self.assertFalse(stop.is_set())
        # Receiving the response can precede the worker's completion notification.
        self.assertTrue(bridge.wait_for('finished', 1))
        with bridge.observed:
            self.assertEqual(bridge.finished, 1)
            self.assertEqual(bridge.active, 1)
        self.launch.assert_called_once()
        stop.set()

    def test_accept_loop_also_remains_available_during_an_editor_launch(self):
        bridge = self.bridge(max_connections=2)
        entered = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def launch(folder, *_args, **_kwargs):
            if folder == '/busy':
                entered.set()
                if not release.wait(5):
                    raise RuntimeError('Test editor was not released')

        self.launch.side_effect = launch
        busy_done, busy_result, _ = self.background(lambda: self.valid(bridge, '/busy'))
        self.assertTrue(entered.wait(5))
        done, outcome, _ = self.background(lambda: self.valid(bridge))
        self.assertTrue(done.wait(3))
        self.assertEqual(outcome, [None])
        self.assertFalse(busy_done.is_set())
        release.set()
        self.assertTrue(busy_done.wait(5))
        self.assertEqual(busy_result, [None])

    def test_capacity_rejects_excess_sockets_and_recovers(self):
        capacity = 3
        bridge = self.bridge(request_timeout=30, max_connections=capacity)
        occupied = [self.connect(bridge) for _ in range(capacity)]
        self.assertTrue(bridge.wait_for('started', capacity))
        for _ in range(capacity * 4):
            self.assert_rejected(bridge)
        with bridge.observed:
            self.assertEqual(bridge.started, capacity)
            self.assertEqual(bridge.peak, capacity)
        # Queued and running sockets share one admission limit.
        with bridge.lock:
            self.assertLessEqual(len(bridge.connections), capacity)
            self.assertLessEqual(bridge.pending.qsize(), capacity)
        self.assertEqual(len(bridge.workers), capacity)
        self.launch.assert_not_called()
        occupied[0].close()
        self.assertTrue(bridge.wait_for('finished', 1))
        self.recover(bridge)
        self.launch.assert_called_once()

    def test_shutdown_interrupts_idle_and_trickling_clients(self):
        bridge = self.bridge(request_timeout=30, max_connections=3)
        clients = [self.connect(bridge) for _ in range(3)]
        self.assertTrue(bridge.wait_for('started', 3))
        stop, _ = self.trickle(clients[0])
        address = bridge.listener.getsockname()
        self.stop_bridge(bridge)
        stop.set()
        self.assertEqual(bridge.finished, 3)
        for connection in clients:
            self.assert_closed(connection)
        with self.assertRaises(OSError):
            socket.create_connection(address, timeout=1)
        self.launch.assert_not_called()

    def test_queued_sockets_share_capacity_and_are_closed_on_shutdown(self):
        release = threading.Event()
        queued = threading.Event()

        class PausedBridge(ObservedBridge):
            def work(self):
                release.wait(5)
                super().work()

        bridge = self.enterContext(PausedBridge('fixed-host', transport='tcp',
                                              max_connections=2, request_timeout=30))
        self.addCleanup(release.set)
        real_put = bridge.pending.put_nowait
        submitted = []

        def put(item):
            real_put(item)
            submitted.append(item)
            if len(submitted) == 2:
                queued.set()

        with patch.object(bridge.pending, 'put_nowait', side_effect=put):
            clients = [self.connect(bridge) for _ in range(2)]
            for connection in clients:
                vscode.send_message(connection, {'folder': '/project', 'token': bridge.token})
            self.assertTrue(queued.wait(5))
            for _ in range(4):
                self.assert_rejected(bridge)
            self.assertEqual(bridge.pending.qsize(), 2)
            self.assertEqual(bridge.started, 0)
            done, outcome, _ = self.background(bridge.__exit__)
            self.assertTrue(bridge.stopped.wait(5))
            release.set()
            self.assertTrue(done.wait(3))
            self.assertEqual(outcome, [None])
        for connection in clients:
            self.assert_closed(connection)
        self.assertTrue(all(not worker.is_alive() for worker in bridge.workers))
        self.assertFalse(bridge.connections)
        self.assertTrue(bridge.pending.empty())
        self.launch.assert_not_called()

    def test_socket_accepted_during_shutdown_is_closed_before_registration(self):
        accepted = threading.Event()
        release = threading.Event()
        real_socket = socket.socket

        class Listener:
            def __init__(self, *args, **kwargs):
                self.socket = real_socket(*args, **kwargs)

            def __getattr__(self, name):
                return getattr(self.socket, name)

            def accept(self):
                result = self.socket.accept()
                accepted.set()
                if not release.wait(5):
                    result[0].close()
                    raise OSError('Test accept was not released')
                return result

        with patch.object(vscode.socket, 'socket', Listener):
            bridge = self.bridge()
        self.addCleanup(release.set)
        connection = self.connect(bridge)
        vscode.send_message(connection, {'folder': '/project', 'token': bridge.token})
        self.assertTrue(accepted.wait(5))
        done, outcome, _ = self.background(bridge.__exit__)
        self.assertTrue(bridge.stopped.wait(5))
        release.set()
        self.assertTrue(done.wait(3))
        self.assertEqual(outcome, [None])
        self.assert_closed(connection)
        self.assertEqual(bridge.started, 0)
        self.launch.assert_not_called()

    def test_shutdown_prevents_a_launch_still_preparing_its_command(self):
        self.launch_patch.stop()
        bridge = self.bridge()
        preparing = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def command(_env):
            preparing.set()
            if not release.wait(5):
                raise RuntimeError('Test command was not released')
            return [sys.executable, '-c', 'pass']

        with patch.object(vscode, 'code_command', side_effect=command):
            with patch.object(vscode.subprocess, 'Popen') as popen:
                connection = self.connect(bridge)
                vscode.send_message(connection, {'folder': '/project', 'token': bridge.token})
                self.assertTrue(preparing.wait(5))
                done, outcome, _ = self.background(bridge.__exit__)
                self.assertTrue(bridge.stopped.wait(5))
                release.set()
                self.assertTrue(done.wait(3))
                self.assertEqual(outcome, [None])
                popen.assert_not_called()
        self.assert_closed(connection)

    def test_shutdown_kills_and_reaps_an_in_progress_editor_cli(self):
        self.launch_patch.stop()
        bridge = self.bridge()
        started = threading.Event()
        children = []
        real_popen = subprocess.Popen

        def start(*args, **kwargs):
            child = real_popen(*args, **kwargs)
            children.append(child)
            started.set()
            return child

        with patch.object(vscode, 'code_command', return_value=[
                sys.executable, '-c', 'import time; time.sleep(60)']):
            with patch.object(vscode.subprocess, 'Popen', side_effect=start):
                connection = self.connect(bridge)
                vscode.send_message(connection, {'folder': '/project', 'token': bridge.token})
                self.assertTrue(started.wait(5))
                self.stop_bridge(bridge)
        self.assertEqual(len(children), 1)
        self.assertIsNotNone(children[0].poll())
        self.assert_closed(connection)

    def test_invalid_input_disconnects_and_launch_failures_release_capacity(self):
        bridge = self.bridge(max_connections=1)
        invalid = [b'not json\n', b'[]\n', b'{"folder":"/project"}\n',
                   json.dumps({'folder': '/project', 'token': 'wrong'}).encode() + b'\n',
                   json.dumps({'folder': '/project', 'token': '\ud800'}).encode() + b'\n',
                   b'x' * (vscode.MAX_REQUEST + 1), b'', b'{"folder":']
        for payload in invalid:
            with self.subTest(payload=payload[:40]):
                before = self.launch.call_count
                connection = self.connect(bridge)
                connection.sendall(payload)
                connection.shutdown(socket.SHUT_WR)
                self.assertIn('error', vscode.read_message(connection))
                self.assertEqual(self.launch.call_count, before)
                self.recover(bridge)
                connection.close()
        finished = bridge.finished
        connection = self.connect(bridge)
        connection.close()
        self.assertTrue(bridge.wait_for('finished', finished + 1))
        self.recover(bridge)
        for error in (RuntimeError('Editor failed'), OSError('Cannot start editor'),
                      subprocess.TimeoutExpired('fake editor', 15)):
            with self.subTest(error=error):
                self.launch.side_effect = error
                with self.assertRaises(RuntimeError):
                    self.valid(bridge)
                self.launch.side_effect = None
                self.recover(bridge)

    def test_request_limit_still_accepts_a_complete_16_kib_line(self):
        self.assertEqual(vscode.MAX_REQUEST, 16384)
        bridge = self.bridge()
        message = {'folder': '/project', 'token': bridge.token, 'padding': ''}
        size = len(json.dumps(message).encode()) + 1
        message['padding'] = 'x' * (vscode.MAX_REQUEST - size)
        connection = self.connect(bridge)
        vscode.send_message(connection, message)
        self.assertEqual(vscode.read_message(connection), {'ok': True, 'protocol_version': 1})
        self.launch.assert_called_once()

    def test_real_editor_cli_errors_and_timeouts_are_reaped_and_capacity_recovers(self):
        self.launch_patch.stop()
        bridge = self.bridge(max_connections=1)
        children = []
        real_popen = subprocess.Popen

        def start(*args, **kwargs):
            child = real_popen(*args, **kwargs)
            children.append(child)
            return child

        programs = [
            ('import sys; sys.stderr.buffer.write("stub failed é".encode("utf-8")); sys.exit(2)',
             15, 'stub failed é'),
            ('import time; time.sleep(60)', 0.5, 'timed out')]
        with patch.object(vscode, 'code_command') as command:
            with patch.object(vscode.subprocess, 'Popen', side_effect=start):
                for program, budget, error in programs:
                    with self.subTest(error=error):
                        command.return_value = [sys.executable, '-c', program]
                        with patch.object(vscode, 'LAUNCH_TIMEOUT', budget):
                            with self.assertRaisesRegex(RuntimeError, error):
                                self.valid(bridge)
                        command.return_value = [sys.executable, '-c', 'pass']
                        self.recover(bridge)
        self.assertEqual(len(children), 4)
        self.assertTrue(all(child.poll() is not None for child in children))
        self.assertFalse(bridge.processes)

    def test_client_response_and_server_write_budgets_are_separate_from_reading(self):
        bridge = self.bridge(request_timeout=0.5)
        entered = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        read_budgets = []
        write_budgets = []
        real_read = vscode.read_message
        real_send = vscode.send_message

        def launch(*_args, **_kwargs):
            entered.set()
            if not release.wait(5):
                raise RuntimeError('Test launch was not released')

        def read(connection, *, deadline=None):
            if deadline is not None:
                read_budgets.append(deadline - time.monotonic())
            return real_read(connection, deadline=deadline)

        def send(connection, message):
            if message.get('ok'):
                write_budgets.append(connection.gettimeout())
            real_send(connection, message)

        self.launch.side_effect = launch
        with patch.object(vscode, 'read_message', side_effect=read):
            with patch.object(vscode, 'send_message', side_effect=send):
                done, outcome, _ = self.background(lambda: self.valid(bridge))
                self.assertTrue(entered.wait(5))
                self.assertFalse(done.wait(0.75), 'Editor wait should outlive the reading budget')
                release.set()
                self.assertTrue(done.wait(5))
                self.assertEqual(outcome, [None])
        self.assertTrue(any(budget >= 15 for budget in read_budgets))
        self.assertEqual(write_budgets, [vscode.RESPONSE_TIMEOUT])

    def test_authentication_and_fixed_destination_are_preserved(self):
        bridge = self.bridge()
        connection = self.connect(bridge)
        folder = "/home/alice/project 'quoted' %PATH% & #?é"
        vscode.send_message(connection, {'folder': folder, 'token': bridge.token,
                                         'destination': 'attacker-host'})
        self.assertEqual(vscode.read_message(connection), {'ok': True, 'protocol_version': 1})
        self.assertEqual(self.launch.call_args.args[:2], (folder, 'fixed-host'))

    def test_new_folders_are_limited_per_period_but_repeats_always_open(self):
        bridge = self.bridge()
        def request(folder):
            connection = self.connect(bridge)
            vscode.send_message(connection, {'folder': folder, 'token': bridge.token})
            return vscode.read_message(connection)
        now = 1000.0
        with patch.object(vscode.time, 'monotonic', lambda: now):
            for index in range(vscode.MAX_NEW_FOLDERS):
                self.assertTrue(request(f'/project/{index}').get('ok'))
            self.assertIn('new folders', request('/project/extra')['error'])
            self.assertTrue(request('/project/0').get('ok'))
            self.assertEqual(self.launch.call_count, vscode.MAX_NEW_FOLDERS + 1)
            now += vscode.NEW_FOLDER_PERIOD
            self.assertTrue(request('/project/extra').get('ok'))

    def mock_openers(self, returncode=0):
        """Replace every browser opener; return (Popen, os.startfile) mocks."""
        popen = self.enterContext(patch.object(vscode.subprocess, 'Popen',
                                               return_value=FakeOpener(returncode)))
        startfile = self.enterContext(patch.object(vscode.os, 'startfile', create=True))
        return popen, startfile

    def url_request(self, bridge, url=URL):
        connection = self.connect(bridge)
        vscode.send_message(connection, vscode.url_request_message(url, bridge.token))
        return vscode.read_message(connection)

    def test_url_requests_open_the_browser_and_folder_requests_the_editor(self):
        popen, startfile = self.mock_openers()
        self.enterContext(patch.object(vscode, 'url_command', lambda url, env: ['opener', url]))
        bridge = self.bridge()
        self.assertEqual(self.url_request(bridge), {'ok': True, 'protocol_version': 1})
        self.assertEqual(popen.call_count + startfile.call_count, 1)
        self.launch.assert_not_called()
        self.valid(bridge)
        self.launch.assert_called_once()
        self.assertEqual(popen.call_count + startfile.call_count, 1)
        # An unknown action reaches neither the browser nor the editor.
        connection = self.connect(bridge)
        vscode.send_message(connection, {'action': 'open_file', 'url': URL, 'token': bridge.token})
        self.assertIn('Unsupported', vscode.read_message(connection)['error'])
        connection = self.connect(bridge)
        vscode.send_message(connection, {'action': 'open_url', 'url': URL,
                                         'folder': '/project', 'token': bridge.token})
        self.assertIn('Unsupported', vscode.read_message(connection)['error'])
        connection = self.connect(bridge)
        vscode.send_message(connection, {'action': 'open_url', 'url': URL, 'token': 'f' * 64})
        self.assertIn('credentials', vscode.read_message(connection)['error'])
        self.assertEqual(popen.call_count + startfile.call_count, 1)
        self.launch.assert_called_once()

    def test_url_rate_limit_counts_every_open_including_repeats(self):
        self.assertEqual(vscode.URL_RATE_LIMITS, ((3, 10), (20, 600)))
        popen, startfile = self.mock_openers()
        self.enterContext(patch.object(vscode, 'url_command', lambda url, env: ['opener', url]))
        bridge = self.bridge()
        now = 1000.0
        with patch.object(vscode.time, 'monotonic', lambda: now):
            opened = 0
            while opened < 20:
                for _ in range(min(3, 20 - opened)):
                    self.assertTrue(self.url_request(bridge).get('ok'))
                    opened += 1
                if opened < 20:
                    self.assertIn('3 URLs in the last 10 seconds',
                                  self.url_request(bridge)['error'])
                now += 10
            self.assertIn('20 URLs in the last 600 seconds', self.url_request(bridge)['error'])
            self.assertEqual(popen.call_count + startfile.call_count, 20)
            now += 600
            self.assertTrue(self.url_request(bridge).get('ok'))
        # Folder limits are separate.
        self.valid(bridge)
        self.launch.assert_called_once()

    def test_local_and_private_urls_are_refused_without_echoing_the_url(self):
        popen, startfile = self.mock_openers()
        self.enterContext(patch.object(vscode, 'url_command', lambda url, env: ['opener', url]))
        bridge = self.bridge()
        local = ('http://localhost:8400/?code=SECRET', 'http://LOCALHOST./?code=SECRET',
                 'http://app.localhost/?code=SECRET', 'http://127.0.0.1:8400/?code=SECRET',
                 'http://127.1/?code=SECRET', 'http://2130706433/?code=SECRET',
                 'http://0x7f.0.0.1/?code=SECRET', 'http://0177.0.0.1/?code=SECRET',
                 'http://0/?code=SECRET', 'http://0.0.0.0:8080/?code=SECRET',
                 'http://[::1]:8400/?code=SECRET', 'http://[::]/?code=SECRET',
                 'http://[::ffff:127.0.0.1]/?code=SECRET', 'http://[::ffff:a00:1]/?code=SECRET',
                 'http://10.1.2.3/?code=SECRET', 'http://172.16.0.1/?code=SECRET',
                 'http://192.168.1.1/?code=SECRET', 'http://169.254.169.254/?code=SECRET',
                 'http://[fe80::1]/?code=SECRET', 'http://[fd00::1]/?code=SECRET',
                 'http://224.0.0.1/?code=SECRET', 'http://240.0.0.1/?code=SECRET',
                 'http://localhost4/?code=SECRET', 'http://localhost4.localdomain4/?code=SECRET',
                 'http://localhost6:8400/?code=SECRET',
                 'http://localhost6.localdomain6/?code=SECRET',
                 'http://100.64.0.1/?code=SECRET', 'http://100.127.255.254/?code=SECRET',
                 'http://[ff02::1]/?code=SECRET', 'http://233.252.0.1/?code=SECRET')
        for url in local:
            with self.subTest(url=url):
                error = self.url_request(bridge, url)['error']
                self.assertIn('device-code', error)
                self.assertNotIn('SECRET', error)
        for url in ('http://%6c%6fcalhost/?code=SECRET', 'http://127.0.0.1.5/?code=SECRET',
                    'http://256.0.0.1/?code=SECRET', 'http://09.0.0.1/?code=SECRET',
                    'http://example.123/?code=SECRET', 'http://[fe80::1%25eth0]/?code=SECRET'):
            with self.subTest(url=url):
                error = self.url_request(bridge, url)['error']
                self.assertIn('invalid IP address', error)
                self.assertNotIn('SECRET', error)
        for url in ('https://example.com/', 'http://8.8.8.8/', 'http://[2606:4700::1]/',
                    'http://100.128.0.1/', 'https://localhost.example.com/', 'https://1.2.3.0x/',
                    'https://localhost6.example.com/'):
            with self.subTest(url=url):
                self.assertIsNone(vscode.url_host_problem(url))
        self.assertEqual(popen.call_count + startfile.call_count, 0)
        # Refused URLs do not consume the rate limit.
        for _ in range(3):
            self.assertTrue(self.url_request(bridge).get('ok'))

    def test_url_openers_per_platform_use_a_clean_detached_environment(self):
        base = dict(PATH='desktop-path', HOME='/home/alice', TMUX='/tmp/tmux,1,0', TMUX_PANE='%3',
                    VSCODE_IPC_HOOK_CLI='/tmp/vscode.sock', ELECTRON_RUN_AS_NODE='1')
        found = {'xdg-open': '/usr/bin/xdg-open', 'gio': '/usr/bin/gio'}
        cases = (
            ('xdg-open on X11', False, False, dict(DISPLAY=':0'), found,
             ['/usr/bin/xdg-open', URL]),
            ('xdg-open on Wayland', False, False, dict(WAYLAND_DISPLAY='wayland-0'), found,
             ['/usr/bin/xdg-open', URL]),
            ('gio fallback', False, False, dict(DISPLAY=':0'), {'gio': '/usr/bin/gio'},
             ['/usr/bin/gio', 'open', '--', URL]),
            ('macOS', False, True, {}, {}, ['/usr/bin/open', URL]),
            ('Windows', True, False, {}, {}, None),
        )
        for label, windows, macos, extra, commands, argv in cases:
            with self.subTest(label):
                env = dict(base, **extra)
                bridge = self.bridge(env=env)
                popen, startfile = self.mock_openers()
                with (patch.object(vscode, 'WINDOWS', windows), patch.object(vscode, 'MACOS', macos),
                      patch.object(vscode.shutil, 'which',
                                   side_effect=lambda name, path, found=commands: found.get(name)) as which):
                    bridge.open_url(URL)
                if argv is None:
                    startfile.assert_called_once_with(URL)
                    popen.assert_not_called()
                    continue
                startfile.assert_not_called()
                popen.assert_called_once()
                self.assertEqual(popen.call_args.args[0], argv)
                kwargs = popen.call_args.kwargs
                self.assertEqual(kwargs['env'], dict(PATH='desktop-path', HOME='/home/alice', **extra))
                self.assertIs(kwargs['start_new_session'], True)
                for stream in ('stdin', 'stdout', 'stderr'):
                    self.assertEqual(kwargs[stream], subprocess.DEVNULL)
                self.assertFalse(kwargs.get('shell', False))
                if not macos:
                    self.assertTrue(all(call.kwargs['path'] == 'desktop-path'
                                        for call in which.call_args_list))
                self.assertFalse(bridge.processes)
                self.assertEqual(bridge.env, env)

    def test_linux_url_errors_without_a_display_or_opener_name_no_url(self):
        cases = (({'PATH': 'desktop-path'}, {'xdg-open': '/usr/bin/xdg-open'}, 'graphical session'),
                 ({'PATH': 'desktop-path', 'DISPLAY': ':0'}, {}, 'install xdg-open'))
        for env, commands, error in cases:
            with self.subTest(error=error):
                bridge = self.bridge(env=env)
                popen, startfile = self.mock_openers()
                with (patch.object(vscode, 'WINDOWS', False), patch.object(vscode, 'MACOS', False),
                      patch.object(vscode.shutil, 'which',
                                   side_effect=lambda name, path, found=commands: found.get(name))):
                    with self.assertRaisesRegex(RuntimeError, error) as caught:
                        bridge.open_url(URL)
                self.assertNotIn('SECRET', str(caught.exception))
                popen.assert_not_called()
                startfile.assert_not_called()

    def test_opener_start_failures_do_not_echo_the_url(self):
        bridge = self.bridge()
        _, startfile = self.mock_openers()
        startfile.side_effect = OSError(2, 'The system cannot find the file specified', URL)
        with patch.object(vscode, 'WINDOWS', True):
            with self.assertRaisesRegex(RuntimeError, 'default browser') as caught:
                bridge.open_url(URL)
        self.assertNotIn('SECRET', str(caught.exception))
        with (patch.object(vscode, 'WINDOWS', False),
              patch.object(vscode, 'url_command', lambda url, env: ['/missing/xdg-open', url]),
              patch.object(vscode.subprocess, 'Popen',
                           side_effect=FileNotFoundError(2, 'No such file', URL))):
            with self.assertRaisesRegex(RuntimeError, 'Could not start xdg-open') as caught:
                bridge.open_url(URL)
        self.assertNotIn('SECRET', str(caught.exception))

    def test_early_opener_failure_is_reported_and_reaped_without_the_url(self):
        bridge = self.bridge()
        children = []
        real_popen = subprocess.Popen

        def start(*args, **kwargs):
            children.append(real_popen(*args, **kwargs))
            return children[-1]

        program = 'import sys; sys.stderr.write(sys.argv[1]); sys.exit(4)'
        with (patch.object(vscode, 'WINDOWS', False),
              patch.object(vscode, 'url_command',
                           lambda url, env: [sys.executable, '-c', program, url]),
              patch.object(vscode.subprocess, 'Popen', side_effect=start)):
            with self.assertRaisesRegex(RuntimeError, 'exit status 4') as caught:
                bridge.open_url(URL)
        self.assertNotIn('SECRET', str(caught.exception))
        self.assertEqual(len(children), 1)
        self.assertEqual(children[0].poll(), 4)
        self.assertFalse(bridge.processes)

    def test_url_opener_is_detached_and_survives_bridge_shutdown(self):
        bridge = self.bridge()
        children = []
        real_popen = subprocess.Popen
        started = threading.Event()

        def start(*args, **kwargs):
            children.append(real_popen(*args, **kwargs))
            self.addCleanup(children[-1].wait, 5)
            self.addCleanup(children[-1].kill)
            started.set()
            return children[-1]

        with (patch.object(vscode, 'WINDOWS', False), patch.object(vscode, 'URL_START_WAIT', 30),
              patch.object(vscode, 'url_command',
                           lambda url, env: [sys.executable, '-c', 'import time; time.sleep(60)']),
              patch.object(vscode.subprocess, 'Popen', side_effect=start)):
            done, outcome, _ = self.background(lambda: bridge.open_url(URL))
            self.assertTrue(started.wait(5))
            # The opener never joins the editor processes killed on shutdown.
            self.assertFalse(bridge.processes)
            self.assertFalse(done.wait(0.3), 'The opener wait should last until it exits or stops')
            self.stop_bridge(bridge)
            # Shutdown ends the early-failure wait without killing the opener.
            self.assertTrue(done.wait(3))
        self.assertEqual(outcome, [None])
        self.assertEqual(len(children), 1)
        self.assertIsNone(children[0].poll())
        if os.name != 'nt':
            self.assertEqual(os.getsid(children[0].pid), children[0].pid)

    def test_stopped_bridge_starts_no_opener(self):
        bridge = self.bridge()
        self.stop_bridge(bridge)
        popen, startfile = self.mock_openers()
        for windows in (False, True):
            with self.subTest(windows=windows):
                with (patch.object(vscode, 'WINDOWS', windows),
                      patch.object(vscode, 'url_command', lambda url, env: ['opener', url])):
                    with self.assertRaisesRegex(RuntimeError, 'stopped'):
                        bridge.open_url(URL)
        popen.assert_not_called()
        startfile.assert_not_called()

    @unittest.skipIf(os.name == 'nt', 'Private Unix sockets are the Linux transport')
    def test_unix_shutdown_interrupts_readers_and_removes_private_directory(self):
        bridge = self.bridge(transport='unix', request_timeout=30)
        path = Path(bridge.local_socket)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        connection = self.connect(bridge)
        self.assertTrue(bridge.wait_for('started', 1))
        self.stop_bridge(bridge)
        self.assert_closed(connection)
        self.assertFalse(path.exists())
        self.assertFalse(path.parent.exists())
        self.launch.assert_not_called()

    @unittest.skipIf(os.name == 'nt', 'Private Unix sockets are the Linux transport')
    def test_unix_transport_recovers_from_invalid_requests(self):
        bridge = self.bridge(transport='unix', max_connections=1)
        connection = self.connect(bridge)
        # A rejected folder must not prevent the next Unix request from succeeding.
        self.launch.side_effect = ValueError('Invalid folder')
        vscode.send_message(connection, {'folder': 'relative', 'token': bridge.token})
        self.assertIn('error', vscode.read_message(connection))
        self.launch.side_effect = None
        self.recover(bridge)
        self.assertEqual(self.launch.call_args.args[:2], ('/project', 'fixed-host'))


if __name__ == '__main__':
    unittest.main()
