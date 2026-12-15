"""Allow `python -m wayland_recall ...` (used as a fallback by the daemon)."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
