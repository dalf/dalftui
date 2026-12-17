"""Desktop SSH picker and kitty tab, Terminal.app or iTerm2 window launching."""
from contextlib import contextmanager
try:
    import curses
except ImportError:
    curses = None
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile


def host_cache_path():
    directory = Path(os.environ.get('XDG_CACHE_HOME', ''))
    if not directory.is_absolute():
        directory = Path.home() / '.cache'
    return directory / 'dalftui/hosts-cache.json'


def set_terminal_title(title):
    """Set the outer terminal title before starting the remote shell or tmux."""
    if not sys.stdout.isatty():
        return
    title = ''.join(char for char in title if char.isprintable())
    try:
        sys.stdout.write(f'\x1b]2;{title}\x07')
        sys.stdout.flush()
    except (OSError, UnicodeError):
        # An unsupported terminal or output encoding must not block SSH.
        pass


# Modes that a remote tmux or editor may leave on when its connection dies:
# alternate screen, hidden cursor, colors, mouse and focus reports, bracketed
# paste, application keys, and xterm/kitty keyboard enhancements.
TERMINAL_MODES_RESET = ('\x1b[?1049l\x1b[?25h\x1b[0m\x1b[?1000l\x1b[?1002l\x1b[?1003l'
                        '\x1b[?1006l\x1b[?1004l\x1b[?2004l\x1b[?1l\x1b>\x1b[>4m\x1b[<u')


def reset_terminal_modes():
    """Make the terminal readable again after a connection ended abruptly."""
    if not sys.stdout.isatty():
        return
    try:
        sys.stdout.write(TERMINAL_MODES_RESET)
        sys.stdout.flush()
    except (OSError, UnicodeError):
        pass


@contextmanager
def key_reader():
    """Yield read(timeout): one key press, as text, or None when none came in time.

    The terminal returns to its previous mode on exit, also after Ctrl+C, which
    still interrupts. Keys typed before, such as those meant for a frozen
    session, are discarded. Raise OSError without a usable terminal.
    """
    import select
    import termios
    try:
        descriptor = sys.stdin.fileno()
        saved = termios.tcgetattr(descriptor)
    except (AttributeError, ValueError, termios.error) as error:
        raise OSError(f'No terminal to read keys from: {error}') from error

    def read(timeout):
        if not select.select([descriptor], [], [], max(timeout, 0))[0]:
            return None
        # A multi-byte key, such as an arrow, arrives as one read.
        data = os.read(descriptor, 64)
        return data.decode('utf-8', errors='replace') if data else '\x04'

    try:
        # Without line editing or echo; Ctrl+C still interrupts.
        keys = termios.tcgetattr(descriptor)
        keys[3] &= ~(termios.ICANON | termios.ECHO)
        keys[6][termios.VMIN], keys[6][termios.VTIME] = 1, 0
        termios.tcsetattr(descriptor, termios.TCSANOW, keys)
        termios.tcflush(descriptor, termios.TCIFLUSH)
        yield read
    except termios.error as error:
        raise OSError(f'Could not read keys: {error}') from error
    finally:
        try:
            termios.tcsetattr(descriptor, termios.TCSADRAIN, saved)
        except termios.error:
            pass


class PickerScreen:
    """Adapt curses to the shared grid without importing it on Windows."""
    def __init__(self, screen):
        self.screen = screen
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_CYAN, -1)
        curses.init_pair(2, curses.COLOR_WHITE, -1)
        curses.init_pair(3, 246 if curses.COLORS >= 256 else curses.COLOR_WHITE, -1)
        curses.set_escdelay(25)

    def size(self):
        height, width = self.screen.getmaxyx()
        return width, height

    def draw(self, cells):
        from ..host_picker import cell_width
        self.screen.erase()
        styles = {'normal': curses.color_pair(2),
                  'heading': curses.color_pair(1) | curses.A_BOLD,
                  'muted': curses.color_pair(3),
                  'selected': curses.color_pair(2) | curses.A_REVERSE | curses.A_BOLD}
        for y, x, text, style in cells:
            try:
                self.screen.addnstr(y, x, text, len(text), styles[style])
            except curses.error:
                pass  # A resize may happen between layout and drawing.
        try:
            query = next((text for y, _, text, _ in cells if y == 2), '')
            self.screen.move(2, min(self.size()[0] - 2, 1 + cell_width(query)))
        except curses.error:
            pass
        self.screen.refresh()

    def read_key(self):
        key = self.screen.get_wch()
        keys = {curses.KEY_UP: 'up', curses.KEY_DOWN: 'down',
                curses.KEY_LEFT: 'left', curses.KEY_RIGHT: 'right',
                curses.KEY_HOME: 'home', curses.KEY_END: 'end',
                curses.KEY_PPAGE: 'page_up', curses.KEY_NPAGE: 'page_down',
                curses.KEY_BACKSPACE: 'backspace', curses.KEY_ENTER: 'enter',
                curses.KEY_BTAB: 'back_tab', curses.KEY_RESIZE: None,
                curses.KEY_F0 + 4: 'details', curses.KEY_F0 + 5: 'plain',
                curses.KEY_F0 + 6: 'ops', curses.KEY_F0 + 7: 'checks',
                '\x1b': 'cancel', '\x03': 'cancel', '\x04': 'eof',
                '\r': 'enter', '\n': 'enter', '\x7f': 'backspace', '\b': 'backspace',
                '\x0f': 'connect_typed', '\x15': 'clear', '\t': 'tab'}
        return keys.get(key, key if isinstance(key, str) else None)


def pick(screen, hosts, *, action=None):
    from .. import host_picker, ssh
    action = action or ('opens a new window' if sys.platform == 'darwin' else 'opens a new tab')
    return host_picker.pick(PickerScreen(screen), hosts, ssh.validate_picker_host, action=action,
                            details=ssh.connection_details, checks=ssh.saved_checks)

def open_mac_window(command, app):
    """Run command in a new window of a macOS terminal app through a private .command file."""
    directory = tempfile.mkdtemp(prefix='dalftui-ssh-')
    script = Path(directory) / 'ssh.command'
    # The new window's login shell runs the file, which removes itself before connecting.
    script.write_text(f'#!/bin/sh\nrm -rf -- {shlex.quote(directory)}\nexec {shlex.join(command)}\n',
                      encoding='utf-8')
    script.chmod(0o700)
    result = subprocess.run(['open', '-a', app, str(script)], stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, check=False)
    if result.returncode:
        shutil.rmtree(directory, ignore_errors=True)
        raise RuntimeError(result.stderr.strip() or f'Could not open {app}')


def bridge_arguments(bridge):
    """Forward the editor bridge transport to the ssh_picker.py that connects."""
    return ['--bridge', bridge] if bridge else []


def open_window(host, terminal_type='', client_pid=None, bridge=None):
    from .. import ssh
    from ..host_picker import HostAction

    selection = host
    if isinstance(selection, HostAction):
        host = selection.host
    command = [sys.executable, str(ssh.CHECKOUT_ROOT / 'bin/ssh_picker.py'), '--connect', host,
               *ssh.action_arguments(selection), *bridge_arguments(bridge)]
    if sys.platform == 'darwin':
        # tmux reports iTerm2's XTVERSION reply; Terminal.app sends none.
        open_mac_window(command, 'iTerm' if terminal_type.startswith('iTerm2') else 'Terminal')
        return

    # Ctrl+B F2 bindings from before --new-tab still run this popup path until tmux
    # reloads. The tab title is the user@host title that --connect sets.
    launch_kitty_tab(command, client_pid)


def open_picker_tab(client_pid, *, refresh=False, bridge=None):
    """Ctrl+B F2: pick in a new kitty tab, which connects there or closes on Esc."""
    from .. import ssh

    command = [sys.executable, str(ssh.CHECKOUT_ROOT / 'bin/ssh_picker.py'), '--pick', *bridge_arguments(bridge)]
    launch_kitty_tab([*command, '--refresh-hosts'] if refresh else command, client_pid)


def launch_kitty_tab(command, client_pid):
    """Run command in a new tab of the kitty window that shows this tmux client."""
    # This helper's environment belongs to the kitty that started the tmux server;
    # the tmux client's names the kitty window where the key was pressed.
    from .tmux_editor import client_environment
    client = client_environment(client_pid) if client_pid else {}
    socket, window = client.get('KITTY_LISTEN_ON'), client.get('KITTY_WINDOW_ID')
    # Other terminals started from kitty inherit KITTY_* but replace TERM.
    if not socket or not window or client.get('TERM') != 'xterm-kitty':
        raise RuntimeError('Open the picker in a kitty window started after ./install; '
                           'this tmux client has no kitty remote control socket')
    kitten = shutil.which('kitten')
    if not kitten:
        raise RuntimeError('kitten was not found in PATH')
    result = subprocess.run([kitten, '@', '--to', socket, 'launch', '--type=tab',
                             '--match', f'window_id:{window}', '--', *command],
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or 'Could not open a kitty tab')


def run_picker(parser, *, refresh=False, terminal_type='', client_pid=None, bridge=None):
    from .. import ssh

    if curses is None:
        parser.error('The SSH picker requires Python curses support. Use --connect HOST to connect directly.')
    try:
        hosts = ssh.target_hosts(refresh=True) if refresh else ssh.target_hosts()
        host = curses.wrapper(pick, hosts)
        if host:
            open_window(host, terminal_type, client_pid, bridge)
    except (OSError, RuntimeError, curses.error) as error:
        print(f'Could not open SSH window: {error}', file=sys.stderr)
        try:
            input('Press Enter to return.')
        except (EOFError, KeyboardInterrupt):
            pass
        return 1
    return 0
