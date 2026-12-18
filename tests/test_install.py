"""Test installation, rollback and updates using disposable directories."""
# The module also holds the private tmux and environment fixtures other suites share.
# pylint: disable=too-many-lines
from contextlib import redirect_stdout
import errno
import io
import importlib.util
from importlib.machinery import SourceFileLoader
import json
import os
from pathlib import Path
import re
import shutil
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from test_tmux_start import UNLABELLED
import dalftui.linux.setup as setup
import dalftui.linux.shortcuts as shortcuts
from dalftui.linux import tmux_editor
from dalftui.windows import terminal_settings as terminal


class DependencyTests(unittest.TestCase):
    def test_server_accepts_supported_tmux_versions(self):
        for version in ('3.2', '3.2a', '3.3a', '3.4', '3.7c'):
            with self.subTest(version=version):
                result = subprocess.CompletedProcess(['tmux', '-V'], 0, f'tmux {version}\n', '')
                with patch.object(setup.shutil, 'which', return_value='/test/bin'):
                    with patch.object(setup.subprocess, 'run', return_value=result):
                        setup.dependencies('server')

    def test_server_rejects_older_tmux_and_reports_its_version(self):
        result = subprocess.CompletedProcess(['tmux', '-V'], 0, 'tmux 3.1c\n', '')
        with patch.object(setup.shutil, 'which', return_value='/test/bin'):
            with patch.object(setup.subprocess, 'run', return_value=result):
                with self.assertRaisesRegex(RuntimeError, r'tmux 3\.2.*Detected 3\.1'):
                    setup.dependencies('server')

    def test_both_profiles_require_oh_my_posh(self):
        def which(name):
            return None if name == 'oh-my-posh' else '/test/bin'
        for profile in setup.PROFILES:
            with self.subTest(profile=profile):
                platform = 'darwin' if profile == 'macos' else 'linux'
                with patch.object(setup.sys, 'platform', platform), \
                        patch.object(setup.shutil, 'which', side_effect=which):
                    with self.assertRaisesRegex(RuntimeError, 'Install the missing dependencies first: oh-my-posh'):
                        setup.dependencies(profile)

    def test_macos_refuses_the_desktop_mode_and_suggests_homebrew(self):
        with patch.object(setup.sys, 'platform', 'darwin'):
            with self.assertRaisesRegex(RuntimeError, 'desktop mode is Linux-only'):
                setup.dependencies('desktop')
            with patch.object(setup.shutil, 'which', side_effect=lambda name: None if name == 'tmux' else '/x'):
                with self.assertRaisesRegex(RuntimeError, 'tmux .Homebrew: brew install'):
                    setup.dependencies('macos')
        with patch.object(setup.sys, 'platform', 'linux'):
            with self.assertRaisesRegex(RuntimeError, 'macOS only'):
                setup.dependencies('macos')


class KittyReloadTests(unittest.TestCase):
    def test_this_users_kitty_processes_reload_and_none_running_is_not_an_error(self):
        for status, expected in ((0, 'kitty configuration reloaded'), (1, 'kitty is not running')):
            with self.subTest(status=status):
                output = io.StringIO()
                with patch.object(setup.subprocess, 'run', return_value=subprocess.CompletedProcess([], status, '', '')) as run, \
                        redirect_stdout(output):
                    setup.reload_kitty()
                self.assertEqual(run.call_args.args[0], ['pkill', '-USR1', '-x', '-u', str(os.getuid()), 'kitty'])
                self.assertIn(expected, output.getvalue())
        with patch.object(setup.subprocess, 'run', return_value=subprocess.CompletedProcess([], 2, '', 'pkill: bad')):
            with self.assertRaisesRegex(RuntimeError, 'pkill: bad'):
                setup.reload_kitty()


# A test run from an SSH login inherits these. With SSH_CONNECTION, the launcher
# runs the installed session helper (bin/session_owner.py), which must never
# find the real installation or keep records beside the user's live aliases.
SSH_LOGIN_VARIABLES = ('SSH_CONNECTION', 'SSH_CLIENT', 'SSH_TTY', 'SSH_AUTH_SOCK')


def isolated_environment(directory, env=None, **values):
    """A copy of env without SSH login variables, using a private runtime directory.

    The session helper falls back to /run/user/$UID unless XDG_RUNTIME_DIR names
    an existing private directory, so this one lasts as long as directory.
    Callers that run launcher scripts also set HOME and XDG_CONFIG_HOME.
    """
    runtime = Path(directory) / 'xdg-runtime'
    runtime.mkdir(mode=0o700, exist_ok=True)
    result = dict(os.environ if env is None else env, XDG_RUNTIME_DIR=str(runtime))
    for name in SSH_LOGIN_VARIABLES:
        result.pop(name, None)
    result.update(values)
    return result


def processes_with_environment(entry):
    """This user's other processes whose environment contains entry (bytes)."""
    found = []
    for name in os.listdir('/proc'):
        if not name.isdigit() or int(name) == os.getpid():
            continue
        try:
            with open(f'/proc/{name}/environ', 'rb') as source:
                if entry in source.read().split(b'\0'):
                    found.append(int(name))
        except OSError:
            continue
    return found


def stop_private_tmux(command, env, timeout=10):
    """Kill a private tmux server, then wait for the background jobs it started.

    kill-server stops a run-shell -b job's shell but not its children, such as
    the session helper. One still running after the test removes its private
    runtime directory would fall back to the real /run/user/$UID. Every child
    inherits the server's XDG_RUNTIME_DIR, which identifies them; any still
    running after timeout seconds is killed.
    """
    subprocess.run([*command, 'kill-server'], capture_output=True, env=env, timeout=15)
    if not os.path.isdir('/proc') or not env.get('XDG_RUNTIME_DIR'):
        return
    entry = os.fsencode('XDG_RUNTIME_DIR=' + env['XDG_RUNTIME_DIR'])
    deadline = time.monotonic() + timeout
    while (remaining := processes_with_environment(entry)) and time.monotonic() < deadline:
        time.sleep(0.05)
    for pid in remaining:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    deadline = time.monotonic() + 5
    while processes_with_environment(entry) and time.monotonic() < deadline:
        time.sleep(0.05)


class DisposableSetup(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='dalftui-install-')
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name).resolve()  # macOS: /var is a link to /private/var.
        # Both spaces and shell metacharacters must work in checkout and XDG paths.
        self.repo = self.directory / "checkout 'quoted' $repo"
        shutil.copytree(ROOT, self.repo, ignore=shutil.ignore_patterns('.git', '__pycache__'))
        self.paths = setup.Paths(self.directory / 'user', self.directory / "custom config 'quoted' $xdg",
                                 self.directory / 'state')
        self.paths.home_dir.mkdir()
        # Never query or download real fonts; FontTests cover this step.
        font = patch.object(setup, 'install_font')
        self.install_font = font.start()
        self.addCleanup(font.stop)
        # Never signal kitty windows on the test machine.
        kitty = patch.object(setup, 'reload_kitty')
        self.reload_kitty = kitty.start()
        self.addCleanup(kitty.stop)
        # Ignore a VS Code installed on the test machine; VSCodeTests enable it.
        self.vscode_patch = patch.object(setup, 'vscode_present', return_value=False)
        self.vscode_present = self.vscode_patch.start()
        self.addCleanup(self.vscode_patch.stop)
        # These tests cover the Linux default; MacTests cover the macOS one.
        default = patch.object(setup, 'DEFAULT_PROFILE', 'desktop')
        default.start()
        self.addCleanup(default.stop)
        zdotdir = patch.dict(os.environ)
        zdotdir.start()
        self.addCleanup(zdotdir.stop)
        os.environ.pop('ZDOTDIR', None)

    def install(self, **kwargs):
        with redirect_stdout(io.StringIO()):
            return setup.install(self.paths, self.repo, **kwargs)

class InstallationTests(DisposableSetup):
    def test_existing_files_are_backed_up_with_permissions_and_symlinks(self):
        self.paths.kitty.parent.mkdir(parents=True)
        self.paths.kitty.write_text('font_size 12.0\n')
        self.paths.kitty.chmod(0o600)
        self.paths.tmux.write_text('set -g mouse off\n')
        guide = self.paths.config_dir / 'tmux/shortcuts.py'
        guide.parent.mkdir()
        guide.symlink_to('/a/previous/guide.py')
        backup = self.install()
        records = json.loads((backup / 'manifest.json').read_text())
        originals = {item['original']: item for item in records}
        saved = backup / originals[str(self.paths.kitty)]['backup']
        self.assertEqual(saved.read_text(), 'font_size 12.0\n')
        self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.paths.kitty.stat().st_mode), 0o600)
        saved_guide = backup / originals[str(guide)]['backup']
        self.assertEqual(os.readlink(saved_guide), '/a/previous/guide.py')
        self.assertEqual(self.paths.root.resolve(), self.repo)
        self.assertEqual(guide.resolve(), self.repo / 'bin/shortcuts.py')

    def test_repeat_install_preserves_local_settings_and_file_timestamps(self):
        self.install()
        local = self.paths.config_dir / 'kitty/local.conf'
        local.write_text('font_size 13.0\n')
        local_tmux = self.paths.config_dir / 'tmux/local.conf'
        local_tmux.write_text('set -g history-limit 4321\n')
        before = {path: path.stat().st_mtime_ns for path in
                  [self.paths.kitty, self.paths.tmux, local, local_tmux]}
        self.assertIsNone(self.install())
        self.assertEqual(before, {path: path.stat().st_mtime_ns for path in before})
        self.assertEqual(local.read_text(), 'font_size 13.0\n')
        self.assertEqual(local_tmux.read_text(), 'set -g history-limit 4321\n')

    def test_checkout_updates_are_visible_without_reinstall(self):
        self.install()
        target = self.repo / 'config/kitty.conf'
        target.write_text(target.read_text().replace('font_size 10.5', 'font_size 12.5'))
        self.assertIn(f'include {self.paths.root}/config/kitty.conf\n', self.paths.kitty.read_text())
        self.assertIn('font_size 12.5\n', (self.paths.root / 'config/kitty.conf').read_text())
        self.assertEqual(self.paths.root.resolve(), self.repo)

    def test_kitty_starts_the_shared_tmux_session_policy(self):
        self.install()
        self.assertEqual(self.paths.kitty.read_text().splitlines()[1:],
                         [f'include {self.paths.root}/config/kitty.conf', 'globinclude local.conf'])
        lines = (self.paths.root / 'config/kitty.conf').read_text().splitlines()
        self.assertIn('copy_on_select clipboard', lines)
        self.assertIn('allow_remote_control socket-only', lines)
        self.assertIn('listen_on unix:${XDG_RUNTIME_DIR}/kitty-{kitty_pid}', lines)
        # kitty splits the shell setting like a POSIX shell, without expanding variables.
        shell = shlex.split(next(line for line in lines if line.startswith('shell '))[len('shell '):])
        self.assertEqual(shell[:2], ['sh', '-c'])
        self.assertIn('/dalftui/bin/tmux-start.sh', shell[2])
        binary_dir = self.directory / 'bin'
        binary_dir.mkdir()
        command_log = self.directory / 'tmux-command'
        tmux = binary_dir / 'tmux'
        tmux.write_text('#!/bin/sh\n'
                        'if [ "$1" = list-sessions ]; then exit 1; fi\n'
                        'printf "%s\\n" "$@" > "$TEST_COMMAND_LOG"\n')
        tmux.chmod(0o755)
        env = dict(os.environ, HOME=str(self.paths.home_dir),
                   XDG_CONFIG_HOME=str(self.paths.config_dir),
                   PATH=str(binary_dir) + os.pathsep + os.defpath,
                   TEST_COMMAND_LOG=str(command_log))
        result = subprocess.run(shell, env=env,
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(command_log.read_text().splitlines(),
                         ['new-session', '-A', '-D', '-s', '0', *UNLABELLED])

    def test_dry_run_does_not_create_files_or_backups(self):
        self.paths.tmux.write_text('set -g mouse off\n')
        self.install(dry_run=True)
        self.assertEqual(self.paths.tmux.read_text(), 'set -g mouse off\n')
        self.assertFalse(self.paths.config_dir.exists())
        self.assertFalse(self.paths.state_dir.exists())

    def test_failure_restores_previous_files(self):
        self.paths.tmux.write_text('set -g mouse off\n')
        original_write = setup.write
        failed = False

        def fail_once(path, item):
            nonlocal failed
            if path == self.paths.tmux and not failed:
                failed = True
                raise OSError('simulated installation failure')
            original_write(path, item)

        with patch.object(setup, 'write', side_effect=fail_once):
            with self.assertRaisesRegex(OSError, 'simulated'):
                self.install()
        self.assertEqual(self.paths.tmux.read_text(), 'set -g mouse off\n')
        self.assertFalse(self.paths.root.exists())
        self.assertFalse(self.paths.root.is_symlink())
        self.assertFalse(self.paths.kitty.exists())

    def test_existing_configuration_directory_is_not_replaced(self):
        self.paths.root.mkdir(parents=True)
        personal = self.paths.root / 'personal.txt'
        personal.write_text('keep me')
        with self.assertRaisesRegex(ValueError, 'directory'):
            self.install()
        self.assertEqual(personal.read_text(), 'keep me')
        self.assertFalse(self.paths.kitty.exists())

    def test_ssh_configuration_is_untouched(self):
        config = self.paths.home_dir / '.ssh/config'
        config.parent.mkdir()
        config.write_text('Host github.com\n User git\n')
        self.install()
        self.assertEqual(config.read_text(), 'Host github.com\n User git\n')

    def test_desktop_shortcut_guide_lists_kitty_keys(self):
        with patch.object(shortcuts.subprocess, 'run', side_effect=FileNotFoundError('no test server')):
            content = shortcuts.render()
        self.assertIn('KITTY TERMINAL', content)
        self.assertIn('Shift+Insert / Shift+middle click', content)
        self.assertIn('new kitty tab', content)
        self.assertIn('SELECT / COPY / PASTE', content)
        self.assertIn('Ctrl+B → z to zoom', content)
        self.assertIn('in Windows Terminal, select before', content)
        self.assertIn('Shift+Insert', content)


class WriteTests(unittest.TestCase):
    def test_a_group_that_cannot_be_kept_gets_no_more_than_others(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'written'
            with patch.object(setup.os, 'fchown', side_effect=PermissionError):
                setup.write(path, setup.Snapshot('file', b'x', 0o640, os.getegid() + 1))
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            with patch.object(setup.os, 'fchown', side_effect=OSError(errno.EINVAL, 'unmapped')):
                setup.write(path, setup.Snapshot('file', b'x', 0o664, os.getegid() + 1))
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)


class PromptTests(DisposableSetup):
    def test_block_is_appended_once_and_preserves_bashrc(self):
        self.paths.bashrc.write_text('alias ll="ls -l"')
        self.paths.bashrc.chmod(0o600)
        backup = self.install()
        content = self.paths.bashrc.read_text()
        self.assertTrue(content.startswith('alias ll="ls -l"\n' + setup.PROMPT_MARKER + '\n'))
        self.assertEqual(content.count(setup.PROMPT_MARKER), 1)
        self.assertEqual(stat.S_IMODE(self.paths.bashrc.stat().st_mode), 0o600)
        records = json.loads((backup / 'manifest.json').read_text())
        item = next(item for item in records if item['original'] == str(self.paths.bashrc))
        self.assertEqual((backup / item['backup']).read_text(), 'alias ll="ls -l"')
        before = self.paths.bashrc.stat().st_mtime_ns
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertIsNone(setup.install(self.paths, self.repo))
        self.assertIn('Already installed', output.getvalue())
        self.assertEqual(self.paths.bashrc.stat().st_mtime_ns, before)

    def test_outdated_loader_line_is_rewritten_in_place(self):
        old = "[ -f '/old/home/.config/dalftui/config/prompt.zsh' ] && . '/old/home/.config/dalftui/config/prompt.zsh'"
        self.paths.bashrc.write_bytes(f'alias a=b\r\n{setup.PROMPT_MARKER}\r\n{old}\r\nalias c=d\n'.encode())
        self.install(profile='server')
        loader = setup.prompt_loader(self.paths, 'prompt.bash').decode()
        self.assertEqual(self.paths.bashrc.read_bytes(),
                         f'alias a=b\r\n{setup.PROMPT_MARKER}\r\n{loader}\r\nalias c=d\n'.encode())
        with redirect_stdout(io.StringIO()):
            setup.uninstall(self.paths)
        self.assertEqual(self.paths.bashrc.read_bytes(), b'alias a=b\r\nalias c=d\n')

    def test_edited_block_is_refused_and_kept(self):
        loader = setup.prompt_loader(self.paths, 'prompt.bash').decode()
        for content in (f'alias a=b\n{setup.PROMPT_MARKER}\n',
                        f'{setup.PROMPT_MARKER}\nalias a=b\n',
                        f'{setup.PROMPT_MARKER}\n# {loader}\n',
                        f'{setup.PROMPT_MARKER}\n{loader}\n{setup.PROMPT_MARKER}\n'):
            with self.subTest(content=content):
                self.paths.bashrc.write_text(content)
                with self.assertRaisesRegex(ValueError, 'Managed prompt block was edited: .*bashrc'):
                    self.install(profile='server')
                self.assertEqual(self.paths.bashrc.read_text(), content)
                self.assertFalse(self.paths.root.exists())

    def test_missing_bashrc_is_created(self):
        self.install(profile='server')
        self.assertIn(setup.PROMPT_MARKER, self.paths.bashrc.read_text())

    def test_symlinked_bashrc_is_replaced_and_its_target_left_alone(self):
        store = self.directory / 'store'
        store.mkdir()
        (store / 'bashrc').write_text('alias ll="ls -l"\n')
        store.chmod(0o555)
        self.addCleanup(store.chmod, 0o755)
        self.paths.bashrc.symlink_to(store / 'bashrc')
        self.install(profile='server')
        self.assertFalse(self.paths.bashrc.is_symlink())
        self.assertTrue(self.paths.bashrc.read_text().startswith('alias ll="ls -l"\n' + setup.PROMPT_MARKER))
        self.assertEqual((store / 'bashrc').read_text(), 'alias ll="ls -l"\n')

    def test_symlinked_private_bashrc_keeps_its_permissions(self):
        store = self.directory / 'dotfiles'
        store.mkdir()
        (store / 'bashrc').write_text('export TOKEN=secret\n')
        (store / 'bashrc').chmod(0o600)
        self.paths.bashrc.symlink_to(store / 'bashrc')
        self.install(profile='server')
        self.assertFalse(self.paths.bashrc.is_symlink())
        self.assertEqual(stat.S_IMODE(self.paths.bashrc.stat().st_mode), 0o600)
        self.assertEqual((store / 'bashrc').read_text(), 'export TOKEN=secret\n')
        # The files are checked, not the programs installed on the test machine.
        with redirect_stdout(io.StringIO()), patch.object(setup, 'dependencies'):
            self.assertEqual(setup.check(self.paths, self.repo, profile='server'), 0)
            setup.uninstall(self.paths)
        self.assertEqual(self.paths.bashrc.read_text(), 'export TOKEN=secret\n')
        self.assertEqual(stat.S_IMODE(self.paths.bashrc.stat().st_mode), 0o600)

    def test_linked_bashrc_keeps_its_group_when_the_user_is_a_member(self):
        groups = [group for group in os.getgroups() if group != os.getegid()]
        if not groups:
            self.skipTest('needs a supplementary group')
        target = self.directory / 'bashrc'
        target.write_text('alias ll="ls -l"\n')
        target.chmod(0o640)
        try:
            os.chown(target, -1, groups[0])
        except OSError:  # An unmapped group inside a user namespace.
            self.skipTest('cannot give the file a supplementary group')
        self.paths.bashrc.symlink_to(target)
        self.install(profile='server')
        info = self.paths.bashrc.stat()
        self.assertEqual((info.st_gid, stat.S_IMODE(info.st_mode)), (groups[0], 0o640))

    def test_dry_run_reports_without_changing_bashrc(self):
        self.paths.bashrc.write_text('export EDITOR=vi\n')
        output = io.StringIO()
        with redirect_stdout(output):
            setup.install(self.paths, self.repo, dry_run=True)
        self.assertIn(f'Back up and replace: {self.paths.bashrc}', output.getvalue())
        self.assertEqual(self.paths.bashrc.read_text(), 'export EDITOR=vi\n')
        self.install_font.assert_called_once_with(True)

    def test_server_gets_the_prompt_but_no_font(self):
        self.install(profile='server')
        self.assertIn(setup.PROMPT_MARKER, self.paths.bashrc.read_text())
        self.install_font.assert_not_called()
        self.install(profile='desktop')
        self.install_font.assert_called_once_with(False)
        self.assertEqual(self.paths.bashrc.read_text().count(setup.PROMPT_MARKER), 1)

    def test_loader_runs_init_before_job_counts_in_interactive_shells(self):
        self.install(profile='server')
        command_dir = self.directory / 'commands'
        command_dir.mkdir()
        # The real init defines an empty set_poshcontext; the loader must replace it.
        fake = command_dir / 'oh-my-posh'
        fake.write_text('#!/bin/sh\n'
                        'printf "%s\\n" "$@" > "$TEST_ARGUMENTS"\n'
                        'echo "set_poshcontext() { :; }"\n')
        fake.chmod(0o755)
        arguments = self.directory / 'arguments'
        env = dict(os.environ, HOME=str(self.paths.home_dir), TEST_ARGUMENTS=str(arguments),
                   PATH=str(command_dir) + os.pathsep + os.environ['PATH'])
        script = 'sleep 30 & set_poshcontext; kill %1; echo "$OMP_JOBS_RUNNING"'
        result = subprocess.run(['bash', '--rcfile', str(self.paths.bashrc), '-i', '-c', script],
                                env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), '1')
        init, shell, flag, theme = arguments.read_text().splitlines()
        self.assertEqual([init, shell, flag], ['init', 'bash', '--config'])
        self.assertEqual(Path(theme).resolve(), self.repo / 'config/oh-my-posh.omp.json')
        arguments.unlink()
        result = subprocess.run(['bash', '-c', f'. {shlex.quote(str(self.paths.bashrc))}'],
                                env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(arguments.exists())


class FontTests(unittest.TestCase):
    def fonts(self, families):
        return subprocess.CompletedProcess(['fc-list'], 0, families, '')

    def test_font_is_skipped_when_present(self):
        with patch.object(setup.shutil, 'which', return_value='/usr/bin/fc-list'):
            with patch.object(setup.subprocess, 'run',
                              return_value=self.fonts('DejaVu Sans\nHack Nerd Font,Hack Nerd Font Mono\n')) as run:
                setup.install_font(False)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][0], 'fc-list')

    def test_missing_font_is_installed_or_only_reported(self):
        with patch.object(setup.shutil, 'which', return_value='/usr/bin/fc-list'):
            with patch.object(setup.subprocess, 'run', return_value=self.fonts('Hack Nerd Font Mono\n')) as run:
                output = io.StringIO()
                with redirect_stdout(output):
                    setup.install_font(True)
                self.assertIn('Install font: Hack Nerd Font', output.getvalue())
                self.assertEqual(run.call_count, 1)
                setup.install_font(False)
        self.assertEqual(run.call_args.args[0], ['oh-my-posh', 'font', 'install', 'Hack'])

    def test_detection_alone_only_lists_fonts(self):
        for families, expected in (('Hack Nerd Font\n', True), ('Hack Nerd Font Mono\n', False)):
            with self.subTest(families=families), \
                    patch.object(setup.shutil, 'which', return_value='/usr/bin/fc-list'), \
                    patch.object(setup.subprocess, 'run', return_value=self.fonts(families)) as run:
                self.assertIs(setup.font_installed(), expected)
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0], ['fc-list', ':', 'family'])

    def test_mac_font_in_library_is_detected_without_fc_list(self):
        with tempfile.TemporaryDirectory() as home:
            fonts = Path(home) / 'Library/Fonts'
            with patch.object(setup.sys, 'platform', 'darwin'), \
                    patch.object(setup.Path, 'home', return_value=Path(home)), \
                    patch.object(setup.shutil, 'which', return_value=None), \
                    patch.object(setup.subprocess, 'run') as run:
                fonts.mkdir(parents=True)  # Other families of the same download do not count.
                (fonts / 'HackNerdFontMono-Regular.ttf').touch()
                (fonts / 'HackNerdFontPropo-Regular.ttf').touch()
                output = io.StringIO()
                with redirect_stdout(output):
                    setup.install_font(True)
                self.assertIn('Install font', output.getvalue())
                (fonts / 'HackNerdFont-Regular.ttf').touch()
                setup.install_font(False)
            run.assert_not_called()


class VSCodeTests(DisposableSetup):
    def setUp(self):
        super().setUp()
        self.vscode_present.return_value = True

    def test_settings_are_created_then_left_alone(self):
        output = io.StringIO()
        with redirect_stdout(output):
            setup.install(self.paths, self.repo, dry_run=True)
        self.assertIn(f'Create: {self.paths.vscode_settings}', output.getvalue())
        self.assertFalse(self.paths.config_dir.exists())
        self.install()
        self.assertEqual(json.loads(self.paths.vscode_settings.read_text()), terminal.VSCODE_SETTINGS)
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertIsNone(setup.install(self.paths, self.repo))
        self.assertIn('Already installed', output.getvalue())

    def test_existing_settings_are_backed_up_and_overwritten(self):
        self.paths.vscode_settings.parent.mkdir(parents=True)
        original = b'\xef\xbb\xbf{\r\n  // mine\r\n  "terminal.integrated.fontFamily": "Consolas",\r\n}\r\n'
        self.paths.vscode_settings.write_bytes(original)
        backup = self.install()
        records = json.loads((backup / 'manifest.json').read_text())
        saved = [backup / item['backup'] for item in records if item['original'] == str(self.paths.vscode_settings)]
        self.assertEqual([path.read_bytes() for path in saved], [original])
        installed = self.paths.vscode_settings.read_bytes()
        self.assertTrue(installed.startswith(b'\xef\xbb\xbf{\r\n  // mine\r\n'))
        self.assertEqual(json.loads(terminal.clean_jsonc(installed.decode('utf-8-sig'))), terminal.VSCODE_SETTINGS)

    def test_linked_private_settings_keep_their_permissions(self):
        target = self.directory / 'settings.json'
        target.write_text('{"mine": 1}\n')
        target.chmod(0o600)
        self.paths.vscode_settings.parent.mkdir(parents=True)
        self.paths.vscode_settings.symlink_to(target)
        self.install()
        self.assertFalse(self.paths.vscode_settings.is_symlink())
        self.assertEqual(stat.S_IMODE(self.paths.vscode_settings.stat().st_mode), 0o600)
        self.assertEqual(target.read_text(), '{"mine": 1}\n')

    def test_malformed_settings_stop_before_any_change(self):
        self.paths.vscode_settings.parent.mkdir(parents=True)
        self.paths.vscode_settings.write_text('{broken')
        with self.assertRaisesRegex(ValueError, 'Fix the VS Code settings first'):
            self.install()
        self.assertEqual(self.paths.vscode_settings.read_text(), '{broken')
        self.assertFalse(self.paths.tmux.exists())

    def test_servers_and_desktops_without_vscode_get_no_settings(self):
        self.install(profile='server')
        self.vscode_present.return_value = False
        self.install(profile='desktop')
        self.assertFalse(self.paths.vscode_settings.exists())

    def test_vscode_is_detected_by_command_or_configuration(self):
        self.vscode_patch.stop()
        with patch.object(setup.shutil, 'which', return_value=None):
            self.assertFalse(setup.vscode_present(self.paths))
            self.paths.vscode_settings.parents[1].mkdir(parents=True)
            self.assertTrue(setup.vscode_present(self.paths))
        self.paths.vscode_settings.parents[1].rmdir()
        with patch.object(setup.shutil, 'which', return_value='/usr/bin/code'):
            self.assertTrue(setup.vscode_present(self.paths))


class RelocationTests(DisposableSetup):
    def command_environment(self):
        command_dir = self.directory / "commands 'quoted' $bin"
        command_dir.mkdir()
        (command_dir / 'tmux').write_text(
            '#!/bin/sh\n'
            'case "$*" in\n'
            '  "-V") echo "tmux 3.4" ;;\n'
            '  "list-keys") echo "bind-key -T prefix F1 display-popup help" ;;\n'
            '  *"has-session"*) echo "no server running" >&2; exit 1 ;;\n'
            'esac\n')
        for name in ('less', 'git', 'oh-my-posh', 'uv'):
            (command_dir / name).write_text('#!/bin/sh\nexit 0\n')
        (command_dir / 'python3').symlink_to(sys.executable)
        for command in command_dir.iterdir():
            if not command.is_symlink():
                command.chmod(0o755)
        outside = self.directory / "outside 'quoted' $cwd"
        outside.mkdir()
        environment = dict(os.environ, HOME=str(self.paths.home_dir),
                           XDG_CONFIG_HOME=str(self.paths.config_dir),
                           XDG_STATE_HOME=str(self.paths.state_dir), TMUX_TMPDIR=str(self.directory),
                           PATH=str(command_dir) + os.pathsep + os.environ['PATH'])
        environment.pop('PYTHONPATH', None)
        return environment, outside

    def install_from_copied_checkout(self):
        environment, outside = self.command_environment()
        result = subprocess.run([str(self.repo / 'install'), '--server'], cwd=outside,
                                env=environment, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        return environment, outside

    def test_default_installation_root_is_the_copied_checkout(self):
        self.install_from_copied_checkout()
        self.assertTrue(self.paths.root.is_symlink())
        self.assertEqual(self.paths.root.resolve(), self.repo)

    def test_installed_shortcut_launcher_works_outside_checkout_without_pythonpath(self):
        environment, outside = self.install_from_copied_checkout()
        guide = self.paths.config_dir / 'tmux/shortcuts.py'
        self.assertEqual(guide.resolve(), self.repo / 'bin/shortcuts.py')
        result = subprocess.run([sys.executable, str(guide), '--tmux-only', '--print'], cwd=outside,
                                env=environment, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Ctrl+B → c', result.stdout)
        self.assertIn('LIVE TMUX BINDINGS / PREFIX', result.stdout)
        self.assertNotIn('KITTY TERMINAL', result.stdout)

    def test_reload_entrypoint_works_outside_checkout(self):
        environment, outside = self.install_from_copied_checkout()
        socket = self.directory / "socket 'quoted' $tmux"
        result = subprocess.run([str(self.repo / 'bin/reload'), '--socket', str(socket)], cwd=outside,
                                env=environment, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('tmux is not running', result.stdout)


@unittest.skipUnless(shutil.which('tmux'), 'tmux is required')
class TmuxFixture(DisposableSetup):
    """Exercise the actual loader and reload against a private tmux server."""
    profile = 'desktop'

    def setUp(self):
        super().setUp()
        self.install(profile=self.profile)
        self.socket = self.directory / 'tmux.socket'
        # The session-owner hooks keep their lock and records in the runtime
        # directory, and act on clients that arrive with SSH_CONNECTION.
        self.env = isolated_environment(self.directory)
        self.env.pop('TMUX', None)
        self.env.pop('TMUX_PANE', None)
        self.command = ['tmux', '-N', '-S', str(self.socket)]

    def tmux(self, *args):
        result = subprocess.run([*self.command, *args], capture_output=True, text=True,
                                env=self.env, timeout=15)
        if result.returncode or result.stderr.strip():
            self.fail(result.stderr.strip() or result.stdout.strip() or f'tmux failed: {args}')
        return result.stdout.strip()

    def start(self):
        result = subprocess.run(['tmux', '-S', str(self.socket), '-f', '/dev/null',
                                 'new-session', '-d', '-s', 'verify', 'sleep 600'],
                                capture_output=True, text=True, env=self.env, timeout=15)
        if result.returncode:
            self.fail(result.stderr.strip())
        self.addCleanup(stop_private_tmux, self.command, self.env)

    def do_reload(self):
        with redirect_stdout(io.StringIO()):
            setup.reload_config(self.paths, socket=self.socket)

class TmuxTests(TmuxFixture):
    @unittest.skipUnless(Path('/proc/self/environ').exists(), 'reads the server environment from /proc')
    def test_private_servers_never_inherit_the_ssh_login_running_the_tests(self):
        login = {'SSH_CONNECTION': '10.8.0.2 51000 10.8.0.1 22', 'SSH_CLIENT': '10.8.0.2 51000 22',
                 'SSH_AUTH_SOCK': str(self.directory / 'agent')}
        with patch.dict(os.environ, login):
            TmuxFixture.setUp(self)  # A fresh fixture, built from that login.
        self.start()
        server = self.tmux('display-message', '-p', '#{pid}')
        environment = dict(entry.split(b'=', 1) for entry in
                           Path(f'/proc/{server}/environ').read_bytes().split(b'\0') if b'=' in entry)
        self.assertEqual({name for name in login if name.encode() in environment}, set())
        self.assertTrue(Path(os.fsdecode(environment[b'XDG_RUNTIME_DIR'])).is_relative_to(self.directory))

    def test_runtime_reload_keeps_sessions_status_and_capability_counts(self):
        self.start()
        self.tmux('set-option', '-g', '@cctab_window_strip', '🔵')
        before = self.tmux('list-panes', '-a', '-F', '#{pane_id}:#{pane_pid}')
        self.do_reload()
        self.reload_kitty.assert_called_once_with()
        features = self.tmux('show-options', '-s', 'terminal-features')
        overrides = self.tmux('show-options', '-s', 'terminal-overrides')
        self.do_reload()
        self.assertEqual(self.tmux('show-options', '-s', 'terminal-features'), features)
        self.assertEqual(self.tmux('show-options', '-s', 'terminal-overrides'), overrides)
        self.assertEqual(self.tmux('list-panes', '-a', '-F', '#{pane_id}:#{pane_pid}'), before)
        self.assertEqual(self.tmux('show-options', '-gv', '@cctab_window_strip'), '🔵')
        rendered = self.tmux('display-message', '-p', '#{E:@claude_tab_active_strip}')
        self.assertIn('#[fg=#1565c0]⬤', rendered)
        self.assertIn('bg=#e5e7eb', self.tmux('show-options', '-gv', 'window-status-current-format'))
        for key, filename in [('F1', 'bin/shortcuts.py'), ('F2', 'bin/ssh_picker.py')]:
            binding = next(line for line in self.tmux('list-keys', '-T', 'prefix').splitlines()
                           if shlex.split(line)[3] == key)
            self.assertIn(filename, binding)
            self.assertIn('@dalftui_root', binding)
        root_output = self.tmux('display-message', '-p',
                                tmux_editor.PATH_OUTPUT_PREFIX + '#{@dalftui_root}')
        self.assertEqual(Path(tmux_editor.decode_path_output(root_output)).resolve(), self.repo)

    def test_title_label_shows_the_ssh_host_literally_or_the_short_host_name(self):
        self.start()
        self.do_reload()
        self.tmux('new-session', '-d', '-s', 'remote', 'sleep 600')
        self.tmux('set-option', '-t', 'remote', '@dalftui_host', 'alice@prod#{host},#[x]')
        label = '#{E:@cctab_label}'
        self.assertEqual(self.tmux('display-message', '-p', '-t', 'remote', label),
                         'alice@prod#{host},#[x]')
        self.assertEqual(self.tmux('display-message', '-p', '-t', 'verify', label),
                         self.tmux('display-message', '-p', '#{host_short}'))

    def test_runtime_update_and_local_override_require_no_install(self):
        self.start()
        self.do_reload()
        config = self.repo / 'config/tmux.conf'
        config.write_text(config.read_text().replace('history-limit 100000', 'history-limit 76543'))
        self.do_reload()
        self.assertEqual(self.tmux('show-options', '-gv', 'history-limit'), '76543')
        local = self.paths.config_dir / 'tmux/local.conf'
        local.write_text('set -g history-limit 3210\n')
        self.do_reload()
        self.assertEqual(self.tmux('show-options', '-gv', 'history-limit'), '3210')

    def test_reload_does_not_start_a_tmux_server(self):
        self.do_reload()
        self.assertFalse(self.socket.exists())

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Jobs are found through Linux /proc')
    def test_cleanup_waits_for_background_jobs_before_removing_the_runtime_directory(self):
        # The hooks' run-shell -b helpers outlive kill-server; removing the
        # runtime directory under them would send them to the real one.
        self.start()
        runtime = Path(self.env['XDG_RUNTIME_DIR'])
        entry = os.fsencode('XDG_RUNTIME_DIR=' + str(runtime))
        # Like the hooks' helper, each command is a child of the job's shell.
        self.tmux('run-shell', '-b', 'sh -c \'sleep 1; touch "$XDG_RUNTIME_DIR/finished"\' || :')
        self.tmux('run-shell', '-b', 'sleep 60 || :')
        stop_private_tmux(self.command, self.env, timeout=3)
        self.assertEqual(processes_with_environment(entry), [])
        self.assertTrue((runtime / 'finished').exists())


class ServerInstallationTests(DisposableSetup):
    def test_server_install_never_changes_existing_kitty_files(self):
        self.paths.kitty.parent.mkdir(parents=True)
        self.paths.kitty.write_text('font_size 9.0\n')
        local = self.paths.config_dir / 'kitty/local.conf'
        local.write_text('font_size 8.0\n')
        files = {path: (path.read_bytes(), path.stat().st_mtime_ns)
                 for path in (self.paths.kitty, local)}
        self.install(profile='server')
        self.assertEqual(setup.installed_profile(self.paths), 'server')
        self.assertEqual(files, {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in files})

    def test_server_mode_and_overrides_survive_install_without_flags(self):
        self.install(profile='server')
        local = self.paths.config_dir / 'tmux/local.conf'
        local.write_text('set -g history-limit 5678\n')
        before = {path: path.stat().st_mtime_ns for path in (local, self.paths.tmux)}
        self.assertIsNone(self.install())
        self.assertEqual(setup.installed_profile(self.paths), 'server')
        self.assertEqual(before, {path: path.stat().st_mtime_ns for path in before})
        self.assertFalse(self.paths.kitty.parent.exists())

    def test_old_desktop_loader_is_migrated_with_a_backup(self):
        previous = setup.loaders(self.paths, legacy=True)[1]
        self.paths.tmux.write_bytes(previous)
        self.assertEqual(setup.installed_profile(self.paths), 'desktop')
        backup = self.install()
        records = json.loads((backup / 'manifest.json').read_text())
        item = next(item for item in records if item['original'] == str(self.paths.tmux))
        self.assertEqual((backup / item['backup']).read_bytes(), previous)
        self.assertEqual(setup.installed_profile(self.paths), 'desktop')

    def test_edited_loader_is_preserved_when_switching_mode(self):
        self.install()
        self.paths.tmux.write_text(self.paths.tmux.read_text() + 'set -g status off\n')
        before = self.paths.tmux.read_bytes()
        with self.assertRaisesRegex(ValueError, 'Managed loader was edited'):
            self.install(profile='server')
        self.assertEqual(self.paths.tmux.read_bytes(), before)

    def test_cli_installs_and_repeats_with_no_kitty_or_ssh_in_path(self):
        server_bin = self.directory / 'server-bin'
        server_bin.mkdir()
        for command in ('tmux', 'git', 'less'):
            executable = shutil.which(command)
            if not executable:
                self.skipTest(f'{command} is required for this CLI test')
            (server_bin / command).symlink_to(executable)
        for command in ('oh-my-posh', 'uv'):
            (server_bin / command).write_text('#!/bin/sh\n')
            (server_bin / command).chmod(0o755)
        loader = SourceFileLoader('installer_entry', str(ROOT / 'install'))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        with patch.dict(os.environ, {'PATH': str(server_bin)}):
            self.assertIsNone(shutil.which('kitty'))
            self.assertIsNone(shutil.which('ssh'))
            with patch.object(setup.Paths, 'current', return_value=self.paths):
                for flags in [['--server'], []]:
                    with patch.object(sys, 'argv', ['install', *flags, '--socket', str(self.directory / 'tmux.socket')]):
                        with redirect_stdout(io.StringIO()):
                            self.assertEqual(installer.main(), 0)
        self.assertEqual(setup.installed_profile(self.paths), 'server')
        self.assertFalse(self.paths.kitty.parent.exists())

    def test_server_dry_run_does_not_offer_kitty_changes(self):
        output = io.StringIO()
        with redirect_stdout(output):
            setup.install(self.paths, self.repo, profile='server', dry_run=True)
        self.assertNotIn('kitty', output.getvalue().lower())
        self.assertFalse(self.paths.config_dir.exists())

    def test_server_guide_uses_tmux_keys_without_kitty_keys(self):
        live = subprocess.CompletedProcess(['tmux'], 0, stdout='bind-key -T prefix F1 display-popup help\n')
        with patch.object(shortcuts.sys, 'platform', 'linux'), \
                patch.object(shortcuts.subprocess, 'run', return_value=live):
            content = shortcuts.render(tmux_only=True)
        self.assertIn('Ctrl+B → c', content)
        self.assertIn('Live tmux bindings'.upper(), content)
        self.assertIn('SELECT / COPY / PASTE', content)
        self.assertIn('Ctrl+B → z to zoom', content)
        self.assertIn('in Windows Terminal, select before', content)
        self.assertIn('Ctrl+B → Page Up, then drag to select', content)
        self.assertIn('Click+drag', content)
        self.assertNotIn('drag shows a hint', content)
        self.assertNotIn('Shift+Page Up', content)
        self.assertNotIn('Shift+Insert', content)
        self.assertNotIn('Copy selection / paste using your local terminal', content)
        self.assertNotIn('KITTY TERMINAL', content)
        self.assertNotIn('SSH / SERVERS', content)


class ServerTmuxTests(TmuxFixture):
    profile = 'server'

    def prefix_bindings(self):
        return {shlex.split(line)[3]: line
                for line in self.tmux('list-keys', '-T', 'prefix').splitlines()}

    def test_server_reload_preserves_panes_claude_status_and_adapts_popups(self):
        self.start()
        before = self.tmux('list-panes', '-a', '-F', '#{pane_id}:#{pane_pid}')
        self.tmux('set-option', '-g', '@cctab_window_strip', '🟣')
        self.do_reload()
        self.do_reload()
        self.assertEqual(self.tmux('list-panes', '-a', '-F', '#{pane_id}:#{pane_pid}'), before)
        self.assertIn('#[fg=#8e24aa]⬤', self.tmux('display-message', '-p', '#{E:@claude_tab_active_strip}'))
        self.assertEqual(self.tmux('show-options', '-gv', '@dalftui_profile'), 'server')
        bindings = self.prefix_bindings()
        self.assertNotIn('F2', bindings)
        self.assertIn('bin/shortcuts.py --tmux-only', bindings['F1'])
        self.reload_kitty.assert_not_called()
        self.assertFalse(self.paths.kitty.parent.exists())
        env = dict(self.env, TMUX=f'{self.socket},{self.tmux("display-message", "-p", "#{pid}")},0')
        result = subprocess.run([sys.executable, str(self.repo / 'bin/shortcuts.py'), '--tmux-only', '--print'],
                                capture_output=True, text=True, env=env, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('LIVE TMUX BINDINGS', result.stdout)
        self.assertNotIn('Cannot read', result.stdout)

    def test_switching_modes_removes_and_restores_the_desktop_picker(self):
        self.start()
        self.do_reload()
        self.assertNotIn('F2', self.prefix_bindings())
        self.install(profile='desktop')
        self.do_reload()
        self.assertIn('bin/ssh_picker.py', self.prefix_bindings()['F2'])
        self.install(profile='server')
        self.do_reload()
        self.assertNotIn('F2', self.prefix_bindings())
        self.assertIn('--tmux-only', self.prefix_bindings()['F1'])

    def test_server_git_update_and_local_override_need_only_reload(self):
        self.start()
        self.do_reload()
        config = self.repo / 'config/tmux.conf'
        config.write_text(config.read_text().replace('history-limit 100000', 'history-limit 87654'))
        self.do_reload()
        self.assertEqual(self.tmux('show-options', '-gv', 'history-limit'), '87654')
        local = self.paths.config_dir / 'tmux/local.conf'
        local.write_text('set -g history-limit 8765\n')
        self.do_reload()
        self.assertEqual(self.tmux('show-options', '-gv', 'history-limit'), '8765')
        self.assertEqual(setup.installed_profile(self.paths), 'server')


class MacTests(DisposableSetup):
    """The macOS mode, with the platform patched so it also runs on Linux."""
    def setUp(self):
        super().setUp()
        platform = patch.object(setup.sys, 'platform', 'darwin')
        platform.start()
        self.addCleanup(platform.stop)

    def test_new_mac_installation_defaults_to_macos_and_writes_only_zshrc(self):
        self.assertEqual(setup.installed_profile(self.paths), 'desktop')  # Patched in setUp.
        with patch.object(setup, 'DEFAULT_PROFILE', 'macos'):
            self.assertEqual(setup.installed_profile(self.paths), 'macos')
        self.paths.zshrc.write_text('setopt autocd\n')
        self.install(profile='macos')
        self.assertEqual(setup.installed_profile(self.paths), 'macos')
        content = self.paths.zshrc.read_text()
        self.assertTrue(content.startswith('setopt autocd\n' + setup.PROMPT_MARKER + '\n'))
        self.assertIn('config/prompt.zsh', content)
        self.assertFalse(self.paths.bashrc.exists())
        self.assertFalse(self.paths.kitty.parent.exists())
        self.install_font.assert_called_once_with(False)
        self.assertIsNone(self.install())
        self.assertEqual(self.paths.zshrc.read_text(), content)

    def test_zdotdir_is_honored(self):
        zdotdir = self.directory / 'zdotdir'
        with patch.dict(os.environ, {'ZDOTDIR': str(zdotdir)}):
            self.install(profile='macos')
            self.assertEqual(self.paths.zshrc, zdotdir / '.zshrc')
            self.assertIn(setup.PROMPT_MARKER, self.paths.zshrc.read_text())
        self.assertFalse((self.paths.home_dir / '.zshrc').exists())

    @unittest.skipUnless(shutil.which('zsh'), 'zsh is required')
    def test_unexported_zdotdir_from_zshenv_is_honored_and_uninstalled(self):
        (self.paths.home_dir / '.zshenv').write_text('ZDOTDIR=$HOME/zd\n')
        self.assertEqual(self.paths.zshrc, self.paths.home_dir / 'zd/.zshrc')
        self.install(profile='macos')
        self.assertIn(setup.PROMPT_MARKER, (self.paths.home_dir / 'zd/.zshrc').read_text())
        with redirect_stdout(io.StringIO()):
            setup.uninstall(self.paths)
        self.assertEqual((self.paths.home_dir / 'zd/.zshrc').read_text(), '')

    @unittest.skipUnless(shutil.which('zsh'), 'zsh is required')
    def test_unexported_zdotdir_from_zprofile_is_honored(self):
        # Terminal.app and iTerm2 start login shells, which also read ~/.zprofile.
        (self.paths.home_dir / '.zprofile').write_text('ZDOTDIR=$HOME/zp\n')
        self.assertEqual(self.paths.zshrc, self.paths.home_dir / 'zp/.zshrc')

    def test_vscode_settings_use_the_library_path_and_are_removed(self):
        self.vscode_present.return_value = True
        self.assertEqual(self.paths.vscode_settings,
                         self.paths.home_dir / 'Library/Application Support/Code/User/settings.json')
        self.install(profile='macos')
        self.assertEqual(json.loads(self.paths.vscode_settings.read_text()), terminal.VSCODE_SETTINGS)
        with redirect_stdout(io.StringIO()):
            setup.uninstall(self.paths)
        self.assertEqual(json.loads(self.paths.vscode_settings.read_text()), {})
        self.assertEqual(self.paths.zshrc.read_text(), '')
        self.assertFalse(self.paths.tmux.exists())
        self.assertFalse(self.paths.root.is_symlink())

    def test_tmux_editor_uses_the_server_environment(self):
        with patch.object(tmux_editor.Path, 'read_bytes', side_effect=AssertionError('/proc was read')):
            self.assertEqual(tmux_editor.client_environment(1), dict(os.environ))

    def test_guide_names_mac_keys(self):
        with patch.object(shortcuts.subprocess, 'run', side_effect=[subprocess.CompletedProcess([], 0, 'macos\n'), OSError('no server')]):
            content = shortcuts.render(tmux_only=True)
        self.assertIn('Cmd+C / Cmd+V', content)
        self.assertIn('Option+drag', content)
        self.assertIn('Ctrl+B → Fn+F1', content)
        self.assertIn('Ctrl+B → h', content)
        self.assertNotIn('kitty', content)

    @unittest.skipUnless(shutil.which('zsh'), 'zsh is required')
    def test_zsh_loader_runs_init_before_job_counts(self):
        self.install(profile='macos')
        command_dir = self.directory / 'commands'
        command_dir.mkdir()
        fake = command_dir / 'oh-my-posh'
        fake.write_text('#!/bin/sh\n'
                        'printf "%s\\n" "$@" > "$TEST_ARGUMENTS"\n'
                        'echo "set_poshcontext() { :; }"\n')
        fake.chmod(0o755)
        arguments = self.directory / 'arguments'
        env = dict(os.environ, HOME=str(self.paths.home_dir), ZDOTDIR=str(self.paths.home_dir),
                   TEST_ARGUMENTS=str(arguments), PATH=str(command_dir) + os.pathsep + os.environ['PATH'])
        script = 'sleep 30 & set_poshcontext; kill %1; echo "$OMP_JOBS_RUNNING"'
        result = subprocess.run(['zsh', '-i', '-c', script], env=env, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip().splitlines()[-1], '1')
        init, shell, flag, theme = arguments.read_text().splitlines()
        self.assertEqual([init, shell, flag], ['init', 'zsh', '--config'])
        self.assertEqual(Path(theme).resolve(), self.repo / 'config/oh-my-posh.omp.json')


class MacTmuxTests(TmuxFixture):
    profile = 'macos'

    def keys(self, table):
        return {shlex.split(line)[3]: line for line in self.tmux('list-keys', '-T', table).splitlines()}

    def test_mac_copies_with_pbcopy_and_switching_back_removes_mac_keys(self):
        self.start()
        self.tmux('set-option', '-s', 'terminal-overrides[100]', '*:Tc')  # From the older configuration.
        removed = ['C-S-F1', 'C-S-F3', *(f'C-M-{shift}{arrow}' for shift in ('', 'S-')
                                         for arrow in ('Up', 'Down', 'Left', 'Right'))]
        for key in removed:  # Root keys bound by earlier versions.
            self.tmux('bind-key', '-n', key, 'display-message', 'old')
        self.do_reload()
        self.assertEqual(self.tmux('show-options', '-sv', 'copy-command'), 'pbcopy')
        self.assertEqual(self.tmux('show-options', '-sv', 'terminal-overrides[100]'), '')
        prefix, root = self.keys('prefix'), self.keys('root')
        self.assertNotIn('F2', prefix)
        self.assertIn('bin/shortcuts.py --tmux-only', prefix['F1'])
        self.assertFalse(set(removed) & set(root))
        self.assertIn('copy-mode -M', root['MouseDrag1Pane'])
        self.install(profile='server')
        self.do_reload()
        self.assertEqual(self.tmux('show-options', '-sv', 'copy-command'), '')
        self.assertEqual(self.tmux('show-options', '-sv', 'terminal-overrides[100]'), '')
        self.assertEqual(self.keys('root')['MouseDrag1Pane'], root['MouseDrag1Pane'])


class UninstallTests(DisposableSetup):
    def uninstall(self, **kwargs):
        output = io.StringIO()
        with redirect_stdout(output):
            setup.uninstall(self.paths, **kwargs)
        return output.getvalue()

    def tree(self):
        """Every path under the disposable directory with its content or link target."""
        result = {}
        for path in sorted(self.directory.rglob('*')):
            if path.is_relative_to(self.repo):
                continue
            result[path] = (os.readlink(path) if path.is_symlink() else
                            path.read_bytes() if path.is_file() else None)
        return result

    def test_install_then_uninstall_leaves_only_user_content(self):
        self.paths.bashrc.write_text('alias ll="ls -l"\n')
        self.paths.bashrc.chmod(0o600)
        self.paths.tmux.write_text('set -g mouse off\n')
        self.install()
        local_tmux = self.paths.config_dir / 'tmux/local.conf'
        local_tmux.write_text('set -g history-limit 4321\n')
        output = self.uninstall()
        self.assertEqual(self.paths.bashrc.read_text(), 'alias ll="ls -l"\n')
        self.assertEqual(stat.S_IMODE(self.paths.bashrc.stat().st_mode), 0o600)
        self.assertEqual(self.paths.tmux.read_text(), 'set -g mouse off\n')
        self.assertIn(f'Restore {self.paths.tmux} from ', output)
        for path in (self.paths.root, self.paths.kitty, self.paths.config_dir / 'tmux/shortcuts.py',
                     self.paths.config_dir / 'kitty/local.conf'):
            self.assertFalse(path.exists() or path.is_symlink(), path)
        self.assertEqual(local_tmux.read_text(), 'set -g history-limit 4321\n')
        self.assertIn(f'Kept personal settings: {local_tmux}', output)
        self.assertIn('keep their current configuration until restarted', output)
        backups = list((self.paths.state_dir / 'dalftui/backups').iterdir())
        self.assertEqual(len(backups), 2)  # Install, then uninstall.

        before = self.tree()
        self.assertIn('Nothing to uninstall.', self.uninstall())
        self.assertEqual(self.tree(), before)
        self.install()
        self.assertEqual(self.paths.root.resolve(), self.repo)
        self.assertEqual(self.paths.bashrc.read_text().count(setup.PROMPT_MARKER), 1)
        self.assertEqual(setup.installed_profile(self.paths), 'desktop')

    def test_uninstall_without_earlier_files_removes_everything_created(self):
        self.install(profile='server')
        self.uninstall()
        self.assertEqual(self.paths.bashrc.read_text(), '')
        self.assertFalse(self.paths.tmux.exists())
        self.assertEqual([path for path in self.paths.config_dir.rglob('*') if not path.is_dir()], [])

    def test_dry_run_changes_nothing(self):
        self.install()
        before = self.tree()
        output = self.uninstall(dry_run=True)
        self.assertIn(f'Back up and remove: {self.paths.root}', output)
        self.assertIn(f'Back up and replace: {self.paths.bashrc}', output)
        self.assertIn('Dry run: no files changed.', output)
        self.assertEqual(self.tree(), before)

    def test_edited_and_user_files_are_kept(self):
        self.install()
        self.paths.kitty.write_text(self.paths.kitty.read_text() + 'font_size 9.0\n')
        bashrc = self.paths.bashrc.read_text().replace('] && .', '] && source')
        self.paths.bashrc.write_text(bashrc)
        guide = self.paths.config_dir / 'tmux/shortcuts.py'
        guide.unlink()
        guide.symlink_to('/my/own/guide.py')
        output = self.uninstall()
        self.assertIn(f'Kept edited loader: {self.paths.kitty}', output)
        self.assertIn('font_size 9.0\n', self.paths.kitty.read_text())
        self.assertEqual(self.paths.bashrc.read_text(), bashrc)
        self.assertIn('Kept an edited', output)
        self.assertEqual(os.readlink(guide), '/my/own/guide.py')
        self.assertFalse(self.paths.tmux.exists())
        self.assertIn(f'Kept {self.paths.root}: the edited loader still sources it', output)
        self.assertEqual(self.paths.root.resolve(), self.repo)

    def test_newest_original_is_restored_even_when_it_is_a_link(self):
        self.paths.tmux.write_text('OLD FILE\n')
        self.install(profile='server')
        self.uninstall()
        self.paths.tmux.unlink()
        self.paths.tmux.symlink_to('dotfiles/tmux.conf')
        self.install(profile='server')
        self.uninstall()
        self.assertEqual(os.readlink(self.paths.tmux), 'dotfiles/tmux.conf')

    def test_user_owned_tmux_conf_and_directory_root_are_kept(self):
        self.paths.tmux.write_text('set -g mouse on\n')
        self.paths.root.mkdir(parents=True)
        self.assertIn(f'Kept, not a dalftui link: {self.paths.root}', self.uninstall())
        self.assertEqual(self.paths.tmux.read_text(), 'set -g mouse on\n')

    def test_failure_rolls_back_removed_files(self):
        self.install()
        original_write = setup.write

        def fail_on_bashrc(path, item):
            if path == self.paths.bashrc:
                raise OSError('simulated uninstall failure')
            original_write(path, item)

        def outside_state(tree):
            return {path: value for path, value in tree.items() if not path.is_relative_to(self.paths.state_dir)}
        before = outside_state(self.tree())
        with patch.object(setup, 'write', side_effect=fail_on_bashrc):
            with self.assertRaisesRegex(OSError, 'simulated'):
                self.uninstall()
        self.assertEqual(outside_state(self.tree()), before)

    def test_vscode_values_are_removed_only_while_they_are_dalftui_values(self):
        self.vscode_present.return_value = True
        self.paths.vscode_settings.parent.mkdir(parents=True)
        original = b'\xef\xbb\xbf{\r\n  // mine\r\n  "editor.fontSize": 14,\r\n}\r\n'
        self.paths.vscode_settings.write_bytes(original)
        self.install()
        installed = self.paths.vscode_settings.read_bytes()
        self.paths.vscode_settings.write_bytes(installed.replace(b'": 12', b'": 15'))
        output = self.uninstall()
        updated = self.paths.vscode_settings.read_bytes()
        self.assertTrue(updated.startswith(b'\xef\xbb\xbf{\r\n  // mine\r\n'))
        self.assertEqual(json.loads(terminal.clean_jsonc(updated.decode('utf-8-sig'))),
                         {'editor.fontSize': 14, 'terminal.integrated.fontSize': 15})
        self.assertNotIn('Earlier VS Code font settings', output)  # The record says install replaced nothing.
        self.assertFalse(setup.vscode_record_path(self.paths).exists())

    def vscode_text(self):
        return json.loads(terminal.clean_jsonc(self.paths.vscode_settings.read_text(encoding='utf-8-sig')))

    def test_a_home_never_installed_keeps_matching_values_and_unrelated_links(self):
        mine = self.directory / 'mydots'
        mine.mkdir()
        self.paths.root.parent.mkdir(parents=True)
        self.paths.root.symlink_to(mine)
        self.paths.vscode_settings.parent.mkdir(parents=True)
        self.paths.vscode_settings.write_text('{"terminal.integrated.fontFamily": "Fira Code", '
                                              '"terminal.integrated.fontSize": 12}\n')
        local_tmux = self.paths.config_dir / 'tmux/local.conf'
        local_tmux.parent.mkdir(parents=True)
        local_tmux.write_text(setup.LOCAL_TMUX)
        before = self.tree()
        output = self.uninstall(dry_run=True) + self.uninstall()
        self.assertIn(f'Kept, not a link to a dalftui checkout: {self.paths.root}', output)
        self.assertIn('Nothing to uninstall.', output)
        self.assertEqual(self.tree(), before)

    def test_a_link_to_a_checkout_is_removed_without_loaders(self):
        self.install()
        self.paths.tmux.unlink()
        self.paths.kitty.unlink()
        self.uninstall()
        self.assertFalse(self.paths.root.is_symlink())

    def test_vscode_values_install_found_are_kept(self):
        self.vscode_present.return_value = True
        self.paths.vscode_settings.parent.mkdir(parents=True)
        mine = {'editor.tabSize': 4, **terminal.VSCODE_SETTINGS}
        self.paths.vscode_settings.write_text(json.dumps(mine))
        self.install()
        record = json.loads(setup.vscode_record_path(self.paths).read_text())
        self.assertEqual(record['files'], {str(self.paths.vscode_settings): {}})
        self.uninstall()
        self.assertEqual(self.vscode_text(), mine)
        self.assertFalse(setup.vscode_record_path(self.paths).exists())

    def test_vscode_values_install_replaced_are_restored(self):
        self.vscode_present.return_value = True
        self.paths.vscode_settings.parent.mkdir(parents=True)
        original = ('{\n  // mine\n  "terminal.integrated.fontFamily": "JetBrains Mono",\n'
                    '  "terminal.integrated.fontSize": 14\n}\n')
        self.paths.vscode_settings.write_text(original)
        self.install()
        self.assertEqual(self.vscode_text(), terminal.VSCODE_SETTINGS)
        output = self.uninstall()
        self.assertEqual(self.paths.vscode_settings.read_text(), original)
        self.assertNotIn('Earlier VS Code font settings', output)

    def test_only_the_vscode_value_install_changed_is_restored(self):
        self.vscode_present.return_value = True
        self.paths.vscode_settings.parent.mkdir(parents=True)
        mine = {'terminal.integrated.fontFamily': 'Fira Code', 'terminal.integrated.fontSize': 12}
        self.paths.vscode_settings.write_text(json.dumps(mine))
        self.install()
        self.uninstall()
        self.assertEqual(self.vscode_text(), mine)

    def test_an_installation_from_before_the_record_uninstalls_as_before(self):
        self.vscode_present.return_value = True
        self.paths.vscode_settings.parent.mkdir(parents=True)
        self.paths.vscode_settings.write_text('{"editor.tabSize": 4}\n')
        self.install()
        setup.vscode_record_path(self.paths).unlink()
        output = self.uninstall()
        self.assertEqual(self.vscode_text(), {'editor.tabSize': 4})
        self.assertIn('Earlier VS Code font settings', output)
        for path in (self.paths.root, self.paths.config_dir / 'tmux/local.conf'):
            self.assertFalse(path.exists() or path.is_symlink(), path)

    def test_rerunning_install_records_an_installation_from_before_the_record(self):
        self.vscode_present.return_value = True
        self.paths.vscode_settings.parent.mkdir(parents=True)
        self.paths.vscode_settings.write_text('{}')
        self.install()
        record = setup.vscode_record_path(self.paths)
        record.unlink()
        self.install()
        keys = json.loads(record.read_text())['files'][str(self.paths.vscode_settings)]
        self.assertEqual(keys, {key: {'written': value} for key, value in terminal.VSCODE_SETTINGS.items()})
        before = self.tree()
        self.install()
        self.assertEqual(self.tree(), before)
        self.uninstall()
        self.assertEqual(self.vscode_text(), {})

    def test_an_unreadable_vscode_record_falls_back_to_matching_values(self):
        self.vscode_present.return_value = True
        self.paths.vscode_settings.parent.mkdir(parents=True)
        self.paths.vscode_settings.write_text('{}')
        self.install()
        setup.vscode_record_path(self.paths).write_text('{broken')
        output = self.uninstall()
        self.assertIn('Ignoring an unreadable VS Code record', output)
        self.assertEqual(self.vscode_text(), {})
        self.assertFalse(setup.vscode_record_path(self.paths).exists())

    def test_a_file_from_an_earlier_install_cycle_is_not_restored(self):
        self.paths.tmux.write_text('set -g mouse off\n')
        self.install()
        self.uninstall()
        self.assertEqual(self.paths.tmux.read_text(), 'set -g mouse off\n')
        self.paths.tmux.unlink()  # The user no longer wants it.
        self.install()
        output = self.uninstall()
        self.assertFalse(self.paths.tmux.exists())
        self.assertNotIn('Restore', output)

    def test_a_backup_name_cannot_leave_its_directory(self):
        outside = self.directory / 'outside.txt'
        outside.write_text('not a backup\n')
        self.install()
        manifest = self.paths.state_dir / 'dalftui/backups/1/manifest.json'
        manifest.parent.mkdir(parents=True)
        relative = os.path.relpath(outside, manifest.parent)
        manifest.write_text(json.dumps([{'original': str(self.paths.tmux), 'backup': relative, 'kind': 'file'}]))
        self.uninstall()
        self.assertFalse(self.paths.tmux.exists())

    def test_a_retried_uninstall_still_restores_the_original(self):
        self.paths.tmux.write_text('set -g mouse off\n')
        self.install()
        unlink = Path.unlink

        def fail_on_root(path, *args, **kwargs):
            if path == self.paths.root:
                raise OSError('simulated failure')
            return unlink(path, *args, **kwargs)
        with patch.object(Path, 'unlink', fail_on_root):
            with self.assertRaisesRegex(OSError, 'simulated'):
                self.uninstall()
        self.assertIn(f'Restore {self.paths.tmux} from ', self.uninstall())
        self.assertEqual(self.paths.tmux.read_text(), 'set -g mouse off\n')

    def test_values_set_after_an_install_without_vscode_are_kept(self):
        self.install()
        self.paths.vscode_settings.parent.mkdir(parents=True)
        mine = {'terminal.integrated.fontSize': 12, 'editor.tabSize': 4}
        self.paths.vscode_settings.write_text(json.dumps(mine))
        self.vscode_present.return_value = True
        self.install()
        self.uninstall()
        self.assertEqual(self.vscode_text(), mine)

    def test_a_link_to_a_checkout_shows_an_installation_from_before_the_record(self):
        self.vscode_present.return_value = True
        self.paths.vscode_settings.parent.mkdir(parents=True)
        self.paths.vscode_settings.write_text('{}')
        self.install()
        setup.vscode_record_path(self.paths).unlink()
        self.paths.tmux.unlink()
        self.paths.kitty.unlink()
        self.install()
        self.uninstall()
        self.assertEqual(self.vscode_text(), {})

    def test_the_record_stays_while_an_edited_loader_is_kept(self):
        self.vscode_present.return_value = True
        self.paths.vscode_settings.parent.mkdir(parents=True)
        self.paths.vscode_settings.write_text(json.dumps(terminal.VSCODE_SETTINGS))
        self.install()
        self.paths.tmux.write_text(self.paths.tmux.read_text() + 'set -g mouse on\n')
        self.uninstall()
        self.assertTrue(setup.vscode_record_path(self.paths).exists())
        self.uninstall()
        self.assertEqual(self.vscode_text(), terminal.VSCODE_SETTINGS)

    def test_settings_that_are_not_an_object_stop_uninstall(self):
        self.vscode_present.return_value = True
        self.paths.vscode_settings.parent.mkdir(parents=True)
        self.paths.vscode_settings.write_text('{"terminal.integrated.fontSize": 14}')
        self.install()
        self.paths.vscode_settings.write_text('[]')
        with self.assertRaisesRegex(ValueError, 'Fix the VS Code settings first'):
            self.uninstall()

    def test_a_value_changed_by_an_update_keeps_what_install_first_replaced(self):
        self.vscode_present.return_value = True
        self.paths.vscode_settings.parent.mkdir(parents=True)
        self.paths.vscode_settings.write_text('{"terminal.integrated.fontSize": 14}')
        self.install()
        with patch.dict(terminal.VSCODE_SETTINGS, {'terminal.integrated.fontSize': 13}):
            self.install()
            self.assertEqual(self.vscode_text()['terminal.integrated.fontSize'], 13)
            self.uninstall()
        self.assertEqual(self.vscode_text(), {'terminal.integrated.fontSize': 14})

    def test_a_record_for_other_settings_is_kept_and_stops_value_matching(self):
        self.vscode_present.return_value = True
        self.paths.vscode_settings.parent.mkdir(parents=True)
        self.paths.vscode_settings.write_text('{}')
        self.install()
        record = setup.vscode_record_path(self.paths)
        content = json.loads(record.read_text())
        content['files'] = {'/elsewhere/settings.json': content['files'][str(self.paths.vscode_settings)]}
        record.write_text(json.dumps(content))
        self.uninstall()
        self.assertEqual(self.vscode_text(), terminal.VSCODE_SETTINGS)
        self.assertEqual(set(json.loads(record.read_text())['files']), {'/elsewhere/settings.json'})

    def test_cli_uninstalls_without_dependencies_and_rejects_modes(self):
        self.install()
        loader = SourceFileLoader('installer_entry', str(ROOT / 'install'))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        with patch.dict(os.environ, {'PATH': str(self.directory / 'empty')}):
            with patch.object(setup.Paths, 'current', return_value=self.paths):
                for flags in [['--uninstall', '--dry-run'], ['--uninstall']]:
                    with patch.object(sys, 'argv', ['install', *flags]):
                        with redirect_stdout(io.StringIO()) as output:
                            self.assertEqual(installer.main(), 0)
                    self.assertNotIn('reload', output.getvalue())
                    self.assertEqual(self.paths.root.is_symlink(), '--dry-run' in flags)
                with patch.object(sys, 'argv', ['install', '--uninstall', '--server']):
                    with redirect_stdout(io.StringIO()), patch('sys.stderr', io.StringIO()):
                        with self.assertRaises(SystemExit):
                            installer.main()


def load_installer():
    loader = SourceFileLoader('installer_entry', str(ROOT / 'install'))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    installer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(installer)
    return installer


class OldPythonTests(unittest.TestCase):
    """Before Python 3.11, install reruns itself under uv on macOS; the check stays offline."""
    class Exec(Exception):
        pass

    def guard(self, platform, flags, found='', uv='/opt/homebrew/bin/uv'):
        calls = {}

        def execute(name):
            def run(*args):
                calls[name] = args
                raise self.Exec(name)
            return run

        def find(command, **_):
            calls['find'] = command
            return subprocess.CompletedProcess(command, 0 if found else 2, stdout=found + '\n' if found else '')

        stderr = io.StringIO()
        with patch.object(sys, 'version_info', (3, 9, 6)), patch.object(sys, 'platform', platform), \
                patch.object(sys, 'argv', ['install', *flags]), patch('sys.stderr', stderr), \
                patch.object(shutil, 'which', return_value=uv), patch.object(subprocess, 'run', find), \
                patch.object(os, 'execv', execute('execv')), patch.object(os, 'execvp', execute('execvp')):
            try:
                load_installer()
            except self.Exec:
                return 'exec', calls, stderr.getvalue()
            except SystemExit as raised:
                return raised.code, calls, stderr.getvalue()
        self.fail('the guard let an old Python import the setup module')

    def test_install_reruns_under_uv_run_unchanged(self):
        result, calls, _ = self.guard('darwin', ['--server'])
        self.assertEqual(result, 'exec')
        self.assertEqual(calls['execvp'][1][:5], ['uv', 'run', '--no-project', '--python', '>=3.11'])
        self.assertNotIn('find', calls)
        code, _, _ = self.guard('linux', ['--server'])
        self.assertEqual(code, 'Install failed: Python 3.11 or newer is required.')

    def test_check_uses_a_python_uv_has_without_downloading(self):
        for flag in ('--check', '--ch'):
            with self.subTest(flag=flag):
                result, calls, _ = self.guard('darwin', [flag, '--server'], found='/uv/python3.12/bin/python3')
                self.assertEqual(result, 'exec')
                self.assertNotIn('execvp', calls)
                self.assertEqual(calls['find'], ['uv', 'python', 'find', '--offline', '--no-cache', '--no-project',
                                                 '>=3.11'])
                self.assertEqual(calls['execv'], ('/uv/python3.12/bin/python3', [
                    '/uv/python3.12/bin/python3', str(ROOT / 'install'), flag, '--server']))

    def test_a_dry_run_uses_a_python_uv_has_without_downloading(self):
        for flags in (['--dry-run'], ['--uninstall', '--dr']):
            with self.subTest(flags=flags):
                result, calls, _ = self.guard('darwin', flags, found='/uv/python3.12/bin/python3')
                self.assertEqual(result, 'exec')
                self.assertNotIn('execvp', calls)
                self.assertEqual(calls['execv'][1][2:], flags)
        code, calls, _ = self.guard('darwin', ['--uninstall', '--dry-run'])
        self.assertNotIn('execvp', calls)
        self.assertEqual(code, 'Uninstall failed: Python 3.11 or newer is required; '
                               './install downloads one through uv, a dry run does not.')

    def test_check_without_a_suitable_python_could_not_run(self):
        code, calls, error = self.guard('darwin', ['--check'])
        self.assertEqual(code, 2)
        self.assertNotIn('execvp', calls)
        self.assertIn('Check failed: Python 3.11 or newer is required; ./install downloads one', error)
        code, calls, error = self.guard('linux', ['--check'], uv=None)
        self.assertEqual((code, calls), (2, {}))
        self.assertEqual(error, 'Check failed: Python 3.11 or newer is required.\n')


class CheckTests(DisposableSetup):
    """--check compares with what install would write, and never writes."""
    def setUp(self):
        super().setUp()
        self.dependencies = self.start_patch(patch.object(setup, 'dependencies'))
        self.font_installed = self.start_patch(patch.object(setup, 'font_installed', return_value=True))

    def start_patch(self, patcher):
        mock = patcher.start()
        self.addCleanup(patcher.stop)
        return mock

    def check(self, **kwargs):
        output = io.StringIO()
        with redirect_stdout(output):
            status = setup.check(self.paths, self.repo, **kwargs)
        return status, output.getvalue().splitlines()

    def tree(self):
        """Every path outside the checkout, with its type, content, mode and modification time."""
        result = {}
        for path in sorted(self.directory.rglob('*')):
            if path.is_relative_to(self.repo):
                continue
            info = path.lstat()
            content = (os.readlink(path) if path.is_symlink() else
                       path.read_bytes() if path.is_file() else None)
            result[path] = (content, info.st_mode, info.st_mtime_ns)
        return result

    def test_fresh_machine_reports_every_item_missing_without_writing(self):
        self.font_installed.return_value = False
        before = self.tree()
        status, lines = self.check(profile='desktop')
        self.assertEqual(status, 1)
        config = self.paths.config_dir
        self.assertEqual(lines, [
            'OK: dependencies',
            f'Missing: {self.paths.root}',
            f'Missing: {self.paths.tmux}',
            f'Missing: {config / "tmux/shortcuts.py"}',
            f'Missing: {self.paths.kitty}',
            f'Missing: {self.paths.kitty_desktop}',
            f'Missing: {self.paths.bashrc}',
            f'Missing: {config / "tmux/local.conf"}',
            f'Missing: {config / "kitty/local.conf"}',
            f'Missing: font {setup.PROMPT_FONT}',
            '9 items differ; run ./install to update.'])
        self.assertEqual(self.tree(), before)
        self.assertFalse(self.paths.config_dir.exists())
        self.assertFalse(self.paths.state_dir.exists())
        self.install_font.assert_not_called()
        self.reload_kitty.assert_not_called()
        self.dependencies.assert_called_once_with('desktop')

    def test_installed_machine_is_in_sync_and_left_untouched(self):
        self.vscode_present.return_value = True
        self.install()
        self.install_font.reset_mock()
        before = self.tree()
        status, lines = self.check()
        self.assertEqual(status, 0)
        self.assertEqual(lines[-1], 'In sync with the desktop installation.')
        self.assertTrue(all(line.startswith('OK: ') for line in lines[:-1]), lines)
        self.assertIn(f'OK: {self.paths.vscode_settings}', lines)
        self.assertEqual(self.tree(), before)
        self.assertFalse((self.paths.state_dir / 'dalftui/backups').exists())
        self.install_font.assert_not_called()

    def test_link_to_another_checkout_reports_its_target(self):
        self.install()
        self.paths.root.unlink()
        self.paths.root.symlink_to('/other/checkout')
        status, lines = self.check()
        self.assertEqual(status, 1)
        self.assertIn(f'Differs: {self.paths.root} (links to /other/checkout)', lines)
        self.assertEqual(lines[-1], '1 item differs; run ./install to update.')
        guide = self.paths.config_dir / 'tmux/shortcuts.py'
        guide.unlink()
        guide.write_text('print()\n')
        self.assertIn(f'Differs: {guide} (not a link)', self.check()[1])

    def test_directory_in_place_of_the_link_is_reported_not_raised(self):
        self.paths.root.mkdir(parents=True)
        status, lines = self.check()
        self.assertEqual(status, 1)
        self.assertIn(f'Differs: {self.paths.root} (a directory or special file; install refuses to replace it)',
                      lines)
        with self.assertRaisesRegex(ValueError, 'directory'):
            self.install()

    def test_directory_at_a_merged_path_is_reported_like_other_refusals(self):
        """~/.bashrc, a local.conf and the VS Code settings are read to compute what install writes."""
        self.vscode_present.return_value = True
        self.install()
        bashrc_store = self.directory / 'bashrc-directory'
        bashrc_store.mkdir()
        refused = [self.paths.config_dir / 'tmux/local.conf', self.paths.vscode_settings]
        for path in refused:
            path.unlink()
            path.mkdir()
        self.paths.bashrc.unlink()
        self.paths.bashrc.symlink_to(bashrc_store)
        status, lines = self.check()
        self.assertEqual(status, 1)
        reason = '(a directory or special file; install refuses to replace it)'
        for path in (self.paths.bashrc, *refused):
            self.assertIn(f'Differs: {path} {reason}', lines)
        self.assertIn(f'OK: {self.paths.tmux}', lines)
        self.assertEqual(lines[-1], '3 items differ; run ./install to update.')
        with self.assertRaisesRegex(ValueError, f'directory or special file: {re.escape(str(bashrc_store))}$'):
            self.install()

    def test_edited_kitty_loader_is_reported_and_install_still_refuses(self):
        self.install()
        self.paths.kitty.write_text(self.paths.kitty.read_text() + 'font_size 14\n')
        status, lines = self.check()
        self.assertEqual(status, 1)
        self.assertIn(f'Edited: {self.paths.kitty} (changed after install; move overrides to local.conf)', lines)
        self.assertEqual(lines[-1], '1 item differs; repair the edited file first, then run ./install to update.')
        self.paths.tmux.write_text(self.paths.tmux.read_text() + 'set -g status off\n')
        self.assertEqual(self.check()[1][-1],
                         '2 items differ; repair the edited files first, then run ./install to update.')
        with self.assertRaisesRegex(ValueError, 'Managed loader was edited'):
            self.install()

    def test_edited_loader_is_reported_and_install_still_refuses(self):
        self.install()
        self.paths.tmux.write_text(self.paths.tmux.read_text() + 'set -g status off\n')
        status, lines = self.check()
        self.assertEqual(status, 1)
        self.assertIn(f'Edited: {self.paths.tmux} (changed after install; move overrides to local.conf)', lines)
        self.assertEqual(self.check(profile='server')[1][2], lines[2])
        with self.assertRaisesRegex(ValueError, 'Managed loader was edited'):
            self.install()

    def test_mode_switch_and_foreign_loaders_are_differences(self):
        self.install(profile='server')
        status, lines = self.check()  # The installed mode by default.
        self.assertEqual(status, 0)
        self.assertEqual(lines[-1], 'In sync with the server installation.')
        status, lines = self.check(profile='desktop')
        self.assertEqual(status, 1)
        self.assertIn(f'Differs: {self.paths.tmux} (mode is server, checking desktop)', lines)
        self.assertIn(f'Missing: {self.paths.kitty}', lines)
        self.paths.tmux.write_bytes(setup.loaders(self.paths, legacy=True)[1])
        self.assertIn(f'Differs: {self.paths.tmux} (older loader without a mode)', self.check(profile='server')[1])
        self.paths.tmux.write_text('set -g mouse on\n')
        self.assertIn(f'Differs: {self.paths.tmux} (not a dalftui loader)', self.check(profile='server')[1])

    def test_missing_prompt_block_and_linked_bashrc(self):
        self.install()
        self.paths.bashrc.write_text('alias ll="ls -l"\n')
        status, lines = self.check()
        self.assertEqual(status, 1)
        self.assertIn(f'Differs: {self.paths.bashrc} (prompt block missing)', lines)
        self.install()
        store = self.directory / 'bashrc-store'
        store.write_bytes(self.paths.bashrc.read_bytes())
        self.paths.bashrc.unlink()
        self.paths.bashrc.symlink_to(store)
        self.assertIn(f'Differs: {self.paths.bashrc} (links to {store}; install writes a file)', self.check()[1])

    def test_prompt_block_states(self):
        self.install()
        installed = self.paths.bashrc.read_text()
        loader = setup.prompt_loader(self.paths, 'prompt.bash').decode()
        self.paths.bashrc.write_text(installed.replace(loader, ''))
        status, lines = self.check()
        self.assertEqual(status, 1)
        self.assertIn(f'Edited: {self.paths.bashrc} (the line after "{setup.PROMPT_MARKER}" '
                      'is not the prompt loader)', lines)
        self.paths.bashrc.write_text(installed.replace('prompt.bash', 'prompt.zsh'))
        self.assertIn(f'Differs: {self.paths.bashrc} (prompt block outdated)', self.check()[1])
        self.paths.bashrc.write_text(installed)
        self.assertEqual(self.check()[0], 0)

    def test_changed_vscode_font_is_named(self):
        self.vscode_present.return_value = True
        self.install()
        installed = self.paths.vscode_settings.read_bytes()
        self.paths.vscode_settings.write_bytes(installed.replace(b'": 12', b'": 14'))
        status, lines = self.check()
        self.assertEqual(status, 1)
        self.assertIn(f'Differs: {self.paths.vscode_settings} (fontSize is 14)', lines)
        self.paths.vscode_settings.write_text('{\n  // mine\n  "terminal.integrated.fontFamily": "Consolas",\n}\n')
        self.assertIn(f'Differs: {self.paths.vscode_settings} (fontFamily is "Consolas", fontSize not set)',
                      self.check()[1])
        self.vscode_present.return_value = False
        self.assertEqual(self.check()[0], 0)

    def test_keyboard_mismatch_names_the_azerty_include(self):
        self.install(azerty=False)
        status, lines = self.check(azerty=True)
        self.assertEqual(status, 1)
        self.assertIn(f'Differs: {self.paths.kitty} (AZERTY include missing)', lines)
        self.install(azerty=True)
        self.assertEqual(self.check(azerty=True)[0], 0)
        self.assertIn(f'Differs: {self.paths.kitty} (AZERTY include present, keyboard is other)', self.check()[1])

    def test_personal_files_are_missing_only_when_absent(self):
        self.install()
        local_tmux = self.paths.config_dir / 'tmux/local.conf'
        local_kitty = self.paths.config_dir / 'kitty/local.conf'
        local_kitty.write_text('font_size 13.0\n')
        local_tmux.unlink()
        status, lines = self.check()
        self.assertEqual(status, 1)
        self.assertIn(f'Missing: {local_tmux}', lines)
        self.assertIn(f'OK: {local_kitty}', lines)
        self.assertFalse(local_tmux.exists())

    def test_missing_font_and_dependencies_are_drift(self):
        self.install()
        self.install_font.reset_mock()
        self.font_installed.return_value = False
        status, lines = self.check()
        self.assertEqual(status, 1)
        self.assertIn(f'Missing: font {setup.PROMPT_FONT}', lines)
        self.assertNotIn(f'font {setup.PROMPT_FONT}', '\n'.join(self.check(profile='server')[1]))
        self.font_installed.return_value = True
        self.dependencies.side_effect = RuntimeError('Install the missing dependencies first: kitty')
        status, lines = self.check()
        self.assertEqual(status, 1)
        self.assertEqual(lines[0], 'Requires: Install the missing dependencies first: kitty')
        self.assertEqual(lines[-1], '1 item differs; run ./install to update.')
        self.install_font.assert_not_called()

    def test_check_never_writes_even_when_install_would_back_up_files(self):
        self.vscode_present.return_value = True
        self.paths.tmux.write_text('set -g mouse off\n')
        self.paths.bashrc.write_text('export EDITOR=vi\n')
        self.paths.vscode_settings.parent.mkdir(parents=True)
        self.paths.vscode_settings.write_text('{}\n')
        before = self.tree()
        with patch.object(setup, 'write', side_effect=AssertionError('write called')), \
                patch.object(setup, 'apply', side_effect=AssertionError('apply called')):
            status, lines = self.check()
        self.assertEqual(status, 1)
        self.assertIn(f'Differs: {self.paths.tmux} (not a dalftui loader)', lines)
        self.assertIn(f'Differs: {self.paths.bashrc} (prompt block missing)', lines)
        self.assertEqual(self.tree(), before)

    def test_cli_exit_codes_and_exclusive_options(self):
        installer = load_installer()

        def main(*flags):
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch.object(sys, 'argv', ['install', *flags]), patch.object(setup.Paths, 'current',
                                                                             return_value=self.paths), \
                    redirect_stdout(stdout), patch('sys.stderr', stderr):
                return installer.main(), stdout.getvalue(), stderr.getvalue()

        status, output, _ = main('--check', '--keyboard', 'other')
        self.assertEqual(status, 1)
        # Every line is an item, a Note: or the summary, so scripts can parse it by status.
        self.assertEqual(output.splitlines()[0], 'Note: keyboard other (--keyboard)')
        self.assertIn('run ./install --keyboard other to update.', output)
        self.assertFalse(self.paths.config_dir.exists())
        with redirect_stdout(io.StringIO()):
            setup.install(self.paths, ROOT, profile='server')
        self.assertEqual(main('--check')[0], 0)
        status, output, _ = main('--check', '--desktop', '--keyboard', 'other')
        self.assertEqual(status, 1)
        self.assertIn('run ./install --desktop --keyboard other to update.', output)
        for flags in (['--uninstall'], ['--dry-run'], ['--socket', str(self.directory / 'socket')]):
            with self.subTest(flags=flags), self.assertRaises(SystemExit) as raised:
                main('--check', *flags)
            self.assertEqual(raised.exception.code, 2)
        socket = str(self.directory / 'socket')
        for flags in (['--uninstall', '--socket', socket], ['--uninstall', '--keyboard', 'azerty'],
                      ['--uninstall', '--dry-run', '--keyboard', 'other']):
            before = sorted(self.directory.rglob('*'))
            with self.subTest(flags=flags), self.assertRaises(SystemExit) as raised:
                main(*flags)
            self.assertEqual(raised.exception.code, 2)
            self.assertEqual(sorted(self.directory.rglob('*')), before)
        self.vscode_present.return_value = True
        self.paths.vscode_settings.parent.mkdir(parents=True)
        self.paths.vscode_settings.write_text('{broken')
        status, output, error = main('--check', '--desktop', '--keyboard', 'other')
        self.assertEqual(status, 2)
        self.assertIn('Check failed: Fix the VS Code settings first', error)
        self.assertEqual(self.paths.vscode_settings.read_text(), '{broken')


if __name__ == '__main__':
    unittest.main()
