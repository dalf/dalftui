#!/usr/bin/env python3
"""Command launcher for the xdg-open stand-in's helper on SSH servers."""
from pathlib import Path
import sys

sys.dont_write_bytecode = True
CHECKOUT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CHECKOUT))

from dalftui.linux.open_url import main


if __name__ == '__main__':
    raise SystemExit(main())
