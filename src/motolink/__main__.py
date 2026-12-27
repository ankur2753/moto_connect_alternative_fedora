"""Entry point: `python3 -m motolink`."""

from __future__ import annotations

import sys


def main() -> int:
    import gi

    gi.require_version("Gdk", "4.0")
    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")

    from .app import run

    return run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
