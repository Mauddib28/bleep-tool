"""Allow ``python -m bleep.cli`` to launch the CLI."""

import sys

from bleep.cli import main

# O1-MAIN-1: guard the launch so ``python -m bleep.cli`` still runs the CLI while merely
# *importing* this module (submodule enumeration / pytest collection / tooling) is a no-op.
if __name__ == "__main__":
    sys.exit(main())
