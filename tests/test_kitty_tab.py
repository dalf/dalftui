"""Open the SSH picker, or a picked host, in a new tab of the kitty window where the key was pressed."""
import json
import os
from pathlib import Path
import re
import select
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import test_install as install_tests
from dalftui.linux import ssh_picker

KITTY = {'KITTY_LISTEN_ON': 'unix:/run/user/1000/kitty-42', 'KITTY_WINDOW_ID': '7', 'TERM': 'xterm-kitty'}


@unittest.skipUnless(sys.platform.startswith('linux'), 'The picker reads the tmux client through /proc')
class KittyTabTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='dalftui-kitty-')
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.record = self.directory / 'kitten.json'
        kitten = self.directory / 'kitten'
        kitten.write_text(f'#!{sys.executable}\nimport json, os, sys\n'
                          f'open({str(self.record)!r}, "w").write(json.dumps(sys.argv[1:]))\n'
                          'sys.stderr.write(os.environ.get("TEST_KITTEN_ERROR", ""))\n'
                          'sys.exit(int(os.environ.get("TEST_KITTEN_STATUS", "0")))\n', encoding='utf-8')
        kitten.chmod(0o755)
        path = patch.dict(os.environ, {'PATH': f'{self.directory}{os.pathsep}{os.environ["PATH"]}'})
        path.start()
        self.addCleanup(path.stop)

    def client(self, env):
        """A stand-in tmux client; the picker reads its environment through /proc."""
        process = subprocess.Popen(['sleep', '30'], env=env)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        return process.pid

    def test_clients_outside_kitty_or_without_a_socket_get_an_error(self):
        plain = {name: value for name, value in os.environ.items() if not name.startswith('KITTY_')}
        for env in (plain, dict(plain, KITTY_WINDOW_ID='7'), {**plain, **KITTY, 'TERM': 'xterm-256color'}):
            pid = self.client(env)
            with self.assertRaisesRegex(RuntimeError, 'no kitty remote control socket'):
                ssh_picker.open_window('prod', client_pid=pid)
        with self.assertRaisesRegex(RuntimeError, 'no kitty remote control socket'):
            ssh_picker.open_window('prod')
        self.assertFalse(self.record.exists())

    def test_launch_failures_are_reported(self):
        pid = self.client(dict(os.environ, **KITTY))
        for env, expected in (({'TEST_KITTEN_STATUS': '1', 'TEST_KITTEN_ERROR': 'Error: No matching windows'},
                               'No matching windows'),
                              ({'TEST_KITTEN_STATUS': '1'}, 'Could not open a kitty tab')):
            with self.subTest(expected=expected), patch.dict(os.environ, env):
                with self.assertRaisesRegex(RuntimeError, expected):
                    ssh_picker.open_window('prod', client_pid=pid)
        with patch.object(ssh_picker.shutil, 'which', return_value=None):
            with self.assertRaisesRegex(RuntimeError, 'kitten was not found in PATH'):
                ssh_picker.open_window('prod', client_pid=pid)

    def test_a_new_tab_picks_in_the_clients_kitty_window(self):
        pid = self.client(dict(os.environ, **KITTY))
        for refresh, extra in ((False, []), (True, ['--refresh-hosts'])):
            with self.subTest(refresh=refresh):
                ssh_picker.open_picker_tab(pid, refresh=refresh)
                self.assertEqual(json.loads(self.record.read_text()),
                                 ['@', '--to', KITTY['KITTY_LISTEN_ON'], 'launch', '--type=tab',
                                  '--match', 'window_id:7', '--', *picker_command(), *extra])

    def test_the_bridge_transport_reaches_the_picker_that_connects(self):
        pid = self.client(dict(os.environ, **KITTY))
        ssh_picker.open_picker_tab(pid, bridge='tcp')
        command = json.loads(self.record.read_text())
        self.assertEqual(command[command.index('--pick'):], ['--pick', '--bridge', 'tcp'])
        ssh_picker.open_window('prod', client_pid=pid, bridge='tcp')
        command = json.loads(self.record.read_text())
        self.assertEqual(command[command.index('--connect'):], ['--connect', 'prod', '--bridge', 'tcp'])

    def test_new_tab_errors_show_on_the_pressing_tmux_client(self):
        from dalftui import ssh  # pylint: disable=import-outside-toplevel
        from dalftui.linux import tmux_editor  # pylint: disable=import-outside-toplevel
        plain = {name: value for name, value in os.environ.items() if not name.startswith('KITTY_')}
        pid = self.client(plain)
        with (patch.object(sys, 'argv', ['ssh_picker.py', '--new-tab', '--client-pid', str(pid),
                                         '--client-tty', '/dev/pts/9']),
              patch('sys.stderr') as stderr, patch.object(tmux_editor, 'notify_error') as notify):
            # Output or a failure status would put the pressing pane in view mode.
            self.assertEqual(ssh.main(), 0)
        stderr.write.assert_not_called()
        message, tty = notify.call_args.args
        self.assertRegex(message, '^SSH picker: .*no kitty remote control socket')
        self.assertEqual(tty, '/dev/pts/9')
        self.assertFalse(self.record.exists())
        with (patch.object(sys, 'argv', ['ssh_picker.py', '--new-tab', '--client-pid', str(pid)]),
              patch('sys.stderr') as stderr, patch.object(tmux_editor, 'notify_error') as notify):
            self.assertEqual(ssh.main(), 1)  # Run by hand: report on stderr.
        notify.assert_not_called()
        self.assertIn('no kitty remote control socket', ''.join(c.args[0] for c in stderr.write.call_args_list))

    def test_new_tab_needs_linux_and_a_tmux_client(self):
        from dalftui import ssh  # pylint: disable=import-outside-toplevel
        for platform, argv in (('linux', ['--new-tab']), ('darwin', ['--new-tab', '--client-pid', '1']),
                               ('linux', ['--new-tab', '--pick', '--client-pid', '1'])):
            with (self.subTest(platform=platform, argv=argv), patch.object(sys, 'platform', platform),
                  patch.object(sys, 'argv', ['ssh_picker.py', *argv]),
                  patch('sys.stderr'), self.assertRaises(SystemExit) as raised):
                ssh.main()
            self.assertEqual(raised.exception.code, 2)

    def test_a_failed_pick_waits_so_kitty_keeps_the_tab(self):
        from dalftui import ssh  # pylint: disable=import-outside-toplevel
        for platform, waits in (('linux', True), ('win32', False)):
            with (self.subTest(platform=platform), patch.object(sys, 'platform', platform),
                  patch.object(sys, 'argv', ['ssh_picker.py', '--pick']),
                  patch.object(ssh, 'pick_host', side_effect=RuntimeError('bad config')),
                  patch('sys.stderr'), patch('builtins.input', return_value='') as wait):
                self.assertEqual(ssh.main(), 1)
            # kitty closes the tab when --pick exits; Windows Terminal keeps a failed one.
            self.assertEqual(wait.called, waits)

    def test_a_picker_tab_is_titled_until_a_host_connects(self):
        from dalftui import ssh  # pylint: disable=import-outside-toplevel
        terminal = unittest.mock.Mock(isatty=lambda: True)
        with (patch.object(sys, 'platform', 'linux'), patch.object(sys, 'stdin', terminal),
              patch.object(sys, 'stdout', terminal), patch.object(ssh, 'target_hosts', return_value=['prod']),
              patch.object(ssh_picker.curses, 'wrapper', return_value=None),
              patch.object(ssh_picker, 'set_terminal_title') as title):
            self.assertIsNone(ssh.pick_host())
            title.assert_called_once_with('SSH hosts')
            with (patch.object(ssh_picker.curses, 'wrapper', side_effect=ssh_picker.curses.error('setupterm')),
                  self.assertRaisesRegex(RuntimeError, 'could not show the picker: setupterm')):
                ssh.pick_host()  # main reports RuntimeError and waits for Enter.


def connect_command(host):
    from dalftui import ssh  # pylint: disable=import-outside-toplevel
    return [sys.executable, str(ssh.CHECKOUT_ROOT / 'bin/ssh_picker.py'), '--connect', host]


def picker_command():
    from dalftui import ssh  # pylint: disable=import-outside-toplevel
    return [sys.executable, str(ssh.CHECKOUT_ROOT / 'bin/ssh_picker.py'), '--pick']


def kitty_maps():
    """kitty.conf's picker maps: {key sequence: (map options, launch arguments)}."""
    maps = {}
    for line in (ROOT / 'config/kitty.conf').read_text(encoding='utf-8').splitlines():
        if line.startswith('map ') and 'ssh_picker.py' in line:
            # kitty splits map options and actions like a POSIX shell, then reads $$ as $.
            words = [word.replace('$$', '$') for word in shlex.split(line[len('map '):])]
            launch = words.index('launch')
            maps[words[launch - 1]] = (words[:launch - 1], words[launch + 1:])
    return maps


def matches(expression, argv):
    """Evaluate kitty's "cmdline:A and (cmdline:B or cmdline:C)": each regex searches every argument."""
    first, second, third = re.fullmatch(r'cmdline:(\S+) and \(cmdline:(\S+) or cmdline:(\S+)\)',
                                        expression).groups()
    found = [any(re.search(pattern, word) for word in argv) for pattern in (first, second, third)]
    return found[0] and (found[1] or found[2])


class KittyPickerMapTests(unittest.TestCase):
    """kitty opens a picker tab on Ctrl+B F2 in tabs without local tmux, and on Ctrl+Shift+F2 everywhere."""

    def run_map(self, arguments):
        """Run a map's sh -c command with a stand-in uv; return the argv uv received."""
        directory = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='dalftui-kitty-map-')))
        record = directory / 'uv.json'
        (directory / 'bin').mkdir()
        uv = directory / 'bin/uv'
        uv.write_text(f'#!{sys.executable}\nimport json, sys\n'
                      f'open({str(record)!r}, "w").write(json.dumps(sys.argv[1:]))\n', encoding='utf-8')
        uv.chmod(0o755)
        self.assertEqual(arguments[:2], ['sh', '-c'])
        for config in ({'XDG_CONFIG_HOME': str(directory / 'xdg')}, {}):
            with self.subTest(config=config):
                env = {'HOME': str(directory), 'PATH': f'{directory / "bin"}:/usr/bin:/bin', **config}
                subprocess.run(arguments, env=env, check=True, timeout=10)
                expected = Path(config.get('XDG_CONFIG_HOME', directory / '.config'))
                argv = json.loads(record.read_text())
                self.assertEqual(argv[:4], ['run', '--no-project', '--python', '>=3.11'])
                self.assertEqual(argv[4], str(expected / 'dalftui/bin/ssh_picker.py'))
        return ['uv', *argv]

    def test_ctrl_b_f2_opens_a_picker_tab_from_ssh_and_picker_tabs_only(self):
        options, arguments = kitty_maps()['ctrl+b>f2']
        # --when-focus-on is kitty 0.32; other map options, such as --timeout (0.46), would
        # make the kitty 0.41 that ./install accepts drop the whole map.
        self.assertEqual(len(options), 2)
        self.assertEqual(options[0], '--when-focus-on')
        expression = options[1]
        self.assertEqual(arguments, kitty_maps()['ctrl+shift+f2'][1])
        picker = self.run_map(arguments[1:])
        for argv, expected in ((connect_command('prod'), True),
                               ([*connect_command('prod'), '--plain'], True),
                               (picker_command(), True),
                               (picker, True),
                               (['uv', 'run', 'x/bin/ssh_picker.py', '--new-tab'], False),
                               (['tmux', 'new-session', '-A'], False),
                               (['sh', '-c', 'exec sh ~/.config/dalftui/bin/tmux-start.sh'], False)):
            with self.subTest(argv=argv):
                self.assertEqual(matches(expression, argv), expected)

    def test_ctrl_shift_f2_opens_a_new_tab_with_the_picker(self):
        options, arguments = kitty_maps()['ctrl+shift+f2']
        self.assertEqual(options, [])
        self.assertEqual(arguments[0], '--type=tab')
        self.assertEqual(self.run_map(arguments[1:])[-1], '--pick')

    @unittest.skipUnless(shutil.which('kitty'), 'kitty is not installed')
    def test_kitty_loads_the_maps_and_evaluates_the_match_itself(self):
        program = (
            'import json, re, sys\n'
            'from kitty.config import load_config\n'
            'from kitty.search_query_parser import search\n'
            'opts = load_config(sys.argv[1])\n'
            'found = {}\n'
            'for mode in opts.keyboard_modes.values():\n'
            '    for definitions in mode.keymap.values():\n'
            '        for d in definitions:\n'
            '            if "ssh_picker.py" in d.definition:\n'
            '                found[d.options.when_focus_on] = d.options.timeout\n'
            'windows = dict(enumerate(json.loads(sys.argv[2])))\n'
            'def get(location, query, candidates):\n'
            '    pattern = re.compile(query)\n'
            '    return {w for w in candidates if any(pattern.search(a) for a in windows[w])}\n'
            'expression = next(e for e in found if e)\n'
            'print(json.dumps([found[expression], sorted(search(expression, ("cmdline",), set(windows), get))]))\n')
        argvs = [connect_command('prod'), ['uv', 'run', 'x/bin/ssh_picker.py', '--pick'],
                 ['uv', 'run', 'x/bin/ssh_picker.py', '--new-tab'], ['tmux']]
        script = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='dalftui-kitty-'))) / 'check.py'
        script.write_text(program, encoding='utf-8')
        result = subprocess.run(['kitty', '+launch', str(script), str(ROOT / 'config/kitty.conf'),
                                 json.dumps(argvs)], capture_output=True, text=True, check=False, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout.splitlines()[-1]), [None, [0, 1]])


@unittest.skipUnless(sys.platform.startswith('linux'), 'The picker reads the tmux client through /proc')
class KittyPickerKeyTests(install_tests.TmuxFixture):
    profile = 'desktop'

    def test_prefix_f2_asks_for_a_picker_tab_in_the_pressing_clients_window(self):
        import pty  # pylint: disable=import-outside-toplevel
        # The binding runs this stand-in for uv, first on the tmux server's PATH.
        record, binary = self.directory / 'picker.json', self.directory / 'fake-bin'
        binary.mkdir()
        # Tab labels also run through uv; only the picker call is recorded.
        (binary / 'uv').write_text(f'#!{sys.executable}\nimport json, sys\n'
                                   'if any(a.endswith("ssh_picker.py") for a in sys.argv):\n'
                                   f'    open({str(record)!r}, "w").write(json.dumps(sys.argv[1:]))\n')
        (binary / 'uv').chmod(0o755)
        self.env['PATH'] = f'{binary}{os.pathsep}{self.env["PATH"]}'
        self.start()
        self.do_reload()
        pid, client = pty.fork()
        if not pid:
            os.execvpe('tmux', [*self.command, 'attach', '-t', 'verify'],
                       {**self.env, **KITTY, 'TERM': 'xterm-256color'})
        self.addCleanup(os.waitpid, pid, 0)
        self.addCleanup(os.close, client)

        def answer(seconds, keys=b''):
            os.write(client, keys)
            until = time.monotonic() + seconds
            while time.monotonic() < until and not record.exists():
                if select.select([client], [], [], 0.1)[0]:
                    os.read(client, 65536)
        answer(2)
        answer(0.3, b'\x02')
        answer(10, b'\x1bOQ')  # F2
        tty = self.tmux('list-clients', '-F', '#{client_pid} #{client_tty}').split()
        self.assertEqual(tty[0], str(pid))
        argv = json.loads(record.read_text())
        self.assertEqual(argv[:4], ['run', '--no-project', '--python', '>=3.11'])
        self.assertEqual(Path(argv[4]).resolve(), self.repo / 'bin/ssh_picker.py')
        self.assertEqual(argv[5:], ['--new-tab', '--client-pid', str(pid), '--client-tty', tty[1]])


if __name__ == '__main__':
    unittest.main()
