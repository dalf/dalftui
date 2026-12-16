"""Exercise Git labels and their integration with private tmux status bars."""
from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import re
import select
import shlex
import shutil
import subprocess
import sys
import termios
import tempfile
import time
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import test_install as install_tests
from dalftui.linux import tmux_label


def git(folder, *arguments):
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
    result = subprocess.run(['git', '-C', str(folder), *arguments], env=env,
                            capture_output=True, text=True, timeout=10, check=True)
    return result.stdout.strip()


def repository(folder, *, commit=True):
    folder.mkdir(parents=True, exist_ok=True)
    git(folder, 'init', '-b', 'main')
    git(folder, 'config', 'user.name', 'Dalftui Test')
    git(folder, 'config', 'user.email', 'test@example.invalid')
    git(folder, 'config', 'commit.gpgsign', 'false')
    git(folder, 'config', 'core.hooksPath', os.devnull)
    if commit:
        (folder / 'tracked.txt').write_text('initial\n')
        git(folder, 'add', 'tracked.txt')
        git(folder, 'commit', '-m', 'Initial test commit')
    return folder


@unittest.skipUnless(shutil.which('git'), 'Git is required')
class GitLabelTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='dalftui-git-label-')
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name).resolve()

    def test_subdirectory_uses_repository_name_and_follows_branch_changes(self):
        project = repository(self.directory / "project's $cash ; é")
        folder = project / 'src/nested'
        folder.mkdir(parents=True)
        self.assertEqual(tmux_label.location_label(str(folder)), f'{project.name}@main')
        git(project, 'checkout', '-b', 'feature/login')
        self.assertEqual(tmux_label.location_label(str(folder)), f'{project.name}@feature/login')

    def test_unborn_branch_and_linked_worktree(self):
        project = repository(self.directory / 'project', commit=False)
        self.assertEqual(tmux_label.location_label(str(project)), 'project@main')
        (project / 'tracked.txt').write_text('initial\n')
        git(project, 'add', 'tracked.txt')
        git(project, 'commit', '-m', 'Initial test commit')
        worktree = self.directory / 'linked worktree'
        git(project, 'worktree', 'add', '-b', 'feature/worktree', str(worktree))
        self.assertEqual(tmux_label.location_label(str(worktree)),
                         'linked worktree@feature/worktree')

    def test_detached_head_uses_exact_tag_or_short_commit(self):
        project = repository(self.directory / 'project')
        commit = git(project, 'rev-parse', '--short=7', 'HEAD')
        git(project, 'checkout', '--detach')
        self.assertEqual(tmux_label.location_label(str(project)), f'project@{commit}')
        git(project, 'tag', 'v1.0')
        self.assertEqual(tmux_label.location_label(str(project)), 'project@v1.0')

    def test_outside_git_missing_directory_and_empty_path(self):
        folder = self.directory / 'outside Git'
        folder.mkdir()
        for path, expected in ((str(folder), folder.name), (str(folder / 'missing'), 'missing'),
                               ('', '?')):
            with self.subTest(path=path):
                self.assertEqual(tmux_label.location_label(path), expected)

    def test_git_failure_or_timeout_falls_back_without_error_output(self):
        for error in (FileNotFoundError('git'), subprocess.TimeoutExpired('git', 1)):
            with self.subTest(error=error):
                with patch.object(tmux_label.subprocess, 'run', side_effect=error):
                    output = io.StringIO()
                    with redirect_stdout(output):
                        self.assertEqual(tmux_label.main(['/some/project']), 0)
                    self.assertEqual(output.getvalue(), 'project\n')

    def test_lookup_keeps_a_dirty_index_unchanged(self):
        project = repository(self.directory / 'project')
        (project / 'tracked.txt').write_text('staged\n')
        git(project, 'add', 'tracked.txt')
        (project / 'tracked.txt').write_text('unstaged\n')
        index = project / '.git/index'
        before = index.read_bytes(), index.stat().st_mtime_ns
        self.assertEqual(tmux_label.location_label(str(project)), 'project@main')
        self.assertEqual((index.read_bytes(), index.stat().st_mtime_ns), before)

    def test_launcher_resolves_symlink_and_escapes_status_text(self):
        folder = self.directory / 'hash#[fg=red]\ncontrol\x1b'
        folder.mkdir()
        launcher = self.directory / 'label.py'
        try:
            launcher.symlink_to(ROOT / 'bin/tmux_label.py')
        except OSError as error:
            self.skipTest(f'Symlinks are unavailable: {error}')
        result = subprocess.run([sys.executable, str(launcher), str(folder)],
                                cwd=self.directory, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, 'hash##[fg=red]control\n')
        self.assertEqual(result.stderr, '')


SSH_DESTINATIONS = (
    (['ssh', 'alice@box'], 'alice@box'),
    (['ssh', '-p2222', '-l', 'bob', 'box'], 'bob@box'),
    (['/usr/bin/ssh', '-J', 'gw', 'alice@box', 'uptime'], 'alice@box'),
    (['ssh', 'box', '-p', '22', 'ls', '-l'], 'box'),
    (['ssh', 'box', '-l', 'late', 'ls'], 'late@box'),
    (['ssh', 'first@box', '-l', 'late'], 'first@box'),
    (['ssh', '-o', 'User=carol', 'box'], 'carol@box'),
    (['ssh', '-oUser carol', 'box'], 'carol@box'),
    (['ssh', '-o', 'user = "dave"', 'box'], 'dave@box'),
    (['ssh', '-oProxyCommand=sleep 30', 'h'], 'h'),
    (['ssh', '-l', 'x', 'y@box'], 'x@box'),
    (['ssh', '-vvA', '[::1]'], '::1'),
    (['ssh', 'ssh://d@box:2200'], 'd@box'),
    (['ssh', 'ssh://[fe80::1]:2200/'], 'fe80::1'),
    (['ssh', 'ssh://box'], 'box'),
    (['ssh', 'a@b@box'], 'a@b@box'),
    (['ssh', '-t', '--', 'box', 'tmux', 'attach'], 'box'),
    (['ssh', 'box', '--', '-l', 'x'], 'box'),
    (['ssh', '-Z', 'box'], None),
    (['ssh', '-V'], None),
    (['ssh', '-G', 'box'], None),
    (['ssh', '-Q', 'cipher'], None),
    (['ssh', '-v'], None),
    (['ssh', 'box', '-p'], None),
    (['ssh', 'ssh://box/path'], None),
    (['ssh'], None),
)


def procargs2(argv, path='/usr/bin/ssh'):
    """Build a macOS KERN_PROCARGS2 buffer: argc, exec path, padding, argv, environment."""
    return (len(argv).to_bytes(4, sys.byteorder) + path.encode() + b'\0\0\0'
            + b''.join(word.encode() + b'\0' for word in argv) + b'HOME=/nowhere\0')


class SshLabelTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='dalftui-ssh-label-')
        self.addCleanup(temporary.cleanup)
        self.proc = Path(temporary.name)

    def test_destination_follows_ssh_option_parsing(self):
        for argv, expected in SSH_DESTINATIONS:
            with self.subTest(argv=argv):
                self.assertEqual(tmux_label.ssh_destination(argv), expected)

    def fake_process(self, pid, group, argv):
        (self.proc / str(pid)).mkdir()
        # A command name may contain spaces and parentheses; fields follow the last ')'.
        (self.proc / str(pid) / 'stat').write_text(f'{pid} (odd ) name) S 1 {pid} {pid} 34816 {group} 0\n')
        if argv is not None:
            (self.proc / str(group)).mkdir(exist_ok=True)
            (self.proc / str(group) / 'cmdline').write_bytes(b''.join(word.encode() + b'\0' for word in argv))

    def run_main(self, *arguments):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(tmux_label.main(list(arguments)), 0)
        return output.getvalue()

    def test_linux_reads_the_foreground_job_from_proc(self):
        self.fake_process(100, 200, ['ssh', '-o', 'ProxyCommand=nc %h 22', 'bob@web#1\x1b'])
        with patch.object(tmux_label, 'PROC', self.proc), \
                patch.object(tmux_label, 'location_label', side_effect=AssertionError):
            self.assertEqual(self.run_main('--ssh-pid', '100', '/some/project'), 'bob@web##1\n')

    def test_other_programs_and_unreadable_processes_use_the_location(self):
        self.fake_process(100, 200, ['sshd', 'box'])
        self.fake_process(101, 300, None)
        self.fake_process(102, 400, ['ssh', '-V'])
        self.fake_process(103, -1, None)
        with patch.object(tmux_label, 'PROC', self.proc), patch.object(tmux_label, 'MACOS', False), \
                patch.object(tmux_label, 'git_output', return_value=''):
            for pid in ('100', '101', '102', '103', '999'):
                with self.subTest(pid=pid):
                    self.assertEqual(self.run_main('--ssh-pid', pid, '/some/project'), 'project\n')

    def test_macos_reads_arguments_with_sysctl_not_ps_args(self):
        def ps(command, **_kwargs):
            self.assertEqual(command, ['ps', '-o', 'tpgid=', '-p', '100'])
            return subprocess.CompletedProcess(command, 0, '  200\n')

        argv = ['ssh', '-oProxyCommand=sleep 60', '-l', 'bob', 'web1']
        with patch.object(tmux_label, 'PROC', self.proc), patch.object(tmux_label, 'MACOS', True), \
                patch.object(tmux_label.subprocess, 'run', side_effect=ps), \
                patch.object(tmux_label, 'macos_arguments', return_value=procargs2(argv)) as sysctl:
            self.assertEqual(tmux_label.foreground_argv(100), argv)
            self.assertEqual(self.run_main('--ssh-pid', '100', '/some/project'), 'bob@web1\n')
        sysctl.assert_called_with(200)

    def test_macos_failures_use_the_location(self):
        def ps(output, returncode=0):
            def run(command, **_kwargs):
                if command[0] == 'git':
                    return subprocess.CompletedProcess(command, 128, '')
                return subprocess.CompletedProcess(command, returncode, output)
            return run

        cases = ((ps('200\n'), None), (ps('200\n'), b''), (ps('200\n'), b'\x02\0\0\0/usr/bin/ssh\0ssh\0'),
                 (ps('', 1), procargs2(['ssh', 'box'])), (ps('0\n'), procargs2(['ssh', 'box'])),
                 (subprocess.TimeoutExpired('ps', 1), procargs2(['ssh', 'box'])))
        for run, data in cases:
            with self.subTest(run=run, data=data):
                with patch.object(tmux_label, 'PROC', self.proc), patch.object(tmux_label, 'MACOS', True), \
                        patch.object(tmux_label.subprocess, 'run', side_effect=run), \
                        patch.object(tmux_label, 'macos_arguments', return_value=data):
                    self.assertEqual(self.run_main('--ssh-pid', '100', '/some/project'), 'project\n')

    def test_other_systems_without_proc_use_the_location(self):
        with patch.object(tmux_label, 'PROC', self.proc), patch.object(tmux_label, 'MACOS', False), \
                patch.object(tmux_label.subprocess, 'run', side_effect=FileNotFoundError('git')):
            self.assertIsNone(tmux_label.foreground_argv(100))
            self.assertEqual(self.run_main('--ssh-pid', '100', '/some/project'), 'project\n')

    @unittest.skipUnless(sys.platform == 'darwin', 'KERN_PROCARGS2 is a macOS sysctl')
    def test_macos_sysctl_reads_this_process(self):
        data = tmux_label.macos_arguments(os.getpid())
        self.assertEqual(tmux_label.parse_procargs2(data)[1:], sys.orig_argv[1:])


@unittest.skipIf(os.name == 'nt', 'tmux clients require a POSIX terminal')
@unittest.skipUnless(shutil.which('git'), 'Git is required')
class TmuxLabelTests(install_tests.TmuxFixture):
    profile = 'server'

    def setUp(self):
        super().setUp()
        self.start()
        self.do_reload()
        self.assertEqual(self.tmux('show-options', '-gv', 'status-interval'), '5')
        self.tmux('set-option', '-g', 'status-interval', '1')
        master, slave = os.openpty()
        termios.tcsetwinsize(slave, (24, 300))
        process = subprocess.Popen([*self.command, 'attach-session', '-t', 'verify'],
                                   stdin=slave, stdout=slave, stderr=slave,
                                   env=dict(self.env, TERM='xterm-256color'), start_new_session=True)
        os.close(slave)
        self.master = master

        def cleanup():
            try:
                if process.poll() is None:
                    process.terminate()
                process.wait(timeout=5)
            finally:
                os.close(master)

        self.addCleanup(cleanup)

    def program(self, folder, name='codex', command='sleep 600'):
        return self.tmux('new-window', '-d', '-P', '-F', '#{pane_id}', '-n', name,
                         '-c', str(folder), command)

    def wait_label(self, pane, expected):
        self.tmux('select-window', '-t', pane)
        while select.select([self.master], [], [], 0)[0]:
            os.read(self.master, 65536)
        self.tmux('refresh-client')
        until = time.monotonic() + 8
        actual = ''
        output = bytearray()
        while time.monotonic() < until:
            if select.select([self.master], [], [], 0.1)[0]:
                output.extend(os.read(self.master, 65536))
            # #() results belong to the persistent status client; a fresh
            # display-message command has a separate asynchronous job cache.
            # Drop OSC too: the outer terminal title can repeat a pane title verbatim.
            actual = re.sub(rb'\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)', b'',
                            output).decode('utf-8', errors='replace')
            if expected in actual:
                return
        self.fail(f'Expected {expected!r} in the rendered status; got {actual[-1000:]!r}')

    def test_independent_program_tabs_and_live_branch_changes(self):
        first = repository(self.directory / 'first')
        second = repository(self.directory / 'second')
        subdirectory = first / 'src'
        subdirectory.mkdir()
        codex = self.program(subdirectory)
        mc = self.program(second, 'mc')
        self.wait_label(codex, 'first@main · codex')
        self.wait_label(mc, 'second@main · mc')
        git(first, 'checkout', '-b', 'feature/live')
        self.wait_label(codex, 'first@feature/live · codex')
        self.wait_label(mc, 'second@main · mc')
        self.assertEqual(self.tmux('display-message', '-p', '-t', codex, '#{window_name}'), 'codex')
        self.tmux('rename-window', '-t', mc, 'file browser')
        self.wait_label(mc, 'second@main · file browser')

    def test_running_program_directory_changes_and_non_git_fallback(self):
        project = repository(self.directory / 'project')
        outside = self.directory / 'outside Git'
        outside.mkdir()
        control = self.directory / 'current-directory'
        control.write_text(str(project))
        script = self.directory / 'change_directory.py'
        script.write_text('import os, pathlib, sys, time\n'
                          'while True:\n'
                          '    os.chdir(pathlib.Path(sys.argv[1]).read_text())\n'
                          '    time.sleep(0.1)\n')
        pane = self.program(project, 'mc', shlex.join([sys.executable, str(script), str(control)]))
        self.wait_label(pane, 'project@main · mc')
        replacement = control.with_suffix('.next')
        replacement.write_text(str(outside))
        replacement.replace(control)
        self.wait_label(pane, 'outside Git · mc')

    def test_shell_titles_and_both_claude_carriers_keep_priority(self):
        pane = self.program(self.directory, 'shell', '/bin/sh')
        self.tmux('select-pane', '-t', pane, '-T', 'shell-repo@feature/shell')
        self.wait_label(pane, 'shell-repo@feature/shell')
        program = self.program(self.directory)
        for carrier in ('ct1 w 1234567890', 'ct2 W 1234567890'):
            with self.subTest(carrier=carrier):
                self.tmux('select-pane', '-t', program, '-T', f'claude-repo@feature/claude {carrier}')
                self.wait_label(program, 'claude-repo@feature/claude')
        self.tmux('set-option', '-g', '@cctab_window_strip', '🔵')
        strip = self.tmux('display-message', '-p', '#{E:@claude_tab_active_strip}')
        self.assertIn('#[fg=#1565c0]⬤', strip)

    def test_shell_quoting_and_literal_hashes_in_repository_names(self):
        marker = self.directory / 'must-not-exist'
        self.tmux('set-environment', '-g', 'DALFTUI_TEST_MARKER', str(marker))
        name = "repo's $(touch \"$DALFTUI_TEST_MARKER\") ; (dir) #literal"
        project = repository(self.directory / name)
        pane = self.program(project)
        self.wait_label(pane, f'{name}@main · codex')
        self.assertFalse(marker.exists())

    def ssh_command(self, host, proxy):
        """A real ssh whose ProxyCommand never connects or reads user configuration."""
        return shlex.join(['ssh', '-F', os.devnull, '-o', 'BatchMode=yes',
                           '-o', f'UserKnownHostsFile={os.devnull}',
                           '-o', f'GlobalKnownHostsFile={os.devnull}',
                           '-o', f'ProxyCommand={proxy}', '-l', 'bob', host])

    def proxies(self):
        silent = self.directory / 'silent-proxy'
        silent.write_text('#!/bin/sh\nexec sleep 600\n')
        titled = self.directory / 'titled-proxy'
        # A remote shell or tmux would set the title through ssh's terminal.
        titled.write_text('#!/bin/sh\nsleep 0.5\n'
                          + r"""printf '\033]2;%s-title\033\\' "$1" >/dev/tty"""
                          + '\nexec sleep 600\n')
        for script in (silent, titled):
            script.chmod(0o755)
        return shlex.quote(str(silent)), shlex.quote(str(titled))

    def type_line(self, pane, line):
        # The status check also sees the pane, so typed text never contains an expected label.
        self.tmux('send-keys', '-t', pane, '-l', line)
        self.tmux('send-keys', '-t', pane, 'Enter')

    @unittest.skipUnless(shutil.which('ssh'), 'OpenSSH is required')
    def test_ssh_shows_the_remote_title_or_its_destination(self):
        silent, titled = self.proxies()
        prefix = f'dalftui-test-{os.getpid()}'
        pane = self.tmux('new-window', '-d', '-P', '-F', '#{pane_id}', '-c', str(self.directory), '/bin/sh')
        self.type_line(pane, self.ssh_command(f'{prefix}-web1.invalid', silent))
        self.wait_label(pane, f'bob@{prefix}-web1.invalid · ssh')
        self.tmux('send-keys', '-t', pane, 'C-c')
        self.type_line(pane, r"printf '\033]2;%s-%s\033\\' local one")
        self.wait_label(pane, 'local-one')

        self.type_line(pane, self.ssh_command(f'{prefix}-web2.invalid', f'{titled} remote'))
        self.wait_label(pane, 'remote-title')
        self.assertEqual(self.tmux('show-options', '-pqv', '-t', pane, '@dalftui_title_command'), 'ssh')
        self.tmux('send-keys', '-t', pane, 'C-c')
        self.type_line(pane, r"printf '\033]2;%s-%s\033\\' local two")
        self.wait_label(pane, 'local-two')
        # pane_current_command names the shell, which is bash behind macOS /bin/sh.
        self.assertNotEqual(self.tmux('show-options', '-pqv', '-t', pane, '@dalftui_title_command'), 'ssh')

        # The local title cleared the marker, so a silent remote shows its destination.
        self.type_line(pane, self.ssh_command(f'{prefix}-web3.invalid', silent))
        self.wait_label(pane, f'bob@{prefix}-web3.invalid · ssh')

    @unittest.skipUnless(shutil.which('ssh'), 'OpenSSH is required')
    def test_remote_title_cannot_style_the_status_line(self):
        _silent, titled = self.proxies()
        host = f'dalftui-test-{os.getpid()}-styled.invalid'
        pane = self.tmux('new-window', '-d', '-P', '-F', '#{pane_id}', '-c', str(self.directory), '/bin/sh')
        # Unescaped, tmux would consume the directives and show only "evil-title".
        self.type_line(pane, self.ssh_command(host, f"{titled} '#[fg=red,range=window|7]evil'"))
        self.wait_label(pane, '#[fg=red,range=window|7]evil-title')

    @unittest.skipUnless(shutil.which('ssh'), 'OpenSSH is required')
    def test_ssh_started_as_the_window_command(self):
        silent, _titled = self.proxies()
        host = f'dalftui-test-{os.getpid()}-window.invalid'
        pane = self.tmux('new-window', '-d', '-P', '-F', '#{pane_id}', '-n', 'ssh',
                         '-c', str(self.directory), self.ssh_command(host, silent))
        self.wait_label(pane, f'bob@{host} · ssh')



if __name__ == '__main__':
    unittest.main()
