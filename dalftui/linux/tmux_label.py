"""Read the active program's Git context for an asynchronous tmux tab label."""
import argparse
import ctypes
from pathlib import Path
import subprocess
import sys

# Linux exposes each process's terminal and argv here; macOS has no /proc.
PROC = Path('/proc')
MACOS = sys.platform == 'darwin'

# OpenSSH's getopt string, split into flags and options that take a value.
SSH_FLAGS = frozenset('46AaCfGgKkMNnqsTtVvXxYy')
SSH_VALUE_OPTIONS = frozenset('BbcDEeFIiJLlmOoPpQRSWw')
# These print configuration, a version or a query result instead of connecting.
SSH_NO_DESTINATION = frozenset('GVQ')


def git_output(folder, *arguments):
    """Bound each metadata lookup and leave Git's index untouched."""
    try:
        result = subprocess.run(['git', '--no-optional-locks', '-C', folder, *arguments],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                encoding='utf-8', errors='replace', timeout=1)
    except (OSError, subprocess.TimeoutExpired):
        return ''
    return result.stdout.removesuffix('\n') if result.returncode == 0 else ''


def location_label(folder):
    """Match the shell's repo@ref convention, or use the directory outside Git."""
    if not folder:
        return '?'
    fallback = Path(folder).name or folder
    root = git_output(folder, 'rev-parse', '--show-toplevel')
    if not root:
        return fallback
    reference = git_output(folder, 'symbolic-ref', '--quiet', '--short', 'HEAD')
    if not reference:
        reference = (git_output(folder, 'describe', '--tags', '--exact-match', 'HEAD')
                     or git_output(folder, 'rev-parse', '--short=7', 'HEAD'))
    name = Path(root).name or root
    return f'{name}@{reference}' if reference else name


def config_user(value):
    """Return the user that an -o option sets, or None for another keyword."""
    value = value.strip()
    end = next((index for index, char in enumerate(value) if char in '= \t'), len(value))
    keyword, rest = value[:end], value[end:].strip(' \t')
    if rest.startswith('='):
        rest = rest[1:].strip(' \t')
    if keyword.lower() != 'user' or not rest:
        return None
    if len(rest) > 1 and rest[0] == rest[-1] == '"':
        rest = rest[1:-1]
    return rest or None


def split_destination(word):
    """Split [user@]host or ssh://[user@]host[:port] into (user, host)."""
    uri = word.startswith('ssh://')
    if uri:
        word = word.removeprefix('ssh://').removesuffix('/')
        if '/' in word:
            return None, ''
    user, at, host = word.rpartition('@')
    if not at:
        user = None
    if host.startswith('[') and ']' in host:
        host = host[1:host.index(']')]
    elif uri and host.count(':') == 1:
        host = host.partition(':')[0]
    return user or None, host


def ssh_destination(argv):
    """Return ssh's user@host or host as its own parser reads argv, or None.

    Like OpenSSH, option parsing restarts after the destination; the first
    other word starts the remote command. The first user given wins, whether
    from -l, -o User= or user@. Unknown options give up rather than guess.
    """
    user = host = None
    words = list(argv[1:])
    index = 0
    while index < len(words):
        word = words[index]
        index += 1
        if word == '--':
            if host is None and index < len(words):
                found_user, host = split_destination(words[index])
                user = user or found_user
            break
        if not word.startswith('-') or word == '-':
            if host is not None:
                break
            found_user, host = split_destination(word)
            user = user or found_user
            continue
        position = 1
        while position < len(word):
            letter = word[position]
            position += 1
            if letter in SSH_NO_DESTINATION:
                return None
            if letter in SSH_FLAGS:
                continue
            if letter not in SSH_VALUE_OPTIONS:
                return None
            value = word[position:]
            if not value:
                if index >= len(words):
                    return None
                value = words[index]
                index += 1
            if letter == 'l':
                user = user or value or None
            elif letter == 'o':
                user = user or config_user(value)
            break
    if not host:
        return None
    return f'{user}@{host}' if user else host


def parse_procargs2(data):
    """Decode macOS KERN_PROCARGS2: argc, the exec path, padding, then argv."""
    if len(data) < 4:
        return None
    count = int.from_bytes(data[:4], sys.byteorder)
    _path, _, rest = data[4:].partition(b'\0')
    parts = rest.lstrip(b'\0').split(b'\0')
    if count < 1 or len(parts) <= count:
        return None
    return [part.decode(errors='replace') for part in parts[:count]]


def macos_arguments(pid):
    """Read a process's raw argument area with sysctl; ps would lose boundaries."""
    libc = ctypes.CDLL(None, use_errno=True)
    libc.sysctl.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p,
                            ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t]
    libc.sysctl.restype = ctypes.c_int
    size = ctypes.c_size_t(ctypes.sizeof(ctypes.c_int))
    maximum = ctypes.c_int(0)
    argmax = (ctypes.c_int * 2)(1, 8)  # CTL_KERN, KERN_ARGMAX
    if libc.sysctl(argmax, 2, ctypes.byref(maximum), ctypes.byref(size), None, 0) or maximum.value <= 0:
        return None
    buffer = ctypes.create_string_buffer(maximum.value)
    size = ctypes.c_size_t(maximum.value)
    procargs = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
    if libc.sysctl(procargs, 3, buffer, ctypes.byref(size), None, 0):
        return None
    return buffer.raw[:size.value]


def foreground_argv(pid):
    """Return the argv of the foreground job on pid's terminal, or None."""
    try:
        stat = PROC / str(pid) / 'stat'
        if stat.exists():
            fields = stat.read_text(errors='replace')
            group = int(fields[fields.rindex(')') + 2:].split()[5])
            if group <= 0:
                return None
            raw = (PROC / str(group) / 'cmdline').read_bytes()
            return [part.decode(errors='replace') for part in raw.split(b'\0')[:-1]] or None
        if not MACOS:
            return None
        result = subprocess.run(['ps', '-o', 'tpgid=', '-p', str(pid)], stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, encoding='utf-8', timeout=1)
        group = result.stdout.strip()
        if result.returncode or not group.isdigit() or int(group) <= 0:
            return None
        data = macos_arguments(int(group))
        return parse_procargs2(data) if data else None
    except (OSError, ValueError, IndexError, AttributeError, subprocess.TimeoutExpired):
        return None


def ssh_label(pid):
    """Return the destination of a foreground ssh on pid's terminal, or None."""
    argv = foreground_argv(pid)
    if not argv or Path(argv[0]).name != 'ssh':
        return None
    return ssh_destination(argv)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Print a tmux pane's repository and branch or directory.")
    parser.add_argument('--ssh-pid', type=int, metavar='PID',
                        help="print the destination of the foreground ssh on this process's terminal")
    parser.add_argument('folder')
    args = parser.parse_args(argv)
    label = (ssh_label(args.ssh_pid) if args.ssh_pid is not None else None) or location_label(args.folder)
    # A filename or ssh argument may contain line breaks, terminal controls or
    # tmux style syntax. Keep one printable line and escape hashes for the
    # status-line renderer.
    label = ''.join(char for char in label if char.isprintable())
    print(label.replace('#', '##'))
    return 0
