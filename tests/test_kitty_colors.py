"""kitty's GNOME title bar and its tab strip read as one surface."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
STRIP = ('tab_bar_background', 'tab_bar_margin_color', 'inactive_tab_background')


def settings():
    """config/kitty.conf's last value for each option."""
    values = {}
    for line in (ROOT / 'config/kitty.conf').read_text(encoding='utf-8').splitlines():
        name, _, value = line.partition(' ')
        if name and not name.startswith('#'):
            values[name] = value.strip()
    return values


class KittyTitleBarColorTests(unittest.TestCase):
    def test_the_gnome_title_bar_takes_the_strip_color(self):
        values = settings()
        self.assertEqual({values[name] for name in STRIP}, {values['wayland_titlebar_color']})

    @unittest.skipUnless(shutil.which('kitty'), 'kitty is not installed')
    def test_kitty_reads_the_same_color_for_title_bar_and_strip(self):
        program = (
            'import json, sys\n'
            'from kitty.config import load_config\n'
            'opts = load_config(sys.argv[1])\n'
            # kitty stores a custom title bar color as 0xRRGGBB00 plus a type tag.
            'print(json.dumps([opts.wayland_titlebar_color >> 8, int(opts.tab_bar_background)]))\n')
        script = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='dalftui-kitty-'))) / 'colors.py'
        script.write_text(program, encoding='utf-8')
        result = subprocess.run(['kitty', '+launch', str(script), str(ROOT / 'config/kitty.conf')],
                                capture_output=True, text=True, check=False, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        titlebar, strip = json.loads(result.stdout.splitlines()[-1])
        self.assertEqual(titlebar, strip)


if __name__ == '__main__':
    unittest.main()
