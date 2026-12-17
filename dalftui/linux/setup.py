"""Install stable configuration loaders and reload them without restarting sessions."""
from dataclasses import dataclass, field, replace
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time

# Portable JSONC editing shared with the Windows setup.
from ..windows.terminal_settings import (MISSING, PROMPT_FONT, VSCODE_SETTINGS, clean_jsonc, removed_vscode_settings,
                                         vscode_differences, vscode_settings)

MARKER = '# Managed by dalftui.'
PROFILE_MARKER = '# dalftui-profile: '
PROFILES = ('desktop', 'server', 'macos')
# kitty is not used on macOS; a new Mac installation uses Terminal.app or iTerm2.
DEFAULT_PROFILE = 'macos' if sys.platform == 'darwin' else 'desktop'
PROMPT_MARKER = '# dalftui: Oh My Posh prompt'
VSCODE_RECORD_VERSION = 1
# French variants with the AZERTY digit row; not bepo, ergol, afnor, dvorak, mac or Belgian be.
AZERTY_VARIANTS = ('', 'oss', 'oss_latin9', 'oss_nodeadkeys', 'latin9', 'latin9_nodeadkeys', 'nodeadkeys', 'azerty')
SYSTEM_KEYBOARD = Path('/etc/default/keyboard')
REPO = Path(__file__).resolve().parents[2]
LOCAL_TMUX = '# Personal tmux settings. Loaded after the shared dalftui configuration.\n'
LOCAL_KITTY = ('# Personal kitty settings. This file stays outside the repository.\n'
               '# Example:\n# font_size 11.0\n')
KITTY_DESKTOP = (f'{MARKER} Opens kitty windows in one process.\n'
                 '[Desktop Entry]\nVersion=1.0\nType=Application\nName=kitty\n'
                 'GenericName=Terminal emulator\nComment=Fast, feature-rich, GPU based terminal\n'
                 'TryExec=kitty\nStartupNotify=true\nExec=kitty -1\nIcon=kitty\n'
                 'Categories=System;TerminalEmulator;\nX-TerminalArgExec=--\n'
                 'X-TerminalArgTitle=--title\nX-TerminalArgAppId=--class\n'
                 'X-TerminalArgDir=--working-directory\nX-TerminalArgHold=--hold\n').encode()
# Discover the directory before .zshrc/.zlogin can change it or initialize a prompt.
# -f skips user startup; /etc/zshenv still runs automatically. Enable the normal
# startup options while sourcing the files that select an interactive login rc.
ZSH_RC_PROBE = r'''
setopt rcs
if [[ -r ${ZDOTDIR:-$HOME}/.zshenv ]]; then
    builtin source "${ZDOTDIR:-$HOME}/.zshenv"
fi
if [[ -o rcs && -o globalrcs && -r /etc/zprofile ]]; then
    builtin source /etc/zprofile
fi
if [[ -o rcs && -r ${ZDOTDIR:-$HOME}/.zprofile ]]; then
    builtin source "${ZDOTDIR:-$HOME}/.zprofile"
fi
builtin printf '\0DALFTUI_ZDOTDIR\0%s\0' "${ZDOTDIR:-$HOME}"
unsetopt rcs
'''


def xdg_directory(name, default):
    value = os.environ.get(name)
    return Path(value) if value and Path(value).is_absolute() else Path.home() / default


@dataclass(frozen=True)
class Paths:
    home_dir: Path
    config_dir: Path
    state_dir: Path
    data_dir: Path | None = None  # None means home_dir/.local/share.

    @classmethod
    def current(cls):
        return cls(Path.home(), xdg_directory('XDG_CONFIG_HOME', '.config'),
                   xdg_directory('XDG_STATE_HOME', '.local/state'),
                   xdg_directory('XDG_DATA_HOME', '.local/share'))

    @property
    def root(self):
        return self.config_dir / 'dalftui'

    @property
    def kitty(self):
        return self.config_dir / 'kitty/kitty.conf'

    @property
    def kitty_desktop(self):
        return (self.data_dir or self.home_dir / '.local/share') / 'applications/kitty.desktop'

    @property
    def tmux(self):
        return self.home_dir / '.tmux.conf'

    @property
    def bashrc(self):
        return self.home_dir / '.bashrc'

    @property
    def zshrc(self):
        """Honor ZDOTDIR from interactive login startup without loading the prompt."""
        zdotdir = os.environ.get('ZDOTDIR')
        if shutil.which('zsh'):
            try:
                result = subprocess.run(['zsh', '-f', '-i', '-l', '-c', ZSH_RC_PROBE], stdin=subprocess.DEVNULL,
                                        env=dict(os.environ, HOME=str(self.home_dir)),
                                        capture_output=True, text=True, timeout=10)
                _, marker, value = result.stdout.rpartition('\0DALFTUI_ZDOTDIR\0')
                value, end, _ = value.partition('\0')
                if result.returncode == 0 and marker and end:
                    zdotdir = value
            except (OSError, subprocess.SubprocessError):
                pass
        return (Path(zdotdir) if zdotdir and Path(zdotdir).is_absolute() else self.home_dir) / '.zshrc'

    @property
    def vscode_settings(self):
        if sys.platform == 'darwin':
            return self.home_dir / 'Library/Application Support/Code/User/settings.json'
        return self.config_dir / 'Code/User/settings.json'


@dataclass(frozen=True)
class Snapshot:
    kind: str
    value: bytes | str
    mode: int = 0o644
    # The file's group; None lets write use the default. Not compared: check reports content, not ownership.
    group: int | None = field(default=None, compare=False)


class RefusedPath(ValueError):
    """A directory or special file stands where install would write; install refuses to replace it."""


class EditedPrompt(ValueError):
    """The line after a prompt marker is not a dalftui prompt loader; install refuses to guess."""


def snapshot(path):
    if path.is_symlink():
        return Snapshot('link', os.readlink(path))
    if not path.exists():
        return None
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise RefusedPath(f'Refusing to replace a directory or special file: {path}')
    return Snapshot('file', path.read_bytes(), stat.S_IMODE(info.st_mode), info.st_gid)


@dataclass(frozen=True)
class Planned:
    """A path install manages: what it holds, what install would make it, and why install refuses to.

    wanted is None when install refuses before it can compute it, such as for a directory in
    place of ~/.bashrc or a directory that ~/.bashrc links to."""
    role: str
    path: Path
    previous: Snapshot | None
    wanted: Snapshot | None
    error: str | None = None
    edited: bool = False

    @property
    def changed(self):
        return self.error is not None or self.previous != self.wanted


def write(path, item):
    """Replace a regular file or symlink without modifying its previous target."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=f'.{path.name}.', dir=path.parent)
    temporary = Path(name)
    try:
        if item.kind == 'file':
            with os.fdopen(descriptor, 'wb') as stream:
                stream.write(item.value)
                stream.flush()
                os.fsync(stream.fileno())
                mode = item.mode
                # The group is set before the mode, so group bits never apply to another group.
                if item.group is not None and os.fstat(stream.fileno()).st_gid != item.group:
                    try:
                        os.fchown(stream.fileno(), -1, item.group)
                    except OSError:  # EPERM when not a member, EINVAL when unmapped in a user namespace.
                        mode = mode & ~0o070 | (mode & 0o007) << 3  # No more for the group than others.
                os.fchmod(stream.fileno(), mode)
        else:
            os.close(descriptor)
            temporary.unlink()
            temporary.symlink_to(item.value)
        os.replace(temporary, path)
    finally:
        if temporary.exists() or temporary.is_symlink():
            temporary.unlink()


def tmux_quote(value):
    return '"' + str(value).replace('\\', '\\\\').replace('"', '\\"').replace('$', '\\$') + '"'


def installed_profile(paths=None):
    """The private tmux loader records the mode; old installations are desktops."""
    paths = paths or Paths.current()
    if not paths.tmux.exists():
        return DEFAULT_PROFILE
    content = paths.tmux.read_text()
    if not content.startswith(MARKER):
        return DEFAULT_PROFILE
    for line in content.splitlines():
        if line.startswith(PROFILE_MARKER):
            profile = line[len(PROFILE_MARKER):]
            if profile not in PROFILES:
                raise ValueError(f'Unknown installation mode in {paths.tmux}: {profile}')
            return profile
    return 'desktop'


def loaders(paths, profile='desktop', *, legacy=False, azerty=False):
    # globinclude skips a missing local.conf without a warning.
    kitty = (f'{MARKER} Edit local.conf for personal settings.\n'
             f'include {paths.root / "config/kitty.conf"}\n'
             + (f'include {paths.root / "config/kitty-azerty.conf"}\n' if azerty else '')
             + 'globinclude local.conf\n')
    tmux = f'{MARKER} Edit the local.conf below for personal settings.\n'
    if not legacy:
        tmux += f'{PROFILE_MARKER}{profile}\nset -g @dalftui_profile {profile}\n'
    tmux += (f'source-file {tmux_quote(paths.root / "config/tmux.conf")}\n'
            f'source-file -q {tmux_quote(paths.config_dir / "tmux/local.conf")}\n')
    return kitty.encode(), tmux.encode()


def known_tmux(paths):
    return {loaders(paths, mode)[1] for mode in PROFILES} | {loaders(paths, legacy=True)[1]}


def known_kitty(paths):
    return {loaders(paths, azerty=azerty)[0] for azerty in (False, True)}


def command_output(*command):
    """Return a command's output, or '' when it is missing, slow or fails."""
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return ''
    return result.stdout if result.returncode == 0 else ''


def keyboard_layout(paths):
    """Return the first (layout, variant, source) found, or None. setxkbmap is wrong under Wayland."""
    def first(value):
        return value.split(',')[0].strip()
    if os.environ.get('XKB_DEFAULT_LAYOUT'):  # Plasma exports these.
        return (first(os.environ['XKB_DEFAULT_LAYOUT']), first(os.environ.get('XKB_DEFAULT_VARIANT', '')),
                'XKB_DEFAULT_LAYOUT')
    try:
        section, values = None, {}
        for line in (paths.config_dir / 'kxkbrc').read_text(encoding='utf-8').splitlines():
            if line.startswith('['):
                section = line.strip()
            elif section == '[Layout]' and '=' in line:
                key, _, value = line.partition('=')
                values[key.strip()] = value
        if values.get('Use', '').strip() == 'true' and first(values.get('LayoutList', '')):
            return first(values['LayoutList']), first(values.get('VariantList', '')), 'kxkbrc'
    except (OSError, UnicodeDecodeError):
        pass
    source = re.search(r"\('([^']*)', '([^']*)'\)",
                       command_output('gsettings', 'get', 'org.gnome.desktop.input-sources', 'sources'))
    if source:
        layout, _, variant = source.group(2).partition('+') if source.group(1) == 'xkb' else (source.group(2), '', '')
        return layout, variant, 'GNOME input sources'
    status, source = command_output('localectl', 'status'), 'localectl'
    layout, variant = re.search(r'X11 Layout: *([^\s(]\S*)', status), re.search(r'X11 Variant: *([^\s(]\S*)', status)
    if not layout:
        try:
            content, source = SYSTEM_KEYBOARD.read_text(encoding='utf-8'), str(SYSTEM_KEYBOARD)
        except (OSError, UnicodeDecodeError):
            return None
        layout = re.search(r'^XKBLAYOUT=["\']?([^"\'\n]*)', content, re.M)
        variant = re.search(r'^XKBVARIANT=["\']?([^"\'\n]*)', content, re.M)
    if layout and first(layout.group(1)):
        return first(layout.group(1)), first(variant.group(1) if variant else ''), source
    return None


def azerty_keyboard(choice='auto', paths=None, label='Keyboard:'):
    """Decide whether kitty gets the AZERTY tab keys, printing what decided it after label."""
    if choice != 'auto':
        print(f'{label} {choice} (--keyboard)')
        return choice == 'azerty'
    found = keyboard_layout(paths or Paths.current())
    azerty = bool(found) and found[0] == 'fr' and found[1] in AZERTY_VARIANTS
    name = found and found[0] + (f'+{found[1]}' if found[1] else '')
    print(f'{label} {"azerty" if azerty else "other"} '
          + (f'({name} from {found[2]})' if found else '(no layout found)'))
    return azerty


def dependencies(profile='desktop'):
    if profile not in PROFILES:
        raise ValueError(f'Unknown installation mode: {profile}')
    if not sys.platform.startswith('linux') and sys.platform != 'darwin':
        raise RuntimeError('This installer targets Linux and macOS.')
    if sys.platform == 'darwin' and profile == 'desktop':
        raise RuntimeError('The kitty desktop mode is Linux-only; run ./install without --desktop.')
    if sys.platform != 'darwin' and profile == 'macos':
        raise RuntimeError('The macos mode is for macOS only.')
    if sys.version_info < (3, 11):
        raise RuntimeError('Python 3.11 or newer is required.')
    programs = ('tmux', 'less', 'git', 'oh-my-posh', 'uv')  # uv runs the Python of the tmux keys.
    if profile == 'desktop':
        programs += ('kitty', 'kitten', 'ssh')
    missing = [name for name in programs if not shutil.which(name)]
    if missing:
        hint = ''
        if sys.platform == 'darwin':
            hint = ' (Homebrew: brew install tmux oh-my-posh uv, or ./bootstrap)'
        elif 'uv' in missing:
            hint = ' (uv: ./bootstrap installs it; or see https://docs.astral.sh/uv/getting-started/installation/)'
        raise RuntimeError('Install the missing dependencies first: ' + ', '.join(missing) + hint)
    specifications = [('tmux', '-V', (3, 2))]
    if profile == 'desktop':
        specifications += [('kitty', '--version', (0, 41)), ('ssh', '-V', (9, 4))]
    for name, flag, minimum in specifications:
        result = subprocess.run([name, flag], capture_output=True, text=True, timeout=10)
        match = re.search(r'(\d+)\.(\d+)', result.stdout + result.stderr)
        if result.returncode or not match or tuple(map(int, match.groups())) < minimum:
            detected = f' Detected {match.group(0)}.' if match else ''
            raise RuntimeError(f'{name} {minimum[0]}.{minimum[1]} or newer is required.{detected}')


# A loader line of any dalftui installation: another config directory, or the other shell's prompt.
PROMPT_LOADER = re.compile(rb"\[ -f (.+/dalftui/config/prompt\.(?:bash|zsh)'?) \] && \. \1\r?\n?")


def prompt_loader(paths, loader_name):
    loader = shlex.quote(str(paths.root / 'config' / loader_name))
    return f'[ -f {loader} ] && . {loader}'.encode()


def prompt_blocks(content):
    """Yield the index of each prompt marker line and the line after it, b'' at the end of the file."""
    lines = content.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if line.rstrip(b'\r\n') == PROMPT_MARKER.encode():
            yield index, lines[index + 1] if index + 1 < len(lines) else b''


def prompt_state(content, loader):
    """Say whether ~/.bashrc or ~/.zshrc content has the prompt block: current, outdated, edited or missing."""
    following = [line for _, line in prompt_blocks(content)]
    if not following:
        return 'missing'
    if not all(PROMPT_LOADER.fullmatch(line) for line in following):
        return 'edited'
    return 'current' if all(line.rstrip(b'\r\n') == loader for line in following) else 'outdated'


def rc_with_prompt(paths, previous, loader_name):
    """Return ~/.bashrc or ~/.zshrc with the prompt block, keeping the rest of the file.

    The block is appended when missing, and a loader line sourcing another dalftui prompt is
    rewritten in place. Raises EditedPrompt when the line after a marker is not a loader line.
    """
    content = previous.value if previous and previous.kind == 'file' else b''
    loader = prompt_loader(paths, loader_name)
    state = prompt_state(content, loader)
    if state == 'edited':
        raise EditedPrompt()
    if state == 'missing':
        if content and not content.endswith(b'\n'):
            content += b'\n'
        return content + PROMPT_MARKER.encode() + b'\n' + loader + b'\n'
    lines = content.splitlines(keepends=True)
    for index, line in prompt_blocks(content):
        lines[index + 1] = loader + line[len(line.rstrip(b'\r\n')):]
    return b''.join(lines)


def rc_without_prompt(content):
    """Remove each marker line that is followed by its prompt loader line."""
    lines = content.splitlines(keepends=True)
    kept, index = [], 0
    while index < len(lines):
        if (lines[index].rstrip(b'\r\n') == PROMPT_MARKER.encode() and index + 1 < len(lines)
                and PROMPT_LOADER.fullmatch(lines[index + 1])):
            index += 2
        else:
            kept.append(lines[index])
            index += 1
    return b''.join(kept)


def vscode_present(paths):
    """Only desktops with VS Code get its settings file."""
    return bool(shutil.which('code')) or paths.vscode_settings.parents[1].is_dir()


def vscode_settings_bytes(path):
    """Return the updated settings, or None when they are already set."""
    previous = snapshot(path.resolve())
    content = previous.value if previous and previous.kind == 'file' else b''
    try:
        text = content.decode('utf-8-sig')
        updated = vscode_settings(text)
    except ValueError as error:
        raise ValueError(f'Fix the VS Code settings first: {path}: {error}') from error
    if updated == text:
        return None  # Also keeps a symlinked settings file.
    bom = b'\xef\xbb\xbf' if content.startswith(b'\xef\xbb\xbf') else b''
    return bom + updated.encode()


def vscode_record_path(paths):
    return paths.state_dir / 'dalftui/vscode.json'


def effective_vscode(path):
    """Return the VS Code settings path holds, or links to, as VS Code reads them: the last duplicate wins."""
    item = snapshot(path.resolve())
    clean = clean_jsonc(item.value.decode('utf-8-sig')) if item and item.kind == 'file' else ''
    settings = json.loads(clean) if clean.strip() else {}
    return settings if isinstance(settings, dict) else {}


def vscode_record(paths):
    """Return the record install keeps of the VS Code values it set, or None without a readable one.

    It maps each settings path to its keys, and each key to {'written': value} plus 'previous'
    when install replaced a value. A record without this settings path says install set nothing there."""
    path = vscode_record_path(paths)
    try:
        record = json.loads(path.read_text())
        files = record['files']
        if record['version'] != VSCODE_RECORD_VERSION or not all(
                isinstance(entry, dict) and 'written' in entry and key in VSCODE_SETTINGS
                for keys in files.values() for key, entry in keys.items()):
            raise ValueError('not a VS Code record')
        return files
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        print(f'Ignoring an unreadable VS Code record: {path}')
        return None


def record_change(paths, files):
    """Return the change that writes files as the VS Code record, or removes it when files is None."""
    path = vscode_record_path(paths)
    previous = snapshot(path)
    if files is None:
        return previous and (path, previous, None)
    content = json.dumps({'version': VSCODE_RECORD_VERSION, 'files': files}, indent=2) + '\n'
    wanted = Snapshot('file', content.encode(), 0o600)
    return previous != wanted and (path, previous, wanted)


def installed_keys(paths, recorded, adopt):
    """Return the record entries for the VS Code values install is about to set and what they replace.

    A value already set is the user's unless install recorded it, or adopt says an installation
    from before records set it. A recorded value install set again keeps what it first replaced."""
    recorded = (recorded or {}).get(str(paths.vscode_settings), {})
    before = effective_vscode(paths.vscode_settings)
    keys = {}
    for key, value in VSCODE_SETTINGS.items():
        current = before.get(key, MISSING)
        if key in recorded and current == recorded[key]['written']:
            keys[key] = recorded[key] | {'written': value}
        elif current != value:
            keys[key] = {'written': value} | ({} if current is MISSING else {'previous': current})
        elif adopt:
            keys[key] = {'written': value}
    return keys


def installed_before(paths):
    """Whether a dalftui loader, edited or not, or a ~/.config/dalftui link to a checkout shows an installation."""
    return has_loader(paths) or (paths.root.is_symlink() and dalftui_checkout(paths.root))


def has_loader(paths):
    """Whether ~/.tmux.conf or kitty.conf is a dalftui loader, edited or not."""
    for path in (paths.tmux, paths.kitty):
        try:
            item = snapshot(path)
        except RefusedPath:
            continue
        if item and item.kind == 'file' and item.value.startswith(MARKER.encode()):
            return True
    return False


def dalftui_checkout(path):
    """Whether path is, or links to, a dalftui checkout; config/tmux.conf and install date from the first one."""
    return (path / 'config/tmux.conf').is_file() and (path / 'install').is_file()


def font_installed():
    """Whether the Nerd Font used by the prompt and VS Code is present."""
    if sys.platform == 'darwin':  # Stock macOS has no fc-list; oh-my-posh installs into ~/Library/Fonts.
        for fonts in (Path.home() / 'Library/Fonts', Path('/Library/Fonts')):
            if any(fonts.glob('HackNerdFont-*')):  # Not HackNerdFontMono or HackNerdFontPropo.
                return True
    if shutil.which('fc-list'):
        result = subprocess.run(['fc-list', ':', 'family'], capture_output=True, text=True, timeout=30)
        if any(PROMPT_FONT in line.split(',') for line in result.stdout.splitlines()):
            return True
    return False


def install_font(dry_run):
    """Install the Nerd Font used by the prompt and VS Code unless it is present."""
    if font_installed():
        return
    if dry_run:
        print(f'Install font: {PROMPT_FONT}')
        return
    subprocess.run(['oh-my-posh', 'font', 'install', 'Hack'], check=True, timeout=300)


def apply(paths, changes, *, dry_run, operation):
    """Back up, then write or remove (wanted None) each path; roll back on failure.

    operation, 'install' or 'uninstall', is recorded with each backup for original_file."""
    if dry_run:
        for path, previous, wanted in changes:
            action = 'Create' if not previous else 'Back up and ' + ('remove' if wanted is None else 'replace')
            print(f'{action}: {path}')
        print('Dry run: no files changed.')
        return None
    backup = None
    if any(previous is not None for _, previous, _ in changes):
        backup = paths.state_dir / 'dalftui/backups' / str(time.time_ns())
        backup.mkdir(parents=True, mode=0o700)
        os.chmod(backup, 0o700)
        records = []
        for index, (path, previous, _) in enumerate(changes):
            if previous is not None:
                filename = f'{index:02d}-{path.name}'
                write(backup / filename, previous)
                records.append({'original': str(path), 'backup': filename, 'kind': previous.kind,
                                'operation': operation})
        (backup / 'manifest.json').write_text(json.dumps(records, indent=2) + '\n')

    written = []
    try:
        for path, previous, wanted in changes:
            if wanted is None:
                path.unlink()
            else:
                write(path, wanted)
            written.append((path, previous))
    except BaseException:
        for path, previous in reversed(written):
            if previous is None:
                path.unlink(missing_ok=True)
            else:
                write(path, previous)
        if backup:  # A rolled-back uninstall did not end the install cycle original_file looks within.
            for record in records:
                record['operation'] = f'rolled-back {operation}'
            (backup / 'manifest.json').write_text(json.dumps(records, indent=2) + '\n')
        raise
    return backup


def edited_loader(paths, role, previous):
    """Whether previous is a dalftui loader changed by hand, which install refuses to replace."""
    known = {'tmux': known_tmux, 'kitty': known_kitty}.get(role)
    return bool(known and previous and previous.kind == 'file' and previous.value.startswith(MARKER.encode())
                and previous.value not in known(paths))


def plan(paths, repo, profile, azerty):
    """Compare each path install manages, in install order, with what install would write there.

    Raises ValueError for problems that stop install before it compares anything; a path
    install would refuse to replace carries the reason in its error instead.
    """
    if profile not in PROFILES:
        raise ValueError(f'Unknown installation mode: {profile}')
    for path in (paths.home_dir, paths.config_dir, paths.state_dir, repo):
        if not path.is_absolute() or any(ord(char) < 32 for char in str(path)):
            raise ValueError('Configuration paths must be absolute and contain no control characters.')
    if paths.root == repo:
        raise ValueError('Keep the checkout outside the managed ~/.config/dalftui link.')
    kitty, tmux = loaders(paths, profile, azerty=azerty)
    desired = [
        ('root', paths.root, Snapshot('link', str(repo))),
        ('tmux', paths.tmux, Snapshot('file', tmux)),
        ('shortcuts', paths.config_dir / 'tmux/shortcuts.py',
         Snapshot('link', str(paths.root / 'bin/shortcuts.py'))),
    ]
    if profile == 'desktop':
        desired += [('kitty', paths.kitty, Snapshot('file', kitty)),
                    ('kitty-desktop', paths.kitty_desktop, Snapshot('file', KITTY_DESKTOP))]
    # A symlinked ~/.bashrc or ~/.zshrc is replaced like other managed paths, keeping its content.
    rc, loader_name = (paths.zshrc, 'prompt.zsh') if profile == 'macos' else (paths.bashrc, 'prompt.bash')
    refused, edited = {}, set()

    def computed(role, path, wanted):
        """Add the entry whose wanted content depends on what path holds now."""
        try:
            desired.append((role, path, wanted()))
        except RefusedPath as error:
            refused[path] = str(error)
            desired.append((role, path, None))
        except EditedPrompt:
            refused[path] = (f'Managed prompt block was edited: {path}. Restore the line after '
                             f'"{PROMPT_MARKER}", or delete both lines.')
            edited.add(path)
            desired.append((role, path, None))

    def merged(target, content):
        """A file replacing path, or the link to target, with target's permissions and group."""
        if target and target.kind == 'file':
            return replace(target, value=content)
        return Snapshot('file', content)

    computed('rc', rc, lambda: merged(target := snapshot(rc.resolve()), rc_with_prompt(paths, target, loader_name)))
    if profile in ('desktop', 'macos') and vscode_present(paths):
        def vscode_wanted():
            settings = vscode_settings_bytes(paths.vscode_settings)
            # Already set: the file, or the link to it, stays as it is.
            if settings is None:
                return snapshot(paths.vscode_settings)
            return merged(snapshot(paths.vscode_settings.resolve()), settings)
        computed('vscode', paths.vscode_settings, vscode_wanted)
    local_files = [(paths.config_dir / 'tmux/local.conf', LOCAL_TMUX)]
    if profile == 'desktop':
        local_files.append((paths.config_dir / 'kitty/local.conf', LOCAL_KITTY))
    for path, content in local_files:  # Personal files are created once and then kept as they are.
        computed('local', path,
                 lambda path=path, content=content: snapshot(path) or Snapshot('file', content.encode()))

    entries = []
    for role, path, wanted in desired:
        if wanted is None:
            entries.append(Planned(role, path, None, None, refused[path], edited=path in edited))
            continue
        try:
            previous = snapshot(path)
        except RefusedPath as error:
            entries.append(Planned(role, path, None, wanted, str(error)))
            continue
        if previous and previous.kind == wanted.kind == 'file':
            wanted = replace(wanted, mode=previous.mode, group=previous.group)
        if previous != wanted and edited_loader(paths, role, previous):
            entries.append(Planned(role, path, previous, wanted, f'Managed loader was edited: {path}. '
                                   'Move overrides to the local file first.', edited=True))
        else:
            entries.append(Planned(role, path, previous, wanted))
    return entries


def install(paths=None, repo=None, *, dry_run=False, profile=None, azerty=False):
    paths = paths or Paths.current()
    profile = profile or installed_profile(paths)
    repo = Path(repo or REPO).resolve()
    entries = plan(paths, repo, profile, azerty)
    # Refusals found while computing the wanted content come first, as install always reported them.
    refusals = sorted((entry for entry in entries if entry.error), key=lambda entry: entry.wanted is not None)
    if refusals:
        raise ValueError(refusals[0].error)
    changes = [(entry.path, entry.previous, entry.wanted) for entry in entries if entry.changed]
    # Every installation keeps a record, so values matching dalftui's are later known to be the user's;
    # only an installation from before records, without VS Code now, leaves uninstall matching them.
    recorded, adopt = vscode_record(paths), installed_before(paths)
    files = dict(recorded or {})
    if any(entry.role == 'vscode' for entry in entries):
        files[str(paths.vscode_settings)] = installed_keys(paths, recorded, adopt=recorded is None and adopt)
    change = record_change(paths, None if recorded is None and adopt and not files else files)
    if change:
        changes.append(change)
    if profile in ('desktop', 'macos'):
        install_font(dry_run)
    if not changes:
        print('Already installed; personal overrides preserved.')
        return None
    backup = apply(paths, changes, dry_run=dry_run, operation='install')
    if dry_run:
        return None
    print(f'Installed ({profile}): {paths.root} -> {repo}')
    if backup:
        print(f'Original configurations backed up in {backup}')
    personal = [str(paths.config_dir / 'tmux/local.conf')]
    if profile == 'desktop':
        personal.insert(0, str(paths.config_dir / 'kitty/local.conf'))
    print('Personal settings: ' + ' and '.join(personal))
    return backup


def loader_mode(content):
    for line in content.decode(errors='replace').splitlines():
        if line.startswith(PROFILE_MARKER):
            return line[len(PROFILE_MARKER):]
    return None


def vscode_drift(path):
    """Name the dalftui VS Code values that the settings file does not have."""
    previous = snapshot(path.resolve())
    text = previous.value.decode('utf-8-sig') if previous and previous.kind == 'file' else ''
    return vscode_differences(text, VSCODE_SETTINGS) or 'content differs'


def drift(profile, azerty, entry):
    """Return the status and short reason that check prints for a planned entry."""
    if not entry.changed:
        return 'OK', None
    if entry.edited and entry.role == 'rc':
        return 'Edited', f'the line after "{PROMPT_MARKER}" is not the prompt loader'
    if entry.edited:
        return 'Edited', 'changed after install; move overrides to local.conf'
    if entry.previous is None and not entry.error:
        return 'Missing', None
    return 'Differs', difference(profile, azerty, entry)


def difference(profile, azerty, entry):
    """Say briefly why install would replace an existing path."""
    previous, role = entry.previous, entry.role
    if entry.error:
        return 'a directory or special file; install refuses to replace it'
    if role == 'vscode':
        return vscode_drift(entry.path)
    if role == 'rc':
        target = snapshot(entry.path.resolve())  # Install keeps the content of a linked rc.
        content = target.value if target and target.kind == 'file' else b''
        if not any(prompt_blocks(content)):
            return 'prompt block missing'
        if content != entry.wanted.value:
            return 'prompt block outdated'
    if previous.kind == 'link':
        return f'links to {previous.value}' + ('' if entry.wanted.kind == 'link' else '; install writes a file')
    reason = 'content differs'
    dalftui_file = previous.value.startswith(MARKER.encode())
    if entry.wanted.kind == 'link':
        reason = 'not a link'
    elif role in ('tmux', 'kitty') and not dalftui_file:
        reason = 'not a dalftui loader'
    elif role == 'tmux':
        mode = loader_mode(previous.value)
        reason = f'mode is {mode}, checking {profile}' if mode else 'older loader without a mode'
    elif role == 'kitty':
        reason = 'AZERTY include missing' if azerty else 'AZERTY include present, keyboard is other'
    elif role == 'kitty-desktop':
        reason = 'older dalftui launcher' if dalftui_file else 'not the dalftui launcher'
    return reason


def check(paths=None, repo=None, *, profile=None, azerty=False, command='./install'):
    """Print whether each item matches what install would make it, writing nothing.

    Returns 0 when in sync and 1 on drift. Raises OSError or ValueError when a managed file
    cannot be read or understood, like install.
    """
    paths = paths or Paths.current()
    profile = profile or installed_profile(paths)
    repo = Path(repo or REPO).resolve()
    entries = plan(paths, repo, profile, azerty)
    report = [(*drift(profile, azerty, entry), str(entry.path)) for entry in entries]
    try:
        dependencies(profile)
        report.insert(0, ('OK', None, 'dependencies'))
    except RuntimeError as error:
        report.insert(0, ('Requires', None, str(error)))
    if profile in ('desktop', 'macos'):
        report.append(('OK' if font_installed() else 'Missing', None, f'font {PROMPT_FONT}'))
    for status, reason, item in report:
        print(f'{status}: {item}' + (f' ({reason})' if reason else ''))
    count = sum(status != 'OK' for status, _, _ in report)
    if not count:
        print(f'In sync with the {profile} installation.')
        return 0
    edited = sum(status == 'Edited' for status, _, _ in report)
    # Install refuses an edited loader, so repairing it comes first.
    repair = f'repair the edited {"files" if edited > 1 else "file"} first, then ' if edited else ''
    print(f'{count} item{"s differ" if count > 1 else " differs"}; {repair}run {command} to update.')
    return 1


def original_file(paths, path):
    """Return the newest backup of path that dalftui did not generate, and its location.

    Only backups made since the last uninstall count: an earlier cycle's file was already put back,
    and what happened to it later is the user's. Manifests from before operations were recorded
    give no such limit."""
    manifests = (paths.state_dir / 'dalftui/backups').glob('*/manifest.json')
    for manifest in sorted(manifests, key=lambda item: item.parent.name.zfill(32), reverse=True):
        try:
            for record in reversed(json.loads(manifest.read_text())):
                if record['original'] != str(path):
                    continue
                if record.get('operation') == 'uninstall':
                    return None
                name = record['backup']
                if name in ('', '.', '..') or '/' in name:
                    continue  # A backup is always a file in its own directory.
                item = snapshot(manifest.parent / name)  # dalftui never links a loader, so a link is the user's.
                if item and (item.kind == 'link' or not item.value.startswith(MARKER.encode())):
                    return item, manifest.parent / name
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue  # An unreadable manifest only means nothing is restored from it.
    return None


def uninstall_vscode_text(text, keys, installed):
    """Restore or remove the VS Code values install set that still hold what it wrote.

    keys is None without a record: the dalftui values then count as install's only when an
    installation is evident."""
    if keys is None:
        return removed_vscode_settings(text) if installed else text
    for key, entry in keys.items():
        clean = clean_jsonc(text)
        settings = json.loads(clean) if clean.strip() else {}
        if not isinstance(settings, dict):
            raise ValueError('VS Code settings must be a JSON object.')
        if settings.get(key, MISSING) != entry['written']:
            continue  # Changed since install: the value is the user's.
        if 'previous' in entry:
            text = vscode_settings(text, {key: entry['previous']})
        else:
            text = removed_vscode_settings(text, {key: (entry['written'],)})
    return text


def uninstalled_vscode(paths, installed, kept):
    """Return the changes that undo install's VS Code values and update its record, and notes.

    The record stays while kept says an edited loader keeps the installation, so values matching
    dalftui's are still known to be the user's."""
    changes, notes = [], []
    recorded = vscode_record(paths)
    keys = None if recorded is None else recorded.get(str(paths.vscode_settings), {})
    previous = snapshot(paths.vscode_settings)
    if previous and previous.kind == 'file':
        bom = b'\xef\xbb\xbf' if previous.value.startswith(b'\xef\xbb\xbf') else b''
        try:
            content = bom + uninstall_vscode_text(previous.value.decode('utf-8-sig'), keys, installed).encode()
        except ValueError as error:
            raise ValueError(f'Fix the VS Code settings first: {paths.vscode_settings}: {error}') from error
        if content != previous.value:
            changes.append((paths.vscode_settings, previous, replace(previous, value=content)))
            if keys is None:  # Recorded earlier values are restored; unrecorded ones are only in backups.
                notes.append('Earlier VS Code font settings, if any, are backed up in '
                             f'{paths.state_dir / "dalftui/backups"}')
    files = {path: entry for path, entry in (recorded or {}).items() if path != str(paths.vscode_settings)}
    change = record_change(paths, files if files or kept else None)
    if change:
        changes.append(change)
    return changes, notes


def uninstall(paths=None, *, dry_run=False):
    """Remove what install created while it is unchanged; keep personal files and backups."""
    paths = paths or Paths.current()
    changes, notes, edited = [], [], False
    # Without a loader or a link to a checkout, values that merely match dalftui's are the user's.
    installed = installed_before(paths)
    for path, known in ((paths.tmux, known_tmux(paths)), (paths.kitty, known_kitty(paths))):
        previous = snapshot(path)
        if not previous or previous.kind != 'file' or not previous.value.startswith(MARKER.encode()):
            continue
        if previous.value not in known:
            notes.append(f'Kept edited loader: {path}')
            edited = True
            continue
        restored = original_file(paths, path)
        if restored:
            notes.append(f'Restore {path} from {restored[1]}')
        changes.append((path, previous, restored and restored[0]))
    previous = snapshot(paths.kitty_desktop)
    if previous and previous.kind == 'file' and previous.value == KITTY_DESKTOP:
        restored = original_file(paths, paths.kitty_desktop)
        if restored:
            notes.append(f'Restore {paths.kitty_desktop} from {restored[1]}')
        changes.append((paths.kitty_desktop, previous, restored and restored[0]))
    elif previous and previous.kind == 'file' and previous.value.startswith(MARKER.encode()):
        notes.append(f'Kept edited launcher: {paths.kitty_desktop}')
    guide = paths.config_dir / 'tmux/shortcuts.py'
    previous = snapshot(guide)
    if previous and previous.kind == 'link' and previous.value in (
            str(paths.root / 'bin/shortcuts.py'), str(paths.root / 'shortcuts.py')):
        changes.append((guide, previous, None))
    for rc in dict.fromkeys((paths.bashrc, paths.zshrc, paths.home_dir / '.zshrc')):
        previous = snapshot(rc)  # Install writes a file; a symlink is not its own.
        if previous and previous.kind == 'file':
            content = rc_without_prompt(previous.value)
            if content != previous.value:
                changes.append((rc, previous, replace(previous, value=content)))
            if PROMPT_MARKER.encode() in content:
                notes.append(f'Kept an edited "{PROMPT_MARKER}" line: {rc}')
    vscode_changes, vscode_notes = uninstalled_vscode(paths, installed, kept=edited)
    changes += vscode_changes
    notes += vscode_notes
    for path, template in ((paths.config_dir / 'tmux/local.conf', LOCAL_TMUX),
                           (paths.config_dir / 'kitty/local.conf', LOCAL_KITTY)):
        previous = snapshot(path)
        if installed and previous and previous.kind == 'file' and previous.value == template.encode():
            changes.append((path, previous, None))
        elif previous:
            notes.append(f'Kept personal settings: {path}')
    if paths.root.is_symlink() and edited:
        notes.append(f'Kept {paths.root}: the edited loader still sources it')
    elif paths.root.is_symlink() and installed:  # Last: the other files refer to this link.
        changes.append((paths.root, snapshot(paths.root), None))
    elif paths.root.is_symlink():
        notes.append(f'Kept, not a link to a dalftui checkout: {paths.root}')
    elif paths.root.exists():
        notes.append(f'Kept, not a dalftui link: {paths.root}')
    for note in notes:
        print(note)
    if not changes:
        print('Nothing to uninstall.')
        return None
    backup = apply(paths, changes, dry_run=dry_run, operation='uninstall')
    if dry_run:
        return None
    print(f'Uninstalled dalftui configuration. Removed files are backed up in {backup}')
    print('Running tmux and kitty keep their current configuration until restarted.')
    return backup


def reload_kitty():
    # Debian 13's kitty watches no files; newer ones miss changes to included files.
    if not shutil.which('pkill'):
        print('pkill is missing; new kitty windows will load the updated configuration.')
        return
    result = subprocess.run(['pkill', '-USR1', '-x', '-u', str(os.getuid()), 'kitty'],
                            capture_output=True, text=True, timeout=10)
    if result.returncode == 1:
        print('kitty is not running; new windows will load the updated configuration.')
    elif result.returncode:
        raise RuntimeError(result.stderr.strip() or 'Could not signal kitty to reload.')
    else:
        print('kitty configuration reloaded; startup settings apply to new windows.')


def reload_config(paths=None, *, socket=None):
    paths = paths or Paths.current()
    if not paths.root.is_symlink() or not paths.root.exists():
        raise RuntimeError('The dalftui link is missing or broken. Run ./install from your checkout.')
    if not paths.tmux.read_bytes().startswith(MARKER.encode()):
        raise RuntimeError('Configuration loaders are missing. Run ./install first.')
    if not shutil.which('uv') and not (paths.home_dir / '.local/bin/uv').exists():
        raise RuntimeError('uv is missing; the tmux keys need it. Install uv, or rerun ./bootstrap, then reload.')
    profile = installed_profile(paths)
    if profile == 'desktop':
        if not paths.kitty.read_bytes().startswith(MARKER.encode()):
            raise RuntimeError('The kitty loader is missing. Run ./install first.')
        reload_kitty()

    command = ['tmux', '-N']
    if socket:
        command.extend(['-S', str(socket)])
    status = subprocess.run([*command, 'has-session'], capture_output=True, text=True, timeout=10)
    if status.returncode:
        message = status.stderr.strip()
        absent = any(value in message.lower() for value in
                     ('no server running', 'no such file', 'connection refused', 'no sessions'))
        if status.returncode == 1 and (absent or not message):
            print('tmux is not running; the next server will load the updated configuration.')
            return
        raise RuntimeError(message or 'Could not contact the tmux server.')
    result = subprocess.run([*command, 'set-option', '-g', '@dalftui_profile', profile,
                             ';', 'source-file', str(paths.tmux)],
                            capture_output=True, text=True, timeout=20)
    if result.returncode or result.stderr.strip():
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or 'tmux reload failed.')
    print('tmux configuration reloaded; sessions and running programs kept.')
