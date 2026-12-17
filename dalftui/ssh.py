#!/usr/bin/env -S uv run --no-project --python >=3.11
"""Pick an SSH host, using remote tmux and a VS Code bridge when installed."""
import argparse
from collections.abc import Mapping
from dataclasses import dataclass
import fnmatch
import glob
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from types import MappingProxyType
from typing import NamedTuple

sys.dont_write_bytecode = True
from bridge_protocol import SOCKET_ENV, TOKEN_ENV
from .linux import remote_bootstrap
from .linux import ops
from .host_picker import HostAction
from .vscode import EditorBridge

SSH_CONFIG = Path.home() / '.ssh/config'
PICKER_TAG = 'dalftui'
HOST_CACHE_VERSION = 1
CHECKS_CONFIG = Path.home() / '.ssh/dalftui-checks.json'

CHECKOUT_ROOT = Path(__file__).resolve().parent.parent

# Keepalives make ssh notice a dead path (after a laptop sleep, for example) and
# exit with 255 about 45-60 s after waking, while a path that survived keeps the
# session. Only options that the configuration leaves unset are added.
KEEPALIVE_OPTIONS = (('serveraliveinterval', 'ServerAliveInterval', '15'),
                     ('serveralivecountmax', 'ServerAliveCountMax', '3'))
KEEPALIVE_ENV = 'DALFTUI_SERVER_ALIVE'
# A reconnect attempt must not wait minutes for an unreachable host.
RECONNECT_TIMEOUT_OPTION = ('connecttimeout', 'ConnectTimeout', '10')
# configured_settings's first pass sets these keys last, to a value that nobody
# configures. ssh -G printing it back means that no earlier block set the key.
UNSET_PROBE_VALUE = '987654'
PROBED_KEYS = ('serveraliveinterval', 'serveralivecountmax', 'connecttimeout', 'escapechar')

# A session that lasted this long proves that the host, login and keys work, so
# a later 255 (connection lost) reconnects by itself.
STABLE_SESSION_SECONDS = 10
# The session's own login counts in its duration, and OpenSSH servers wait up to
# 120 s (LoginGraceTime) for it, so only a longer reconnected session clears the
# count of failed attempts; the automatic attempts stay bounded.
BACKOFF_RESET_SECONDS = 180
# Keepalives end a reconnect's bridge preparation on a dead path, but not on a live server
# that stalls after login (a hung home, a blocking rc file), which would stop the reconnect
# loop. Its login, which this includes, may take LoginGraceTime too, so the bound is longer.
RECONNECT_PREPARE_SECONDS = 180
# Seconds before each automatic attempt; about five minutes in all, then ask.
RECONNECT_DELAYS = (3, 5, 10, 20) + (30,) * 9
TAB_KEY_BYTES = 8


def valid_host(value):
    return bool(value) and not value.startswith('-') and all(
        char.isprintable() and not char.isspace() for char in value)


def ssh_executable():
    if sys.platform == 'win32':
        from .windows import ssh as windows_ssh
        return windows_ssh.ssh_executable()
    return 'ssh'


def host_config_snapshot(path):
    """Collect aliases and fingerprint dependencies we can track without OpenSSH."""
    hosts, visited = [], set()
    dependencies = []
    cacheable = True

    def read(config, depth=0):
        nonlocal cacheable
        config = config.expanduser().resolve()
        if depth >= 16:
            cacheable = False
            return
        if config in visited:
            return
        visited.add(config)
        try:
            data = config.read_bytes()
        except OSError:
            cacheable = False
            return
        dependencies.append([str(config), hashlib.sha256(data).hexdigest()])
        # OpenSSH reads bytes; decode as UTF-8 regardless of the locale code page,
        # accepting a BOM, so one stray byte cannot hide every alias in the file.
        contents = data.decode('utf-8-sig', errors='replace')
        for line in contents.splitlines():
            match = re.match(r'\s*(\w+)(?:\s*=\s*|\s+)(.*)', line)
            if not match:
                if line.strip() and not line.lstrip().startswith('#'):
                    cacheable = False
                continue
            keyword, value = match.groups()
            keyword = keyword.lower()
            try:
                words = shlex.split(value, comments=True)
            except ValueError:
                cacheable = False
                continue
            # Environment expansion and unsupported include syntax can hide
            # dependencies. Keep using OpenSSH, but do not reuse its results.
            if '${' in value or (keyword in ('hostname', 'tag') and '%' in value):
                cacheable = False
            if keyword == 'match' and not static_host_match(words):
                cacheable = False
            if keyword == 'host':
                hosts.extend(word for word in words if valid_host(word)
                             and not any(char in word for char in '*?!'))
            elif keyword == 'include':
                if any(char in value for char in ('%', '$', '\\')):
                    cacheable = False
                for pattern in words:
                    include = Path(os.path.expanduser(pattern))
                    if str(include).startswith('~'):
                        cacheable = False
                    if not include.is_absolute():
                        include = SSH_CONFIG.parent / include
                    filenames = sorted(glob.glob(str(include)))
                    dependencies.append([str(include), filenames])
                    for filename in filenames:
                        read(Path(filename), depth + 1)

    read(path)
    digest = hashlib.sha256(json.dumps(dependencies).encode('utf-8')).hexdigest() if cacheable else None
    return list(dict.fromkeys(hosts)), digest


def static_host_match(words):
    """Unknown or externally evaluated Match conditions must bypass the cache."""
    index = 0
    while index < len(words):
        criterion = words[index].lower().lstrip('!')
        index += 1
        if criterion in ('all', 'canonical', 'final'):
            continue
        if criterion not in ('host', 'originalhost', 'tagged') or index == len(words):
            return False
        index += 1
    return bool(words)


def configured_hosts(path=SSH_CONFIG):
    """Collect explicit aliases, including Include files; wildcard rules are not hosts."""
    return host_config_snapshot(path)[0]


def host_cache_path():
    if sys.platform == 'win32':
        from .windows import ssh as windows_ssh
        return windows_ssh.host_cache_path()
    from .linux import ssh_picker
    return ssh_picker.host_cache_path()


def host_cache_key(digest):
    if digest is None:
        return None
    executable = shutil.which(ssh_executable())
    if not executable:
        return None
    try:
        executable = Path(executable).resolve()
        info = executable.stat()
    except OSError:
        return None
    return {'version': HOST_CACHE_VERSION, 'config': digest, 'tag': PICKER_TAG,
            'ssh': [str(executable), info.st_size, info.st_mtime_ns, info.st_ctime_ns]}


def read_host_cache(path, key, aliases):
    try:
        cached = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(cached, dict) or cached.get('key') != key:
        return None
    hosts = cached.get('hosts')
    if (not isinstance(hosts, list) or
            any(not isinstance(host, str) or host not in aliases for host in hosts) or
            hosts != [host for host in aliases if host in hosts]):
        return None
    return hosts


def write_host_cache(path, key, hosts):
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                         prefix=path.name + '.', suffix='.tmp', delete=False) as stream:
            temporary = Path(stream.name)
            json.dump({'key': key, 'hosts': hosts}, stream)
        os.replace(temporary, path)
    except OSError:
        # A read-only/unavailable cache must not prevent opening the picker.
        pass
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def configured_tag(host):
    """Evaluate an alias's tag without DNS hostname canonicalization."""
    if not valid_host(host):
        raise ValueError('Invalid SSH destination')
    # ssh -G still performs canonicalization when enabled in the user's config.
    # Listing aliases must not wait for DNS on every host (e.g. outside a VPN).
    args = [ssh_executable(), '-G', '-o', 'CanonicalizeHostname=no',
            '-F', str(SSH_CONFIG), '--', host]
    try:
        result = subprocess.run(args, capture_output=True, encoding='utf-8',
                                errors='replace', timeout=10)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(f'Could not read the SSH tag for {host}: {error}') from error
    if result.returncode:
        if 'bad configuration option: tag' in result.stderr.lower():
            raise RuntimeError('The host picker requires OpenSSH 9.4+ for Tag dalftui. '
                               'Update your OpenSSH client, then retry.')
        raise RuntimeError(result.stderr.strip() or f'Could not read SSH configuration for {host}')
    return next((line.split(None, 1)[1] for line in result.stdout.splitlines()
                 if line.startswith('tag ')), '')


def target_hosts(*, refresh=False):
    aliases, digest = host_config_snapshot(SSH_CONFIG)
    key = host_cache_key(digest)
    path = host_cache_path() if key is not None else None
    if path is not None and not refresh:
        cached = read_host_cache(path, key, aliases)
        if cached is not None:
            return sorted(cached, key=str.casefold)
    hosts = [host for host in aliases if configured_tag(host) == PICKER_TAG]
    if path is not None:
        # Do not publish a mixed result if files/client changed during probing.
        _, after = host_config_snapshot(SSH_CONFIG)
        if host_cache_key(after) == key:
            write_host_cache(path, key, hosts)
    return sorted(hosts, key=str.casefold)


def validate_picker_host(host, *, require_tag=True):
    if not valid_host(host):
        return 'Enter a valid SSH hostname, IP address or user@host.'
    if require_tag and configured_tag(host) != PICKER_TAG:
        return f'{host} is not enabled: add Tag dalftui to its SSH configuration.'
    return ''


def pick_host(*, refresh=False):
    """Choose a host in the native full-screen grid."""
    options = {'refresh': True} if refresh else {}
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise RuntimeError('The SSH picker requires an interactive terminal. '
                           'Open it in a terminal, or use --connect HOST to connect directly.')
    hosts = target_hosts(**options)
    if sys.platform == 'win32':
        from . import host_picker
        from .windows.host_picker import ConsoleScreen, ConsoleUnavailable
        try:
            with ConsoleScreen() as screen:
                return host_picker.pick(screen, hosts, validate_picker_host,
                                        details=connection_details, checks=saved_checks)
        except ConsoleUnavailable as error:
            raise RuntimeError(f'{error} Use --connect HOST to connect directly.') from error
    from .linux import ssh_picker
    if ssh_picker.curses is None:
        raise RuntimeError('The SSH picker requires Python curses support. '
                           'Use --connect HOST to connect directly.')
    # Name a Ctrl+B F2 tab until --connect titles it user@host.
    ssh_picker.set_terminal_title('SSH hosts')
    try:
        return ssh_picker.curses.wrapper(ssh_picker.pick, hosts, action='connect')
    except ssh_picker.curses.error as error:
        # main reports RuntimeError and waits, so kitty does not close the tab at once.
        raise RuntimeError(f'The terminal could not show the picker: {error}') from error


def connection_details(host):
    """Evaluate only the selected destination, using the connection's SSH options."""
    try:
        result = subprocess.run([*ssh_base(host), '-G', '--', host], capture_output=True,
                                encoding='utf-8', errors='replace', timeout=5)
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError(f'Could not read SSH details for {host}: {error}') from error
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or 'Could not read SSH configuration')
    labels = {'hostname': 'Hostname', 'user': 'User', 'port': 'Port',
              'proxyjump': 'Jump host', 'proxycommand': 'Proxy command',
              'identityfile': 'Identity file', 'identitiesonly': 'Identities only',
              'forwardagent': 'Agent forwarding'}
    lines = [f'SSH destination: {host}']
    for line in result.stdout.splitlines():
        key, _, value = line.partition(' ')
        if key in labels:
            lines.append(f'{labels[key]}: {value}')
    return lines + ['', 'Values are evaluated by OpenSSH; no connection is opened.',
                    'If User is unset in your configuration, dalftui asks for a login.',
                    'Identity files are paths only; key contents are never read.']


@dataclass(frozen=True)
class SavedCheck:
    name: str
    command: str
    timeout: int = 30


def saved_checks(host):
    """Load local, trusted shell commands only when the checks action is opened."""
    checks = [SavedCheck('packages', ops.package_status_script()),
              SavedCheck('system', ops.system_status_script(), 20)]
    try:
        data = json.loads(CHECKS_CONFIG.read_text(encoding='utf-8-sig'))
    except FileNotFoundError:
        return checks
    except (OSError, ValueError) as error:
        raise RuntimeError(f'Could not read {CHECKS_CONFIG}: {error}') from error
    if not isinstance(data, dict) or set(data) != {'checks'} or not isinstance(data['checks'], list):
        raise ValueError(f'{CHECKS_CONFIG}: expected an object with a checks array')
    names = {check.name for check in checks}
    for item in data['checks']:
        if not isinstance(item, dict) or set(item) - {'name', 'command', 'hosts', 'timeout'}:
            raise ValueError(f'{CHECKS_CONFIG}: invalid check fields')
        name, command = item.get('name'), item.get('command')
        timeout, hosts = item.get('timeout', 30), item.get('hosts', ['*'])
        if (not isinstance(name, str) or not name.strip() or not name.isprintable()
                or name in names or not isinstance(command, str) or not command.strip()
                or '\0' in command or len(command) > 16000
                or type(timeout) is not int or not 1 <= timeout <= 3600
                or not isinstance(hosts, list) or not hosts
                or any(not isinstance(pattern, str) or not pattern for pattern in hosts)):
            raise ValueError(f'{CHECKS_CONFIG}: invalid or duplicate check {name!r}; '
                             'provide name, command, hosts, and a timeout from 1 to 3600 seconds')
        names.add(name)
        if any(fnmatch.fnmatchcase(host, pattern) for pattern in hosts):
            checks.append(SavedCheck(name, command, timeout))
    return checks


def action_arguments(selection):
    if not isinstance(selection, HostAction):
        return []
    if selection.mode == 'check':
        return ['--check', selection.check]
    return ['--' + selection.mode]


def connect_selection(selection, transport=None):
    if isinstance(selection, HostAction):
        return connect(selection.host, transport, mode=selection.mode, check=selection.check)
    return connect(selection, transport)


def include_directive(path):
    quoted = str(path).replace('\\', '\\\\').replace('"', '\\"')
    return f'Include "{quoted}"\n'


def system_ssh_config():
    if sys.platform == 'win32':
        from .windows import ssh as windows_ssh
        return windows_ssh.system_config_path()
    return Path('/etc/ssh/ssh_config')


class SshSettings(NamedTuple):
    """What ssh -G resolved for a host: its User (None when unset) and the
    PROBED_KEYS values that the first pass printed (empty without a probe)."""
    user: str | None
    observed: Mapping[str, str] = MappingProxyType({})


def configured_login(host):
    return configured_settings(host).user


def configured_settings(host):
    """Let OpenSSH resolve User, with fallback markers to distinguish its local-user default.

    The first pass also returns which connection options the configuration
    leaves unset, for connect(). It runs without canonicalization, so a value set
    only in a block that matches the canonical name (or Match canonical/final)
    is not seen there, and dalftui adds its own default.
    """
    marker = f'__dalftui_unset_user_{os.getpid()}__'
    probed = {}
    with tempfile.TemporaryDirectory(prefix='dalftui-ssh-config-') as directory:
        if sys.platform == 'win32':
            from .windows import ssh as windows_ssh
            windows_ssh.secure_ssh_directory(directory)
        wrapper = Path(directory) / 'config'
        include = include_directive(SSH_CONFIG) if SSH_CONFIG.exists() else ''

        def resolve(content, *options, probe=False):
            wrapper.write_text(content, encoding='utf-8')
            # OpenSSH prints UTF-8 whatever the locale code page.
            result = subprocess.run([ssh_executable(), '-G', *options, '-F', str(wrapper), '--', host],
                                    capture_output=True, encoding='utf-8', errors='replace',
                                    timeout=10)
            if result.returncode:
                raise RuntimeError(result.stderr.strip() or 'Could not read SSH configuration')
            values = {}
            for line in result.stdout.splitlines():
                key, _, value = line.partition(' ')
                values.setdefault(key, value)
            if probe:
                probed.clear()
                probed.update((key, values[key]) for key in PROBED_KEYS if key in values)
            return values.get('user', marker)

        # OpenSSH keeps the first User it obtains. The first pass, without DNS, decides
        # most hosts; the marker claims User when no block on that pass set it.
        first = include + f'Host *\n    User {marker}\n'
        # -F skips the system configuration, which plain ssh reads after the user's.
        # It is included only after the User marker, so it never decides User here,
        # as before, but its connection options count as configured. The probe
        # values come last: one printed back means that the key is unset.
        probe = ('Host *\n' + ''.join(f'    {name} {UNSET_PROBE_VALUE}\n' for _, name, _ in
                                      (*KEEPALIVE_OPTIONS, RECONNECT_TIMEOUT_OPTION)))
        system = system_ssh_config()
        # Like ssh, skip a system file that cannot be checked, such as behind a
        # directory this user cannot traverse; os.path.isfile never raises.
        system = include_directive(system) if os.path.isfile(system) else ''
        try:
            user = resolve(first + system + probe, '-o', 'CanonicalizeHostname=no', probe=True)
        except RuntimeError:
            if not system:
                raise
            # Read with -F, the system file is checked as a user file; never let
            # that, rather than the user's configuration, prevent connecting.
            user = resolve(first + probe, '-o', 'CanonicalizeHostname=no', probe=True)

        def settings(user):
            return SshSettings(None if user == marker else user, MappingProxyType(dict(probed)))

        if user != marker or not include:
            return settings(user)
        # Canonicalization or a user's Match final re-parses the configuration, and
        # blocks matching the canonical name can set User then. Match canonical applies
        # only on such a pass; Match final would request one that ssh itself skips.
        # Placed first, the marker claims any such pass; without one, User is unset.
        if resolve(f'Match canonical\n    User {marker}\nMatch all\n' + include) != marker:
            return settings(marker)
        # Placed last, it claims User only when no block on that pass set it, so a
        # configured name equal to ssh's local-account default is still recognized.
        return settings(resolve(include + f'Match canonical\n    User {marker}\n'))


def ssh_base(host, login=None):
    if not valid_host(host):
        raise ValueError('Invalid SSH destination')
    args = [ssh_executable(), '-o', 'RemoteCommand=none']
    if login is not None:
        if not valid_host(login) or '@' in login or '/' in login:
            raise ValueError('Invalid SSH login')
        args.extend(['-l', login])
    return args


def descendants(pid):
    """Return the processes that pid started, directly or not, from ps on Linux and macOS."""
    try:
        listing = subprocess.run(['ps', '-A', '-o', 'pid=', '-o', 'ppid='], stdin=subprocess.DEVNULL,
                                 capture_output=True, text=True, timeout=5, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    children = {}
    for line in listing.splitlines():
        fields = line.split()
        if len(fields) == 2 and all(field.isdigit() for field in fields):
            children.setdefault(int(fields[1]), []).append(int(fields[0]))
    found, pending = [], [pid]
    while pending:
        for child in children.get(pending.pop(), []):
            found.append(child)
            pending.append(child)
    return found


def stop_tree(process):
    """Ask ssh and what it started to end, such as a ProxyJump ssh prompting on the terminal.

    Unlike a kill, SIGTERM lets each restore a terminal left without echo by its password
    prompt. A ProxyCommand child would otherwise outlive an ssh that has not logged in yet,
    and read the keys meant for the countdown or the next login."""
    if sys.platform == 'win32':
        try:  # Windows has no SIGTERM; /T also ends the processes ssh.exe started.
            subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False)
        except (OSError, subprocess.SubprocessError):
            pass
        process.kill()
        return
    started = descendants(process.pid)  # Before ssh ends: its children then lose their parent.
    process.terminate()
    for pid in started:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass  # Already ended.


def run_with_deadline(command, token, env, deadline):
    """Run an ssh that may prompt for a login; stop it after deadline seconds, if given.

    Only stdin is a pipe: on Windows, an output pipe held by a surviving ProxyCommand child
    would block the wait after a kill."""
    if deadline is None:
        return subprocess.run(command, input=token, env=env).returncode
    with subprocess.Popen(command, stdin=subprocess.PIPE, env=env) as process:
        try:
            process.communicate(token, timeout=deadline)
        except subprocess.TimeoutExpired:
            stop_tree(process)
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            raise RuntimeError('Preparing the VS Code bridge on the SSH server took longer than '
                               f'{deadline} s.') from None
        except BaseException:
            process.kill()  # As subprocess.run does, for a Ctrl+C.
            raise
    return process.returncode


def prepare_editor_credentials(host, login, bridge, env, *, check_installation=False,
                               ssh_options=(), deadline=None):
    """Prepare private credentials, or return False when integration is absent.

    deadline, in seconds, bounds the whole preparation, login included."""
    script = remote_bootstrap.prepare_credentials_script(
        bridge, check_installation=check_installation)
    returncode = run_with_deadline([*ssh_base(host, login), '-T', '-o', 'ClearAllForwardings=yes',
                                    *ssh_options, '--', host, 'sh -c ' + shlex.quote(script)],
                                   (bridge.token + '\n').encode('ascii'), env, deadline)
    if check_installation and returncode == 3:
        return False
    if check_installation and returncode == 4:
        print('Remote dalftui cannot declare a supported editor bridge protocol. '
              'Update dalftui from https://github.com/dalf/dalftui on the older machine '
              'and reconnect. Connecting without the VS Code bridge.', file=sys.stderr)
        return False
    if returncode:
        raise RuntimeError('Could not prepare the VS Code bridge credentials on the SSH server.')
    return True


def cleanup_editor_bridge(host, login, bridge, env):
    # The remote trap handles normal exit. Also try after failed setup, cancelled
    # attach, or disconnect, without asking for another password just for cleanup.
    # Output is unused. On Windows, inherited pipes can outlive ssh.exe and make
    # subprocess.run's timeout recovery wait for a surviving ProxyCommand child.
    script = remote_bootstrap.cleanup_script(bridge)
    try:
        subprocess.run([*ssh_base(host, login), '-T', '-n', '-o', 'ClearAllForwardings=yes',
                        '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5',
                        '--', host, 'sh -c ' + shlex.quote(script)], env=env,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.SubprocessError):
        pass


def terminal_supports_rgb(env):
    """Recognize local terminal hints without guessing from xterm-256color."""
    if env.get('TERM_PROGRAM') == 'Apple_Terminal':
        return False  # Older Terminal.app versions use the same TERM name.
    return bool(env.get('WT_SESSION')) or env.get('COLORTERM', '').lower() in ('truecolor', '24bit')


def ssh_command(host, login=None, bridge=None, *, mode='normal', check=None, rgb=False,
                host_label=None, tab_key=None, reconnect=False, ssh_options=()):
    args = [*ssh_base(host, login), '-t', *ssh_options]
    if bridge:
        # Keep the forwarding and its local bridge owned by this SSH window.
        if sys.platform != 'win32':
            args += ['-S', 'none']
        # Both transports must refuse an occupied or disallowed forward.
        args += ['-R', bridge.forward_spec, '-o', 'ExitOnForwardFailure=yes']
    tab = {}
    if tab_key:
        tab['tab_key'] = tab_key
        if reconnect:
            tab['reconnect'] = True
    return [*args, '--', host,
            'sh -c ' + shlex.quote(remote_bootstrap.session_script(
                bridge, mode=mode, check=check, rgb=rgb, host_label=host_label, **tab))]


def unset_options(observed, options):
    """-o arguments for options that configured_settings saw unset."""
    args = []
    for key, name, value in options:
        if observed.get(key) == UNSET_PROBE_VALUE:
            args += ['-o', f'{name}={value}']
    return args


def keepalive_options(observed, env):
    if env.get(KEEPALIVE_ENV, '').strip().lower() == 'off':
        return []
    return unset_options(observed, KEEPALIVE_OPTIONS)


def escape_sequence(observed):
    """How to type ssh's escape for ending a session, or None without one."""
    value = observed.get('escapechar', '~')
    if len(value) == 1 and value.isprintable() and not value.isspace():
        return value + '.'
    control = re.fullmatch(r'\\?\^([@-_a-z])', value)
    return f'Ctrl+{control[1].upper()}, then .' if control else None


def local_terminal():
    if sys.platform == 'win32':
        from .windows import ssh as terminal
    else:
        from .linux import ssh_picker as terminal
    return terminal


def stdin_is_terminal():
    try:
        return sys.stdin is not None and sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


def reconnect_notice(host, mode, check):
    """What a reconnect opens, without promising more than the mode can keep."""
    if mode == 'plain':
        return f'Reconnecting opens a new shell on {host}.'
    if mode == 'check':
        return f'Reconnecting reruns the {check.name} check, then opens a new shell.'
    if mode == 'ops':
        return f'Reconnecting opens a new ops session on {host}.'
    return f'If {host} runs tmux, the session is resumed; otherwise a new shell opens.'


def countdown(terminal, delay):
    """Wait delay seconds for a reconnect; return False when the user closes instead."""
    try:
        with terminal.key_reader() as read_key:
            deadline = time.monotonic() + delay
            while (remaining := deadline - time.monotonic()) > 0:
                seconds = int(remaining) + (remaining % 1 > 0)
                print(f'\rReconnecting in {seconds} s \N{EM DASH} Enter: now, q: close ',
                      end='', flush=True)
                # Wake up when the displayed number changes.
                key = read_key(remaining - seconds + 1)
                if key in ('\r', '\n', '\r\n'):
                    break
                if key in ('q', 'Q', '\x03', '\x04'):
                    print()
                    return False
    except KeyboardInterrupt:
        print()
        return False
    print()
    return True


def ask_to_reconnect(host, status):
    print(f'\nSSH to {host} ended with status {status}.')
    try:
        answer = input('Press Enter to close, or r then Enter to reconnect: ')
    except (EOFError, KeyboardInterrupt):
        return False
    return answer.strip().lower() == 'r'


class Connection:
    """One tab's SSH connection; each attempt has its own editor bridge."""
    def __init__(self, host, login, env, transport, options, observed, terminal):
        self.host, self.login, self.env, self.transport = host, login, env, transport
        self.options, self.terminal = options, terminal
        self.destination = f'{login}@{host}' if login else host
        self.keepalive = keepalive_options(observed, env)
        self.connect_timeout = unset_options(observed, (RECONNECT_TIMEOUT_OPTION,))
        self.escape = escape_sequence(observed)
        # Names this tab's tmux client on the server, across reconnects.
        self.tab_key = secrets.token_hex(TAB_KEY_BYTES)
        self.ended = None

    def attempt(self, reconnect):
        """Return the session's status and duration; raise when setup fails."""
        host, login, env = self.host, self.login, self.env
        timeout = self.connect_timeout if reconnect else []
        command = dict(self.options, tab_key=self.tab_key)
        if reconnect:
            command['reconnect'] = True
        if self.keepalive or timeout:
            command['ssh_options'] = self.keepalive + timeout
        # Preparation logs in first, so it gets the session's keepalives; only a reconnect,
        # which nobody may be watching, also gets a deadline that ends a stall after login.
        prepare = {'ssh_options': self.keepalive + timeout} if self.keepalive or timeout else {}
        if reconnect:
            prepare['deadline'] = RECONNECT_PREPARE_SECONDS
        bridge = EditorBridge(self.destination, env, self.transport)
        prepared = None
        self.ended = None
        try:
            prepared = prepare_editor_credentials(host, login, bridge, env, check_installation=True,
                                                  **prepare)
            started = time.monotonic()
            if prepared:
                with bridge:
                    status = subprocess.run(ssh_command(host, login, bridge, **command), env=env).returncode
            else:
                status = subprocess.run(ssh_command(host, login, **command), env=env).returncode
            # Kept for a Ctrl+C that interrupts the cleanup below.
            self.ended = status, time.monotonic() - started
            return self.ended
        finally:
            # Stop accepting/launching before any potentially slow cleanup SSH.
            if prepared is not False:
                cleanup_editor_bridge(host, login, bridge, env)

    def run(self):
        reconnect = established = False
        failures = 0
        while True:
            if reconnect:
                # The dead session's tmux may have left its own title.
                self.terminal.set_terminal_title(self.options['host_label'])
                print(f'Reconnecting to {self.host} …', flush=True)
            else:
                print(f'Connecting to {self.host} …', flush=True)
            lost = stable = False
            lasted = 0
            try:
                status, lasted = self.attempt(reconnect)
                stable = lasted >= STABLE_SESSION_SECONDS
                lost = status == 255
            except KeyboardInterrupt:
                if self.ended:
                    # The session had ended; Ctrl+C stopped only the cleanup SSH,
                    # which waits on a lost network, so the session's end decides.
                    status, lasted = self.ended
                    stable = lasted >= STABLE_SESSION_SECONDS
                    lost = status == 255
                elif not reconnect:
                    return 130
                else:
                    # Cancelled while a reconnect asked for a password, for example.
                    status = 130
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                print(error, file=sys.stderr)
                status, lost = 1, True
            except (EOFError, ValueError) as error:
                print(error, file=sys.stderr)
                status = 1
            if status == 0:
                return 0
            if status == 255:
                # A dead remote tmux cannot restore the terminal modes it changed.
                self.terminal.reset_terminal_modes()
            if stable:
                established = True
            if stable and (not reconnect or lasted >= BACKOFF_RESET_SECONDS):
                failures = 0
            elif reconnect and lost:
                failures += 1
            if stable and lost:
                print(f'\nConnection to {self.host} lost.')
                if self.escape:
                    print(f'Tip: when a session freezes, press Enter, then {self.escape} to end it at once.')
            if lost and established and stdin_is_terminal() and failures < len(RECONNECT_DELAYS):
                if not stable:
                    print(f'\nCould not reconnect to {self.host}.')
                else:
                    print(reconnect_notice(self.host, self.options.get('mode', 'normal'),
                                          self.options.get('check')))
                    if self.escape:
                        print(f'Ending a session with {self.escape} also reconnects; '
                              'press q here to close the window.')
                if not countdown(self.terminal, RECONNECT_DELAYS[failures]):
                    return status
            else:
                if lost and established and failures >= len(RECONNECT_DELAYS):
                    print(f'\nStopped reconnecting to {self.host} after {failures} attempts.')
                if not ask_to_reconnect(self.host, status):
                    return status
                failures = 0
            reconnect = True


def connect(host, transport=None, *, mode='normal', check=None):
    env = dict(os.environ)
    rgb = sys.stdout.isatty() and terminal_supports_rgb(env)
    env['TERM'] = 'xterm-256color'
    env.pop('TMUX', None)
    env.pop('TMUX_PANE', None)
    env.pop(SOCKET_ENV, None)
    env.pop(TOKEN_ENV, None)
    try:
        options = {'rgb': True} if rgb else {}
        if mode != 'normal':
            options['mode'] = mode
        if mode == 'check':
            selected = next((item for item in saved_checks(host) if item.name == check), None)
            if selected is None:
                raise ValueError(f'No saved check {check!r} is configured for {host}')
            options['check'] = selected
        login = None
        user, observed = configured_settings(host)
        if user is None:
            while not login:
                value = input(f'SSH login for {host}: ').strip()
                if valid_host(value) and '@' not in value and '/' not in value:
                    login = value
                else:
                    print('Enter a username, such as alice.')
        terminal = local_terminal()
        options['host_label'] = f'{login or user}@{host.rsplit("@", 1)[-1]}'
        terminal.set_terminal_title(options['host_label'])
        connection = Connection(host, login, env, transport, options, observed, terminal)
    except KeyboardInterrupt:
        return 130
    except (OSError, RuntimeError, subprocess.TimeoutExpired, EOFError, ValueError) as error:
        print(error, file=sys.stderr)
        print(f'\nSSH to {host} ended with status 1.')
        try:
            input('Press Enter to close this window.')
        except (EOFError, KeyboardInterrupt):
            pass
        return 1
    return connection.run()


def open_picker_tab(client_pid, client_tty, *, refresh=False, bridge=None):
    """Linux Ctrl+B F2: open a kitty tab that picks a host; return an exit status."""
    from .linux import ssh_picker, tmux_editor
    try:
        ssh_picker.open_picker_tab(client_pid, refresh=refresh, bridge=bridge)
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        message = f'SSH picker: {error}'
        if not client_tty:
            print(message, file=sys.stderr)
            return 1
        # tmux runs this with run-shell -b, which would cover the pane with any output
        # or failure status in view mode; the client's status line shows the error.
        tmux_editor.notify_error(message, client_tty)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument('--connect', metavar='HOST')
    action.add_argument('--pick', action='store_true',
                        help='Choose a host in a full-screen grid and connect here (Windows default)')
    action.add_argument('--list', action='store_true', help='Print the host list without connecting')
    action.add_argument('--new-tab', action='store_true',
                        help='Linux: open a kitty tab in the --client-pid window and choose a host '
                             'there; Esc closes the tab')
    session = parser.add_mutually_exclusive_group()
    session.add_argument('--plain', action='store_true', help='With --connect: bypass tmux')
    session.add_argument('--ops', action='store_true', help='With --connect: open three ops panes')
    session.add_argument('--check', metavar='NAME', help='With --connect: run a saved check, then a shell')
    parser.add_argument('--refresh-hosts', action='store_true',
                        help='Recompute the picker host list instead of using its cache')
    parser.add_argument('--bridge', choices=('unix', 'tcp'),
                        help='Desktop editor bridge listener; the server side is always a '
                             'private Unix socket (default: TCP on Windows, Unix socket elsewhere)')
    parser.add_argument('--terminal-type', default='',
                        help='macOS: the tmux client terminal type; iTerm2 opens iTerm2, otherwise Terminal.app')
    parser.add_argument('--client-pid', type=int,
                        help='Linux: the tmux client process, whose kitty window gets the new tab')
    parser.add_argument('--client-tty', help='Linux: with --new-tab, the tmux client that shows errors')
    args = parser.parse_args()
    if sys.version_info < (3, 11):
        parser.error('Python 3.11 or newer is required.')
    if args.connect is not None and not args.connect.strip():
        parser.error('--connect requires a host')
    if args.connect and args.refresh_hosts:
        parser.error('--refresh-hosts cannot be used with --connect')
    if (args.plain or args.ops or args.check is not None) and not args.connect:
        parser.error('--plain, --ops and --check require --connect HOST')
    if args.new_tab and (args.client_pid is None or not sys.platform.startswith('linux')):
        parser.error('--new-tab requires Linux and --client-pid')
    refresh_options = {'refresh': True} if args.refresh_hosts else {}
    if args.connect:
        selection = args.connect
        if args.plain or args.ops or args.check is not None:
            mode = 'plain' if args.plain else 'ops' if args.ops else 'check'
            selection = HostAction(args.connect, mode, args.check)
        return connect_selection(selection, args.bridge)
    if args.list:
        print('\n'.join(target_hosts(**refresh_options)))
        return 0
    if sys.platform == 'win32' or args.pick:
        try:
            host = pick_host(**refresh_options)
            return connect_selection(host, args.bridge) if host else 0
        except KeyboardInterrupt:
            return 130
        except (OSError, RuntimeError, UnicodeError) as error:
            print(f'Could not choose an SSH host: {error}', file=sys.stderr)
            if sys.platform != 'win32':
                # kitty closes a Ctrl+Shift+F2 tab when --pick exits; Windows Terminal
                # keeps a tab whose program failed.
                try:
                    input('Press Enter to close this window.')
                except (EOFError, KeyboardInterrupt):
                    pass
            return 1
    if args.new_tab:  # Linux only, and never with --pick.
        status = open_picker_tab(args.client_pid, args.client_tty, bridge=args.bridge, **refresh_options)
    else:
        from .linux import ssh_picker
        status = ssh_picker.run_picker(parser, **refresh_options, terminal_type=args.terminal_type,
                                       client_pid=args.client_pid, bridge=args.bridge)
    return status


if __name__ == '__main__':
    raise SystemExit(main())
