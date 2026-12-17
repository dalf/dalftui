"""Open a pane's folder locally, or relay it through its SSH client's private socket."""
import argparse
import ipaddress
import os
from pathlib import Path
import queue
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import quote, urlsplit

from bridge_protocol import (
    TOKEN_BYTES, OpenUrlRequest, error_message, parse_endpoint,
    parse_request, parse_response, read_message, request_message, send_message,
    success_message, url_request_message, valid_token, validate_folder, validate_url,
)
# Preserve these public aliases used by existing bridge callers.
from bridge_protocol import MAX_REQUEST, SOCKET_ENV, TOKEN_ENV  # pylint: disable=unused-import
REQUEST_TIMEOUT = 3
RESPONSE_TIMEOUT = 3
LAUNCH_TIMEOUT = 15
CLIENT_TIMEOUT = 20
MAX_CONNECTIONS = 8
# A runaway remote loop stops after this many new folders; repeats always open.
MAX_NEW_FOLDERS = 10
NEW_FOLDER_PERIOD = 600
# Every URL open counts, repeats included: (opens, seconds) per bridge.
URL_RATE_LIMITS = ((3, 10), (20, 600))
# How long an opener may take to report an early failure before it is left
# running detached. Browsers started by xdg-open can keep it alive for hours.
URL_START_WAIT = 2
URL_WAIT_STEP = 0.05
# Names that resolve to the desktop itself; browsers map *.localhost too.
# Loopback names in stock /etc/hosts files (Debian, Fedora and RHEL).
LOCAL_HOST_NAMES = frozenset({'localhost', 'localhost.localdomain', 'ip6-localhost',
                              'ip6-loopback', 'localhost4', 'localhost4.localdomain4',
                              'localhost6', 'localhost6.localdomain6'})
LOCAL_URL_ERROR = ('Not opening a localhost or private-network URL on your computer: '
                   'it would reach your computer, not this server. Use a device-code '
                   'login, or forward the port with ssh -L.')
UNUSUAL_URL_HOST_ERROR = 'Not opening a URL whose host is percent-encoded or an invalid IP address.'
URL_ENVIRONMENT_EXCLUDED = ('TMUX', 'TMUX_PANE', 'VSCODE_IPC_HOOK_CLI', 'ELECTRON_RUN_AS_NODE')
WINDOWS = sys.platform == 'win32'
MACOS = sys.platform == 'darwin'


def folder_uri(folder, destination=None):
    if destination:
        validate_folder(folder)
        authority = quote('ssh-remote+' + destination, safe='+@')
        return 'vscode-remote://' + authority + quote(folder, safe='/')
    # Local Windows folders may start with a drive letter or a UNC share.
    if not isinstance(folder, str) or '\0' in folder or not Path(folder).is_absolute():
        raise ValueError('The editor folder must be an absolute path.')
    return Path(folder).as_uri()


def code_command(env):
    """Use the native CLI on Windows to preserve URIs without cmd.exe expansion."""
    if WINDOWS:
        from .windows import vscode as windows_vscode
        return windows_vscode.windows_code_command(env)
    executable = shutil.which('code', path=env.get('PATH', os.defpath))
    if not executable:
        raise RuntimeError('VS Code was not found. Install its code command on your computer.')
    return [executable]


def launch(folder, destination=None, env=None, *, runner=None):
    env = dict(os.environ if env is None else env)
    command = code_command(env)
    for name in ('TMUX', 'TMUX_PANE', 'VSCODE_IPC_HOOK_CLI'):
        env.pop(name, None)
    run = subprocess.run if runner is None else runner
    result = run([*command, '--new-window', '--folder-uri', folder_uri(folder, destination)],
                 env=env, capture_output=True, text=True, encoding='utf-8',
                 errors='replace', timeout=LAUNCH_TIMEOUT)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or 'Could not start VS Code.')


def _browser_ipv4_part(part):
    if re.fullmatch(r'0[xX][0-9a-fA-F]*', part):
        return int(part[2:] or '0', 16)
    if re.fullmatch(r'0[0-7]+', part):
        return int(part, 8)
    if re.fullmatch(r'0|[1-9][0-9]*', part):
        return int(part)
    raise ValueError('Invalid IPv4 part.')


def browser_ipv4(host):
    """Parse a host as browsers do (WHATWG): 127.1, 0x7f.0.0.1 and 2130706433 are IPv4.

    Return None for a domain name; raise ValueError for a host that browsers
    would treat as an invalid IPv4 address.
    """
    labels = host.split('.')
    if len(labels) > 1 and labels[-1] == '':
        labels.pop()
    if not re.fullmatch(r'[0-9]+|0[xX][0-9a-fA-F]*', labels[-1]):
        return None
    if len(labels) > 4:
        raise ValueError('Invalid IPv4 address.')
    numbers = [_browser_ipv4_part(label) for label in labels]
    if any(number > 255 for number in numbers[:-1]) or numbers[-1] >= 256 ** (5 - len(numbers)):
        raise ValueError('Invalid IPv4 address.')
    value = numbers[-1]
    for index, number in enumerate(numbers[:-1]):
        value += number << 8 * (3 - index)
    return ipaddress.IPv4Address(value)


def _local_address(address):
    mapped = getattr(address, 'ipv4_mapped', None)
    if mapped is not None:
        address = mapped
    # Not global also covers shared CGNAT space (100.64.0.0/10, used by Tailscale),
    # which is_private leaves out; multicast can be global but is never a web host.
    return not address.is_global or address.is_multicast


def url_host_problem(url):
    """Explain why a valid web URL must not open on the desktop, or return None.

    Host names are not resolved: this catches literal local and private
    addresses, as a browser would parse them, not DNS names pointing there.
    """
    validate_url(url)
    host = urlsplit(url).hostname
    if '%' in host:
        return UNUSUAL_URL_HOST_ERROR
    name = host.rstrip('.') or host
    if name in LOCAL_HOST_NAMES or name.endswith('.localhost'):
        return LOCAL_URL_ERROR
    try:
        address = ipaddress.ip_address(host) if ':' in host else browser_ipv4(host)
    except ValueError:
        return UNUSUAL_URL_HOST_ERROR
    if address is not None and _local_address(address):
        return LOCAL_URL_ERROR
    return None


def url_environment(env=None):
    """The desktop environment for a browser, without terminal or VS Code CLI state."""
    env = dict(os.environ if env is None else env)
    for name in URL_ENVIRONMENT_EXCLUDED:
        env.pop(name, None)
    return env


def url_command(url, env):
    """The detached POSIX opener for a validated URL; Windows uses os.startfile."""
    if MACOS:
        return ['/usr/bin/open', url]
    if not env.get('DISPLAY') and not env.get('WAYLAND_DISPLAY'):
        raise RuntimeError('Cannot open the URL: this computer has no graphical session '
                           '(DISPLAY and WAYLAND_DISPLAY are unset).')
    path = env.get('PATH', os.defpath)
    opener = shutil.which('xdg-open', path=path)
    if opener:
        return [opener, url]
    opener = shutil.which('gio', path=path)
    if opener:
        return [opener, 'open', '--', url]
    raise RuntimeError('Cannot open the URL: install xdg-open (xdg-utils) or gio on your computer.')


class EditorBridge:
    """One private bridge and fixed destination per SSH window."""
    def __init__(self, destination, env=None, transport=None, *,
                 request_timeout=REQUEST_TIMEOUT, max_connections=MAX_CONNECTIONS):
        if request_timeout <= 0 or max_connections < 1:
            raise ValueError('Editor bridge limits must be positive.')
        self.request_timeout = request_timeout
        self.max_connections = max_connections
        self.destination = destination
        self.env = dict(os.environ if env is None else env)
        self.transport = transport or ('tcp' if WINDOWS else 'unix')
        if self.transport not in ('unix', 'tcp'):
            raise ValueError('Unknown editor bridge transport.')
        self.token = secrets.token_hex(TOKEN_BYTES)
        self.remote_directory = '/tmp/dalftui-editor-' + secrets.token_hex(16)
        self.remote_token_file = self.remote_directory + '/token'
        # A separate, non-secret claim lets cleanup refuse a pre-existing directory.
        self.remote_owner_file = self.remote_directory + '/' + secrets.token_hex(16) + '.owner'
        self.remote_socket = self.remote_directory + '/editor.sock'

    @property
    def forward_spec(self):
        if self.transport == 'tcp':
            return f'{self.remote_socket}:127.0.0.1:{self.local_port}'
        return f'{self.remote_socket}:{self.local_socket}'

    def __enter__(self):
        self.directory = None
        self.local_socket = None
        if self.transport == 'tcp':
            self.listener = socket.socket(socket.AF_INET)
        else:
            self.directory = tempfile.TemporaryDirectory(prefix='dalftui-editor-', dir='/tmp')
            self.local_socket = str(Path(self.directory.name) / 'editor.sock')
            self.listener = socket.socket(socket.AF_UNIX)
        try:
            if self.transport == 'tcp':
                self.listener.bind(('127.0.0.1', 0))
                self.local_port = self.listener.getsockname()[1]
            else:
                self.listener.bind(self.local_socket)
                os.chmod(self.local_socket, 0o600)
            self.listener.listen(self.max_connections)
            self.listener.settimeout(0.2)
            self.stopped = threading.Event()
            # Admission and process creation share the shutdown lock. There is no
            # unbounded submission queue, and queued sockets count toward capacity.
            self.lock = threading.Lock()
            self.connections = set()
            self.processes = set()
            self.opened = {}
            self.url_opens = []
            self.pending = queue.Queue(maxsize=self.max_connections)
            self.workers = []
            for _ in range(self.max_connections):
                worker = threading.Thread(target=self.work, daemon=True)
                worker.start()
                self.workers.append(worker)
            self.thread = threading.Thread(target=self.serve, daemon=True)
            self.thread.start()
        except BaseException:
            self.__exit__()
            raise
        return self

    def serve(self):
        while not self.stopped.is_set():
            try:
                connection, _ = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            deadline = time.monotonic() + self.request_timeout
            with self.lock:
                if self.stopped.is_set() or len(self.connections) >= self.max_connections:
                    # At most one extra accepted socket exists while being rejected.
                    connection.close()
                    continue
                self.connections.add(connection)
                self.pending.put_nowait((connection, deadline))

    def work(self):
        while not self.stopped.is_set():
            try:
                connection, deadline = self.pending.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                self.handle(connection, deadline)
            finally:
                with self.lock:
                    connection.close()
                    self.connections.discard(connection)
                self.pending.task_done()

    def handle(self, connection, deadline):
        try:
            message = read_message(connection, deadline=deadline)
            supplied = message.get('token')
            if (not valid_token(supplied)
                    or not secrets.compare_digest(supplied, self.token)):
                raise ValueError('Invalid editor bridge credentials. '
                                 'Reconnect using the dalftui SSH launcher.')
            operation = parse_request(message)
            if self.stopped.is_set():
                return
            if isinstance(operation, OpenUrlRequest):
                self.open_url(operation.url)
            else:
                self.admit(operation.folder)
                launch(operation.folder, self.destination, self.env, runner=self.run_editor)
            response = success_message()
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            response = error_message(error)
        if not self.stopped.is_set():
            try:
                # The request's remaining time must not become the response budget.
                connection.settimeout(RESPONSE_TIMEOUT)
                send_message(connection, response)
            except (OSError, ValueError):
                pass

    def admit(self, folder):
        now = time.monotonic()
        with self.lock:
            self.opened = {key: opened for key, opened in self.opened.items()
                           if now - opened < NEW_FOLDER_PERIOD}
            if folder in self.opened:
                return
            if len(self.opened) >= MAX_NEW_FOLDERS:
                raise RuntimeError(f'This connection requested {MAX_NEW_FOLDERS} new folders in the last '
                                   f'{NEW_FOLDER_PERIOD // 60} minutes. Wait, or reconnect to reset.')
            self.opened[folder] = now

    def admit_url(self):
        now = time.monotonic()
        longest = max(period for _, period in URL_RATE_LIMITS)
        with self.lock:
            self.url_opens = [opened for opened in self.url_opens if now - opened < longest]
            for limit, period in URL_RATE_LIMITS:
                if sum(1 for opened in self.url_opens if now - opened < period) >= limit:
                    raise RuntimeError(f'This connection opened {limit} URLs in the last '
                                       f'{period} seconds. Wait, or reconnect to reset.')
            self.url_opens.append(now)

    def open_url(self, url):
        """Open in the desktop's default browser, detached from the bridge's lifetime."""
        problem = url_host_problem(url)
        if problem:
            raise ValueError(problem)
        self.admit_url()
        env = url_environment(self.env)
        if WINDOWS:
            # ShellExecute can wait on a starting browser: never hold the lock.
            if self.stopped.is_set():
                raise RuntimeError('The editor bridge has stopped.')
            try:
                os.startfile(url)  # pylint: disable=no-member
            except OSError:
                # Its text names the URL, which can carry one-time codes.
                raise RuntimeError('Windows could not open the URL in the default browser.') from None
            return
        command = url_command(url, env)
        name = Path(command[0]).name
        with self.lock:
            if self.stopped.is_set():
                raise RuntimeError('The editor bridge has stopped.')
            try:
                # A new session keeps the browser out of the terminal's job
                # control; it is never tracked, so bridge shutdown leaves it open.
                process = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                           start_new_session=True)
            except OSError:
                raise RuntimeError(f'Could not start {name} to open the URL.') from None
        returncode = None
        for _ in range(round(URL_START_WAIT / URL_WAIT_STEP)):
            returncode = process.poll()
            if returncode is not None or self.stopped.wait(URL_WAIT_STEP):
                break
        if returncode is None:
            returncode = process.poll()
        if returncode is None:
            threading.Thread(target=process.wait, daemon=True).start()
        elif returncode:
            raise RuntimeError(f'{name} could not open the URL (exit status {returncode}).')

    def run_editor(self, command, *, env, timeout, **_kwargs):
        """Start under the shutdown lock; wait outside it so accepts stay independent."""
        # A file avoids pipe-reader threads or inherited pipes delaying shutdown.
        with tempfile.TemporaryFile() as stderr:
            with self.lock:
                if self.stopped.is_set():
                    raise RuntimeError('The editor bridge has stopped.')
                process = subprocess.Popen(command, env=env, stdout=subprocess.DEVNULL,
                                           stderr=stderr)
                self.processes.add(process)
            try:
                returncode = process.wait(timeout=timeout)
            finally:
                try:
                    if process.poll() is None:
                        process.kill()
                        process.wait(timeout=1)
                finally:
                    with self.lock:
                        self.processes.discard(process)
            stderr.seek(0)
            return subprocess.CompletedProcess(command, returncode, '',
                                               stderr.read().decode('utf-8', errors='replace'))

    @staticmethod
    def interrupt_socket(connection):
        # Blocked readers wake on shutdown() on Linux and macOS, but only on close()
        # on Windows. On macOS, close() right after shutdown() can lose the wakeup
        # of a reader with a timeout, so there its worker closes the socket.
        try:
            connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        if WINDOWS:
            connection.close()

    def __exit__(self, *args):
        if hasattr(self, 'lock'):
            with self.lock:
                self.stopped.set()
                self.interrupt_socket(self.listener)
                self.listener.close()
                for connection in self.connections:
                    self.interrupt_socket(connection)
                for process in self.processes:
                    try:
                        process.kill()
                    except OSError:
                        pass
            # The accept thread closes a socket accepted just before shutdown if
            # it had not yet registered it. No admission or launch can follow stop.
            if hasattr(self, 'thread') and self.thread.ident is not None:
                self.thread.join()
            for worker in self.workers:
                worker.join()
            while not self.pending.empty():
                self.pending.get_nowait()
                self.pending.task_done()
            for connection in self.connections:
                connection.close()
            self.connections.clear()
        else:
            self.listener.close()
        if self.directory:
            self.directory.cleanup()


def exchange(endpoint, token, build_message):
    """Send one authenticated request to the desktop bridge; raise its error text."""
    transport, address = parse_endpoint(endpoint)
    tcp = transport == 'tcp'
    if not valid_token(token):
        raise RuntimeError('Missing or invalid editor bridge credentials. '
                           'Reconnect using the dalftui SSH launcher.')
    message = build_message(token)
    try:
        with socket.socket(socket.AF_INET if tcp else socket.AF_UNIX) as connection:
            connection.settimeout(CLIENT_TIMEOUT)
            connection.connect(address)
            send_message(connection, message)
            response = read_message(connection, deadline=time.monotonic() + CLIENT_TIMEOUT)
    except OSError as error:
        forwarding = 'TCP forwarding' if tcp else 'Unix socket forwarding'
        raise RuntimeError('Cannot reach local VS Code. Reconnect using the dalftui SSH launcher. '
                           f'The SSH server must allow {forwarding}.') from error
    parse_response(response)


def request(socket_path, folder, token=None):
    validate_folder(folder)
    exchange(socket_path, token, lambda valid: request_message(folder, valid))


def open_url_request(endpoint, url, token=None):
    """Ask the desktop to open an http(s) URL in its default browser.

    Raises ValueError for an invalid URL or endpoint, and RuntimeError for
    connection failures or the desktop's error text, which is LEGACY_URL_ERROR
    when the desktop predates URL requests.
    """
    validate_url(url)
    exchange(endpoint, token, lambda valid: url_request_message(url, valid))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument('--pane')
    target.add_argument('--folder', help='Open an absolute local folder, including on Windows')
    parser.add_argument('--client', type=int)
    parser.add_argument('--client-tty')
    args = parser.parse_args()
    if not (args.folder if args.pane is None else args.pane):
        parser.error('--pane and --folder require a value')
    if args.pane and args.client is None:
        parser.error('--client is required with --pane')
    try:
        if args.folder:
            launch(args.folder)
        else:
            from .linux import tmux_editor
            tmux_editor.open_pane(args.pane, args.client)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        message = f'VS Code: {error}'
        print(message, file=sys.stderr)
        if args.folder:
            return 1
        tmux_editor.notify_error(message, args.client_tty)
        return 1
    return 0


if __name__ == '__main__':
    sys.dont_write_bytecode = True
    raise SystemExit(main())
